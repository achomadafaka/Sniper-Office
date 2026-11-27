"""Paper Omo learns from settled orders using its existing full decision wake."""
from contextlib import closing
import json
import sqlite3

import pytest

from sniper_office.desk import filler, paper
from sniper_office.services import omo_close_reviews, omo_pipeline
from sniper_office.services.omo_runtime import Runtime, bounded_prompt
from test_desk_plugin import NOW, desk, seat, ticket
from test_rug_rails import PLAN, j

BOOK = 'omo-1'
CANDIDATE = dict(symbol='X', model_symbol='X', network='solana', mint='mint_a',
                 pool='pool_a', ticket_id='a')
VERDICT = dict(symbol='X', call='buying', reason='buyers lead')


def make_runtime(tmp_path, monkeypatch):
    ledger = tmp_path / 'ledger.db'
    with closing(filler.open_ledger(ledger)):
        pass
    trader = seat(tmp_path, monkeypatch, role='omo')
    config = dict(trader.cfg, office_db=trader.db_path, actor=trader.actor,
                  role='omo', ledger_epoch=BOOK, ledger_db=str(ledger),
                  desk_db=desk(tmp_path / 'desk.db', [ticket('a', 5)]))
    target = tmp_path / 'paper.json'
    target.write_text(json.dumps(config))
    return Runtime(dict(paper_seat_config=target, model_seat=dict(actor='omo_trial')),
                   clock=lambda: NOW), ledger


def insert_order(ledger, order, *, book=BOOK, state='closed', net=-2, at=NOW-120, voided=None):
    closed = state == 'closed'
    with closing(sqlite3.connect(ledger)) as conn, conn:
        conn.execute(
            """INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,requested_at,filled_at,
                                 closed_at,spend_usd,exit_usd,costs_usd,exit_reason,exit_fill_kind,exit_proof,voided_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order, book, 'ep', 'solana', 'mint-' + order, 'pool-' + order, state, NOW-360, NOW-350,
             at if closed else None, 25, 26 + net if closed else None, 1,
             'sl' if closed else None, 'priced_at_trigger_fetch' if closed else None,
             json.dumps(dict(state='known', price_usd=.001, exit_at=at, rail='sl')) if closed else None,
             voided))


def result_row(order, cause='the bid failed at the exit', change='check that the bid holds'):
    return dict(order_id=order, cause=cause, change=change)


def cycle(conn, runtime, reason, *, stalk=False):
    return omo_pipeline.cycle(
        conn, gather=lambda _: dict(candidates=[dict(CANDIDATE)]),
        reason=reason,
        place=lambda *_: j(paper.paper_order(runtime._seat(), 'a', **PLAN)),
        close_review_seat=runtime._seat, clock=lambda: NOW, stalk=stalk, charts=False)


def reviews(ledger):
    with closing(sqlite3.connect(ledger)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='order_reviews'").fetchone():
            return []
        return conn.execute("SELECT order_id,role,cause,change FROM order_reviews ORDER BY order_id").fetchall()


def test_full_look_reviews_wins_flat_and_losses_once_before_its_order(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    insert_order(ledger, 'loss')
    insert_order(ledger, 'winner', net=3)
    insert_order(ledger, 'flat', net=0)
    insert_order(ledger, 'open', state='open')
    insert_order(ledger, 'future', net=3, at=NOW+1)
    insert_order(ledger, 'void', voided=NOW-20)
    insert_order(ledger, 'foreign', book='scalp-1')
    with closing(paper.own(runtime._seat())) as office, office:
        office.execute("""INSERT INTO desk_paper_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       ('loss', 'order', 'ep', runtime.paper_actor, 0, NOW-360, 'old', 'solana',
                        'mint-loss', 'pool-loss', None, 'entry', json.dumps(dict(
                            book_id=BOOK, plan=dict(thesis='real earlier thesis', disproof='lost bid')))))
    assert j(paper.paper_order(runtime._seat(), 'a', **PLAN))['reason'] == 'review_pending'
    calls = []

    def model(_, package):
        sent = json.loads(bounded_prompt(package)).get('close_review_facts', [])
        calls.append(sent)
        return dict(text=json.dumps(dict(verdicts=[VERDICT], close_reviews=[
            result_row('loss'), result_row('winner'), result_row('flat'),
            result_row('void'), result_row('foreign'),
        ])))

    with closing(sqlite3.connect(':memory:')) as journal:
        first = cycle(journal, runtime, model)
        assert first['orders'][0]['state'] == 'queued', first
        second = cycle(journal, runtime, model)
    assert {row['order_id']: row['net_usd'] for row in calls[0]} == {'loss': -2, 'winner': 3, 'flat': 0}
    assert calls[0][0]['entry_thesis'] == 'real earlier thesis'
    assert calls[0][0]['exit_proof']['price_usd'] == .001
    assert calls[1] == []
    assert first['close_reviews']['recorded'] == 3
    assert second['close_reviews']['pending'] == 0
    assert [row[:2] for row in reviews(ledger)] == [('flat', 'omo'), ('loss', 'omo'), ('winner', 'omo')]


