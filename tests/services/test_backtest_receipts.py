from types import SimpleNamespace
import json
import sqlite3

from sniper_office.services import replay_tools as R
from sniper_office.services.replay_workspace import LocalWorkspace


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
