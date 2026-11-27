from contextlib import closing

from sniper_office.services import replay_history as H
from sniper_office.services.replay_reports import terms


def test_native_bars_exclude_partial_and_iterate_read_only(tmp_path):
    path = tmp_path / "history.db"
    raw = [dict(t=60000, T=119999, o="10", h="12", l="9", c="11", v="1"),
           dict(t=120000, T=179999, o="11", h="13", l="10", c="12", v="1")]
    with closing(H.writer(path)) as db:
        H.native_candles(db, "A", "1m", raw, 150)
        H.native_candles(db, "A", "1m", raw, 150)
    with closing(H.reader(path)) as db:
        bars = list(H.read_bars(db, "hyperliquid", ["A"], "1m", 0, 150))
        assert [(b.start, b.end, b.close) for b in bars] == [(60, 120, 11)]
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1


def test_price_points_paginate_without_creating_candles(tmp_path):
    pages = iter([
        {"data": [{"timestamp": 4, "price": "0.2", "resolution_seconds": 3600}],
         "pagination": {"has_more": True, "next_cursor": "next?"}},
        {"data": [{"timestamp": 8, "price": "0.4", "resolution_seconds": 3600}],
         "pagination": {"has_more": False}},
    ])
    urls = []

    def request(url):
        urls.append(url)
        return next(pages)

    with closing(H.writer(tmp_path / "history.db")) as db:
        H.collect_prices(db, ["5"], request)
        assert [row[0] for row in db.execute("SELECT at FROM outcome_prices ORDER BY at")] == [4, 8]
        assert db.execute("SELECT count(*) FROM bars").fetchone()[0] == 0
    assert "cursor=next%3F" in urls[1]


def test_office_snapshot_imports_point_in_time_leverage(tmp_path):
    feed_path = tmp_path / "feed.db"
    with closing(H.C.connect(feed_path, H.C.FEED_SCHEMA)) as feed:
        feed.executemany(
            "INSERT INTO mk_perp_ticks(venue,coin,max_leverage,fetched_at,source) VALUES (?,?,?,?,'fixture')",
            [("hyperliquid", "BTC", 40, 10.25), ("hyperliquid", "BTC", 40, 12),
             ("hyperliquid", "BTC", 30, 15.8), ("hyperliquid", "BTC", 20, 15.9),
             ("hyperliquid", "BTC", None, 17), ("hyperliquid", "BTC", 10, 21),
             ("other", "BTC", 100, 1)],
        )
    with closing(H.writer(tmp_path / "history.db")) as db:
        db.execute("INSERT INTO funding VALUES ('hyperliquid','BTC',1000,0,'fixture')")
        H.office_snapshot(db, feed_path, 20)
        H.office_snapshot(db, feed_path, 20)
        assert [tuple(row) for row in db.execute("SELECT at,max_leverage FROM market_terms ORDER BY at")] == [
            (11, 40), (16, 20),
        ]
        lookup, missing = terms(db)
        assert lookup("BTC", 15) == (0, 40) and lookup.assumed == set()
        assert lookup("BTC", 10) == (0, 40)   # before the first observation: that observation, named as assumed
        assert lookup.assumed == {"BTC"} and missing == set()
        assert lookup("ETH", 15) == (None, None) and missing == {"ETH"}   # nothing observed at all stays missing
        assert lookup("BTC", 16) == (0, 20)


def test_stock_history_honors_cache_and_only_keeps_completed_rows(tmp_path):
    import json
    from datetime import datetime, timezone
    from sniper_office.services import replay_stocks

    now = int(datetime(2026, 11, 25, 20, 50, tzinfo=timezone.utc).timestamp())
    called = []

    def fetch(cfg, endpoint, params, want):
        called.append(dict(params))
        rows = [] if "end_date" in params else [
            ["2026-11-24 15:00:00", 10, 11, 9, 10, 100],
            ["2026-11-25 15:49:00", 10, 11, 9, 10, 100],
        ]
        doc = {"state": "ok", "bar_timezone": "America/New_York", "rows": rows}
        return {"content": [{"text": json.dumps(doc)}]}

    with closing(H.writer(tmp_path / "history.db")) as db:
        replay_stocks.collect(db, {}, ["SPY"], now, fetch=fetch, sleep=lambda _: None)
        assert db.execute("SELECT n FROM stock_requests").fetchone()[0] == 8
        replay_stocks.collect(db, {}, ["SPY"], now, fetch=fetch, sleep=lambda _: None)
        assert len(called) == 8
        assert [item.end for item in H.read_bars(db, "twelvedata", ["SPY"], "1m", 0, now)][-1] == now
        assert len(list(H.read_bars(db, "twelvedata", ["SPY"], "5m", 0, now))) == 1


def test_price_timeout_skips_token_and_keeps_others(tmp_path, capsys):
    import urllib.error

    def request(url):
        if "token_id=bad" in url:
            raise urllib.error.URLError("timed out")
        return {"data": [{"timestamp": 4, "price": "0.2", "resolution_seconds": 3600}], "pagination": {"has_more": False}}

    with closing(H.writer(tmp_path / "history.db")) as db:
        assert H.collect_prices(db, ["bad", "good"], request) == 1
        assert [r[0] for r in db.execute("SELECT token FROM outcome_prices")] == ["good"]
        assert H.collect_prices(db, ["bad"], request) == 1
    assert '"token": "bad"' in capsys.readouterr().out


def test_office_snapshot_bars_do_not_stop_the_native_backfill(tmp_path):
    # Recent Office candles must not count as history already fetched.
    now = 100 * 3600
    calls = []

    class Fake(H.PublicHistory):
        def request(self, payload):
            if payload["type"] == "meta":
                return {"universe": [{"name": "BTC", "maxLeverage": 40}]}
            if payload["type"] == "candleSnapshot":
                calls.append((payload["req"]["interval"], payload["req"]["startTime"] // 1000))
            return []

    with closing(H.writer(tmp_path / "history.db")) as db:
        db.execute("INSERT INTO bars VALUES ('hyperliquid','BTC','1h',?,?,1,1,1,1,1,'office:mk_perp_candles')",
                   (now - 3600, now))
        Fake(get_json=None).collect(db, now, 0)
    assert ("1h", 0) in calls
    assert any(interval == "1d" for interval, _ in calls)   # daily bars are backfilled too
