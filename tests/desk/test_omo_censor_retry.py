"""A new sealed Omo decision can replace a censored, unfilled request."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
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


@pytest.mark.parametrize('offset', [-.25, 120.])
def test_censored_omo_retry_uses_corrected_ticket_and_censor_timestamps(tmp_path, monkeypatch, offset):
    rig, t = setup(tmp_path, monkeypatch)
    Path(rig.cfg['clock_file']).write_text(json.dumps(dict(offset_s=offset, at=NOW)))
    ticket(t, 'first', NOW - offset)
    initial = submit(rig, t, 'first')
    assert initial['state'] == 'queued'
    assert rig.tick(61)['results'] == ['censored']
    assert rig.q('SELECT at FROM request_outcomes') == [(NOW + 61 - offset,)]

    rig.now += 2
    corrected = rig.now - offset
    ticket(t, 'future', corrected + .25)
    assert submit(rig, t, 'future')['reason'] == 'coin_already_requested'
    ticket(t, 'fresh-corrected', corrected)
    replacement = submit(rig, t, 'fresh-corrected')
    assert replacement['state'] == 'queued', replacement
    with closing(sqlite3.connect(t.db_path)) as conn:
        assert conn.execute('SELECT at FROM desk_paper_requests WHERE request_id=?',
                            (replacement['request_id'],)).fetchone() == (NOW + 63.,)


def test_ordinary_omo_order_supports_seals_in_the_office_db(tmp_path, monkeypatch):
    rig, t = setup(tmp_path, monkeypatch)
    t.cfg['seal_db'] = rig.cfg['seal_db'] = t.db_path
    ticket(t, 'first', NOW)
    reply = submit(rig, t, 'first')
    assert reply['state'] == 'queued', reply
    reqs, _ = rig.f.requests()
    with closing(SL.readonly(t.db_path)) as conn:
        assert SL.verify_request(conn, reqs[0])['state'] == 'verified'


def test_censored_omo_retry_keeps_both_seals_in_the_office_db(tmp_path, monkeypatch):
    rig, t = setup(tmp_path, monkeypatch)
    old = censor(rig, t)
    with closing(sqlite3.connect(t.db_path)) as conn, conn:
        conn.execute('ATTACH DATABASE ? AS original', (str(tmp_path / 'seals.db'),))
        conn.execute(SL.SCHEMA)
        conn.execute('INSERT INTO seals SELECT * FROM original.seals')
    t.cfg['seal_db'] = rig.cfg['seal_db'] = t.db_path
    rig.now += 2
    ticket(t, 'new', NOW + 62)
    reply = submit(rig, t, 'new')
    assert reply['state'] == 'queued', reply
    reqs, _ = rig.f.requests()
    with closing(SL.readonly(t.db_path)) as conn:
        assert [SL.verify_request(conn, req)['state'] for req in reqs] == ['verified', 'verified']
        assert conn.execute('SELECT request_id FROM seals ORDER BY seq').fetchall() == [(old,), (reply['request_id'],)]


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


def reentry_setup(tmp_path, monkeypatch, cooldown):
    policy = dict(POLICY, omo=dict(OMO, gate=True), rug_rails=dict(holders_min=None), max_concurrent=None,
                  **({'reentry_cooldown_s': cooldown} if cooldown is not None else {}))
    rig = Rig(tmp_path, policy, book_id='omo-1')
    rig.market = Market(chain='bsc', mint=MINT, pool=POOL)
    rig.f.ledger.close()
    rig.f = rig.start()
    t = seat(tmp_path, monkeypatch, role='judge',
             cfg=dict(rig.cfg, desk_db=desk(tmp_path / 'desk.db', []), ledger_epoch='omo-1', review_gate=False))
    set_role(t, 'omo')
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *a: dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None)))
    monkeypatch.setattr(P.FR, 'reader_for_config', lambda *a: None)
    return rig, t


def fill_then_close(rig, t):
    ticket(t, 'first', NOW)
    assert submit(rig, t, 'first')['state'] == 'queued'
    rig.tick(1)
    (order_id,) = rig.q("SELECT order_id FROM orders WHERE state='open'")[0]
    with closing(sqlite3.connect(rig.cfg['ledger_db'])) as conn, conn:
        conn.execute("UPDATE orders SET state='closed', closed_at=? WHERE order_id=?", (rig.now, order_id))
    return order_id


@pytest.mark.parametrize('cooldown', [None, 600])
def test_reentry_after_a_closed_position_only_when_the_book_allows_it_and_after_its_cooldown(tmp_path, monkeypatch, cooldown):
    rig, t = reentry_setup(tmp_path, monkeypatch, cooldown)
    fill_then_close(rig, t)
    closed_at = rig.now
    ticket(t, 'second', closed_at + 60)
    rig.now = closed_at + 60
    early = submit(rig, t, 'second')
    if cooldown is None:   # scalp-style books: one entry per coin, ever
        assert (early['state'], early['reason']) == ('duplicate', 'coin_already_ordered')
        return
    assert (early['state'], early['reason']) == ('duplicate', 'reentry_cooldown') and early['retry_after_s'] == 540
    ticket(t, 'third', closed_at + 601)
    rig.now = closed_at + 601
    again = submit(rig, t, 'third')
    assert again['state'] == 'queued'
    with closing(sqlite3.connect(t.db_path)) as conn:
        rows = conn.execute("SELECT ticket_id, superseded_by IS NOT NULL FROM desk_paper_requests WHERE kind='order' ORDER BY at").fetchall()
    assert rows == [('first', 1), ('third', 0)]


def test_reentry_is_refused_while_an_earlier_position_is_still_open(tmp_path, monkeypatch):
    rig, t = reentry_setup(tmp_path, monkeypatch, 0)
    ticket(t, 'first', NOW)
    assert submit(rig, t, 'first')['state'] == 'queued'
    rig.tick(1)
    ticket(t, 'second', rig.now + 5)
    rig.now += 5
    refused = submit(rig, t, 'second')   # omo's own gate already refuses a held coin; the ledger rule backs it up
    assert refused['state'] != 'queued' and refused['reason'] in ('omo_gate:already_held', 'coin_already_ordered')


def test_another_seats_order_on_the_coin_does_not_lock_this_seat_out(tmp_path, monkeypatch):
    rig, t = reentry_setup(tmp_path, monkeypatch, None)
    with closing(sqlite3.connect(t.db_path)) as conn, conn:
        conn.execute("""INSERT INTO desk_paper_requests(request_id,kind,epoch_id,actor_id,incarnation,at,ticket_id,network_id,mint,pool,order_id,reason,detail_json)
                        VALUES('scalp-req','order',?,'another-seat',1,?,'office:feed:x','bsc',?,?,NULL,'scalp','{}')""", (t.epoch, NOW, MINT, POOL))
    ticket(t, 'first', NOW)
    assert submit(rig, t, 'first')['state'] == 'queued'


def test_the_filler_never_opens_a_second_position_on_a_coin_the_book_holds(tmp_path, monkeypatch):
    rig, t = reentry_setup(tmp_path, monkeypatch, 0)
    ticket(t, 'first', NOW)
    assert submit(rig, t, 'first')['state'] == 'queued'
    rig.tick(1)
    assert rig.q("SELECT count(*) FROM orders WHERE state='open'") == [(1,)]
    pol = dict(clip_usd=25., max_concurrent=None, daily_loss_usd=None)
    assert rig.f.entry_refusal(dict(epoch_id='omo-1', mint=MINT.upper().replace('0X', '0x')), 'omo-1', pol, rig.now, {}) == 'coin_already_open'
    assert rig.f.entry_refusal(dict(epoch_id='omo-1', mint='0x' + 'ef' * 20), 'omo-1', pol, rig.now, {}) is None
    assert rig.f.entry_refusal(dict(epoch_id='scalp-1', mint=MINT), 'scalp-1', pol, rig.now, {}) is None   # another book may hold it
