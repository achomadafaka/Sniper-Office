"""Paper-only Omo cycle (vendor pipeline.server.ts and omo-brain.server.ts, 48a86f9).

Copyright (c) 2026 omo. The full MIT notice is in omo_prompt.py.
The Office filler owns position management. This service journals the model's
decision before handing any bound buy to the existing sealed paper order path.
"""
import argparse
from contextlib import closing
import fcntl
import json
import math
from pathlib import Path
import sqlite3
import time

from .omo_prompt import SYSTEM
from . import omo_events, omo_misses, omo_stalks

BOOK = 'omo-1'
MODEL = 'claude-opus-5-5'
SCHEMA = '''CREATE TABLE IF NOT EXISTS cycles(
    id INTEGER PRIMARY KEY, at REAL NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory(topic TEXT PRIMARY KEY, note TEXT NOT NULL, cycle_id INTEGER NOT NULL);'''
CALLS = {'buying', 'stalking', 'pass'}
PREVIEW_FIELDS = (('symbol', 32), ('network', 32), ('mint', 256), ('source', 32))
PREVIEW_LIMIT = 16


def _json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':'))


def recent(path, *, limit=10, before_id=None):
    base = dict(book_id=BOOK, cycles=[], next_before_id=None)
    if type(limit) is not int or not 1 <= limit <= 50 or (
            before_id is not None and (type(before_id) is not int or not 0 <= before_id < 2**63)):
        return dict(base, state='unknown', reason='paging_invalid')
    if not path or not Path(path).is_file():
        return dict(base, state='unknown', reason='pipeline_db_missing')
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
            rows = conn.execute('SELECT payload FROM cycles WHERE (? IS NULL OR id<?) ORDER BY id DESC LIMIT ?',
                                (before_id, before_id, limit + 1)).fetchall()
            if before_id is None:
                base['active_stalks'] = [{k: v for k, v in row.items() if k != 'prior_verdict'}
                                         for row in omo_stalks.active(conn, time.time())]
        reports = [json.loads(row[0]) for row in rows[:limit]]
        return dict(base, state='known', cycles=reports, next_before_id=reports[-1]['id'] if len(rows) > limit else None)
    except (OSError, sqlite3.Error, ValueError):
        return dict(base, state='unknown', reason='pipeline_db_unreadable')


def _text(value, size=400):
    return value.strip()[:size] if isinstance(value, str) and value.strip() else None


def _rows(doc, name, limit):
    value = doc.get(name)
    return value[:limit] if isinstance(value, list) else []


def _number(value, lower, upper):
    return value if type(value) in (float, int) and math.isfinite(value) and lower <= value <= upper else None


def _ungraded(candidates, seen, reason):
    return [dict(symbol=row['symbol'], model_symbol=row['model_symbol'], network=row['network'],
                 mint=row['mint'], pool=row.get('pool'), status='ungraded', fomo=None, checks=[], reason=reason,
                 required_verdict=True, model=MODEL)
            for row in candidates if row.get('required_verdict') and row['model_symbol'] not in seen]


def _parse(raw, candidates):
    if not isinstance(raw, str) or len(raw) > 60_000:
        raise ValueError('invalid_model_output')
    doc = json.loads(raw)
    if not isinstance(doc, dict) or not isinstance(doc.get('verdicts'), list):
        raise ValueError('invalid_model_output')
    labels = {entry['model_symbol']: entry for entry in candidates}
    verdicts, seen = [], set()
    fomo = _number(doc.get('fomo'), 0, 100)
    if fomo is None:
        raise ValueError('invalid_model_fomo')
    for row in _rows(doc, 'verdicts', 32):
        if not isinstance(row, dict) or not isinstance(row.get('symbol'), str) or not isinstance(row.get('call'), str):
            continue
        label = row['symbol']
        candidate = labels.get(label)
        if not candidate or label in seen or row['call'] not in CALLS:
            continue
        seen.add(label)
        verdicts.append(dict(symbol=candidate['symbol'], model_symbol=label,
                             network=candidate['network'], mint=candidate['mint'], pool=candidate['pool'],
                             ticket_id=candidate.get('ticket_id'), status=row['call'], fomo=fomo,
                             checks=[t for item in _rows(row, 'checks', 8) if (t := _text(item))],
                             reason=_text(row.get('reason')), entry=_text(row.get('entry')),
                             invalidation=_text(row.get('invalidation')), model=MODEL,
                             required_verdict=bool(candidate.get('required_verdict'))))
    verdicts.extend(_ungraded(candidates, seen, 'model_omitted_required_verdict'))
    remember = [dict(topic=topic, note=note) for row in _rows(doc, 'remember', 2) if isinstance(row, dict)
                and (topic := _text(row.get('topic'), 64)) and (note := _text(row.get('note')))]
    pause = doc.get('break')
    if isinstance(pause, dict) and pause.get('taking') is True:
        pause = dict(taking=True, minutes=_number(pause.get('minutes'), 2, 25) or 2,
                     reason=_text(pause.get('reason')))
    else:
        pause = dict(taking=False)
    # Other original display fields are retained only as bounded JSON data.
    extras = {name: _rows(doc, name, cap) for name, cap in
              [('thoughts', 12), ('actions', 4), ('theses', 3), ('watchlist', 5)]}
    extras['screen'] = doc['screen'] if isinstance(doc.get('screen'), dict) else None
    return dict(verdicts=verdicts, remember=remember, fomo=fomo, **{'break': pause}, **extras)


