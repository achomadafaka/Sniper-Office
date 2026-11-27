from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from sniper_office.desk import feed, filler, j7
from sniper_office.services import omo_events, omo_pipeline as P, omo_runtime as R


NOW = 1000
HEARTBEAT = [dict(kind='heartbeat')]
STORY = [dict(kind='story', event_key='story')]


def _address(n):
    return '0x' + format(n, '040x')


def _candidate(n, *, source='scanner', **inputs):
    mint, pool = _address(n), _address(n + 100)
    rules = dict(liquidity_usd=30000, vol1h_usd=16000, buys1h=40, sells1h=20,
                 age_h=4, chg1h_pct=10, socials=[], has_site=True)
    rules.update(inputs)
    market = dict(state='observed', network='base', mint=mint, pool=pool,
                  market_fetched_at=NOW, price_usd=0.05, omo_inputs=rules)
    return dict(symbol=f'C{n}', model_symbol=f'C{n}', source=source, network='base', mint=mint, pool=pool,
                ticket_id=f't{n}', ticket_at=NOW, scanner_verdict='PASS', market=market)


@pytest.fixture
def runtime(tmp_path):
    paper = tmp_path / 'seat.json'
    paper.write_text(json.dumps(dict(actor='paper', role='omo', ledger_epoch='omo-1', desk_db=str(tmp_path / 'desk.db'),
                                    ledger_db=str(tmp_path / 'ledger.db'), j7_db=str(tmp_path / 'j7.db'))))
    runtime = R.Runtime(dict(paper_seat_config=paper, model_seat=dict(actor='model'), networks=['base'], search_max=1),
                        clock=lambda: NOW)
    with closing(sqlite3.connect(runtime.paper['desk_db'])) as conn:
        conn.executescript(feed.SCHEMA)
    with closing(sqlite3.connect(runtime.paper['j7_db'])) as conn:
        conn.executescript(j7.SCHEMA)
    filler.open_ledger(runtime.paper['ledger_db']).close()
    return runtime


def _scanner_pass(runtime, row, *, pool=None, at=NOW):
    with closing(sqlite3.connect(runtime.paper['desk_db'])) as conn, conn:
        conn.execute('''INSERT INTO desk_tickets(ticket_id,network_id,mint,pool,stage,verdict,reason,ts,inputs_json)
                        VALUES(?,?,?,?,'hard_filter','PASS','fixture',?,'{}')''',
                     (row['ticket_id'], row['network'], row['mint'], pool or row['pool'],
                      datetime.fromtimestamp(at, timezone.utc).isoformat()))


def _j7_pass(runtime, row, *, until):
    with closing(sqlite3.connect(runtime.paper['j7_db'])) as conn, conn:
        conn.execute('''INSERT INTO j7_signals(signal_id,kind,trader_id,handle,chain,token,symbol,side,
                            usd,recv_at,ticket_id,watch_until) VALUES(?,'fomo','trader','handle',?,?,?,'buy',500,?,?,?)''',
                     (row['signal_id'], row['network'], row['mint'], row['symbol'], NOW - 1, row['ticket_id'], until))
        conn.execute('''INSERT INTO desk_tickets(ticket_id,network_id,mint,stage,verdict,reason,ts,inputs_json)
                        VALUES(?,?,?,'hard_filter','PASS','fixture','fixture',?)''',
                     (row['ticket_id'], row['network'], row['mint'],
                      json.dumps(dict(evidence=dict(trader=dict(tier='watch'), signal={})))))


def _prior_order(runtime, mint, *, book='omo-1', network='base', state='open', voided_at=None):
    with closing(sqlite3.connect(runtime.paper['ledger_db'])) as conn, conn:
        conn.execute('''INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,state,requested_at,voided_at)
                        VALUES(?,?,'office',?,?,?,?,?)''',
                     (f'{book}:{network}:{mint}', book, network, mint, state, NOW - 1, voided_at))


