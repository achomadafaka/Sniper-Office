from contextlib import closing

import pytest

from sniper_office.services import replay_history as H, replay_reports as R, replay_tools as RT


def archive(tmp_path, minutes, start=86400 * 100, skip=()):
    db = H.writer(tmp_path / "bybit.db")
    with db:
        db.execute("BEGIN")
        db.executemany("INSERT INTO bars VALUES ('bybit','BTCUSDT','1m',?,?,?,?,?,?,?,'fixture')",
                       ((start + 60 * i, start + 60 * i + 60, 100 + i, 101 + i, 99 + i, 100.5 + i, 1.)
                        for i in range(minutes) if i not in skip))
    return db, start


def test_bybit_1m_builds_complete_higher_timeframes_only(tmp_path):
    db, start = archive(tmp_path, 180, skip={70})   # the second hour misses one minute
    with closing(db):
        bars = RT._bybit_bars(db, ["BTCUSDT"], "1h", start, start + 3 * 3600)
        assert [(b.start, b.open, b.high, b.low, b.close, b.volume) for b in bars] == [
            (start, 100, 160, 99, 159.5, 60.), (start + 7200, 220, 280, 219, 279.5, 60.)]   # the hour with a gap is left out
        assert len(RT._bybit_bars(db, ["BTCUSDT"], "1m", start, start + 3 * 3600)) == 179


def test_bybit_reads_90_days_of_native_minutes(tmp_path):
    minutes = 90 * 24 * 60
    db, start = archive(tmp_path, minutes)
    with closing(db):
        bars = RT._bybit_bars(db, ["BTCUSDT"], "1m", start, start + minutes * 60)
    assert len(bars) == minutes
    assert bars[0].start == start and bars[-1].end == start + minutes * 60


def test_bybit_funding_uses_its_own_venue_and_eight_hour_cadence(tmp_path):
    db, _ = archive(tmp_path, 1)
    with closing(db), db:
        db.execute("INSERT INTO funding VALUES ('bybit','BTCUSDT',?,0.0001,'fixture')", (1000 * 1000,))
        db.execute("INSERT INTO market_terms VALUES ('BTCUSDT', 500, 150)")
        lookup, missing = R.terms(db, "bybit")
        assert lookup("BTCUSDT", 1000 + 8 * 3600) == (0.0001, 150) and not missing   # 8 h after the settlement
        hl, missing_hl = R.terms(db, "hyperliquid")
        assert hl("BTCUSDT", 1000 + 3600)[0] is None and missing_hl == {"BTCUSDT"}    # never another venue's funding


def test_replay_terms_keep_point_in_time_bounds_and_fallback(tmp_path):
    db, _ = archive(tmp_path, 1)
    with closing(db), db:
        db.executemany("INSERT INTO funding VALUES ('hyperliquid','A',?,?, 'fixture')", [(1000, 0.1), (8000000, 0.2)])
        db.executemany("INSERT INTO market_terms VALUES ('A',?,?)", [(100, 10), (5000, 20)])
        lookup, missing = R.terms(db, span=(50, 9000))
        assert lookup('A', 50) == (0.1, 10) and lookup.assumed == {'A'}
        assert lookup('A', 100) == (0.1, 10)
        assert lookup('A', 5000) == (0.1, 20)
        assert lookup('A', 7201) == (0.1, 20) and not missing
        assert lookup('A', 7202) == (None, 20) and missing == {'A'}
        assert lookup('A', 8000) == (0.2, 20)


@pytest.mark.parametrize("venue,symbols", [("binance", ["BTC"]), ("bybit", ["BTC"]), ("bybit", ["BTCUSDT", "XRPUSDT"])])
def test_backtest_run_refuses_an_unknown_venue_or_symbol(venue, symbols, monkeypatch):
    monkeypatch.setattr(RT.T, "now_of", lambda tools: 10 ** 10)
    monkeypatch.setattr(RT.T, "role_of", lambda tools: "researcher")
    out = RT._backtest_run(object(), "s.py", symbols, "1h", 0, 3600, venue=venue)
    assert '"backtest_input"' in out["content"][0]["text"] and "venue is hyperliquid" in out["content"][0]["text"]