def _save(conn, doc):
    with conn:
        conn.execute('UPDATE cycles SET payload=? WHERE id=?', (_json(doc), doc['id']))


def abort_interrupted(conn, now):
    """Close abandoned running rows once the service owns the journal lock."""
    with conn:
        return conn.execute("""UPDATE cycles SET payload=json_set(payload, '$.state', 'aborted',
                             '$.reason', 'service_restarted', '$.completed_at', ?)
                             WHERE json_extract(payload, '$.state')='running'""", (now,)).rowcount


def cycle(conn, *, gather, reason, place, clock=time.time, triggers=(), system=SYSTEM, stalk=False):
    now = clock()
    conn.executescript(SCHEMA + omo_misses.SCHEMA)
    history = [json.loads(row[0]) for row in conn.execute('SELECT payload FROM cycles ORDER BY id DESC LIMIT 30')]
    memory = [dict(topic=topic, note=note) for topic, note in conn.execute(
        'SELECT topic,note FROM memory ORDER BY cycle_id DESC, rowid DESC LIMIT 20')]
    on_break = max((p.get('break_until') or 0 for p in history), default=0) > now
    with conn:
        doc = dict(id=conn.execute('INSERT INTO cycles(at,payload) VALUES(?,?)', (now, '{}')).lastrowid,
                   at=now, completed_at=None, state='running', model=MODEL, screen_count=0,
                   verdicts=[], orders=[], cost_usd=None, triggers=list(triggers),
                   candidates_preview=[], thinking_at=None, screen_counts_by_chain={})
        conn.execute('UPDATE cycles SET payload=? WHERE id=?', (_json(doc), doc['id']))
        if triggers and not stalk:
            omo_events.consume(conn, triggers, now)
    try:
        package = gather(now)
        candidates = package['candidates']
        doc['screen_count'] = len(candidates)
        for row in candidates:
            chain = row['network']
            doc['screen_counts_by_chain'][chain] = doc['screen_counts_by_chain'].get(chain, 0) + 1
        package.update(at=now, book_id=BOOK, on_break=on_break, remember=omo_misses.memories(conn, now) + memory,
                       triggers=list(triggers),
                       prior_verdicts=[dict(at=p['at'], verdicts=p['verdicts']) for p in history[:3]])
        doc['candidates_preview'] = [{key: _text(candidate.get(key), cap) for key, cap in PREVIEW_FIELDS}
                                     for candidate in candidates[:PREVIEW_LIMIT]]
        doc['candidate_observations'] = [
            dict(symbol=row['symbol'], network=row['network'], mint=row['mint'], pool=row.get('pool'),
                 price_at=(row.get('market') or {}).get('market_fetched_at'),
                 price_usd=(row.get('market') or {}).get('price_usd'))
            for row in candidates
        ]
        doc['thinking_at'] = clock()
        _save(conn, doc)
        reply = reason(system, package)
        doc['cost_usd'] = _number(reply.get('cost_usd'), 0, 10_000)
        if 'model_usage' in reply:
            doc['model_usage'] = reply['model_usage']
        if reply.get('reason'):
            doc.update(state='unknown', reason=reply['reason'])
        else:
            try:
                doc.update(_parse(reply.get('text'), candidates))
            except (ValueError, TypeError, OverflowError):
                doc.update(state='unknown', reason='invalid_model_output')
        if doc['state'] == 'unknown':
            doc['verdicts'] = _ungraded(candidates, set(), doc['reason'])
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        doc.update(state='unknown', reason='cycle_input_' + type(exc).__name__)
    if doc['state'] == 'running':
        pause = doc['break']
        if pause['taking']:
            doc['break_until'] = now + pause['minutes'] * 60
        _save(conn, doc)
        with conn:
            conn.executemany('''INSERT INTO memory VALUES(?,?,?)
                                ON CONFLICT(topic) DO UPDATE SET note=excluded.note,cycle_id=excluded.cycle_id''',
                             [(item['topic'], item['note'], doc['id']) for item in doc['remember']] if not stalk else [])
        by_label = {entry['model_symbol']: entry for entry in candidates}
        for verdict in doc['verdicts']:
            if verdict['status'] != 'buying':
                continue
            candidate = by_label[verdict['model_symbol']]
            if on_break or pause['taking']:
                order = dict(state='refused', reason='not_on_break')
            elif not verdict['reason']:
                order = dict(state='refused', reason='buy_thesis_missing')
            else:
                try:
                    order = place(candidate, verdict, doc['id'])
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                    order = dict(state='unknown', reason='paper_order_' + type(exc).__name__)
            fields = {key: order[key] for key in
                      ('state', 'reason', 'ticket_id', 'request_id', 'sealed', 'rules', 'gate_results') if key in order}
            doc['orders'].append(dict(network=candidate['network'], mint=candidate['mint'], **fields))
            _save(conn, doc)
        doc['state'] = 'completed'
    doc['completed_at'] = clock()
    _save(conn, doc)
    return doc


