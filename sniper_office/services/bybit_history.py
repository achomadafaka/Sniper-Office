"""Keyless Bybit BTCUSDT perpetual archive and bounded research replay."""

import argparse
from contextlib import closing
import csv
from datetime import date, datetime, time, timezone
import gzip
from math import isfinite
from pathlib import Path
from urllib.parse import urlencode

from sniper_office.markets import common as C
from . import replay_history as H

SYMBOL = 'BTCUSDT'
VENUE = 'bybit'
API = 'https://api.bybit.com/v5/market/'
DAY = 86400
SCHEMA = """CREATE TABLE IF NOT EXISTS bybit_trade_buckets (
    start INTEGER PRIMARY KEY, open REAL NOT NULL, high REAL NOT NULL,
    low REAL NOT NULL, close REAL NOT NULL, volume REAL NOT NULL,
    trade_count INTEGER NOT NULL, first_trade REAL NOT NULL, last_trade REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bybit_archive_days(day INTEGER PRIMARY KEY, trades INTEGER NOT NULL);
"""


def day_start(text):
    return int(datetime.combine(date.fromisoformat(text), time(), timezone.utc).timestamp())


def public(path, **args):
    data = C.get_json(API + path + '?' + urlencode(dict(category='linear', symbol=SYMBOL, **args)))
    if data.get('retCode') != 0 or data['result'].get('category') != 'linear':
        raise ValueError('Bybit public endpoint did not return linear data')
    return data['result']['list']


