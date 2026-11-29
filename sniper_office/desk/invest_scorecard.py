"""Read-only accounting for the Investor Omo paper book."""

from collections import defaultdict
from decimal import Decimal
import math
import sqlite3

from ..ledger_voids import active_orders
from ..services import invest_auth, invest_ingest, invest_queue
from .chains import valid_address


_MARK_FRESH_S = 300.
_STRATEGIES = ('trade', 'investment')
_PRICING = ('priced', 'stale_price', 'unpriced')
_ORDER_FIELDS = ('order_id', 'pool', 'filled_at', 'closed_at', 'state', 'spend_usd', 'costs_usd')


class _IncompleteLedger(ValueError):
    pass


def _number(value):
    try:
        return type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        return False


def _orders(ledger, book, include_voided):
    predicate = '1' if include_voided else active_orders(ledger)
    rows = ledger.execute(f'''SELECT o.order_id,o.pool,o.filled_at,o.closed_at,o.state,o.spend_usd,o.costs_usd
        FROM orders o WHERE o.book_id=? AND o.state IN ('open','closed') AND {predicate}
        ORDER BY o.filled_at,o.order_id''', (book,))
    return [dict(zip(_ORDER_FIELDS, row)) for row in rows]


def _accounting(ledger, order, now):
    ident, fill, close = order['order_id'], order['filled_at'], order['closed_at']
    if not _number(fill) or fill < 0:
        raise _IncompleteLedger
    if fill > now:
        return None
    if order['state'] == 'closed':
        if not _number(close) or close < fill:
            raise _IncompleteLedger
    elif close is not None:
        raise _IncompleteLedger
    closed = close is not None and close <= now
    cash = {kind: (at, usd) for kind, at, usd in ledger.execute(
        'SELECT kind,at,usd FROM cashflows WHERE order_id=? AND at<=? ORDER BY at,id', (ident, now))}
    if any(not _number(at) or at < fill or not _number(amount) for at, amount in cash.values()):
        raise _IncompleteLedger
    entry_at, debit = cash.get('entry', (None, None))
    if entry_at != fill or not _number(debit) or debit >= 0:
        raise _IncompleteLedger
    cost = -debit
    spend = order['spend_usd']
    if not _number(spend) or not 0 < spend <= cost:
        raise _IncompleteLedger
    if closed:
        exit_at, proceeds = cash.get('exit', (None, None))
        fees = order['costs_usd']
        if exit_at != close or not _number(proceeds) or proceeds < 0 or not _number(fees) or fees < 0:
            raise _IncompleteLedger
        return dict(order, cost=cost, fees=fees, pricing='closed',
                    pnl=math.fsum(usd for _, usd in cash.values()))
    if 'exit' in cash:
        raise _IncompleteLedger
    fees = float(Decimal(str(cost)) - Decimal(str(spend)))
    return dict(order, cost=cost, fees=fees, state='open', closed_at=None)


def _mark_accounting(ledger, order, now):
    order_id, filled_at = order['order_id'], order['filled_at']
    mark = invest_ingest._last_mark(ledger, order_id, filled_at, now) if valid_address(order['pool']) else None
    if mark is None:
        return dict(order, pricing='unpriced', pnl=-order['cost'])
    latest = ledger.execute('''SELECT id FROM marks WHERE order_id=? AND at>=? AND at<=?
                               ORDER BY at DESC,id DESC LIMIT 1''', (order_id, filled_at, now)).fetchone()
    fresh = latest[0] == mark['id'] and now - mark['at'] <= _MARK_FRESH_S
    return dict(order, pricing='priced' if fresh else 'stale_price', pnl=mark['value_usd']-order['cost'])


def _exposure(orders):
    events = []
    for row in orders:
        fill, close = row['filled_at'], row['closed_at']
        if fill == close:
            continue
        cost = Decimal(str(row['cost']))
        events.append((fill, 1, cost))
        if close is not None:
            events.append((close, 0, -cost))
    peak = open_cost = Decimal(0)
    for _, _, delta in sorted(events):
        open_cost += delta
        peak = max(peak, open_cost)
    return float(peak)


def _totals(orders):
    deployed = math.fsum(row['cost'] for row in orders)
    open_cost = math.fsum(row['cost'] for row in orders if row['state'] == 'open')
    pnl = {pricing: math.fsum(row['pnl'] for row in orders if row['pricing'] == pricing)
           for pricing in ('closed', *_PRICING)}
    roi = math.fsum(pnl.values()) / deployed * 100. if deployed else None
    if roi is not None and not math.isfinite(roi):
        raise _IncompleteLedger
    return dict(deployed_usd=deployed, open_cost_usd=open_cost, peak_concurrent_exposure_usd=_exposure(orders),
                realized_pnl_usd=pnl['closed'], marked_pnl_usd=pnl['priced'], stale_pnl_usd=pnl['stale_price'],
                unpriced_cost_usd=-pnl['unpriced'] if pnl['unpriced'] else 0.,
                zero_valuation_pnl_usd=math.fsum((pnl['closed'], -open_cost)),
                fees_usd=math.fsum(row['fees'] for row in orders),
                return_on_deployed_pct=roi)


def _strategy_rollups(journal, orders, now):
    has_basis = journal.execute("""SELECT 1 FROM sqlite_master
                                    WHERE type='table' AND name='invest_position_basis'""").fetchone()
    at_fill, current = defaultdict(list), defaultdict(list)
    for row in orders:
        first, latest = 'unknown', 'unknown'
        if has_basis:
            revisions = journal.execute('''SELECT seq,strategy FROM invest_position_basis WHERE order_id=?
                                           AND at<=? ORDER BY seq''', (row['order_id'], now))
            for seq, recorded in revisions:
                strategy = recorded if recorded in _STRATEGIES else 'unknown'
                if seq == 1:
                    first = strategy
                latest = strategy
        at_fill[first].append(row)
        current[latest].append(row)
    return tuple({key: _totals(group[key]) for key in sorted(group)} for group in (at_fill, current))


def scorecard(ledger_conn, journal_conn, *, book=invest_auth.INVEST_BOOK, now, include_voided=False):
    """Summarize one book. Return uses net marks (stale shown separately) and zero for unpriced opens."""
    if not _number(now) or now < 0:
        return dict(state='unknown', reason='clock_unavailable')
    try:
        with invest_ingest._snapshot(ledger_conn), invest_ingest._snapshot(journal_conn):
            orders, mark_gaps = [], []
            pricing_counts = dict.fromkeys(_PRICING, 0)
            for source in _orders(ledger_conn, book, include_voided):
                order = _accounting(ledger_conn, source, now)
                if order is None:
                    continue
                if order['state'] == 'open':
                    order = _mark_accounting(ledger_conn, order, now)
                    pricing_counts[order['pricing']] += 1
                    gap = invest_ingest.own_pool_mark_gap(ledger_conn, order, now)
                    if gap is not None:
                        mark_gaps.append(gap)
                orders.append(order)
            at_fill, current = _strategy_rollups(journal_conn, orders, now)
            return dict(state='known', at=now, book=book, **_totals(orders), pricing_counts=pricing_counts,
                        mark_gaps=mark_gaps, by_strategy_at_fill=at_fill, by_strategy_current=current,
                        queue=invest_queue.stats(journal_conn, now))
    except _IncompleteLedger:
        return dict(state='unknown', reason='invest_scorecard_ledger_incomplete', at=now)
    except (sqlite3.Error, ValueError, TypeError, OverflowError):
        return dict(state='unknown', reason='invest_scorecard_unavailable', at=now)
