"""Read persisted Investor events and publish admission independent of model wakes.

V1 retains terminal queue items and their source keys for deduplication and audit.
"""

import argparse
from contextlib import ExitStack, closing, contextmanager
from decimal import Decimal
import json
import logging
import math
from pathlib import Path
import sqlite3
import sys
import time

from .. import host_guard, ledger_voids, quota_measurement
from ..desk import chains, filler
from ..store import write_transaction
from . import common, invest_auth, invest_queue as Q, invest_receipts as R, invest_thesis as T, invest_traders as TR
from .omo_dossiers import _identity


LOG = logging.getLogger(__name__)
BOOK = 'omo-invest'
BATCH = 500
MARK_MAX_AGE_S = 120
MARK_GAP_S = 3600
WATCH_S = 86400
REVIEW_S = 14400
BACKFILL_S = 21600
BACKFILL_LIMIT = 20
URGENT_BUY_USD = 200
URGENT_BUY_MAX_LAG_S = 30 * 60
MOVE_PCT = 30
_HEALTH = 'health_check'
_TARGETED = 'targeted_investigation'
_FULL = 'full_reassessment'
_READ_ERRORS = (sqlite3.Error, OSError, ValueError, TypeError, LookupError, AttributeError, OverflowError, RecursionError)
_ORDER_FIELDS = ('order_id', 'network', 'mint', 'pool', 'filled_at', 'entry_price_usd', 'state')
_OUTCOME_FIELDS = ('n_ticks', 'first_lag_s', 'window_s', 'first_price', 'last_price',
                   'ret_pct', 'max_up_pct', 'max_dn_pct')
_J7_SIGNALS = '''SELECT rowid,trader_id,recv_at,signal_id,chain,token,side,trade_at,j7_at,watch_until,usd
                 FROM j7_signals'''
_PENDING = '''CREATE TABLE IF NOT EXISTS invest_j7_outcomes_pending(
    signal_id TEXT PRIMARY KEY, observation_id NOT NULL, trader_id TEXT NOT NULL,
    network TEXT NOT NULL, mint TEXT NOT NULL, due_at REAL NOT NULL, checked_at REAL NOT NULL)'''
_MAX_REAL = sys.float_info.max
_MARKS = '''SELECT id,at,price_usd,value_usd FROM marks
            WHERE order_id=? AND at>=? AND at<=? AND reason IS NULL
            AND price_usd>0 AND price_usd<=? AND value_usd>=0 AND value_usd<=?'''


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _time(value):
    return _number(value) and value >= 0


def _id(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() and bool(value.strip())


def _scope(network, mint):
    return _identity(dict(network=network, mint=mint))


def _source_key(kind, *parts):
    return ':'.join((kind, *(str(value) for value in parts)))


def _stable_time(at):
    return str(float(at))


def _json_value(raw, expected):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, expected) else None


def _list(value):
    return value if isinstance(value, list) else ()


def _enq(conn, kind, key, priority, tier, scope, refs, now, due_at):
    return int(Q.enqueue(conn, source_key=key, kind=kind, priority=priority, tier=tier, network=scope[0],
                         mint=scope[1], refs=refs, now=now, due_at=due_at) is not None)


def _recent_orders(ledger):
    active = ledger_voids.active_orders(ledger)
    rows = ledger.execute("""SELECT o.order_id,o.network_id,o.mint,o.pool,o.filled_at,o.entry_price_usd,o.state
                             FROM orders o WHERE o.book_id=? AND o.state='open' AND """ + active, (BOOK,))
    return [dict(zip(_ORDER_FIELDS, row)) for row in rows]


def _last_mark(ledger, order_id, filled_at, now):
    """A mark belongs to the immutable order's exact pool and carries a usable exit valuation."""
    rows = ledger.execute(_MARKS + ' ORDER BY at DESC,id DESC LIMIT 1',
                          (order_id, filled_at, now, _MAX_REAL, _MAX_REAL)).fetchone()
    if rows and all(map(_number, rows)):
        return dict(zip(('id', 'at', 'price_usd', 'value_usd'), rows))
    return None


