from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from sniper_office.services import omo_pipeline as P


def test_cycle_records_thought_before_buy_and_keeps_original_contract(tmp_path):
    path = tmp_path / 'cycles.db'
    candidates = [dict(symbol='SAME', model_symbol='SAME@base', network='base', mint='base-mint', pool='base-pool', ticket_id='a'),
                  dict(symbol='SAME', model_symbol='SAME@solana', network='solana', mint='sol-mint', pool='sol-pool', ticket_id='b')]
    response = dict(verdicts=[
        dict(symbol='SAME@base', call='buying', checks=['buyers lead'], reason='flow', entry='break', invalidation='base lost'),
        dict(symbol='SAME@solana', call='stalking', checks=['waiting'], reason='no bid'),
        dict(symbol='SAME', call='buying', checks=['ambiguous'], reason='bad binding'),
    ], remember=[dict(topic='flow', note='Recheck the bid.')], fomo=61, **{'break': {'taking': False}})
    model_calls, orders = [], []

    def reason(system, package):
        model_calls.append(package)
        assert 'Return ONLY minified JSON:' in system and 'real money' not in system
        return dict(text=json.dumps(response), cost_usd=0.03)

    def place(candidate, verdict, cycle_id):
        pending = P.recent(path)['cycles'][0]
        assert pending['id'] == cycle_id and pending['verdicts'][0]['mint'] == 'base-mint'
        orders.append((candidate['ticket_id'], verdict['fomo']))
        return dict(state='queued', request_id='paper-1', sealed=True)

    with closing(sqlite3.connect(path)) as conn:
        P.cycle(conn, gather=lambda now: dict(candidates=candidates), reason=reason, place=place, clock=lambda: 1000)
        P.cycle(conn, gather=lambda now: dict(candidates=[]), reason=reason, place=place, clock=lambda: 1180)
    assert orders == [('a', 61)]
    assert len(model_calls) == 2
    assert model_calls[1]['remember'] == [dict(topic='flow', note='Recheck the bid.')]
    recent = P.recent(path, limit=1)
    assert recent['next_before_id'] == 2
    saved = P.recent(path, before_id=2)['cycles'][0]
    assert saved['orders'][0]['request_id'] == 'paper-1'
    assert saved['cost_usd'] == 0.03


def test_invalid_model_result_and_break_cannot_place_an_order(tmp_path):
    with closing(sqlite3.connect(tmp_path / 'cycles.db')) as conn:
        candidate = dict(symbol='X', model_symbol='X', network='base', mint='x', pool='p', ticket_id='t')
        gather = lambda now: dict(candidates=[candidate])
        def place(*args):
            raise AssertionError('unexpected paper order')
        response = dict(verdicts=[dict(symbol='X', call='buying')], fomo=60,
                        **{'break': dict(taking=True, minutes=3, reason='thin')})
        first = P.cycle(conn, gather=gather, reason=lambda *_: dict(text=json.dumps(response)), place=place, clock=lambda: 1000)
        assert first['orders'][0]['reason'] == 'not_on_break'
        second = P.cycle(conn, gather=gather, reason=lambda *_: dict(text='broken'), place=place, clock=lambda: 1180)
        assert second['state'] == 'unknown' and second['reason'] == 'invalid_model_output'


