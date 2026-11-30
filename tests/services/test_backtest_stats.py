from sniper_office.backtest.metrics import metrics, windows
from sniper_office.services import replay_reports as reports


def test_maker_sensitivity_reprices_explicit_limit_entries_only_and_preserves_baseline():
    common = dict(realized=-0.3, margin=100, qty=1, entry_fee=.45, exit_fee=.45, funding_paid=0,
                  entry_slippage_cost=.2, slippage_cost=.4, ambiguous_rail_bar=False)
    market = dict(common, entry_order_type='market', ambiguous_rail_bar=True)
    limit = dict(common, entry_order_type='limit', entry_limit_price=100)
    missing = dict(common, entry_order_type='limit')
    report = dict(passed=False, folds=[{'out_of_sample': {'trades': [market, limit, missing], 'starting_cash': 1000}}])
    reports.add_fidelity(report, source_timeframe='5m', tested_timeframe='5m', deviations=[], intraday=True,
                         video_rule=True)
    assert report['passed'] is False and report['maker_sensitivity']['eligible_entries'] == 1
    assert report['maker_sensitivity']['stats']['mean_return'] > -0.003
    assert report['ambiguous_bars']['trade_count'] == 1 and report['ambiguous_bars']['share'] == 1/3
    assert report['ambiguous_bars']['recommendation'] == 'Rerun the holdout on 1m bars.'
    assert market['realized'] == limit['realized'] == missing['realized'] == -0.3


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
