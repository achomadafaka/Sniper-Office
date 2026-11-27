"""Read predicates and projections for ledger void markers, including legacy ledgers."""

VOID_COLUMNS = (('voided_at', 'REAL'), ('void_reason', 'TEXT'), ('voided_by', 'TEXT'))


def order_columns(conn):
    return {row[1] for row in conn.execute('PRAGMA table_info(orders)')}


def active_orders(conn, alias='o'):
    """Predicate for orders that contribute to book totals."""
    if 'voided_at' in order_columns(conn):
        return (alias + '.' if alias else '') + 'voided_at IS NULL'
    return '1'


def void_fields(conn, alias=''):
    """Projection with the same fields when an archive predates voiding."""
    columns = order_columns(conn)
    prefix = alias + '.' if alias else ''
    return ','.join(prefix + name if name in columns else 'NULL AS ' + name for name, _ in VOID_COLUMNS)