@pytest.mark.parametrize('sidecar', [
    'bad',
    [dict(order_id='loss', cause=['wrong'], change='check bid')],
    [dict(result_row('loss'), extra=dict(scores=[float('inf')]))],
])
def test_bad_review_field_does_not_retry_or_steer_orders(tmp_path, monkeypatch, sidecar):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    runtime.paper['review_gate'] = False
    insert_order(ledger, 'loss')
    calls = []

    def model(_, package):
        calls.append(package)
        return dict(text=json.dumps(dict(verdicts=[VERDICT], close_reviews=sidecar)))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = cycle(journal, runtime, model)
    assert len(calls) == 1 and report['orders'][0]['state'] == 'queued', report
    assert report['close_reviews']['missing'] == 1
    assert report['close_reviews']['recorded'] == 0
    assert not reviews(ledger)


@pytest.mark.parametrize('update,reason', [
    ('UPDATE orders SET voided_at=? WHERE order_id=?', 'order_voided'),
    ('UPDATE orders SET closed_at=? WHERE order_id=?', 'order_close_changed'),
])
def test_invalidated_snapshot_cannot_write_review(tmp_path, monkeypatch, update, reason):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    insert_order(ledger, 'loss')
    calls = []

    def model(_, package):
        calls.append(package)
        with closing(sqlite3.connect(ledger)) as conn, conn:
            conn.execute(update, (NOW-10, 'loss'))
        return dict(text=json.dumps(dict(verdicts=[], close_reviews=[result_row('loss')])))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = cycle(journal, runtime, model)
    assert len(calls) == 1
    assert report['close_reviews']['results'] == [{'order_id': 'loss', 'state': 'refused', 'reason': reason}]
    assert not reviews(ledger)


def test_review_writer_refuses_a_voided_order_even_via_manual_tool(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    insert_order(ledger, 'void', voided=NOW-10)
    denied = j(paper.order_review(runtime._seat(), 'void', 'seen', 'watch the bid'))
    assert denied.get('reason') == 'order_voided', denied
    assert not reviews(ledger)


@pytest.mark.parametrize(('update', 'values'), [
    pytest.param('spend_usd=?', (float('inf'),), id='infinite-spend'),
    pytest.param('spend_usd=?,costs_usd=?', (1.79e308, 1.79e308), id='net-overflow'),
    pytest.param('order_id=order_id || ?', (' ',), id='trailing-whitespace'),
    pytest.param('order_id=? || order_id', ('\u2003',), id='unicode-whitespace'),
    pytest.param('order_id=? || order_id', ('x' * 128,), id='oversized-id'),
    pytest.param('order_id=CAST(order_id AS BLOB)', (), id='blob-id'),
    pytest.param("order_id=CAST(x'80' || order_id AS TEXT)", (), id='invalid-utf8'),
])
def test_malformed_older_closes_do_not_consume_the_review_batch(tmp_path, monkeypatch, update, values):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    for i in range(omo_close_reviews.MAX_BATCH):
        insert_order(ledger, f'old-{i}', at=NOW-300)
        with closing(sqlite3.connect(ledger)) as conn, conn:
            conn.execute(f'UPDATE orders SET {update} WHERE order_id=?', (*values, f'old-{i}'))
    insert_order(ledger, 'valid-later')
    _, facts, receipt = omo_close_reviews.prepare(runtime._seat, NOW)
    assert [row['order_id'] for row in facts] == ['valid-later']
    assert receipt['pending'] == receipt['selected'] == 1


def test_budget_omitted_review_cannot_be_recorded_without_evidence(tmp_path, monkeypatch):
    from sniper_office.services import omo_runtime

    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    insert_order(ledger, 'loss')
    calls = []

    def model(_, package):
        without_reviews = dict(package, close_review_facts=[])
        baseline_size = len(bounded_prompt(without_reviews).encode())
        monkeypatch.setattr(omo_runtime, 'PROMPT_BYTES', baseline_size + 2)
        dropped = []
        assert 'close_review_facts' not in json.loads(bounded_prompt(package, dropped=dropped))
        assert 'close_review_facts' in dropped
        calls.append(dropped)
        return dict(text=json.dumps(dict(verdicts=[], close_reviews=[result_row('loss')])),
                    model_usage=dict(prompt_dropped_fields=dropped))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = cycle(journal, runtime, model)
    assert len(calls) == 1
    assert report['close_reviews']['reason'] == 'prompt_budget'
    assert report['close_reviews']['missing'] == 1
    assert not reviews(ledger)


def test_stalk_call_neither_reads_nor_records_unsolicited_review(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    insert_order(ledger, 'loss')

    def model(_, package):
        assert not package.get('close_review_facts')
        return dict(text=json.dumps(dict(verdicts=[dict(symbol='X', call='pass')],
                                         close_reviews=[result_row('loss')])))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = cycle(journal, runtime, model, stalk=True)
    assert report['state'] == 'completed' and 'close_reviews' not in report
    assert not reviews(ledger)


def test_first_review_wins_when_written_during_model_wake(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    insert_order(ledger, 'loss')

    def model(_, package):
        assert package['close_review_facts'][0]['order_id'] == 'loss'
        assert j(paper.order_review(runtime._seat(), 'loss', 'first', 'already done'))['state'] == 'recorded'
        return dict(text=json.dumps(dict(verdicts=[], close_reviews=[result_row('loss')])))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = cycle(journal, runtime, model)
    assert report['close_reviews']['results'] == [
        {'order_id': 'loss', 'state': 'known', 'reason': None}]
    assert reviews(ledger) == [('loss', 'omo', 'first', 'already done')]
