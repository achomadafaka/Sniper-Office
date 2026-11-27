from contextlib import closing
import json
import sqlite3
import subprocess
import sys

from sniper_office import views
from sniper_office.desk import filler, position_series, proof, ticks
from test_desk_plugin import NOW, call, seat


def test_voided_order_leaves_book_totals_but_keeps_original_history(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.db'
    cfg = dict(ledger_db=str(path), ledger_epoch='scalp-1')
    with closing(filler.open_ledger(path)) as conn:
        conn.execute("INSERT INTO capital_flows(book_id,at,kind,usd,note) VALUES('scalp-1',0,'initial',1000,'fixture')")
        for order, proceeds in (('keep', 8), ('void', 15)):
            conn.execute("""INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,requested_at,
                            filled_at,closed_at,spend_usd,exit_usd,costs_usd,exit_reason,entry_price_usd,qty)
                            VALUES (?,'scalp-1','ep','solana','mint','pool','closed',?,?,?,?,?,1,'stop',1,10)""",
                         (order, NOW-22, NOW-20, NOW-10, 10, proceeds))
            conn.executemany('INSERT INTO cashflows(order_id,kind,at,usd) VALUES (?,?,?,?)',
                             [(order, 'entry', NOW-20, -11), (order, 'exit', NOW-10, proceeds)])
        conn.execute("UPDATE orders SET voided_at=?,void_reason='operator decision',voided_by='tester' WHERE order_id='void'", (NOW-2,))
        assert filler.book_cash(conn, 'scalp-1') == 997
        live = ticks.book_live(conn, None, 'scalp-1', NOW)['book']
        assert live['equity_usd'] == 997 and live['realized_usd'] == -3
        assert conn.execute("SELECT state FROM orders WHERE order_id='void'").fetchone()[0] == 'closed'
        assert conn.execute('SELECT count(*) FROM cashflows').fetchone()[0] == 4
        receipt = proof._receipt([conn], 'orders', proof.FILL_KEYS, 'order_id', 'void')
        assert (receipt['order_state'], receipt['void_reason'], receipt['exit_usd']) == ('voided', 'operator decision', 15)
    tools = seat(tmp_path, monkeypatch, role='head', cfg=cfg)
    _, book = call(tools, 'book_view')
    assert book['equity']['usd'] == 997 and book['pnl']['realized_usd'] == book['daily_realized_usd'] == -3
    _, results = call(tools, 'results_view')
    assert results['current_closed_n'] == 1 and [row['order_id'] for row in results['items']] == ['keep']
    [summary] = views.book([path], now=NOW)['books']
    assert (summary['closed'], summary['wins'], summary['net_usd']) == (1, 0, -3)
    part = position_series.coin([path], 'void', now=NOW)
    assert part['voided_at'] == NOW-2 and part['void_reason'] == 'operator decision'
    assert part['status'] == 'voided' and len(part['fills']) == 2


def test_void_cli_migrates_a_legacy_ledger_and_preserves_first_audit(tmp_path):
    path = tmp_path / 'ledger.db'
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute('CREATE TABLE orders(order_id TEXT PRIMARY KEY, book_id TEXT NOT NULL, state TEXT NOT NULL)')
        conn.executemany('INSERT INTO orders VALUES (?,?,?)', [('done','scalp-1','closed'),
                         ('open','scalp-1','open'), ('other','other-book','closed')])

    def run(order, *, book='scalp-1', reason='operator decision'):
        return subprocess.run([sys.executable, '-m', 'sniper_office.desk.ledger_admin', 'void',
                               '--ledger', str(path), '--book', book, '--order', order, '--reason', reason],
                              capture_output=True, text=True, timeout=10)

    assert run('open').returncode != 0
    assert run('other').returncode != 0
    result = run('done')
    assert result.returncode == 0, result.stderr
    first = json.loads(result.stdout)
    assert first['state'] == 'voided' and first['voided_by']
    second = json.loads(run('done', reason='different').stdout)
    assert second == dict(first, state='already_voided')
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute('SELECT order_id, state, void_reason FROM orders ORDER BY order_id').fetchall()
    assert rows == [('done','closed','operator decision'),('open','open',None),('other','closed',None)]