def _gap(order_id, filled_at, mark, now):
    last_at = mark['at'] if mark else None
    since = last_at if last_at is not None else filled_at
    if now - since > MARK_GAP_S:
        return dict(order_id=order_id, last_valid_mark_at=last_at, gap_s=now-since)
    return None


def own_pool_mark_gap(ledger_ro, order, now):
    """The shared P2/scorecard rule. Return gap details for an open order, or None."""
    order = dict(order)
    filled_at, order_id = order.get('filled_at'), order.get('order_id')
    if (order.get('state') != 'open' or not _id(order_id) or not _time(filled_at)
            or not chains.valid_address(order.get('pool')) or not _time(now) or filled_at > now):
        return None
    return _gap(order_id, filled_at, _last_mark(ledger_ro, order_id, filled_at, now), now)


def _latest_theses(conn, now):
    T.ensure_schema(conn)
    rows = conn.execute('''SELECT t.network,t.mint,t.seq,t.at,t.action,t.doc FROM invest_theses t
                           WHERE t.at<=? AND t.seq=(
                             SELECT max(p.seq) FROM invest_theses p
                             WHERE p.network=t.network AND p.mint=t.mint AND p.at<=?)
                           ORDER BY t.network,t.mint''', (now, now))
    return {(network, mint): dict(seq=seq, at=at, action=action, doc=doc)
            for network, mint, seq, at, action, raw in rows if (doc := _json_value(raw, dict)) is not None}


def _j7_event(conn, row, held, now, *, urgent_buy_usd=None):
    _, trader_id, received, signal_id, network, mint, side, trade, relayed, window, usd = row
    scope = _scope(network, mint)
    if scope is None or not _id(signal_id) or not _time(received) or side not in ('buy', 'sell', 'thesis'):
        return 0
    at = next((t for t in (trade, relayed, received) if _time(t) and t <= received), received)
    base = TR.observe(conn, trader_id=trader_id, network=scope[0], mint=scope[1], kind=side,
                     source_ref=signal_id, at=at)
    if 'id' not in base:
        raise ValueError('j7_observation_unavailable')
    if side in ('buy', 'thesis') and _time(window) and window >= received:
        conn.execute('INSERT OR IGNORE INTO invest_j7_outcomes_pending VALUES(?,?,?,?,?,?,?)',
                     (signal_id, base['id'], trader_id, *scope, window, 0))
    thesis_known = conn.execute('SELECT 1 FROM invest_theses WHERE network=? AND mint=? AND at<=? LIMIT 1',
                                (*scope, received)).fetchone() is not None
    known = scope in held or thesis_known
    if side == 'sell' and not known:
        return 0
    kind, priority, tier = {
        'sell': ('trader_sell', 1, _TARGETED),
        'thesis': ('trader_thesis', 3, _FULL),
        'buy': ('trader_buy', 5 if known else 3, _HEALTH if known else _FULL),
    }[side]
    evidence = dict(signal_id=signal_id, trader_id=trader_id, at=at)
    if (side == 'buy' and urgent_buy_usd is not None and _number(usd) and usd >= urgent_buy_usd
            and _time(trade) and 0 <= received-trade <= URGENT_BUY_MAX_LAG_S):
        priority = 1
        evidence['usd'] = usd
    return _enq(conn, kind, _source_key('j7', signal_id), priority, tier, scope, evidence, now, received)


def _j7_events(conn, j7, ledger, now, cursor, urgent_buy_usd):
    listed = {row['trader_id'] for row in TR.traders(conn)}
    held = {_scope(row['network'], row['mint']) for row in _recent_orders(ledger)}
    conn.execute(_PENDING)
    rows = j7.execute(_J7_SIGNALS + ' WHERE rowid>? ORDER BY rowid LIMIT ?', (cursor, BATCH))
    count = 0
    for row in rows:
        rowid, trader_id, received, *_ = row
        if _time(received) and received > now:
            break
        cursor = rowid
        if trader_id in listed:
            count += _j7_event(conn, row, held, now, urgent_buy_usd=urgent_buy_usd)
    return count, cursor


