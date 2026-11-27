"""Existing Omo wakes review exact open positions and can queue ordinary paper exits."""
from contextlib import closing
from importlib import import_module
import json
import sqlite3

import pytest

from sniper_office.desk import filler, paper
from sniper_office.services import omo_pipeline
from sniper_office.services.omo_runtime import bounded_prompt
from test_desk_plugin import NOW
from test_omo_close_reviews import CANDIDATE, VERDICT, insert_order, make_runtime

HELD = dict(symbol='HELD', model_symbol='HELD', network='solana', mint='mint-held', pool='pool-held')


def hold_reviews():
    return import_module('sniper_office.services.omo_hold_reviews')


def position_answer(order_id='held', call='hold', closer='target', **fields):
    return dict(dict(order_id=order_id, call=call, closer=closer, reason='the bid is still there',
                     edge='intact', comparison='entry flow is unavailable, latest buy volume is unknown'), **fields)


def seed_order(ledger, order_id='held', *, price=.017, **kwargs):
    insert_order(ledger, order_id, state='open', **kwargs)
    with closing(sqlite3.connect(ledger)) as conn, conn:
        conn.execute('UPDATE orders SET entry_price_usd=.01 WHERE order_id=?', (order_id,))
        conn.execute('INSERT INTO marks(order_id,at,price_usd) VALUES(?,?,?)', (order_id, NOW - 8, price))
        conn.execute('INSERT INTO marks(order_id,at,price_usd) VALUES(?,?,?)', (order_id, NOW + 1, .03))


