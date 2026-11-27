"""One coin-desk paper order's chart series, read-only: the filler's marks since the fill, downsampled, with its frozen rail levels and P&L
from the newest priced mark's net exit value (after modelled exit slippage and fee). Rails fire on P&L percent of spend, so price levels are
approximations at the entry price; levels_pct are the exact thresholds."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from sniper_office.markets.position_series import TIMEFRAMES, candles, downsample
from ..ledger_voids import void_fields
from ..services import omo_hold_reviews as HR
from . import provider_candles as PC
from .seals import readonly as _ro

MAX_SOURCE_ROWS = 50000


def coin(ledgers, order_id, *, now, points=300, tf=300, provider=None, omo_journal=None, office_db=None):
    """provider(network, pool, mint, tf, now) -> (candles, reason) adds the exact pool's candles before and after the fill."""
    if tf not in TIMEFRAMES:
        return dict(state='unknown', reason='tf_invalid', timeframes=list(TIMEFRAMES))
    for path in ledgers:
        if not Path(path).is_file():
            continue
        try:
            with closing(_ro(path)) as c:
                c.row_factory = sqlite3.Row
                fields = void_fields(c, alias='o')
                row = c.execute(f'''SELECT o.book_id,o.network_id,o.mint,o.pool,o.state,o.closed_at,o.policy_json,o.requested_at,
                                 o.entry_price_usd,o.filled_at,o.exit_reason,o.spend_usd,o.exit_usd,o.costs_usd,{fields}
                                 FROM orders o WHERE order_id=?''', (order_id,)).fetchone()
                if row is None:
                    continue
                o = dict(row)
                until = o['closed_at'] or now
                marks = c.execute('SELECT at,price_usd,value_usd,reason FROM marks WHERE order_id=? AND at<=? ORDER BY at LIMIT ?', (order_id, until, MAX_SOURCE_ROWS)).fetchall()
        except sqlite3.Error as exc:
            return dict(state='unknown', reason='ledger_unreadable:' + type(exc).__name__)
        priced = [m for m in marks if m['price_usd']]
        unpriced = [m for m in marks if not m['price_usd']]
        pol = json.loads(o['policy_json'] or '{}')
        pct = lambda k: float(pol[k]) if isinstance(pol.get(k), (int, float)) and pol[k] > 0 else None
        entry = o['entry_price_usd']
        at_pct = lambda p: round(entry * (1 + p / 100.), 12) if entry and p is not None else None
        levels_pct = dict(stop=-pct('sl_pct') if pct('sl_pct') else None, target=pct('tp_pct'), catastrophe=-pct('catastrophe_pct') if pct('catastrophe_pct') else None, trail=pct('trail_pct'))
        fills = [dict(at=float(o['filled_at']), price=entry, kind='entry')] if o['filled_at'] else []
        if o['state'] == 'closed' and o['closed_at']:
            fills.append(dict(at=float(o['closed_at']), price=priced[-1]['price_usd'] if priced else None, kind='exit', reason=o['exit_reason']))
        spend = o['spend_usd'] or 0
        void = {key: o[key] for key in ('voided_at', 'void_reason', 'voided_by')} if o['voided_at'] is not None else {}
        forecast = {}
        if omo_journal and o['book_id'] == HR.BOOK and not void:
            position = dict(order_id=order_id, network=o['network_id'], mint=o['mint'], pool=o['pool'],
                            requested_at=o['requested_at'], filled_at=o['filled_at'])
            forecast['forecast'] = HR.chart_forecast(omo_journal, position, office_db=office_db, now=min(now, until))
        if o['state'] == 'closed' and o['exit_usd'] is not None and spend:
            net = o['exit_usd'] - spend - (o['costs_usd'] or 0)
            pnl = dict(usd=round(net, 4), pct=round(100 * net / spend, 2), basis='ledger_closed_voided' if void else 'ledger_closed')
        elif priced and spend and priced[-1]['value_usd'] is not None:
            v = priced[-1]['value_usd']
            pnl = dict(usd=round(v - spend, 4), pct=round(100 * (v / spend - 1), 2), basis='mark_net_value')
        else:
            pnl = dict(usd=None, pct=None, basis='unpriced')
        last = priced[-1] if priced else None
        mark_candles = candles([(m['at'], m['price_usd']) for m in priced], tf)
        series, source = mark_candles, 'filler_marks (about every 15 s, from the fill)'
        pre_entry = dict(state='unavailable', reason='no_stored_price_before_the_fill')
        start = float(o['filled_at']) if o['filled_at'] else None
        if provider is not None and o['pool'] and o['mint']:
            got, why = provider(o['network_id'] or 'solana', o['pool'], o['mint'], tf, now)
            if got:
                series = PC.merge(got, mark_candles, tf)[-300:]
                source = 'geckoterminal exact-pool OHLCV (closed periods) + filler marks for the open period'
                first = series[0]['t']
                if start is not None and first < start:
                    pre_entry = dict(state='known', source='geckoterminal', since=first)
                    start = float(first)
            else:
                pre_entry = dict(state='unavailable', reason='provider:' + str(why))
        return dict(state='known' if priced else 'partial', kind='paper', id=order_id, book_id=o['book_id'], network_id=o['network_id'], mint=o['mint'], pool=o['pool'], side='long',
                    status='voided' if void else o['state'], points=downsample([(m['at'], m['price_usd']) for m in priced], points), points_source='filler_marks',
                    levels=dict(entry=entry, stop=at_pct(levels_pct['stop']), target=at_pct(levels_pct['target']), catastrophe=at_pct(levels_pct['catastrophe']), liquidation=None),
                    levels_pct=levels_pct, levels_basis='rails fire on net P&L %% of spend; price lines are entry x (1 + pct)',
                    fills=fills, mark=dict(at=float(last['at']), age_s=round(now - last['at']), price=last['price_usd'],
                                           last_unpriced_at=float(unpriced[-1]['at']) if unpriced and unpriced[-1]['at'] > last['at'] else None,
                                           last_unpriced_reason=unpriced[-1]['reason'] if unpriced and unpriced[-1]['at'] > last['at'] else None) if last else None,
                    pnl=pnl, held_s=round(until - o['filled_at']) if o['filled_at'] else None, as_of=now, max_hold_s=pol.get('max_hold_s'),
                    tf_s=tf, timeframes=list(TIMEFRAMES), candles=series, candles_source=source,
                    pre_entry=pre_entry,
                    window=dict(start=start, end=float(until), entry=float(o['filled_at']) if o['filled_at'] else None),
                    **forecast, **void)
    return dict(state='unknown', reason='order_not_found' if ledgers else 'no_paper_ledger')
