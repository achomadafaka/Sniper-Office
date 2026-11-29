"""Bounded per-token decision history from the Omo journal."""
from contextlib import ExitStack, closing
import json
import math
import sqlite3

from ..desk import chains as CH
from ..markets import common as C
from .omo_misses import THESIS_HORIZONS, _finite_positive as _positive

RETENTION = 90 * 86400
KEEP = 5
SCHEMA = '''
CREATE TABLE IF NOT EXISTS omo_dossiers(
    network TEXT NOT NULL, mint TEXT NOT NULL, cycle_id INTEGER NOT NULL,
    at REAL NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(network,mint,cycle_id)
);
CREATE INDEX IF NOT EXISTS omo_dossiers_at ON omo_dossiers(at);
CREATE TABLE IF NOT EXISTS omo_dossier_cursor(last_cycle INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS omo_dossier_cycles_at ON cycles(at);
'''


def _identity(row):
    network, mint = row.get('network'), row.get('mint')
    if isinstance(mint, str) and mint.startswith('0X'):
        mint = '0x' + mint[2:]
        if not CH.EVM_ADDRESS.fullmatch(mint):
            return None
    if CH.valid_chain(network) and CH.valid_address(mint):
        return network, mint.lower() if mint.startswith('0x') and '::' not in mint else mint
    return None


def observation(market):
    flow = market.get('flow') or {}
    volume = flow.get('volume_usd')
    trades = (flow.get('txns') or {}).get('h1') or {}
    return dict(price_at=market.get('market_fetched_at'), price_usd=market.get('price_usd'),
                flow=dict(volume_1h_usd=volume.get('h1') if isinstance(volume, dict) else None,
                          buys_1h=trades.get('buys'), sells_1h=trades.get('sells')))


def _store(conn, cycle):
    observations = {_identity(row): row for row in cycle.get('candidate_observations', [])}
    orders = {_identity(row): row for row in cycle.get('orders', [])}
    for identity, current in observations.items():
        if not identity:
            continue
        for cycle_id, raw in conn.execute('SELECT cycle_id,payload FROM omo_dossiers WHERE network=? AND mint=?',
                                          identity).fetchall():
            entry = json.loads(raw)
            later = _later(entry, current, current.get('pool'), cycle.get('completed_at') or cycle['at'])
            if later:
                entry['later'] = later
                conn.execute('UPDATE omo_dossiers SET payload=? WHERE network=? AND mint=? AND cycle_id=?',
                             (json.dumps(entry), *identity, cycle_id))

    for verdict in cycle.get('verdicts', []):
        identity = _identity(verdict)
        if not identity:
            continue
        entry = {key: verdict.get(key) for key in ('status', 'reason', 'entry', 'invalidation', 'pool')}
        entry.update({key: verdict[key] for key in ('my_thesis', 'thesis_checks', 'thesis_inherited') if key in verdict})
        evidence = observations.get(identity, {})
        entry.update(at=cycle.get('completed_at') or cycle['at'], cycle_id=cycle['id'],
                     market={key: evidence[key] for key in ('price_at', 'price_usd', 'flow') if key in evidence})
        if identity in orders:
            entry['order'] = {key: orders[identity].get(key) for key in ('state', 'reason', 'request_id')}
        conn.execute('INSERT OR IGNORE INTO omo_dossiers VALUES(?,?,?,?,?)',
                     (*identity, cycle['id'], entry['at'], json.dumps(entry)))
        conn.execute('''DELETE FROM omo_dossiers WHERE network=? AND mint=? AND cycle_id NOT IN
                        (SELECT cycle_id FROM omo_dossiers WHERE network=? AND mint=?
                         ORDER BY cycle_id DESC LIMIT ?)''', (*identity, *identity, KEEP))


def sync(conn, now):
    """Index terminal journal rows incrementally, including the pre-dossier history."""
    cursor = conn.execute('SELECT last_cycle FROM omo_dossier_cursor').fetchone()
    last = cursor[0] if cursor else 0
    with conn:
        conn.execute('DELETE FROM omo_dossiers WHERE at<?', (now - RETENTION,))
        rows = conn.execute('SELECT id, payload FROM cycles WHERE id>? AND at>=? ORDER BY id LIMIT 500',
                            (last, now - RETENTION)).fetchall()
        for cycle_id, raw in rows:
            cycle = json.loads(raw)
            if cycle.get('state') == 'running':
                break
            _store(conn, cycle)
            last = cycle_id
        conn.execute('DELETE FROM omo_dossier_cursor')
        conn.execute('INSERT INTO omo_dossier_cursor VALUES(?)', (last,))


