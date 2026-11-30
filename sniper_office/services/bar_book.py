"""Adapt historical perpetual candle observations to the Office paper ledger."""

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


def run(bars, on_bar, *, terms, policy=None):
    """Replay orders on a private ledger, with point-in-time funding and leverage.

    Opening observations handle gaps. At completion, the known range can
    trigger a rail, using the adverse rail first when the order is ambiguous.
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

        def step(pos, at):
            with C.txn(ledger):
                B.step(ledger, feed, pos, at, pol)

        def mark(at, symbol, price):
            quote_at(at, symbol, price, price)
            for pos in positions(symbol):
                step(pos, at)

        def completed(at, bars):
            for bar in bars:
                for pos in positions(bar.symbol):
                    if (trigger := intrabar_price(pos, bar, pol, ambiguous_ids=ambiguous_ids)) is not None:
                        # The model knows the range now. Use its triggering price
                        # for the rail while accruing funding at the observed close.
                        quote_at(at, bar.symbol, trigger, bar.close)
                        step(pos, at)
                mark(at, bar.symbol, bar.close)
            return on_bar(at, bars, open_positions())

        def open_positions():
            # What the strategy may read at its entry check: fills from the previous boundary and rail exits in the bar just completed.
            out = {}
            for pos in ledger.execute(_OPEN_POSITIONS_SQL + " ORDER BY entry_at, pos_id").fetchall():
                out.setdefault(pos["instrument"].split(":", 1)[1], []).append({key: pos[key] for key in POSITION_FIELDS})
            return out

        def sample(at):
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
                B.place(ledger, feed, BOOK, "perps", {
                    **order, "coin": symbol, "strategy": STRATEGY, "thesis": "Workspace strategy",
                    "disproof": "Workspace strategy", "exit_plan": "Workspace strategy",
                }, at, pol)
            else:
                raise ValueError("order must be close or contain exactly the entry fields")

        replay(bars, completed, fill, observe_open=mark, on_boundary=sample)
        trades = [dict(row) for row in ledger.execute(
            "SELECT pos_id,instrument,side,entry_at,entry_price,entry_fee,exit_at,exit_price,"
            "exit_fee,exit_reason,margin,qty,funding_paid,realized,proof_json FROM bk_positions "
            "WHERE status='closed' ORDER BY exit_at,rowid"
        )]
        for trade in trades:
            trade['ambiguous_rail_bar'] = trade.pop('pos_id') in ambiguous_ids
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


def intrabar_price(pos, bar, pol, *, ambiguous_ids=None):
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
    stop_first = liquidation < stop < entry if long else entry < stop < liquidation
    if stop_touched and (stop_first or not liquidation_touched):
        return nextafter(stop / mult, -inf if long else inf)
    if liquidation_touched:
        return adverse
    if target_touched:
        return nextafter(pos["tp_price"] / mult, inf if long else -inf)
    return None
