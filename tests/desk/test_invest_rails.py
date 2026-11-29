"""Investor decisions exercise the real Office-to-filler paper request path."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import ast
import json
from pathlib import Path
import re
import sqlite3
from threading import Barrier, Event

import pytest

from sniper_office.desk import paper as P, seals as SL, wakes as WK
from test_desk_plugin import NOW, call, seat
from test_invest_book import BOOK, CONTROL, CONTROL_POOL, MINT, POOL, ROLE, add_ticket, books, place, reconcile, reserve
from test_rug_rails import PLAN, j
from test_wakes import FakeSeat


OTHER_MINT = '0x' + '4' * 40


def order_fields(ticket_id='ticket', *, mint=MINT, pool=POOL):
    return dict(reason=PLAN['reason'], ticket_id=ticket_id, network_id='bsc', mint=mint, pool=pool, detail={})


def exit_fields(order_id, position):
    return dict(reason='Reviewed conviction loss', order_id=order_id, detail={'expected_position': position})


def request_rows(tools):
    with closing(sqlite3.connect(tools.db_path)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='desk_paper_requests'").fetchone():
            return []
        return conn.execute("""SELECT request_id,kind,mint,pool,order_id,detail_json
                               FROM desk_paper_requests ORDER BY rowid""").fetchall()


def auth_states(tools, decision_id):
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as conn:
        return conn.execute("""SELECT state,request_id,note FROM invest_decision_states
                               WHERE decision_id=? ORDER BY seq""", (decision_id,)).fetchall()


def queue_buy(tools, name, *, mint=MINT, pool=POOL, thesis_seq=1, ttl_s=60):
    now = tools.clock()
    decision = reserve(tools, now=now, ticket_id=name, mint=mint, pool=pool, thesis_seq=thesis_seq, ttl_s=ttl_s)
    assert decision['state'] == 'reserved', decision
    return decision['decision_id']


def test_investor_auth_checks_current_real_thesis_before_filling(tmp_path, monkeypatch):
    from test_investor_tools import seed_thesis

    rig, investor, _ = books(tmp_path, monkeypatch)
    rig.market.pairs = {(MINT, POOL): (1.0, 100000.)}
    seed_thesis(rig, investor)
    order = place(investor, 'real-thesis-ticket', rig.now)
    assert order['state'] == 'queued', order
    assert 'filled' in rig.tick(1.)['results']
    assert reconcile(investor, rig.now)['advanced'] == 2


def test_ordinary_book_never_calls_investor_thesis_check(tmp_path, monkeypatch):
    from sniper_office.desk import investor as I

    rig, _, control = books(tmp_path, monkeypatch, two=True)
    rig.market.pairs = {(MINT, CONTROL_POOL): (1.0, 100000.)}
    monkeypatch.setattr(I, 'queue_thesis_refusal', lambda *_: pytest.fail('ordinary paper reached Investor check'))
    order = place(control, 'ordinary-ticket', rig.now, pool=CONTROL_POOL)
    assert order['state'] == 'queued', order
    assert 'filled' in rig.tick(1.)['results']
    monkeypatch.setattr(I.IA, 'proven_open_entry_basis', lambda *a, **kw: pytest.fail('ordinary exit reached Investor basis'))
    error, exit_request = call(control, 'paper_exit', order_id=order['request_id'], reason='Ordinary paper review.')
    assert not error and exit_request['state'] == 'queued'


def test_investor_cannot_call_paper_order_or_paper_exit(tmp_path, monkeypatch):
    tools = seat(tmp_path, monkeypatch, role=ROLE, cfg={'ledger_epoch': BOOK})
    assert call(tools, 'paper_order', ticket_id='ticket', **PLAN) == (
        True, {'state': 'refused', 'reason': 'use_invest_buy'},
    )
    assert call(tools, 'paper_exit', order_id='position', reason='Review finished') == (
        True, {'state': 'refused', 'reason': 'use_invest_sell'},
    )
    assert request_rows(tools) == []


@pytest.mark.parametrize('kind', ['order', 'exit'])
def test_invest_book_refuses_requests_without_host_authorization(tmp_path, monkeypatch, kind):
    _, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    fields = order_fields() if kind == 'order' else exit_fields('position', dict(network='bsc', mint=MINT, pool=POOL, filled_at=NOW))
    fields['detail']['invest_auth_id'] = 'pretend-model-supplied-id'
    with pytest.raises(P.InvestAuthorizationRefusal, match='invest_authorization_required'):
        P._queued(tools, kind, **fields)
    assert request_rows(tools) == []


@pytest.mark.parametrize('auth', [None, ''])
def test_invest_book_requires_nonempty_private_authorization(tmp_path, monkeypatch, auth):
    _, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    with pytest.raises(P.InvestAuthorizationRefusal, match='^invest_authorization_required$'):
        P._queued(tools, 'order', invest_auth=auth, **order_fields())
    assert request_rows(tools) == []


def test_ordinary_book_refuses_private_invest_authorization(tmp_path, monkeypatch):
    _, _, control = books(tmp_path, monkeypatch, two=True, binding_only=True)
    with pytest.raises(P.InvestAuthorizationRefusal, match='^invest_authorization_required$'):
        P._queued(control, 'order', invest_auth='unrelated-invest-decision', **order_fields(pool=CONTROL_POOL))
    assert request_rows(control) == []


def test_ordinary_queue_strips_untrusted_auth_id_from_detail(tmp_path, monkeypatch):
    _, _, control = books(tmp_path, monkeypatch, two=True, binding_only=True)
    fields = order_fields(pool=CONTROL_POOL)
    fields['detail'] = {'invest_auth_id': 'unrelated-invest-decision', 'book_id': BOOK, 'memo': 'ordinary request'}
    request = P._queued(control, 'order', **fields)
    [row] = request_rows(control)
    assert row[0] == request
    assert json.loads(row[-1]) == {'book_id': CONTROL, 'memo': 'ordinary request'}


def test_every_request_insert_goes_through_queued():
    source_root = Path(P.__file__).resolve().parent.parent
    insert = re.compile(r'\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+desk_paper_requests\b', re.IGNORECASE)
    writers = []
    for path in source_root.rglob('*.py'):
        content = path.read_text()
        if insert.search(content):
            tree = ast.parse(content)
            for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
                if any(isinstance(node, ast.Constant) and isinstance(node.value, str) and insert.search(node.value)
                       for node in ast.walk(function)):
                    writers.append((path, function.name))
    assert writers == [(Path(P.__file__).resolve(), '_queued')]


def test_decision_bound_to_exact_request(tmp_path, monkeypatch):
    _, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    decision_id = queue_buy(tools, 'ticket')
    fields = order_fields()
    for changed in (dict(network_id='base'), dict(mint=OTHER_MINT), dict(pool=CONTROL_POOL), dict(ticket_id='other-ticket')):
        with pytest.raises(P.InvestAuthorizationRefusal):
            P._queued(tools, 'order', invest_auth=decision_id, **(fields | changed))
    assert request_rows(tools) == []

    position = dict(network='bsc', mint=MINT, pool=POOL, filled_at=NOW)
    sell = reserve(tools, now=NOW, order_id='position', position=position)
    assert sell['state'] == 'reserved'
    for order_id, wanted in [('other-position', position), ('position', position | {'filled_at': NOW - 1})]:
        with pytest.raises(P.InvestAuthorizationRefusal):
            P._queued(tools, 'exit', invest_auth=sell['decision_id'], **exit_fields(order_id, wanted))
    assert request_rows(tools) == []

    request = P._queued(tools, 'order', invest_auth=decision_id, **fields)
    [(rid, kind, mint, pool, oid, detail)] = request_rows(tools)
    assert (rid, kind, mint, pool, oid) == (request, 'order', MINT, POOL, None)
    assert json.loads(detail)['invest_auth_id'] == decision_id


def test_buy_rejects_an_exit_position_before_journal_authorization(tmp_path, monkeypatch):
    from sniper_office.services import invest_auth as IA

    _, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    decision_id = queue_buy(tools, 'ticket')
    fields = order_fields()
    fields['detail'] = {'expected_position': dict(network='bsc', mint=MINT, pool=POOL, filled_at=NOW)}
    monkeypatch.setattr(IA, 'check', lambda *a, **kw: pytest.fail('buy position reached journal authorization'))
    with pytest.raises(P.InvestAuthorizationRefusal, match='^invest_authorization_mismatch$'):
        P._queued(tools, 'order', invest_auth=decision_id, **fields)
    assert request_rows(tools) == []


@pytest.mark.parametrize('change', [
    {'detail': {}}, {'detail': {'expected_position': []}},
    {'network_id': 'base'}, {'mint': OTHER_MINT}, {'pool': CONTROL_POOL},
], ids=['missing-position', 'invalid-position', 'network-field', 'mint-field', 'pool-field'])
def test_exit_rejects_ambiguous_scope_before_journal_authorization(tmp_path, monkeypatch, change):
    from sniper_office.services import invest_auth as IA

    _, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    position = dict(network='bsc', mint=MINT, pool=POOL, filled_at=NOW)
    decision = reserve(tools, now=NOW, order_id='position', position=position)
    assert decision['state'] == 'reserved', decision
    monkeypatch.setattr(IA, 'check', lambda *a, **kw: pytest.fail('ambiguous exit reached journal authorization'))
    with pytest.raises(P.InvestAuthorizationRefusal, match='^invest_authorization_mismatch$'):
        P._queued(tools, 'exit', invest_auth=decision['decision_id'], **(exit_fields('position', position) | change))
    assert request_rows(tools) == []


def test_roster_incarnation_and_epoch_are_rechecked_at_queue_time(tmp_path, monkeypatch):
    _, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    decision_id = queue_buy(tools, 'ticket')
    with closing(sqlite3.connect(tools.db_path)) as conn, conn:
        conn.execute('UPDATE office_v2_roster SET epoch_id=?,incarnation=? WHERE actor_id=?', ('new-epoch', 2, tools.actor))
    with pytest.raises(P.InvestAuthorizationRefusal):
        P._queued(tools, 'order', invest_auth=decision_id, **order_fields())
    tools.epoch, tools.incarnation = 'new-epoch', 2
    with pytest.raises(P.InvestAuthorizationRefusal):
        P._queued(tools, 'order', invest_auth=decision_id, **order_fields())
    assert request_rows(tools) == []


def test_single_use_and_expiry(tmp_path, monkeypatch):
    from sniper_office.services import invest_auth as IA

    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    decision_id = queue_buy(tools, 'ticket')
    request = P._queued(tools, 'order', invest_auth=decision_id, **order_fields())
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as conn:
        assert IA.advance(conn, decision_id, 'reserved', 'queued', request_id=request, now=rig.now)
    with pytest.raises(P.InvestAuthorizationRefusal):
        P._queued(tools, 'order', invest_auth=decision_id, **order_fields())

    expired = queue_buy(tools, 'expiring', mint=OTHER_MINT, ttl_s=2)
    rig.now += 2
    with pytest.raises(P.InvestAuthorizationRefusal):
        P._queued(tools, 'order', invest_auth=expired, **order_fields('expiring', mint=OTHER_MINT))

    # A distinct coin keeps the legacy slot index out of this assertion.
    monkeypatch.setattr(IA, 'check', lambda *args, **kwargs: None)
    with pytest.raises(sqlite3.IntegrityError, match='desk_paper_requests_invest_auth'):
        P._queued(tools, 'order', invest_auth=decision_id, **order_fields('other-ticket', mint=OTHER_MINT))
    assert [row[0] for row in request_rows(tools)] == [request]


def test_concurrent_calls_do_not_share_authorization(tmp_path, monkeypatch):
    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    pairs = [('one', MINT, POOL), ('two', OTHER_MINT, CONTROL_POOL)]
    decisions = {}
    for name, mint, pool in pairs:
        add_ticket(tools, name, rig.now, mint=mint, pool=pool)
        decisions[(mint, pool)] = queue_buy(tools, name, mint=mint, pool=pool)
    ready = Barrier(2, timeout=5)

    def submit(name, mint, pool):
        ready.wait()
        return j(P._paper_order(tools, name, **PLAN, invest_auth=decisions[(mint, pool)]))

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(submit, *pair) for pair in pairs]
        results = [future.result(timeout=8) for future in pending]
    assert [value['state'] for value in results] == ['queued', 'queued']
    assert {(row[2], row[3]): json.loads(row[-1])['invest_auth_id'] for row in request_rows(tools)} == decisions
    with closing(SL.readonly(tmp_path / 'seals.db')) as seals:
        requests, _ = rig.f.requests()
        assert len(requests) == 2 and all(SL.verify_request(seals, row)['state'] == 'verified' for row in requests)


def test_in_flight_buy_serializes_reconciliation_past_expiry(tmp_path, monkeypatch):
    from sniper_office.services import invest_auth as IA

    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    add_ticket(tools, 'ticket', rig.now)
    decision_id = queue_buy(tools, 'ticket', ttl_s=2)
    authorized, release, reconciling = Event(), Event(), Event()
    check = IA.check

    def check_and_pause(*args, **kwargs):
        result = check(*args, **kwargs)
        if result is None:
            authorized.set()
            assert release.wait(5)
        return result

    def recover():
        with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'], timeout=2)) as journal, \
                closing(P.ro(tools.db_path)) as office, closing(P.ro(tools.cfg['ledger_db'])) as ledger:
            journal.set_trace_callback(lambda sql: reconciling.set() if sql.upper() == 'BEGIN IMMEDIATE' else None)
            return IA.reconcile(journal, office, ledger, rig.now + 100)

    monkeypatch.setattr(IA, 'check', check_and_pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        buy = pool.submit(lambda: j(P._paper_order(tools, 'ticket', **PLAN, invest_auth=decision_id)))
        try:
            assert authorized.wait(5)
            with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'], timeout=.05)) as other:
                with pytest.raises(sqlite3.OperationalError, match='locked'):
                    other.execute('BEGIN IMMEDIATE')
            assert request_rows(tools) == []
            sweep = pool.submit(recover)
            assert reconciling.wait(5)
        finally:
            release.set()
        queued = buy.result(timeout=8)
        recovered = sweep.result(timeout=8)
    assert queued['state'] == 'queued', queued
    assert recovered['state'] != 'unknown', recovered
    assert [row[0] for row in request_rows(tools)] == [queued['request_id']]
    assert [(state, rid) for state, rid, _ in auth_states(tools, decision_id)] == [
        ('reserved', None), ('queued', queued['request_id']),
    ]


def test_journal_contention_fails_closed_and_preserves_reserved_decision(tmp_path, monkeypatch):
    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    add_ticket(tools, 'ticket', rig.now)
    decision_id = queue_buy(tools, 'ticket')
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as blocking:
        blocking.execute('BEGIN IMMEDIATE')
        reply = j(P._paper_order(tools, 'ticket', **PLAN, invest_auth=decision_id))
        assert reply['state'] == 'unknown' and reply['reason'] == 'invest_authorization_unavailable'
        assert request_rows(tools) == []
    assert [row[0] for row in auth_states(tools, decision_id)] == ['reserved']


@pytest.mark.parametrize('link', ['symlink_to', 'hardlink_to'])
def test_decision_lock_refuses_office_database_even_through_alias(tmp_path, monkeypatch, link):
    tools = seat(tmp_path, monkeypatch, role=ROLE, cfg={'ledger_epoch': BOOK})
    alias = tmp_path / 'office-alias.db'
    getattr(alias, link)(tools.db_path)
    tools.cfg['omo_pipeline_db'] = str(alias)
    monkeypatch.setattr(P.sqlite3, 'connect', lambda *a, **kw: pytest.fail('tried locking Office as the journal'))
    with pytest.raises(P.InvestAuthorizationUnavailable, match='^invest_authorization_unavailable$'):
        with P._decision_lock(tools, active=True):
            pytest.fail('office database passed the journal lock guard')


def test_decision_lock_uses_a_bounded_journal_busy_timeout(tmp_path, monkeypatch):
    _, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    queue_buy(tools, 'ticket')
    with P._decision_lock(tools, active=True) as journal:
        [milliseconds] = journal.execute('PRAGMA busy_timeout').fetchone()
        assert 0 < milliseconds <= 2000


def test_investor_index_migration_keeps_ordinary_exit_uniqueness(tmp_path, monkeypatch):
    _, tools, _ = books(tmp_path, monkeypatch, binding_only=True)

    def put(conn, request_id, order_id, detail):
        conn.execute("""INSERT INTO desk_paper_requests
            (request_id,kind,epoch_id,actor_id,incarnation,at,order_id,reason,detail_json)
            VALUES (?,'exit',?,?,?,?,?,'test exit',?)""",
                     (request_id, tools.epoch, tools.actor, tools.incarnation, NOW, order_id, detail))

    with closing(P.own(tools)) as conn, conn:
        put(conn, 'legacy', 'legacy-position', '{')
        P._invest_auth_schema(conn)
        P._invest_auth_schema(conn)
        with pytest.raises(sqlite3.IntegrityError, match='desk_paper_requests.epoch_id, desk_paper_requests.order_id'):
            put(conn, 'duplicate-ordinary', 'legacy-position', json.dumps(dict(book_id=CONTROL, invest_auth_id='fake')))
        put(conn, 'invest-attempt', 'invest-position', json.dumps(dict(book_id=BOOK, invest_auth_id='first')))
        put(conn, 'invest-retry', 'invest-position', json.dumps(dict(book_id=BOOK, invest_auth_id='second')))
    assert [row[0] for row in request_rows(tools)] == ['legacy', 'invest-attempt', 'invest-retry']


def test_investor_private_order_skips_omo_entry_rules_but_keeps_rug_rails(tmp_path, monkeypatch):
    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    monkeypatch.setattr(P.OMO, 'entry_rules', lambda *a: pytest.fail('Investor ran Omo entry rules'))
    add_ticket(tools, 'shallow', rig.now, liquidity=2500.)
    shallow = queue_buy(tools, 'shallow')
    reply = j(P._paper_order(tools, 'shallow', **PLAN, invest_auth=shallow))
    assert reply['state'] == 'refused' and 'liquidity' in reply['reason'], reply
    assert request_rows(tools) == []
    add_ticket(tools, 'deeper', rig.now, mint=OTHER_MINT)
    deeper = queue_buy(tools, 'deeper', mint=OTHER_MINT)
    assert j(P._paper_order(tools, 'deeper', **PLAN, invest_auth=deeper))['state'] == 'queued'


def test_investor_censored_request_retries_with_a_fresh_ticket(tmp_path, monkeypatch):
    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    rig.market.pairs = {(MINT, POOL): (1., 100000.)}
    rig.f.policies[BOOK]['max_concurrent'] = 0
    first = place(tools, 'first', rig.now)
    assert first['state'] == 'queued', first
    assert rig.tick(1.)['results'] == ['deferred:max_concurrent']
    assert rig.tick(60.)['results'] == ['censored']
    rig.now += 1.
    second = place(tools, 'fresh', rig.now, thesis_seq=2)
    assert second['state'] == 'queued', second
    rig.f.policies[BOOK]['max_concurrent'] = None
    assert 'filled' in rig.tick(1.)['results']
    with closing(sqlite3.connect(tools.db_path)) as conn:
        assert conn.execute('SELECT superseded_by FROM desk_paper_requests WHERE request_id=?',
                            (first['request_id'],)).fetchone() == (second['request_id'],)
    assert rig.q('SELECT order_id,book_id FROM orders') == [(second['request_id'], BOOK)]
    position = dict(network='bsc', mint=MINT, pool=POOL, filled_at=rig.now)
    old_exit = reserve(tools, now=rig.now, thesis_seq=3, order_id=first['request_id'], position=position)
    assert old_exit['state'] == 'reserved', old_exit
    reply = j(P._paper_exit(tools, first['request_id'], 'Old request', invest_auth=old_exit['decision_id'],
                            expected_position=position))
    assert reply == {'state': 'refused', 'reason': 'position_not_open'}
    assert len(request_rows(tools)) == 2


def open_position(rig, tools):
    rig.market.pairs = {(MINT, POOL): (1., 100000.)}
    reply = place(tools, 'entry', rig.now)
    assert reply['state'] == 'queued', reply
    assert 'filled' in rig.tick(1.)['results']
    position_id = reply['request_id']
    [(chain, mint, pool, at)] = rig.q('SELECT network_id,mint,pool,filled_at FROM orders WHERE order_id=?', position_id)
    reconcile(tools, rig.now)
    return position_id, dict(network=chain, mint=mint, pool=pool, filled_at=at)


@pytest.mark.parametrize('invalid_position', [None, []])
def test_private_investor_exit_requires_frozen_position(tmp_path, monkeypatch, invalid_position):
    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    order_id, position = open_position(rig, tools)
    decision = reserve(tools, now=rig.now, thesis_seq=2, order_id=order_id, position=position)
    assert decision['state'] == 'reserved', decision
    result = j(P._paper_exit(tools, order_id, 'Reviewed conviction loss', invest_auth=decision['decision_id'],
                             expected_position=invalid_position))
    assert result == {'state': 'refused', 'reason': 'invest_position_required'}
    assert [row[1] for row in request_rows(tools)] == ['order']


@pytest.mark.parametrize('pricing_now', [False, True])
def test_sell_acceptance_and_close_use_the_exact_position(tmp_path, monkeypatch, pricing_now):
    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    order_id, position = open_position(rig, tools)
    decision = reserve(tools, now=rig.now, thesis_seq=2, order_id=order_id, position=position)
    assert decision['state'] == 'reserved', decision
    did = decision['decision_id']
    queued = j(P._paper_exit(tools, order_id, 'Reviewed conviction loss', invest_auth=did, expected_position=position))
    assert queued['state'] == 'queued', queued
    request_id = queued['request_id']
    [[_, kind, _, _, rid, raw]] = [row for row in request_rows(tools) if row[0] == request_id]
    assert (kind, rid) == ('exit', order_id)
    detail = json.loads(raw)
    assert detail['book_id'] == BOOK and detail['expected_position'] == position and detail['invest_auth_id'] == did

    rig.market.status = 200 if pricing_now else 503
    rig.tick(1.)
    reconcile(tools, rig.now)
    states = auth_states(tools, did)
    assert rig.q('SELECT outcome FROM request_outcomes WHERE request_id=?', request_id) == [('accepted',)]
    if not pricing_now:
        assert rig.q('SELECT state FROM orders WHERE order_id=?', order_id) == [('open',)]
        assert states[-1] == ('accepted', request_id, 'exit_accepted_unpriced')
        rig.market.status = 200
        rig.tick(1.)
        reconcile(tools, rig.now)
        states = auth_states(tools, did)
    assert [row[0] for row in states] == ['reserved', 'queued', 'accepted', 'closed']
    assert rig.q('SELECT state FROM orders WHERE order_id=?', order_id) == [('closed',)]


def test_filler_rejects_a_stale_frozen_position_even_after_queue_auth(tmp_path, monkeypatch):
    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    order_id, actual = open_position(rig, tools)
    stale = actual | {'filled_at': actual['filled_at'] - 1}
    decision = reserve(tools, now=rig.now, thesis_seq=2, order_id=order_id, position=stale)
    request_id = P._queued(tools, 'exit', invest_auth=decision['decision_id'], **exit_fields(order_id, stale))
    rig.tick(1.)
    assert rig.q('SELECT outcome,reason FROM request_outcomes WHERE request_id=?', request_id) == [('refused', 'position_changed')]
    assert rig.q('SELECT state,exit_requested_at FROM orders WHERE order_id=?', order_id) == [('open', None)]


def test_filler_refuses_second_bound_acceptance_for_already_requested_exit(tmp_path, monkeypatch):
    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    order_id, position = open_position(rig, tools)
    decision = reserve(tools, now=rig.now, thesis_seq=2, order_id=order_id, position=position)
    assert decision['state'] == 'reserved', decision
    queued = j(P._paper_exit(tools, order_id, 'First review', invest_auth=decision['decision_id'], expected_position=position))
    assert queued['state'] == 'queued', queued
    requests, _ = rig.f.requests()
    [first] = [row for row in requests if row['request_id'] == queued['request_id']]
    accepted_at = rig.now + 1.
    rig.f.take_exit_request(first, accepted_at)
    # Feed the filler a distinct, otherwise identical request while the first exit is still open.
    second = first | {'request_id': 'later-exit', 'reason': 'Second review'}
    rig.f.take_exit_request(second, accepted_at + 1.)
    assert rig.q("SELECT request_id,outcome,reason FROM request_outcomes WHERE kind='exit' ORDER BY at") == [
        (first['request_id'], 'accepted', None), ('later-exit', 'refused', 'position_not_open'),
    ]
    assert rig.q('SELECT state,exit_requested_at,exit_reason FROM orders WHERE order_id=?', order_id) == [
        ('open', accepted_at, 'requested:First review'),
    ]


def test_investor_gets_no_legacy_alert_or_close_wake(tmp_path, monkeypatch):
    rig, tools, _ = books(tmp_path, monkeypatch, binding_only=True)
    order_id, _ = open_position(rig, tools)
    with closing(sqlite3.connect(tools.cfg['ledger_db'])) as conn, conn:
        conn.execute('INSERT INTO marks(order_id,at,price_usd,value_usd) VALUES(?,?,?,?)', (order_id, rig.now, .5, 50.))
    inv = FakeSeat(tmp_path, role=ROLE, now=rig.now, ledger_db=tools.cfg['ledger_db'], ledger_epoch=BOOK)
    control = FakeSeat(tmp_path, role='judge_gpt', now=rig.now, ledger_db=tools.cfg['ledger_db'], ledger_epoch=BOOK)
    try:
        assert ROLE in P.ORDER_ROLES
        assert WK.source(inv, True) is None
        assert WK.source(control, True)['type'] == 'position_alert'
        with closing(sqlite3.connect(tools.cfg['ledger_db'])) as conn, conn:
            conn.execute("UPDATE orders SET state='closed',closed_at=?,exit_reason='test close' WHERE order_id=?", (rig.now, order_id))
        assert WK.source(inv, False) is None
        assert WK.source(control, False)['type'] == 'order_closed'
    finally:
        inv.office.close()
        control.office.close()
