from contextlib import closing
import json
import sqlite3

from sniper_office.desk import seals


def request():
    return dict(request_id='r1', kind='order', epoch_id='epoch', actor_id='scout', at=100,
        ticket_id='ticket', network_id='solana', mint='mint', pool='pool', order_id=None,
        reason='entry reason', detail_json=json.dumps(dict(plan=dict(thesis='thesis', disproof='invalidate',
        exit_plan='exit'), rails=dict(tp_pct=20), rug=dict(holders=110))))


def test_seal_verified_and_request_tampering_detected(tmp_path):
    path = tmp_path / 'seals.db'
    req = request()
    gates = [dict(id='volume', detail='looked up', **{'pass': True})]
    link = seals.persist(path, req, gates, dict(price=1, at=99))
    assert seals.persist(path, req, gates, dict(at=99, price=1)) == link
    linked = dict(req, detail_json=json.dumps(dict(json.loads(req['detail_json']), seal=link)))
    with closing(sqlite3.connect(path)) as conn:
        assert seals.verify_request(conn, linked)['state'] == 'verified'
        assert seals.verify_request(conn, dict(linked, mint='other'))['reason'] == 'seal_mismatch:request'
        assert seals.verify_request(conn, req)['reason'] == 'seal_missing'
        assert seals.verify_request(conn, dict(req, at=1), required=False)['reason'] == 'seal_missing'
        assert seals.verify_request(conn, dict(req, request_id='unsealed'), required=False)['state'] == 'not_required'
        conn.execute("UPDATE seals SET preimage='{}' WHERE request_id='r1'")
        assert seals.verify_request(conn, linked)['reason'] == 'seal_mismatch:sha256'


def test_link_hash_and_id_are_required_and_refusals_cannot_fill(tmp_path):
    path = tmp_path / 'seals.db'
    first = request()
    link = seals.persist(path, first, {}, {}, verdict='refused', outcome_reason='rail')
    linked = dict(first, detail_json=json.dumps(dict(json.loads(first['detail_json']), seal=link)))
    with closing(sqlite3.connect(path)) as conn:
        assert seals.verify_request(conn, linked)['reason'] == 'seal_mismatch:verdict'
        assert seals.verify_request(conn, dict(linked, request_id='other'))['reason'] == 'seal_missing'
