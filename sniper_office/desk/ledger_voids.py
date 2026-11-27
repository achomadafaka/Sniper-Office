"""Audit markers for closed Office paper ledger orders."""

from ..ledger_voids import VOID_COLUMNS, order_columns
from ..markets.common import txn


def _add_columns(conn, columns):
    for name, affinity in VOID_COLUMNS:
        if name not in columns:
            conn.execute(f'ALTER TABLE orders ADD COLUMN {name} {affinity}')


def ensure_schema(conn):
    columns = order_columns(conn)
    if not all(name in columns for name, _ in VOID_COLUMNS):
        with txn(conn):
            _add_columns(conn, order_columns(conn))


def void_closed_order(conn, *, book, order, reason, operator, now):
    """Atomically mark one explicitly scoped close, retaining its original execution evidence."""
    reason = reason.strip()
    if not book.strip() or not order.strip() or not reason or len(reason) > 500 or not operator.strip():
        raise ValueError('book, order, operator and a nonempty reason of at most 500 characters are required')
    with txn(conn):
        row = conn.execute('SELECT state FROM orders WHERE book_id=? AND order_id=?', (book, order)).fetchone()
        if row is None:
            raise ValueError('order_not_in_specified_book')
        if row[0] != 'closed':
            raise ValueError('order_not_closed')
        _add_columns(conn, order_columns(conn))
        at, message, who = conn.execute(
            'SELECT voided_at,void_reason,voided_by FROM orders WHERE order_id=? AND book_id=?', (order, book),
        ).fetchone()
        if at is not None:
            return dict(state='already_voided', book_id=book, order_id=order, voided_at=at, void_reason=message, voided_by=who)
        conn.execute('UPDATE orders SET voided_at=?,void_reason=?,voided_by=? WHERE order_id=? AND book_id=?',
                     (now, reason, operator, order, book))
    return dict(state='voided', book_id=book, order_id=order, voided_at=now, void_reason=reason, voided_by=operator)
