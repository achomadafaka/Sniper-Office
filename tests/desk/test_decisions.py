from contextlib import closing
import json
import sqlite3

from sniper_office.desk import decisions as DC, filler, j7 as J, paper, seals
from test_omo_proof import request


def office_with(path, *reqs):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(paper.SCHEMA)
        for r in reqs:
            conn.execute('INSERT INTO desk_paper_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                         (r['request_id'], r['kind'], r['epoch_id'], r['actor_id'], 1, r['at'], r['ticket_id'], r['network_id'], r['mint'], r['pool'], None, r['reason'], r['detail_json']))


def test_decisions_join_sealed_refusals_requests_and_fills_by_ticket_and_signal(tmp_path):
    store, office, ledger, j7 = [str(tmp_path / (n + '.db')) for n in ('seals', 'office', 'ledger', 'j7')]
    seals.persist(store, dict(request('r1', at=150), ticket_id='office:feed:a'), [dict(id='liquidity_floor', **{'pass': False})], {}, verdict='refused', outcome_reason='omo_gate:liquidity_floor')
    office_with(office, dict(request('r2', at=160, mint='abc'), ticket_id='j7:abc'), dict(request('r3', at=170, mint='xyz'), ticket_id='office:feed:b'))
    with closing(filler.open_ledger(ledger)) as conn, conn:
        conn.execute("INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,requested_at,filled_at,spend_usd) VALUES('r2','omo-1','omo-1','solana','abc','pool','open',160,161,25)")
        conn.execute("INSERT INTO request_outcomes VALUES('r3','order','censored','impact_too_high',171)")
    with closing(sqlite3.connect(j7)) as conn, conn:
        conn.executescript(J.SCHEMA)
        conn.execute("INSERT INTO j7_signals(signal_id,kind,trader_id,handle,chain,network_id,token,symbol,side,usd,trade_at,recv_at,ticket_id) VALUES('s1','trade','u1','bigwarzeth','solana','solana','abc','ABC','buy',900,155,156,'j7:abc')")
        conn.execute("INSERT INTO j7_signals(signal_id,kind,trader_id,handle,chain,network_id,token,symbol,side,usd,trade_at,recv_at,ticket_id) VALUES('s2','trade','u2','koy','solana','solana','def','DEF','buy',50,157,158,'j7:def')")
    doc = DC.page(office_db=office, ledgers=[ledger], seals_path=store, j7_db=j7, now=200, roles={'scout': 'scout'})
    by = {d['ticket_id']: d for d in doc['decisions']['rows']}
    assert by['office:feed:a'] == dict(ticket_id='office:feed:a', at=150., decision='refused', reason='omo_gate:liquidity_floor', order_state=None, sealed=True, seat='scout')
    assert by['j7:abc']['decision'] == 'ordered' and by['j7:abc']['order_state'] == 'open' and by['j7:abc']['sealed'] is False
    assert by['office:feed:b']['decision'] == 'ordered' and by['office:feed:b']['order_state'] == 'censored' and by['office:feed:b']['reason'] == 'impact_too_high'
    copy = {r['signal_id']: r for r in doc['copy']['rows']}
    assert copy['s1']['decision'] == 'ordered' and copy['s1']['handle'] == 'bigwarzeth' and copy['s1']['usd'] == 900
    assert copy['s2']['decision'] is None
    assert 'nonce' not in json.dumps(doc) and 'preimage' not in json.dumps(doc)
    assert doc['decisions']['state'] == doc['copy']['state'] == 'known' and doc['decisions']['limited'] is False


def test_each_missing_source_is_unknown_not_an_error(tmp_path):
    doc = DC.page(office_db=str(tmp_path / 'none.db'), ledgers=[], seals_path=str(tmp_path / 'no-seals.db'), j7_db=str(tmp_path / 'no-j7.db'), now=1)
    assert doc['copy']['state'] == 'unknown' and doc['decisions']['state'] in ('unknown', 'partial')
    assert doc['decisions']['sources']['seals'] in ('absent', 'unknown') and doc['decisions']['sources']['requests'] == 'unknown'


def test_the_floor_route_reads_decisions_without_a_store(tmp_path):
    from floor import routes
    cfg = dict(office_db=str(tmp_path / 'office.db'), ledgers=[str(tmp_path / 'ledger.db')], host='127.0.0.1')
    gets, _ = routes.routes(cfg, routes.databases(cfg))
    doc = gets['/api/office/decisions']({}, 5)
    assert doc['as_of'] == 5 and doc['copy']['state'] == 'unknown' and doc['decisions']['sources']['requests'] == 'unknown'
    assert doc['tickets']['state'] == doc['stories']['state'] == 'unknown'


def test_scanner_tickets_carry_the_rail_numbers_link_and_decision_and_j7_rows_their_tier(tmp_path):
    from sniper_office.desk import feed as F
    desk, j7, office = str(tmp_path / 'desk.db'), str(tmp_path / 'j7.db'), str(tmp_path / 'office.db')
    office_with(office, dict(request('r9', at=160, mint='MINTA'), ticket_id='office:feed:t1'))
    ev = dict(evidence=dict(checks=dict(holders=dict(top10_pct=40., top10_incl_pool_pct=95., holder_count=320, fetched_at=150.)), market=dict(liquidity_usd=42000., fetched_at=151.)))
    with closing(sqlite3.connect(desk)) as conn, conn:
        conn.executescript(F.SCHEMA)
        conn.execute("INSERT INTO desk_tickets(ticket_id,network_id,mint,pool,stage,verdict,reason,ts,inputs_json) VALUES('office:feed:t1','solana','MINTA','POOLA','hard_filter','PASS','ok','2026-11-26T14:00:00+00:00',?)", (json.dumps(ev),))
    with closing(sqlite3.connect(j7)) as conn, conn:
        conn.executescript(J.SCHEMA)
        conn.execute("INSERT INTO j7_signals(signal_id,kind,trader_id,handle,chain,network_id,token,symbol,side,usd,trade_at,recv_at,ticket_id) VALUES('s1','trade','u1','big','solana','solana','abc','ABC','buy',900,155,156,'j7:abc')")
        conn.execute("INSERT INTO desk_tickets(ticket_id,network_id,mint,pool,stage,verdict,reason,ts,inputs_json) VALUES('j7:abc','solana','abc',NULL,'hard_filter','PASS','j7_signal','x',?)", (json.dumps(dict(evidence=dict(trader=dict(tier='armed')))),))
    doc = DC.page(office_db=office, ledgers=[], seals_path=str(tmp_path / 'none.db'), j7_db=j7, desk_db=desk, now=200)
    t = doc['tickets']['rows'][0]
    assert t == dict(ticket_id='office:feed:t1', network_id='solana', mint='MINTA', pool='POOLA', verdict='PASS', reason='ok', at=1795701600.0,
                     liquidity_usd=42000., pool_share_pct=55., holder_count=320, holder_count_at=150., link='https://dexscreener.com/solana/POOLA',
                     decision='ordered', decision_reason=None, order_state=None)
    assert doc['copy']['rows'][0]['tier'] == 'armed'


def test_the_route_answers_a_position_receipt_or_says_unknown(tmp_path):
    from floor import routes
    cfg = dict(office_db=str(tmp_path / 'office.db'), ledgers=[], host='127.0.0.1')
    gets, _ = routes.routes(cfg, routes.databases(cfg))
    assert gets['/api/office/decisions']({'pos_id': ['abc']}, 5) == dict(state='unknown', reason='markets_ledger_missing')


def test_decision_record_joins_long_scanner_skip_ticket(tmp_path, monkeypatch):
    from test_desk_plugin import call, seat

    t = seat(tmp_path, monkeypatch, role='omo')
    pool = '0xf17fd8021b88e68b5857be760531630cca9eddec27e447144f291ed3ac7cbead'
    ticket = f'office:gecko:sui:{pool}:1795706879'
    path = tmp_path / 'desk.db'
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(J.SCHEMA)
        conn.execute("""INSERT INTO desk_tickets(ticket_id,network_id,mint,pool,stage,verdict,reason,ts,inputs_json)
                        VALUES(?,'sui','mint',?,'hard_filter','SKIP','rug_rail:liquidity_usd',
                               '2026-11-26T15:27:59+00:00','{}')""", (ticket, pool))
    _, doc = call(t, 'decision_record', decision='skip', reason='thin pool', ticket_id=ticket)
    assert doc['state'] == 'recorded'
    _, limited = call(t, 'decision_record', decision='skip', reason='test', signal_id='s' * 81)
    assert limited['reason'] == 'ticket_or_signal_required'
    page = DC.page(office_db=t.db_path, ledgers=[], seals_path=str(tmp_path / 'none.db'),
                   j7_db=None, desk_db=str(path), now=1795707000, roles={t.actor: 'omo'})
    [row] = page['tickets']['rows']
    assert (row['ticket_id'], row['verdict'], row['decision'], row['decision_reason']) == (
        ticket, 'SKIP', 'skipped', 'thin pool',
    )


def test_a_recorded_skip_shows_beside_its_ticket_and_signal_but_never_over_an_order(tmp_path, monkeypatch):
    # omo wrote its copy/skip choices only in its notebook, so the floor said "No omo decision recorded".
    import sys
    sys.path.insert(0, str(__import__('pathlib').Path(__file__).parent))
    from test_desk_plugin import call, seat
    t = seat(tmp_path, monkeypatch, role='omo')
    office, j7 = t.db_path, str(tmp_path / 'j7.db')
    office_with(office, dict(request('r2', at=160, mint='abc'), ticket_id='j7:abc'))
    assert call(t, 'decision_record', decision='skip', reason='top10 82%, dump group unknown', ticket_id='j7:def')[1]['state'] == 'recorded'
    assert call(t, 'decision_record', decision='skip', reason='late', ticket_id='j7:abc')[1]['state'] == 'recorded'      # ordered already: the order wins
    assert call(t, 'decision_record', decision='skip', reason='tier cold', signal_id='s9')[1]['state'] == 'recorded'
    assert call(t, 'decision_record', decision='ordered', reason='x', ticket_id='j7:x')[1]['reason'] == 'decision_invalid'
    assert call(t, 'decision_record', decision='skip', reason='x')[1]['reason'] == 'ticket_or_signal_required'
    with closing(sqlite3.connect(j7)) as conn, conn:
        conn.executescript(J.SCHEMA)
        for sid, tid in (('s1', 'j7:abc'), ('s2', 'j7:def'), ('s9', None)):
            conn.execute("INSERT INTO j7_signals(signal_id,kind,trader_id,handle,chain,network_id,token,symbol,side,usd,trade_at,recv_at,ticket_id) VALUES(?,'trade','u','h','solana','solana','m','M','buy',10,150,151,?)", (sid, tid))
    doc = DC.page(office_db=office, ledgers=[], seals_path=str(tmp_path / 'none.db'), j7_db=j7, now=200, roles={t.actor: 'omo'})
    copy = {r['signal_id']: r for r in doc['copy']['rows']}
    assert copy['s1']['decision'] == 'ordered'
    assert copy['s2']['decision'] == 'skipped' and copy['s2']['reason'] == 'top10 82%, dump group unknown' and copy['s2']['seat'] == 'omo'
    assert copy['s9']['decision'] == 'skipped' and copy['s9']['seat'] == 'omo'
