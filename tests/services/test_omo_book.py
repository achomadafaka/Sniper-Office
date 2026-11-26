from contextlib import closing
import sqlite3

from sniper_office.desk.filler import SCHEMA
from sniper_office.services import omo_book


def test_known_empty_missing_and_exact_scope(tmp_path):
    path = tmp_path / 'ledger.db'
    assert omo_book.read(path, 100)['state'] == 'unknown'
    assert not path.exists()
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        empty = omo_book.read(path, 100)
        assert empty['state'] == 'known'
        assert empty['coverage']['orders_n'] == 0
        for order_id, book, state, requested in (
            ('foreign', 'other', 'closed', 90),
            ('current', 'omo-1', 'open', 80),
            ('old', 'omo-1', 'closed', 60),
        ):
            db.execute("INSERT INTO orders(order_id,book_id,epoch_id,mint,state,requested_at,"
                       "filled_at,closed_at,spend_usd,exit_usd,costs_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (order_id, book, 'shared-epoch', 'mint', state, requested, requested + 1,
                        requested + 10 if state == 'closed' else None, 10, 12, .5))
        db.commit()

    doc = omo_book.read(path, 100, limit=1)
    assert doc['coverage'] == dict(first_order_at=60, last_order_at=80, orders_n=2, open_n=1, closed_n=1)
    assert [r['order_id'] for r in doc['orders']] == ['current']
    assert [r['order_id'] for r in doc['positions']] == ['current']
    assert [r['order_id'] for r in doc['closes']] == ['old']
    assert doc['closes'][0]['net_usd'] == 1.5
    assert doc['truncated'] == dict(orders=True, positions=False, closes=False)
