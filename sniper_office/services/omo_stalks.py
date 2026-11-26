"""Durable exact-pool follow-ups for Omo stalking verdicts."""
import json
import sqlite3

from ..desk import chains as CH
from .omo_screen import _identity

CAP = 8
INTERVAL_S = 150
TTL_S = 3600
SCHEMA = '''
CREATE TABLE IF NOT EXISTS omo_stalk_state(key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS omo_stalks(
    id INTEGER PRIMARY KEY, identity TEXT NOT NULL, state TEXT NOT NULL,
    next_at REAL NOT NULL, expires_at REAL NOT NULL, payload TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS omo_one_active_stalk ON omo_stalks(identity) WHERE state='active';
'''
SYSTEM = """Recheck one exact paper coin. Use only the supplied current sheet and prior verdict.
If the stated invalidation hit or the thesis is broken, return pass and say why.
If fresh evidence confirms the entry condition and the thesis still holds, return buying.
Otherwise return stalking. Unknown market evidence cannot confirm a buy.
Return exactly one complete JSON object. No Markdown or explanation outside it:
{"verdicts":[{"symbol":"exact required label","call":"buying|stalking|pass",
"checks":["observed evidence"],"reason":"why","entry":"entry condition","invalidation":"condition that kills it"}],
"fomo":0}. Use the supplied label exactly. Fomo, 0 to 100, is commentary."""


def _decode(row):
    id, raw = row
    return dict(json.loads(raw), id=id)


def active(conn, now):
    try:
        rows = conn.execute("""SELECT id,payload FROM omo_stalks WHERE state='active' AND expires_at>?
                               ORDER BY next_at,id LIMIT ?""", (now, CAP))
        return [_decode(row) for row in rows]
    except sqlite3.OperationalError as exc:
        if 'no such table' not in str(exc):
            raise
        return []


def due(conn, now):
    return next((row for row in active(conn, now) if row['next_check_at'] <= now), None)


def _new(conn, verdict, at, now):
    base = {k: verdict.get(k) for k in ('network', 'mint', 'pool', 'symbol', 'entry', 'invalidation')}
    if not (CH.valid_chain(base['network']) and CH.valid_address(base['mint']) and CH.valid_address(base['pool'])
            and isinstance(base['entry'], str) and base['entry'].strip()
            and isinstance(base['invalidation'], str) and base['invalidation'].strip()):
        return dict(base, state='refused', last_reason='stalk_exact_pool_or_conditions_missing')
    if at + TTL_S <= now:
        return dict(base, state='expired', last_reason='stalk_expired')
    identity = json.dumps(_identity(base['network'], base['mint']))
    existing = conn.execute("SELECT id,payload FROM omo_stalks WHERE identity=? AND state='active'", (identity,)).fetchone()
    if existing:
        return _decode(existing)
    count = conn.execute("SELECT count(*) FROM omo_stalks WHERE state='active'").fetchone()[0]
    if count >= CAP:
        return dict(base, state='refused', last_reason='stalk_capacity')
    doc = dict(base, state='active', prior_verdict=verdict, started_at=at, expires_at=at + TTL_S,
               next_check_at=at + INTERVAL_S, last_checked_at=None, last_status=None, last_reason=None,
               last_cost_usd=None)
    row = conn.execute("INSERT INTO omo_stalks(identity,state,next_at,expires_at,payload) VALUES(?,'active',?,?,?)",
                       (identity, doc['next_check_at'], doc['expires_at'], json.dumps(doc)))
    return dict(doc, id=row.lastrowid)


def _update(conn, id, cycle):
    row = conn.execute("SELECT id,payload FROM omo_stalks WHERE id=? AND state='active'", (id,)).fetchone()
    if not row:
        return None
    stalk = _decode(row)
    newest = next(iter(cycle.get('verdicts', [])), None)
    order = next(iter(cycle.get('orders', [])), {})
    status = newest['status'] if newest else cycle['state']
    state = ('passed' if status == 'pass' else 'ordered' if order.get('state') in ('queued', 'duplicate')
             else 'active')
    at = cycle['at']
    stalk.update(state=state, last_checked_at=at, next_check_at=at + INTERVAL_S, last_status=status,
                 last_reason=order.get('reason') or (newest or {}).get('reason') or cycle.get('reason'),
                 last_cost_usd=cycle.get('cost_usd'))
    if newest and status in ('buying', 'stalking', 'pass'):
        stalk['prior_verdict'] = newest
    conn.execute('UPDATE omo_stalks SET state=?,next_at=?,payload=? WHERE id=?',
                 (state, stalk['next_check_at'], json.dumps(stalk), id))
    return stalk


def sync(conn, now):
    cursor = conn.execute("SELECT value FROM omo_stalk_state WHERE key='last_cycle'").fetchone()
    with conn:
        conn.execute("UPDATE omo_stalks SET state='expired' WHERE state='active' AND expires_at<=?", (now,))
        rows = conn.execute('SELECT id,payload FROM cycles WHERE id>? AND at>=? ORDER BY id LIMIT 100',
                            (cursor[0] if cursor else 0, now - TTL_S)).fetchall()
        for cycle_id, raw in rows:
            cycle = json.loads(raw)
            if cycle['state'] == 'running':
                break
            trigger = next((t for t in cycle.get('triggers', []) if t.get('kind') == 'stalk'), None)
            if trigger:
                result = _update(conn, trigger['stalk_id'], cycle)
                updates = [result] if result else []
            elif cycle['state'] == 'completed':
                updates = [_new(conn, v, cycle['completed_at'], now) for v in cycle.get('verdicts', [])
                           if v['status'] == 'stalking']
            else:
                updates = []
            if updates:
                cycle['stalk_updates'] = [{k: v for k, v in row.items() if k != 'prior_verdict'} for row in updates]
                conn.execute('UPDATE cycles SET payload=? WHERE id=?', (json.dumps(cycle), cycle_id))
            conn.execute("""INSERT INTO omo_stalk_state VALUES('last_cycle',?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (cycle_id,))
