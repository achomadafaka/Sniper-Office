"""Adapt historical perpetual candle observations to the Office paper ledger."""

from collections import defaultdict
from contextlib import closing
import json
from math import inf, nextafter

from sniper_office.backtest import replay
from sniper_office.markets import books as B, common as C

BOOK = "replay"
STRATEGY = "workspace-replay"
REQUIRED = {"side", "margin_usd", "leverage", "sl_pct", "tp_pct"}
POSITION_FIELDS = ("side", "qty", "entry_price", "entry_at", "notional", "sl_price", "tp_price")
_OPEN_POSITIONS_SQL = f"SELECT * FROM bk_positions WHERE book_id='{BOOK}' AND status='open'"
UTC_DAY_S = 86400


def run(bars, on_bar, *, terms, policy=None, execution=None, session_lows=None):
    """Replay orders on a private ledger, with point-in-time funding and leverage.

    Opening observations handle gaps. At completion, the known range can
    trigger a rail, using the adverse rail first when the order is ambiguous.
    Opt-in minute execution keeps strategy callbacks and equity samples on
    the original signal clock. The rolling low applies only to longs.
    """
    with closing(C.connect(":memory:", C.LEDGER_SCHEMA)) as ledger, closing(
        C.connect(":memory:", C.FEED_SCHEMA)
    ) as feed:
        pol = B.policy(policy)
        pol["review_gate"] = False
        B.book(ledger, BOOK, "perps", now=1, start_cash=pol["start_cash"])
        ledger.execute(
            "INSERT INTO bk_strategies(strategy_id,lane,owner_role,status,created_at) "
            "VALUES (?,'perps','replay','testing',0)", (STRATEGY,),
        )
        curve = []
        ambiguous_ids = set()
        rolling_exits = {}
        signal_closes = defaultdict(list)
        signal_boundaries = set()
        if execution is not None:
            for bar in bars:
                signal_closes[bar.end].append(bar)
                signal_boundaries.update((bar.start, bar.end))

        def positions(symbol):
            return ledger.execute(_OPEN_POSITIONS_SQL + " AND instrument=? ORDER BY rowid",
                                  ("hyperliquid:" + symbol,)).fetchall()

        def quote_at(at, symbol, price, mark):
            funding, max_leverage = terms(symbol, at)
            feed.execute("DELETE FROM mk_perp_ticks WHERE venue='hyperliquid' AND coin=?",
                         (symbol,))
            feed.execute(
                "INSERT INTO mk_perp_ticks(venue,coin,mark,mid,funding,funding_h,"
                "max_leverage,source,fetched_at) VALUES ('hyperliquid',?,?,?, ?,1,?,'replay',?)",
                (symbol, mark, price, funding, max_leverage, at),
            )

        def step(pos, at, rolling_price=None):
            with C.txn(ledger):
                why = B.step(ledger, feed, pos, at, pol)
            if rolling_price is not None and why == "stop_loss":
                rolling_exits[pos["pos_id"]] = rolling_price

        def rolling_stop(pos, symbol, at):
            if session_lows is None or pos["side"] != "long":
                return pos, None
            price = session_lows[(symbol, at // UTC_DAY_S * UTC_DAY_S)]
            stop = B.exit_price(pos, {"price": price}, pol)
            return (dict(pos, sl_price=stop), price) if stop > pos["sl_price"] else (pos, None)

        def mark(at, symbol, price, *, stop_at=None):
            quote_at(at, symbol, price, price)
            for pos in positions(symbol):
                pos, rolling_price = rolling_stop(pos, symbol, at if stop_at is None else stop_at)
                step(pos, at, rolling_price)

        def completed(at, bars):
            for bar in bars:
                for pos in positions(bar.symbol):
                    pos, rolling_price = rolling_stop(pos, bar.symbol, bar.start)
                    trigger = intrabar_price(pos, bar, pol, ambiguous_ids=ambiguous_ids,
                                             rolling=rolling_price is not None)
                    if trigger is not None:
                        # The model knows the range now. Use its triggering price
                        # for the rail while accruing funding at the observed close.
                        quote_at(at, bar.symbol, trigger, bar.close)
                        step(pos, at, rolling_price)
                # A closing minute belongs to its opening UTC session, including at midnight.
                mark(at, bar.symbol, bar.close, stop_at=bar.start)
            if execution is not None:
                if at not in signal_closes:
                    return {}
                bars = tuple(sorted(signal_closes[at], key=lambda bar: bar.symbol))
            return on_bar(at, bars, open_positions())

        def open_positions():
            # What the strategy may read at its entry check: fills from the previous boundary and rail exits in the bar just completed.
            out = {}
            for pos in ledger.execute(_OPEN_POSITIONS_SQL + " ORDER BY entry_at, pos_id").fetchall():
                out.setdefault(pos["instrument"].split(":", 1)[1], []).append({key: pos[key] for key in POSITION_FIELDS})
            return out

        def sample(at):
            if execution is not None and at not in signal_boundaries:
                return
            cash = ledger.execute("SELECT cash FROM bk_books WHERE book_id=?", (BOOK,)).fetchone()[0]
            open_positions = ledger.execute(_OPEN_POSITIONS_SQL + " ORDER BY rowid").fetchall()
            equity = cash
            for pos in open_positions:
                # The last observed price can mark equity even when a new fill would be stale.
                quote = B.quote(feed, "perps", pos["instrument"], at, {"quote_max_age_s": float("inf")})
                equity += B.live(pos, quote, pol)["value"]
            curve.append({"at": at, "equity": equity, "open": len(open_positions)})

        def fill(at, symbol, price, order):
            if order == "close":
                for pos in positions(symbol):
                    B.manual_exit(ledger, feed, pos["pos_id"], BOOK, "replay", at, pol)
            elif isinstance(order, dict) and order.keys() == REQUIRED:
                opened = B.place(ledger, feed, BOOK, "perps", {
                    **order, "coin": symbol, "strategy": STRATEGY, "thesis": "Workspace strategy",
                    "disproof": "Workspace strategy", "exit_plan": "Workspace strategy",
                }, at, pol)
                if session_lows is not None and opened["state"] == "filled" and order["side"] == "long":
                    pos = ledger.execute("SELECT * FROM bk_positions WHERE pos_id=?", (opened["pos_id"],)).fetchone()
                    pos, rolling_price = rolling_stop(pos, symbol, at)
                    if rolling_price is not None and price <= rolling_price:
                        step(pos, at, rolling_price)
            else:
                raise ValueError("order must be close or contain exactly the entry fields")

        replay(bars if execution is None else execution, completed, fill, observe_open=mark, on_boundary=sample)
        trades = [dict(row) for row in ledger.execute(
            "SELECT pos_id,instrument,side,entry_at,entry_price,entry_fee,exit_at,exit_price,"
            "exit_fee,exit_reason,margin,qty,funding_paid,realized,proof_json FROM bk_positions "
            "WHERE status='closed' ORDER BY exit_at,rowid"
        )]
        for trade in trades:
            pos_id = trade.pop('pos_id')
            trade['ambiguous_rail_bar'] = pos_id in ambiguous_ids
            if pos_id in rolling_exits:
                trade["rolling_stop_price"] = rolling_exits[pos_id]
            trade['entry_order_type'] = 'market'
            mid = json.loads(trade.pop("proof_json"))["mid"]
            entry_cost = abs(mid - trade["entry_price"]) * trade["qty"]
            # Reuse the paper engine inverse to recover the reference mark for a normal exit.
            exit_factor = B.exit_price({"side": trade["side"], "lane": "perps"}, {"price": 1}, pol)
            exit_cost = (abs(trade["exit_price"] / exit_factor - trade["exit_price"]) * trade["qty"]
                         if trade["exit_reason"] != "liquidated" else 0)
            trade['entry_slippage_cost'] = entry_cost
            trade["slippage_cost"] = entry_cost + exit_cost
        refusals = ledger.execute("SELECT count(*) FROM bk_events WHERE kind='refused'").fetchone()[0]
        # Why entries were refused, so a strategy author can fix its orders (e.g. order_fields: sl_pct/tp_pct out of range).
        refusal_reasons = dict(ledger.execute(
            "SELECT coalesce(json_extract(detail_json,'$.reason'),'unknown'), count(*) FROM bk_events "
            "WHERE kind='refused' GROUP BY 1 ORDER BY 2 DESC").fetchall())
        return {"trades": trades, "equity_curve": curve, "refusals": refusals, "refusal_reasons": refusal_reasons,
                "price_model": "bar_open_close", "starting_cash": pol["start_cash"]}


def intrabar_price(pos, bar, pol, *, ambiguous_ids=None, rolling=False):
    """Choose the first modeled observation that can trigger the paper engine."""
    long = pos["side"] == "long"
    adverse, favorable = (bar.low, bar.high) if long else (bar.high, bar.low)
    adverse_px = B.exit_price(pos, {"price": adverse}, pol)
    favorable_px = B.exit_price(pos, {"price": favorable}, pol)
    mult = B.exit_price(pos, {"price": 1}, pol)
    stop, liquidation = pos["sl_price"], pos["liq_price"]
    stop_touched = adverse_px <= stop if long else adverse_px >= stop
    target_touched = favorable_px >= pos['tp_price'] if long else favorable_px <= pos['tp_price']
    if ambiguous_ids is not None and stop_touched and target_touched:
        ambiguous_ids.add(pos['pos_id'])
    liquidation_touched = adverse_px <= liquidation if long else adverse_px >= liquidation
    entry = pos["entry_price"]
    stop_first = liquidation < stop and (rolling or stop < entry) if long else entry < stop < liquidation
    if stop_touched and (stop_first or not liquidation_touched):
        return nextafter(stop / mult, -inf if long else inf)
    if liquidation_touched:
        return adverse
    if target_touched:
        return nextafter(pos["tp_price"] / mult, inf if long else -inf)
    return None
