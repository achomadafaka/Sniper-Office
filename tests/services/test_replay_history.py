from contextlib import closing

from sniper_office.services import replay_history as H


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