@pytest.mark.parametrize('writer_verdict', [None, 'PASS', 'SKIP'])
def test_golden_cycle_gates_seals_and_queues_to_the_paper_book(tmp_path, monkeypatch, writer_verdict):
    from sniper_office.desk.candidate_tickets import TicketWriter
    from sniper_office.services.omo_runtime import Runtime
    from test_omo_wiring import Heat, MINT, NOW, OMO, POOL, env, fresh, real, seals_rows

    evidence = fresh(real('jacket'), 300)
    evidence['market']['listed_links'] = [dict(kind='social', url='https://x.com/project')]
    evidence['symbol'] = 'JACKET'
    heat = Heat(50)
    heat.theses_for_evidence = lambda *a, **kw: dict(state='known', theses=[])
    seat = env(tmp_path, monkeypatch, evidence, omo=dict(OMO, gate=True), heat=heat)
    with sqlite3.connect(seat.db_path) as conn:
        conn.execute("UPDATE office_v2_roster SET role='omo'")
    from datetime import datetime, timezone
    with sqlite3.connect(seat.cfg['desk_db']) as conn:
        conn.execute("UPDATE desk_tickets SET mint=?,pool=?,ts=?", (MINT, POOL, datetime.fromtimestamp(NOW, timezone.utc).isoformat()))
    with sqlite3.connect(seat.cfg['ledger_db']) as conn:
        conn.execute("UPDATE capital_flows SET book_id='omo-1'")
    seat_cfg = tmp_path / 'seat.json'
    seat_cfg.write_text(json.dumps(dict(seat.cfg, office_db=str(seat.db_path), actor=seat.actor,
                                        role='omo', ledger_epoch='omo-1'), default=str))
    runtime = Runtime(dict(paper_seat_config=seat_cfg, model_seat=dict(actor='omo_pipeline'), search_max=0),
                      clock=lambda: NOW)
    from sniper_office.services import omo_runtime
    screened = dict(source='omo_screen', symbol='JACKET', network='solana', mint=MINT, pool=POOL,
                    snapshot=dict(fetched_at=NOW))
    monkeypatch.setattr(omo_runtime.omo_screen, 'scan', lambda *args: [screened] if writer_verdict else [])
    writer_calls = []

    def write_candidate(self, network, mint, pool, source, now, *, signal_id):
        writer_calls.append((network, mint, pool, source, now, signal_id))
        return 'a', writer_verdict, 'fixture_hard_filter'

    monkeypatch.setattr(TicketWriter, 'ticket_for_pair', write_candidate)
    monkeypatch.setattr(omo_runtime.watch, 'sheet', lambda seat, network, mint, now, *, pool, pipeline_heat:
                        dict(state='observed', pool=pool))

    def model(system, package):
        candidate, = package['candidates']
        assert candidate['market']['fomo_theses']['state'] == 'known'
        assert package['book']['book_id'] == 'omo-1'
        return dict(text=json.dumps(dict(verdicts=[dict(symbol=candidate['model_symbol'], call='buying',
                                                         reason='buyers lead', invalidation='base breaks')],
                                         fomo=99, **{'break': dict(taking=False)})))

    with closing(sqlite3.connect(tmp_path / 'journal.db')) as conn:
        report = P.cycle(conn, gather=runtime.gather, reason=model, place=runtime.place, clock=lambda: NOW)
    assert report['state'] == 'completed', json.dumps(report)
    order, = report['orders']
    assert writer_calls == ([('solana', MINT, POOL, 'omo_screen', NOW, None)] if writer_verdict else [])
    if writer_verdict == 'SKIP':
        assert order['state'] == 'refused' and order['reason'] == 'fixture_hard_filter'
        assert not (tmp_path / 'seals.db').exists()
        return
    assert order['state'] == 'queued', order
    request_id, raw_seal = seals_rows(tmp_path)[0]
    assert order['request_id'] == request_id
    seal = json.loads(raw_seal)
    assert seal['request']['detail']['book_id'] == 'omo-1'
    assert seal['request']['detail']['pipeline'] == dict(cycle_id=str(report['id']), model=P.MODEL, model_fomo=99)
    assert next(rule for rule in seal['gate_results'] if rule['id'] == 'crowd_heat')['pass']


@pytest.mark.parametrize('enabled', [None, False])
def test_pipeline_owns_the_claude_snapshot_when_seats_are_paused(tmp_path, monkeypatch, enabled):
    from sniper_office.services import omo_runtime as R

    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(actor='old-omo', role='omo', ledger_epoch='omo-1')))
    cfg = dict(actor='pipeline', account_alias='claude-main', claude_credentials='fixture-path',
               quota_db=tmp_path / 'quota.db', account_max_age_s=300)
    if enabled is not None:
        cfg['account_poller'] = enabled
    now = 1800000000
    runtime = R.Runtime(dict(paper_seat_config=paper, model_seat=cfg), clock=lambda: now)
    monkeypatch.setattr(R.seat_main, 'prepare', lambda cfg: tmp_path)
    monkeypatch.setattr(R.seat_main, 'start_proxies', lambda *args: ())
    monkeypatch.setattr(R.search_broker, 'from_config', lambda cfg: None)
    calls, threads = [], []

    def poll(path):
        calls.append(path)
        return dict(five_hour=dict(utilization=10, resets_at=now + 600),
                    seven_day=dict(utilization=25, resets_at=now + 3600)), None

    monkeypatch.setattr(R.seat_main.quota_read, 'poll_claude', poll)
    monkeypatch.setattr('threading.Thread', lambda **kw: type('Thread', (), {'start': lambda self: threads.append(kw)})())
    runtime.start()

    with closing(sqlite3.connect(cfg['quota_db'])) as conn:
        guard = R.Q.account_guard(conn, account_alias='claude-main', now=now, max_age_s=300)
    assert guard['allowed'] is (enabled is None)
    assert calls == (['fixture-path'] if enabled is None else [])
    assert [thread['target'] for thread in threads] == ([R.seat_main.poll_loop] if enabled is None else [])
    assert runtime.model_cfg['account_poll_s'] < cfg['account_max_age_s']


