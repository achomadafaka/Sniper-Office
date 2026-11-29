"""Seat entry points for read-only history and host-scored workspace replay."""

from contextlib import closing
from dataclasses import asdict
from itertools import islice
import hashlib
import json
import math
from pathlib import Path
import sqlite3

from sniper_office.backtest import Bar
from sniper_office.markets import books as B, tools as T
from . import replay_history as H, replay_reports as R, replay_sources as A
from . import bybit_history as BH, bybit_replay as BR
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


BYBIT_INTERVALS = {**H.INTERVALS, "15m": 900, "8h": 28800}
BYBIT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT", "HYPEUSDT")   # 1m candles, funding and terms in bybit_history.db


def bybit_archive(tools):
    return H.reader(tools.cfg.get("bybit_history_db") or Path(tools.cfg["markets_db"]).with_name("bybit_history.db"))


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
                 params=None, sweep=None, train=None, test=None, min_n=10, rule_id=None, venue="hyperliquid", max_hold_s=None):
    return _backtest_run(tools, path_to_strategy_file, symbols, timeframe, start, end,
                         params, sweep, train, test, min_n, rule_id=rule_id, venue=venue, max_hold_s=max_hold_s)


MAX_HOLD_CAP_S = 30 * 86400
BYBIT_PAGES = 12   # 1m pages of 100k bars: about 2.3 years, enough for the archive


