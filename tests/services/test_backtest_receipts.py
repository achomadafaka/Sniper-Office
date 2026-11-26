from types import SimpleNamespace
import json
import sqlite3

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
