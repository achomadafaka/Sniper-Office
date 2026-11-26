"""Stocks feed host process: no-key public quotes, what the source project's stock desk read. `python3 -m sniper_office.markets.stocks --config stocks.json [--once]`.
Yahoo chart endpoint (one call per symbol): last price, its trade time, previous close, day range, volume and the regular session's start and end (so the books know market hours).
TradingView's unauthenticated screener (the source project's) adds context columns and the highest relative-volume large caps; its data can lag, so it is context and never a fill price.
A quote is only as fresh as its own trade time (`quote_ts`); a closed market shows an old `quote_ts` and the book refuses it."""
import json
import urllib.parse

from . import common as C

YAHOO = 'https://query1.finance.yahoo.com/v8/finance/chart/'
TV = 'https://scanner.tradingview.com/america/scan'
CORE = ('SPY', 'QQQ', 'NVDA', 'TSLA', 'AAPL', 'AMD', 'META', 'MSFT', 'AMZN', 'COIN', 'MSTR', 'PLTR')
COLUMNS = ('name', 'close', 'change', 'gap', 'premarket_change', 'RSI', 'Recommend.All', 'relative_volume_10d_calc', 'VWAP', 'ATR', 'EMA20', 'EMA50', 'high', 'low', 'sector')
DEFAULTS = dict(symbols=list(CORE), screen=True, screen_extra=10, retention_days=7, gap_s=0.2, interval_s=60)


MINUTES_SQL = """CREATE TABLE IF NOT EXISTS mk_stock_minutes(
  symbol TEXT NOT NULL,started_at REAL NOT NULL,regular_start REAL NOT NULL,open REAL NOT NULL,
  high REAL NOT NULL,low REAL NOT NULL,close REAL NOT NULL,volume REAL NOT NULL,fetched_at REAL NOT NULL,
  PRIMARY KEY(symbol,started_at));
"""


def minute_rows(doc, quote, now):
    """First observed completed Yahoo one-minute OHLCV bars in this regular session."""
    start, end = quote['regular_start'], quote['regular_end']
    if not start or not end:
        return
    try:
        chart = doc['chart']['result'][0]
        times = chart['timestamp']
        data = chart['indicators']['quote'][0]
        columns = [data[name] for name in ('open', 'high', 'low', 'close', 'volume')]
        if not isinstance(times, list) or not all(isinstance(col, list) for col in columns):
            return
    except (TypeError, KeyError, IndexError):
        return
    for stamp, *values in zip(times, *columns):
        at = C.num(stamp)
        op, high, low, close, volume = map(C.num, values)
        if (at is not None and start <= at and at + 60 <= min(now, end) and (at - start) % 60 == 0
                and None not in (op, high, low, close, volume)
                and 0 < low <= min(op, close) <= max(op, close) <= high and volume >= 0):
            yield (quote['symbol'], at, start, op, high, low, close, volume, now)


def parse_quote(doc, symbol, now):
    """A mk_stock_quotes row (dict) from a Yahoo chart answer, or None."""
    try:
        meta = doc['chart']['result'][0]['meta']
    except (TypeError, KeyError, IndexError):
        return None
    if meta.get('symbol') not in (None, symbol):
        return None
    reg = (meta.get('currentTradingPeriod') or {}).get('regular') or {}
    price = C.num(meta.get('regularMarketPrice'))
    if price is None or price <= 0:
        return None
    return dict(symbol=symbol, price=price, quote_ts=C.num(meta.get('regularMarketTime')), prev_close=C.num(meta.get('chartPreviousClose')), day_high=C.num(meta.get('regularMarketDayHigh')),
                day_low=C.num(meta.get('regularMarketDayLow')), volume=C.num(meta.get('regularMarketVolume')), regular_start=C.num(reg.get('start')), regular_end=C.num(reg.get('end')),
                source='yahoo:chart', fetched_at=now)


def screen(extra):
    """Screener rows [{name, ...columns}] for the core list and the top relative-volume large caps."""
    out = {}
    bodies = [{'symbols': {'tickers': ['AMEX:SPY', 'NASDAQ:QQQ'] + ['NASDAQ:' + s for s in CORE[2:]]}, 'columns': list(COLUMNS)},
              {'filter': [{'left': 'market_cap_basic', 'operation': 'greater', 'right': 2e10}, {'left': 'volume', 'operation': 'greater', 'right': 3e6}, {'left': 'type', 'operation': 'equal', 'right': 'stock'}],
               'sort': {'sortBy': 'relative_volume_10d_calc', 'sortOrder': 'desc'}, 'range': [0, max(extra, 1)], 'columns': list(COLUMNS)}]
    for body in bodies:
        for row in (C.get_json(TV, body).get('data') or ()):
            d = dict(zip(COLUMNS, row.get('d') or ()))
            if d.get('name') and d.get('close'):
                out[d['name']] = d
    return list(out.values())


def tick(cfg, now, sleep=None):
    import time
    sleep = sleep or time.sleep
    cfg = {**DEFAULTS, **cfg}
    feed = C.connect(cfg['markets_db'], C.FEED_SCHEMA)
    feed.execute(MINUTES_SQL)
    symbols, rows_s, err = list(cfg['symbols']), [], None
    if cfg['screen']:
        try:
            rows_s = screen(cfg['screen_extra'])
            feed.executemany('INSERT INTO mk_stock_screen(symbol,data_json,source,fetched_at) VALUES(?,?,?,?)', [(d['name'], json.dumps(d), 'tradingview:scanner', now) for d in rows_s])
            symbols += [d['name'] for d in rows_s[-cfg['screen_extra']:] if d['name'] not in symbols and d['name'].isalpha()]
        except Exception as exc:
            err = 'screener %s: %s' % (type(exc).__name__, str(exc)[:100])
    ok = 0
    for sym in dict.fromkeys(symbols):
        try:
            doc = C.get_json(YAHOO + urllib.parse.quote(sym) + '?interval=1m&range=1d&includePrePost=false')
            q = parse_quote(doc, sym, now)
        except Exception:
            q = None
        sleep(cfg['gap_s'])
        if q:
            cols = list(q)
            feed.execute('INSERT INTO mk_stock_quotes(%s) VALUES(%s)' % (','.join(cols), ','.join('?' * len(cols))), [q[c] for c in cols])
            feed.executemany('INSERT OR IGNORE INTO mk_stock_minutes VALUES(?,?,?,?,?,?,?,?,?)', minute_rows(doc, q, now))
            ok += 1
    feed.execute('DELETE FROM mk_stock_quotes WHERE fetched_at<?', (now - 86400 * cfg['retention_days'],))
    feed.execute('DELETE FROM mk_stock_minutes WHERE started_at<?', (now - 86400 * cfg['retention_days'],))
    feed.execute('DELETE FROM mk_stock_screen WHERE fetched_at<?', (now - 86400 * 2,))
    detail = 'quotes=%d of %d screen_rows=%d%s' % (ok, len(set(symbols)), len(rows_s), ' ' + err if err else '')
    C.status(feed, 'stocks', ok > 0, detail, now)
    return detail


def main(argv=None):
    return C.main_loop('markets-stocks', tick, argv, 60.0)


if __name__ == '__main__':
    raise SystemExit(main())