def main():
    from . import omo_runtime
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--once', action='store_true', help='poll once and run a cycle only if due')
    parser.add_argument('--stop-children', action='store_true')
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    path = Path(cfg['omo_pipeline_db'])
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        runtime = omo_runtime.Runtime(cfg)
        if args.stop_children:
            runtime.stop()
            return
        interval = cfg.get('interval_s')
        if interval is not None and (type(interval) is not int or interval != 0 and not 60 <= interval <= 3600):
            raise ValueError('invalid_cycle_interval')
        poll = cfg.get('event_poll_s', 30)
        if type(poll) is not int or not 10 <= poll <= 60:
            raise ValueError('invalid_event_poll_interval')
        with closing(sqlite3.connect(path, timeout=5)) as conn:
            conn.executescript(SCHEMA + omo_misses.SCHEMA + omo_stalks.SCHEMA)
            now = time.time()
            abort_interrupted(conn, now)
            runtime.rotation = conn.execute('SELECT COALESCE(MAX(id),0) FROM cycles').fetchone()[0]
            queue = omo_events.Queue(conn, now)
            omo_events.requeue_aborted(conn, now)
            runtime.start()
            while True:
                start = time.monotonic()
                now = time.time()
                omo_misses.sync(conn, now)
                omo_stalks.sync(conn, now)
                runtime.sample_reviews(conn, now)
                runtime.poll_events(queue, time.time())
                report = None
                now = time.time()
                triggers = queue.due(now, interval)
                stalk_row = omo_stalks.due(conn, now)
                if triggers and (not stalk_row or now - stalk_row['next_check_at'] < poll):
                    report = cycle(conn, gather=lambda at: runtime.gather(at, triggers=triggers),
                                   reason=runtime.reason, place=runtime.place, triggers=triggers)
                elif stalk_row:
                    trigger = dict(kind='stalk', stalk_id=stalk_row['id'], network=stalk_row['network'],
                                   mint=stalk_row['mint'], pool=stalk_row['pool'], symbol=stalk_row['symbol'])
                    report = cycle(conn, gather=lambda at: runtime.gather_stalk(stalk_row, at),
                                   reason=runtime.reason, place=runtime.place, triggers=[trigger],
                                   system=omo_stalks.SYSTEM, stalk=True)
                if report:
                    omo_stalks.sync(conn, time.time())
                    print(_json({key: report[key] for key in ('id', 'state', 'screen_count', 'screen_counts_by_chain', 'model')}), flush=True)
                if args.once:
                    return
                if report and omo_stalks.due(conn, time.time()):
                    time.sleep(1)
                else:
                    time.sleep(max(1, poll - (time.monotonic() - start)))


if __name__ == '__main__':
    main()
