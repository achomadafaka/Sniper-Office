from contextlib import closing
import hashlib
import json
import sqlite3

from sniper_office.desk import filler, paper, proof, seals


def request(rid, at=100, mint='abc', book=None):
    detail = dict(plan=dict(thesis='thesis', disproof='invalidate', exit_plan='exit'),
                  rails=dict(tp_pct=20), rug=dict(holders=110))
    if book:
        detail['book_id'] = book
    return dict(request_id=rid, kind='order', epoch_id='epoch', actor_id='scout', at=at,
        ticket_id='ticket', network_id='solana', mint=mint, pool='pool', order_id=None,
        reason='entry reason', detail_json=json.dumps(detail))


def test_proof_pages_join_queued_refused_and_terminal_outcomes(tmp_path):
    store, office, ledger = [tmp_path / (n + '.db') for n in ('seals','office','ledger')]
    mint = 'A' * 32
    req = request('one', mint=mint)
    link = seals.persist(store, req, [dict(id='volume', **{'pass':True})], dict(price=1))
    detail = dict(json.loads(req['detail_json']), seal=link)
    with closing(sqlite3.connect(office)) as conn, conn:
        conn.executescript(paper.SCHEMA)
        fields = ('request_id','kind','epoch_id','actor_id','at','ticket_id','network_id','mint','pool','order_id','reason')
        conn.execute('INSERT INTO desk_paper_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (*(req[k] for k in fields[:4]), 1, *(req[k] for k in fields[4:]), json.dumps(detail)))
    with closing(filler.open_ledger(ledger)) as conn:
        conn.execute("INSERT INTO request_outcomes VALUES('one','order','censored','entry_timeout',160)")
    seals.persist(store, request('two', 161), [dict(id='risk', **{'pass': False})], {},
                  verdict='refused', outcome_reason='omo_gate:risk')
    first = proof.page(store, office, [ledger], limit=1)
    assert first['state'] == 'known' and first['next_before']==2
    refusal = first['rows'][0]
    assert refusal['request_id'] is None and refusal['outcome']['outcome']=='refused'
    assert refusal['seal']['verification']['state']=='verified'
    second = proof.page(store, office, [ledger], before=first['next_before'], limit=1)
    queued = second['rows'][0]
    assert queued['request_id']=='one' and queued['outcome']['reason']=='entry_timeout'
    assert queued['seal']['verification']['state']=='verified' and queued['fill']['state']=='absent'
    seal = queued['seal']
    reproducible = '|'.join(seal[k] for k in ('version', 'nonce', 'canonical_preimage'))
    assert hashlib.sha256(reproducible.encode()).hexdigest() == seal['sha256']
    assert queued['fomo']==dict(state='unknown',reason='login_required',url=f'https://fomo.family/tokens/solana/{mint}')
    assert second['next_before'] is None


def test_proof_fomo_only_links_supported_networks(tmp_path):
    store = tmp_path / 'seals.db'
    mint = '0x' + '1' * 40
    for network in ('sui', 'bsc'):
        seals.persist(store, dict(request(network, mint=mint), network_id=network), [], {},
                      verdict='refused', outcome_reason='blocked')
    rows = {row['network_id']: row['fomo'] for row in proof.page(store, tmp_path / 'office.db', [])['rows']}
    assert rows['bsc']['url'] == f'https://fomo.family/tokens/bnb/{mint}'
    assert rows['sui'] == dict(state='unknown', reason='unsupported_network', url=None)


def test_proof_distinguishes_unavailable_empty_and_tampering(tmp_path):
    store, office, ledger = [tmp_path / (n + '.db') for n in ('seals','office','ledger')]
    assert proof.page(store, office, [ledger]) == dict(state='known', rows=[], next_before=None)
    assert not store.exists()
    assert proof.page(store, office, [ledger], before=2)['reason'] == 'seal_store_unavailable'
    store.write_text('not a database')
    assert proof.page(store, office, [ledger])['reason'] == 'seal_store_unavailable'
    store.unlink()
    with closing(sqlite3.connect(store)) as conn:
        conn.execute(seals.SCHEMA)
    assert proof.page(store, office, [ledger]) == dict(state='known', rows=[], next_before=None)
    req = request('one')
    seals.persist(store, req, [], {})
    with closing(sqlite3.connect(store)) as conn, conn:
        conn.execute("UPDATE seals SET preimage='{}' WHERE request_id='one'")
    row = proof.page(store, office, [ledger])['rows'][0]
    assert row['seal']['verification']['reason']=='seal_mismatch:sha256'
    assert row['seal']['preimage'] is None


def test_route_checks_paging_and_disables_proof_for_public_bind(tmp_path):
    from floor import routes

    office = str(tmp_path / 'office.db')
    ledger = str(tmp_path / 'ledger.db')
    store = tmp_path / 'seals.db'
    for rid, book in [('one', 'omo-1'), ('two', 'scout-1'), ('three', 'omo-1'), ('four', 'scout-1')]:
        seals.persist(store, request(rid, book=book), [], {}, verdict='refused', outcome_reason='blocked')
    seals.persist(store, dict(request('untagged'), epoch_id='omo-1'), [], {},
                  verdict='refused', outcome_reason='blocked')
    cfg = dict(office_db=office, ledgers=[ledger], host='127.0.0.1')
    gets, _ = routes.routes(cfg, routes.databases(cfg))
    read = gets['/api/office/proof']
    page = read({'limit':['1']}, 100)
    assert page['rows'][0]['decision_id'] == page['next_before'] == 3
    older = read({'before':['3'], 'limit':['1']}, 100)
    assert older['rows'][0]['decision_id'] == 1 and older['next_before'] is None
    assert read({'book_id':['scout-1'], 'limit':['1']}, 100)['rows'][0]['decision_id'] == 4
    assert len(read({'book_id':['all']}, 100)['rows']) == 5
    assert read({'before':['1']}, 100)['rows'] == []
    try:
        read({'limit':['51']}, 100)
    except ValueError:
        pass
    else:
        raise AssertionError('unbounded proof page accepted')
    cfg.update(host='0.0.0.0')
    gets, _ = routes.routes(cfg, routes.databases(cfg))
    assert gets['/api/office/proof']({}, 100)['reason'] == 'operator_view_only'


def test_proof_reports_orphan_and_real_fill_separately(tmp_path):
    store, office, ledger = [tmp_path / (n + '.db') for n in ('seals', 'office', 'ledger')]
    seals.persist(store, request('orphan'), [], {})
    with closing(sqlite3.connect(office)) as conn:
        conn.executescript(paper.SCHEMA)
    with closing(filler.open_ledger(ledger)) as conn:
        assert proof.page(store, office, [ledger])['rows'][0]['outcome']['state'] == 'not_queued'
        conn.execute("""INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,
                       requested_at,filled_at,entry_price_usd,spend_usd)
                       VALUES('orphan','paper','epoch','solana','abc','pool','open',100,102,.25,25)""")
        conn.execute("INSERT INTO request_outcomes VALUES('orphan','order','filled',NULL,102)")
    row = proof.page(store, office, [ledger])['rows'][0]
    assert row['outcome']['outcome'] == 'filled' and row['fill']['entry_price_usd'] == .25
    # A receipt can still be found when the queued request is no longer readable.
    assert row['seal']['verification'] == dict(state='unavailable', reason='request_missing', scope='local_record')
