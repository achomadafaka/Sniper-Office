"""Durable input detection for the paper Omo reasoning cycle."""
from contextlib import closing
from datetime import datetime, timezone
import json
import math
import sqlite3
from urllib.parse import quote

from ..desk import chains as CH
from ..markets import common as C
from . import omo_screen as S

DEBOUNCE_S = 60
SCANNER_TICKETS = ('office:feed:', 'office:bsc:', 'office:gecko:')   # the collector's own hard-filter tickets
FAST_KINDS = ('scanner', 'j7')
SCANNER_DEBOUNCE_S = 5 # a scanner PASS is time-critical: fast movers run in the first minute
SCHEMA = '''
CREATE TABLE IF NOT EXISTS omo_event_state(key TEXT PRIMARY KEY, value REAL NOT NULL);
CREATE TABLE IF NOT EXISTS omo_events(
    kind TEXT NOT NULL, event_key TEXT NOT NULL, seen_at REAL NOT NULL, payload TEXT NOT NULL,
    status TEXT NOT NULL, PRIMARY KEY(kind,event_key)
);
CREATE INDEX IF NOT EXISTS omo_events_pending ON omo_events(status,seen_at);
'''
DEX_SOURCES = {'latest_boosts': '/token-boosts/latest/v1', 'latest_profiles': '/token-profiles/latest/v1'}
EVENT_BATCH = 12  # Keep every claimed identity within the model package.
EXPIRED = 'expired_before_review'


def _j7_window(payload, now):
    until = payload.get('watch_until')
    if type(until) not in (int, float) or not math.isfinite(until):
        return 'watch_until_unknown'
    return EXPIRED if until <= now else None


def j7_expired(trigger, now):
    return trigger.get('kind') == 'j7' and _j7_window(trigger, now) == EXPIRED


def reviewable(conn, triggers, now):
    """Keep the trigger receipt but prevent an expired J7 signal from forcing a model review."""
    kept, expired = [], []
    for trigger in triggers:
        key = trigger.get('event_key')
        if key and j7_expired(trigger, now):
            expired.append(key)
        else:
            kept.append(trigger)
    if expired:
        with conn:
            conn.executemany("UPDATE omo_events SET status=? WHERE kind='j7' AND event_key=? AND status IN ('pending','done')",
                             [(EXPIRED, key) for key in expired])
    return kept, expired