@pytest.mark.parametrize('uncapped', [False, True])
def test_pipeline_partial_snapshot_matches_existing_seat_admission(tmp_path, monkeypatch, uncapped):
    from sniper_office.services import omo_runtime as R

    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(actor='old-omo', role='omo', ledger_epoch='omo-1')))
    now = R.time.time()
    cfg = dict(actor='pipeline', quota_db=tmp_path / 'quota.db', account_alias='claude-main',
               account_max_age_s=300, wakes_per_hour=20, uncapped=uncapped)
    runtime = R.Runtime(dict(paper_seat_config=paper, model_seat=cfg))
    runtime.deny_refresher = None
    runtime.seat = tmp_path
    with closing(sqlite3.connect(cfg['quota_db'])) as conn:
        R.Q.ensure_schema(conn)
        R.seat_host.ensure_schema(conn)
        R.Q.record_account_snapshot(conn, snapshot_id='partial', provider='claude',
                                    account_alias=cfg['account_alias'], observed_at=now,
                                    raw=dict(seven_day=dict(utilization=33, resets_at=now + 600)))
    monkeypatch.setattr(R.seat_host.Seat, '_snapshot_credential', lambda seat: None)
    monkeypatch.setattr(runtime, '_reason', lambda *args: dict(text='model admitted'))
    expected = dict(text='model admitted') if uncapped else dict(reason='account_windows_unknown')
    assert runtime.reason('system', {}) == expected


def test_running_cycle_exposes_bounded_preview_before_reasoning(tmp_path):
    path = tmp_path / 'cycles.db'
    times = iter((1000, 1030, 1100))
    exact = dict(symbol='TOKEN', network='base', mint='0x' + 'a' * 40, source='j7')
    candidates = [dict(exact, model_symbol=f'TOKEN-{i}', internal='not for preview', tier='tracked') for i in range(20)]
    for i, source in enumerate([
        dict(source='j7', tier='watch'), dict(source='j7', tier='armed'),
        dict(source='omo_screen'), dict(source='j7', required_verdict=True),
        dict(source='omo_screen', required_verdict=True), dict(source='scanner'),
    ], 20):
        candidates.append(dict(exact, model_symbol=f'TOKEN-{i}') | source)

    def gather(now):
        running, = P.recent(path)['cycles']
        assert running['thinking_at'] is None and running['candidates_preview'] == []
        return dict(candidates=candidates)

    def reason(system, package):
        running, = P.recent(path)['cycles']
        assert running['state'] == 'running' and running['completed_at'] is None
        assert running['thinking_at'] == 1030 and running['screen_count'] == 26
        assert running['candidate_source_counts'] == dict(
            j7_armed=1, j7_watch=1, j7_tracked=20, screen=1, trigger=2, scanner=1)
        assert running['candidates_preview'] == [exact] * 16
        return dict(text='{"verdicts":[],"fomo":0}')

    with closing(sqlite3.connect(path)) as conn:
        result = P.cycle(conn, gather=gather, reason=reason, place=None, clock=lambda: next(times))
    assert result['completed_at'] == 1100
    assert result['thinking_at'] == 1030
    assert result['candidate_source_counts'] == dict(
        j7_armed=1, j7_watch=1, j7_tracked=20, screen=1, trigger=2, scanner=1)


def test_startup_aborts_interrupted_cycles_and_preserves_completed_history(tmp_path):
    path = tmp_path / 'cycles.db'
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(P.SCHEMA)
        for id, state in enumerate(('completed', 'running', 'running'), 1):
            payload = dict(id=id, at=id, state=state, fomo=30 if id == 1 else None)
            conn.execute('INSERT INTO cycles VALUES(?,?,?)', (id, id, json.dumps(payload)))
        assert P.abort_interrupted(conn, 1000) == 2
        assert P.abort_interrupted(conn, 2000) == 0
    latest, older, completed = P.recent(path)['cycles']
    for row in (latest, older):
        assert (row['state'], row['reason'], row['completed_at']) == ('aborted', 'service_restarted', 1000)
    assert completed == dict(id=1, at=1, state='completed', fomo=30)


