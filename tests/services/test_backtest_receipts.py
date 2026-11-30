from contextlib import closing
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from sniper_office.markets import common as C
from sniper_office.seat_host import Seat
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
    ledger.execute("INSERT INTO bk_video_rules VALUES ('vr_rule',?,NULL,'Video','Rule','BTC','testing',?,1)",
                   (owner, json.dumps({'source_timeframe':'1m'}) if owner == 'researcher' else None))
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


@pytest.fixture
def duplicate_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(R.T, "role_of", lambda _: "researcher")
    monkeypatch.setattr(R, "SandboxWorkspace", lambda tools: LocalWorkspace(tools.workspace))
    cfg = {key: tmp_path / file for key, file in (
        ("markets_ledger_db", "ledger.db"), ("history_db", "history.db"), ("bybit_history_db", "bybit.db"),
    )}
    with closing(C.connect(cfg["markets_ledger_db"], C.LEDGER_SCHEMA)) as ledger:
        ledger.executemany(
            "INSERT INTO bk_video_rules VALUES (?, 'researcher', NULL, 'Video', 'Rule', 'BTCUSDT', 'testing', NULL, 1)",
            [("vr_rule",), ("vr_other",)],
        )
    for key, venue in (("history_db", "hyperliquid"), ("bybit_history_db", "bybit")):
        with R.H.writer(cfg[key]) as history:
            history.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, 100, 100, 100, 100, 1, 'fixture')", [
                (venue, symbol, timeframe, at, at + step)
                for symbol in ("BTCUSDT", "ETHUSDT")
                for timeframe, step in (("1m", 60), ("5m", 300))
                for at in range(0, 900, step)
            ])

    launches = []

    def report(db, bars, symbols, code, configs, train, test, policy, min_n, venue, **kwargs):
        launches.append((symbols, code, configs, train, test, policy["perp_max_hold_s"], min_n, venue))
        return dict(symbols=symbols, code_sha256=hashlib.sha256(code).hexdigest(), coverage_complete=True,
                    out_of_sample=dict(n=0), verdict="fixture", passed=False, warning=None,
                    folds=[dict(out_of_sample=dict(stats=dict(n=0)))], equity_curve=[dict(at=0, equity=1000.)])

    monkeypatch.setattr(R.R, "report", report)
    tools = SimpleNamespace(actor="researcher-1", epoch="epoch-1", clock=lambda: 900, cfg=cfg, plugin_state={},
                            workspace=tmp_path, _names=lambda: {"backtest_run"})
    job = dict(path_to_strategy_file="strategy.py", symbols=["BTCUSDT"], timeframe="1m", start=0, end=600,
               rule_id="vr_rule")
    strategy = tmp_path / "strategy.py"
    strategy.write_bytes(b"# exact captured bytes")
    return tools, job, strategy, launches


def replay_ids(tools):
    with closing(sqlite3.connect(tools.cfg["markets_ledger_db"])) as ledger:
        return [record[0] for record in ledger.execute("SELECT id FROM bk_backtests ORDER BY rowid")]


def explicit_replay(tools, job):
    result = R.backtest_run(tools, **job)
    return json.loads(result["content"][0]["text"])