def _later(entry, current, pool, now):
    before = entry['market']
    observed = current.get('price_at')
    if (CH.same_address(entry['pool'], pool) and _positive(observed)
            and max(entry['at'], (entry.get('later') or {}).get('price_at') or 0) < observed <= now):
        later = dict(current)
        for field, base, mark in (
            ('return_pct', before.get('price_usd'), current.get('price_usd')),
            ('volume_1h_change_pct', (before.get('flow') or {}).get('volume_1h_usd'),
             (current.get('flow') or {}).get('volume_1h_usd')),
        ):
            if _positive(base) and type(mark) in (int, float) and math.isfinite(mark) and mark >= 0:
                change = (mark / base - 1) * 100
                if math.isfinite(change):
                    later[field] = change
        return later
    return None


def _selected_horizon(entry):
    thesis = entry.get('my_thesis') or {}
    horizon = thesis.get('horizon_min')
    if thesis.get('state') == 'valid' and not entry.get('thesis_inherited') and type(horizon) is int:
        return THESIS_HORIZONS.get(horizon)


def _price_outcome(entry, review, now):
    marks = {}
    horizons = [('15m', '15m', 900), ('60m', '1h', 3600)]
    if (selected := _selected_horizon(entry)) in ('4h', '24h'):
        horizons.append((selected, selected, entry['my_thesis']['horizon_min'] * 60))
    for label, key, delay in horizons:
        mark = (review or {}).get('marks', {}).get(key, {})
        at = mark.get('at')
        value = mark.get('return_pct')
        if at is not None and at <= now and value is not None:
            marks[label] = dict(return_pct=value, reason=None)
            continue
        reason = ('exact_pool_unavailable' if not entry.get('pool') else
                  'horizon_pending' if now < entry['at'] + delay else
                  mark.get('reason') or ('baseline_price_missing' if at is not None and at <= now else
                                         'mark_pending' if mark else 'review_unavailable'))
        marks[label] = dict(return_pct=None, reason=reason)
    return marks


def _thesis_grade(entry, outcome, review, now):
    """Grade observable price and gate evidence. Neither identifies the cause of a move."""
    thesis = entry['my_thesis']
    horizon = thesis.get('horizon_min')
    marks = {}
    for key, mark in outcome['price_change_pct'].items():
        change = mark['return_pct']
        direction = None if change is None else 'up' if change > 0 else 'down' if change < 0 else 'flat'
        marks[key] = dict(mark, direction=direction)
    horizon_mark = {15: '15m', 60: '60m'}.get(horizon) if type(horizon) is int else None
    selected = _selected_horizon(entry)
    if selected in ('4h', '24h'):
        horizon_mark = selected
    if entry.get('thesis_inherited'):
        horizon_mark = None
    grade = dict(horizon_min=horizon, horizon_mark=horizon_mark, marks=marks, gate=outcome.get('order'),
                 reason=None if horizon_mark else 'no_exact_horizon_mark', causal_claim='not_assessed')
    if entry.get('thesis_inherited'):
        grade.update(reason='no_new_forecast', prediction=dict(state='inherited', reason='no_new_forecast'))
    elif thesis.get('state') == 'invalid':
        grade['prediction'] = dict(state='invalid', reason=thesis.get('reason'))
    elif selected:
        mark = (review or {}).get('marks', {}).get(selected, {})
        at = mark.get('at')
        price = mark.get('price_usd') if at is not None and at <= now else None
        if _positive(price) and _positive(entry_price := thesis.get('entry_price_usd')):
            target, stop = thesis.get('target_price_usd'), thesis.get('stop_price_usd')
            change = (price / entry_price - 1) * 100
            grade['prediction'] = dict(state='observed', observed_price_usd=price,
                                       return_pct=change if math.isfinite(change) else None,
                                       target_price_reached=price >= target if _positive(target) else None,
                                       stop_price_reached=price <= stop if _positive(stop) else None)
            if _positive(thesis.get('target_mcap_usd')):
                grade['prediction'].update(target_mcap_reached=None, target_mcap_reason='market_cap_observation_unavailable')
        else:
            grade['prediction'] = dict(state='unavailable', reason=marks[horizon_mark]['reason'])
    return grade


def _order_outcome(entry, ledger, now):
    order = entry.get('order') or {}
    state, reason = order.get('state', 'unknown'), order.get('reason', 'order_receipt_missing')
    if state == 'queued':
        reason = 'awaiting_fill_receipt' if ledger is not None else 'paper_ledger_unavailable'
        if ledger is not None and order.get('request_id'):
            try:
                row = ledger.execute("""SELECT outcome,reason FROM request_outcomes
                                        WHERE request_id=? AND kind='order' AND at<=?""",
                                     (order['request_id'], now)).fetchone()
                if row:
                    state, reason = row
            except sqlite3.Error:
                reason = 'paper_ledger_unavailable'
    prefix, _, rule = (reason or '').partition(':')
    gate = (rule if prefix in ('omo_gate', 'rug_rail', 'rug_check_unknown', 'kill') else
            'blacklist' if prefix == 'blacklisted' else reason) if state == 'refused' else None
    return dict(state=state, reason=reason, rule=gate)


