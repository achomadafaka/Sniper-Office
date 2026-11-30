"""Host-side replay scoring and evidence storage."""

from bisect import bisect_right
from contextlib import closing
from functools import lru_cache
import hashlib
import json
from math import isfinite
from operator import itemgetter
import sqlite3
import time
import uuid

from sniper_office.backtest.metrics import eligible, metrics, windows
from sniper_office.markets import books as B, common as C, video_provenance
from . import bar_book, orderflow_read as F, replay_history as H
from .replay_jail import Jail, ReplayFailed
from .replay_workspace import REPORT_LIMIT, source

REPORT_SCHEMA = """CREATE TABLE IF NOT EXISTS bk_backtests (
    id TEXT PRIMARY KEY, role TEXT NOT NULL, actor TEXT NOT NULL, epoch TEXT NOT NULL,
    lane TEXT NOT NULL, at REAL NOT NULL, report TEXT NOT NULL
)"""
LINK_SCHEMA = """CREATE TABLE IF NOT EXISTS bk_strategy_backtests (
    strategy_id TEXT PRIMARY KEY, backtest_id TEXT NOT NULL UNIQUE
)"""


RUN_LIMIT_S = 120      # whole report: every fold and parameter set
REPLAY_LIMIT_S = 45    # one replay; long-hold runs keep positions open and take longer per bar
FUNDING_WINDOW_S = {"hyperliquid": 7200, "bybit": 9 * 3600}   # hourly settlements vs Bybit's 8-hourly, plus slack
DAY_S = 86400
_TRADE_METRICS = ("n", "win_rate", "mean_return", "median_return", "mean_cost_return", "profit_factor", "cost_share_of_gross")
FIDELITY_FIELDS = ('source_timeframe', 'tested_timeframe', 'deviations', 'source_match', 'maker_sensitivity', 'ambiguous_bars')
FLOW_FIELDS = ('price_source','flow_source','funding_coverage','leverage_terms')


def term_rows(db, venue, symbol, span=None):
    if venue==F.VENUE:
        return F.funding_rows(db,symbol,span),[]
    funding_sql = "SELECT at_ms,rate FROM funding WHERE venue=? AND symbol=?"
    leverage_sql = "SELECT at,max_leverage FROM market_terms WHERE symbol=?"
    if span is None:
        funding = db.execute(funding_sql + " ORDER BY at_ms", (venue, symbol)).fetchall()
        leverage = db.execute(leverage_sql + " ORDER BY at", (symbol,)).fetchall()
    else:
        start, end = span
        funding = db.execute(funding_sql + " AND at_ms BETWEEN ? AND ? ORDER BY at_ms",
                             (venue, symbol, (start - FUNDING_WINDOW_S[venue]) * 1000, end * 1000)).fetchall()
        leverage = db.execute(leverage_sql + " AND at<=? ORDER BY at", (symbol, end)).fetchall()
        if not leverage:
            leverage = db.execute(leverage_sql + " ORDER BY at LIMIT 1", (symbol,)).fetchall()
    return funding, leverage


def terms(db, venue="hyperliquid", *, span=None):
    """lookup(symbol, at) -> (funding rate, max leverage); missing names symbols with no usable terms. Max leverage was only
    recorded from 2026-11-25, so a bar older than the first observation uses that first observation: a venue setting that
    rarely moves, assumed rather than observed, and named in `assumed` so the report says so. Funding is never assumed."""
    missing, assumed = set(), set()
    timestamp = itemgetter(0)

    @lru_cache(maxsize=32)
    def series(symbol):
        return term_rows(db, venue, symbol, span)

    def lookup(symbol, at):
        funding, leverage = series(symbol)
        fund_idx = bisect_right(funding, at * 1000, key=timestamp) - 1
        leverage_idx = bisect_right(leverage, at, key=timestamp) - 1
        has_funding = fund_idx >= 0 and funding[fund_idx][0] >= (at - FUNDING_WINDOW_S[venue]) * 1000
        if leverage and leverage_idx < 0:
            assumed.add(symbol)
        if not has_funding or not leverage:
            missing.add(symbol)
        return funding[fund_idx][1] if has_funding else None, leverage[max(0, leverage_idx)][1] if leverage else None

    lookup.assumed = assumed
    return lookup, missing


