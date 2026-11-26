from contextlib import closing

import pytest

from sniper_office.backtest import Bar
from sniper_office.markets import books as B, common as C
from sniper_office.services.bar_book import run


def test_round_trip_matches_paper_book():
    bars = [Bar("BTC", t, t + 3600, p, max(p, 102), p, 102, 1)
            for t, p in [(3600, 100), (7200, 101), (10800, 102)]]
    entry = dict(side="long", margin_usd=25, leverage=3, sl_pct=5, tp_pct=20)
    result = run(bars, lambda at, completed: {7200: {"BTC": entry},
                                             10800: {"BTC": "close"}}.get(at, {}),
                 terms=lambda symbol, at: (0.0001, 20))
    with closing(C.connect(":memory:", C.LEDGER_SCHEMA)) as led, closing(
        C.connect(":memory:", C.FEED_SCHEMA)
    ) as feed:
        led.execute("INSERT INTO bk_strategies(strategy_id,lane,owner_role,status,created_at) "
                    "VALUES ('ref','perps','replay','testing',0)")
        pol = B.policy({"review_gate": False})
        for at, px in [(7200, 101), (10800, 102)]:
            feed.execute("INSERT INTO mk_perp_ticks(venue,coin,mark,mid,funding,funding_h,"
                         "max_leverage,source,fetched_at) VALUES ('hyperliquid','BTC',?,?,.0001,1,20,'ref',?)",
                         (px, px, at))
            if at == 7200:
                args = dict(entry, coin="BTC", strategy="ref", thesis="Replay parity",
                            disproof="Replay parity", exit_plan="Replay parity")
                opened = B.place(led, feed, "demo", "perps", args, at, pol)
                assert opened["state"] == "filled"
            else:
                B.engine_tick(led, feed, at, pol)
                B.manual_exit(led, feed, opened["pos_id"], "demo", "test", at, pol)
        expected = led.execute("SELECT * FROM bk_positions").fetchone()
    [trade] = result["trades"]
    for name in ("entry_price", "exit_price", "entry_fee", "exit_fee", "funding_paid", "realized"):
        assert trade[name] == pytest.approx(expected[name])


def test_intrabar_stop_wins_when_stop_and_target_touch():
    bars = [Bar("BTC", 60, 120, 100, 100, 100, 100, 1),
            Bar("BTC", 120, 180, 100, 135, 90, 105, 1)]
    entry = dict(side="long", margin_usd=25, leverage=3, sl_pct=5, tp_pct=10)
    result = run(bars, lambda at, completed: {120: {"BTC": entry}}.get(at, {}),
                 terms=lambda symbol, at: (0, 20))
    [trade] = result["trades"]
    assert trade["exit_reason"] == "stop_loss"
    assert trade["exit_at"] == 180
    assert trade["exit_price"] == pytest.approx(trade["entry_price"] * 0.95)


@pytest.mark.parametrize(("side", "high", "low", "stop_factor"),
                         [("long", 135, 20, .95), ("short", 180, 60, 1.05)])
def test_intrabar_stop_between_entry_and_liquidation_wins(side, high, low, stop_factor):
    bars = [Bar("BTC", 60, 120, 100, 100, 100, 100, 1),
            Bar("BTC", 120, 180, 100, high, low, 100, 1)]
    entry = dict(side=side, margin_usd=25, leverage=5, sl_pct=5, tp_pct=10)
    result = run(bars, lambda at, completed: {120: {"BTC": entry}}.get(at, {}),
                 terms=lambda symbol, at: (0, 20))
    [trade] = result["trades"]
    assert trade["exit_reason"] == "stop_loss"
    assert trade["exit_price"] == pytest.approx(trade["entry_price"] * stop_factor)


def test_open_gap_through_stop_and_liquidation_uses_paper_liquidation_price():
    bars = [Bar("BTC", 60, 120, 100, 100, 100, 100, 1),
            Bar("BTC", 120, 180, 100, 101, 99, 100, 1),
            Bar("BTC", 180, 240, 20, 101, 20, 100, 1)]
    entry = dict(side="long", margin_usd=25, leverage=5, sl_pct=5, tp_pct=10)
    result = run(bars, lambda at, completed: {120: {"BTC": entry}}.get(at, {}),
                 terms=lambda symbol, at: (0, 20))
    [trade] = result["trades"]
    assert trade["exit_at"] == 180
    assert trade["exit_reason"] == "liquidated"
    assert trade["exit_price"] == pytest.approx(B.perp_liq_price(trade["entry_price"], "long", 5, 20))