def _j7_trader_adds(conn, j7, ledger, now, cursor, backfill_s):
    """Replay each recorded add against its own J7 receive-time window."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='invest_traders'").fetchone():
        return 0, cursor
    actions = conn.execute('''SELECT seq,at,trader_id,action FROM invest_traders
                              WHERE seq>? ORDER BY seq LIMIT ?''', (cursor, BATCH)).fetchall()
    if not actions:
        return 0, cursor
    held = {_scope(row['network'], row['mint']) for row in _recent_orders(ledger)}
    conn.execute(_PENDING)
    count = 0
    for seq, added_at, trader_id, action in actions:
        if added_at > now:
            break
        cursor = seq
        if action != 'add':
            continue
        signals = j7.execute(_J7_SIGNALS + ''' WHERE trader_id=? AND recv_at BETWEEN ? AND ?
                              AND side IN ('buy','sell','thesis') ORDER BY recv_at DESC,rowid DESC''',
                             (trader_id, added_at-backfill_s, added_at))
        queued = 0
        for row in signals:
            queued += _j7_event(conn, row, held, now)
            if queued == BACKFILL_LIMIT:
                break
        count += queued
    return count, cursor


def _j7_outcomes(conn, j7, now):
    """J7 fills watch-window outcomes in the original signal rows after insertion."""
    conn.execute(_PENDING)
    pending = conn.execute('''SELECT signal_id,observation_id,trader_id,network,mint,due_at
                              FROM invest_j7_outcomes_pending WHERE due_at<=?
                              ORDER BY checked_at,due_at,signal_id LIMIT ?''', (now, BATCH)).fetchall()
    for signal_id, base, trader_id, network, mint, due_at in pending:
        row = j7.execute('''SELECT outcome_json FROM j7_signals
                            WHERE signal_id=? AND trader_id=? AND chain=? AND token=? AND watch_until=?''',
                         (signal_id, trader_id, network, mint, due_at)).fetchone()
        if not row or row[0] is None:
            conn.execute('UPDATE invest_j7_outcomes_pending SET checked_at=? WHERE signal_id=?', (now, signal_id))
            continue
        try:
            outcome = json.loads(row[0])
        except (TypeError, ValueError, RecursionError):
            outcome = None
        if not isinstance(outcome, dict):
            outcome = {}
        fields = {name: outcome[name] for name in _OUTCOME_FIELDS if _number(outcome.get(name))}
        if type(fields.get('n_ticks')) is not int or fields['n_ticks'] < 0:
            LOG.warning('invest_source_unknown source=j7_outcomes reason=invalid_watch_window')
            conn.execute('UPDATE invest_j7_outcomes_pending SET checked_at=? WHERE signal_id=?', (now, signal_id))
            continue
        result = TR.observe(conn, trader_id=trader_id, network=network, mint=mint, kind='outcome',
                           source_ref=_source_key('j7_window', signal_id), at=due_at, outcome_of=base,
                           evidence={'watch_window': fields})
        if 'id' not in result:
            raise ValueError('j7_observation_unavailable')
        conn.execute('DELETE FROM invest_j7_outcomes_pending WHERE signal_id=?', (signal_id,))
    return 0


def _ledger_events(conn, ledger, now, review_s, move_pct):
    count = 0
    for order in _recent_orders(ledger):
        order_id, pool, filled_at = (order[key] for key in ('order_id', 'pool', 'filled_at'))
        scope = _scope(order['network'], order['mint'])
        if (not scope or not _id(order_id) or not chains.valid_address(pool)
                or not _time(filled_at) or filled_at > now):
            continue
        mark = _last_mark(ledger, order_id, filled_at, now)
        gap = _gap(order_id, filled_at, mark, now)
        if gap:
            last_at = gap['last_valid_mark_at'] if mark else filled_at
            count += _enq(conn, 'mark_gap', _source_key('mark_gap', order_id, _stable_time(last_at)),
                          2, _HEALTH, scope, dict(order_id=order_id, pool=pool, last_valid_mark_at=gap['last_valid_mark_at']),
                          now, last_at+MARK_GAP_S)
        entry = order['entry_price_usd']
        if mark and now-mark['at'] <= MARK_MAX_AGE_S and _number(entry) and entry > 0:
            count += _mark_moves(conn, ledger, order, scope, now, move_pct)
        reviewed = Q.last_review_at(conn, *scope)
        due = max(filled_at, reviewed if _time(reviewed) else 0) + review_s
        if now >= due:
            count += _enq(conn, 'held_review', _source_key('review', *scope, _stable_time(due)), 2, _HEALTH,
                          scope, dict(order_id=order_id, pool=pool), now, due)
    return count + _ledger_danger_events(conn, ledger, now)


def _mark_moves(conn, ledger, order, scope, now, threshold):
    order_id, pool = order['order_id'], order['pool']
    since = max(now-MARK_MAX_AGE_S, order['filled_at'])
    rows = ledger.execute(_MARKS + ' ORDER BY at,id', (order_id, since, now, _MAX_REAL, _MAX_REAL))
    entry = Decimal(str(order['entry_price_usd']))
    threshold = Decimal(str(threshold))
    seen = set()
    count = 0
    for mark_id, at, price, _ in rows:
        move = (Decimal(str(price)) / entry - 1) * 100
        if abs(move) >= threshold:
            bucket = max(1, int(abs(move) / MOVE_PCT)) * (-1 if move < 0 else 1)
            if bucket not in seen:
                seen.add(bucket)
                count += _enq(conn, 'mark_move', _source_key('mark', order_id, f'{bucket:+d}'), 1, _TARGETED, scope,
                              dict(order_id=order_id, pool=pool, mark_id=mark_id, bucket=bucket), now, at)
    return count


def _ledger_danger_events(conn, ledger, now):
    # The filler recorded a danger rail while this was held. Verify its frozen own-pool proof.
    active = ledger_voids.active_orders(ledger)
    rows = ledger.execute("""SELECT o.order_id,o.network_id,o.mint,o.pool,o.filled_at,o.closed_at,
                                    o.policy_json,o.fill_proof,o.exit_proof FROM orders o
                             WHERE o.book_id=? AND o.state='closed' AND o.closed_at<=?
                             AND o.exit_reason='liquidity_pull' AND o.exit_fill_kind='priced_at_trigger_fetch'
                             AND """ + active, (BOOK, now))
    count = 0
    for order_id, network, mint, pool, filled, closed, raw_policy, raw_fill, raw_exit in rows:
        scope = _scope(network, mint)
        if (not scope or not _id(order_id) or not chains.valid_address(pool)
                or not _time(filled) or not _time(closed) or filled > closed):
            continue
        try:
            policy, entry, exit_quote = (json.loads(raw) for raw in (raw_policy, raw_fill, raw_exit))
        except (TypeError, ValueError, RecursionError):
            continue
        if (not all(isinstance(doc, dict) for doc in (policy, entry, exit_quote))
                or not all(chains.same_address(pool, quote.get('pair')) for quote in (entry, exit_quote))
                or exit_quote.get('state') != 'known' or exit_quote.get('exit_at') != closed
                or exit_quote.get('rail') != 'liquidity_pull'
                or filler.liquidity_pulled(policy, raw_fill, exit_quote) != 'liquidity_pull'):
            continue
        count += _enq(conn, 'danger_rail', _source_key('ledger_danger', order_id, _stable_time(closed)),
                      0, _FULL, scope, dict(order_id=order_id, pool=pool, rail='liquidity_pull', at=closed), now, closed)
    return count


def _contradiction_receipt(conn, claim, identity, now):
    ids = [row['receipt'] for row in _list(claim.get('citations')) if isinstance(row, dict) and row.get('stance') == 'contradicts'
           and row.get('about') == 'coin' and _id(row.get('receipt'))]
    for key, receipt in R.get(conn, ids).items():
        if (receipt['kind'] in ('web', 'repo', 'chain', 'product_test') and _time(receipt['retrieved_at'])
                and receipt['retrieved_at'] <= now and R.about(receipt, identity) == 'coin'):
            return key
    return None


def _thesis_events(conn, ledger, now):
    held = {}
    if ledger is not None:
        try:
            with _snapshot(ledger):
                for order in _recent_orders(ledger):
                    scope = _scope(order['network'], order['mint'])
                    if (scope and _id(order['order_id']) and chains.valid_address(order['pool'])
                            and _time(order['filled_at']) and order['filled_at'] <= now):
                        held.setdefault(scope, []).append(order)
        except _READ_ERRORS as exc:
            LOG.warning('invest_source_unknown source=thesis_positions error=%s', type(exc).__name__)
            held = {}
    count = 0
    for scope, thesis in _latest_theses(conn, now).items():
        doc = thesis['doc']
        subject = doc.get('identity')
        identity = dict(subject if isinstance(subject, dict) else {}, network=scope[0], mint=scope[1])
        for claim in _list(doc.get('claims')):
            if (not isinstance(claim, dict) or not _id(claim.get('id')) or claim.get('importance') != 'critical'
                    or claim.get('scope') != 'subject'):
                continue
            claim_id, deadline = claim['id'], claim.get('review_by')
            refs = dict(thesis_seq=thesis['seq'], claim_id=claim_id)
            # A previously expired claim may subsequently be contradicted without a new review deadline.
            if claim.get('label') == 'contradicted':
                positions = held.get(scope, ())
                proof = _contradiction_receipt(conn, claim, identity, now) if len(positions) == 1 else None
                due = _stable_time(deadline) if _time(deadline) else '-'
                if proof:
                    order = positions[0]
                    refs.update(order_id=order['order_id'], pool=order['pool'], receipt_id=proof)
                    key = _source_key('claim_contradicted', *scope, claim_id, due, order['order_id'])
                    count += _enq(conn, 'critical_claim_contradicted', key, 0, _FULL, scope, refs, now, thesis['at'])
                else:
                    key = _source_key('claim_unconfirmed', *scope, claim_id, due)
                    count += _enq(conn, 'critical_claim_unconfirmed', key, 2, _TARGETED, scope, refs, now, thesis['at'])
            elif claim.get('status') in ('strengthening', 'intact') and _time(deadline) and deadline <= now:
                key = _source_key('claim', *scope, claim_id, _stable_time(deadline))
                count += _enq(conn, 'critical_claim_expired', key, 2, _TARGETED, scope, refs, now, deadline)
        for milestone in _list(doc.get('milestones')):
            if not isinstance(milestone, dict) or not _id(milestone.get('id')):
                continue
            milestone_id, deadline = milestone['id'], milestone.get('deadline')
            if milestone.get('status') == 'pending' and _time(deadline) and deadline < now:
                key = _source_key('milestone', *scope, milestone_id, _stable_time(deadline))
                count += _enq(conn, 'milestone_due', key, 2, _TARGETED, scope,
                              dict(thesis_seq=thesis['seq'], milestone_id=milestone_id), now, deadline)
        if thesis['action'] == 'watch':
            due = max(thesis['at'], Q.last_review_at(conn, *scope) or 0) + WATCH_S
            if now >= due:
                count += _enq(conn, 'watch_review', _source_key('watch', *scope, _stable_time(due)), 4, _HEALTH, scope,
                              dict(thesis_seq=thesis['seq']), now, due)
    return count


def _blacklist_hits(conn, addresses, network, now):
    for kind, addresses_by_kind in addresses.items():
        for address in sorted(set(filter(chains.valid_address, addresses_by_kind))):
            if network == 'solana':
                rows = conn.execute('SELECT kind,address,at FROM blacklist WHERE address=? AND kind=? AND at<=?',
                                    (address, kind, now))
            elif network == 'bsc':
                rows = conn.execute('''SELECT kind,address,at FROM network_blacklist WHERE network=? AND address=? AND kind=? AND at<=?
                                       UNION SELECT kind,lower(address),at FROM blacklist WHERE lower(address)=? AND kind=? AND at<=?''',
                                    (network, address.lower(), kind, now, address.lower(), kind, now))
            else:
                rows = conn.execute('SELECT kind,address,at FROM network_blacklist WHERE network=? AND address=? AND kind=? AND at<=?',
                                    (network, address.lower(), kind, now))
            yield from rows


def _pool_alerts(cluster, network, mint, pool, now):
    if network == 'solana':
        row = cluster.execute('SELECT creator,doc,drained_at,at FROM observations WHERE mint=? AND pool=? AND at<=?',
                              (mint, pool, now)).fetchone()
        if row is None:
            return
        creator, raw, drained_at, observed_at = row
        if _time(drained_at) and drained_at <= observed_at:
            yield 'danger_rail', drained_at, {'observed_at': observed_at, 'rail': 'reserve_drain'}
        doc = _json_value(raw, dict) or {}
        candidates = dict(creator=[creator], funder=[doc.get('funder'), *_list(doc.get('funders'))],
                          wallet=[wallet for key in ('cluster_wallets', 'holder_wallets', 'bundle_wallets')
                                  for wallet in _list(doc.get(key))])
    else:
        identity = cluster.execute('SELECT creator,wallets FROM evm_identity WHERE network=? AND mint=? AND pool=? AND at<=?',
                                   (network, mint, pool.lower(), now)).fetchall()
        if network == 'bsc':
            identity += cluster.execute('SELECT creator,wallets FROM bsc_identity WHERE mint=? AND pool=? AND at<=?',
                                        (mint, pool.lower(), now)).fetchall()
        clusters = cluster.execute('SELECT funder,wallets FROM network_clusters WHERE network=? AND mint=? AND pool=? AND at<=?',
                                   (network, mint, pool.lower(), now)).fetchall()
        candidates = dict(creator=[creator for creator, _ in identity],
                          funder=[funder for funder, _ in clusters],
                          wallet=[wallet for _, raw in identity+clusters for wallet in (_json_value(raw, list) or ())])
    for kind, address, at in _blacklist_hits(cluster, candidates, network, now):
        yield 'blacklist_hit', at, dict(kind=kind, address=address)


def _cluster_events(conn, cluster, ledger, now):
    count = 0
    for order in _recent_orders(ledger):
        order_id, pool, filled_at = (order[key] for key in ('order_id', 'pool', 'filled_at'))
        scope = _scope(order['network'], order['mint'])
        if not scope or not _id(order_id) or not chains.valid_address(pool) or not _time(filled_at) or filled_at > now:
            continue
        for kind, at, refs in _pool_alerts(cluster, *scope, pool, now):
            if not _time(at) or at > now or (kind == 'danger_rail' and at < filled_at):
                continue
            proof = dict(refs, order_id=order_id, pool=pool, at=at)
            key = _source_key('cluster', order_id, kind, _stable_time(at), refs.get('kind', ''), refs.get('address', ''))
            count += _enq(conn, kind, key, 0, _FULL, scope, proof, now, at)
    return count


def _mismatch_events(conn, report, now):
    count = 0
    for mismatch in report['mismatches']:
        fields = ('decision_id', 'network', 'mint', 'pool', 'order_id', 'request_id', 'source', 'reason')
        refs = {field: mismatch[field] for field in fields}
        scope = _scope(refs['network'], refs['mint'])
        if (not scope or not chains.valid_address(refs['pool']) or not _id(refs['decision_id'])
                or refs['source'] not in ('office', 'ledger') or refs['reason'] != 'reconcile_mismatch'
                or any(refs[key] is not None and not _id(refs[key]) for key in ('order_id', 'request_id'))):
            raise ValueError('reconcile_scope_invalid')
        key = _source_key('reconcile', refs['decision_id'], refs['source'])
        count += _enq(conn, 'reconcile_mismatch', key, 0, _FULL, scope, refs, now, now)
    return count


@contextmanager
def _snapshot(conn):
    if conn is None:
        raise ValueError('source_unavailable')
    owned = not conn.in_transaction
    if owned:
        conn.execute('BEGIN')
    try:
        yield
    finally:
        if owned:
            conn.rollback()


def _ingest_source(conn, name, now, read, *upstream):
    try:
        with write_transaction(conn), ExitStack() as stack:
            for db in upstream:
                stack.enter_context(_snapshot(db))
            Q.ensure_schema(conn)
            before = Q.cursor(conn, name)
            count, after = read(before)
            if not Q.advance_cursor(conn, name, after, now=now, expected=before):
                raise RuntimeError('invest_cursor_changed_inside_transaction')
            return count
    except _READ_ERRORS as exc:
        LOG.warning('invest_source_unknown source=%s error=%s', name, type(exc).__name__)
        return 0


def ingest(conn, sources, now):
    """Reseed due urgent work and merge events with each readable source checkpoint."""
    if not _time(now):
        raise ValueError('clock_unavailable')
    Q.ensure_schema(conn)
    Q.reap(conn, now=now)
    count = Q.reseed_deferred_urgent(conn, now=now)
    T.ensure_schema(conn)
    ledger, j7, cluster = (sources.get(name) for name in ('ledger', 'j7', 'cluster'))
    review_s, move_pct = sources.get('invest_review_s', REVIEW_S), sources.get('invest_move_pct', MOVE_PCT)
    if not all(_number(value) and value > 0 for value in (review_s, move_pct)):
        raise ValueError('invest_review_settings_invalid')
    backfill_s = sources.get('invest_backfill_s', BACKFILL_S)
    if not _number(backfill_s) or backfill_s <= 0:
        raise ValueError('invest_backfill_s_invalid')
    urgent_buy_usd = sources.get('invest_urgent_buy_usd', URGENT_BUY_USD)
    if not _number(urgent_buy_usd) or urgent_buy_usd <= 0:
        raise ValueError('invest_urgent_buy_usd_invalid')
    report = sources.get('reconcile', {})
    if report.get('state') == 'known':
        count += _ingest_source(conn, 'reconcile', now, lambda cur: (_mismatch_events(conn, report, now), cur))
    count += _ingest_source(conn, 'ledger', now, lambda cur: (_ledger_events(conn, ledger, now, review_s, move_pct), cur), ledger)
    count += _ingest_source(conn, 'theses', now, lambda cur: (_thesis_events(conn, ledger, now), cur))
    if 'cluster' in sources:
        count += _ingest_source(conn, 'cluster', now, lambda cur: (_cluster_events(conn, cluster, ledger, now), cur), cluster, ledger)
    count += _ingest_source(conn, 'j7', now, lambda cur: _j7_events(conn, j7, ledger, now, cur, urgent_buy_usd), j7, ledger)
    count += _ingest_source(conn, 'j7_trader_adds', now,
                            lambda cur: _j7_trader_adds(conn, j7, ledger, now, cur, backfill_s), j7, ledger)
    count += _ingest_source(conn, 'j7_outcomes', now, lambda cur: (_j7_outcomes(conn, j7, now), cur), j7)
    return count


def _paused(reason, now):
    return dict(state='paused', reason=reason, at=now)


def admission(cfg, quota_ro, office_ro, now):
    """Evaluate host and quota state. The host validates any selected operator mail."""
    reason = host_guard.external_guard(cfg.get('invest_global_guard_file'), now=now, max_age_s=30, strict=True)
    if reason:
        return _paused(reason, now)
    if quota_ro is None:
        return _paused('account_snapshot_read_failed', now)
    account = quota_measurement.investor_account_guard(quota_ro, account_alias=cfg.get('account_alias'), now=now,
                                                       max_age_s=cfg.get('account_max_age_s'))
    if not account['allowed']:
        return _paused(account['reason'], now)
    # uncapped is the operator's choice: seat_host already skips its wake cap for it.
    # Honour it here too, or the ingest pauses the seat the host would run.
    if cfg.get('uncapped') is True:
        return dict(state='ready', reason=None, at=now)
    cap, actor = cfg.get('wakes_per_hour', 6), cfg.get('actor')
    if type(cap) is not int or cap <= 0 or not _id(actor):
        return _paused('invest_hourly_cap_unavailable', now)
    try:
        count = quota_ro.execute('SELECT count(*) FROM quota_wakes WHERE actor_id=? AND ended_at>? AND ended_at<=?',
                                 (actor, now-3600, now)).fetchone()[0]
    except sqlite3.Error:
        return _paused('invest_hourly_cap_unavailable', now)
    # At the default five-second host and publication cadence a committed wake
    # can be visible one poll late. The soft budget allows cap plus one.
    if count >= cap:
        return dict(_paused('invest_hourly_cap', now), operator_mail_only=True)
    return dict(state='ready', reason=None, at=now)


def _ro(stack, path, source):
    try:
        if path is None:
            raise ValueError('path_missing')
        return stack.enter_context(closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True,
                                                            timeout=1, isolation_level=None)))
    except _READ_ERRORS as exc:
        LOG.warning('invest_source_unknown source=%s error=%s', source, type(exc).__name__)
        return None


def tick(cfg, *, host_now=None):
    """Run one ingestion pass even when admission is paused."""
    host_now = time.time() if host_now is None else host_now
    now = common.clock_now(cfg.get('clock_file'), host_now)
    if not _time(now):
        result = _paused('clock_unavailable', host_now)
    else:
        try:
            with ExitStack() as stack:
                upstream = {name: _ro(stack, cfg.get(name+'_db'), name) for name in ('office', 'quota', 'ledger', 'j7')}
                cluster_path = cfg.get('cluster_watch_db')
                cluster_path = cluster_path or Path(cfg['ledger_db']).with_name('cluster_watch.db')
                upstream['cluster'] = _ro(stack, cluster_path, 'cluster')
                journal = stack.enter_context(closing(sqlite3.connect(cfg['omo_pipeline_db'], timeout=1, isolation_level=None)))
                report = (invest_auth.reconcile(journal, upstream['office'], upstream['ledger'], now, actor_id=cfg['actor'])
                          if upstream['office'] is not None and upstream['ledger'] is not None else {'state': 'unknown'})
                ingest(journal, dict(upstream, reconcile=report, invest_backfill_s=cfg.get('invest_backfill_s', BACKFILL_S),
                                     invest_urgent_buy_usd=cfg.get('invest_urgent_buy_usd', URGENT_BUY_USD),
                                     invest_review_s=cfg.get('invest_review_s', REVIEW_S),
                                     invest_move_pct=cfg.get('invest_move_pct', MOVE_PCT)), now)
                result = admission(cfg, upstream['quota'], upstream['office'], host_now)
                if report['state'] != 'known' and (result['state'] == 'ready' or result.get('operator_mail_only')):
                    result = _paused('reconcile_unavailable', host_now)
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            LOG.warning('invest_ingest_unavailable error=%s', type(exc).__name__)
            result = _paused('invest_ingest_unavailable', host_now)
    common.write_atomic(cfg['invest_admission_file'], result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    cfg = common.load_config(args.config)
    interval = cfg.get('invest_ingest_s', 5)
    if not _number(interval) or interval <= 0:
        raise ValueError('invest_ingest_s_invalid')
    while True:
        try:
            tick(cfg)
        except (sqlite3.Error, OSError, ValueError) as exc:
            LOG.error('invest_admission_write_failed error=%s', type(exc).__name__)
        time.sleep(interval)


if __name__ == '__main__':
    main()