@pytest.mark.parametrize('state,voided_at', [('open', None), ('closed', None), ('closed', NOW - 1)])
def test_shadow_skips_previous_omo_order_and_uses_one_ledger_snapshot(runtime, monkeypatch, state, voided_at):
    first, second, third = (_candidate(n) for n in (10, 11, 12))
    for row in (first, second, third):
        _scanner_pass(runtime, row)
    _prior_order(runtime, first['mint'].upper(), network='ethereum', state=state, voided_at=voided_at)
    _prior_order(runtime, second['mint'], state=state, voided_at=voided_at)
    opened = []
    ro = R.P.ro

    def tracked_ro(path):
        if path == runtime.paper['ledger_db']:
            opened.append(path)
        return ro(path)

    monkeypatch.setattr(R.P, 'ro', tracked_ro)
    result = runtime.shadow_selection([first, second, third], NOW)
    assert result['candidate']['symbol'] == 'C12'
    assert result['excluded'] == {'coin_already_ordered': 2}
    assert len(opened) == 1


def test_shadow_ledger_matches_the_book_and_preserves_non_evm_case(runtime):
    other_book, solana = _candidate(10), _candidate(11)
    solana.update(network='solana', mint='A' * 32, pool='B' * 32)
    solana['market'].update(network='solana', mint=solana['mint'], pool=solana['pool'])
    _scanner_pass(runtime, other_book)
    _scanner_pass(runtime, solana)
    _prior_order(runtime, other_book['mint'].upper(), book='scalp-1')
    _prior_order(runtime, solana['mint'].lower(), network='solana')
    assert runtime.shadow_refusal(other_book, NOW) is None
    assert runtime.shadow_refusal(solana, NOW) is None
    _prior_order(runtime, solana['mint'], network='solana')
    assert runtime.shadow_refusal(solana, NOW) == 'coin_already_ordered'


@pytest.mark.parametrize('change,why', [('filled', 'coin_already_ordered'), ('unreadable', 'shadow_ledger_unreadable')])
def test_shadow_rechecks_ledger_before_prompt_without_blocking_board(runtime, tmp_path, change, why):
    row = _candidate(10)
    _scanner_pass(runtime, row)
    calls, orders = [], []

    def gather(_):
        selection = runtime.shadow_selection([row], NOW)
        assert selection['state'] == 'ready'
        if change == 'filled':
            _prior_order(runtime, row['mint'].upper())
        else:
            runtime.paper['ledger_db'] = str(tmp_path / 'missing-ledger.db')
        return dict(candidates=[row], shadow_selection=selection)

    def reason(_, package):
        calls.append('decision_shadow' in package)
        return dict(text='{"verdicts":[{"symbol":"C10","call":"buying","reason":"board decision"}]}')

    def place(candidate, verdict, cycle_id):
        orders.append(candidate['mint'])
        return dict(state='refused', reason='fixture_rail')

    with closing(sqlite3.connect(':memory:')) as conn:
        omo_events.Queue(conn, NOW)
        result = P.cycle(conn, gather=gather, reason=reason, place=place, shadow_check=runtime.shadow_refusal,
                         clock=lambda: NOW, triggers=HEARTBEAT, charts=False)
    assert calls == [False]
    assert orders == [row['mint']]
    assert result['state'] == 'completed'
    assert result['decision_shadow']['reason'] == why
    assert result['decision_shadow']['board_verdict'] == 'buying'


def test_shadow_selection_records_unreadable_ledger(runtime, tmp_path):
    row = _candidate(1)
    _scanner_pass(runtime, row)
    runtime.paper['ledger_db'] = str(tmp_path / 'missing-ledger.db')
    result = runtime.shadow_selection([row], NOW)
    assert result['state'] == 'unavailable'
    assert result['reason'] == 'shadow_ledger_unreadable'