def window_plan(bars, configs, train, test, *, calendar=None):
    if calendar is None:
        boundaries = sorted({b.start for b in bars} | {b.end for b in bars})
        units = 1
        train_arg, test_arg = "train", "test"
    else:
        start, end, step = calendar
        if start % step or end % step:
            raise ValueError("align start and end to the timeframe for train_days/test_days")
        boundaries = range(start, end + 1, step)
        units = DAY_S // step
        train_arg, test_arg = "train_days", "test_days"
    intervals = len(boundaries) - 1
    if train is None and test is None:
        train = intervals * 2 // 3
        test = intervals - train
    if not all(type(value) is int and value > 0 for value in (train, test)):
        raise ValueError(f"{train_arg} and {test_arg} must be positive integers supplied together")
    remaining = intervals - train * units
    folds = remaining // (test * units)
    limit = min(8, 24 // (len(configs) + 1))
    if folds < 1:
        raise ValueError(f"range holds {intervals // units} units; use {train_arg} + {test_arg} <= {intervals // units}, "
                         "or extend the range")
    if folds > limit:
        minimum = remaining // ((limit + 1) * units) + 1
        raise ValueError(f"{folds} folds requested; up to {limit} fit this parameter sweep. "
                         f"Keep {train_arg}={train} and use {test_arg}={minimum} or larger within the remaining range.")
    return list(windows(boundaries, train * units, test * units))


def report(db, bars, symbols, code, configs, train, test, pol, min_n, venue="hyperliquid", *, plan=None, rolling=None):
    """Select parameters in each train window, then score unseen windows cold."""
    schedule = window_plan(bars, configs, train, test) if plan is None else plan
    deadline = time.monotonic() + RUN_LIMIT_S
    folds = []
    execution_options = {} if rolling is None else {"rolling": rolling}
    for in_sample, holdout in schedule:
        train_scores = [
            one(db, bars, symbols, code, params, in_sample, pol, deadline, venue, **execution_options)["stats"]
            for params in configs
        ]
        best = max(
            range(len(train_scores)),
            key=lambda i: (train_scores[i]["mean_return"]
                           if train_scores[i]["mean_return"] is not None else float("-inf")),
        )
        out = one(db, bars, symbols, code, configs[best], holdout, pol, deadline, venue, **execution_options)
        folds.append({
            "train": in_sample, "holdout": holdout, "params": configs[best],
            "train_scores": train_scores, "out_of_sample": out,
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
    by_symbol = {symbol: [] for symbol in symbols}
    for trade in trades:
        by_symbol[trade["instrument"].split(":", 1)[1]].append(trade)
    per_symbol = {}
    for symbol, rows in by_symbol.items():
        stats = metrics(rows, (), starting_cash)
        per_symbol[symbol] = {key: stats[key] for key in _TRADE_METRICS}
    positive = sum(stats["mean_return"] is not None and stats["mean_return"] > 0 for stats in per_symbol.values())
    majority_positive = 2 * positive > len(symbols)
    pooled_passed = eligible(cost_stats, min_n)
    passed = complete and pooled_passed and majority_positive
    verdict = ("Holdout met the minimum trade count with positive mean net return." if passed else
               "Holdout coverage is incomplete." if not complete else
               "Pooled holdout passed, but a majority of symbols need positive mean net return." if pooled_passed else
               "Holdout needs the minimum trade count and positive mean net return.")
    policy = B.policy(pol)
    flow_provenance = {}
    if venue==F.VENUE:
        flow_provenance = dict(price_source='binance_vision_usdm_aggTrades',flow_source='binance_vision_usdm_aggTrades',
                               funding_coverage='unknown_or_incomplete' if any(run['missing_terms'] for run in sampled) else 'observed',
                               leverage_terms='paper_policy_cap_venue_limits_unknown')
    venue_costs = (dict(venue=venue,funding_freshness='archived interval plus 60 seconds') if venue==F.VENUE else {})
    doc = {
        "symbols": symbols, "code_sha256": hashlib.sha256(code).hexdigest(),
        "folds": folds, "out_of_sample": cost_stats, "equity_curve": combined, "coverage_complete": complete,
        "verdict": verdict, "min_n": min_n, "passed": passed, "per_symbol": per_symbol,
        "positive_symbols": positive, "majority_positive": majority_positive,
        "cost_model": dict(fee_bps_per_side=policy["perp_fee_bps"], slippage_bps_per_side=policy["perp_slip_bps"],
                           funding="archived venue rate accrued by the paper book",
                           funding_rate_interval_hours=1, funding_max_age_s=FUNDING_WINDOW_S.get(venue),
                           execution="bar-open fills, with adverse intrabar rail first", **venue_costs),
        "warning": "Parameter selection across multiple tests raises overfitting risk." if len(configs) > 1 else None,
        **flow_provenance,
    }
    if rolling is not None:
        doc["rolling_session_low"] = dict(sessions=rolling.sessions, session="utc_calendar_day", side="long",
                                          execution_timeframe="1m", gap_fill="minute_open",
                                          same_minute="stop_before_target", minutes_sha256=rolling.digest)
        doc["cost_model"]["execution"] = "signal-bar decisions, 1m open fills and adverse intrabar rail first"
    return doc


def one(db, bars, symbols, code, params, span, pol, deadline, venue="hyperliquid", *, rolling=None):
    subset = [b for b in bars if span[0] <= b.start and b.end <= span[1]]
    flow = F.features(db) if venue==F.VENUE else None
    lookup, missing = (F.funding_terms(db,span,paper_leverage=B.policy(pol)['perp_max_leverage'])
                       if flow is not None else terms(db,venue,span=span))

    def on_bar(at, completed, positions):
        frame = {'orderflow':flow(at,completed)} if flow is not None else {}
        orders = worker.on_bar(at, completed, positions, **frame)
        if not orders.keys() <= symbol_set:
            raise ReplayFailed("order names a symbol outside the run")
        return orders

    symbol_set = set(symbols)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ReplayFailed("run time limit")
    execution_options = {}
    if rolling is not None:
        minutes = [bar for bar in rolling.minutes if span[0] <= bar.start and bar.end <= span[1]]
        execution_options.update(execution=minutes, session_lows=rolling.levels)
    with Jail(code, params, timeout=min(REPLAY_LIMIT_S, remaining)) as worker:
        result = bar_book.run(subset, on_bar, terms=lookup, policy=pol, **execution_options)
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
    result["assumed_leverage_terms"] = sorted(lookup.assumed)   # first observed max leverage applied to earlier bars
    return result


def add_fidelity(doc, *, source_timeframe, tested_timeframe, deviations, intraday, video_rule):
    source_match = ('adaptation' if deviations or source_timeframe not in (None, tested_timeframe) else
                    'matched' if source_timeframe else 'unknown' if video_rule else 'not_applicable')
    if source_match == 'adaptation':
        doc['verdict'] = 'Adaptation, not the source strategy. ' + doc['verdict']
    elif source_match == 'unknown':
        doc['verdict'] = 'Source timeframe unavailable. Source strategy remains unverified. ' + doc['verdict']
    sampled = [fold['out_of_sample'] for fold in doc['folds']]
    trades = [trade for run in sampled for trade in run.get('trades', ())]
    ambiguous = sum(trade.get('ambiguous_rail_bar') is True for trade in trades)
    share = ambiguous / len(trades) if trades else None
    doc.update(source_timeframe=source_timeframe, tested_timeframe=tested_timeframe,
               deviations=deviations, source_match=source_match,
               maker_sensitivity=maker_sensitivity(trades, sampled[0].get('starting_cash', 1.0)),
               ambiguous_bars=dict(trade_count=ambiguous, holdout_trades=len(trades), share=share,
                                   recommendation='Rerun the holdout on 1m bars.' if intraday and tested_timeframe != '1m'
                                   and share is not None and share > .1 else None))


def maker_sensitivity(trades, starting_cash):
    adjusted = []
    count = 0
    for trade in trades:
        limit = trade.get('entry_limit_price')
        if trade.get('entry_order_type') == 'limit' and type(limit) in (float, int) and isfinite(limit) and limit > 0:
            order_cost = limit * trade['qty'] / 10000
            entry_slip = trade.get('entry_slippage_cost', 0)
            trade = dict(trade, entry_fee=order_cost, slippage_cost=trade.get('slippage_cost', 0)-entry_slip,
                         realized=trade['realized'] + trade['entry_fee'] + entry_slip - order_cost)
            count += 1
        adjusted.append(trade)
    values = metrics(adjusted, (), starting_cash)
    return dict(eligible_entries=count, maker_fee_bps_per_side=1.0, maker_slippage_bps=0,
                basis='assumption', scope='Explicit limit entries only. Exit fees, exit slippage, and funding are unchanged.',
                stats={key: values[key] for key in _TRADE_METRICS})


def cached(ledger, role, actor, epoch, key):
    if not key or not ledger.execute("SELECT 1 FROM sqlite_master WHERE name='bk_backtests'").fetchone():
        return None
    row = ledger.execute("""SELECT id,report FROM bk_backtests WHERE role=? AND actor=? AND epoch=? AND lane='perps'
                            AND CASE WHEN json_valid(report) THEN json_extract(report,'$.replay_key') END=?
                            ORDER BY at,id LIMIT 1""", (role, actor, epoch, key)).fetchone()
    return (row[0], json.loads(row[1])) if row else None


def store(ledger, role, actor, epoch, at, doc, workspace, *, artifact_io, include_cached_report=False):
    identifier = "bt_" + uuid.uuid4().hex
    report_text = json.dumps(doc, allow_nan=False)
    if len(report_text) > REPORT_LIMIT:
        raise ReplayFailed("report size limit")
    digest = {key: doc[key] for key in (
        "symbols", "code_sha256", "coverage_complete", "out_of_sample", "verdict",
    )}
    for key in ("timeframe", "start", "end", "coverage", "venue", "min_n", "passed", "cost_model", "warning", "configs",
                "max_hold_s", "per_symbol", "positive_symbols", "majority_positive", "replay_key", "last_fold_stats",
                *FIDELITY_FIELDS, *FLOW_FIELDS, "rolling_session_low"):
        if key in doc:
            digest[key] = doc[key]
    digest["folds"] = [{key: fold[key] for key in ("train", "holdout", "params", "train_scores") if key in fold}
                       for fold in doc["folds"]]
    digest["equity_curve"] = curve_points(doc)
    rule_id = doc.get("rule_id")
    if rule_id is not None:
        digest["rule_id"] = rule_id
    files = [(identifier + ".json", report_text), (identifier + ".svg", svg(doc))]
    io = artifact_io
    created = io.write(files)
    try:
        with C.txn(ledger):
            ledger.execute(REPORT_SCHEMA)
            prior = cached(ledger, role, actor, epoch, doc.get('replay_key'))
            if prior is None:
                ledger.execute("INSERT INTO bk_backtests VALUES (?,?,?,?,?,?,?)",
                               (identifier, role, actor, epoch, "perps", at, json.dumps(digest, allow_nan=False)))
                if rule_id is not None:
                    _link_video_replay(ledger, rule_id, role, identifier, doc)
    except BaseException:
        io.remove(created)
        raise
    if prior is not None:
        io.remove(created)
        identifier = prior[0]
        created = [identifier + '.json', identifier + '.svg']
    result = (identifier, created)
    return (*result, prior[1] if prior is not None else None) if include_cached_report else result


def _link_video_replay(ledger, rule_id, role, identifier, doc):
    existing = ledger.execute('SELECT backtest_json,rule_text FROM bk_video_rules WHERE rule_id=? AND role=?',
                              (rule_id, role)).fetchone()
    if existing is None:
        raise ReplayFailed('Video Lab rule no longer belongs to this seat')
    match = doc.get('source_match')
    status = ('adaptation' if match == 'adaptation' else 'blocked' if match == 'unknown' or not doc['coverage_complete']
              else 'passed' if doc['passed'] else 'failed')
    old = video_provenance.metadata(existing[0])
    recorded = video_provenance.rule_timeframe(*existing)
    if recorded is not None and recorded != doc.get('source_timeframe'):
        raise ReplayFailed('Video Lab source timeframe changed during the replay')
    replay = {**old, 'backtest_id': identifier, 'reason': doc['verdict'],
              **{key: doc.get(key) for key in ('source_timeframe', 'tested_timeframe', 'deviations', 'source_match')}}
    # Keep a proven source result current when a later adaptation or unverified run is submitted.
    if match in ('adaptation', 'unknown') and old.get('source_match') == 'matched' and old.get('backtest_id'):
        return
    ledger.execute('UPDATE bk_video_rules SET status=?, backtest_json=? WHERE rule_id=? AND role=?',
                   (status, json.dumps(replay), rule_id, role))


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
    rows = ledger.execute('''WITH ordered AS (
        SELECT id,role,lane,at,report,row_number() OVER (
          PARTITION BY role,actor,lane,COALESCE('key:'||CASE WHEN json_valid(report) THEN
            CASE WHEN json_type(report,'$.replay_key')='text' THEN json_extract(report,'$.replay_key') END END,
            'report:'||report) ORDER BY at,id) AS occurrence
        FROM bk_backtests WHERE epoch=?)
        SELECT id,role,lane,at,report FROM ordered WHERE occurrence=1 ORDER BY at DESC,id DESC LIMIT 10''', (epoch,))
    items = []
    for identifier, role, lane, at, raw in rows:
        try:
            doc = json.loads(raw)
        except (TypeError, ValueError):
            continue
        item = dict(id=identifier, role=role, lane=lane, at=at, symbols=doc["symbols"],
                    verdict=doc["verdict"], stats=doc["out_of_sample"], equity_curve=doc["equity_curve"])
        if "rule_id" in doc:
            item["rule_id"] = doc["rule_id"]
        item.update({key: doc[key] for key in FIDELITY_FIELDS if key in doc})
        items.append(item)
    return {"state": "known", "rows": items}
