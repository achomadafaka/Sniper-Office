from types import SimpleNamespace
import json
import sqlite3

import pytest

from sniper_office.markets import common as C
from sniper_office.services import replay_tools as R
from sniper_office.services.replay_workspace import LocalWorkspace


def test_saved_research_strategy_runs_once_per_manifest_and_source(tmp_path, monkeypatch):
    role = "trader"
    monkeypatch.setattr(R.T, "role_of", lambda _: role)
    monkeypatch.setattr(R, "SandboxWorkspace", lambda tools: LocalWorkspace(tools.workspace))
    tools = SimpleNamespace(workspace=tmp_path, _names=lambda: {"backtest_run"})
    manifest = dict(path_to_strategy_file="strategy.py", symbols=["BTC"], timeframe="1m", start=0, end=60)
    (tmp_path / "backtest.json").write_text(json.dumps(manifest))
    strategy = tmp_path / "strategy.py"
    strategy.write_text("# first version")
    launches = []

    def run(_, *, snapshot, **job):
        launches.append((job, snapshot[1]))
        return R.T.out({"state": "known", "backtest_id": "bt_fixture"})

    monkeypatch.setattr(R, "_backtest_run", run)
    assert R.automatic_backtest(tools, None) is None
    assert not launches
    role = "researcher"
    digest, result = R.automatic_backtest(tools, None)
    assert result == {"state": "known", "backtest_id": "bt_fixture"}
    assert launches == [(manifest, b"# first version")]
    assert R.automatic_backtest(tools, digest) is None
    strategy.write_text("# second version")
    next_digest, _ = R.automatic_backtest(tools, digest)
    assert next_digest != digest and launches[-1][1] == b"# second version"
    manifest["end"] = 120
    (tmp_path / "backtest.json").write_text(json.dumps(manifest))
    assert R.automatic_backtest(tools, next_digest)[0] != next_digest


def test_receipts_separate_workspace_ledger_and_coverage(tmp_path, monkeypatch):
    monkeypatch.setattr(R.T, "role_of", lambda _: "researcher")
    monkeypatch.setattr(R, "SandboxWorkspace", lambda tools: LocalWorkspace(tools.workspace))
    tools = SimpleNamespace(clock=lambda: 100, cfg={"markets_ledger_db": tmp_path / "ledger.db",
                            "history_db": tmp_path / "history.db"}, workspace=tmp_path)
    def run():
        result = R.backtest_run(tools, path_to_strategy_file="strategy.py",
                                symbols=["BTC"], timeframe="1m", start=0, end=60)
        return json.loads(result["content"][0]["text"])
    assert run()["reason"] == "workspace_file_unavailable"
    (tmp_path / "strategy.py").write_text("# fixture")
    assert run()["reason"] == "backtest_ledger_unavailable"
    assert not (tmp_path / "ledger.db").exists()
    with sqlite3.connect(tools.cfg["markets_ledger_db"]) as db:
        db.execute("CREATE TABLE bk_books (book_id TEXT)")
    with R.H.writer(tools.cfg["history_db"]):
        pass
    receipt = run()
    assert receipt["reason"] == "bar_coverage_unavailable"
    assert receipt["coverage"]["missing_symbols"] == ["BTC"]
    with sqlite3.connect(tools.cfg["markets_ledger_db"]) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='bk_backtests'").fetchone()


@pytest.mark.parametrize(("owner", "expected"), [("researcher", "known"), ("coach", "refused")])
def test_saved_video_replay_updates_only_its_own_rule(tmp_path, monkeypatch, owner, expected):
    monkeypatch.setattr(R.T, "role_of", lambda _: "researcher")
    monkeypatch.setattr(R, "SandboxWorkspace", lambda tools: LocalWorkspace(tools.workspace))
    cfg = {"markets_ledger_db": tmp_path / "ledger.db", "history_db": tmp_path / "history.db"}
    tools = SimpleNamespace(actor="researcher-1", epoch="epoch-1", clock=lambda: 360, cfg=cfg,
                            workspace=tmp_path, _names=lambda: {"backtest_run"})
    ledger = C.connect(cfg["markets_ledger_db"], C.LEDGER_SCHEMA)
    ledger.execute("INSERT INTO bk_video_rules VALUES ('vr_rule',?,NULL,'Video','Rule','BTC','testing',NULL,1)", (owner,))
    with R.H.writer(cfg["history_db"]) as history:
        history.executemany("INSERT INTO bars VALUES ('hyperliquid','BTC','1m',?,?,100,100,100,100,1,'fixture')",
                            ((at, at + 60) for at in range(0, 360, 60)))
        history.execute("INSERT INTO market_terms VALUES ('BTC',0,20)")
        history.execute("INSERT INTO funding VALUES ('hyperliquid','BTC',0,0,'fixture')")
    (tmp_path / "strategy.py").write_text(
        "class Strategy:\n    def __init__(self, params): pass\n    def on_bar(self, ctx): return {}\n"
    )
    (tmp_path / "backtest.json").write_text(json.dumps(dict(
        path_to_strategy_file="strategy.py", symbols=["BTC"], timeframe="1m", start=0,
        end=360, rule_id="vr_rule",
    )))
    digest, receipt = R.automatic_backtest(tools, None)
    assert receipt["state"] == expected
    status, raw = ledger.execute("SELECT status, backtest_json FROM bk_video_rules").fetchone()
    if expected == "known":
        assert status == "failed"
        assert json.loads(raw)["backtest_id"] == receipt["backtest_id"]
        [row] = R.R.recent(ledger, "epoch-1")["rows"]
        assert row["rule_id"] == "vr_rule"
        assert row["stats"]["n"] == 0
    else:
        assert receipt["reason"] == "video_rule_not_owned"
        assert (status, raw) == ("testing", None)
        assert not list(tmp_path.glob("bt_*.json"))
    assert R.automatic_backtest(tools, digest) is None
    ledger.close()