def candles(start, fetch=public):
    """Two pages, restricted to a single completed UTC day."""
    collected = {}
    for offset in (0, 12 * 3600):
        left, right = start + offset - (60 if offset == 0 else 0), start + offset + 12 * 3600
        for row in fetch('kline', interval=1, start=left * 1000, end=right * 1000 - 1, limit=(right - left) // 60):
            stamp = int(row[0])
            if stamp % 60000 or not left * 1000 <= stamp < right * 1000:
                raise ValueError('Bybit candle timestamp outside requested grid')
            at = stamp // 1000
            values = tuple(float(value) for value in row[1:6])
            if len(values) != 5 or not all(map(isfinite, values)):
                raise ValueError('invalid Bybit candle')
            collected[at] = (VENUE, SYMBOL, '1m', at, at + 60, *values, 'bybit:v5:kline')
    return [collected[key] for key in sorted(collected)]


def buckets(stream, start):
    """Build 10s OHLCV using exchange timestamps and archive order for ties."""
    out = {}
    for count, row in enumerate(csv.DictReader(stream), 1):
        if count > 8_000_000:
            raise ValueError('daily archive row limit')
        stamp, price, qty = float(row['timestamp']), float(row['price']), float(row['size'])
        if (row['symbol'] != SYMBOL or not all(map(isfinite, (stamp, price, qty)))
                or not start <= stamp < start + DAY or price <= 0 or qty <= 0):
            raise ValueError('invalid Bybit public trade')
        key = int(stamp) // 10 * 10
        bucket = out.get(key)
        if bucket is None:
            out[key] = [key, price, price, price, price, qty, 1, stamp, stamp]
            continue
        if stamp < bucket[7]:
            bucket[1], bucket[7] = price, stamp
        if stamp >= bucket[8]:
            bucket[4], bucket[8] = price, stamp
        bucket[2] = max(bucket[2], price)
        bucket[3] = min(bucket[3], price)
        bucket[5] += qty
        bucket[6] += 1
    return [out[key] for key in sorted(out)]


def ingest(db, start, trades=None, fetch=public):
    if start % DAY or start + DAY > datetime.now(timezone.utc).timestamp():
        raise ValueError('expected a completed UTC day')
    closed = candles(start, fetch)
    funding = []
    for row in fetch('funding/history', startTime=1000 * start, endTime=1000 * (start + DAY) - 1):
        at, rate = int(row['fundingRateTimestamp']), float(row['fundingRate'])
        if row['symbol'] != SYMBOL or not start * 1000 <= at < (start + DAY) * 1000 or not isfinite(rate):
            raise ValueError('invalid Bybit funding settlement')
        funding.append((VENUE, SYMBOL, at, rate, 'bybit:v5:funding/history'))
    ticks = buckets(trades, start) if trades is not None else None
    if ticks == []:
        raise ValueError('empty Bybit trade file')
    instrument = fetch('instruments-info')
    leverage = float(((instrument[0] if instrument else {}).get('leverageFilter') or {}).get('maxLeverage') or 'nan')
    db.executescript(SCHEMA)
    with C.txn(db):
        if isfinite(leverage) and leverage > 0:   # the venue's max leverage as read now; older bars use it as an assumed term
            db.execute('INSERT OR IGNORE INTO market_terms VALUES (?,?,?)', (SYMBOL, int(datetime.now(timezone.utc).timestamp()), leverage))
        db.executemany('INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)', closed)
        db.executemany('INSERT OR REPLACE INTO funding VALUES (?,?,?,?,?)', funding)
        if ticks is not None:
            db.execute('DELETE FROM bybit_trade_buckets WHERE start>=? AND start<?', (start, start + DAY))
            db.executemany('INSERT INTO bybit_trade_buckets VALUES (?,?,?,?,?,?,?,?,?)', ticks)
            db.execute('INSERT OR REPLACE INTO bybit_archive_days VALUES (?,?)',
                       (start, sum(row[6] for row in ticks)))
    return dict(candles=sum(row[3] >= start for row in closed), funding=len(funding), trade_buckets=None if ticks is None else len(ticks))


def polls(rows, previous_closes=None):
    """OHLCV of the active minute using only trades strictly before poll_at."""
    previous_minute, roll = None, None
    previous_closes = previous_closes or {}
    for at, op, high, low, close, volume, _count, first, last in rows:
        minute = at // 60 * 60
        if minute != previous_minute or roll is None:
            seed = previous_closes.get(minute - 60, op)
            roll = [seed, max(seed, high), min(seed, low), close, volume]
        else:
            roll[1] = max(high, roll[1])
            roll[2] = min(low, roll[2])
            roll[3] = close
            roll[4] += volume
        previous_minute = minute
        yield dict(poll_at=at + 10, candle_start=minute, first_trade=first, last_trade=last,
                   open=roll[0], high=roll[1], low=roll[2], close=roll[3], volume=roll[4],
                   confirmed=at + 10 == minute + 60, seeded=minute - 60 in previous_closes)


def read_poll_rows(db, start, end):
    return db.execute(
        'SELECT * FROM bybit_trade_buckets WHERE start>=? AND start<? ORDER BY start',
        (start // 60 * 60, end),
    ).fetchall()


def minute_closes(db, start, end):
    return dict(db.execute(
        "SELECT start,close FROM bars WHERE venue=? AND symbol=? AND timeframe='1m' "
        "AND start>=? AND end<=?", (VENUE, SYMBOL, start, end),
    ))


def coverage(db, start, end):
    first_minute = ((start + 59) // 60) * 60
    first_bucket = ((start + 9) // 10) * 10
    candle = db.execute(
        "SELECT count(*),min(start),max(end) FROM bars WHERE venue=? AND symbol=? "
        "AND timeframe='1m' AND start>=? AND end<=?", (VENUE, SYMBOL, start, end),
    ).fetchone()
    ticks = db.execute(
        "SELECT count(*),min(start),max(start)+10 FROM bybit_trade_buckets WHERE start>=? AND start+10<=?",
        (start, end),
    ).fetchone()
    funding = db.execute(
        "SELECT count(*) FROM funding WHERE venue=? AND symbol=? AND at_ms>=? AND at_ms<?",
        (VENUE, SYMBOL, start * 1000, end * 1000),
    ).fetchone()[0]
    return dict(candles=candle[0], candle_expected=max(0, (end - first_minute) // 60),
                candle_start=candle[1], candle_end=candle[2], poll_buckets=ticks[0],
                poll_expected=max(0, (end - first_bucket) // 10), poll_start=ticks[1], poll_end=ticks[2],
                funding_settlements=funding)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('utc_day')
    parser.add_argument('--trades', type=Path, help='Official BTCUSDT daily .csv.gz')
    args = parser.parse_args()
    start = day_start(args.utc_day)
    with closing(H.writer(args.archive)) as db:
        if args.trades:
            with gzip.open(args.trades, 'rt', encoding='utf-8', newline='') as stream:
                result = ingest(db, start, stream)
        else:
            result = ingest(db, start)
        print(result)


if __name__ == '__main__':
    main()
