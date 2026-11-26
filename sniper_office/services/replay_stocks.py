"""Paced, bounded Twelve Data history ingestion for internal research."""

from datetime import datetime
import json
from math import isfinite
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sniper_office import twelvedata as TD
from sniper_office.markets import common as C

INTERVALS = {"1m": ("1min", 60), "5m": ("5min", 300), "1h": ("1h", 3600), "1d": ("1day", 86400)}
SCHEMA = """
CREATE TABLE IF NOT EXISTS stock_requests(day INTEGER PRIMARY KEY, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS stock_refresh(symbol TEXT, timeframe TEXT, day INTEGER,
    PRIMARY KEY(symbol,timeframe));
"""
DAY_LIMIT = 128


def collect(db, cfg, symbols, now, *, fetch=TD.fetch, sleep=time.sleep):
    """Cache completed bars by UTC day; reserve credits before network use."""
    db.executescript(SCHEMA)
    day = now // 86400
    loaded = {}
    delay = False
    for symbol in dict.fromkeys(symbols):
        if not isinstance(symbol, str) or not TD.SYMBOL.fullmatch(symbol):
            continue
        loaded[symbol] = {}
        for timeframe, (interval, seconds) in INTERVALS.items():
            if db.execute("SELECT 1 FROM stock_refresh WHERE symbol=? AND timeframe=? AND day=?",
                          (symbol, timeframe, day)).fetchone():
                continue
            latest = db.execute(
                "SELECT max(start) FROM bars WHERE venue='twelvedata' AND symbol=? AND timeframe=?",
                (symbol, timeframe),
            ).fetchone()[0]
            params = {"symbol": symbol, "interval": interval, "outputsize": 151}
            total = 0
            success = True
            for _ in range(4):
                with C.txn(db):
                    credit = db.execute(
                        "INSERT INTO stock_requests VALUES (?,1) "
                        "ON CONFLICT(day) DO UPDATE SET n=n+1 WHERE n<?", (day, DAY_LIMIT),
                    )
                    if not credit.rowcount:
                        return loaded
                if delay:
                    sleep(10)
                delay = True
                reply = fetch(cfg, "time_series", params, want=150)
                data = json.loads(reply["content"][0]["text"])
                if data.get("state") != "ok":
                    if data.get("code") in (429, "429") or data.get("reason") == "key_missing":
                        return loaded
                    success = False
                    break
                rows = parse(data, symbol, timeframe, seconds, now)
                with C.txn(db):
                    db.executemany("INSERT OR IGNORE INTO bars VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
                total += len(rows)
                if not rows or (latest is not None and rows[0][3] <= latest):
                    break
                oldest = datetime.fromtimestamp(rows[0][3] - 1, ZoneInfo(data["bar_timezone"]))
                next_end = oldest.strftime("%Y-%m-%d %H:%M:%S")
                if params.get("end_date") and next_end >= params["end_date"]:
                    success = False
                    break
                params["end_date"] = next_end
            loaded[symbol][timeframe] = total
            if success:
                db.execute("INSERT OR REPLACE INTO stock_refresh VALUES (?,?,?)", (symbol, timeframe, day))
    return loaded


def parse(data, symbol, timeframe, seconds, now):
    # Use the provider's listing time zone, then archive epoch seconds.
    try:
        zone = ZoneInfo(data["bar_timezone"])
    except (KeyError, ValueError, ZoneInfoNotFoundError):
        return []
    result = []
    for raw in data.get("rows", ()):
        try:
            stamp = int(datetime.fromisoformat(raw[0]).replace(tzinfo=zone).timestamp())
            prices = tuple(float(item) for item in raw[1:])
        except (IndexError, TypeError, ValueError, OverflowError):
            continue
        if stamp + seconds <= now and len(prices) == 5 and all(map(isfinite, prices)):
            result.append(("twelvedata", symbol, timeframe, stamp, stamp + seconds, *prices,
                           "twelvedata:time_series"))
    return sorted(result, key=lambda row: row[3])
