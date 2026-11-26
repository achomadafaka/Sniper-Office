"""Seat entry points for read-only history and host-scored workspace replay."""

from contextlib import closing
from dataclasses import asdict
import math
from pathlib import Path
import sqlite3

from sniper_office.markets import tools as T
from . import replay_history as H, replay_reports as R, replay_sources as A
from .replay_jail import ReplayFailed

S = {"type": "string"}
I = {"type": "integer"}
O = {"type": "object"}
PROPERTIES = {
    "symbols": {"type": "array", "items": S, "minItems": 1, "maxItems": 32},
    "timeframe": {"type": "string", "enum": list(H.INTERVALS)},
    "start": I, "end": I,
}
REQUIRED = list(PROPERTIES)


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
        with closing(archive(tools)) as db:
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
                  "after": [rows[59]["start"], rows[59]["symbol"]] if len(rows) == 61 else None})


@T.guarded
def backtest_run(tools, _feed, ledger, pol, role, now, path_to_strategy_file, symbols,
                 timeframe, start, end, params=None, sweep=None, train=None, test=None, min_n=10):
    try:
        checked(symbols, start, end, now)
        configs = [params if params is not None else {}, *(sweep or [])]
        if len(configs) > 8 or any(not isinstance(x, dict) for x in configs):
            raise ValueError("expected at most eight parameter objects")
        if type(min_n) is not int or not 1 <= min_n <= 10000:
            raise ValueError("invalid minimum trade count")
        code = R.source(tools.workspace, path_to_strategy_file)
        with closing(archive(tools)) as db:
            bars = list(H.read_bars(db, "hyperliquid", symbols, timeframe, start, end))
            if not bars or any(not math.isfinite(b.close) for b in bars):
                return T.unknown("history_missing")
            doc = R.report(db, bars, symbols, code, configs, train, test, pol, min_n)
        if T.role_of(tools) != role:
            return T.refused("seat_not_in_epoch")
        doc.update(timeframe=timeframe, start=start, end=end)
        identifier, files = R.store(ledger, role, tools.actor, tools.epoch, now, doc, tools.workspace)
    except (OSError, sqlite3.Error):
        return T.unknown("history_workspace_or_ledger_unavailable")
    except (ValueError, ReplayFailed) as exc:
        return T.refused("backtest_failed", detail=str(exc)[:240])
    curve = R.curve_points(doc)
    last_stats = doc["folds"][-1]["out_of_sample"]["stats"]
    return T.out(dict(state="known", backtest_id=identifier, files=files,
                      out_of_sample=doc["out_of_sample"], last_fold_stats=last_stats,
                      equity_curve=curve[::4], verdict=doc["verdict"], warning=doc["warning"]))


TOOLS = (
    ("history_read", "Read completed candles from the history archive. UTC epoch seconds, page of up to 60.",
     dict(PROPERTIES, venue=S, after={"type": "array"},
          dataset=dict(S, enum=["outcome_prices", "sports_lines", *A.SOURCES])), REQUIRED, history_read),
    ("backtest_run", "Replay a workspace Python Strategy(params). on_bar(ctx) receives only completed bars. "
     "This version executes native perpetual candle strategies. Files and verdict are host-scored.",
     dict(PROPERTIES, path_to_strategy_file=S, params=O, sweep={"type": "array", "items": O},
          train=I, test=I, min_n=I), ["path_to_strategy_file", *REQUIRED], backtest_run),
)
