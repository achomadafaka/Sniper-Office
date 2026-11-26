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
Use market.crowd_heat.score as the current host gate reading. If the host score
is unknown, outside 25–90, or the prior gate refusal remains unresolved, do not return buying.
An explicitly unsupported network has no crowd-heat gate. Never substitute your fomo commentary for the host score.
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
               last_cost_usd=None, gate_refusals={})
    row = conn.execute("INSERT INTO omo_stalks(identity,state,next_at,expires_at,payload) VALUES(?,'active',?,?,?)",
                       (identity, doc['next_check_at'], doc['expires_at'], json.dumps(doc)))
    return dict(doc, id=row.lastrowid)


def _refusal(order, cycle_id, counts):
    if order.get('state') != 'refused':
        return None
    why = order.get('reason') or ''
    kind, sep, rule = why.partition(':')
    if not sep or not rule or kind not in ('omo_gate', 'rug_rail', 'rug_check_unknown', 'blacklisted', 'kill'):
        return None
    if kind == 'blacklisted':
        rule = 'blacklist'
    rules = order.get('rules') or order.get('gate_results') or ()
    detail = next((r.get('detail') for r in rules
                   if r.get('id') == rule and r.get('pass') is False), None)
    counts[rule] = counts.get(rule, 0) + 1
    return dict(rule_id=rule, detail=detail or why, reason=why, count=counts[rule], cycle_id=cycle_id)


def _close_refused(stalk, receipt):
    stalk.update(state='passed', last_status='pass', last_gate_refusal=receipt,
                 last_reason='repeated_gate_refusal:' + receipt['rule_id'])


def _save(conn, stalk):
    conn.execute('UPDATE omo_stalks SET state=?,next_at=?,payload=? WHERE id=?',
                 (stalk['state'], stalk['next_check_at'], json.dumps(stalk), stalk['id']))


def _restore_refusals(conn, now, last_cycle):
    """Seed already-active stalks once from their recorded order receipts."""
    for stalk in active(conn, now):
        if 'gate_refusals' in stalk:
            continue
        rows = conn.execute("""SELECT c.payload FROM cycles c
                               WHERE c.id<=? AND c.at>=? AND EXISTS (
                                 SELECT 1 FROM json_each(c.payload,'$.triggers') t
                                 WHERE json_extract(t.value,'$.kind')='stalk'
                                   AND json_extract(t.value,'$.stalk_id')=?)
                               ORDER BY c.id""", (last_cycle, stalk['started_at'], stalk['id'])).fetchall()
        counts = stalk['gate_refusals'] = {}
        repeated = None
        for raw, in rows:
            cycle = json.loads(raw)
            receipt = _refusal(next(iter(cycle.get('orders', [])), {}), cycle['id'], counts)
            if receipt:
                stalk['last_gate_refusal'] = receipt
                if receipt['count'] >= 2:
                    repeated = cycle, receipt
        if repeated:
            cycle, receipt = repeated
            _close_refused(stalk, receipt)
            _record_updates(conn, cycle, [stalk])
        _save(conn, stalk)


def _record_updates(conn, cycle, updates):
    cycle['stalk_updates'] = [{k: v for k, v in row.items() if k != 'prior_verdict'} for row in updates]
    conn.execute('UPDATE cycles SET payload=? WHERE id=?', (json.dumps(cycle), cycle['id']))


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
    receipt = _refusal(order, cycle['id'], stalk.setdefault('gate_refusals', {}))
    if receipt:
        stalk['last_gate_refusal'] = receipt
        if receipt['count'] >= 2:
            _close_refused(stalk, receipt)
    _save(conn, stalk)
    return stalk


def sync(conn, now):
    cursor = conn.execute("SELECT value FROM omo_stalk_state WHERE key='last_cycle'").fetchone()
    last = cursor[0] if cursor else 0
    with conn:
        conn.execute("UPDATE omo_stalks SET state='expired' WHERE state='active' AND expires_at<=?", (now,))
        _restore_refusals(conn, now, last)
        rows = conn.execute('SELECT id,payload FROM cycles WHERE id>? AND at>=? ORDER BY id LIMIT 100',
                            (last, now - TTL_S)).fetchall()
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
                _record_updates(conn, cycle, updates)
            conn.execute("""INSERT INTO omo_stalk_state VALUES('last_cycle',?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (cycle_id,))
