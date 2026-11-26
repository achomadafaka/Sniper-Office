"""Host-side replay scoring and evidence storage."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import PurePosixPath
import stat
import sqlite3
import time
import uuid

from sniper_office.backtest.metrics import eligible, metrics, windows
from sniper_office.markets import common as C
from . import bar_book, replay_history as H
from .replay_jail import Jail, MAX_BYTES, ReplayFailed

REPORT_SCHEMA = """CREATE TABLE IF NOT EXISTS bk_backtests (
    id TEXT PRIMARY KEY, role TEXT NOT NULL, actor TEXT NOT NULL, epoch TEXT NOT NULL,
    lane TEXT NOT NULL, at REAL NOT NULL, report TEXT NOT NULL
)"""
LINK_SCHEMA = """CREATE TABLE IF NOT EXISTS bk_strategy_backtests (
    strategy_id TEXT PRIMARY KEY, backtest_id TEXT NOT NULL UNIQUE
)"""


def source(workspace, path):
    parts = PurePosixPath(path).parts
    if parts[:3] == ("/", "opt", "workspace"):
        parts = parts[3:]
    if not parts or len(parts) > 8 or any(part in ("/", "..") for part in parts):
        raise ValueError("strategy must be under /opt/workspace")
    folder = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
                raise ValueError("expected one regular workspace file up to 64 KiB")
            return stream.read(MAX_BYTES + 1)
    finally:
        os.close(folder)


def terms(db):
    missing = set()

    def lookup(symbol, at):
        funding = db.execute(
            "SELECT rate FROM funding WHERE venue='hyperliquid' AND symbol=? "
            "AND at_ms BETWEEN ? AND ? ORDER BY at_ms DESC LIMIT 1",
            (symbol, (at - 7200) * 1000, at * 1000),
        ).fetchone()
        leverage = db.execute(
            "SELECT max_leverage FROM market_terms WHERE symbol=? AND at<=? ORDER BY at DESC LIMIT 1",
            (symbol, at),
        ).fetchone()
        if funding is None or leverage is None:
            missing.add(symbol)
        return funding[0] if funding else None, leverage[0] if leverage else None

    return lookup, missing


def report(db, bars, symbols, code, configs, train, test, pol, min_n):
    """Select parameters in each train window, then score unseen windows cold."""
    boundaries = sorted({b.start for b in bars} | {b.end for b in bars})
    if train is None and test is None:
        train = (len(boundaries) - 1) * 2 // 3
        test = len(boundaries) - 1 - train
    if not (isinstance(train, int) and isinstance(test, int)):
        raise ValueError("train and test windows must be specified together")
    schedule = list(windows(boundaries, train, test))
    if not 1 <= len(schedule) <= 8 or len(schedule) * (len(configs) + 1) > 24:
        raise ValueError("expected 1–8 windows and at most 24 total replays")
    deadline = time.monotonic() + 60
    folds = []
    for in_sample, holdout in schedule:
        candidates = [
            one(db, bars, symbols, code, params, in_sample, pol, deadline)
            for params in configs
        ]
        best = max(
            range(len(candidates)),
            key=lambda i: (candidates[i]["stats"]["mean_return"]
                           if candidates[i]["stats"]["mean_return"] is not None else float("-inf")),
        )
        out = one(db, bars, symbols, code, configs[best], holdout, pol, deadline)
        folds.append({
            "train": in_sample, "holdout": holdout, "params": configs[best],
            "train_scores": [candidate["stats"] for candidate in candidates], "out_of_sample": out,
        })
    sampled = [entry["out_of_sample"] for entry in folds]
    trades = [trade for run in sampled for trade in run["trades"]]
    starting_cash = sampled[0]["starting_cash"]
    combined = []
    for run in sampled:
        factor = combined[-1]["equity"] / starting_cash if combined else 1.0
        combined.extend(dict(point, equity=point["equity"] * factor) for point in run["equity_curve"])
    cost_stats = metrics(trades, combined, starting_cash)
    complete = all(run["coverage_complete"] for run in sampled)
    passed = complete and eligible(cost_stats, min_n)
    verdict = ("Holdout met the minimum trade count with positive mean net return." if passed else
               "Holdout coverage is incomplete." if not complete else
               "Holdout needs the minimum trade count and positive mean net return.")
    return {
        "symbols": symbols, "code_sha256": hashlib.sha256(code).hexdigest(),
        "folds": folds, "out_of_sample": cost_stats, "equity_curve": combined, "coverage_complete": complete,
        "verdict": verdict, "min_n": min_n, "passed": passed,
        "warning": "Parameter selection across multiple tests raises overfitting risk." if len(configs) > 1 else None,
    }


def one(db, bars, symbols, code, params, span, pol, deadline):
    subset = [b for b in bars if span[0] <= b.start and b.end <= span[1]]
    lookup, missing = terms(db)

    def on_bar(at, completed):
        orders = worker.on_bar(at, completed)
        if not orders.keys() <= symbol_set:
            raise ReplayFailed("order names a symbol outside the run")
        return orders

    symbol_set = set(symbols)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ReplayFailed("run time limit")
    with Jail(code, params, timeout=min(15, remaining)) as worker:
        result = bar_book.run(subset, on_bar, terms=lookup, policy=pol)
    result["stats"] = metrics(result["trades"], result["equity_curve"], result["starting_cash"])
    # An open terminal position or gap prevents a tested receipt.
    observed = {}
    first = {}
    gaps = False
    for bar in subset:
        first.setdefault(bar.symbol, bar.start)
        if bar.symbol in observed and observed[bar.symbol] != bar.start:
            gaps = True
        observed[bar.symbol] = bar.end
    result["coverage_complete"] = (
        not missing and not gaps and observed.keys() == symbol_set
        and all(at == span[0] for at in first.values())
        and all(at == span[1] for at in observed.values())
        and bool(result["equity_curve"]) and not result["equity_curve"][-1]["open"]
    )
    result["missing_terms"] = sorted(missing)
    return result


def store(ledger, role, actor, epoch, at, doc, workspace):
    identifier = "bt_" + uuid.uuid4().hex
    report_text = json.dumps(doc, allow_nan=False)
    if len(report_text) > 16 * 1024 ** 2:
        raise ReplayFailed("report size limit")
    digest = {key: doc[key] for key in (
        "symbols", "code_sha256", "coverage_complete", "out_of_sample", "verdict",
    )}
    digest["equity_curve"] = curve_points(doc)
    files = [(identifier + ".json", report_text), (identifier + ".svg", svg(doc))]
    folder = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    created = []
    try:
        for name, content in files:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o644, dir_fd=folder)
            created.append(name)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
        ledger.execute(REPORT_SCHEMA)
        ledger.execute("INSERT INTO bk_backtests VALUES (?,?,?,?,?,?,?)",
                       (identifier, role, actor, epoch, "perps", at, json.dumps(digest, allow_nan=False)))
    except BaseException:
        for name in created:
            try:
                os.unlink(name, dir_fd=folder)
            except FileNotFoundError:
                pass
        raise
    finally:
        os.close(folder)
    return identifier, created


def curve_points(doc):
    curve = doc["equity_curve"]
    stride = max(1, (len(curve) + 199) // 200)
    return curve[::stride] + (curve[-1:] if len(curve) > 1 and (len(curve) - 1) % stride else [])


def svg(doc):
    curve = curve_points(doc)
    values = [point["equity"] for point in curve]
    floor, ceiling = (min(values), max(values)) if values else (0, 1)
    points = " ".join(
        f"{10 + 620 * i / max(1, len(values) - 1):.2f},"
        f"{170 - 160 * (y - floor) / (ceiling - floor or 1):.2f}"
        for i, y in enumerate(values)
    )
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 180">'
            '<title>Out-of-sample equity curve</title><rect width="640" height="180" fill="#fff"/>'
            f'<polyline points="{points}" fill="none" stroke="#146c43" stroke-width="2"/></svg>\n')


def active_epoch(path):
    try:
        with closing(H.reader(path)) as office:
            rows = office.execute("SELECT DISTINCT epoch_id FROM office_v2_roster WHERE sealed=0 LIMIT 2").fetchall()
    except (TypeError, OSError, sqlite3.Error):
        return None
    return rows[0][0] if len(rows) == 1 else None


def recent(ledger, epoch):
    exists = ledger.execute("SELECT 1 FROM sqlite_master WHERE name='bk_backtests'").fetchone()
    if not epoch:
        return {"state": "unknown", "reason": "active_epoch_unknown", "rows": []}
    if not exists:
        return {"state": "unknown", "reason": "backtests_table_missing", "rows": []}
    rows = ledger.execute(
        "SELECT id,role,lane,at,report FROM bk_backtests WHERE epoch=? ORDER BY at DESC LIMIT 10",
        (epoch,),
    )
    items = []
    for identifier, role, lane, at, raw in rows:
        doc = json.loads(raw)
        items.append(dict(id=identifier, role=role, lane=lane, at=at, symbols=doc["symbols"],
                          verdict=doc["verdict"], stats=doc["out_of_sample"], equity_curve=doc["equity_curve"]))
    return {"state": "known", "rows": items}