def test_opus_prompt_bounds_large_evidence_and_preserves_candidate_ids_and_miss_notes():
    from sniper_office.services import omo_runtime as R

    note = dict(topic='miss:base:known', note='Cycle 15: DEMI refusal (ceiling). Observed +80%.')
    candidates = [dict(symbol='X', network='base', mint=f'0x{i:040x}', pool=f'0x{i+99:040x}', model_symbol=f'X{i}',
                       source='j7', market=dict(liquidity_usd=15000, price_usd=.12,
                                               fomo_theses=dict(theses=[dict(text='かな' * 3000)] * 8)),
                       web=dict(results=[dict(text='鮮' * 4000)] * 15))
                  for i in range(22)]
    package = dict(candidates=candidates, book=dict(book_id='omo-1'), remember=[note],
                   prior_verdicts=[dict(reason='large' * 3000)] * 22)
    text = R.bounded_prompt(package)
    assert len(text.encode()) <= R.PROMPT_BYTES
    document = json.loads(text)
    assert [c['mint'] for c in document['candidates']] == [c['mint'] for c in candidates]
    assert all(c['market']['price_usd'] == .12 for c in document['candidates'])
    assert document['remember'][0] == note


def test_ceiling_refusal_keeps_usage_on_the_public_cycle_row(tmp_path):
    path = tmp_path / 'journal.db'
    usage = dict(charged_tokens=48581, absolute_ceiling=48000, counters=dict(output_tokens=6685))
    with closing(sqlite3.connect(path)) as conn:
        P.cycle(conn, gather=lambda now: dict(candidates=[]), place=None, clock=lambda: 1000,
                reason=lambda *_: dict(reason='absolute_ceiling_breach', model_usage=usage))
    row, = P.recent(path)['cycles']
    assert row['reason'] == 'absolute_ceiling_breach'
    assert row['model_usage'] == usage


def test_omitted_trigger_has_a_visible_ungraded_receipt():
    candidate = dict(symbol='DEMI', model_symbol='DEMI', network='elysium', mint='a', pool=None, required_verdict=True)
    doc = P._parse('{"verdicts":[],"fomo":30}', [candidate])
    verdict, = doc['verdicts']
    assert verdict['network'] == 'elysium'
    assert verdict['status'] == 'ungraded'
    assert verdict['reason'] == 'model_omitted_required_verdict'


def test_trigger_on_unconfigured_chain_survives_missing_market_and_budget(tmp_path, monkeypatch):
    from sniper_office.services import omo_runtime as R

    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(actor='old-omo', role='omo', ledger_epoch='omo-1',
                                    desk_db=str(tmp_path / 'desk.db'), ledger_db=str(tmp_path / 'ledger.db'))))
    runtime = R.Runtime(dict(paper_seat_config=paper, model_seat=dict(actor='p'), networks=['solana'], search_max=0))
    monkeypatch.setattr(runtime, '_seat', lambda: None)
    monkeypatch.setattr(R.omo_screen, 'scan', lambda *args: [])
    monkeypatch.setattr(R.market, 'read_pair', lambda **kw: (None, None, 'pair_not_found'))
    mint = '0x' + 'a' * 40
    package = runtime.gather(1000, triggers=[dict(kind='j7', event_key='sig', network='robinhood', mint=mint)])
    candidate, = package['candidates']
    assert candidate['pool'] is None and candidate['signal_id'] == 'sig'
    assert candidate['market']['state'] == 'unknown'
    model_input = json.loads(R.bounded_prompt(package))
    assert model_input['required_verdict_symbols'] == [candidate['model_symbol']]
    assert model_input['candidates'][0]['mint'] == mint


def test_stalk_accepts_fenced_single_verdict_without_optional_fomo():
    c = dict(symbol='A', model_symbol='A', network='base', mint='a', pool='p', required_verdict=True)
    raw = '```json\n{"verdict":{"status":"stalking","reason":"waiting"}}\n```'
    verdict, = P._parse(raw, [c], stalk=True)['verdicts']
    assert verdict['status'] == 'stalking' and verdict['fomo'] is None