@pytest.mark.parametrize('board,shadow_reply,expected_shadow,expected_orders', [
    ('pass', dict(symbol='C1', call='buy', reason='market setup'), 'recorded', 0),
    ('buying', dict(symbol='C1', call='pass', reason='insufficient edge'), 'recorded', 1),
    ('buying', dict(symbol='C1', call=[], reason='invalid shape'), 'unavailable', 1),
    ('pass', dict(symbol='C1', call='buy', reason='market setup', extra=dict(scores=[float('nan')])), 'unavailable', 0),
    ('buying', dict(symbol='not the bound coin', call='buy', reason='wrong label'), 'unavailable', 1),
    ('buying', None, 'unavailable', 1),
])
@pytest.mark.parametrize('triggers', [HEARTBEAT, STORY])
def test_shadow_reply_is_paired_and_never_buys(runtime, board, shadow_reply, expected_shadow, expected_orders, triggers):
    row = _candidate(1)
    _scanner_pass(runtime, row)
    calls, orders = [], []

    def reason(system, package):
        assert P.DECISION_SHADOW in system
        calls.append(json.loads(R.bounded_prompt(package)))
        return dict(text=json.dumps(dict(verdicts=[dict(symbol='C1', call=board, reason='board decision')],
                                         decision_shadow=shadow_reply)))

    def place(candidate, verdict, cycle_id):
        orders.append((candidate, verdict, cycle_id))
        return dict(state='refused', reason='fixture_rail')

    with closing(sqlite3.connect(':memory:')) as conn:
        omo_events.Queue(conn, NOW)
        result = P.cycle(conn, gather=lambda _: dict(candidates=[row], shadow_selection=runtime.shadow_selection([row], NOW)),
                         reason=reason, place=place, shadow_check=runtime.shadow_refusal,
                         clock=lambda: NOW, triggers=triggers, charts=False)
        persisted = json.loads(conn.execute('SELECT payload FROM cycles').fetchone()[0])
    assert len(calls) == 1 and calls[0]['decision_shadow']['symbol'] == 'C1'
    assert calls[0]['required_verdict_symbols'] == []
    assert len(orders) == expected_orders
    assert result['state'] == 'completed'
    shadow = result['decision_shadow']
    assert shadow['trigger_kinds'] == [triggers[0]['kind']]
    assert shadow['state'] == expected_shadow
    if expected_shadow == 'recorded':
        assert shadow['call'] == shadow_reply['call']
    else:
        assert shadow['reason'] == ('shadow_reply_missing' if shadow_reply is None else 'shadow_reply_invalid')
    assert shadow['board_verdict'] == board
    assert shadow['board_order'] == (dict(state='refused', reason='fixture_rail') if expected_orders else None)
    assert persisted['decision_shadow'] == shadow


def test_shadow_selects_only_exact_current_affirmative_rows(runtime):
    screened = _candidate(1, source='omo_screen')
    wrong_market = _candidate(2)
    wrong_market['market']['mint'] = _address(40)
    wrong_pool = _candidate(3)
    wrong_pool['market']['pool'] = _address(41)
    gone = _candidate(4)
    wrong_ticket = _candidate(5)
    _scanner_pass(runtime, wrong_ticket, pool=_address(43))
    unknown = _candidate(6, buys1h=None)
    refused = _candidate(7, vol1h_usd=1)
    stale = _candidate(8)
    stale['market']['market_fetched_at'] -= 121
    first = _candidate(9, source='j7')
    first['signal_id'] = 'first'
    _j7_pass(runtime, first, until=NOW)
    next_row = _candidate(10)
    _scanner_pass(runtime, next_row)
    result = runtime.shadow_selection([screened, wrong_market, wrong_pool, gone, wrong_ticket,
                                       unknown, refused, stale, first, next_row], NOW)
    assert result['candidate']['symbol'] == 'C9'
    assert sum(result['excluded'].values()) == 8
    assert runtime.shadow_refusal(first, NOW + 1) == 'j7_signal_not_bound'
    assert runtime.shadow_selection([screened, wrong_market, unknown], NOW)['reason'] == 'no_eligible_candidate'


@pytest.mark.parametrize('triggers', [HEARTBEAT, STORY])
@pytest.mark.parametrize('search_max', [0, 1])
def test_full_look_reuses_research_slot_without_reordering_board(runtime, monkeypatch, triggers, search_max):
    runtime.search_max = search_max
    screened = _candidate(1, source='omo_screen')
    scanner = _candidate(2)
    _scanner_pass(runtime, scanner)
    monkeypatch.setattr(runtime, '_seat', lambda: None)
    monkeypatch.setattr(R, '_copy_signals', lambda *_: dict(state='known', items=[]))
    monkeypatch.setattr(R, '_screen', lambda *_: [scanner])
    runtime.prefetch.put('shortlist', None, [screened], NOW)
    for row in (screened, scanner):
        key = row['network'], row['mint'], row['pool']
        snap = dict(pair=row['pool'], price_usd=.05, liquidity_usd=30000, pair_created_at_ms=(NOW - 4 * 3600) * 1000,
                    volume_usd={'h1': 16000}, txns={'h1': {'buys': 40, 'sells': 20}}, run_up_pct={'h1': 10},
                    listed_links=[{'kind': 'website', 'url': 'https://example.org'}])
        runtime.prefetch.put('dex', key, (snap, NOW), NOW)
        for source in ('research', 'web'):
            runtime.prefetch.put(source, key[:2] + (None,), {'candidate': row['symbol']}, NOW - 2)

    package = runtime.gather(NOW, triggers=triggers)
    assert [row['symbol'] for row in package['candidates']] == ['C1', 'C2']
    assert package['shadow_selection']['candidate']['symbol'] == 'C2'
    assert [row['research']['candidate'] for row in package['candidates'] if 'research' in row] == ['C2'][:search_max]
    package = runtime.gather(NOW)
    assert 'shadow_selection' not in package
    assert [row['web']['candidate'] for row in package['candidates'] if 'web' in row] == ['C1'][:search_max]