def _stalk_outcome(conn, entry, identity, now):
    row = conn.execute('SELECT payload FROM cycles WHERE id=?', (entry['cycle_id'],)).fetchone()
    cycle = json.loads(row[0]) if row else {}
    stalk = next((x for x in cycle.get('stalk_updates', [])
                  if _identity(x) == identity and CH.same_address(x.get('pool'), entry.get('pool'))
                  and x.get('entry') == entry.get('entry')), {})
    if not stalk.get('id') or not stalk.get('expires_at'):
        return dict(entry_hit=None, reason=stalk.get('last_reason') or 'stalk_receipt_missing')
    expires = stalk['expires_at']
    checked = False
    for raw, in conn.execute("""SELECT c.payload FROM cycles c
                                 WHERE c.id>? AND c.at BETWEEN ? AND ? AND EXISTS (
                                     SELECT 1 FROM json_each(c.payload,'$.triggers') t
                                     WHERE json_extract(t.value,'$.kind')='stalk'
                                     AND json_extract(t.value,'$.stalk_id')=?)
                                 ORDER BY c.id""",
                             (entry['cycle_id'], entry['at'], min(now, expires), stalk['id'])):
        check = json.loads(raw)
        if check.get('state') != 'completed' or (check.get('completed_at') or check['at']) > min(now, expires):
            continue
        verdict = next((v for v in check.get('verdicts', [])
                        if _identity(v) == identity and CH.same_address(v.get('pool'), entry.get('pool'))), {})
        status = verdict.get('status')
        if status == 'buying':
            return dict(entry_hit=True, reason='buying_call', cycle_id=check['id'])
        if status == 'pass':
            return dict(entry_hit=False, reason='stalk_closed_without_buying')
        checked |= status == 'stalking'
    if now < expires:
        return dict(entry_hit=None, reason='stalk_pending')
    return dict(entry_hit=False if checked else None,
                reason='no_buying_observed_before_expiry' if checked else 'no_graded_stalk_check')


def read(conn, candidates, now, *, ledger_db=None):
    with ExitStack() as stack:
        ledger = None
        if ledger_db:
            try:
                ledger = stack.enter_context(closing(C.ro(ledger_db)))
            except (OSError, sqlite3.Error):
                pass
        return _read(conn, candidates, now, ledger)


def _read(conn, candidates, now, ledger):
    dossiers = []
    for candidate in candidates:
        identity = _identity(candidate)
        if not identity:
            continue
        current = observation(candidate.get('market') or {})
        calls = []
        for raw, review in conn.execute('''SELECT d.payload, r.payload FROM omo_dossiers d
                                           LEFT JOIN omo_reviews r ON r.cycle_id=d.cycle_id
                                           AND r.network=d.network AND (r.mint=? OR
                                               (substr(d.mint,1,2)='0x' AND instr(d.mint,'::')=0
                                                AND lower(r.mint)=d.mint))
                                           WHERE d.network=? AND d.mint=? AND d.at BETWEEN ? AND ?
                                           ORDER BY d.cycle_id DESC LIMIT ?''',
                                        (candidate['mint'], *identity, now - RETENTION, now, KEEP)):
            entry = json.loads(raw)
            later = _later(entry, current, candidate.get('pool'), now)
            if later:
                entry['later'] = later
            payload = json.loads(review) if review else None
            if payload and not CH.same_address(entry.get('pool'), payload.get('pool')):
                payload = None
            if payload:
                marks = {key: mark['return_pct'] for key, mark in payload['marks'].items()
                         if mark.get('at') is not None and mark['at'] <= now and mark.get('return_pct') is not None}
                if marks:
                    entry['review_returns_pct'] = marks
            outcome = dict(price_change_pct=_price_outcome(entry, payload, now))
            if entry['status'] == 'buying':
                outcome['order'] = _order_outcome(entry, ledger, now)
            elif entry['status'] == 'stalking':
                outcome['stalk'] = _stalk_outcome(conn, entry, identity, now)
            if entry.get('my_thesis'):
                outcome['thesis_grade'] = _thesis_grade(entry, outcome, payload, now)
            entry['outcome'] = outcome
            calls.append(entry)
        if calls:
            dossiers.append(dict(network=identity[0], mint=identity[1], calls=calls))
    return dossiers