def test_invalid_output_retries_once_and_keeps_redacted_receipts(tmp_path):
    path = tmp_path / 'cycles.db'
    calls = []
    secret = 'sk-secret-fixture-123'
    replies = iter([dict(text='{"unknown":"' + secret, cost_usd=.01, model_usage={'charged_tokens': 200}),
                    dict(text='{"verdicts":[],"fomo":30}', cost_usd=.02, model_usage={'charged_tokens': 300})])

    def reason(system, package):
        calls.append(system)
        return next(replies)

    with closing(sqlite3.connect(path)) as conn:
        row = P.cycle(conn, gather=lambda now: dict(candidates=[]), reason=reason, place=None, clock=lambda: 1000)
    assert len(calls) == 2 and 'complete JSON object' in calls[1]
    assert row['state'] == 'completed' and row['cost_usd'] == pytest.approx(.03)
    assert [attempt['model_usage']['charged_tokens'] for attempt in row['model_attempts']] == [200, 300]
    failure = row['model_attempts'][0]['parse_failure']
    assert failure['reason'] == 'json_syntax'
    assert failure['sample'] and secret not in json.dumps(row)


def test_prompt_budgets_feed_before_memory_and_reports_drops(monkeypatch):
    from sniper_office.services import omo_runtime as R

    monkeypatch.setattr(R, 'PROMPT_BYTES', 1200)
    row = dict(model_symbol='X', required_verdict=True, market=dict(
        fomo_theses=dict(theses=[dict(text='x' * 500)])),
        research=dict(text='y' * 100), story_matches=dict(items=['story']), web=dict(text='z' * 100))
    package = dict(candidates=[row], remember=[dict(note='q' * 500)] * 32)
    dropped = []
    document = json.loads(R.bounded_prompt(package, dropped=dropped))
    assert document['required_verdict_symbols'] == ['X']
    assert document['candidates'][0]['web'] == row['web']
    assert document['candidates'][0]['market']['fomo_theses'] == row['market']['fomo_theses']
    assert 'remember' in dropped


def test_gather_puts_followed_trader_buys_before_keyword_filler(tmp_path, monkeypatch):
    from sniper_office.services import omo_runtime as R

    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(actor='old-omo', role='omo', ledger_epoch='omo-1',
                                    desk_db=str(tmp_path / 'desk.db'), ledger_db=str(tmp_path / 'ledger.db'))))
    runtime = R.Runtime(dict(paper_seat_config=paper, model_seat=dict(actor='p'), networks=['base'], search_max=0))
    monkeypatch.setattr(runtime, '_seat', lambda: None)
    mint = lambda i: '0x' + format(i, '040x')
    signals = [dict(signal_id=f's{i}', chain='base', token=mint(i), symbol=f'J{i}', side='buy',
                    tier=('tracked', 'armed', 'watch')[i % 3], handle=f'h{i}', usd=50., pnl_pct=None,
                    holding_usd=None, text=None, recv_at=990., trader_stats=dict(hits=1)) for i in range(10)]
    signals.append(dict(signals[0], signal_id='t0', side='thesis', text='early holders still loading'))
    monkeypatch.setattr(R, '_copy_signals', lambda *a: dict(state='known', items=signals))
    monkeypatch.setattr(R, '_screen', lambda *a: [])
    monkeypatch.setattr(R.market, 'read_pair', lambda mint, chain, pool=None: (dict(pair=mint), 1000, None))
    screened = [dict(source='omo_screen', network='base', mint=mint(100 + i), pool=mint(100 + i), symbol=f'K{i}')
                for i in range(10)]
    monkeypatch.setattr(R.omo_screen, 'scan', lambda *a: screened)
    package = runtime.gather(1000)
    candidates = package['candidates']
    sources = [c['source'] for c in candidates]
    assert sources == ['j7'] * R.J7_MAX + ['omo_screen'] * R.SCREEN_FILLER
    assert R.J7_MAX == 8 and R.SCREEN_FILLER <= 4
    assert {c['tier'] for c in candidates[:8]} == {'tracked', 'armed', 'watch'}
    first = candidates[0]
    assert [t['thesis'] for t in first['traders']] == [None, 'early holders still loading']
    assert first['traders'][0]['handle'] == 'h0' and first['traders'][0]['stats'] == dict(hits=1)
    assert 'items' not in package['copy_signals']
    model_input = json.loads(R.bounded_prompt(package))
    assert model_input['candidates'][0]['traders'][1]['thesis'] == 'early holders still loading'