def test_bybit_30m_rolling_stop_tool_records_receipt_and_cache_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(R.T, "role_of", lambda _: "researcher")
    monkeypatch.setattr(R, "SandboxWorkspace", lambda tools: LocalWorkspace(tools.workspace))
    cfg = {"markets_ledger_db": tmp_path / "ledger.db", "bybit_history_db": tmp_path / "bybit.db"}
    with closing(C.connect(cfg["markets_ledger_db"], C.LEDGER_SCHEMA)):
        pass
    start, end = 100 * R.R.DAY_S, 100 * R.R.DAY_S + 4 * 1800
    warm_start = start - 2 * R.R.DAY_S
    crossed = start + 3 * 1800 + 120
    with closing(R.H.writer(cfg["bybit_history_db"])) as history:
        history.executemany(
            "INSERT INTO bars VALUES ('bybit','ETHUSDT','1m',?,?,100,100,?,100,1,'fixture')",
            ((at, at + 60, 98 if at < start else 97 if at == crossed else 100)
             for at in range(warm_start, end, 60)))
        history.execute("INSERT INTO market_terms VALUES ('ETHUSDT',0,20)")
        history.execute("INSERT INTO funding VALUES ('bybit','ETHUSDT',?,0,'fixture')", (start * 1000,))
        history.commit()
    (tmp_path / "strategy.py").write_text(
        "class Strategy:\n    def __init__(self, params): self.n = 0\n"
        "    def on_bar(self, ctx):\n        self.n += 1\n"
        "        if self.n != 1: return {}\n"
        "        return {'ETHUSDT': dict(side='long', margin_usd=25, leverage=2, sl_pct=8, tp_pct=10)}\n"
    )
    tools = SimpleNamespace(actor="researcher-1", epoch="epoch-1", clock=lambda: end, cfg=cfg, workspace=tmp_path)
    job = dict(path_to_strategy_file="strategy.py", symbols=["ETHUSDT"], timeframe="30m", start=start, end=end,
               venue="bybit", train=2, test=2, rolling_session_low={})
    first = explicit_replay(tools, job)
    assert first["state"] == "known", first
    assert first["coverage_complete"]
    metadata = first["rolling_session_low"]
    assert metadata == dict(sessions=2, session="utc_calendar_day", side="long", execution_timeframe="1m",
                            gap_fill="minute_open", same_minute="stop_before_target",
                            minutes_sha256=metadata["minutes_sha256"])
    doc = json.loads((tmp_path / first["files"][0]).read_text())
    assert doc["timeframe"] == "30m" and doc["coverage"]["bars_by_symbol"] == {"ETHUSDT": 4}
    [trade] = doc["folds"][0]["out_of_sample"]["trades"]
    assert (trade["entry_at"], trade["exit_at"], trade["rolling_stop_price"]) == (start + 5400, crossed + 60, 98)
    with closing(sqlite3.connect(cfg["markets_ledger_db"])) as ledger:
        [receipt] = ledger.execute("SELECT report FROM bk_backtests").fetchone()
        assert json.loads(receipt)["rolling_session_low"] == metadata
    assert explicit_replay(tools, dict(job, rolling_session_low={"sessions": 2}))["backtest_id"] == first["backtest_id"]
    with closing(R.H.writer(cfg["bybit_history_db"])) as history, history:
        history.execute("UPDATE bars SET volume=2 WHERE start=?", (warm_start,))
    changed = explicit_replay(tools, job)
    assert changed["backtest_id"] != first["backtest_id"]
    assert changed["rolling_session_low"]["minutes_sha256"] != metadata["minutes_sha256"]
    with closing(R.H.writer(cfg["bybit_history_db"])) as history, history:
        history.execute("DELETE FROM bars WHERE start=?", (warm_start,))
    assert explicit_replay(tools, job)["reason"] == "bybit_rolling_stop_coverage_unavailable"


@pytest.mark.parametrize('changes', [dict(source_timeframe='15m'), dict(source_timeframe='1m', deviations=['Changed entry trigger.'])])
def test_video_adaptation_never_counts_as_running_the_source_rule(duplicate_replay, changes):
    tools, job, _, _ = duplicate_replay
    reply = explicit_replay(tools, job | changes)
    assert reply['state'] == 'known' and reply['tested_timeframe'] == '1m'
    assert reply['source_timeframe'] == changes['source_timeframe']
    assert reply['deviations'] == changes.get('deviations', [])
    assert 'Adaptation, not the source strategy' in reply['verdict']
    with closing(sqlite3.connect(tools.cfg['markets_ledger_db'])) as ledger:
        status, raw = ledger.execute("SELECT status,backtest_json FROM bk_video_rules WHERE rule_id='vr_rule'").fetchone()
        assert status == 'adaptation' and json.loads(raw)['source_timeframe'] == changes['source_timeframe']


