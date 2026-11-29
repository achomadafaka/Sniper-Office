"""Investor Omo's paper book and host tools."""

from sys import float_info

from .feed import finite


def pricing_state(ledger_conn, order_id, now, *, max_age_s=300.):
    """Read pricing coverage from the order's own marks at the given clock."""
    if not finite(now) or not finite(max_age_s) or max_age_s < 0:
        raise ValueError('pricing_clock_invalid')
    latest = ledger_conn.execute('''SELECT at,price_usd FROM marks WHERE order_id=? AND at<=?
                                 ORDER BY at DESC,id DESC LIMIT 1''', (order_id, now)).fetchone()
    if latest is None:
        return 'unpriced'
    at, price = latest
    if finite(price) and price > 0:
        return 'priced' if now - at <= max_age_s else 'stale_price'
    previous = ledger_conn.execute('''SELECT 1 FROM marks
        WHERE order_id=? AND at<=? AND price_usd>0 AND price_usd<=? LIMIT 1''',
                                   (order_id, now, float_info.max)).fetchone()
    return 'stale_price' if previous else 'unpriced'
