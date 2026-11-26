"""Append completed, source-labelled observations to the replay archive."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlencode

from sniper_office.backtest import Bar
from sniper_office.markets import common as C
from sniper_office.markets.perps import HL

INTERVALS = {"1m": 60, "5m": 300, "1h": 3600, "4h": 14400, "1d": 86400}
SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_metadata(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bars(
    venue TEXT, symbol TEXT, timeframe TEXT, start INTEGER, end INTEGER,
    open REAL, high REAL, low REAL, close REAL, volume REAL, source TEXT,
    PRIMARY KEY(venue,symbol,timeframe,start)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS funding(
    venue TEXT, symbol TEXT, at_ms INTEGER, rate REAL, source TEXT,
    PRIMARY KEY(venue,symbol,at_ms)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS outcome_prices(
    token TEXT, at INTEGER, resolution INTEGER, price REAL, source TEXT,
    PRIMARY KEY(token,at,resolution)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sports_lines(
    game_id TEXT PRIMARY KEY, league TEXT, start INTEGER, at INTEGER,
    home REAL, away REAL, draw REAL, providers TEXT
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS market_terms(
    symbol TEXT, at INTEGER, max_leverage REAL,
    PRIMARY KEY(symbol,at)
) WITHOUT ROWID;
"""


def writer(path):
    return C.connect(path, SCHEMA)


