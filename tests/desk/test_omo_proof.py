from contextlib import closing
import hashlib
import json
import sqlite3

import pytest

from test_desk_plugin import floor_get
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
    ledger = str(tmp_path / 'ledger.db')
    store = tmp_path / 'seals.db'
    for rid, book in [('one', 'omo-1'), ('two', 'scout-1'), ('three', 'omo-1'), ('four', 'scout-1')]:
        seals.persist(store, request(rid, book=book), [], {}, verdict='refused', outcome_reason='blocked')
    seals.persist(store, dict(request('untagged'), epoch_id='omo-1'), [], {},
                  verdict='refused', outcome_reason='blocked')
    read = floor_get(tmp_path, '/api/office/proof', ledgers=[ledger])
    page = read({'limit':['1']}, 100)
    assert page['rows'][0]['decision_id'] == page['next_before'] == 3
    older = read({'before':['3'], 'limit':['1']}, 100)
    assert older['rows'][0]['decision_id'] == 1 and older['next_before'] is None
    assert read({'book_id':['scout-1'], 'limit':['1']}, 100)['rows'][0]['decision_id'] == 4
    assert len(read({'book_id':['all']}, 100)['rows']) == 5
    assert read({'before':['1']}, 100)['rows'] == []
    with pytest.raises(ValueError):          # an unbounded proof page is refused
        read({'limit':['51']}, 100)
    assert floor_get(tmp_path, '/api/office/proof', ledgers=[ledger], host='0.0.0.0')({}, 100)['reason'] == 'operator_view_only'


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


def test_proof_exposes_only_fill_sizing_and_keeps_legacy_or_bad_fill_rows(tmp_path):
    store, office, ledger = [tmp_path / (name + '.db') for name in ('seals', 'office', 'ledger')]
    sizing = dict(version='omo_closed_ledger_v1', as_of=102., base_clip_usd=25., clip_cap_usd=25.,
                  derived_clip_usd=24.16, applied_clip_usd=24.16, sample_order_ids=['loss'], sample_n=1)
    with closing(filler.open_ledger(ledger)) as conn:
        for order_id, raw in [('sized', json.dumps(dict(sizing=sizing, other_field='not in receipt'))),
                              ('legacy', None), ('corrupt', 'not JSON'),
                              ('invalid-number', json.dumps(dict(sizing=dict(sizing, as_of=10**400)))),
                              ('oversized', json.dumps(dict(sizing=sizing, padding=' ' * 24000)))]:
            seals.persist(store, request(order_id, book='omo-1'), [], {})
            conn.execute('''INSERT INTO orders(order_id,book_id,epoch_id,mint,state,requested_at,filled_at,spend_usd,fill_proof)
                            VALUES(?,'omo-1','ep','abc','open',100,102,24.16,?)''', (order_id, raw))
    fills = {row['request_id']: row['fill'] for row in proof.page(store, office, [ledger])['rows']}
    assert all(fill['state'] == 'known' for fill in fills.values())
    assert fills['sized']['sizing'] == sizing and 'other_field' not in fills['sized']
    assert all('sizing' not in fills[order] for order in ('legacy', 'corrupt', 'invalid-number', 'oversized'))


def test_proof_invalid_utf8_fill_proof_does_not_hide_order(tmp_path):
    store, office, ledger = [tmp_path / (name + '.db') for name in ('seals', 'office', 'ledger')]
    seals.persist(store, request('one', book='omo-1'), [], {})
    with closing(filler.open_ledger(ledger)) as conn:
        conn.execute('''INSERT INTO orders(order_id,book_id,epoch_id,mint,state,requested_at,filled_at,spend_usd,fill_proof)
                        VALUES('one','omo-1','ep','abc','open',100,102,24.16,CAST(x'ff' AS TEXT))''')
    [decision] = proof.page(store, office, [ledger])['rows']
    fill = decision['fill']
    assert fill['state'] == 'known' and fill['spend_usd'] == 24.16 and 'sizing' not in fill