def seed_history(journal, runtime):
    journal.executescript(omo_pipeline.SCHEMA)
    def record(cycle_id, request_id, identity, target):
        payload = dict(id=cycle_id, at=NOW - 360, completed_at=NOW - 350, state='completed',
                       orders=[dict(network='solana', mint='mint-held', request_id=request_id, state='queued')],
                       verdicts=[dict(identity, status='buying', reason='earlier evidence',
                                      invalidation='we lose the bid',
                                      my_thesis=dict(state='valid', horizon_min=240, target_price_usd=target,
                                                     target_basis='peer value', stop_price_usd=.008))])
        journal.execute('INSERT INTO cycles(id,at,payload) VALUES(?,?,?)', (cycle_id, NOW - 360, json.dumps(payload)))
    record(1, 'held', HELD, .02)
    record(2, 'different-request', HELD, .09)
    record(3, 'held', dict(HELD, pool='wrong-pool'), .9)
    with closing(paper.own(runtime._seat())) as office, office:
        office.execute('''INSERT INTO desk_paper_requests
            (request_id,kind,epoch_id,actor_id,incarnation,at,network_id,mint,pool,reason,detail_json)
             VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            ('held', 'order', 'ep', runtime.paper_actor, 0, NOW - 360, 'solana', 'mint-held', 'pool-held',
             'entry', json.dumps(dict(book_id='omo-1', pipeline=dict(cycle_id='1'),
                                      plan=dict(disproof='exits on losing the bid')))))


def run_cycle(journal, runtime, model, *, stalk=False, candidates=(HELD, CANDIDATE), place=None):
    def gather(_):
        data = dict(candidates=[dict(row) for row in candidates])
        if stalk:
            data['follow_up'] = dict(state='stalking')
        return data
    return omo_pipeline.cycle(journal, gather=gather, reason=model, charts=False, clock=lambda: NOW,
                              hold_review_seat=runtime._seat, stalk=stalk, place=place or (lambda *_: None))


def exit_rows(runtime):
    with closing(paper.ro(runtime.paper['office_db'])) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='desk_paper_requests'").fetchone():
            return []
        return conn.execute("SELECT order_id FROM desk_paper_requests WHERE kind='exit'").fetchall()


def test_position_facts_use_exact_entry_order_and_nonfuture_latest_mark(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    seed_order(ledger, 'legacy', price=None)
    seed_order(ledger, 'foreign', book='scalp-1')
    seed_order(ledger, 'voided', voided=NOW - 2)
    with closing(sqlite3.connect(':memory:')) as journal:
        seed_history(journal, runtime)
        _, facts, receipt = hold_reviews().prepare(journal, runtime._seat, NOW)
    by_id = {row['order_id']: row for row in facts}
    assert set(by_id) == {'held', 'legacy'} and receipt['held'] == 2
    held = by_id['held']
    assert held['target_price_usd'] == .02 and held['stop_price_usd'] == .008
    assert held['horizon_min'] == 240 and held['invalidation'] == 'exits on losing the bid'
    assert (held['mark_price_usd'], held['mark_at'], held['closer']) == (.017, NOW - 8, 'target')
    prior = by_id['legacy']
    assert all(prior[key] is None for key in ('target_price_usd', 'stop_price_usd', 'horizon_min', 'mark_price_usd'))
    assert prior['mark_at'] == NOW - 8 and prior['closer'] == 'unknown'


def test_held_mint_is_hold_or_sell_never_pass_or_buy(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    seed_order(ledger, 'off-board')
    buys = []
    calls = []

    def model(_, package):
        prompt = json.loads(bounded_prompt(package))
        assert next(iter(prompt)) == 'held_positions'
        calls.append(prompt['held_positions'])
        return dict(text=json.dumps(dict(verdicts=[dict(symbol='HELD', call='buying', reason='add'), VERDICT],
                                         position_reviews=[position_answer(closer='unknown', symbol='HELD'),
                                                           position_answer('off-board', 'sell', 'unknown', horizon=15)])))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, model, place=lambda c, *_: buys.append(c['symbol']) or dict(state='queued'))
    assert report['state'] == 'completed' and len(calls) == 1
    assert {row['order_id'] for row in calls[0]} == {'held', 'off-board'}
    assert buys == ['X']
    assert {(row.get('order_id'), row['status']) for row in report['verdicts']} == {
        (None, 'buying'), ('held', 'hold'), ('off-board', 'sell')}
    assert exit_rows(runtime) == [('off-board',)]


def test_held_review_rejections_are_receipted_and_raw_preview_stays_in_journal(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    seed_order(ledger, 'other')
    reviews = [position_answer('unknown', 'sell'), position_answer('held', 'sell', edge='LOST'),
               position_answer('other', 'sell', comparison='', notes='é' * 5000)]
    path = tmp_path / 'review-journal.db'

    with closing(sqlite3.connect(path)) as journal:
        report = run_cycle(journal, runtime, lambda *_: dict(text=json.dumps(dict(verdicts=[], position_reviews=reviews))),
                           candidates=())
        stored = json.loads(journal.execute('SELECT payload FROM cycles WHERE id=?', (report['id'],)).fetchone()[0])
    receipt = stored['held_review_diagnostics']
    assert receipt['rejected'] == [
        dict(row=0, order_id='unknown', reason='unknown_order_id'),
        dict(row=1, order_id='held', reason='bad_edge'),
        dict(row=2, order_id='other', reason='missing_comparison'),
    ]
    assert receipt['raw_truncated'] and len(receipt['raw_preview'].encode()) == 4096
    assert '"order_id":"unknown"' in receipt['raw_preview']
    assert 'held_review_diagnostics' not in omo_pipeline.recent(path)['cycles'][0]
    assert report['held_reviews']['due_missing'] == 2 and exit_rows(runtime) == []


def test_missing_forecast_is_receipted_without_blocking_an_exact_sell(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    reply = dict(verdicts=[], position_reviews=[position_answer('held', 'sell', 'unknown')])
    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, lambda *_: dict(text=json.dumps(reply)), candidates=())
    result, = report['held_reviews']['results']
    assert result['forecast'] == dict(state='missing', reason='forecast_missing')
    assert result['exit']['state'] == 'queued' and exit_rows(runtime) == [('held',)]


def test_due_review_can_establish_a_cap_forecast_without_an_entry_thesis(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    proposal = dict(claim='liquidity supports a higher range', target_mcap_usd=30000,
                    target_basis='a comparable reached that cap', stop_price_usd=.008, horizon_min=60)

    def model(_, package):
        position, = package['held_positions']
        assert position['review_due'] and not position['has_forecast'] and position['entry_mcap_usd'] == 20000
        return dict(text=json.dumps(dict(verdicts=[], position_reviews=[position_answer(forecast=proposal)])))

    with closing(sqlite3.connect(':memory:')) as journal:
        seed_history(journal, runtime)
        doc = json.loads(journal.execute('SELECT payload FROM cycles WHERE id=1').fetchone()[0])
        doc['verdicts'][0].pop('my_thesis')
        doc['candidate_observations'] = [dict(HELD, held_entry_context=dict(at=doc['at'], price_usd=.01, market_cap_usd=20000))]
        journal.execute('UPDATE cycles SET payload=? WHERE id=1', (json.dumps(doc),))
        report = run_cycle(journal, runtime, model, candidates=())
    stored = report['held_reviews']['results'][0]['forecast']
    assert stored['state'] == 'recorded' and stored['value']['target_mcap_usd'] == 30000


@pytest.mark.parametrize('sidecar', [None, 'bad', [position_answer('other', 'sell')],
                                    [position_answer('held', 'sell'), position_answer('held', 'hold')],
                                    [position_answer('held', 'sell', extra=float('inf'))]])
def test_only_unique_well_formed_exact_id_can_exit(tmp_path, monkeypatch, sidecar):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)

    def model(*_):
        return dict(text=json.dumps(dict(verdicts=[dict(symbol='HELD', call='pass')], position_reviews=sidecar)))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, model, candidates=(HELD,))
    assert report['state'] == 'completed' and exit_rows(runtime) == []
    assert [(row['order_id'], row['status']) for row in report['verdicts']] == [('held', 'ungraded')]


@pytest.mark.parametrize('duplicate', ['call', 'order_id', 'sidecar', 'fenced_nonfinite', 'repeated_row', 'nonfinite_row', 'overflow_ancillary'])
def test_invalid_held_output_cannot_sell_or_interrupt_other_verdicts(tmp_path, monkeypatch, duplicate):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    seed_order(ledger, 'other')
    sell = json.dumps(position_answer('held', 'sell', 'unknown'))
    hold = json.dumps(position_answer('other', 'hold', 'unknown'))
    field = '"position_reviews":'
    if duplicate in ('call', 'fenced_nonfinite', 'repeated_row'):
        sell = sell.replace('"call": "sell"', '"call": "hold", "call": "sell"')
    if duplicate == 'order_id':
        sell = sell.replace('"order_id": "held"', '"order_id": "other", "order_id": "held"')
    prefix = field + '[],' if duplicate == 'sidecar' else ''
    if duplicate == 'fenced_nonfinite':
        sell = sell[:-1] + ', "forecast": {"horizon_min": NaN}}'
    if duplicate == 'repeated_row':
        sell += ',' + json.dumps(position_answer('held', 'sell', 'unknown'))
    if duplicate == 'nonfinite_row':
        sell = json.dumps(position_answer('held', 'hold', 'unknown', comparison=float('nan'))) + ',' + sell
    if duplicate == 'overflow_ancillary':
        sell = sell[:-1] + ', "extra": 1e309}'
    raw = '{"verdicts": [' + json.dumps(VERDICT) + '],' + prefix + field + '[' + sell + ',' + hold + ']}'
    if duplicate == 'fenced_nonfinite':
        raw = '```json\n' + raw + '\n```'
    calls, buys = [], []

    def model(*_):
        calls.append(True)
        return dict(text=raw)

    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, model, place=lambda c, *_: buys.append(c['symbol']) or dict(state='queued'))
    assert report['state'] == 'completed' and calls == [True] and buys == ['X']
    assert exit_rows(runtime) == []
    states = {row.get('order_id'): row['status'] for row in report['verdicts']}
    assert states == {None: 'buying', 'held': 'ungraded',
                      'other': 'ungraded' if duplicate in ('order_id', 'sidecar') else 'hold'}
    if duplicate == 'overflow_ancillary':
        assert report['held_review_diagnostics']['rejected'] == [dict(row=0, order_id='held', reason='non_finite_review')]


@pytest.mark.parametrize('change', [None, 'filled_at', 'pool', 'mint', 'network_id', 'voided_at', 'state', 'book_id'])
def test_queued_held_sell_matches_exact_open_position_before_accepting(tmp_path, monkeypatch, change):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)

    def model(*_):
        return dict(text=json.dumps(dict(verdicts=[], position_reviews=[position_answer('held', 'sell', 'unknown')])))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, model, candidates=(HELD,))
    assert report['held_reviews']['results'][0]['exit']['state'] == 'queued'
    with closing(paper.ro(runtime.paper['office_db'])) as office:
        office.row_factory = sqlite3.Row
        request = dict(office.execute("SELECT * FROM desk_paper_requests WHERE kind='exit'").fetchone())
    with closing(filler.open_ledger(ledger)) as conn:
        if change:
            value = {'filled_at': NOW - 1, 'pool': 'replacement-pool', 'mint': 'replacement-mint', 'network_id': 'bsc',
                     'voided_at': NOW, 'state': 'closed', 'book_id': 'other-book'}[change]
            changed = []

            def writer_wins_before_filler_lock(statement):
                if statement == 'BEGIN IMMEDIATE':
                    with closing(sqlite3.connect(ledger)) as writer, writer:
                        writer.execute(f'UPDATE orders SET {change}=? WHERE order_id=\'held\'', (value,))
                    changed.append(True)

            conn.set_trace_callback(writer_wins_before_filler_lock)
        host = object.__new__(filler.Filler)
        host.ledger, host.books = conn, {runtime.paper_actor: 'omo-1'}
        host.take_exit_request(request, NOW + 2)
        if change:
            assert changed == [True]
        (at,) = conn.execute("SELECT exit_requested_at FROM orders WHERE order_id='held'").fetchone()
        outcome = conn.execute('SELECT outcome,reason FROM request_outcomes WHERE request_id=?', (request['request_id'],)).fetchone()
    if change:
        assert at is None and outcome is not None and tuple(outcome) == ('refused', 'position_changed')
    else:
        assert at == NOW + 2 and tuple(outcome) == ('accepted', None)
        assert json.loads(request['detail_json'])['expected_position'] == dict(
            network='solana', mint='mint-held', pool='pool-held', filled_at=NOW - 350)


@pytest.mark.parametrize('change, value', [('sealed', 1), ('role', 'judge'), ('epoch_id', 'new-epoch'), ('incarnation', 2)])
def test_held_exit_checks_current_roster_at_queue_insert(tmp_path, monkeypatch, change, value):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    original = paper._queued

    def queue_after_roster_change(tools, kind, **fields):
        if kind == 'exit':
            with closing(sqlite3.connect(runtime.paper['office_db'])) as roster, roster:
                roster.execute(f'UPDATE office_v2_roster SET {change}=? WHERE actor_id=?', (value, runtime.paper_actor))
        return original(tools, kind, **fields)

    monkeypatch.setattr(paper, '_queued', queue_after_roster_change)

    def model(*_):
        return dict(text=json.dumps(dict(verdicts=[], position_reviews=[position_answer('held', 'sell', 'unknown')])))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, model, candidates=(HELD,))
    assert report['state'] == 'completed' and exit_rows(runtime) == []
    assert report['held_reviews']['results'][0]['exit'] == dict(state='refused', reason='role_cannot_exit')


@pytest.mark.parametrize('change', ['void', 'pending', 'identity', 'reactivation', 'seal'])
def test_release_revalidates_exact_position_and_seat_after_model(tmp_path, monkeypatch, change):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)

    def model(*_):
        if change == 'seal':
            with closing(sqlite3.connect(runtime.paper['office_db'])) as conn, conn:
                conn.execute('UPDATE office_v2_roster SET sealed=1 WHERE actor_id=?', (runtime.paper_actor,))
        else:
            update, value = dict(void=('voided_at', NOW - 2), pending=('state', 'pending'),
                                 identity=('pool', 'different'), reactivation=('filled_at', NOW - 1))[change]
            with closing(sqlite3.connect(ledger)) as conn, conn:
                conn.execute(f'UPDATE orders SET {update}=? WHERE order_id=\'held\'', (value,))
        return dict(text=json.dumps(dict(verdicts=[], position_reviews=[position_answer('held', 'sell', 'unknown')])))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, model, candidates=(HELD,))
    assert report['state'] == 'completed' and exit_rows(runtime) == []
    assert report['held_reviews']['results'][0]['exit']['state'] == 'refused'


def test_stalk_uses_existing_model_wake_for_off_board_holdings(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    calls = []

    def model(_, package):
        calls.append(json.loads(bounded_prompt(package)))
        return dict(text=json.dumps(dict(verdicts=[dict(symbol='X', call='pass')],
                                         position_reviews=[position_answer(closer='unknown')])))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, model, candidates=(CANDIDATE,), stalk=True)
    assert len(calls) == 1 and calls[0]['held_positions'][0]['order_id'] == 'held'
    assert next(iter(calls[0])) == 'held_positions'
    assert [row['status'] for row in report['verdicts']] == ['pass', 'hold'] and exit_rows(runtime) == []


def test_budget_never_drops_original_facts_or_accepts_unshown_exit(tmp_path, monkeypatch):
    from sniper_office.services import omo_runtime

    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)

    def model(_, package):
        baseline = bounded_prompt(dict(package, held_positions=[]))
        monkeypatch.setattr(omo_runtime, 'PROMPT_BYTES', len(baseline.encode()))
        dropped = []
        assert bounded_prompt(package, dropped=dropped) == baseline
        assert dropped == ['held_positions']
        return dict(text=json.dumps(dict(verdicts=[], position_reviews=[position_answer('held', 'sell', 'unknown')])),
                    model_usage=dict(prompt_dropped_fields=dropped))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, model, candidates=(HELD,))
    assert report['held_reviews']['reason'] == 'prompt_budget'
    assert report['verdicts'][0]['status'] == 'ungraded' and exit_rows(runtime) == []


def test_legacy_order_can_establish_first_advisory_forecast_across_wakes(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    submitted = []
    forecast = dict(claim='the next story wave pays', target_price_usd=.025, stop_price_usd=.009,
                    target_basis='the comparable token traded there', horizon_min=240)

    def model(_, package):
        submitted.append(json.loads(bounded_prompt(package))['held_positions'][0])
        proposal = dict(forecast, target_price_usd=.04) if len(submitted) == 2 else forecast
        return dict(text=json.dumps(dict(verdicts=[], position_reviews=[position_answer(closer='unknown', forecast=proposal)])))

    with closing(sqlite3.connect(':memory:')) as journal:
        first = run_cycle(journal, runtime, model, candidates=())
        second = run_cycle(journal, runtime, model, candidates=())
        _, facts, _ = hold_reviews().prepare(journal, runtime._seat, NOW)
    assert submitted[0]['target_price_usd'] is None and submitted[0]['stop_price_usd'] is None
    assert submitted[1]['target_price_usd'] == facts[0]['target_price_usd'] == .025
    assert submitted[1]['stop_price_usd'] == .009 and submitted[1]['horizon_min'] == 240
    assert first['held_reviews']['results'][0]['forecast']['state'] == 'recorded'
    assert second['held_reviews']['results'][0]['forecast']['state'] == 'unchanged'
    assert exit_rows(runtime) == []


@pytest.mark.parametrize('target', [.009, float('inf')])
def test_invalid_legacy_forecast_is_separate_from_valid_hold(tmp_path, monkeypatch, target):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)

    def model(*_):
        proposal = dict(claim='a new move', target_price_usd=target, target_basis='peer value',
                        horizon_min=60, stop_price_usd=.008)
        return dict(text=json.dumps(dict(verdicts=[], position_reviews=[position_answer(closer='unknown', forecast=proposal)])))

    with closing(sqlite3.connect(':memory:')) as journal:
        report = run_cycle(journal, runtime, model, candidates=())
        _, facts, _ = hold_reviews().prepare(journal, runtime._seat, NOW)
    assert report['verdicts'][0]['status'] == 'hold'
    assert report['held_reviews']['results'][0]['forecast']['state'] == 'invalid'
    assert facts[0]['target_price_usd'] is None and exit_rows(runtime) == []


def test_lost_hold_requires_explicit_keep_reason_and_persists_edge_history(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    def model(answer):
        return lambda *_: dict(text=json.dumps(dict(verdicts=[], position_reviews=[answer])))

    with closing(sqlite3.connect(':memory:')) as journal:
        base = position_answer(closer='unknown', edge='lost', comparison='volume fell from $8000 to $2000')
        stale = run_cycle(journal, runtime, model(base), candidates=())
        kept = run_cycle(journal, runtime, model(dict(base, keep_reason='trying to distinguish a one-hour outage')), candidates=())
        recent = run_cycle(journal, runtime, lambda *_: dict(text='{"verdicts":[]}'), candidates=())
        acted = run_cycle(journal, runtime, model(dict(base, call='sell')), candidates=())
        history = hold_reviews().edge_history(journal, 'held', NOW - 350)
        _, available, _ = hold_reviews().prepare(journal, runtime._seat, NOW)
        _, due, _ = hold_reviews().prepare(journal, runtime._seat, NOW + 900)
        with closing(sqlite3.connect(ledger)) as conn, conn:
            conn.execute("UPDATE orders SET state='closed',closed_at=?,exit_usd=20 WHERE order_id='held'", (NOW,))
        from sniper_office.services import omo_close_reviews
        _, close_facts, _ = omo_close_reviews.prepare(runtime._seat, NOW,
            edge_history=lambda order, at: hold_reviews().edge_history(journal, order, at))
    assert stale['held_reviews']['due_missing'] == 1 and stale['verdicts'][0]['status'] == 'ungraded'
    assert stale['verdicts'][0]['reason'] == 'model_omitted_position_review'
    assert kept['verdicts'][0]['status'] == 'hold' and kept['verdicts'][0]['edge'] == 'lost'
    assert recent['held_reviews']['due_missing'] == 0 and recent['verdicts'][0]['status'] == 'ungraded'
    assert recent['verdicts'][0]['reason'] == 'position_review_not_due'
    assert acted['held_reviews']['results'][0]['exit']['state'] == 'queued'
    assert history == dict(review_count=2, first_lost_at=NOW, exit_requested_at=NOW)
    assert close_facts[0]['edge_history'] == dict(history, first_exit_after_loss_s=0)
    assert not available[0]['review_due'] and due[0]['review_due']


def test_forecast_revision_retains_old_value_and_requires_a_new_basis(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    seed_order(ledger)
    forecast = dict(claim='the next story wave pays', target_price_usd=.025, stop_price_usd=.009,
                    target_basis='the comparable token traded there', horizon_min=240)

    def model(proposal):
        return lambda *_: dict(text=json.dumps(dict(verdicts=[], position_reviews=[
            position_answer(closer='unknown', forecast=proposal)])))

    with closing(sqlite3.connect(':memory:')) as journal:
        run_cycle(journal, runtime, model(forecast), candidates=())
        same = run_cycle(journal, runtime, model(dict(forecast, target_price_usd=.03)), candidates=())
        revised = run_cycle(journal, runtime, model(dict(forecast, target_price_usd=.035,
                                                       target_basis='a verified second listing')), candidates=())
        _, facts, _ = hold_reviews().prepare(journal, runtime._seat, NOW)
    assert same['held_reviews']['results'][0]['forecast']['state'] == 'unchanged'
    result = revised['held_reviews']['results'][0]['forecast']
    assert result['state'] == 'revised' and result['previous']['target_price_usd'] == .025
    assert facts[0]['target_price_usd'] == result['value']['target_price_usd'] == .035


def test_held_context_reuses_exact_candidate_and_warm_evidence(tmp_path, monkeypatch):
    runtime, ledger = make_runtime(tmp_path, monkeypatch)
    for order in ('held', 'a-missing', 'b-cached'):
        seed_order(ledger, order)
    runtime.prefetch.put('fomo', (HELD['network'], 'mint-b-cached', None),
                         dict(state='known', fetched_at=NOW - 40, theses=[]), NOW - 40)

    def unexpected(*args, **kwargs):
        raise AssertionError('held review starts no provider calls')

    from sniper_office.services import omo_runtime
    monkeypatch.setattr(omo_runtime.P.FR, 'reader_for_config', unexpected)
    monkeypatch.setattr(omo_runtime.market, 'read_pair', unexpected)
    candidate = dict(HELD, market=dict(state='observed', pool=HELD['pool'], price_usd=.021, market_fetched_at=NOW - 2,
                                      flow=dict(volume_usd={'m5': 500, 'h1': 12000}, txns={'m5': dict(buys=11, sells=2)}),
                                      fomo_theses=dict(state='known', read_state='fresh', fetched_at=NOW - 2, theses=[])))
    with closing(sqlite3.connect(':memory:')) as journal:
        seed_history(journal, runtime)
        _, first, _ = hold_reviews().prepare(journal, runtime._seat, NOW)
        runtime.held_context(first, [candidate], full_look=True)
        _, second, _ = hold_reviews().prepare(journal, runtime._seat, NOW)
        runtime.held_context(second, [candidate], full_look=True)
        runtime.held_context(second, [candidate], full_look=False)
    by_id = {row['order_id']: row for row in first}
    assert by_id['a-missing']['current_market']['state'] == 'unknown'
    assert by_id['held']['current_market']['buys_5m'] == 11
    assert by_id['held']['fomo']['state'] == 'fresh' and by_id['held']['fomo']['age_s'] == 2
    assert by_id['b-cached']['fomo']['state'] == 'cached' and by_id['b-cached']['fomo']['age_s'] == 40