def test_due_heartbeat_runs_a_full_look_even_with_an_overdue_stalk():
    from sniper_office.services.omo_pipeline import full_look_first
    overdue = dict(next_check_at=0)
    assert full_look_first([dict(kind='heartbeat')], overdue, 1000, 30)
    assert not full_look_first([dict(kind='j7', event_key='k')], overdue, 1000, 30)
    assert full_look_first([dict(kind='j7', event_key='k')], None, 1000, 30)
    assert not full_look_first([], overdue, 1000, 30)


def test_evidence_receipt_counts_what_reached_the_model():
    from sniper_office.services.omo_pipeline import evidence_receipts
    full = dict(symbol='A', network='base', mint='0x' + 'AB' * 20,
                market=dict(fomo_theses=dict(state='known', theses=[{}, {}])),
                traders=[{}], story_matches=dict(state='known', items=[{}, {}, {}]), research={'x': 1}, web=[{}])
    bare = dict(symbol='B', network='base', mint='0x' + 'cd' * 20,
                market=dict(fomo_theses=dict(state='unknown', reason='outside_research_shortlist')),
                story_matches=dict(state='unknown', reason='story_matches_unavailable'))
    a, b = evidence_receipts([full, bare], [dict(network='base', mint='0x' + 'ab' * 20, calls=[{}])])
    a.pop('heat'), b.pop('heat'), a.pop('chart'), b.pop('chart')
    assert a == dict(symbol='A', network='base', mint=full['mint'], fomo_theses=dict(state='known', count=2, reason=None),
                     traders=1, story_matches=3, research=True, web=True, dossier=True)
    assert b['fomo_theses'] == dict(state='unknown', count=None, reason='outside_research_shortlist')
    assert (b['traders'], b['story_matches'], b['research'], b['web'], b['dossier']) == (None, None, False, False, False)


def test_evidence_receipt_heat_block_pipeline_weighted_and_flow(tmp_path):
    from sniper_office.services.omo_pipeline import evidence_receipts, trader_flow
    from sniper_office.desk import fomo_reader as FR
    now = 10_000
    theses = [dict(author='a', position_size_usd=500, pnl_pct=10, time=datetime.fromtimestamp(now - 60, timezone.utc).isoformat()),
              dict(author='b', position_size_usd=100, pnl_pct=-5, time=datetime.fromtimestamp(now - 600, timezone.utc).isoformat())]
    hot = dict(symbol='H', network='base', mint='0x' + 'AA' * 20,
               market=dict(fomo_theses=dict(state='known', theses=theses, thesis_total=12)))
    cold = dict(symbol='C', network='solana', mint='So1ana' + 'x' * 30,
                market=dict(fomo_theses=dict(state='unknown', reason='rate_limited')))
    j7 = tmp_path / 'j7.db'
    with closing(sqlite3.connect(j7)) as conn, conn:
        conn.execute('CREATE TABLE j7_signals(chain TEXT, token TEXT, side TEXT, usd REAL, recv_at REAL)')
        conn.executemany('INSERT INTO j7_signals VALUES(?,?,?,?,?)', [
            ('base', '0x' + 'aa' * 20, 'buy', 50.0, now - 100), ('base', '0x' + 'aa' * 20, 'buy', None, now - 200),
            ('base', '0x' + 'aa' * 20, 'sell', 30.0, now - 300), ('base', '0x' + 'aa' * 20, 'buy', 99.0, now - 4000),
            ('base', '0x' + 'aa' * 20, 'thesis', 1.0, now - 10), ('base', '0x' + 'aa' * 20, 'buy', 7.0, now + 5)])
    h, c = evidence_receipts([hot, cold], [], now, trader_flow(str(j7), [hot, cold], now))
    weighted = FR.heat_score(FR.heat_inputs(theses, now))
    assert weighted is not None
    assert h['heat'] == dict(pipeline=100, weighted=weighted, reason=None,
                             flow_60m=dict(buys=2, buy_usd=50.0, sells=1, sell_usd=30.0, reason=None))
    assert c['heat'] == dict(pipeline=None, weighted=None, reason='rate_limited',
                             flow_60m=dict(buys=0, buy_usd=0.0, sells=0, sell_usd=0.0, reason=None))
    missing = evidence_receipts([hot], [], now, trader_flow(str(tmp_path / 'none.db'), [hot], now))[0]['heat']
    assert missing['flow_60m'] == dict(buys=None, buy_usd=None, sells=None, sell_usd=None, reason='j7_unavailable')
