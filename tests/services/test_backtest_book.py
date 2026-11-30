from contextlib import closing

import pytest

from sniper_office.backtest import Bar
from sniper_office.markets import books as B, common as C
from sniper_office.services import bar_book
from sniper_office.services.bar_book import run


def test_round_trip_matches_paper_book():
    bars = [Bar("BTC", t, t + 3600, p, max(p, 102), p, 102, 1)
            for t, p in [(3600, 100), (7200, 101), (10800, 102)]]
    entry = dict(side="long", margin_usd=25, leverage=3, sl_pct=5, tp_pct=20)
    result = run(bars, lambda at, completed, positions: {7200: {"BTC": entry},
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


@pytest.mark.parametrize(("side", "leverage", "high", "low", "close", "stop_factor"),
                         [("long", 3, 135, 90, 105, .95), ("long", 5, 135, 20, 100, .95), ("short", 5, 180, 60, 100, 1.05)])
def test_intrabar_stop_wins_over_target_and_liquidation(side, leverage, high, low, close, stop_factor):
    bars = [Bar("BTC", 60, 120, 100, 100, 100, 100, 1),
            Bar("BTC", 120, 180, 100, high, low, close, 1)]
    entry = dict(side=side, margin_usd=25, leverage=leverage, sl_pct=5, tp_pct=10)
    result = run(bars, lambda at, completed, positions: {120: {"BTC": entry}}.get(at, {}),
                 terms=lambda symbol, at: (0, 20))
    [trade] = result["trades"]
    assert trade["exit_reason"] == "stop_loss"
    assert trade['ambiguous_rail_bar'] is (side == 'long' or low < 90)
    assert trade['entry_order_type'] == 'market'
    assert trade["exit_at"] == 180
    assert trade["exit_price"] == pytest.approx(trade["entry_price"] * stop_factor)


def test_open_gap_through_stop_and_liquidation_uses_paper_liquidation_price():
    bars = [Bar("BTC", 60, 120, 100, 100, 100, 100, 1),
            Bar("BTC", 120, 180, 100, 101, 99, 100, 1),
            Bar("BTC", 180, 240, 20, 101, 20, 100, 1)]
    entry = dict(side="long", margin_usd=25, leverage=5, sl_pct=5, tp_pct=10)
    result = run(bars, lambda at, completed, positions: {120: {"BTC": entry}}.get(at, {}),
                 terms=lambda symbol, at: (0, 20))
    [trade] = result["trades"]
    assert trade['ambiguous_rail_bar'] is False
    assert trade["exit_at"] == 180
    assert trade["exit_reason"] == "liquidated"
    assert trade["exit_price"] == pytest.approx(B.perp_liq_price(trade["entry_price"], "long", 5, 20))


def test_strategy_sees_position_state_after_fills_and_same_bar_exits():
    """The entry check sees orders filled at the previous boundary and rail exits inside the bar just completed."""
    bars = [Bar("BTC", 3600, 7200, 100, 100, 100, 100, 1),
            Bar("BTC", 7200, 10800, 100, 101, 99.5, 100, 1),     # entry fills at 7200 open; no rail touched
            Bar("BTC", 10800, 14400, 100, 100, 90, 92, 1)]       # the low crosses the 5% stop inside this bar
    seen = {}

    def on_bar(at, completed, positions):
        seen[at] = {sym: [pos["side"] for pos in rows] for sym, rows in positions.items()}
        return {"BTC": dict(side="long", margin_usd=25, leverage=3, sl_pct=5, tp_pct=20)} if at == 7200 else {}

    run(bars, on_bar, terms=lambda symbol, at: (0.0, 20))
    assert seen[7200] == {}               # nothing ordered yet
    assert seen[10800] == {"BTC": ["long"]}  # the 7200 order filled before this check
    assert seen[14400] == {}               # stopped out inside the bar: flat at the check


def test_repeated_entries_are_all_visible_and_close_exits_all():
    bars = [Bar("BTC", t, t + 3600, 100, 100.5, 99.8, 100, 1) for t in (3600, 7200, 10800, 14400, 18000)]
    seen = {}
    entry = dict(side="long", margin_usd=25, leverage=3, sl_pct=5, tp_pct=20)

    def on_bar(at, completed, positions):
        seen[at] = len(positions.get("BTC", []))
        return {7200: {"BTC": entry}, 10800: {"BTC": entry}, 14400: {"BTC": "close"}}.get(at, {})

    result = run(bars, on_bar, terms=lambda symbol, at: (0.0, 20))
    assert [seen[at] for at in (7200, 10800, 14400, 18000)] == [0, 1, 2, 0]
    assert not result["equity_curve"][-1]["open"]


def test_private_replay_index_keeps_trades_marks_and_context_identical(monkeypatch):
    bars = [Bar(symbol, at, at + 300, price, price + 2, price - 1, price + 1, 1)
            for at, price in ((0, 100), (300, 101), (600, 110), (900, 112)) for symbol in ("A", "B")]
    entry = dict(side="long", margin_usd=20, leverage=2, sl_pct=2, tp_pct=20)

    def replay():
        seen = []

        def on_bar(at, completed, positions):
            seen.append((at, positions))
            return {300: {"A": entry, "B": dict(entry, side="short")},
                    900: {"A": "close", "B": "close"}}.get(at, {})

        return run(bars, on_bar, terms=lambda symbol, at: (0.0001, 20)), seen

    indexed, observed = replay()
    monkeypatch.setattr(bar_book, "_OPEN_POSITIONS_SQL", "SELECT * FROM bk_positions WHERE status='open'")
    assert indexed["trades"] and any(positions for _, positions in observed)
    assert replay() == (indexed, observed)
