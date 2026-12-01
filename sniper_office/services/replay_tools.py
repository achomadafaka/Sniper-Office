"""Seat entry points for read-only history and host-scored workspace replay."""

from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
from heapq import merge
from itertools import groupby, islice
import json
import math
from pathlib import Path
import sqlite3
from threading import Lock
import time

from sniper_office.backtest import Bar
from sniper_office.markets import books as B, tools as T
from sniper_office.markets import video_provenance
from . import replay_history as H, replay_reports as R, replay_sources as A
from . import bybit_history as BH, bybit_replay as BR, hourly_setup as HS, inside_hour as IH
from . import orderflow_read as F
from . import replay_coverage as RC
from .replay_jail import ReplayFailed
from .replay_workspace import SandboxWorkspace

S = {"type": "string"}
I = {"type": "integer"}
O = {"type": "object"}
PROPERTIES = {
    "symbols": {"type": "array", "items": S, "minItems": 1, "maxItems": 32},
    "timeframe": {"type": "string", "enum": list(H.INTERVALS) + ["15m", "8h"]},   # 15m and 8h: venue bybit only, built from 1m
    "start": I, "end": I,
}
REQUIRED = list(PROPERTIES)


BYBIT_INTERVALS = {**H.INTERVALS, "15m": 900, "30m": 1800, "8h": 28800}
BYBIT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT", "HYPEUSDT")   # 1m candles, funding and terms in bybit_history.db
_RUN_SLOT = Lock()


def bybit_archive(tools):
    return H.reader(tools.cfg.get("bybit_history_db") or Path(tools.cfg["markets_db"]).with_name("bybit_history.db"))


def _orderflow_path(tools):
    return tools.cfg.get('orderflow_db') or Path(tools.cfg['markets_db']).with_name('binance-vision-usdm.db')


def archive(tools):
    return H.reader(tools.cfg.get("history_db") or Path(tools.cfg["markets_db"]).with_name("history.db"))


def checked(symbols, start, end, now):
    if (not isinstance(symbols, list) or not 0 < len(symbols) <= 32
            or not all(isinstance(s, str) and 0 < len(s) <= 150 for s in symbols)
            or len(set(symbols)) != len(symbols)
            or not all(type(t) is int for t in (start, end))
            or not 0 <= start < end <= now):
        raise ValueError("expected distinct symbols and a completed UTC epoch-second range")


@T.guarded
def history_read(tools, _feed, _ledger, _pol, _role, now, symbols, timeframe, start, end,
                 venue="hyperliquid", dataset=None, after=None):
    try:
        checked(symbols, start, end, now)
        with closing(bybit_archive(tools) if venue == BH.VENUE else archive(tools)) as db:
            if venue == BH.VENUE:
                if symbols != [BH.SYMBOL] or timeframe != "1m" or end - start > 3 * BH.DAY:
                    raise ValueError("Bybit archive supports BTCUSDT 1m, up to three days per request")
                cov = BH.coverage(db, start, end)
                if dataset == "bybit_polls":
                    minute = start // 60 * 60
                    seeds = BH.minute_closes(db, minute - 60, end)
                    ticks = (p for p in BH.polls(BH.read_poll_rows(db, start, end), seeds)
                             if start < p["poll_at"] <= end)
                    rows = list(islice(ticks, 61))
                    return T.out(dict(state="known", venue=venue, coverage=cov, rows=rows[:60],
                                      next_start=rows[59]["poll_at"] if len(rows) == 61 else None,
                                      timestamps="UTC epoch seconds, trade events strictly before poll_at"))
                if dataset is not None:
                    raise ValueError("use bybit_polls or omit dataset for Bybit candles")
            elif dataset == "bybit_polls":
                raise ValueError("bybit_polls requires venue bybit")
            else:
                cov = None
            if dataset in ("outcome_prices", "sports_lines"):
                sql, keys = (
                    ("SELECT token,at,resolution,price,source FROM outcome_prices WHERE token=? AND at>=? AND at<? ORDER BY at LIMIT 61",
                     ("token", "at", "resolution", "price", "source"))
                    if dataset == "outcome_prices" else
                    ("SELECT game_id,league,start,at,home,away,draw FROM sports_lines WHERE game_id=? AND at>=? AND at<? LIMIT 61",
                     ("game_id", "league", "start", "at", "home", "away", "draw"))
                )
                if len(symbols) != 1:
                    raise ValueError("expected one token or game identifier")
                found = db.execute(sql, (symbols[0], start, end)).fetchall()
                return T.out(dict(state="known", columns=keys, rows=found[:60], truncated=len(found) > 60))
            if dataset:
                if len(symbols) != 1:
                    raise ValueError("archive projections require one instrument")
                source = db.execute("SELECT value FROM archive_metadata WHERE name='research_root'").fetchone()
                if source is None:
                    return T.unknown("research_archive_not_configured")
                return T.out(dict(state="known", **A.fetch(source[0], dataset, symbols[0], start, end)))
            rows = []
            if after is not None and (not isinstance(after, list) or len(after) != 2
                                      or type(after[0]) is not int or after[1] not in symbols):
                raise ValueError("invalid pagination cursor")
            for bar in H.read_bars(db, venue, symbols, timeframe, start, end, after=after):
                rows.append(asdict(bar))
                if len(rows) == 61:
                    break
    except (OSError, sqlite3.Error):
        return T.unknown("history_unavailable")
    except ValueError as exc:
        return T.refused("history_input", detail=str(exc))
    return T.out({"state": "known", "venue": venue, "rows": rows[:60],
                  **({"coverage": cov, "timestamps": "UTC epoch seconds [start,end)"} if cov is not None else {}),
                  "after": [rows[59]["start"], rows[59]["symbol"]] if len(rows) == 61 else None})