def test_stalk_does_not_request_or_receive_a_shadow_decision():
    row = _candidate(1)
    calls = []

    def reason(system, package):
        assert P.DECISION_SHADOW not in system
        calls.append(package)
        return dict(text='{"verdicts":[{"symbol":"C1","call":"pass"}],"decision_shadow":{"symbol":"C1","call":"buy"}}')

    with closing(sqlite3.connect(':memory:')) as conn:
        result = P.cycle(conn, gather=lambda _: dict(candidates=[row], decision_shadow=dict(symbol='C1')),
                         reason=reason, place=None, clock=lambda: NOW, triggers=[dict(kind='stalk')],
                         charts=False, stalk=True)
    assert len(calls) == 1 and 'decision_shadow' not in calls[0]
    assert 'decision_shadow' not in result and result['verdicts'][0]['status'] == 'pass'


def test_final_recheck_abstains_on_expired_shadow_without_changing_board(runtime):
    row = _candidate(1, source='j7')
    row['signal_id'] = 'short'
    _j7_pass(runtime, row, until=NOW)
    calls = []
    timeline = iter([NOW, NOW + 1, NOW + 2, NOW + 3])

    def reason(_, package):
        calls.append(package)
        return dict(text='{"verdicts":[{"symbol":"C1","call":"pass"}],"decision_shadow":{"symbol":"C1","call":"buy"}}')

    with closing(sqlite3.connect(':memory:')) as conn:
        omo_events.Queue(conn, NOW)
        result = P.cycle(conn, gather=lambda _: dict(candidates=[row], shadow_selection=runtime.shadow_selection([row], NOW)),
                         reason=reason, place=None, shadow_check=runtime.shadow_refusal,
                         clock=lambda: next(timeline), triggers=HEARTBEAT, charts=False)
    assert len(calls) == 1 and 'decision_shadow' not in calls[0]
    assert result['decision_shadow']['reason'] == 'j7_signal_not_bound'
    assert result['decision_shadow']['board_verdict'] == 'pass'


def test_shadow_prompt_omits_only_optional_request_if_budget_is_tight(monkeypatch):
    row = _candidate(1)
    base = dict(candidates=[row])
    base_text = R.bounded_prompt(base)
    monkeypatch.setattr(R, 'PROMPT_BYTES', len(base_text.encode()))
    dropped = []
    text = R.bounded_prompt(dict(base, decision_shadow=dict(symbol='C1', network='base', mint=row['mint'], pool=row['pool'])),
                            dropped=dropped)
    assert text == base_text and 'decision_shadow' in dropped


def test_shadow_prompt_prioritizes_leader_research_after_book_and_market(monkeypatch):
    first, leader = _candidate(1), _candidate(2)
    leader['research'] = dict(note='x' * 260)
    positions = [dict(symbol='OPEN', entry_usd=25)]
    package = dict(candidates=[first, leader], book=dict(positions=positions),
                   decision_shadow=P.shadow_candidate(leader))
    monkeypatch.setattr(R, 'PROMPT_BYTES', len(R.bounded_prompt(package).encode()))
    first['research'] = dict(note='y' * 260)
    text = R.bounded_prompt(package)
    assert len(text.encode()) <= R.PROMPT_BYTES
    prompt = json.loads(text)
    assert prompt['book']['positions'] == positions
    earlier, selected = prompt['candidates']
    assert 'omo_inputs' in earlier['market'] and 'omo_inputs' in selected['market']
    assert 'research' not in earlier and selected['research'] == leader['research']
