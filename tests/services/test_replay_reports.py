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
    trade, = doc["folds"][0]["out_of_sample"]["trades"]
    assert trade["entry_at"] == 300
    assert trade["exit_at"] == 360


def test_source_cannot_follow_a_workspace_symlink(tmp_path):
    (tmp_path / "strategy.py").symlink_to("/etc/passwd")
    with pytest.raises(OSError):
        R.source(tmp_path, "/opt/workspace/strategy.py")


def test_store_keeps_compact_epoch_scoped_receipt_and_workspace_artifacts(tmp_path):
    doc = {"symbols": ["A"], "code_sha256": "sha", "coverage_complete": True,
           "out_of_sample": {"n": 10, "mean_return": 0.15, "mean_cost_return": 0.01},
           "verdict": "Passed", "equity_curve": [{"at": 1, "equity": 100}], "folds": []}
    with closing(C.connect(":memory:", C.LEDGER_SCHEMA)) as led:
        identifier, files = R.store(led, "pilot", "a1", "e1", 1, doc, tmp_path, artifact_io=LocalWorkspace(tmp_path))
        assert R.recent(led, "e2") == {"state": "known", "rows": []}
        [visible] = R.recent(led, "e1")["rows"]
        assert visible["id"] == identifier and visible["equity_curve"] == doc["equity_curve"]
        receipt = json.loads(led.execute("SELECT report FROM bk_backtests").fetchone()[0])
        assert "folds" not in receipt
    assert json.loads((tmp_path / files[0]).read_text()) == doc
    assert (tmp_path / files[1]).read_text().startswith("<svg")
