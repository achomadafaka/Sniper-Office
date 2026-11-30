from contextlib import closing
import json

import pytest

from sniper_office.backtest import Bar
from sniper_office.markets import common as C, strategies as S
from sniper_office.services import replay_history as H, replay_reports as R
from sniper_office.services.replay_workspace import LocalWorkspace


def test_receipt_scope_and_one_strategy_per_backtest():
    cfg = {"hypothesis": "Example", "entry_rule": "When A", "exit_rule": "When B",
           "kill_criterion": "When C", "backtest_id": "bt_test", "min_n": 10}
    report = {"coverage_complete": True,
              "out_of_sample": {"n": 10, "mean_return": 0.1, "mean_cost_return": 0.01}}
    with closing(C.connect(":memory:", C.LEDGER_SCHEMA)) as led:
        led.execute(R.REPORT_SCHEMA)
        led.execute("INSERT INTO bk_backtests VALUES ('bt_test','pilot','a1','e1','perps',1,?)",
                    (json.dumps(report),))
        assert S.register(led, "pilot", "perps", cfg, 100, scope=("a2", "e1"))["backtest_status"] == "untested"
        result = S.register(led, "pilot", "perps", dict(cfg, hypothesis="Scoped"), 101, scope=("a1", "e1"))
        assert result["backtest_status"] == "tested"
        assert S.register(led, "pilot", "perps", dict(cfg, hypothesis="Second"), 102,
                          scope=("a1", "e1"))["backtest_status"] == "untested"


def test_multi_symbol_receipt_failing_breadth_does_not_mark_strategy_tested():
    cfg = {"hypothesis": "Example", "entry_rule": "When A", "exit_rule": "When B",
           "kill_criterion": "When C", "backtest_id": "bt_test", "min_n": 10}
    doc = {"coverage_complete": True, "out_of_sample": {"n": 10, "mean_return": 0.1},
           "symbols": ["A", "B", "C"], "per_symbol": {}, "majority_positive": False}
    with closing(C.connect(":memory:", C.LEDGER_SCHEMA)) as led:
        led.execute(R.REPORT_SCHEMA)
        led.execute("INSERT INTO bk_backtests VALUES ('bt_test','pilot','a1','e1','perps',1,?)", (json.dumps(doc),))
        result = S.register(led, "pilot", "perps", cfg, 100, scope=("a1", "e1"))
    assert result["backtest_status"] == "untested"


@pytest.mark.parametrize("doc_extra", [{}, {"majority_positive": False}, {"majority_positive": "true"}])
def test_multi_symbol_receipt_without_breadth_proof_is_not_tested(doc_extra):
    cfg = {"hypothesis": "Example", "entry_rule": "When A", "exit_rule": "When B",
           "kill_criterion": "When C", "backtest_id": "bt_test", "min_n": 10}
    doc = dict({"coverage_complete": True, "out_of_sample": {"n": 10, "mean_return": 0.1},
                "symbols": ["A", "B", "C"]}, **doc_extra)
    with closing(C.connect(":memory:", C.LEDGER_SCHEMA)) as led:
        led.execute(R.REPORT_SCHEMA)
        led.execute("INSERT INTO bk_backtests VALUES ('bt_test','pilot','a1','e1','perps',1,?)", (json.dumps(doc),))
        result = S.register(led, "pilot", "perps", cfg, 100, scope=("a1", "e1"))
    assert result["backtest_status"] == "untested"


def test_replay_cache_key_changes_with_the_engine(monkeypatch):
    from sniper_office.services import replay_tools as RT
    monkeypatch.setattr(RT.R, "term_rows", lambda *a, **k: [])
    args = dict(symbols=["A"], venue="v", start=0, end=60)
    first = RT._replay_fingerprint(None, b"code", [], **args)
    monkeypatch.setattr(RT, "ENGINE_DIGEST", b"other-engine")
    assert RT._replay_fingerprint(None, b"code", [], **args) != first


