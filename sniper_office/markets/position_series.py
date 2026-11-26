"""One lane position's chart series, read-only: stored quotes since entry (perps mk_perp_ticks, stocks mk_stock_quotes), downsampled to at most
`points`, with its levels, fills and the book's own live valuation (books.live). Unknown with a reason when the position or its quotes are missing."""
import json

from . import books as B

MAX_SOURCE_ROWS = 50000
TIMEFRAMES = (60, 300, 900, 3600, 14400)
MAX_CANDLES = 300


def candles(rows, tf):
    """OHLC buckets aligned to tf from (t, price) samples: [{t, o, h, l, c, n}], oldest first; the newest MAX_CANDLES."""
    out = {}
    for t, p in rows:
        k = int(t // tf * tf)
        b = out.get(k)
        if b is None:
            out[k] = dict(t=k, o=p, h=p, l=p, c=p, n=1)
        else:
            b.update(h=max(b['h'], p), l=min(b['l'], p), c=p, n=b['n'] + 1)
    return [out[k] for k in sorted(out)][-MAX_CANDLES:]


def minute_candles(rows, tf):
    """OHLC buckets aligned to tf from provider minute bars (t, o, h, l, c)."""
    out = {}
    for t, o, h, l, c in rows:
        k = int(t // tf * tf)
        b = out.get(k)
        if b is None:
            out[k] = dict(t=k, o=o, h=h, l=l, c=c, n=1)
        else:
            b.update(h=max(b['h'], h), l=min(b['l'], l), c=c, n=b['n'] + 1)
    return [out[k] for k in sorted(out)][-MAX_CANDLES:]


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


def lane(feed, led, pos_id, *, now, points=300, pol=None, tf=300, before_s=None):
    pol = pol or B.policy()
    row = led.execute('SELECT * FROM bk_positions WHERE pos_id=?', (pos_id,)).fetchone()
    if row is None:
        return dict(state='unknown', reason='position_not_found')
    if tf not in TIMEFRAMES:
        return dict(state='unknown', reason='tf_invalid', timeframes=list(TIMEFRAMES))
    pos = dict(row)
    until = pos['exit_at'] if pos['status'] == 'closed' and pos['exit_at'] else now
    before_s = min(86400, 60 * tf) if before_s is None else max(0, min(86400, int(before_s)))   # default: 60 candles of history before the entry, at most a day
    start = pos['entry_at'] - before_s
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
    if pos['lane'] == 'perps':
        venue, _, coin = pos['instrument'].partition(':')
        hist = feed.execute('SELECT fetched_at,COALESCE(mid,mark) FROM mk_perp_ticks WHERE venue=? AND coin=? AND fetched_at>=? AND fetched_at<=? ORDER BY fetched_at LIMIT ?',
                            (venue, coin, start, until, MAX_SOURCE_ROWS)).fetchall()
        bars, bar_source = candles([(t, p) for t, p in hist if p], tf), 'mk_perp_ticks (about every 30 s)'
    else:
        mins = feed.execute('SELECT started_at,open,high,low,close FROM mk_stock_minutes WHERE symbol=? AND started_at>=? AND started_at<=? ORDER BY started_at LIMIT ?',
                            (pos['instrument'], start, until, MAX_SOURCE_ROWS)).fetchall()
        if mins:
            bars, bar_source = minute_candles(mins, tf), 'mk_stock_minutes (provider 1 min bars)'
        else:
            hist = feed.execute('SELECT fetched_at,price FROM mk_stock_quotes WHERE symbol=? AND fetched_at>=? AND fetched_at<=? ORDER BY fetched_at LIMIT ?',
                                (pos['instrument'], start, until, MAX_SOURCE_ROWS)).fetchall()
            bars, bar_source = candles([(t, p) for t, p in hist if p], tf), 'mk_stock_quotes (sampled)'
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
                held_s=round(until - pos['entry_at']), as_of=now, tf_s=tf, timeframes=list(TIMEFRAMES), candles=bars, candles_source=bar_source,
                window=dict(start=float(start), end=float(until), entry=float(pos['entry_at'])), max_hold_s=(json.loads(pos['meta_json'] or '{}') or {}).get('max_hold_s'))
