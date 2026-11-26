"""One lane position's chart series, read-only: stored quotes since entry (perps mk_perp_ticks, stocks mk_stock_quotes), downsampled to at most
`points`, with its levels, fills and the book's own live valuation (books.live). Unknown with a reason when the position or its quotes are missing."""
import json

from . import books as B

MAX_SOURCE_ROWS = 50000


def downsample(rows, points):
    """[[t, price], ...] keeping the last sample of each of `points` equal time buckets, plus the newest sample."""
    if len(rows) <= points:
        return [[float(t), p] for t, p in rows]
    t0, t1 = rows[0][0], rows[-1][0]
    width = (t1 - t0) / points or 1.
    out = {}
    for t, p in rows:
        out[min(points - 1, int((t - t0) / width))] = [float(t), p]
    series = [out[k] for k in sorted(out)]
    if series[-1][0] != rows[-1][0]:
        series[-1] = [float(rows[-1][0]), rows[-1][1]]
    return series


def lane(feed, led, pos_id, *, now, points=300, pol=None):
    pol = pol or B.policy()
    row = led.execute('SELECT * FROM bk_positions WHERE pos_id=?', (pos_id,)).fetchone()
    if row is None:
        return dict(state='unknown', reason='position_not_found')
    pos = dict(row)
    until = pos['exit_at'] if pos['status'] == 'closed' and pos['exit_at'] else now
    if pos['lane'] == 'perps':
        venue, _, coin = pos['instrument'].partition(':')
        raw = feed.execute('SELECT fetched_at,COALESCE(mid,mark) FROM mk_perp_ticks WHERE venue=? AND coin=? AND fetched_at>=? AND fetched_at<=? ORDER BY fetched_at LIMIT ?',
                           (venue, coin, pos['entry_at'], until, MAX_SOURCE_ROWS)).fetchall()
    elif pos['lane'] == 'stocks':
        raw = feed.execute('SELECT fetched_at,price FROM mk_stock_quotes WHERE symbol=? AND fetched_at>=? AND fetched_at<=? ORDER BY fetched_at LIMIT ?',
                           (pos['instrument'], pos['entry_at'], until, MAX_SOURCE_ROWS)).fetchall()
    else:
        return dict(state='unknown', reason='lane_has_no_price_series')
    raw = [(t, p) for t, p in raw if p]
    fills = [dict(at=float(pos['entry_at']), price=pos['entry_price'], kind='entry')]
    if pos['status'] == 'closed' and pos['exit_at']:
        fills.append(dict(at=float(pos['exit_at']), price=pos['exit_price'], kind='exit', reason=pos['exit_reason']))
    live = B.live(pos, B.quote(feed, pos['lane'], pos['instrument'], now, pol), pol) if pos['status'] == 'open' else None
    if pos['status'] == 'closed':
        pnl = dict(usd=pos['realized'], pct=round(100 * pos['realized'] / pos['margin'], 2) if pos['realized'] is not None and pos['margin'] else None, basis='book_realized')
    elif live:
        pnl = dict(usd=live['unrealized'], pct=round(live['pnl_pct_of_margin'], 2), basis='book_live')
    else:
        pnl = dict(usd=None, pct=None, basis='unpriced')
    last = raw[-1] if raw else None
    return dict(state='known' if raw else 'partial', kind='lane', id=pos['pos_id'], book_id=pos['book_id'], lane=pos['lane'], instrument=pos['instrument'], side=pos['side'],
                status=pos['status'], points=downsample(raw, points), points_source='mk_perp_ticks' if pos['lane'] == 'perps' else 'mk_stock_quotes',
                levels=dict(entry=pos['entry_price'], stop=pos['sl_price'], target=pos['tp_price'], liquidation=pos['liq_price'], catastrophe=None),
                fills=fills, mark=dict(at=float(last[0]), age_s=round(now - last[0]), price=last[1]) if last else None, pnl=pnl,
                held_s=round(until - pos['entry_at']), as_of=now, max_hold_s=(json.loads(pos['meta_json'] or '{}') or {}).get('max_hold_s'))
