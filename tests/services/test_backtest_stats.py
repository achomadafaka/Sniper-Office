from sniper_office.backtest.metrics import metrics, windows


def test_holdout_windows_are_non_overlapping_and_rolling():
    assert list(windows(list(range(10)), train=3, test=2)) == [
        ((0, 3), (3, 5)), ((2, 5), (5, 7)), ((4, 7), (7, 9)),
    ]


def test_stats_use_net_returns_and_initial_cash_for_drawdown():
    trades = [{"realized": 3, "margin": 10, "entry_fee": 1, "exit_fee": 0, "funding_paid": 0},
              {"realized": -1, "margin": 10, "entry_fee": 0, "exit_fee": 1, "funding_paid": 0}]
    curve = [{"at": 0, "equity": 90, "open": 1}, {"at": 86400, "equity": 105, "open": 0}]
    stats = metrics(trades, curve, 100)
    assert stats["n"] == 2
    assert stats["profit_factor"] == 3
    assert stats["win_rate"] == 0.5
    assert stats["max_drawdown"] == 0.1
    assert stats["exposure"] == 1
    assert stats["cost_share_of_gross"] == 0.5


def test_last_window_may_end_exactly_at_the_final_boundary():
    assert list(windows([0, 1, 2, 3, 4], train=2, test=2)) == [
        ((0, 2), (2, 4)),
    ]


def test_eligibility_uses_positive_net_and_cost_share_needs_positive_total_gross():
    from sniper_office.backtest.metrics import eligible

    assert eligible({"n": 10, "mean_return": 0.001, "mean_cost_return": 0.02}, 10)
    assert not eligible({"n": 10, "mean_return": 0}, 10)
    trades = [{"realized": 3, "margin": 10, "entry_fee": 1, "exit_fee": 0, "funding_paid": 0},
              {"realized": -6, "margin": 10, "entry_fee": 1, "exit_fee": 0, "funding_paid": 0}]
    assert metrics(trades, [], 100)["cost_share_of_gross"] is None
