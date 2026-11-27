"""Bounded, read-only receipts from the current Omo paper ledger."""

from contextlib import closing
from pathlib import Path
import sqlite3
import time

from ..ledger_voids import active_orders, void_fields

BOOK = 'omo-1'
FIELDS = ('order_id,book_id,network_id,mint,pool,state,requested_at,filled_at,closed_at,'
          'spend_usd,exit_usd,costs_usd,entry_price_usd,qty,exit_reason,exit_fill_kind')
SECTIONS = (
    ('orders', '', 'requested_at'),
    ('positions', " AND state='open'", 'filled_at'),
    ('closes', " AND state='closed'", 'closed_at'),
)


def unknown(now, reason):
    return dict(state='unknown', reason=reason, book_id=BOOK, as_of=now, coverage=None,
                orders=[], positions=[], closes=[], truncated=dict.fromkeys((s[0] for s in SECTIONS), False))


def read(path, now, limit=20):
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError('omo_book_limit')
    if not path:
        return unknown(now, 'ledger_not_configured')
    try:
        uri = Path(path).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            deadline = time.monotonic() + 2
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            conn.execute('BEGIN')
            active = active_orders(conn, alias='')
            fields = void_fields(conn, alias='')
            counts = conn.execute(
                "SELECT min(requested_at),max(requested_at),count(*),"
                "count(CASE WHEN state='open' THEN 1 END),count(CASE WHEN state='closed' THEN 1 END) "
                f"FROM orders WHERE book_id=? AND {active}", (BOOK,),
            ).fetchone()
            items, truncated = {}, {}
            for name, condition, order in SECTIONS:
                rows = conn.execute(
                    f'SELECT {FIELDS},{fields} FROM orders WHERE book_id=?{condition} '
                    f'AND {active if name != "orders" else "1"} '
                    f'ORDER BY {order} DESC, order_id DESC LIMIT ?', (BOOK, limit + 1),
                ).fetchall()
                items[name] = [receipt(row) for row in rows[:limit]]
                truncated[name] = len(rows) > limit
    except (OSError, sqlite3.Error):
        return unknown(now, 'ledger_unavailable')
    names = ('first_order_at', 'last_order_at', 'orders_n', 'open_n', 'closed_n')
    return dict(state='known', book_id=BOOK, as_of=now, coverage=dict(zip(names, counts)),
                **items, truncated=truncated)


def receipt(row):
    doc = dict(row)
    doc['net_usd'] = (doc['exit_usd'] - doc['spend_usd'] - (doc['costs_usd'] or 0)
                      if doc['state'] == 'closed' and doc['voided_at'] is None and doc['exit_usd'] is not None
                      and doc['spend_usd'] is not None else None)
    if doc['voided_at'] is not None:
        doc['state'] = 'voided'
    return doc