@pytest.mark.parametrize("bad", [59, 30 * 86400 + 1, 3600.0, "3600"])
def test_backtest_run_refuses_an_out_of_range_max_hold(bad, monkeypatch):
    monkeypatch.setattr(RT.T, "now_of", lambda tools: 10 ** 10)
    monkeypatch.setattr(RT.T, "role_of", lambda tools: "researcher")
    out = RT._backtest_run(object(), "s.py", ["BTC"], "1h", 0, 3600, max_hold_s=bad)
    assert "max_hold_s is whole seconds" in out["content"][0]["text"]



@pytest.mark.parametrize("symbols", [["ETHUSDT"], ["SOLUSDT", "DOGEUSDT", "HYPEUSDT"], ["BTCUSDT", "ETHUSDT"]])
def test_backtest_run_accepts_the_archived_bybit_symbols(symbols, monkeypatch):
    monkeypatch.setattr(RT.T, "now_of", lambda tools: 10 ** 10)
    monkeypatch.setattr(RT.T, "role_of", lambda tools: "researcher")
    with pytest.raises(AttributeError):   # past parameter validation, it reaches the workspace (absent on the fake tools object)
        RT._backtest_run(object(), "s.py", symbols, "1h", 0, 3600, venue="bybit")


def test_bybit_builds_15m_and_8h_from_1m(tmp_path):
    db, start = archive(tmp_path, 8 * 60 * 2)   # two 8h periods of complete minutes
    with closing(db):
        assert len(RT._bybit_bars(db, ["BTCUSDT"], "15m", start, start + 16 * 3600)) == 64
        eight = RT._bybit_bars(db, ["BTCUSDT"], "8h", start - start % 28800, start + 16 * 3600 + 28800)
        assert all(b.end - b.start == 28800 for b in eight)


@pytest.mark.parametrize("timeframe", ["15m", "30m", "8h"])
def test_extended_intervals_are_bybit_only(timeframe, monkeypatch):
    monkeypatch.setattr(RT.T, "now_of", lambda tools: 10 ** 10)
    monkeypatch.setattr(RT.T, "role_of", lambda tools: "researcher")
    out = RT._backtest_run(object(), "s.py", ["BTC"], timeframe, 0, 3600)
    assert "venue bybit" in out["content"][0]["text"]
    with pytest.raises(AttributeError):   # accepted for bybit: reaches the workspace on the fake tools object
        RT._backtest_run(object(), "s.py", ["BTCUSDT"], timeframe, 0, 3600, venue="bybit")


def test_bybit_30m_excludes_incomplete_and_forming_buckets(tmp_path):
    db, start = archive(tmp_path, 120, skip={35})
    with closing(db):
        bars = RT._bybit_bars(db, ["BTCUSDT"], "30m", start, start + 90 * 60 + 1799)
    assert [(b.start, b.end, b.open, b.high, b.low, b.close, b.volume) for b in bars] == [
        (start, start + 1800, 100, 130, 99, 129.5, 30),
        (start + 3600, start + 5400, 160, 190, 159, 189.5, 30),
    ]


def test_rolling_session_levels_use_completed_utc_days_and_hash_their_minutes(tmp_path):
    day = R.DAY_S
    db, first = archive(tmp_path, 3 * 1440 + 30)
    start, end = first + 3 * day - 1800, first + 3 * day + 1800
    with closing(db):
        rolling = RT._bybit_session_inputs(db, ["BTCUSDT"], start, end, sessions=2)
        assert [bar.start for bar in rolling.minutes] == list(range(start, end, 60))
        assert rolling.levels == {("BTCUSDT", first + 2 * day): 99, ("BTCUSDT", first + 3 * day): 1539}
        db.execute("UPDATE bars SET volume=2 WHERE start=?", (first,))
        assert RT._bybit_session_inputs(db, ["BTCUSDT"], start, end, 2).digest != rolling.digest


@pytest.mark.parametrize("missing", [23, 2 * 1440 + 23, 2 * 1440 + 46])
def test_rolling_session_requires_warmup_and_every_execution_minute(tmp_path, missing):
    db, first = archive(tmp_path, 2 * 1440 + 60, skip={missing})
    with closing(db), pytest.raises(RT.RollingCoverageError, match="BTCUSDT"):
        RT._bybit_session_inputs(db, ["BTCUSDT"], first + 2 * R.DAY_S + 1800, first + 2 * R.DAY_S + 3600, 2)
