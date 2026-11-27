"""Observed post-decision price marks for the paper Omo review."""
from contextlib import ExitStack, closing
import json
import math
from pathlib import Path
import sqlite3
import time

from ..desk import chains as CH
from ..markets import common as C

HORIZONS = {'15m': 900, '1h': 3600, '4h': 14400}
THESIS_HORIZONS = {15: '15m', 60: '1h', 240: '4h', 1440: '24h'}
WINDOW = 120
SCHEMA = '''
CREATE TABLE IF NOT EXISTS omo_review_state(key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS omo_reviews(
    id INTEGER PRIMARY KEY, cycle_id INTEGER NOT NULL, network TEXT NOT NULL, mint TEXT NOT NULL,
    at REAL NOT NULL, payload TEXT NOT NULL, next_due REAL,
    UNIQUE(cycle_id,network,mint)
);
CREATE INDEX IF NOT EXISTS omo_reviews_due ON omo_reviews(next_due);
CREATE INDEX IF NOT EXISTS omo_reviews_at ON omo_reviews(at);
'''


def _finite_positive(price):
    try:
        return type(price) in (int, float) and math.isfinite(price) and price > 0
    except OverflowError:
        return False


def _mark(due, *, price=None, at=None, source=None, reason=None):
    state = 'known' if _finite_positive(price) else 'unknown' if reason else 'pending'
    return dict(state=state, due_at=due, price_usd=price if state == 'known' else None,
                at=at if state == 'known' else None, source=source, reason=reason, return_pct=None)


def _identity(row):
    return row.get('network'), row.get('mint')


def _reviews(cycle):
    state = cycle.get('state')
    candidates = {_identity(row): row for row in cycle.get('candidate_observations', [])}
    for row in cycle.get('candidates_preview', []) + cycle.get('triggers', []):
        candidates.setdefault(_identity(row), row)
    orders = {_identity(row): row for row in cycle.get('orders', [])}
    predictions = {}
    review = {}
    for row in cycle.get('verdicts', []):
        key = _identity(row)
        thesis = row.get('my_thesis')
        if isinstance(thesis, dict) and thesis.get('state') == 'valid' and not row.get('thesis_inherited'):
            horizon = thesis.get('horizon_min')
            if type(horizon) is int and horizon in THESIS_HORIZONS:
                predictions[key] = horizon
        if row.get('status') == 'pass':
            review[key] = (row, 'pass', row.get('reason') or 'model_pass')
        elif row.get('status') in ('buying', 'stalking'):
            review[key] = (row, 'dossier', row.get('reason') or 'model_call')
    for key, row in orders.items():
        if row.get('state') in ('refused', 'unknown'):
            review[key] = (row, 'refusal', row.get('reason') or 'order_unavailable')
    if state in ('aborted', 'unknown'):
        for key, row in candidates.items():
            if key not in orders:
                review.setdefault(key, (row, 'abort' if state == 'aborted' else 'refusal',
                                        cycle.get('reason') or 'cycle_unavailable'))
    for key, (row, decision, reason) in review.items():
        network, mint = key
        if not CH.valid_chain(network) or not CH.valid_address(mint):
            continue
        obs = candidates.get(key, {})
        at = cycle.get('completed_at') if state == 'completed' else cycle.get('thinking_at')
        if state == 'aborted' and cycle.get('reason') == 'service_restarted':
            at = None
        at = at or cycle['at']
        pool = row.get('pool') or obs.get('pool')
        if decision == 'dossier' and not CH.valid_address(pool):
            continue
        observed, price = obs.get('price_at'), obs.get('price_usd')
        baseline = _mark(at)
        if (pool and CH.same_address(pool, obs.get('pool')) and type(observed) in (int, float)
                and 0 <= at - observed <= WINDOW and _finite_positive(price)):
            baseline = _mark(at, price=price, at=observed, source='cycle_market')
        keep = {key: _mark(at + delay) for key, delay in HORIZONS.items() if decision != 'dossier' or key != '4h'}
        if pool and (horizon := predictions.get(key)):
            keep.setdefault(THESIS_HORIZONS[horizon], _mark(at + horizon * 60))
        yield dict(cycle_id=cycle['id'], network=network, mint=mint, pool=pool,
                   symbol=row.get('symbol') or obs.get('symbol'), at=at, decision=decision, reason=reason,
                   baseline=baseline, marks=keep, missed=False)