def test_backtest_cannot_override_recorded_source_or_test_timeframe(duplicate_replay):
    tools, job, _, launched = duplicate_replay
    with closing(sqlite3.connect(tools.cfg['markets_ledger_db'])) as ledger, ledger:
        ledger.execute("UPDATE bk_video_rules SET backtest_json=? WHERE rule_id='vr_rule'",
                       (json.dumps({'source_timeframe':'15m'}),))
    refused = explicit_replay(tools, dict(job, source_timeframe='1m'))
    assert refused['reason'] == 'source_timeframe_mismatch' and refused['source_timeframe'] == '15m'
    assert explicit_replay(tools, dict(job, tested_timeframe='5m'))['reason'] == 'backtest_input'
    assert not launched
    actual = explicit_replay(tools, job)
    assert actual['source_timeframe'] == '15m' and actual['source_match'] == 'adaptation'


def test_legacy_source_timeframe_requires_an_explicit_unambiguous_label():
    assert R.video_provenance.rule_timeframe(None, 'The signal follows a 15m range.') is None
    assert R.video_provenance.rule_timeframe(None, 'Source timeframe: 15 minutes.') == '15m'
    assert R.video_provenance.rule_timeframe(None, 'Source timeframe: 15m or 1h.') == 'multiple'


def test_store_rechecks_duplicate_key_under_write_lock(duplicate_replay):
    tools, job, _, _ = duplicate_replay
    first = explicit_replay(tools, job)['backtest_id']
    doc = json.loads((tools.workspace/(first + '.json')).read_bytes())
    with closing(sqlite3.connect(tools.cfg['markets_ledger_db'], isolation_level=None)) as ledger:
        identifier, files, reused = R.R.store(ledger, 'researcher', tools.actor, tools.epoch, 901, doc,
                                               tools.workspace, artifact_io=LocalWorkspace(tools.workspace),
                                               include_cached_report=True)
    assert reused and identifier == first
    assert replay_ids(tools) == [first]
    assert files == sorted(path.name for path in tools.workspace.glob('bt_*'))


def test_recent_collapses_keys_and_identical_legacy_reports_only():
    with closing(sqlite3.connect(':memory:')) as ledger:
        ledger.execute(R.R.REPORT_SCHEMA)
        base = dict(symbols=['BTC'], code_sha256='0'*64, verdict='Fixture', out_of_sample={'n':1}, equity_curve=[])
        for identifier, at, doc in [('first', 1, base), ('repeated', 2, base), ('different', 3, base | {'equity_curve':[1]}),
                                    ('key_first', 4, base | {'replay_key':'a'*64}),
                                    ('key_repeat', 5, base | {'replay_key':'a'*64,'verdict':'Retested'})]:
            ledger.execute('INSERT INTO bk_backtests VALUES (?,?,?,?,?,?,?)',
                           (identifier,'researcher','actor','epoch','perps',at,json.dumps(doc)))
        result = R.R.recent(ledger, 'epoch')
    assert {row['id'] for row in result['rows']} == {'first','different','key_first'}


def test_equivalent_explicit_windows_match_default_saved_windows(duplicate_replay):
    tools, job, _, launches = duplicate_replay
    # The 600-second interval contains ten bars. The default split uses six and four.
    identifier = explicit_replay(tools, job | {"train": 6, "test": 4})["backtest_id"]
    saved_replay(tools, job)
    _, automatic = R.automatic_backtest(tools, None)
    assert automatic["reason"] == f"duplicate_of={identifier}"
    assert len(launches) == 1


def saved_replay(tools, job):
    (tools.workspace / "backtest.json").write_text(json.dumps(job, indent=2))


