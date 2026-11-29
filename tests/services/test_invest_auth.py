"""Paper authorization recovery across three independently committed databases."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3

import pytest

from sniper_office.services import invest_auth as A, invest_thesis as T
from sniper_office.desk import filler, paper


NOW = 1_795_950_000.0
MINT = '0x' + 'aB' * 20
POOL = '0x' + 'cD' * 20
OTHER = '0x' + 'eF' * 20
POSITION = dict(network='base', mint=MINT, pool=POOL, filled_at=NOW - 10)


def fields(op='buy', **updates):
    defaults = dict(actor_id='investor', epoch_id='office-epoch', incarnation=3, book_id='omo-invest',
                    network='base', mint=MINT, pool=POOL, thesis_seq=1, strategy='investment')
    if op == 'buy':
        defaults.update(ticket_id='exact-ticket',
                        basis=dict(material_supporting_claims=['C1'], bull_at=dict(implied_token_price=2, mcap_usd=10)))
    else:
        defaults.update(order_id='old-order', position=POSITION)
    return defaults | updates


def reserve(conn, op='buy', *, key='owner-key', now=NOW, recheck=lambda conn, now: None, **updates):
    return A.reserve(conn, idempotency_key=key, op=op, now=now, recheck=recheck, **fields(op, **updates))


def checking(op='buy', **updates):
    selected = ('actor_id', 'epoch_id', 'incarnation', 'book_id', 'network', 'mint', 'pool',
                'ticket_id', 'order_id', 'position')
    return dict(kind='order' if op == 'buy' else 'exit', now=NOW, **{key: fields(op).get(key) for key in selected}) | updates


@pytest.fixture
def dbs(tmp_path):
    paths = {name: tmp_path / (name + '.db') for name in ('journal', 'office', 'ledger')}
    for key, schema in [('office', paper.SCHEMA), ('ledger', filler.SCHEMA)]:
        with closing(sqlite3.connect(paths[key])) as conn, conn:
            conn.executescript(schema)
    return paths


def observe(dbs, journal, now, **scope):
    with closing(sqlite3.connect(dbs['office'].as_uri() + '?mode=ro', uri=True)) as office:
        with closing(sqlite3.connect(dbs['ledger'].as_uri() + '?mode=ro', uri=True)) as ledger:
            return A.reconcile(journal, office, ledger, now, **scope)


def queued(dbs, entry, request_id='request-1', **overrides):
    decision = entry['decision']
    buy = decision['op'] == 'buy'
    detail = dict(invest_auth_id=entry['decision_id'], book_id=decision['book_id'])
    if not buy:
        detail['expected_position'] = decision['position']
    row = dict(request_id=request_id, kind='order' if buy else 'exit', epoch_id=decision['epoch_id'],
               actor_id=decision['actor_id'], incarnation=decision['incarnation'], at=NOW + 1,
               ticket_id=decision['ticket_id'] if buy else None,
               network_id=decision['network'] if buy else None, mint=decision['mint'] if buy else None,
               pool=decision['pool'] if buy else None, order_id=None if buy else decision['order_id'],
               reason='paper rationale', detail_json=json.dumps(detail))
    row.update(overrides)
    with closing(sqlite3.connect(dbs['office'])) as conn, conn:
        conn.execute('INSERT INTO desk_paper_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', tuple(row.values()))
    return request_id


def ledger_order(dbs, *, order_id, book_id='omo-invest', epoch_id='office-epoch', pool=POOL,
                 state='open', filled_at=NOW + 2, exit_requested_at=None, voided_at=None):
    with closing(sqlite3.connect(dbs['ledger'])) as conn, conn:
        conn.execute('''INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,requested_at,
                                           filled_at,exit_requested_at,voided_at)
                        VALUES(?,?,?,'base',?,?,?,?,?,?,?)''',
                     (order_id, book_id, epoch_id, MINT, pool, state, filled_at - 1, filled_at, exit_requested_at, voided_at))


def outcome(dbs, request_id, kind, state, at, reason=None):
    with closing(sqlite3.connect(dbs['ledger'])) as conn, conn:
        conn.execute('INSERT INTO request_outcomes VALUES(?,?,?,?,?)', (request_id, kind, state, reason, at))


def test_idempotency_key_and_digest(dbs):
    calls = []
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        first = reserve(journal, recheck=lambda conn, now: calls.append(now))
        assert first['state'] == 'reserved'
        assert reserve(journal, mint=MINT.lower(), pool=POOL.lower(), ticket_id='refetched-ticket') == first
        assert reserve(journal, ticket_id=None) == first
        assert A.by_key(journal, 'owner-key') == A.get(journal, first['decision_id']) == first
        assert reserve(journal, pool=OTHER)['reason'] == 'idempotency_key_reused'
        assert reserve(journal, epoch_id='next-office')['reason'] == 'idempotency_key_reused'
        assert reserve(journal, incarnation=4)['reason'] == 'idempotency_key_reused'
        assert reserve(journal, key='second-key')['reason'] == 'decision_exists'
        assert reserve(journal, key='second-key', thesis_seq=2)['reason'] == 'buy_pending'
        assert calls == [NOW]


@pytest.mark.parametrize('op,changes', [
    ('buy', dict(actor_id='elsewhere')), ('buy', dict(epoch_id='next-epoch')), ('buy', dict(incarnation=4)),
    ('buy', dict(book_id='other-book')), ('buy', dict(network='bsc')), ('buy', dict(mint=OTHER)),
    ('buy', dict(pool=OTHER)), ('buy', dict(ticket_id='new-ticket')), ('buy', dict(kind='exit')),
    ('sell', dict(order_id='another-order')), ('sell', dict(position=dict(POSITION, filled_at=NOW))),
    ('sell', dict(position=dict(POSITION, pool=OTHER))),
])
def test_decision_bound_to_exact_request(dbs, op, changes):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        decision_id = reserve(journal, op)['decision_id']
        assert A.check(journal, decision_id, **checking(op)) is None
        assert A.check(journal, decision_id, **checking(op, **changes)) is not None
        assert A.check(journal, decision_id, **checking(op, now=NOW + 60)) is not None


def test_transition_cas_and_request_cannot_be_changed(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        decision_id = reserve(journal)['decision_id']
        assert A.advance(journal, decision_id, 'reserved', 'queued', request_id='req', now=NOW + 1)
        assert not A.advance(journal, decision_id, 'reserved', 'queued', request_id='req', now=NOW + 2)
        assert A.check(journal, decision_id, **checking()) is not None
        with pytest.raises(ValueError):
            A.advance(journal, decision_id, 'queued', 'closed', now=NOW + 2)
        with pytest.raises(ValueError):
            A.advance(journal, decision_id, 'queued', 'filled', request_id='new', now=NOW + 2)
        assert A.get(journal, decision_id)['request_id'] == 'req'


def test_reserved_refusal_requires_office_proof(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        with pytest.raises(ValueError, match='decision_office_proof_required'):
            A.advance(journal, entry['decision_id'], 'reserved', 'refused', now=NOW + 1)
        assert A.get(journal, entry['decision_id'])['state'] == 'reserved'


def test_cannot_refuse_unqueued_if_office_contains_a_mismatch(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal, closing(paper.ro(dbs['office'])) as office:
        entry = reserve(journal)
        queued(dbs, entry, incarnation=entry['decision']['incarnation'] + 1)
        assert A.refuse_unqueued(journal, office, entry['decision_id'], now=NOW + 1, reason='rug') is None
        assert A.get(journal, entry['decision_id'])['state'] == 'reserved'


def test_cannot_refuse_a_reservation_using_an_earlier_clock(dbs, monkeypatch):
    with closing(sqlite3.connect(dbs['journal'])) as journal, closing(paper.ro(dbs['office'])) as office:
        entry = reserve(journal)
        monkeypatch.setattr(A, '_snapshot', lambda conn: pytest.fail('read Office for a regressed refusal clock'))
        assert A.refuse_unqueued(journal, office, entry['decision_id'], now=NOW - 1, reason='rug') is None


def test_unqueued_refusal_reads_office_under_its_own_snapshot(dbs, monkeypatch):
    with closing(sqlite3.connect(dbs['journal'])) as journal, closing(paper.ro(dbs['office'])) as office:
        entry = reserve(journal)
        rows = A._office_rows

        def snapshot_read(conn, decision_id):
            assert conn is office and office.in_transaction and journal.in_transaction
            return rows(conn, decision_id)

        monkeypatch.setattr(A, '_office_rows', snapshot_read)
        assert A.refuse_unqueued(journal, office, entry['decision_id'], now=NOW + 1, reason='rug')['state'] == 'refused'
        assert not office.in_transaction and not journal.in_transaction


@pytest.mark.parametrize('op', ['buy', 'sell'])
def test_overdue_reservations_still_require_evidence_before_replacement(dbs, op):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal, op)
        boundary = entry['decision']['expires_at'] + A.EXPIRY_GRACE_S
        assert reserve(journal, op, key='second-key', thesis_seq=2, now=boundary)['reason'] == op + '_pending'
        assert reserve(journal, op, key='second-key', thesis_seq=2, now=boundary + 1)['reason'] == op + '_reconcile_required'
        assert A.get(journal, entry['decision_id'])['state'] == 'reserved'


def test_actor_reconcile_limits_owner_and_book(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        own = reserve(journal)
        foreign = reserve(journal, key='foreign', mint=OTHER, actor_id='another')
        # Keep the same actor on an injected legacy non-Investor decision to distinguish both filters.
        with journal:
            columns = A._DECISION_FIELDS
            selected = ['?' if name in ('decision_id', 'idempotency_key', 'book_id', 'thesis_seq') else name for name in columns]
            journal.execute(f'''INSERT INTO invest_decisions ({','.join(columns)})
                SELECT {','.join(selected)} FROM invest_decisions WHERE decision_id=?''',
                            ('legacy', 'other-book-key', 'other-book', 2, own['decision_id']))
            journal.execute("INSERT INTO invest_decision_states VALUES('legacy',1,'reserved',NULL,?,NULL)", (NOW,))
        assert observe(dbs, journal, NOW + 91, actor_id='investor')['advanced'] == 1
        assert A.get(journal, own['decision_id'])['state'] == 'expired'
        assert A.get(journal, foreign['decision_id'])['state'] == A.get(journal, 'legacy')['state'] == 'reserved'


def test_advance_refuses_a_regressed_clock(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        decision_id = reserve(journal)['decision_id']
        assert A.advance(journal, decision_id, 'reserved', 'queued', request_id='req', now=NOW + 2)
        with pytest.raises(ValueError, match='decision_clock_regressed'):
            A.advance(journal, decision_id, 'queued', 'filled', now=NOW + 1)
        assert A.get(journal, decision_id)['state'] == 'queued'


def test_claim_expiring_before_buy_refuses_inside_reserve(dbs):
    doc = dict(readiness=dict(material_supporting_claims=['C1']),
               claims=[dict(id='C1', scope='subject', status='intact', importance='material',
                            review_by=NOW, topic='liquidity', citations=[
                                dict(about='coin', stance='supports', source_kind='web',
                                     observed_at=NOW - 40, retrieved_at=NOW - 12)])])
    assert T.readiness_claims_current(doc, NOW - 1)

    def recheck(conn, now):
        assert conn.in_transaction
        return None if T.readiness_claims_current(doc, now) else 'readiness_claim_expired'

    with closing(sqlite3.connect(dbs['journal'])) as journal:
        assert reserve(journal, recheck=recheck)['reason'] == 'readiness_claim_expired'
        assert A.by_key(journal, 'owner-key') is None


def test_crash_at_each_buy_commit_boundary_converges(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        first = reserve(journal)
        decision_id = first['decision_id']
        assert observe(dbs, journal, NOW + 1)['advanced'] == 0
        assert reserve(journal) == first
        request_id = queued(dbs, first)
        assert observe(dbs, journal, NOW + 2)['advanced'] == 1
        assert reserve(journal)['state'] == 'queued'
        ledger_order(dbs, order_id=request_id)
        outcome(dbs, request_id, 'order', 'filled', NOW + 2)
        assert observe(dbs, journal, NOW + 3)['advanced'] == 1
        assert observe(dbs, journal, NOW + 4)['advanced'] == 0
        assert A.get(journal, decision_id)['state'] == 'filled'
        basis = A.position_basis(journal, request_id)
        assert basis['seq'] == 1 and basis['strategy'] == 'investment'
        assert basis['material_supporting_claims'] == ['C1'] and basis['bull_at']['implied_token_price'] == 2
        assert journal.execute('SELECT state FROM invest_decision_states ORDER BY seq').fetchall() == [
            ('reserved',), ('queued',), ('filled',),
        ]


def test_authorization_history_rejects_replace_delete_and_update(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        request_id = queued(dbs, entry)
        ledger_order(dbs, order_id=request_id)
        outcome(dbs, request_id, 'order', 'filled', NOW + 2)
        assert observe(dbs, journal, NOW + 3)['advanced'] == 2
        journal.execute('PRAGMA recursive_triggers=OFF')
        for table, key in [('invest_decisions', 'decision_id'), ('invest_decision_states', 'seq'),
                           ('invest_position_basis', 'order_id')]:
            for sql in (f'UPDATE {table} SET {key}={key}', f'DELETE FROM {table}',
                        f'INSERT OR REPLACE INTO {table} SELECT * FROM {table}'):
                with pytest.raises(sqlite3.IntegrityError, match='append_only'):
                    journal.execute(sql)


@pytest.mark.parametrize('missing_db,table', [
    ('office', 'desk_paper_requests'), ('ledger', 'orders'), ('ledger', 'request_outcomes'), ('ledger', 'marks'),
])
def test_unreadable_db_is_not_absence(dbs, missing_db, table):
    with closing(sqlite3.connect(dbs[missing_db])) as conn:
        conn.execute(f'DROP TABLE {table}')
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        identifier = reserve(journal)['decision_id']
        assert observe(dbs, journal, NOW + 100)['state'] == 'unknown'
        assert A.get(journal, identifier)['state'] == 'reserved'


def test_snapshot_preserves_a_callers_preexisting_transaction(dbs):
    with closing(sqlite3.connect(dbs['office'])) as office:
        office.execute('BEGIN')
        with pytest.raises(sqlite3.OperationalError, match='upstream_snapshot_already_open'):
            with A._snapshot(office):
                pytest.fail('reconciliation must open its own fresh upstream snapshot')
        assert office.in_transaction
        office.rollback()


def test_upstream_error_rolls_back_journal_changes_made_during_reconcile(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        queued(dbs, entry)
        with closing(sqlite3.connect(dbs['office'])) as office, closing(sqlite3.connect(dbs['ledger'])) as ledger:
            def deny_outcome(operation, table, column, *_):
                if (operation, table, column) == (sqlite3.SQLITE_READ, 'request_outcomes', 'outcome'):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            ledger.set_authorizer(deny_outcome)
            assert A.reconcile(journal, office, ledger, NOW + 3)['state'] == 'unknown'
        assert journal.execute('SELECT state FROM invest_decision_states').fetchall() == [('reserved',)]


def test_expiry_gives_office_grace_and_is_serialized_with_the_queue(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        identifier = entry['decision_id']
        assert observe(dbs, journal, NOW + 90)['advanced'] == 0
        journal.execute('BEGIN IMMEDIATE')

        def concurrent_reconcile():
            with closing(sqlite3.connect(dbs['journal'], timeout=.05)) as other:
                return observe(dbs, other, NOW + 91)

        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(concurrent_reconcile).result(timeout=2)['state'] == 'unknown'
        queued(dbs, entry)
        journal.commit()
        assert observe(dbs, journal, NOW + 91)['advanced'] == 1
        assert A.get(journal, identifier)['state'] == 'queued'


def test_mismatched_office_incarnation_neither_advances_nor_expires(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        queued(dbs, entry, incarnation=entry['decision']['incarnation'] + 1)
        report = observe(dbs, journal, NOW + 91)
        assert report['state'] == 'known' and report['advanced'] == 0
        assert report['mismatches'][0]['reason'] == 'reconcile_mismatch'
        assert A.get(journal, entry['decision_id'])['state'] == 'reserved'


@pytest.mark.parametrize('field,wrong', [('network_id', 'bsc'), ('mint', OTHER), ('pool', OTHER)])
def test_reconcile_refuses_an_office_buy_with_the_wrong_scope(dbs, field, wrong):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        queued(dbs, entry, **{field: wrong})
        report = observe(dbs, journal, NOW + 91)
        assert report['advanced'] == 0
        assert report['mismatches'] == [
            dict(decision_id=entry['decision_id'], source='office', reason='reconcile_mismatch',
                 network='base', mint=MINT.lower(), pool=POOL.lower(), order_id=None, request_id=None),
        ]
        assert A.get(journal, entry['decision_id'])['state'] == 'reserved'


def test_reconcile_refuses_an_office_sell_with_a_different_frozen_position(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal, 'sell')
        queued(dbs, entry, detail_json=json.dumps(dict(
            invest_auth_id=entry['decision_id'], book_id='omo-invest',
            expected_position=dict(POSITION, filled_at=POSITION['filled_at'] + 1),
        )))
        report = observe(dbs, journal, NOW + 91)
        assert report['advanced'] == 0
        assert report['mismatches'][0]['source'] == 'office'
        assert A.get(journal, entry['decision_id'])['state'] == 'reserved'


@pytest.mark.parametrize('field,wrong', [('book_id', 'other-book'), ('voided_at', NOW + 2), ('epoch_id', 'previous-epoch')])
def test_reconcile_refuses_a_ledger_fill_outside_the_authorized_order(dbs, field, wrong):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        request_id = queued(dbs, entry)
        ledger_order(dbs, order_id=request_id, **{field: wrong})
        outcome(dbs, request_id, 'order', 'filled', NOW + 2)
        report = observe(dbs, journal, NOW + 3)
        assert report['advanced'] == 1
        assert report['mismatches'] == [
            dict(decision_id=entry['decision_id'], source='ledger', reason='reconcile_mismatch',
                 network='base', mint=MINT.lower(), pool=POOL.lower(), order_id=request_id, request_id=request_id),
        ]
        assert A.get(journal, entry['decision_id'])['state'] == 'queued'
        assert A.position_basis(journal, request_id) is None


def test_reconcile_refuses_a_different_office_request_after_queue_link(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        identifier = entry['decision_id']
        assert A.advance(journal, identifier, 'reserved', 'queued', now=NOW + 1, request_id='bound-request')
        request_id = queued(dbs, entry, request_id='other-request')
        ledger_order(dbs, order_id=request_id)
        outcome(dbs, request_id, 'order', 'filled', NOW + 2)
        report = observe(dbs, journal, NOW + 3)
        assert report['advanced'] == 0
        assert report['mismatches'][0]['source'] == 'office'
        assert A.get(journal, identifier)['request_id'] == 'bound-request'
        assert A.position_basis(journal, request_id) is None


def test_reconcile_refuses_a_journal_entry_from_the_future(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal, now=NOW + 10)
        request_id = queued(dbs, entry)
        report = observe(dbs, journal, NOW + 1)
        assert report['state'] == 'known' and report['advanced'] == 0
        assert report['mismatches'][0]['source'] == 'office'
        assert A.get(journal, entry['decision_id'])['request_id'] is None
        assert observe(dbs, journal, NOW + 10)['advanced'] == 1
        assert A.get(journal, entry['decision_id'])['request_id'] == request_id


def test_reconcile_refuses_a_ledger_outcome_from_the_future(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        request_id = queued(dbs, entry)
        ledger_order(dbs, order_id=request_id, filled_at=NOW + 4)
        outcome(dbs, request_id, 'order', 'filled', NOW + 4)
        report = observe(dbs, journal, NOW + 3)
        assert report['advanced'] == 1
        assert report['mismatches'][0]['source'] == 'ledger'
        assert A.get(journal, entry['decision_id'])['state'] == 'queued'
        assert A.position_basis(journal, request_id) is None
        assert observe(dbs, journal, NOW + 4)['advanced'] == 1
        assert A.get(journal, entry['decision_id'])['state'] == 'filled'


def test_json_authorization_and_ledger_fill_must_agree_with_their_exact_receipts(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        duplicate = '{"invest_auth_id":"' + entry['decision_id'] + '","invest_auth_id":"other","book_id":"omo-invest"}'
        request_id = queued(dbs, entry, detail_json=duplicate)
        assert observe(dbs, journal, NOW + 3)['mismatches'][0]['source'] == 'office'
        assert A.get(journal, entry['decision_id'])['state'] == 'reserved'
        with closing(sqlite3.connect(dbs['office'])) as office, office:
            office.execute('UPDATE desk_paper_requests SET detail_json=? WHERE request_id=?', (
                json.dumps(dict(invest_auth_id=entry['decision_id'], book_id='omo-invest')), request_id,
            ))
        ledger_order(dbs, order_id=request_id, filled_at=NOW + 2)
        outcome(dbs, request_id, 'order', 'filled', NOW + 1)
        assert observe(dbs, journal, NOW + 3)['mismatches'][0]['source'] == 'ledger'
        assert A.get(journal, entry['decision_id'])['state'] == 'queued'


def test_sell_crash_recovery_distinguishes_unpriced_acceptance_from_close(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal, 'sell')
        identifier = entry['decision_id']
        request_id = queued(dbs, entry)
        # The position was filled under an earlier Office epoch.
        ledger_order(dbs, order_id='old-order', epoch_id='old-epoch', filled_at=POSITION['filled_at'],
                     exit_requested_at=NOW + 2)
        outcome(dbs, request_id, 'exit', 'accepted', NOW + 2)
        report = observe(dbs, journal, NOW + 3)
        assert report['exit_accepted_unpriced'] == [identifier]
        assert A.get(journal, identifier)['state'] == 'accepted'
        with closing(sqlite3.connect(dbs['ledger'])) as conn, conn:
            conn.execute("UPDATE orders SET state='closed',closed_at=?,exit_reason='requested' WHERE order_id='old-order'", (NOW + 4,))
        assert observe(dbs, journal, NOW + 5)['advanced'] == 1
        assert A.get(journal, identifier)['state'] == 'closed'
        assert reserve(journal, 'sell', key='later-key', thesis_seq=2, now=NOW + 5)['reason'] == 'position_not_open'


@pytest.mark.parametrize('closed_at', [None, NOW + 1, NOW + 4])
def test_reconcile_will_not_confirm_close_outside_its_ledger_time_window(dbs, closed_at):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal, 'sell')
        request_id = queued(dbs, entry)
        ledger_order(dbs, order_id='old-order', state='closed', filled_at=POSITION['filled_at'], exit_requested_at=NOW + 2)
        with closing(sqlite3.connect(dbs['ledger'])) as conn, conn:
            conn.execute("UPDATE orders SET closed_at=? WHERE order_id='old-order'", (closed_at,))
        outcome(dbs, request_id, 'exit', 'accepted', NOW + 2)
        report = observe(dbs, journal, NOW + 3)
        assert report['mismatches'][0]['source'] == 'ledger'
        assert A.get(journal, entry['decision_id'])['state'] == 'accepted'


@pytest.mark.parametrize('invalid', ['position', 'before_decision', 'future_fill', 'closed'])
def test_exit_only_basis_refuses_mismatched_position_time_or_state(dbs, invalid):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal)
        order_id = queued(dbs, entry)
        assert A.advance(journal, entry['decision_id'], 'reserved', 'queued', request_id=order_id, now=NOW + 1)
        filled = {'before_decision': NOW - 1, 'future_fill': NOW + 5}.get(invalid, NOW + 2)
        ledger_order(dbs, order_id=order_id, filled_at=filled, state='closed' if invalid == 'closed' else 'open')
        outcome(dbs, order_id, 'order', 'filled', filled)
        with closing(paper.ro(dbs['ledger'])) as ledger:
            expected = dict(POSITION, filled_at=filled + 1 if invalid == 'position' else filled)
            assert A.proven_open_entry_basis(journal, ledger, actor_id='investor', order_id=order_id,
                                             expected_position=expected, now=NOW + 4) is None


def test_superseded_acceptance_cannot_close_another_exit_decision(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        entry = reserve(journal, 'sell')
        identifier = entry['decision_id']
        request_id = queued(dbs, entry)
        ledger_order(dbs, order_id='old-order', filled_at=POSITION['filled_at'], exit_requested_at=NOW + 1)
        outcome(dbs, request_id, 'exit', 'accepted', NOW + 2)
        report = observe(dbs, journal, NOW + 3)
        assert report['mismatches'][0]['reason'] == 'reconcile_mismatch'
        assert A.get(journal, identifier)['state'] == 'queued'


@pytest.mark.parametrize('previous', ['expired', 'refused'])
def test_sell_retries_require_terminal_evidence_and_a_new_thesis(dbs, previous):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        first = reserve(journal, 'sell')
        assert reserve(journal, 'sell', key='retry-key', thesis_seq=2)['reason'] == 'sell_pending'
        if previous == 'refused':
            request_id = queued(dbs, first)
            outcome(dbs, request_id, 'exit', 'refused', NOW + 2, 'position_changed')
        assert observe(dbs, journal, NOW + 91)['state'] == 'known'
        assert A.get(journal, first['decision_id'])['state'] == previous
        assert reserve(journal, 'sell', key='retry-key', now=NOW + 92)['reason'] == 'decision_exists'
        assert reserve(journal, 'sell', key='retry-key', thesis_seq=2, now=NOW + 92)['state'] == 'reserved'


def test_sell_retry_cannot_go_back_to_a_preceding_thesis_after_expiry(dbs):
    with closing(sqlite3.connect(dbs['journal'])) as journal:
        initial = reserve(journal, 'sell', thesis_seq=3)
        assert observe(dbs, journal, NOW + 91)['advanced'] == 1
        assert A.get(journal, initial['decision_id'])['state'] == 'expired'
        older = reserve(journal, 'sell', key='retry', thesis_seq=2, now=NOW + 92)
        assert older == {'state': 'refused', 'reason': 'decision_exists'}
        assert reserve(journal, 'sell', key='retry', thesis_seq=4, now=NOW + 92)['state'] == 'reserved'
