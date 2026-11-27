"""Durable exact-pool follow-ups for Omo stalking verdicts."""
import json
import sqlite3

from ..desk import chains as CH, omo as OMO, paper as P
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
CREATE TABLE IF NOT EXISTS omo_trigger_checks(id INTEGER PRIMARY KEY, stalk_id INTEGER NOT NULL, at REAL NOT NULL,
    kind TEXT NOT NULL, value REAL NOT NULL, observed REAL, outcome TEXT NOT NULL, reason TEXT);
CREATE INDEX IF NOT EXISTS omo_trigger_checks_at ON omo_trigger_checks(at);
'''
TRIGGER_BOUNDS = dict(price_below=(1e-18, 1e9), price_above=(1e-18, 1e9), buyers_lead_5m=(1, 10), volume_up_1h=(1, 1e12))
MAX_SNAPSHOT_AGE_S = 120   # mark_max_age_s: an older or other-pool read is not_checked, never fired
RECEIPT_EVERY_S = 60       # an unchanged outcome is receipted at most once a minute
RECEIPT_KEEP_S = 7 * 86400
# Reads: one exact-pool DexScreener read per armed stalk per loop, so at most CAP per loop, paced per host by feed.Net.

SYSTEM = """Recheck one exact paper coin. Use only the supplied current sheet and prior verdict.
Judge the trade from current evidence. Apply current unresolved blocking refusals.
Treat market.thesis_facts as sampled observations. "At least" marks incomplete coverage.
A confirmed empty board shows state, fetched_at and sample_size 0.
Reassess any prior entry or invalidation marked retired using the fresh sheet.
If the stated invalidation hit or the thesis is broken, return pass and say why.
If fresh evidence confirms the entry condition and the thesis still holds, return buying.
Return stalking only with a valid trigger for an entry condition that is still pending. Supply
trigger.kind, trigger.value and trigger.within_min (1–60). Use price_below or price_above (USD),
buyers_lead_5m (buys/sells multiple 1–10), or volume_up_1h (USD). Supply cancel in the same shape
if the invalidation is machine-checkable. If no valid trigger is supported, return pass and say why.
The host also requires 1h buys above sells, live hourly volume, sufficient liquidity, and public
presence under the Omo entry gate. A 5m lead alone cannot buy. The order is refused if a gate fails.
Unknown market evidence cannot confirm a buy.
If a chart is attached for the required label, cite the 1m/5m shape, base or breakout, and volume
in your checks. Exact prices, levels and volume must come from supplied text fields, not the image.
Include my_thesis with claim, catalyst (null when unknown), horizon_min (15, 60, 240 or 1440), and proves_wrong.
Set numeric target_price_usd or target_mcap_usd above the supplied entry in the matching unit,
target_basis from a peer comparison, liquidity depth or narrative stage, and a positive stop_price_usd
below the supplied entry price. Use null for unsupported levels or basis. These are forecasts only.
For outside claims include at most four thesis_checks: source (supplied handle or fomo), claim,
status (verified, refuted, or uncheckable), and evidence (supplied field or number, or null).
Use [] when there are no outside claims. Check claims only against supplied evidence.
Return exactly one complete JSON object. No Markdown or explanation outside it:
{"verdicts":[{"symbol":"exact required label","call":"buying|stalking|pass",
"checks":["observed evidence"],"my_thesis":{"claim":"why it runs or stalls","catalyst":null,"horizon_min":15,"proves_wrong":"observable falsifier","target_price_usd":null,"target_mcap_usd":null,"target_basis":null,"stop_price_usd":null},"thesis_checks":[],"reason":"why","entry":"entry condition","invalidation":"condition that kills it","trigger":null,"cancel":null}]}.
Use the supplied label exactly."""


def valid_trigger(raw):
    """A machine-checkable stalk condition (trigger or cancel), normalized, or None when absent or invalid."""
    kind = raw.get('kind') if isinstance(raw, dict) else None
    if not isinstance(kind, str) or kind not in TRIGGER_BOUNDS:
        return None
    low, high = TRIGGER_BOUNDS[kind]
    value, within = raw.get('value'), raw.get('within_min', 60)
    if type(value) not in (int, float) or not low <= value <= high or type(within) not in (int, float) or not 1 <= within <= 60:
        return None
    return dict(kind=kind, value=float(value), within_min=float(within))


def observe(condition, snap):
    """(true, observed number, reason) from one exact-pool snapshot. An unknown number is never true."""
    kind, value = condition['kind'], condition['value']
    if kind in ('price_below', 'price_above'):
        price = snap.get('price_usd')
        if type(price) not in (int, float):
            return False, None, 'price_unknown'
        return (price <= value if kind == 'price_below' else price >= value), price, None
    if kind == 'buyers_lead_5m':
        m5 = (snap.get('txns') or {}).get('m5') or {}
        buys, sells = m5.get('buys'), m5.get('sells')
        if type(buys) not in (int, float) or type(sells) not in (int, float):
            return False, None, 'txns_unknown'
        return buys >= 3 and buys > sells * value, buys / max(sells, 1), None
    volume = (snap.get('volume_usd') or {}).get('h1')
    if type(volume) not in (int, float):
        return False, None, 'volume_unknown'
    return volume >= value, volume, None


def _entry_gate_wait(snap, now):
    """Hourly buy pressure is required; other market rules wait when observed failing."""
    if not snap.get('listed_links') and snap.get('presence_state') != 'known':
        # An empty pair profile leaves the token-level fallback to the normal order path.
        snap = dict(snap, presence_state='unknown')
    for rule in OMO.entry_rules(P.omo_inputs(snap, now)):
        if rule['pass']:
            continue
        if rule['detail'] != 'unknown':
            return 'omo_gate:' + rule['id']
        if rule['id'] == 'buy_pressure':
            return 'omo_gate_unknown:buy_pressure'
    return None


def check(stalk, snap, fetched_at, now):
    """(outcome, observed, reason): not_checked | cancelled | trigger_invalid | fired | waiting.
    The cancel is checked before the trigger. The first good read is the baseline: a trigger or cancel already true
    there is invalid (a stale or mistyped number would otherwise buy at once), and the stalk returns to model rechecks.
    A trigger blocked by the market entry gate stays armed until the same fresh snapshot satisfies both."""
    if (not snap or type(fetched_at) not in (int, float) or not 0 <= now - fetched_at <= MAX_SNAPSHOT_AGE_S
            or not CH.same_address(snap.get('pair'), stalk['pool'])):
        return 'not_checked', None, 'snapshot_stale_or_other_pool'
    cancel = stalk.get('cancel')
    cancelled, seen, why = observe(cancel, snap) if cancel else (False, None, None)
    fired, observed, reason = observe(stalk['trigger'], snap)
    gate_wait = _entry_gate_wait(snap, now)
    if stalk.get('baseline') is None:
        stalk['baseline'] = dict(at=now, price_usd=snap.get('price_usd'), volume_h1_usd=(snap.get('volume_usd') or {}).get('h1'),
                                 entry_gate_wait=gate_wait)
        if cancelled or fired and not gate_wait:
            return 'trigger_invalid', observed, 'already_true_at_baseline:' + ('cancel' if cancelled else 'trigger')
    if cancelled:
        return 'cancelled', seen, 'cancel:' + cancel['kind']
    if fired and gate_wait:
        return 'waiting', observed, gate_wait
    return ('fired' if fired else 'waiting'), observed, reason


def armed(conn, now):
    """Active stalks with a host trigger whose next check is due (at most CAP)."""
    return [row for row in active(conn, now) if row.get('trigger') and row['next_check_at'] <= now]


def record(conn, stalk, now, outcome, observed, reason, poll_s):
    """Apply one host check to the stalk and receipt it (on a change of outcome, else at most once a minute)."""
    trigger = stalk['trigger']
    last = stalk.get('last_trigger_check') or {}
    with conn:
        if last.get('outcome') != outcome or last.get('reason') != reason or now - (last.get('receipt_at') or 0) >= RECEIPT_EVERY_S:
            conn.execute('INSERT INTO omo_trigger_checks(stalk_id,at,kind,value,observed,outcome,reason) VALUES(?,?,?,?,?,?,?)',
                         (stalk['id'], now, trigger['kind'], trigger['value'], observed, outcome, reason))
            conn.execute('DELETE FROM omo_trigger_checks WHERE at<?', (now - RECEIPT_KEEP_S,))
            last = dict(receipt_at=now)
        stalk['last_trigger_check'] = dict(last, at=now, outcome=outcome, observed=observed, reason=reason)
        stalk['next_check_at'] = now + poll_s
        if outcome == 'cancelled':
            stalk.update(state='passed', last_status='pass', last_reason=reason)
        elif outcome == 'trigger_invalid':
            stalk.update(trigger=None, last_reason='trigger_invalid:' + reason)
        _save(conn, stalk)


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
    """The next stalk the model rechecks. A stalk with a host trigger is not model-checked: the host polls it."""
    return next((row for row in active(conn, now) if not row.get('trigger') and row['next_check_at'] <= now), None)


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
        stalk = _decode(existing)
        if CH.same_address(stalk['pool'], verdict['pool']) and _arm(stalk, verdict, at):
            _save(conn, stalk)
        return stalk
    count = conn.execute("SELECT count(*) FROM omo_stalks WHERE state='active'").fetchone()[0]
    if count >= CAP:
        return dict(base, state='refused', last_reason='stalk_capacity')
    trigger = valid_trigger(verdict.get('trigger'))
    cancel = valid_trigger(verdict.get('cancel')) if trigger else None
    ttl = min(TTL_S, trigger['within_min'] * 60) if trigger else TTL_S
    doc = dict(base, state='active', prior_verdict=verdict, started_at=at, expires_at=at + ttl, trigger=trigger, cancel=cancel, baseline=None,
               next_check_at=at if trigger else at + INTERVAL_S, last_checked_at=None, last_status=None, last_reason=None,
               last_cost_usd=None, gate_refusals={})
    row = conn.execute("INSERT INTO omo_stalks(identity,state,next_at,expires_at,payload) VALUES(?,'active',?,?,?)",
                       (identity, doc['next_check_at'], doc['expires_at'], json.dumps(doc)))
    return dict(doc, id=row.lastrowid)


def _refusal(order, cycle_id, counts):
    if order.get('state') != 'refused':
        return None
    why = order.get('reason') or ''
    if why == 'omo_gate:crowd_heat':
        return None  # Retired gate. Its original order receipt remains in the journal.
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
    conn.execute('UPDATE omo_stalks SET state=?,next_at=?,expires_at=?,payload=? WHERE id=?',
                 (stalk['state'], stalk['next_check_at'], stalk['expires_at'], json.dumps(stalk), stalk['id']))


def _arm(stalk, verdict, at):
    """Switch a legacy prose stalk on the same pool to host checks without extending it."""
    if stalk.get('trigger') or not (trigger := valid_trigger(verdict.get('trigger'))) or at >= stalk['expires_at']:
        return False
    stalk.update(trigger=trigger, cancel=valid_trigger(verdict.get('cancel')), baseline=None,
                 expires_at=min(stalk['expires_at'], at + trigger['within_min'] * 60), next_check_at=at,
                 prior_verdict=verdict, entry=verdict.get('entry') or stalk['entry'],
                 invalidation=verdict.get('invalidation') or stalk['invalidation'])
    return True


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
    if newest and status == 'stalking' and CH.same_address(stalk['pool'], newest.get('pool')):
        _arm(stalk, newest, cycle.get('completed_at') or at)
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