def test_report_executes_separate_training_and_holdout(tmp_path):
    code = b"""
class Strategy:
    def __init__(self, params):
        self.n = 0
    def on_bar(self, ctx):
        self.n += 1
        if self.n == 1:
            return {"A": {"side": "long", "margin_usd": 20, "leverage": 1, "sl_pct": 1, "tp_pct": 25}}
        if self.n == 2:
            return {"A": "close"}
        return {}
"""
    bars = [Bar("A", t, t + 60, p, p, p, p, 1) for t, p in
            [(60, 100), (120, 101), (180, 105), (240, 106), (300, 107), (360, 111)]]
    with closing(H.writer(tmp_path / "history.db")) as db:
        db.execute("INSERT INTO market_terms VALUES ('A',1,20)")
        db.execute("INSERT INTO funding VALUES ('hyperliquid','A',1000,0,'fixture')")
        doc = R.report(db, bars, ["A"], code, [{}], 3, 3, {}, 1)
    assert doc["passed"]
    assert doc["folds"][0]["train"] == (60, 240)
    assert doc["cost_model"]["fee_bps_per_side"] == 4.5
    assert doc["cost_model"]["slippage_bps_per_side"] == 2.0
    trade, = doc["folds"][0]["out_of_sample"]["trades"]
    assert trade["entry_at"] == 300
    assert trade["exit_at"] == 360


@pytest.mark.parametrize("returns,passed", [
    ([0.4, -0.02, -0.02], False),
    ([0.02, 0.02, -0.4], False),
    ([0.04, 0.02, -0.02], True),
    ([0.1, None, None], False),
])
def test_report_needs_both_pooled_profit_and_symbol_breadth(monkeypatch, returns, passed):
    symbols = ["A", "B", "C"]
    bars = [Bar(symbol, at, at + 60, 100, 100, 100, 100, 1) for at in (0, 60) for symbol in symbols]
    trades = [dict(instrument=f"hyperliquid:{symbol}", margin=100, realized=value * 100,
                   entry_fee=0.1, exit_fee=0.1, funding_paid=0)
              for symbol, value in zip(symbols, returns) if value is not None]

    def replay(*args):
        return dict(trades=trades, stats=dict(mean_return=0), starting_cash=1000,
                    coverage_complete=True, equity_curve=[dict(at=60, equity=1000, open=0)])

    monkeypatch.setattr(R, "one", replay)
    doc = R.report(None, bars, symbols, b"fixture", [{}], 1, 1, {}, 1)
    assert doc["passed"] is passed
    assert {symbol: doc["per_symbol"][symbol]["mean_return"] for symbol in symbols} == dict(zip(symbols, returns))
    assert doc["out_of_sample"]["n"] == len(trades)


def test_calendar_walk_forward_keeps_window_dates_when_bars_are_missing():
    day = R.DAY_S
    bars = [Bar("A", at*day, (at+1)*day, 100, 100, 100, 100, 1) for at in (0, 1, 5, 6)]
    assert R.window_plan(bars, [{}], 3, 2, calendar=(0, 7*day, day)) == [
        ((0, 3*day), (3*day, 5*day)), ((2*day, 5*day), (5*day, 7*day)),
    ]


def test_source_cannot_follow_a_workspace_symlink(tmp_path):
    (tmp_path / "strategy.py").symlink_to("/etc/passwd")
    with pytest.raises(OSError):
        R.source(tmp_path, "/opt/workspace/strategy.py")


def test_store_keeps_compact_epoch_scoped_receipt_and_workspace_artifacts(tmp_path):
    doc = {"symbols": ["A"], "code_sha256": "sha", "coverage_complete": True,
           "out_of_sample": {"n": 10, "mean_return": 0.15, "mean_cost_return": 0.01},
           "verdict": "Passed", "equity_curve": [{"at": 1, "equity": 100}],
           "timeframe": "5m", "start": 0, "end": 900, "min_n": 10, "passed": True,
           "cost_model": {"fee_bps_per_side": 4.5}, "warning": "Selection raises overfitting risk.",
           "folds": [dict(train=[0, 600], holdout=[600, 900], params={}, train_scores=[dict(n=3)],
                          out_of_sample=dict(trades=["full trade records only in the artifact"]))]}
    with closing(C.connect(":memory:", C.LEDGER_SCHEMA)) as led:
        identifier, files = R.store(led, "pilot", "a1", "e1", 1, doc, tmp_path, artifact_io=LocalWorkspace(tmp_path))
        assert R.recent(led, "e2") == {"state": "known", "rows": []}
        [visible] = R.recent(led, "e1")["rows"]
        assert visible["id"] == identifier and visible["equity_curve"] == doc["equity_curve"]
        receipt = json.loads(led.execute("SELECT report FROM bk_backtests").fetchone()[0])
        for key in ("timeframe", "start", "end", "min_n", "passed", "cost_model", "warning"):
            assert receipt[key] == doc[key]
        assert receipt["folds"] == [dict(train=[0, 600], holdout=[600, 900], params={}, train_scores=[dict(n=3)])]
    assert json.loads((tmp_path / files[0]).read_text()) == doc
    assert (tmp_path / files[1]).read_text().startswith("<svg")
