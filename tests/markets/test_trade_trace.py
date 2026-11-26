import json
import sqlite3

from sniper_office import views


def test_order_source_attaches_entry_plan_and_exact_trigger(tmp_path):
    office, desk, j7 = [tmp_path / (name + '.db') for name in ('office', 'desk', 'j7')]
    with sqlite3.connect(office) as conn:
        conn.execute('CREATE TABLE desk_paper_requests(request_id,order_id,kind,epoch_id,at,ticket_id,network_id,mint,pool,reason,detail_json)')
        plan = json.dumps(dict(plan=dict(thesis='test momentum', disproof='reserve < 400', exit_plan='exit at target'),
                               rails=dict(sl_pct=12, tp_pct=25)))
        conn.executemany('INSERT INTO desk_paper_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)', [
            ('one', None, 'order', 'epoch', 100, 'ticket', 'solana', 'AAA', 'pool', 'source reason', plan),
            ('two', None, 'order', 'epoch', 101, 'j7:signal', 'base', 'BBB', None, 'copy reason', 'bad json'),
            ('three', 'legacy-id', 'order', 'epoch', 102, 'j7:signal', 'base', 'BBB', None, 'later reason', '{}'),
        ])
    with sqlite3.connect(desk) as conn:
        conn.execute('CREATE TABLE desk_tickets(id INTEGER PRIMARY KEY,ticket_id,network_id,mint,pool,stage,verdict,inputs_json)')
        sheet = dict(evidence=dict(market=dict(reserves=dict(base=910, quote=528), pair_age_s=90),
            checks=dict(liquidity=dict(quote_sol=528), flow=dict(buys_m5=19, sells_m5=10),
                        token_safety=dict(supply_atomic='1000000', decimals=3))))
        conn.execute("INSERT INTO desk_tickets VALUES(1,'ticket','solana','AAA','pool','hard_filter','PASS',?)", (json.dumps(sheet),))
    with sqlite3.connect(j7) as conn:
        conn.execute('CREATE TABLE j7_signals(ticket_id,chain,token,signal_id,handle,side,usd)')
        conn.execute("INSERT INTO j7_signals VALUES('j7:signal','base','BBB','signal','paperfish','buy',325)")
    rows = [
        dict(order_id='one', epoch_id='epoch', book_id='epoch', requested_at=100, network_id='solana', mint='AAA', pool='pool', state='closed', exit_reason='tp', exit_fill_kind='priced_at_trigger_fetch'),
        dict(order_id='two', epoch_id='epoch', book_id='epoch', requested_at=101, network_id='base', mint='BBB', pool='copy-pool', state='open'),
        dict(order_id='legacy-id', epoch_id='epoch', book_id='epoch', requested_at=102, network_id='base', mint='BBB', pool='copy-pool', state='open'),
        dict(order_id='one', epoch_id='different', book_id='different', requested_at=100, network_id='solana', mint='AAA', pool='pool', state='open'),
        dict(order_id='unlinked', epoch_id='epoch', book_id='epoch', requested_at=101, network_id='base', mint='BBB', pool=None, state='open'),
    ]
    with sqlite3.connect(tmp_path / 'ledger.db') as conn:
        conn.execute('CREATE TABLE test_orders(row_json)')
        conn.executemany('INSERT INTO test_orders VALUES(?)', [(json.dumps(row),) for row in rows])
    fields = ','.join(f"json_extract(row_json,'$.{key}') AS {key}" for key in set().union(*rows))
    query = {'orders': dict(db='ledger', sql='SELECT ' + fields + ' FROM test_orders ORDER BY rowid'),
             'tickets': dict(db='sibling', file='desk.db', sql='SELECT ticket_id FROM desk_tickets')}
    result = views.sources(query, str(office), None, [str(tmp_path / 'ledger.db')], {'j7': str(j7)})['orders']['rows']
    first, copy, legacy, wrong_epoch, fallback = result
    assert first['trace'] == dict(url='https://fomo.family/tokens/solana/AAA', reason='source reason',
        thesis='test momentum', disproof='reserve < 400', exit_plan='exit at target', sl_pct=12, tp_pct=25,
        trigger=dict(kind='ticket', ticket_id='ticket', reserve_sol=528, share_pct=91, buys=19, sells=10, age_s=90))
    assert first['exit_reason'] == 'tp' and first['exit_fill_kind'] == 'priced_at_trigger_fetch'
    assert copy['trace']['url'] == 'https://fomo.family/tokens/base/BBB'
    assert copy['trace']['trigger'] == dict(kind='j7', ticket_id='j7:signal', signal_id='signal',
                                            handle='paperfish', side='buy', usd=325)
    assert copy['trace']['reason'] == 'copy reason' and copy['trace']['thesis'] is None
    assert legacy['trace']['reason'] == 'later reason'
    assert wrong_epoch['trace']['reason'] is None and wrong_epoch['trace']['trigger'] is None
    assert fallback['trace']['reason'] == 'copy reason'