def backtest_run(tools, path_to_strategy_file, symbols, timeframe, start, end,
                 params=None, sweep=None, train=None, test=None, min_n=10, rule_id=None, venue="hyperliquid", max_hold_s=None,
                 train_days=None, test_days=None, source_timeframe=None, tested_timeframe=None, deviations=None,
                 rolling_session_low=None):
    return _backtest_run(tools, path_to_strategy_file, symbols, timeframe, start, end,
                         params, sweep, train, test, min_n, rule_id=rule_id, venue=venue, max_hold_s=max_hold_s,
                         train_days=train_days, test_days=test_days, source_timeframe=source_timeframe,
                         tested_timeframe=tested_timeframe, deviations=deviations, rolling_session_low=rolling_session_low)


MAX_HOLD_CAP_S = 30 * 86400
MAX_MINUTE_BARS = 90 * R.DAY_S // 60
MAX_REPLAY_BARS = 5 * 366 * R.DAY_S // 300
MAX_BYBIT_MINUTES = 5 * 366 * R.DAY_S // 60


def _bar_budget(symbols,start,end,step,timeframe,*,bybit=False):
    limit = MAX_MINUTE_BARS if step==60 else MAX_REPLAY_BARS
    if ((end-start)//step*len(symbols)>limit
            or bybit and (end-start)//60*len(symbols)>MAX_BYBIT_MINUTES):
        raise ValueError(f"range exceeds the replay bar budget ({limit} completed {timeframe} bars); "
                         "shorten the range, use fewer symbols, or use a coarser timeframe")
    return limit


def _symbol_bars(db, venue, symbol, timeframe, start, end, step):
    native = "1m" if venue == BH.VENUE else timeframe
    rows = db.execute("""SELECT start,end,open,high,low,close,volume FROM bars
                         WHERE venue=? AND symbol=? AND timeframe=? AND start>=? AND start<? AND end<=?
                         ORDER BY start""", (venue, symbol, native, start, end, end))
    if native == timeframe:
        yield from (Bar(symbol, *row) for row in rows)
        return
    # Keep only one bucket of raw minutes at a time. Gaps leave the whole bucket missing.
    for at, minute_rows in groupby(rows, key=lambda row: row[0] // step * step):
        bucket = list(minute_rows)
        if len(bucket) == step // 60 and all(row[:2] == (at + 60*i, at + 60*(i+1)) for i, row in enumerate(bucket)):
            yield Bar(symbol, at, at + step, bucket[0][2], max(row[3] for row in bucket), min(row[4] for row in bucket),
                      bucket[-1][5], sum(row[6] for row in bucket))


def _archived_bars(db, venue, symbols, timeframe, start, end):
    step = (BYBIT_INTERVALS if venue == BH.VENUE else H.INTERVALS)[timeframe]
    limit = _bar_budget(symbols,start,end,step,timeframe,bybit=venue==BH.VENUE)
    streams = (_symbol_bars(db, venue, symbol, timeframe, start, end, step) for symbol in symbols)
    bars = list(islice(merge(*streams, key=lambda bar: (bar.start, bar.symbol)), limit+1))
    if len(bars) > limit:
        raise ValueError(f"over {limit} archived bars; shorten the range")
    return bars


def _bybit_bars(db, symbols, timeframe, start, end):
    return _archived_bars(db, BH.VENUE, symbols, timeframe, start, end)


_COVERAGE_INTERVALS = {"hyperliquid": H.INTERVALS, BH.VENUE: BYBIT_INTERVALS, F.VENUE: F.PERIODS}
_COVERAGE_READ_S = 10


def _coverage_archive(tools, venue, until):
    if venue == F.VENUE:
        return F.reader(_orderflow_path(tools), deadline=max(0, until - time.monotonic()))
    db = bybit_archive(tools) if venue == BH.VENUE else archive(tools)
    db.set_progress_handler(lambda: int(time.monotonic() > until), 2000)
    return closing(db)


def _coverage_catalog(tools, until):
    catalog = {}
    for venue in _COVERAGE_INTERVALS:
        try:
            with _coverage_archive(tools, venue, until) as db:
                catalog[venue] = RC.archived_symbols(db, venue)
        except (OSError, KeyError, ValueError, sqlite3.Error):
            catalog[venue] = dict(state="unavailable")
    return catalog


def replay_coverage_preflight(tools, venue, contract, timeframe, warmup_start, holdout_end,
                              train=None, test=None, train_days=None, test_days=None, parameter_sets=1):
    """Read candle and previous-settlement funding coverage using replay's exact fold planner."""
    try:
        role = T.role_of(tools)
    except (OSError, sqlite3.Error):
        return T.unknown("seat_identity_unavailable")
    if role != "researcher":
        return T.refused("replay_coverage_researcher_required")
    until = time.monotonic() + _COVERAGE_READ_S
    if not isinstance(venue, str) or venue not in _COVERAGE_INTERVALS:
        return T.refused("replay_coverage_venue_unsupported", archives=_coverage_catalog(tools, until))
    intervals = _COVERAGE_INTERVALS[venue]
    if not isinstance(timeframe, str) or timeframe not in intervals:
        return T.refused("replay_coverage_timeframe_unsupported", timeframes=list(intervals))
    start, end, step = warmup_start, holdout_end, intervals[timeframe]
    try:
        checked([contract], start, end, T.now_of(tools))
        if start % step or end % step:
            raise ValueError("Align warmup_start and holdout_end to the timeframe in UTC epoch seconds.")
        limit = _bar_budget([contract], start, end, step, timeframe, bybit=venue == BH.VENUE)
        if type(parameter_sets) is not int or not 1 <= parameter_sets <= 8:
            raise ValueError("parameter_sets must be a whole number from 1 to 8.")
        calendar = None
        if train_days is not None or test_days is not None:
            if train is not None or test is not None:
                raise ValueError("Choose either train_days/test_days or train/test bar counts.")
            train, test = train_days, test_days
            calendar = start, end, step
        if ((train is not None or test is not None) and
                not all(type(value) is int and 0 < value <= 2**31 for value in (train, test))):
            raise ValueError("Supply both fold counts as positive integers.")
    except ValueError as exc:
        return T.refused("replay_coverage_input", detail=str(exc))

    try:
        with _coverage_archive(tools, venue, until) as db:
            if venue != F.VENUE:
                db.execute("BEGIN")
            allowed = {BH.VENUE: BYBIT_SYMBOLS, F.VENUE: F.SYMBOLS}.get(venue)
            if (allowed is not None and contract not in allowed) or not RC.has_contract(db, venue, contract):
                return T.refused("replay_coverage_contract_unsupported", archives={venue: RC.archived_symbols(db, venue)})
            if venue == F.VENUE:
                bars = list(islice(F.replay_bars(db, [contract], timeframe, start, end), limit + 1))
                if len(bars) > limit:
                    raise ValueError("archive exceeds replay bar budget")
            else:
                bars = _archived_bars(db, venue, [contract], timeframe, start, end)
            counts = RC.candles(bars, start, end, step, gap_limit=RC.GAP_LIMIT)
            reply = dict(state="partial", venue=venue, contract=contract, timeframe=timeframe,
                         warmup_start=start, holdout_end=end, candles=counts, folds=[],
                         funding_basis="previous settlement at each expected candle boundary, including the final close")
            try:
                plan = R.window_plan(bars, [{}] * parameter_sets, train, test, calendar=calendar)
            except ValueError as exc:
                return T.out(dict(reply, reason="replay_coverage_fold_plan_unavailable", fold_plan_detail=str(exc)))
            for train_span, holdout_span in plan:
                reply["folds"].append(dict(train=RC.period(db, venue, contract, train_span, step, bars),
                                           holdout=RC.period(db, venue, contract, holdout_span, step, bars)))
            if not counts["missing"] and not counts.get("invalid") and all(
                    not period["funding"]["missing"] for fold in reply["folds"] for period in fold.values()):
                reply["state"] = "known"
            return T.out(reply)
    except (OSError, KeyError, ValueError, sqlite3.Error):
        return T.unknown("replay_coverage_archive_unavailable", venue=venue)


class RollingCoverageError(ValueError):
    """The archive cannot prove a complete rolling stop window."""


@dataclass(frozen=True, slots=True)
class _RollingInputs:
    sessions: int
    minutes: list
    levels: dict
    digest: str


def _bybit_session_inputs(db, symbols, start, end, sessions):
    first_session = start // R.DAY_S * R.DAY_S
    warm_start = first_session - sessions * R.DAY_S
    digest = hashlib.sha256()
    minutes, levels = [], {}
    for symbol in symbols:
        expected = warm_start
        daily_lows = {}
        for bar in _symbol_bars(db, BH.VENUE, symbol, "1m", warm_start, end, 60):
            if (bar.start != expected or bar.end != expected + 60
                    or not all(math.isfinite(x) for x in (bar.open, bar.high, bar.low, bar.close, bar.volume))
                    or not 0 < bar.low <= min(bar.open, bar.close)
                    or bar.high < max(bar.open, bar.close) or bar.volume < 0):
                break
            digest.update(repr(bar).encode() + b"\n")
            expected = bar.end
            day = bar.start // R.DAY_S * R.DAY_S
            daily_lows[day] = min(daily_lows.get(day, bar.low), bar.low)
            if bar.start >= start:
                minutes.append(bar)
        if expected != end:
            raise RollingCoverageError(f"{symbol} missing or invalid 1m bar at {expected}")
        for day in range(first_session, end, R.DAY_S):
            levels[symbol, day] = min(daily_lows[day - offset * R.DAY_S] for offset in range(1, sessions + 1))
    return _RollingInputs(sessions, minutes, levels, digest.hexdigest())


def _engine_digest():
    """Source hash of the replay engine: any change to scoring, fills or the jail misses the dedupe cache."""
    here = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for name in ("replay_reports.py", "bar_book.py", "replay_jail.py", "replay_worker.py", "replay_tools.py",
                 "orderflow.py", "orderflow_read.py"):
        path = here / name
        digest.update(name.encode() + b"\0" + (path.read_bytes() if path.exists() else b"missing") + b"\0")
    return digest.digest()


ENGINE_DIGEST = _engine_digest()


def _replay_fingerprint(db, code, bars, *, symbols, venue, start, end, **arguments):
    """Bind the receipt to effective inputs and the archive snapshot used to replay."""
    encoded = json.dumps(dict(symbols=symbols, venue=venue, start=start, end=end, **arguments),
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    digest = hashlib.sha256(b"workspace-replay-v1\0" + ENGINE_DIGEST + hashlib.sha256(code).digest() + encoded)
    for bar in bars:
        digest.update(repr(bar).encode() + b"\n")
    for symbol in symbols:
        digest.update(repr(R.term_rows(db, venue, symbol, (start, end))).encode() + b"\n")
        if venue==F.VENUE:
            digest.update(repr(F.archive_hashes(db,symbol,end)).encode()+b"\n")
    return digest.hexdigest()


def _replay_reply(doc, identifier, files, *, reused=False, automatic=False):
    reply = dict(state="known", backtest_id=identifier)
    if reused:
        reply["reason"] = f"duplicate_of={identifier}"
    if automatic:
        return T.out(reply)
    reply.update(files=files, out_of_sample=doc["out_of_sample"], last_fold_stats=doc["last_fold_stats"],
                 equity_curve=R.curve_points(doc)[::4], verdict=doc["verdict"], warning=doc["warning"],
                 per_symbol=doc.get("per_symbol", {}), passed=doc["passed"], coverage_complete=doc["coverage_complete"])
    reply.update({key: doc[key] for key in (*R.FIDELITY_FIELDS, *R.FLOW_FIELDS, "rolling_session_low") if key in doc})
    if reused:
        # The sampled curve is already in the reply. Keep the full plot in the saved artifact.
        saved = {key: value for key, value in doc.items() if key not in ("replay_key", "equity_curve")}
        if len(json.dumps(dict(reply, report=saved))) <= T.MAX_OUTPUT:
            reply["report"] = saved
        else:
            reply["report_in_artifact"] = files[0]
    return T.out(reply)


def automatic_backtest(tools, previous):
    """One explicit workspace job after a successful Researcher wake."""
    try:
        if T.role_of(tools) != "researcher" or "backtest_run" not in tools._names():
            return None
        workspace = SandboxWorkspace(tools)
        raw = workspace.read("backtest.json")
        if len(raw) > 8192:
            return None
        job = json.loads(raw)
        required = {"path_to_strategy_file", *REQUIRED}
        optional = {"params", "sweep", "train", "test", "train_days", "test_days", "min_n", "rule_id", "venue", "max_hold_s",
                    'source_timeframe', 'tested_timeframe', 'deviations', "rolling_session_low"}
        if not isinstance(job, dict) or not required <= job.keys() or job.keys() - required - optional:
            return None
        path = job["path_to_strategy_file"]
        if not isinstance(path, str) or not path.endswith(".py"):
            return None
        code = workspace.read(path)
    except (OSError, TypeError, ValueError, sqlite3.Error):
        return None
    digest = hashlib.sha256(hashlib.sha256(raw).digest() + code).hexdigest()
    if digest == previous:
        return None
    result = _backtest_run(tools, **job, snapshot=(workspace, code))
    receipt = json.loads(result["content"][0]["text"])
    return digest, {key: receipt[key] for key in ("state", "reason", "stage", "backtest_id") if key in receipt}


def _backtest_run(*args, **kwargs):
    if not _RUN_SLOT.acquire(blocking=False):
        return T.unknown("backtest_busy", stage="replay")
    try:
        return _run_replay(*args, **kwargs)
    finally:
        _RUN_SLOT.release()


def _run_replay(tools, path_to_strategy_file, symbols, timeframe, start, end,
                params=None, sweep=None, train=None, test=None, min_n=10, *, rule_id=None, snapshot=None,
                venue="hyperliquid", max_hold_s=None, train_days=None, test_days=None, source_timeframe=None,
                tested_timeframe=None, deviations=None, rolling_session_low=None):
    now = T.now_of(tools)
    try:
        role = T.role_of(tools)
    except (OSError, sqlite3.Error):
        return T.unknown("seat_identity_unavailable", stage="identity")
    if role is None:
        return T.refused("seat_not_in_epoch")
    flow = venue==F.VENUE
    if flow and role!='researcher':
        return T.refused('orderflow_researcher_required')
    try:
        checked(symbols, start, end, now)
        intervals = F.PERIODS if flow else BYBIT_INTERVALS if venue==BH.VENUE else H.INTERVALS
        if timeframe not in intervals:
            hint = " (30m needs venue bybit)" if timeframe == "30m" else (
                " (15m and 8h need venue bybit)" if timeframe in BYBIT_INTERVALS else "")
            raise ValueError("unsupported timeframe" + hint)
        if tested_timeframe is not None and tested_timeframe != timeframe:
            raise ValueError('tested_timeframe must match the replay timeframe')
        configs = [params if params is not None else {}, *(sweep or [])]
        if len(configs) > 8 or any(not isinstance(x, dict) for x in configs):
            raise ValueError("expected at most eight parameter objects")
        if type(min_n) is not int or not 1 <= min_n <= 10000:
            raise ValueError("invalid minimum trade count")
        if rule_id is not None and (not isinstance(rule_id, str) or not 0 < len(rule_id) <= 64):
            raise ValueError("invalid Video Lab rule id")
        source_timeframe = video_provenance.timeframe(source_timeframe)
        if deviations is None:
            deviations = []
        if (not isinstance(deviations, list) or len(deviations) > 12
                or any(not isinstance(item, str) or not item.strip() or len(item) > 300 for item in deviations)):
            raise ValueError('deviations must contain up to 12 non-empty changes, at most 300 characters each')
        if venue not in ("hyperliquid", BH.VENUE, F.VENUE) or (venue==BH.VENUE and not set(symbols)<=set(BYBIT_SYMBOLS)):
            raise ValueError(f"venue is hyperliquid, bybit with symbols from {list(BYBIT_SYMBOLS)}, or binance_vision")
        sessions = None
        if rolling_session_low is not None:
            if role != "researcher" or venue != BH.VENUE:
                raise ValueError("rolling_session_low requires a Researcher Bybit replay")
            if not isinstance(rolling_session_low, dict) or rolling_session_low.keys() - {"sessions"}:
                raise ValueError("rolling_session_low must be an object with optional sessions")
            sessions = rolling_session_low.get("sessions", 2)
            if type(sessions) is not int or not 1 <= sessions <= 7:
                raise ValueError("rolling_session_low.sessions must be an integer from 1 to 7")
            step = intervals[timeframe]
            if start % step or end % step:
                raise ValueError("align the rolling stop window to the requested timeframe")
            _bar_budget(symbols, start, end, 60, "1m")
        if flow:
            step = intervals[timeframe]
            if not set(symbols)<=set(F.SYMBOLS) or start%step or end%step:
                raise ValueError('choose exact Binance symbols and align the window to the requested interval')
            flow_limit = _bar_budget(symbols,start,end,step,timeframe)
        if max_hold_s is not None and (type(max_hold_s) is not int or not 60 <= max_hold_s <= MAX_HOLD_CAP_S):
            raise ValueError(f"max_hold_s is whole seconds from 60 to {MAX_HOLD_CAP_S}")
        calendar = None
        if train_days is not None or test_days is not None:
            if train is not None or test is not None:
                raise ValueError("choose either train_days/test_days or train/test bar counts")
            train, test = train_days, test_days
            calendar = (start, end, intervals[timeframe])
    except (TypeError, ValueError) as exc:
        return T.refused("backtest_input", stage="parameters", detail=str(exc)[:240])

    try:
        if snapshot is None:
            workspace = SandboxWorkspace(tools)
            code = workspace.read(path_to_strategy_file)
        else:
            workspace, code = snapshot
    except (OSError, TypeError, ValueError):
        return T.unknown("workspace_file_unavailable", stage="workspace_file")

    ledger_path = tools.cfg.get("markets_ledger_db")
    try:
        with closing(H.reader(ledger_path)) as ledger:
            ledger.execute("SELECT book_id FROM bk_books LIMIT 1").fetchone()
            if rule_id is not None:
                rule = ledger.execute('SELECT backtest_json,rule_text FROM bk_video_rules WHERE rule_id=? AND role=?',
                                      (rule_id, role)).fetchone()
                if rule is None:
                    return T.refused('video_rule_not_owned', stage='ledger_read')
                recorded = video_provenance.rule_timeframe(*rule)
                if recorded is not None and source_timeframe not in (None, recorded):
                    return T.refused('source_timeframe_mismatch', stage='parameters', source_timeframe=recorded)
                source_timeframe = recorded or source_timeframe
    except (OSError, TypeError, sqlite3.Error):
        return T.unknown("backtest_ledger_unavailable", stage="ledger_read")

    coverage = None
    try:
        source = F.reader(_orderflow_path(tools),deadline=R.RUN_LIMIT_S+30) if flow else closing(
            bybit_archive(tools) if venue==BH.VENUE else archive(tools))
        with source as db:
            if flow:
                bars = list(islice(F.replay_bars(db,symbols,timeframe,start,end),flow_limit+1))
                if len(bars)>flow_limit:
                    raise ValueError(f'over {flow_limit} archived bars; shorten the range')
            else:
                db.execute("BEGIN")
                bars = (_bybit_bars(db, symbols, timeframe, start, end) if venue == BH.VENUE else
                        _archived_bars(db, venue, symbols, timeframe, start, end))
            rolling = None if sessions is None else _bybit_session_inputs(db, symbols, start, end, sessions)
            counts = dict.fromkeys(symbols, 0)
            observed = {}
            for bar in bars:
                if isinstance(bar.close, (int, float)) and math.isfinite(bar.close):
                    counts[bar.symbol] += 1
                    span = observed.setdefault(bar.symbol, [bar.start, bar.end])
                    span[1] = max(span[1], bar.end)
            coverage = dict(start=start, end=end, timeframe=timeframe, bars_by_symbol=counts,
                            observed_by_symbol=observed,
                            missing_symbols=[symbol for symbol, n in counts.items() if not n])
            if flow:
                span = intervals[timeframe]
                expected = (end-start)//span
                coverage.update(expected_per_symbol=expected,source='binance_vision_usdm_aggTrades')
                if any(n!=expected for n in counts.values()) or any(bar.start%span for bar in bars):
                    return T.unknown('orderflow_bar_coverage_incomplete',stage='bar_coverage',coverage=coverage)
            if coverage["missing_symbols"] or sum(counts.values()) != len(bars):
                return T.unknown("bar_coverage_unavailable", stage="bar_coverage", coverage=coverage)
            pol = B.policy(tools.cfg)
            # A source rule may override the configured holding limit.
            pol["perp_max_hold_s"] = float(pol["perp_max_hold_s"] if max_hold_s is None else max_hold_s)
            try:
                plan = R.window_plan(bars, configs, train, test, calendar=calendar)
            except ValueError as exc:
                return T.refused("backtest_input", stage="parameters", detail=str(exc))
            stop_inputs = ({} if rolling is None else
                           dict(rolling_session_low=dict(sessions=rolling.sessions, minutes_sha256=rolling.digest)))
            fingerprint = _replay_fingerprint(db, code, bars, symbols=symbols, timeframe=timeframe, start=start,
                                              end=end, venue=venue, configs=configs, plan=plan, min_n=min_n,
                                              policy=pol, rule_id=rule_id, source_timeframe=source_timeframe, deviations=deviations,
                                              **stop_inputs)
            with closing(H.reader(ledger_path)) as ledger:
                saved = R.cached(ledger, role, tools.actor, tools.epoch, fingerprint)
            if saved is None:
                report_options = {} if rolling is None else {"rolling": rolling}
                doc = R.report(db, bars, symbols, code, configs, train, test, pol, min_n, venue=venue,
                               plan=plan, **report_options)
    except RollingCoverageError as exc:
        return T.unknown("bybit_rolling_stop_coverage_unavailable", stage="bar_coverage", detail=str(exc))
    except (OSError, KeyError, sqlite3.Error):
        return T.unknown("history_unavailable", stage="bar_coverage")
    except (ValueError, ReplayFailed) as exc:
        return T.refused("backtest_failed", stage="replay", coverage=coverage, detail=str(exc)[:240])

    try:
        if T.role_of(tools) != role:
            return T.refused("seat_not_in_epoch")
    except (OSError, sqlite3.Error):
        return T.unknown("seat_identity_unavailable", stage="identity")
    if saved is not None:
        identifier, doc = saved
        return _replay_reply(doc, identifier, [identifier + ext for ext in (".json", ".svg")],
                             reused=True, automatic=snapshot is not None)
    doc.update(timeframe=timeframe, start=start, end=end, venue=venue, max_hold_s=pol["perp_max_hold_s"],
               coverage=coverage, configs=configs, replay_key=fingerprint,
               last_fold_stats=doc["folds"][-1]["out_of_sample"]["stats"])
    R.add_fidelity(doc, source_timeframe=source_timeframe, tested_timeframe=timeframe, deviations=deviations,
                   intraday=intervals[timeframe] < R.DAY_S, video_rule=rule_id is not None)
    if venue != "hyperliquid":
        for fold in doc["folds"]:
            for trade in fold["out_of_sample"].get("trades", ()):
                # The paper replay uses one internal venue name. Label only the instrument.
                trade["instrument"] = venue + ":" + trade["instrument"].split(":", 1)[1]
    if rule_id is not None:
        doc["rule_id"] = rule_id
    try:
        uri = Path(ledger_path).resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)) as ledger:
            identifier, files, saved_doc = R.store(ledger, role, tools.actor, tools.epoch, now, doc, tools.workspace,
                                                    artifact_io=workspace, include_cached_report=True)
    except sqlite3.Error:
        return T.unknown("backtest_ledger_unavailable", stage="ledger_write", coverage=coverage)
    except OSError:
        return T.unknown("workspace_report_unavailable", stage="workspace_report", coverage=coverage)
    except (ValueError, ReplayFailed) as exc:
        return T.refused("backtest_failed", stage="report", detail=str(exc)[:240])
    return _replay_reply(saved_doc if saved_doc is not None else doc, identifier, files,
                         reused=saved_doc is not None, automatic=snapshot is not None)


def bybit_rule_replay(tools, start, end, venue="bybit", fee_bps=5.5, spread_bps=4.0):
    try:
        if T.role_of(tools) is None:
            return T.refused("seat_not_in_epoch")
        if venue != BH.VENUE:
            raise ValueError("this Video Lab rule requires venue bybit")
        checked([BH.SYMBOL], start, end, T.now_of(tools))
        with closing(bybit_archive(tools)) as db:
            doc = BR.replay(db, start, end, fee_bps=fee_bps, spread_bps=spread_bps)
        return T.out(doc, doc["state"] != "known")
    except (OSError, KeyError, sqlite3.Error):
        return T.unknown("bybit_archive_unavailable")
    except ValueError as exc:
        return T.refused("bybit_replay_input", detail=str(exc))


def rising_close_prefilter(tools, previous, latest, previous_end, latest_end):
    return T.out(BR.rising_close_prefilter(previous, latest, previous_end, latest_end, T.now_of(tools)))


def inside_hour_prefilter(tools, experiment_id, candles, coverage):
    return T.out(IH.prefilter(experiment_id, candles, coverage, T.now_of(tools)))


def hourly_setup_prefilter(tools, experiment_id, coin, candles, coverage, breakdown=None):
    return T.out(HS.prefilter(experiment_id, coin, candles, coverage, T.now_of(tools), breakdown))


def orderflow_read(tools,symbol,timeframe,start,end,limit=12):
    try:
        if T.role_of(tools)!='researcher':
            return T.refused('orderflow_researcher_required')
        with F.reader(_orderflow_path(tools)) as db:
            return T.out(F.window(db,symbol,timeframe,start,end,now=T.now_of(tools),limit=limit))
    except (OSError,KeyError,TypeError,sqlite3.Error):
        return T.unknown('orderflow_unavailable')
    except ValueError as exc:
        return T.refused('orderflow_window_invalid',detail=str(exc)[:160])


N = {"type": "number"}
TOOLS = (
    ("bybit_rule_replay", "Read-only BTCUSDT perpetual Video Lab replay for vr_99c48e36feea. "
     "Uses reconstructed ten-second polls, modeled spread and fees, and dated funding.",
     dict(start=I, end=I, venue=dict(S, enum=["bybit"]), fee_bps=N, spread_bps=N),
     ["start", "end"], bybit_rule_replay),
    ("rising_close_prefilter", "Read-only hourly prefilter. Skip quote and funding only when two consecutive "
     "completed fresh closes make the next strictly rising three-close window impossible.",
     dict(previous=N, latest=N, previous_end=I, latest_end=I),
     ["previous", "latest", "previous_end", "latest_end"], rising_close_prefilter),
    ("inside_hour_prefilter", "Read-only BTC inside-hour prefilter for the base and buffered experiments. "
     "Supply five completed BTC 1h candles oldest first, with coverage for those hours. Times are UTC epoch "
     "seconds. pending_live_checks still requires live quote, open interest, funding and book checks.",
     dict(experiment_id=dict(S, enum=list(IH.ENTRY_MULTIPLIERS)),
          candles=dict(type="array", minItems=5, maxItems=5, items=dict(O,
              properties=dict(start_ts=I, end_ts=I, high=N, low=N, status=S, coin=S, interval=S),
              required=["start_ts", "high", "low"])),
          coverage=dict(O, properties=dict(latest_close=I, missing_hours=I, stale={"type": "boolean"}),
                        required=["latest_close", "missing_hours", "stale"])),
     ["experiment_id", "candles", "coverage"], inside_hour_prefilter),
    ("hourly_setup_prefilter", "Read-only candle check for registered BTC/HYPE hourly paper setups. Supply completed contiguous 1h candles oldest first (5 for failed breakout, 3 for rising closes, 1 for a retest) and coverage. The confirmed breakdown needs the measured pre-rebound low and dated samples. Pending still requires every live check in the rule.",
     dict(experiment_id=dict(S, enum=list(HS.WINDOWS)), coin=dict(S,enum=['BTC','HYPE']),
          candles=dict(type='array',minItems=1,maxItems=5,items=dict(O,
              properties=dict(start_ts=I,end_ts=I,high=N,low=N,close=N,coin=S,interval=S,status=S),
              required=['start_ts','high','low','close'])),
          coverage=dict(O,properties=dict(latest_close=I,missing_hours=I,stale={'type':'boolean'}),
                        required=['latest_close','missing_hours','stale']),
          breakdown=dict(O,properties=dict(breakdown_low=N,breakdown_at=N,rebound_at=N),
                         required=['breakdown_low','breakdown_at','rebound_at'])),
     ['experiment_id','coin','candles','coverage'],hourly_setup_prefilter),
    ("history_read", "Read completed candles from the history archive. UTC epoch seconds, page of up to 60.",
     dict(PROPERTIES, venue=S, after={"type": "array"},
          dataset=dict(S, enum=["outcome_prices", "sports_lines", "bybit_polls", *A.SOURCES])), REQUIRED, history_read),
    ('orderflow_read','Researcher: read completed same-venue Binance USD-M OHLCV, taker delta, observed CVD, bounded footprint and finished profiles. Use aligned UTC epoch bounds; continue with next_start.',
     dict(symbol=dict(S,enum=list(F.SYMBOLS)),timeframe=dict(S,enum=list(F.PERIODS)),start=I,end=I,limit=I),
     ['symbol','timeframe','start','end'],orderflow_read),
    ("replay_coverage_preflight", "Researcher: inspect historical replay coverage without running strategy code. "
     "Pass one exact contract and the same aligned UTC epoch start/end bounds as backtest_run. End is exclusive for candles. "
     "Supply the same train/test bar counts or train_days/test_days and total parameter_sets (base plus sweep) to match the folds. "
     "Returns expected and available candles, up to 12 missing ranges, and previous-settlement funding on each fold's boundaries.",
     dict(venue=dict(S, enum=list(_COVERAGE_INTERVALS)), contract=S, timeframe=dict(S, enum=list(BYBIT_INTERVALS)),
          warmup_start=I, holdout_end=I, train=I, test=I, train_days=I, test_days=I,
          parameter_sets=dict(I, minimum=1, maximum=8)),
     ["venue", "contract", "timeframe", "warmup_start", "holdout_end"], replay_coverage_preflight),
    ("backtest_run", "Replay a workspace Python Strategy(params). on_bar(ctx) receives only completed bars. "
     "Execution is perps only, using native perpetual candles. Files and verdict are host-scored. "
     "Use Bybit for BTCUSDT, ETHUSDT, SOLUSDT, DOGEUSDT and HYPEUSDT, including 30m bars. "
     "One run supports a year at 5m for those five, "
     "or 90 days at 1m for one symbol. Supply train_days and test_days together for UTC-day windows; train and test "
     "are legacy bar counts. Up to eight chronological folds and 24 train/holdout replays fit a parameter sweep. "
     "max_hold_s (60 to 2592000) replaces the live 4 h perps hold limit for this run when the source rule holds longer. "
     "Researcher can opt into venue binance_vision for same-venue bars and ctx.orderflow. Full bar coverage is required. "
     "ctx.orderflow[symbol] has bar (OHLCV, taker_buy, taker_sell, delta, cvd_observed, "
     "cvd_prior_gap_days, vwap, agg_trades, footprint as [price, buy, sell] rows), profiles (completed UTC and New York "
     "profiles), and developing_ny (latest profile prefix or null). Profiles give starts_at, ends_at, poc, "
     "value_area_low, value_area_high and volume. "
     "For a Bybit replay, Researcher can enable rolling_session_low={} for longs. The stop is the low of the previous "
     "two completed UTC days by default. Set sessions from 1 to 7. Execution uses 1m bars and requires all warm-up "
     "and execution minutes. Same-minute stop and target touches take the stop. "
     "Supply source_timeframe and list any deviations from the original rule. Changed rules are labeled adaptations.",
     dict(PROPERTIES, timeframe=dict(S, enum=list(BYBIT_INTERVALS)), path_to_strategy_file=S, params=O,
          sweep={"type": "array", "items": O},
          train=I, test=I, train_days=I, test_days=I, min_n=I, rule_id=S,
          venue=dict(S, enum=["hyperliquid", "bybit", F.VENUE]), max_hold_s=I, source_timeframe=S, tested_timeframe=S,
          deviations={'type':'array','items':S,'maxItems':12},
          rolling_session_low=dict(O, properties={"sessions": dict(I, minimum=1, maximum=7)}, additionalProperties=False)),
     ["path_to_strategy_file", *REQUIRED], backtest_run),
)