def reader(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def read_bars(db, venue, symbols, timeframe, start, end, *, after=None):
    if not 0 < len(symbols) <= 32 or timeframe not in INTERVALS or start >= end:
        raise ValueError("expected 1-32 symbols, a supported timeframe, and start < end")
    markers = ",".join("?" for _ in symbols)
    cursor = (start, "") if after is None else after
    rows = db.execute(
        f"SELECT symbol,start,end,open,high,low,close,volume FROM bars "
        f"WHERE venue=? AND symbol IN ({markers}) AND timeframe=? "
        f"AND start>=? AND start<? AND end<=? AND (start,symbol)>(?,?) "
        f"ORDER BY start,symbol LIMIT 100001",
        (venue, *symbols, timeframe, start, end, end, *cursor),
    )
    for index, row in enumerate(rows):
        if index == 100000:
            raise ValueError("bar limit exceeded")
        yield Bar(*row)


def native_candles(db, symbol, timeframe, raw, now):
    step = INTERVALS[timeframe]
    rows = []
    for item in raw:
        start, end = int(item["t"]) // 1000, (int(item["T"]) + 1) // 1000
        if end <= now and end == start + step:
            rows.append(("hyperliquid", symbol, timeframe, start, end,
                         *(float(item[key]) for key in ("o", "h", "l", "c", "v")),
                         "hyperliquid:candleSnapshot"))
    with C.txn(db):
        db.executemany("INSERT OR IGNORE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)


def import_research(db, path, now):
    """Read native historic funding and separate hourly reference-venue bars."""
    with closing(reader(path)) as src, C.txn(db):
        rows = src.execute(
            "SELECT venue,asset,'1h',timestamp_ms/1000,timestamp_ms/1000+3600,"
            "open,high,low,close,volume,'hl_research.db:price_history' "
            "FROM price_history WHERE venue='binance' AND timestamp_ms%3600000=0 "
            "AND timestamp_ms/1000+3600<=?", (now,),
        )
        db.executemany("INSERT OR IGNORE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        rows = src.execute(
            "SELECT 'hyperliquid',asset,timestamp_ms,funding_rate,"
            "'hl_research.db:hl_funding_history' FROM hl_funding_history "
            "WHERE timestamp_ms<=? AND funding_rate IS NOT NULL", (now * 1000,),
        )
        db.executemany("INSERT OR IGNORE INTO funding VALUES (?,?,?,?,?)", rows)


def office_snapshot(db, path, now):
    with closing(reader(path)) as feed, C.txn(db):
        tables = {row[0] for row in feed.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "mk_perp_candles" in tables:
            rows = feed.execute(
                "SELECT 'hyperliquid',coin,interval,start_ts,start_ts+3600,open,high,low,close,"
                "volume,'office:mk_perp_candles' FROM mk_perp_candles "
                "WHERE status='ok' AND interval='1h' AND start_ts+3600<=?", (now,),
            )
            db.executemany("INSERT OR IGNORE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        if "mk_perp_ticks" in tables:
            # Replay boundaries are integer seconds. Round up to prevent using
            # a tick at 10.25 during the boundary at 10.
            rows = feed.execute("""
                WITH observed AS (
                    SELECT coin,CAST(fetched_at AS INTEGER)+(fetched_at>CAST(fetched_at AS INTEGER)) AS at,
                           fetched_at,id,max_leverage
                    FROM mk_perp_ticks
                    WHERE venue='hyperliquid' AND fetched_at>=0 AND fetched_at<=?
                      AND coin<>'' AND max_leverage>=1 AND max_leverage<1e6
                ), last_in_second AS (
                    SELECT *,row_number() OVER (PARTITION BY coin,at ORDER BY fetched_at DESC,id DESC) AS rn
                    FROM observed
                ), changes AS (
                    SELECT coin,at,max_leverage,lag(max_leverage) OVER (PARTITION BY coin ORDER BY at) AS prior
                    FROM last_in_second WHERE rn=1 AND at<=?
                )
                SELECT coin,at,max_leverage FROM changes WHERE prior IS NOT max_leverage
                """, (now, now))
            db.executemany("INSERT OR IGNORE INTO market_terms VALUES (?,?,?)", rows)
        if {"mk_sports_games", "mk_sports_lines"} <= tables:
            rows = feed.execute(
                "SELECT g.game_id,g.league,g.start_ts,l.fetched_at,g.fair_home,l.fair_away,"
                "l.fair_draw,l.bookmakers_json FROM mk_sports_games g JOIN mk_sports_lines l "
                "USING(game_id) WHERE l.fetched_at<g.start_ts AND l.fetched_at<=? "
                "AND g.fetched_at=l.fetched_at AND g.state='pre' AND g.fair_home IS NOT NULL",
                (now,),
            )
            db.executemany(
                "INSERT INTO sports_lines VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(game_id) "
                "DO UPDATE SET league=excluded.league,start=excluded.start,at=excluded.at,"
                "home=excluded.home,away=excluded.away,draw=excluded.draw,providers=excluded.providers "
                "WHERE excluded.at>sports_lines.at", rows,
            )
        if "mk_pm_markets" in tables:
            rows = feed.execute(
                "SELECT yes_token FROM mk_pm_markets WHERE yes_token IS NOT NULL UNION "
                "SELECT no_token FROM mk_pm_markets WHERE no_token IS NOT NULL"
            )
            return [token for token, in rows]
        return []


def collect_prices(db, tokens, request):
    """Each token's price history; a token whose fetch fails is logged and skipped. Returns the failed count."""
    failed = 0
    for token in tokens:
        try:
            _collect_token_prices(db, token, request)
        except (OSError, ValueError, KeyError) as e:     # URLError/timeout, bad JSON or cursor, malformed doc
            failed += 1
            print(json.dumps({"token": token, "error": repr(e)}), flush=True)
    return failed


def _collect_token_prices(db, token, request):
    params = {"token_id": token, "interval": "max"}
    seen = set()
    while True:
        doc = request("https://data-api.polymarket.com/v2/prices-history?" + urlencode(params))
        points = [(token, int(item["timestamp"]), int(item["resolution_seconds"]),
                   float(item["price"]), "polymarket:data-api-v2")
                  for item in doc["data"] if 0 <= float(item["price"]) <= 1]
        with C.txn(db):
            db.executemany("INSERT OR IGNORE INTO outcome_prices VALUES (?,?,?,?,?)", points)
        pagination = doc["pagination"]
        if not pagination["has_more"]:
            break
        cursor = pagination["next_cursor"]
        if not cursor or cursor in seen:
            raise ValueError("price history cursor did not advance")
        seen.add(cursor)
        params["cursor"] = cursor


def paced_request(get_json):
    next_request = 0.0

    def request(url, body=None):
        nonlocal next_request
        time.sleep(max(0.0, next_request - time.monotonic()))
        next_request = time.monotonic() + 10.0
        return get_json(url, body)

    return request


class PublicHistory:
    def __init__(self, get_json=C.get_json):
        self.get_json = paced_request(get_json)

    def request(self, payload):
        return self.get_json(HL, payload)

    def collect(self, db, now, funding_days):
        universe = self.request({"type": "meta"})["universe"]
        for asset in universe:
            if asset.get("isDelisted"):
                continue
            symbol = asset["name"]
            db.execute("INSERT OR IGNORE INTO market_terms VALUES (?,?,?)",
                       (symbol, now, float(asset["maxLeverage"])))
            for timeframe, step in INTERVALS.items():
                if timeframe == "1d":
                    continue
                previous = db.execute(
                    "SELECT max(end) FROM bars WHERE venue='hyperliquid' AND symbol=? AND timeframe=? "
                    "AND source='hyperliquid:candleSnapshot'",
                    (symbol, timeframe),
                ).fetchone()[0]
                start = max(previous or 0, now - 5000 * step)
                if now // step * step <= start:
                    continue
                raw = self.request({"type": "candleSnapshot", "req": {
                    "coin": symbol, "interval": timeframe,
                    "startTime": start * 1000, "endTime": now * 1000,
                }})
                native_candles(db, symbol, timeframe, raw, now)
            self.collect_funding(db, symbol, now, funding_days)

    def collect_funding(self, db, symbol, now, days):
        floor = (now - days * 86400) * 1000
        previous = db.execute(
            "SELECT max(at_ms) FROM funding WHERE venue='hyperliquid' AND symbol=? "
            "AND source='hyperliquid:fundingHistory'", (symbol,),
        ).fetchone()[0]
        start, end = max(floor, (previous or 0) + 1), now * 1000
        while start < end:
            stop = min(start + 7 * 86400 * 1000, end)
            raw = self.request({"type": "fundingHistory", "coin": symbol,
                                "startTime": start, "endTime": stop})
            rows = [("hyperliquid", symbol, int(row["time"]), float(row["fundingRate"]),
                     "hyperliquid:fundingHistory") for row in raw
                    if start <= int(row["time"]) <= stop]
            with C.txn(db):
                db.executemany("INSERT OR IGNORE INTO funding VALUES (?,?,?,?,?)", rows)
            start = stop + 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--import-only", action="store_true")
    mode.add_argument("--stocks-only", action="store_true")
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    now = int(time.time())
    with closing(writer(cfg.get("history_db", "run/data/history.db"))) as db:
        original = cfg.get("research_archive_dir")
        if original:
            db.execute("INSERT OR REPLACE INTO archive_metadata VALUES ('research_root',?)", (original,))
        research = cfg.get("research_db") or (Path(original) / "hl_research.db" if original else None)
        if research:
            import_research(db, research, now)
        tokens = office_snapshot(db, cfg["markets_db"], now) if cfg.get("markets_db") else []
        if not args.import_only and cfg.get("twelvedata"):
            from . import replay_stocks
            stocks = cfg.get("stock_symbols", [])
            if cfg.get("stocks_config"):
                stocks = json.loads(Path(cfg["stocks_config"]).read_text()).get("symbols", [])
            print(json.dumps({"stock_samples": replay_stocks.collect(db, cfg["twelvedata"], stocks, now)}))
        if not args.import_only and not args.stocks_only:
            PublicHistory().collect(db, now, int(cfg.get("funding_days", 30)))
            tokens = cfg.get("outcome_tokens", tokens)
            if tokens and collect_prices(db, tokens, paced_request(C.get_json)) == len(tokens):
                raise SystemExit("every outcome token's price history failed")


if __name__ == "__main__":
    main()
