"""The floor's capped orders query keeps open orders ahead of history."""
def test_the_floor_orders_query_keeps_open_orders_ahead_of_capped_history(tmp_path):
    import json, sqlite3
    from pathlib import Path
    from sniper_office.desk import filler as FL
    q = json.loads((Path(__file__).resolve().parents[1] / 'floor/sources.json').read_text())['queries']['orders']
    led = tmp_path / 'l.db'
    c = FL.open_ledger(led)
    c.execute("INSERT INTO orders(order_id,book_id,epoch_id,mint,state,requested_at) VALUES('old_open','b','e','m0','open',1)")
    for i in range(q['limit'] + 5):
        c.execute("INSERT INTO orders(order_id,book_id,epoch_id,mint,state,requested_at) VALUES(?,?,?,?,?,?)", ('c%d' % i, 'b', 'e', 'm%d' % (i + 1), 'closed', 10 + i))
    c.commit()
    sql = q['sql'][0] if isinstance(q['sql'], list) else q['sql']
    rows = c.execute(sql + ' LIMIT ?', (q['limit'],)).fetchall()
    assert rows[0][0] == 'old_open' and len(rows) == q['limit'] and rows[1][0] == 'c%d' % (q['limit'] + 4)
