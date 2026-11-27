"""A new sealed Omo decision can replace a censored, unfilled request."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from sniper_office.desk import paper as P, proof, seals as SL
from test_desk_plugin import NOW, desk, seat
from test_filler import POLICY, Market, Rig
from test_omo_wiring import LINKS, OMO, seals_rows, set_role
from test_rug_rails import PLAN, fresh, j, real


MINT = '0x' + 'ab' * 20
POOL = '0x' + 'cd' * 20


def setup(tmp_path, monkeypatch, book='omo-1'):
    policy = dict(POLICY, omo=dict(OMO, gate=True), rug_rails=dict(holders_min=None), max_concurrent=0)
    rig = Rig(tmp_path, policy, book_id=book)
    rig.market = Market(chain='bsc', mint=MINT, pool=POOL)
    rig.f.ledger.close()
    rig.f = rig.start()
    desk_path = desk(tmp_path / 'desk.db', [])
    t = seat(tmp_path, monkeypatch, role='judge',
             cfg=dict(rig.cfg, desk_db=desk_path, ledger_epoch=book, review_gate=False))
    set_role(t, 'omo')
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *a: dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None)))
    monkeypatch.setattr(P.FR, 'reader_for_config', lambda *a: None)
    return rig, t


def ticket(t, name, at, mint=MINT, **market):
    evidence = fresh(real('jacket'), 300)
    evidence['market'].update(LINKS, fetched_at=at, pair=POOL)
    evidence['market'].update(market)
    ts = datetime.fromtimestamp(at, timezone.utc).isoformat()
    with closing(sqlite3.connect(t.cfg['desk_db'])) as conn, conn:
        conn.execute("""INSERT INTO desk_tickets(ticket_id,network_id,mint,pool,ts,inputs_json,stage,verdict)
                        VALUES (?, 'bsc', ?, ?, ?, ?, 'hard_filter', 'PASS')""",
                     (name, mint, POOL, ts, json.dumps(dict(evidence=evidence))))


def submit(rig, t, name):
    return P.host_order(t.cfg, t.actor, name, dict(thesis='trade thesis', invalidation='opposing move'),
                        'cycle-' + name, clock=lambda: rig.now)


def censor(rig, t):
    ticket(t, 'first', NOW)
    queued = submit(rig, t, 'first')
    assert queued['state'] == 'queued'
    assert rig.tick(1)['results'] == ['deferred:max_concurrent']
    assert rig.tick(60)['results'] == ['censored']
    rid = queued['request_id']
    assert rig.q('SELECT request_id,kind,outcome,reason,at FROM request_outcomes') == [
        (rid, 'order', 'censored', 'max_concurrent', NOW + 61)]
    assert rig.q('SELECT order_id FROM orders') == []
    return rid


def test_censored_omo_request_can_retry_once_with_fresh_ticket_and_keep_seal(tmp_path, monkeypatch):
    rig, t = setup(tmp_path, monkeypatch)
    old = censor(rig, t)
    reqs, _ = rig.f.requests()
    assert len(reqs) == 1
    original = reqs[0]
    original_seal = seals_rows(tmp_path)[0]
    with closing(sqlite3.connect(t.db_path)) as conn:
        assert 'superseded_by' not in {r[1] for r in conn.execute('PRAGMA table_info(desk_paper_requests)')}

    rig.now += 2
    ticket(t, 'stale', NOW + 61)
    assert submit(rig, t, 'first')['reason'] == 'coin_already_requested'
    assert submit(rig, t, 'stale')['reason'] == 'coin_already_requested'
    ticket(t, 'new', NOW + 62, '0x' + MINT[2:].upper())
    reply = submit(rig, t, 'new')
    assert reply['state'] == 'queued', reply
    new = reply['request_id']

    with closing(sqlite3.connect(t.db_path)) as conn:
        assert conn.execute('SELECT request_id,superseded_by FROM desk_paper_requests ORDER BY at').fetchall() == [
            (old, new), (new, None)]
    reqs, _ = rig.f.requests()
    assert reqs[0] == original and reqs[1]['ticket_id'] == 'new'
    assert seals_rows(tmp_path)[0] == original_seal
    with closing(SL.readonly(tmp_path / 'seals.db')) as conn:
        assert [SL.verify_request(conn, req)['state'] for req in reqs] == ['verified', 'verified']

    rig.f.policies['omo-1']['max_concurrent'] = None
    assert rig.tick(1)['results'][0] == 'filled'
    assert rig.q('SELECT order_id,spend_usd FROM orders') == [(new, 25.)]
    assert rig.q('SELECT request_id,outcome FROM request_outcomes ORDER BY at') == [(old, 'censored'), (new, 'filled')]
    page = proof.page(tmp_path / 'seals.db', t.db_path, [t.cfg['ledger_db']], book_id='omo-1')
    assert page['state'] == 'known'
    replacement, first = page['rows']
    assert first['request_id'] == old and first['outcome']['outcome'] == 'censored'
    assert first['seal']['verification']['state'] == 'verified' and first['fill']['state'] == 'absent'
    assert replacement['request_id'] == new and replacement['outcome']['outcome'] == 'filled'
    assert replacement['seal']['preimage']['request']['detail']['retry_of'] == old
    ticket(t, 'after-fill', rig.now)
    assert submit(rig, t, 'after-fill')['state'] != 'queued'
    assert len(seals_rows(tmp_path)) == 3  # The ordinary already-held refusal is sealed.
    assert j(P.paper_exit(t, new, 'exit after review'))['state'] == 'queued'


def test_concurrent_censored_omo_retries_queue_one_request_and_one_new_seal(tmp_path, monkeypatch):
    rig, t = setup(tmp_path, monkeypatch)
    old = censor(rig, t)
    rig.now += 2
    ticket(t, 'new-a', NOW + 62)
    ticket(t, 'new-b', NOW + 62, '0x' + MINT[2:].upper())
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda name: submit(rig, t, name), ('new-a', 'new-b')))
    assert sorted(r['state'] for r in replies) == ['duplicate', 'queued'], replies
    new = next(r['request_id'] for r in replies if r['state'] == 'queued')
    with closing(sqlite3.connect(t.db_path)) as conn:
        assert conn.execute('SELECT request_id,superseded_by FROM desk_paper_requests ORDER BY at').fetchall() == [
            (old, new), (new, None)]
    assert sorted(r[0] for r in seals_rows(tmp_path)) == sorted((old, new))


@pytest.mark.parametrize('prior', ['pending', 'refused', 'filled', 'wrong-kind', 'unknown-ledger', 'other-book', 'seat-tool',
                                   'censored-with-prior-order'])
def test_fresh_ticket_cannot_replace_an_ineligible_request(tmp_path, monkeypatch, prior):
    rig, t = setup(tmp_path, monkeypatch, book='paper-other' if prior == 'other-book' else 'omo-1')
    ticket(t, 'first', NOW)
    initial = submit(rig, t, 'first')
    assert initial['state'] == 'queued'
    rid = initial['request_id']
    if prior not in ('pending', 'unknown-ledger'):
        outcome = 'censored' if prior in ('wrong-kind', 'other-book', 'seat-tool', 'censored-with-prior-order') else prior
        rig.f.ledger.execute('INSERT INTO request_outcomes VALUES(?,?,?,?,?)',
                             (rid, 'exit' if prior == 'wrong-kind' else 'order', outcome, 'fixture', NOW + 1))
    if prior == 'censored-with-prior-order':
        rig.f.ledger.execute("""INSERT INTO orders(order_id,book_id,epoch_id,mint,state,requested_at,policy_json)
                                VALUES ('previous-fill','omo-1','older-epoch',?,'closed',?,'{}')""", (MINT, NOW - 1))
    rig.now += 3
    ticket(t, 'new', NOW + 2)
    if prior == 'unknown-ledger':
        t.cfg['ledger_db'] = str(tmp_path / 'missing.db')
    result = j(P.paper_order(t, 'new', **PLAN)) if prior == 'seat-tool' else submit(rig, t, 'new')
    assert result['state'] != 'queued'
    with closing(sqlite3.connect(t.db_path)) as conn:
        assert conn.execute('SELECT request_id FROM desk_paper_requests').fetchall() == [(rid,)]


def test_a_new_ticket_still_has_to_pass_the_omo_rules(tmp_path, monkeypatch):
    rig, t = setup(tmp_path, monkeypatch)
    old = censor(rig, t)
    rig.now += 2
    ticket(t, 'no-presence', NOW + 62, listed_links=[])
    assert submit(rig, t, 'no-presence')['reason'] == 'omo_gate:public_presence'
    with closing(sqlite3.connect(t.db_path)) as conn:
        assert conn.execute('SELECT request_id FROM desk_paper_requests').fetchall() == [(old,)]


def test_seal_failure_does_not_supersede_the_existing_request(tmp_path, monkeypatch):
    rig, t = setup(tmp_path, monkeypatch)
    old = censor(rig, t)
    rig.now += 2
    ticket(t, 'new', NOW + 62)
    with monkeypatch.context() as m:
        def fail_seal(*args, **kwargs):
            raise sqlite3.OperationalError('unavailable')
        m.setattr(SL, 'persist', fail_seal)
        assert submit(rig, t, 'new')['reason'] == 'seal_store_unavailable'
    with closing(sqlite3.connect(t.db_path)) as conn:
        assert conn.execute('SELECT request_id FROM desk_paper_requests').fetchall() == [(old,)]
        assert 'superseded_by' not in {r[1] for r in conn.execute('PRAGMA table_info(desk_paper_requests)')}
    assert submit(rig, t, 'new')['state'] == 'queued'
