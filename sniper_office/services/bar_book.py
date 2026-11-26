"""Adapt historical perpetual candle observations to the Office paper ledger."""

from contextlib import closing

from sniper_office.backtest import replay
from sniper_office.markets import books as B, common as C

BOOK = "replay"
STRATEGY = "workspace-replay"
REQUIRED = {"side", "margin_usd", "leverage", "sl_pct", "tp_pct"}


def run(bars, on_bar, *, terms, policy=None):
    """Replay orders on a private ledger, with point-in-time funding and leverage.

    Marks and automatic exits use the candle open and close. The unknown
    intrabar path cannot establish when a stop or liquidation was touched.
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
        positions_sql = "SELECT * FROM bk_positions WHERE status='open'"

        def mark(at, symbol, price):
            funding, max_leverage = terms(symbol, at)
            feed.execute("DELETE FROM mk_perp_ticks WHERE venue='hyperliquid' AND coin=?",
                         (symbol,))
            feed.execute(
                "INSERT INTO mk_perp_ticks(venue,coin,mark,mid,funding,funding_h,"
                "max_leverage,source,fetched_at) VALUES ('hyperliquid',?,?,?, ?,1,?,'replay',?)",
                (symbol, price, price, funding, max_leverage, at),
            )
            for pos in ledger.execute(positions_sql + " AND instrument=?",
                                      ("hyperliquid:" + symbol,)).fetchall():
                with C.txn(ledger):
                    B.step(ledger, feed, pos, at, pol)

        def completed(at, bars):
            for bar in bars:
                mark(at, bar.symbol, bar.close)
            cash = ledger.execute("SELECT cash FROM bk_books WHERE book_id=?", (BOOK,)).fetchone()[0]
            open_positions = ledger.execute(positions_sql).fetchall()
            equity = cash
            for pos in open_positions:
                # The last observed price can mark equity even when a new fill would be stale.
                quote = B.quote(feed, "perps", pos["instrument"], at, {"quote_max_age_s": float("inf")})
                equity += B.live(pos, quote, pol)["value"]
            curve.append({"at": at, "equity": equity, "open": len(open_positions)})
            return on_bar(at, bars)

        def fill(at, symbol, price, order):
            if order == "close":
                positions = ledger.execute(positions_sql + " AND instrument=?",
                                           ("hyperliquid:" + symbol,)).fetchall()
                for pos in positions:
                    B.manual_exit(ledger, feed, pos["pos_id"], BOOK, "replay", at, pol)
            elif isinstance(order, dict) and order.keys() == REQUIRED:
                B.place(ledger, feed, BOOK, "perps", {
                    **order, "coin": symbol, "strategy": STRATEGY, "thesis": "Workspace strategy",
                    "disproof": "Workspace strategy", "exit_plan": "Workspace strategy",
                }, at, pol)
            else:
                raise ValueError("order must be close or contain exactly the entry fields")

        replay(bars, completed, fill, observe_open=mark)
        trades = [dict(row) for row in ledger.execute(
            "SELECT instrument,side,entry_at,entry_price,entry_fee,exit_at,exit_price,"
            "exit_fee,exit_reason,margin,qty,funding_paid,realized FROM bk_positions "
            "WHERE status='closed' ORDER BY exit_at,rowid"
        )]
        refusals = ledger.execute("SELECT count(*) FROM bk_events WHERE kind='refused'").fetchone()[0]
        return {"trades": trades, "equity_curve": curve, "refusals": refusals,
                "price_model": "bar_open_close", "starting_cash": pol["start_cash"]}