def sync(conn, now):
    cursor = conn.execute("SELECT value FROM omo_review_state WHERE key='last_cycle'").fetchone()
    last = cursor[0] if cursor else 0
    cycles = conn.execute('SELECT id,payload FROM cycles WHERE id>? AND at>=? ORDER BY id LIMIT 100',
                          (last, now - 86400)).fetchall()
    with conn:
        for cycle_id, raw in cycles:
            cycle = json.loads(raw)
            if cycle.get('state') == 'running':
                break
            for review in _reviews(cycle):
                due = review['at'] if review['baseline']['state'] == 'pending' else review['at'] + HORIZONS['15m']
                conn.execute('INSERT OR IGNORE INTO omo_reviews(cycle_id,network,mint,at,payload,next_due) VALUES(?,?,?,?,?,?)',
                             (cycle_id, review['network'], review['mint'], review['at'], json.dumps(review), due))
            conn.execute("""INSERT INTO omo_review_state VALUES('last_cycle',?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (cycle_id,))


def _tick(dbs, row, due, now, *, baseline):
    oldest, newest = (due - WINDOW, due) if baseline else (due, min(now, due + WINDOW))
    # Only a positive observation on a known pair can establish or extend a comparison.
    choices = []
    mint = row['mint']
    token_sql = 'lower(token)=lower(?)' if mint.startswith('0x') and '::' not in mint else 'token=?'
    for db in dbs:
        try:
            rows = db.execute(f'''SELECT at,pair,price_usd,source FROM ticks
                                  WHERE chain=? AND {token_sql} AND at BETWEEN ? AND ?
                                  ORDER BY ABS(at-?) LIMIT 25''', (row['network'], mint, oldest, newest, due))
            for at, pair, price, source in rows:
                if CH.valid_address(pair) and _finite_positive(price) and (not row['pool'] or CH.same_address(pair, row['pool'])):
                    choices.append((at, pair, price, source))
                    break
        except sqlite3.Error:
            continue
    return min(choices, key=lambda hit: abs(hit[0] - due), default=None)


def _observe(dbs, row, mark, now, fetch, *, baseline=False):
    due = mark['due_at']
    hit = _tick(dbs, row, due, now, baseline=baseline)
    if hit is None and (row['pool'] or baseline) and now <= due + WINDOW and fetch:
        snap, at, why = fetch(mint=row['mint'], pool=row['pool'], chain=row['network'])
        pool = snap.get('pair') if snap else None
        if (CH.valid_address(pool) and (not row['pool'] or CH.same_address(row['pool'], pool))
                and _finite_positive(snap.get('price_usd'))
                and type(at) in (int, float) and due <= at <= due + WINDOW):
            hit = at, pool, snap['price_usd'], 'dexscreener:pairs'
    if hit is None:
        return _mark(due, reason='price_observation_missing') if now >= due + WINDOW else mark
    at, pool, price, source = hit
    if row['pool'] is None:
        row['pool'] = pool
    result = _mark(due, price=price, at=at, source=source)
    base = row['baseline'].get('price_usd')
    if not baseline and _finite_positive(base):
        change = (price / base - 1) * 100
        if math.isfinite(change):
            result['return_pct'] = change
    return result


def sample(conn, paths, now, fetch):
    """Capture due observations with a small, exact-pool provider budget per pass."""
    rows = conn.execute('SELECT id,payload FROM omo_reviews WHERE next_due<=? ORDER BY next_due,id LIMIT 50', (now,)).fetchall()
    cache = {}

    def bounded(**identity):
        key = tuple(identity.items())
        if key not in cache:
            if len(cache) >= 6:
                return None, None, 'review_fetch_budget'
            cache[key] = fetch(**identity)
        return cache[key]

    read_pair = bounded if fetch else None
    with ExitStack() as stack:
        dbs = []
        for path in paths:
            try:
                dbs.append(stack.enter_context(closing(C.ro(path))))
            except (OSError, sqlite3.Error):
                pass
        for id, raw in rows:
            row = json.loads(raw)
            baseline = row['baseline']
            if baseline['state'] == 'pending':
                row['baseline'] = _observe(dbs, row, baseline, now, read_pair, baseline=True)
            for label, mark in row['marks'].items():
                if mark['state'] == 'pending' and mark['due_at'] <= now:
                    row['marks'][label] = _observe(dbs, row, mark, now, read_pair)
            returns = [mark['return_pct'] for key, mark in row['marks'].items()
                       if key in HORIZONS and mark['return_pct'] is not None]
            row['missed'] = row['decision'] != 'dossier' and any(value > 50 for value in returns)
            pending = [max(mark['due_at'], now + 30) for mark in (row['baseline'], *row['marks'].values())
                       if mark['state'] == 'pending']
            with conn:
                conn.execute('UPDATE omo_reviews SET payload=?,next_due=? WHERE id=?',
                             (json.dumps(row), min(pending, default=None), id))


def memories(conn, now):
    rows = conn.execute("""SELECT payload FROM omo_reviews WHERE at BETWEEN ? AND ?
                           AND json_extract(payload,'$.decision')!='dossier'
                           AND json_extract(payload,'$.missed')=1 ORDER BY id DESC LIMIT 12""",
                        (now - 86400, now)).fetchall()
    notes = []
    for (raw,) in rows:
        row = json.loads(raw)
        returns = ', '.join(f'{key} {mark["return_pct"]:+.1f}%' for key, mark in row['marks'].items()
                            if key in HORIZONS and mark['return_pct'] is not None)
        notes.append(dict(topic=f'miss:{row["network"]}:{row["mint"]}',
                          note=f'Cycle {row["cycle_id"]}: {row["symbol"] or row["mint"]} {row["decision"]} ({row["reason"]}). Observed {returns}.'[:400]))
    return notes


def recent(path, *, limit=20, before_id=None):
    base = dict(book_id='omo-1', misses=[], next_before_id=None)
    if type(limit) is not int or not 1 <= limit <= 50 or (
            before_id is not None and (type(before_id) is not int or not 0 < before_id < 2**63)):
        return dict(base, state='unknown', reason='paging_invalid')
    if not path or not Path(path).is_file():
        return dict(base, state='unknown', reason='pipeline_db_missing')
    try:
        with closing(C.ro(path)) as conn:
            rows = conn.execute("""SELECT id,payload FROM omo_reviews WHERE (? IS NULL OR id<?)
                                   AND json_extract(payload,'$.decision')!='dossier' ORDER BY id DESC LIMIT ?""",
                                (before_id, before_id, limit + 1)).fetchall()
        return dict(base, state='known', misses=[dict(json.loads(raw), id=id) for id, raw in rows[:limit]],
                    next_before_id=rows[limit - 1][0] if len(rows) > limit else None)
    except (OSError, sqlite3.Error, ValueError):
        return dict(base, state='unknown', reason='review_db_unavailable')