def test_completed_explicit_replay_skips_identical_saved_job_and_settles_memo(duplicate_replay):
    tools, job, _, launches = duplicate_replay
    tools.cfg["perp_max_hold_s"] = 14400
    explicit = explicit_replay(tools, dict(job, sweep=[], max_hold_s=14400))
    identifier = explicit["backtest_id"]
    saved_replay(tools, dict(job, params={}, venue="hyperliquid", min_n=10, train=None, test=None))
    events = []
    persisted = []
    host = SimpleNamespace(state={}, _event=lambda *args, **kwargs: events.append((args, kwargs)))
    host._save = lambda: persisted.append(host.state.copy())

    Seat._run_saved_backtest(host, tools)
    assert events == [(("lifecycle", "automatic_backtest"), {"refs": dict(
        state="known", reason=f"duplicate_of={identifier}", backtest_id=identifier,
    )})]
    assert persisted == [host.state] and host.state["automatic_backtest"]
    assert replay_ids(tools) == [identifier] and len(launches) == 1
    assert sorted(path.name for path in tools.workspace.glob("bt_*")) == [identifier + ".json", identifier + ".svg"]

    tools.plugin_state = {}
    Seat._run_saved_backtest(host, tools)
    assert len(events) == 1 and replay_ids(tools) == [identifier] and len(launches) == 1

    second = explicit_replay(tools, job)
    assert second["backtest_id"] == identifier and second["reason"] == f"duplicate_of={identifier}"
    assert second["report"]["out_of_sample"] == {"n": 0}
    assert replay_ids(tools) == [identifier] and len(launches) == 1


@pytest.mark.parametrize(("direct_changes", "saved_changes", "code_change"), [
    ({}, {"symbols": ["ETHUSDT"]}, False),
    ({}, {"timeframe": "5m"}, False),
    ({}, {"start": 60}, False),
    ({}, {"end": 540}, False),
    ({}, {"venue": "bybit"}, False),
    ({}, {"params": {"risk": 0.5}}, False),
    ({"params": {"a": 1, "b": 2}}, {"params": {"b": 2, "a": 1}}, False),
    ({"sweep": [{"risk": 0.5}]}, {}, False),
    ({"train": 2, "test": 2}, {"train": 3, "test": 2}, False),
    ({"train": 2, "test": 2}, {"train": 2, "test": 3}, False),
    ({}, {"min_n": 11}, False),
    ({}, {"max_hold_s": 300}, False),
    ({}, {"rule_id": "vr_other"}, False),
    ({}, {}, True),
])
def test_changed_replay_input_runs_saved_job(duplicate_replay, direct_changes, saved_changes, code_change):
    tools, job, strategy, launches = duplicate_replay
    first = explicit_replay(tools, job | direct_changes)["backtest_id"]
    if code_change:
        strategy.write_bytes(strategy.read_bytes() + b"\n")
    saved_replay(tools, job | saved_changes)

    _, replay = R.automatic_backtest(tools, None)
    second = replay["backtest_id"]
    assert replay == dict(state="known", backtest_id=second)
    assert second != first and replay_ids(tools) == [first, second] and len(launches) == 2


def test_explicit_replay_with_failed_store_does_not_settle_saved_job(duplicate_replay, monkeypatch):
    tools, job, _, launches = duplicate_replay
    original = R.R.store

    def fail_store(*args, **kwargs):
        raise OSError("fixture report write failed")

    monkeypatch.setattr(R.R, "store", fail_store)
    assert explicit_replay(tools, job)["reason"] == "workspace_report_unavailable"
    monkeypatch.setattr(R.R, "store", original)
    saved_replay(tools, job)

    _, replay = R.automatic_backtest(tools, None)
    assert replay == dict(state="known", backtest_id=replay["backtest_id"])
    assert len(launches) == 2 and replay_ids(tools) == [replay["backtest_id"]]