def _bybit_bars(db, symbols, timeframe, start, end):
    """Bybit's archive holds 1m candles only: page through them and build the asked timeframe from closed 1m bars."""
    step = BYBIT_INTERVALS[timeframe]
    rows, after = [], None
    for _ in range(BYBIT_PAGES):
        page = list(islice(H.read_bars(db, BH.VENUE, symbols, "1m", start, end, after=after), 99999))
        rows += page
        if len(page) < 99999:
            break
        after = (page[-1].start, page[-1].symbol)
    else:
        raise ValueError("bybit range too long")
    if step == 60:
        bars = rows
    else:
        groups = {}
        for b in rows:
            groups.setdefault((b.symbol, b.start // step * step), []).append(b)
        bars = [Bar(symbol, t, t + step, g[0].open, max(x.high for x in g), min(x.low for x in g), g[-1].close,
                  sum(x.volume for x in g))
                for (symbol, t), g in sorted(groups.items(), key=lambda kv: (kv[0][1], kv[0][0]))
                if len(g) == step // 60]   # only complete periods: a missing minute leaves a gap the coverage check reports
    if len(bars) > 100000:
        raise ValueError("over 100000 bars: use a coarser timeframe")
    return bars


def _relabel(value, old, new):
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and item.startswith(old):
                value[key] = new + item[len(old):]
            else:
                _relabel(item, old, new)
    elif isinstance(value, list):
        for item in value:
            _relabel(item, old, new)


def _replay_fingerprint(code, *, max_hold_s, **arguments):
    """Hash effective arguments in a fixed field order, preserving strategy parameter order."""
    try:
        effective_hold = float(max_hold_s) if type(max_hold_s) in (int, float) else max_hold_s
        encoded = json.dumps(dict(arguments, max_hold_s=effective_hold),
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None
    return hashlib.sha256(hashlib.sha256(code).digest() + encoded).digest()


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
        if not isinstance(job, dict) or not required <= job.keys() or job.keys() - required - {"params", "train", "test", "min_n", "rule_id", "venue", "max_hold_s"}:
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


def _backtest_run(tools, path_to_strategy_file, symbols, timeframe, start, end,
                  params=None, sweep=None, train=None, test=None, min_n=10, *, rule_id=None, snapshot=None, venue="hyperliquid", max_hold_s=None):
    now = T.now_of(tools)
    try:
        role = T.role_of(tools)
    except (OSError, sqlite3.Error):
        return T.unknown("seat_identity_unavailable", stage="identity")
    if role is None:
        return T.refused("seat_not_in_epoch")
    try:
        checked(symbols, start, end, now)
        if timeframe not in (BYBIT_INTERVALS if venue == BH.VENUE else H.INTERVALS):
            raise ValueError("unsupported timeframe" + (" (15m and 8h need venue bybit)" if timeframe in BYBIT_INTERVALS else ""))
        configs = [params if params is not None else {}, *(sweep or [])]
        if len(configs) > 8 or any(not isinstance(x, dict) for x in configs):
            raise ValueError("expected at most eight parameter objects")
        if type(min_n) is not int or not 1 <= min_n <= 10000:
            raise ValueError("invalid minimum trade count")
        if rule_id is not None and (not isinstance(rule_id, str) or not 0 < len(rule_id) <= 64):
            raise ValueError("invalid Video Lab rule id")
        if venue not in ("hyperliquid", BH.VENUE) or (venue == BH.VENUE and (not symbols or not set(symbols) <= set(BYBIT_SYMBOLS))):
            raise ValueError(f"venue is hyperliquid, or bybit with symbols from {list(BYBIT_SYMBOLS)}")
        if max_hold_s is not None and (type(max_hold_s) is not int or not 60 <= max_hold_s <= MAX_HOLD_CAP_S):
            raise ValueError(f"max_hold_s is whole seconds from 60 to {MAX_HOLD_CAP_S}")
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

    state = getattr(tools, "plugin_state", None)
    completed = state.setdefault("completed_backtest_runs", {}) if role == "researcher" and isinstance(state, dict) else None
    fingerprint = None

    ledger_path = tools.cfg.get("markets_ledger_db")
    try:
        with closing(H.reader(ledger_path)) as ledger:
            ledger.execute("SELECT book_id FROM bk_books LIMIT 1").fetchone()
            if rule_id is not None and not ledger.execute(
                "SELECT 1 FROM bk_video_rules WHERE rule_id=? AND role=?", (rule_id, role)
            ).fetchone():
                return T.refused("video_rule_not_owned", stage="ledger_read")
    except (OSError, TypeError, sqlite3.Error):
        return T.unknown("backtest_ledger_unavailable", stage="ledger_read")

    coverage = None
    try:
        with closing(bybit_archive(tools) if venue == BH.VENUE else archive(tools)) as db:
            bars = (_bybit_bars(db, symbols, timeframe, start, end) if venue == BH.VENUE
                    else list(H.read_bars(db, "hyperliquid", symbols, timeframe, start, end)))
            counts = dict.fromkeys(symbols, 0)
            for bar in bars:
                if isinstance(bar.close, (int, float)) and math.isfinite(bar.close):
                    counts[bar.symbol] += 1
            coverage = dict(start=start, end=end, timeframe=timeframe, bars_by_symbol=counts,
                            missing_symbols=[symbol for symbol, n in counts.items() if not n])
            if coverage["missing_symbols"] or sum(counts.values()) != len(bars):
                return T.unknown("bar_coverage_unavailable", stage="bar_coverage", coverage=coverage)
            pol = B.policy(tools.cfg)
            if max_hold_s is not None:   # use the source rule's own holding limit
                pol["perp_max_hold_s"] = float(max_hold_s)
            if completed is not None:
                effective_train, effective_test = train, test
                if train is None and test is None:
                    # Match the default split in replay_reports.report after loading the actual bars.
                    windows = len({b.start for b in bars} | {b.end for b in bars}) - 1
                    effective_train = windows * 2 // 3
                    effective_test = windows - effective_train
                fingerprint = _replay_fingerprint(
                    code, symbols=symbols, timeframe=timeframe, start=start, end=end, venue=venue,
                    configs=configs, train=effective_train, test=effective_test, min_n=min_n,
                    max_hold_s=pol["perp_max_hold_s"], rule_id=rule_id,
                )
                if snapshot is not None and fingerprint is not None and fingerprint in completed:
                    identifier = completed[fingerprint]
                    return T.out(dict(state="known", backtest_id=identifier, reason=f"duplicate_of={identifier}"))
            doc = R.report(db, bars, symbols, code, configs, train, test, pol, min_n, venue=venue)
    except (OSError, KeyError, sqlite3.Error):
        return T.unknown("history_unavailable", stage="bar_coverage")
    except (ValueError, ReplayFailed) as exc:
        return T.refused("backtest_failed", stage="replay", coverage=coverage, detail=str(exc)[:240])

    try:
        if T.role_of(tools) != role:
            return T.refused("seat_not_in_epoch")
    except (OSError, sqlite3.Error):
        return T.unknown("seat_identity_unavailable", stage="identity")
    doc.update(timeframe=timeframe, start=start, end=end, venue=venue, max_hold_s=pol["perp_max_hold_s"])
    if venue != "hyperliquid":   # the paper perps book simulates under one internal venue name; label trades with the data's venue
        _relabel(doc, "hyperliquid:", venue + ":")
    if rule_id is not None:
        doc["rule_id"] = rule_id
    try:
        uri = Path(ledger_path).resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)) as ledger:
            identifier, files = R.store(ledger, role, tools.actor, tools.epoch, now, doc, tools.workspace,
                                         artifact_io=workspace)
    except sqlite3.Error:
        return T.unknown("backtest_ledger_unavailable", stage="ledger_write", coverage=coverage)
    except OSError:
        return T.unknown("workspace_report_unavailable", stage="workspace_report", coverage=coverage)
    except (ValueError, ReplayFailed) as exc:
        return T.refused("backtest_failed", stage="report", detail=str(exc)[:240])
    if snapshot is not None:
        return T.out(dict(state="known", backtest_id=identifier))
    if completed is not None and fingerprint is not None:
        completed[fingerprint] = identifier
    curve = R.curve_points(doc)
    last_stats = doc["folds"][-1]["out_of_sample"]["stats"]
    return T.out(dict(state="known", backtest_id=identifier, files=files,
                      out_of_sample=doc["out_of_sample"], last_fold_stats=last_stats,
                      equity_curve=curve[::4], verdict=doc["verdict"], warning=doc["warning"]))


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
    ("history_read", "Read completed candles from the history archive. UTC epoch seconds, page of up to 60.",
     dict(PROPERTIES, venue=S, after={"type": "array"},
          dataset=dict(S, enum=["outcome_prices", "sports_lines", "bybit_polls", *A.SOURCES])), REQUIRED, history_read),
    ("backtest_run", "Replay a workspace Python Strategy(params). on_bar(ctx) receives only completed bars. "
     "Execution is perps only, using native perpetual candles. Files and verdict are host-scored. "
     "venue 'hyperliquid' (default) or 'bybit' (symbols ['BTCUSDT'], about a year of 1m candles built into 5m/1h/4h/1d; "
     "use 1h or coarser for long ranges, 1m allows about 69 days). "
     "max_hold_s (60 to 2592000) replaces the live 4 h perps hold limit for this run when the source rule holds longer.",
     dict(PROPERTIES, path_to_strategy_file=S, params=O, sweep={"type": "array", "items": O},
          train=I, test=I, min_n=I, rule_id=S, venue=dict(S, enum=["hyperliquid", "bybit"]), max_hold_s=I),
     ["path_to_strategy_file", *REQUIRED], backtest_run),
)