class Queue:
    def __init__(self, conn, now):
        self.conn = conn
        conn.executescript(SCHEMA)
        with conn:
            conn.execute("INSERT OR IGNORE INTO omo_event_state VALUES('started',?)", (now,))
        self.started = self._state('started')

    def _state(self, key):
        row = self.conn.execute('SELECT value FROM omo_event_state WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    def _insert(self, kind, key, payload, now, status):
        self.conn.execute('INSERT OR IGNORE INTO omo_events VALUES(?,?,?,?,?)',
                          (kind, key, now, json.dumps(payload), status))

    def due(self, now, heartbeat):
        with self.conn:
            for key, payload in self.conn.execute("SELECT event_key,payload FROM omo_events WHERE kind='j7' AND status='pending'").fetchall():
                if state := _j7_window(json.loads(payload), now):
                    self.conn.execute("UPDATE omo_events SET status=? WHERE kind='j7' AND event_key=?", (state, key))
        rows = self.conn.execute('''SELECT kind,event_key,seen_at,payload FROM omo_events
                                  WHERE status='pending' ORDER BY seen_at,rowid LIMIT ?''', (EVENT_BATCH,)).fetchall()
        last = self._state('last_cycle')
        if rows:
            earliest = max(rows[0][2], last if last is not None else rows[0][2])
            # A scanner PASS or a followed trader's buy is time-critical; stories and DEX lists can settle a minute.
            settle = SCANNER_DEBOUNCE_S if any(row[0] in FAST_KINDS for row in rows) else DEBOUNCE_S
            if now - earliest < settle:
                return []
            return [dict(json.loads(payload), kind=kind, event_key=key, seen_at=seen)
                    for kind, key, seen, payload in rows]
        if heartbeat and now - (last if last is not None else self.started) >= heartbeat:
            return [dict(kind='heartbeat')]
        return []

    def local(self, cfg, paper, now):
        cut = max(self.started, now - 3600)
        for key, path, read in (('j7', paper.get('j7_db'), _buys), ('story', cfg.get('narrative_db'), _stories),
                                ('scanner', paper.get('desk_db'), _scanner_passes)):
            if not path:
                continue
            try:
                with closing(C.ro(path)) as source:
                    events = read(source, cut, now)
                with self.conn:
                    for event_key, payload in events:
                        state = _j7_window(payload, now) if key == 'j7' else None
                        self._insert(key, event_key, payload, now, state or 'pending')
                        if key == 'j7' and payload.get('watch_until') is not None:
                            self.conn.execute("""UPDATE omo_events SET payload=json_set(payload,'$.watch_until',?),status=?
                                                  WHERE kind='j7' AND event_key=? AND status='pending'
                                                    AND json_type(payload,'$.watch_until') IS NULL""",
                                              (payload['watch_until'], state or 'pending', event_key))
            except (OSError, sqlite3.Error):
                # An unavailable source does not mark anything seen.
                continue

    def dex(self, get, networks, now):
        polls = {}
        for name, endpoint in DEX_SOURCES.items():
            rows, _ = get(S.BASE + endpoint)
            if isinstance(rows, list):
                polls[name] = S._tokens(rows, 30, networks)
        with self.conn:
            for name, tokens in sorted(polls.items(), key=lambda item: self._state(item[0]) is not None):
                priming = self._state(name) is None
                for (chain, key_mint), mint in tokens.items():
                    self._insert('dex', _dex_key(chain, key_mint), dict(network=chain, mint=mint),
                                 now, 'ignored' if priming else 'checking')
                if priming:
                    self.conn.execute('INSERT INTO omo_event_state VALUES(?,?)', (name, now))
            self.conn.execute("UPDATE omo_events SET status='ignored' WHERE status='checking' AND seen_at<?",
                              (now - 900,))

        checks = self.conn.execute("""SELECT event_key,payload FROM omo_events WHERE status='checking'
                                     ORDER BY seen_at,event_key LIMIT 25""").fetchall()
        if not checks:
            return
        tokens = {json.loads(payload)['mint'] for _, payload in checks}
        addresses = ','.join(quote(token, safe='') for token in sorted(tokens))
        doc, _ = get(f'{S.BASE}/latest/dex/tokens/{addresses}')
        if not isinstance(doc, dict) or not isinstance(doc.get('pairs'), list):
            return
        passed = {}
        checked = set()
        for pair in S._pairs(doc):
            network = pair.get('chainId')
            base = pair.get('baseToken')
            mint = base.get('address') if isinstance(base, dict) else None
            if network not in networks or not CH.valid_address(mint):
                continue
            key = _dex_key(network, mint)
            checked.add(key)
            candidate = S.candidate(pair, now, set())
            if candidate and (key not in passed or candidate['liquidity_usd'] > passed[key]['liquidity_usd']):
                passed[key] = candidate
        with self.conn:
            for key, payload in checks:
                match = passed.get(key)
                if match:
                    useful = dict(json.loads(payload), pool=match['pool'], symbol=match['symbol'])
                    self.conn.execute("""UPDATE omo_events SET seen_at=?,payload=?,status='pending'
                                         WHERE kind='dex' AND event_key=?""", (now, json.dumps(useful), key))
                elif key in checked:
                    self.conn.execute("UPDATE omo_events SET status='ignored' WHERE kind='dex' AND event_key=?", (key,))


def _dex_key(network, mint):
    return json.dumps(S._identity(network, mint), separators=(',', ':'))


def _buys(conn, cut, now):
    rows = conn.execute("""SELECT s.signal_id,s.chain,s.token,s.symbol,s.recv_at,s.watch_until
                            FROM j7_signals s JOIN desk_tickets t ON t.ticket_id=s.ticket_id
                            WHERE s.side='buy' AND s.recv_at BETWEEN ? AND ?
                              AND t.stage='hard_filter' AND t.verdict='PASS'
                              AND json_extract(CASE WHEN json_valid(t.inputs_json) THEN t.inputs_json END,
                                               '$.evidence.trader.tier') IN ('armed','watch')
                            ORDER BY s.recv_at LIMIT 1000""", (cut, now)).fetchall()
    return [(sid, dict(network=chain, mint=mint, symbol=symbol, at=at, watch_until=until))
            for sid, chain, mint, symbol, at, until in rows]


def _scanner_passes(conn, cut, now):
    """The collector's own hard-filter PASS tickets (not omo's screen or J7 tickets), newest first in the window."""
    def iso(t):
        return datetime.fromtimestamp(t, timezone.utc).isoformat()
    rows = conn.execute("""SELECT ticket_id,network_id,mint,pool,ts,
                                  json_extract(CASE WHEN json_valid(inputs_json) THEN inputs_json END,'$.evidence.source'),
                                  json_extract(CASE WHEN json_valid(inputs_json) THEN inputs_json END,'$.evidence.discovery.source')
                           FROM desk_tickets WHERE stage='hard_filter' AND verdict='PASS' AND pool IS NOT NULL AND ts BETWEEN ? AND ?
                           ORDER BY id DESC LIMIT 200""", (iso(cut), iso(now))).fetchall()
    out = []
    for ticket, network, mint, pool, ts, source, discovery in rows:
        chain = CH.chain_of(network, network)
        if (not isinstance(ticket, str) or not ticket.startswith(SCANNER_TICKETS) or chain not in CH.GECKO
                or source in ('omo_screen', 'j7') or discovery in ('omo_screen', 'j7')
                or not (CH.valid_address(mint) and CH.valid_address(pool))):
            continue
        try:
            at = datetime.fromisoformat(ts).timestamp()
        except (TypeError, ValueError):
            continue
        out.append((ticket, dict(network=chain, mint=mint, pool=pool, ticket_id=ticket, ticket_at=at, at=at)))
    return out


def _stories(conn, cut, now):
    rows = conn.execute("""SELECT m.network_id,m.mint,m.guess_id,m.matched_at,g.run_id
                            FROM matches m LEFT JOIN guesses g USING(guess_id)
                            WHERE m.source='story' AND m.guesser_state='ok'
                              AND m.match_kind IN ('exact','fuzzy','theme_only') AND m.matched_at BETWEEN ? AND ?
                            ORDER BY m.matched_at LIMIT 1000""", (cut, now)).fetchall()
    return [(json.dumps((network, mint, guess)), dict(network=network, mint=mint, news_id=news_id, at=at))
            for network, mint, guess, at, news_id in rows]


def consume(conn, triggers, at):
    """Commit alongside the cycle row so a crash leaves either both or neither."""
    conn.executemany("UPDATE omo_events SET status='done' WHERE kind=? AND event_key=?",
                     [(trigger['kind'], trigger['event_key']) for trigger in triggers if 'event_key' in trigger])
    conn.execute("""INSERT INTO omo_event_state VALUES('last_cycle',?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (at,))


def requeue_aborted(conn, now):
    """Restore fresh consumed triggers once, unless a newer cycle already claimed them."""
    rows = conn.execute("""SELECT id,payload FROM cycles WHERE at BETWEEN ? AND ?
                           AND json_extract(payload,'$.state')='aborted'
                           AND json_extract(payload,'$.reason')='service_restarted'
                           AND json_extract(payload,'$.triggers_requeued_at') IS NULL
                           ORDER BY id DESC""", (now - 600, now)).fetchall()
    restored = 0
    with conn:
        for cycle_id, raw in rows:
            doc = json.loads(raw)
            for trigger in doc.get('triggers', []):
                kind, key = trigger.get('kind'), trigger.get('event_key')
                seen = trigger.get('seen_at', doc['at'])
                at = trigger.get('at', seen)
                if (kind not in ('j7', 'dex', 'story') or not key
                        or type(at) not in (int, float) or not 0 <= now - at < 600):
                    continue
                newer = conn.execute("""SELECT 1 FROM cycles, json_each(cycles.payload,'$.triggers') AS t
                                        WHERE cycles.id>? AND json_extract(t.value,'$.kind')=?
                                          AND json_extract(t.value,'$.event_key')=? LIMIT 1""",
                                     (cycle_id, kind, key)).fetchone()
                if newer:
                    continue
                if kind == 'j7' and _j7_window(trigger, now) == EXPIRED:
                    conn.execute("UPDATE omo_events SET status=? WHERE kind='j7' AND event_key=? AND status='done'", (EXPIRED, key))
                    continue
                payload = {k: v for k, v in trigger.items() if k not in ('kind', 'event_key', 'seen_at')}
                restored += conn.execute("""INSERT INTO omo_events VALUES(?,?,?,?,'pending')
                    ON CONFLICT(kind,event_key) DO UPDATE SET status='pending' WHERE status='done'""",
                    (kind, key, seen, json.dumps(payload))).rowcount
            conn.execute("UPDATE cycles SET payload=json_set(payload,'$.triggers_requeued_at',?) WHERE id=?",
                         (now, cycle_id))
    return restored