def test_fingerprint_uses_bytes_captured_before_scoring(duplicate_replay, monkeypatch):
    tools, job, strategy, launches = duplicate_replay
    original_code = strategy.read_bytes()
    original_report = R.R.report

    def edit_while_scoring(*args, **kwargs):
        strategy.write_bytes(b"# changed after capture")
        return original_report(*args, **kwargs)

    monkeypatch.setattr(R.R, "report", edit_while_scoring)
    identifier = explicit_replay(tools, job)["backtest_id"]
    saved_replay(tools, job)
    strategy.write_bytes(original_code)
    _, reply = R.automatic_backtest(tools, None)
    assert reply["reason"] == f"duplicate_of={identifier}"
    assert replay_ids(tools) == [identifier] and len(launches) == 1


def test_explicit_fingerprint_matches_any_success_in_its_own_wake(duplicate_replay):
    tools, job, _, launches = duplicate_replay
    first = explicit_replay(tools, job)["backtest_id"]
    second = explicit_replay(tools, dict(job, min_n=22))["backtest_id"]
    saved_replay(tools, job)
    _, reply = R.automatic_backtest(tools, None)
    assert reply["reason"] == f"duplicate_of={first}"
    assert replay_ids(tools) == [first, second] and len(launches) == 2

    tools.plugin_state = {}
    _, replay = R.automatic_backtest(tools, None)
    assert replay == dict(state="known", backtest_id=first, reason=f"duplicate_of={first}")
    assert replay_ids(tools) == [first, second] and len(launches) == 2


def test_identical_parameters_replay_after_archive_or_seat_changes(duplicate_replay):
    tools, job, _, launches = duplicate_replay
    first = explicit_replay(tools, job)["backtest_id"]
    with closing(sqlite3.connect(tools.cfg["history_db"], isolation_level=None)) as history:
        history.execute("UPDATE bars SET close=101,high=101 WHERE symbol='BTCUSDT' AND timeframe='1m' AND start=0")
    second = explicit_replay(tools, job)["backtest_id"]
    assert second != first
    tools.actor = "researcher-2"
    third = explicit_replay(tools, job)["backtest_id"]
    assert third not in (first, second)
    tools.epoch = "epoch-2"
    fourth = explicit_replay(tools, job)["backtest_id"]
    assert fourth not in (first, second, third)
    assert replay_ids(tools) == [first, second, third, fourth] and len(launches) == 4


def test_replay_cache_includes_funding_and_leverage_used_by_the_paper_book(duplicate_replay):
    tools, job, _, launches = duplicate_replay
    first = explicit_replay(tools, job)["backtest_id"]
    with closing(sqlite3.connect(tools.cfg["history_db"], isolation_level=None)) as history:
        history.execute("INSERT INTO funding VALUES ('hyperliquid','BTCUSDT',0,0.0001,'fixture')")
        second = explicit_replay(tools, job)["backtest_id"]
        history.execute("INSERT INTO market_terms VALUES ('BTCUSDT',0,20)")
        third = explicit_replay(tools, job)["backtest_id"]
        history.execute("INSERT INTO market_terms VALUES ('BTCUSDT',900,50)")
    assert replay_ids(tools) == [first, second, third] and len(launches) == 3
    assert explicit_replay(tools, job)["backtest_id"] == third


def test_walk_forward_days_validate_and_explain_the_fold_budget(duplicate_replay):
    tools, job, _, launches = duplicate_replay
    day = 86400
    tools.clock = lambda: 30 * day
    with closing(sqlite3.connect(tools.cfg["history_db"], isolation_level=None)) as history:
        history.executemany("INSERT INTO bars VALUES ('hyperliquid','BTCUSDT','1d',?,?,100,100,100,100,1,'fixture')",
                            ((at, at + day) for at in range(0, 30 * day, day) if at not in (8*day, 9*day)))
    job = dict(job, timeframe="1d", end=30 * day, train_days=6, test_days=1)
    refused = explicit_replay(tools, job)
    assert refused["reason"] == "backtest_input"
    assert "24 folds" in refused["detail"] and "test_days=3" in refused["detail"]
    assert not launches
    known = explicit_replay(tools, dict(job, test_days=3))
    assert known["state"] == "known" and len(launches) == 1
