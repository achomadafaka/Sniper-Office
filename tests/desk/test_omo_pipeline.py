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


@pytest.mark.parametrize('reply', [
    '{"verdicts":[{"symbol":"X","call":"buying","reason":"bid","proof":[Infinity]}]}',
    '{"verdicts":[{"symbol":"X","call":"buying","reason":NaN,"reason":"bid"}],"decision_shadow":{"score":NaN}}',
    '{"verdicts":[{"symbol":"X","call":"buying","reason":"bid"}],"decision_shadow":{"score":NaN,}}',
])
def test_primary_nonfinite_and_malformed_json_still_require_a_retry(reply):
    candidate = dict(symbol='X', model_symbol='X', network='base', mint='x', pool='p', ticket_id='t')
    calls, orders = [], []

    def reason(*_):
        calls.append(reply)
        return dict(text=reply)

    with closing(sqlite3.connect(':memory:')) as conn:
        result = P.cycle(conn, gather=lambda _: dict(candidates=[candidate]), reason=reason,
                         place=lambda *args: orders.append(args), clock=lambda: 1000, charts=False)
    assert result['state'] == 'unknown' and result['reason'] == 'invalid_model_output'
    assert len(calls) == 2
    assert all(a['parse_failure']['reason'] == 'non_finite_json' for a in result['model_attempts'])
    assert not orders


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
    monkeypatch.setattr(omo_runtime.watch, 'sheet', lambda seat, network, mint, now, *, pool, fomo:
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
    assert all(rule['id'] != 'crowd_heat' for rule in seal['gate_results'])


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
    proxy_limits = []
    monkeypatch.setattr(R.seat_main, 'start_proxies', lambda *args, **kw: proxy_limits.append(kw) or ())
    monkeypatch.setattr(R.search_broker, 'from_config', lambda cfg: None)
    calls, threads = [], []

    def poll(path):
        calls.append(path)
        return dict(five_hour=dict(utilization=10, resets_at=now + 600),
                    seven_day=dict(utilization=25, resets_at=now + 3600)), None

    monkeypatch.setattr(R.seat_main.quota_read, 'poll_claude', poll)
    monkeypatch.setattr('threading.Thread', lambda **kw: type('Thread', (), {'start': lambda self: threads.append(kw)})())
    runtime.start()
    assert proxy_limits == [dict(model_tunnel_idle_s=930)]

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
                       source='j7', real=False, market=dict(liquidity_usd=15000, price_usd=.12,
                                               run_up_pct=dict(m5=0, h1=-10, h6=16, h24=90), listed_links=[],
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
    assert all((c['real'], c['has_site'], c['chg5m'], c['chg24h']) == (False, False, 0, 90)
               for c in document['candidates'])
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
    raw = ('```json\n{"verdict":{"status":"stalking","reason":"waiting",'
           '"trigger":{"kind":"price_above","value":0.01}}}\n```')
    verdict, = P._parse(raw, [c], stalk=True)['verdicts']
    assert verdict['status'] == 'stalking' and verdict['fomo'] is None


@pytest.mark.parametrize('stalk', [False, True])
@pytest.mark.parametrize('trigger', [None, {'kind': 'crowd_heat', 'value': 90},
                                     {'kind': 'buyers_lead_5m', 'value': 50}, {'kind': [], 'value': 1}])
def test_unwatchable_stalking_is_a_pass_without_a_model_retry(stalk, trigger):
    row = dict(symbol='A', model_symbol='A', network='base', mint='0x' + 'a' * 40, pool='0x' + 'b' * 40)
    call = dict(symbol='A', call='stalking', reason='waiting for heat', entry='under 90')
    if trigger is not None:
        call['trigger'] = trigger
    response = json.dumps(dict(verdicts=[call], fomo=10))
    with closing(sqlite3.connect(':memory:')) as conn:
        report = P.cycle(conn, gather=lambda _: dict(candidates=[row]), charts=False, stalk=stalk,
                         reason=lambda *_: dict(text=response), place=None, clock=lambda: 1000)
    verdict, = report['verdicts']
    assert (report['state'], len(report['model_attempts']), verdict['status']) == ('completed', 1, 'pass')
    assert verdict['reason'] == 'stalk_requires_valid_machine_trigger: waiting for heat'
    assert 'trigger' not in verdict and report['orders'] == []


def test_prompt_marks_old_heat_notes_and_summary_without_changing_evidence():
    from sniper_office.services.omo_runtime import bounded_prompt

    notes = [dict(topic='mihao-absorption', note='Wait for heat under 90.'),
             dict(topic='elyt-volume-died', note='Hourly volume collapsed at heat 100.'),
             dict(topic='flow', note='Buyers led while the base held.')]
    summary = dict(day='2026-11-26', lessons='Stop re-sending until heat is back inside the 25–90 band.')
    package = dict(candidates=[], remember=notes, self_summary=summary)
    prompt = json.loads(bounded_prompt(package))
    for original, projected in zip(notes[:2], prompt['remember'][:2]):
        assert projected['topic'] == original['topic']
        assert projected['note'].startswith('[Retired hard crowd-heat gate framing.')
        assert projected['note'].endswith(original['note'])
    assert prompt['remember'][2] == notes[2]
    assert prompt['self_summary']['lessons'] == summary['lessons']
    assert 'Retired hard crowd-heat gate' in prompt['self_summary']['note']
    assert notes[0]['note'] == 'Wait for heat under 90.'


def test_retired_refusal_is_annotated_without_policy_flag():
    from sniper_office.services.omo_runtime import bounded_prompt

    row = dict(model_symbol='A')
    refusal = dict(rule_id='crowd_heat', reason='omo_gate:crowd_heat', count=2)
    package = dict(candidates=[row], follow_up=dict(last_gate_refusal=refusal, entry='crowd heat falls under 90'),
                   coin_dossiers=[dict(network='base', mint='a', calls=[dict(order=dict(
                       state='refused', reason='omo_gate:crowd_heat'))])])
    prompt = json.loads(bounded_prompt(package))
    projected = prompt['follow_up']['last_gate_refusal']
    dossier_order = prompt['coin_dossiers'][0]['calls'][0]['order']
    assert projected['current_gate_status'] == dossier_order['current_gate_status'] == 'obsolete'
    assert prompt['follow_up']['entry'].startswith('[Retired hard crowd-heat gate framing.')
    assert 'current_gate_status' not in refusal
    safety = dict(rule_id='liquidity_usd', reason='rug_rail:liquidity_usd', count=2)
    package['follow_up']['last_gate_refusal'] = safety
    assert json.loads(bounded_prompt(package))['follow_up']['last_gate_refusal'] == safety


def test_invalid_output_retries_once_and_keeps_redacted_receipts(tmp_path):
    path = tmp_path / 'cycles.db'
    calls = []
    secret = 'sk-secret-fixture-123'
    timings = [dict(ended_by='result', duration_s=n, last_stream_message_age_s=0) for n in (80, 99)]
    replies = iter([dict(text='{"unknown":"' + secret, cost_usd=.01, model_usage={'charged_tokens': 200},
                         model_timing=timings[0]),
                    dict(text='{"verdicts":[],"fomo":30}', cost_usd=.02, model_usage={'charged_tokens': 300},
                         model_timing=timings[1])])

    def reason(system, package):
        calls.append(system)
        return next(replies)

    with closing(sqlite3.connect(path)) as conn:
        row = P.cycle(conn, gather=lambda now: dict(candidates=[]), reason=reason, place=None, clock=lambda: 1000)
    assert len(calls) == 2 and 'complete JSON object' in calls[1]
    assert row['state'] == 'completed' and row['cost_usd'] == pytest.approx(.03)
    assert [attempt['model_usage']['charged_tokens'] for attempt in row['model_attempts']] == [200, 300]
    assert [attempt['model_timing'] for attempt in row['model_attempts']] == timings
    assert row['model_timing'] == timings[-1]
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
    from sniper_office.desk import j7
    from sniper_office.services import omo_runtime as R

    j7_db = tmp_path / 'j7.db'
    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(actor='old-omo', role='omo', ledger_epoch='omo-1',
                                    desk_db=str(tmp_path / 'desk.db'), ledger_db=str(tmp_path / 'ledger.db'),
                                    j7_db=str(j7_db))))
    runtime = R.Runtime(dict(paper_seat_config=paper, model_seat=dict(actor='p'), networks=['base'], search_max=0))
    monkeypatch.setattr(runtime, '_seat', lambda: None)
    mint = lambda i: '0x' + format(i, '040x')
    signals = [(f's{i}', i, 'armed' if i % 2 else 'watch', 990 - i, 1000 if i == 8 else 1100, 'buy', None)
               for i in range(1, 9)]
    signals += [('expired', 0, 'armed', 999, 999.9, 'buy', None),
                ('tracked', 9, 'tracked', 998, 1100, 'buy', None),
                ('unknown-window', 10, 'watch', 998, None, 'buy', None),
                ('skipped', 11, 'watch', 998, 1100, 'buy', None),
                ('newer-tracked', 1, 'tracked', 997, 1100, 'buy', None),
                ('newer-expired', 2, 'armed', 996, 999, 'buy', None),
                ('thesis', 1, 'tracked', 980, None, 'thesis', 'early holders still loading')]
    with closing(sqlite3.connect(j7_db)) as conn, conn:
        conn.executescript(j7.SCHEMA)
        for signal_id, coin, tier, seen, until, side, thesis in signals:
            conn.execute('''INSERT INTO j7_signals(signal_id,kind,trader_id,handle,chain,token,symbol,side,
                                usd,text,recv_at,ticket_id,watch_until,outcome_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                         (signal_id, 'fomo', signal_id, f'h{coin}', 'base', mint(coin), f'J{coin}', side,
                          50, thesis, seen, signal_id, until,
                          json.dumps(dict(n_ticks=90, ret_pct=20)) if signal_id == 's1' else None))
            conn.execute('''INSERT INTO desk_tickets(ticket_id,network_id,mint,stage,verdict,reason,ts,inputs_json)
                                VALUES(?,?,?,'hard_filter',?,'j7_signal','fixture',?)''',
                         (signal_id, 'base', mint(coin), 'SKIP' if signal_id == 'skipped' else 'PASS',
                          json.dumps(dict(evidence=dict(trader=dict(tier=tier, stats=dict(hits=1)))))))
    monkeypatch.setattr(R, '_screen', lambda *a: [])
    reads = []

    def read_pair(mint, chain, pool=None):
        reads.append(mint)
        return dict(pair=mint), 1000, None

    monkeypatch.setattr(R.market, 'read_pair', read_pair)
    screened = [dict(source='omo_screen', network='base', mint=mint(i), pool=mint(i), symbol=f'K{i}')
                for i in (0, 9, 10, 11, *range(100, 110))]
    monkeypatch.setattr(R.omo_screen, 'scan', lambda *a: screened)
    package = runtime.gather(1000)
    candidates = package['candidates']
    sources = [c['source'] for c in candidates]
    assert sources == ['j7'] * R.J7_MAX + ['omo_screen'] * R.SCREEN_FILLER
    assert R.J7_MAX == 8 and R.SCREEN_FILLER <= 4
    assert [c['signal_id'] for c in candidates[:8]] == [f's{i}' for i in range(1, 9)]
    assert {c['tier'] for c in candidates[:8]} == {'armed', 'watch'}
    assert reads == [mint(i) for i in range(1, 9)]
    assert [c['mint'] for c in candidates[8:]] == [mint(i) for i in (0, 9, 10, 11)]
    assert [(c['traders'][0]['tier'], c['traders'][0]['watch_until']) for c in candidates[8:]] == [
        ('armed', 999.9), ('tracked', 1100), ('watch', None), ('watch', 1100)]
    first = candidates[0]
    assert [t['thesis'] for t in first['traders']] == [None, None, 'early holders still loading']
    assert first['traders'][0]['handle'] == 'h1' and first['traders'][0]['stats'] == dict(hits=1)
    assert 'items' not in package['copy_signals']
    model_input = json.loads(R.bounded_prompt(package))
    traders = model_input['candidates'][0]['traders']
    assert traders[2]['thesis'] == 'early holders still loading'
    assert traders[1]['tested_history'] == dict(past_signals=1, windows_closed=1, scored=1, unpriced_windows=0,
                                               hit_rate=1.0, mean_ret_pct=20, median_ret_pct=20)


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
    assert a.pop('thesis_facts')['state'] == 'known' and b.pop('thesis_facts')['state'] == 'unknown'
    a.pop('flow_60m'), b.pop('flow_60m'), a.pop('chart'), b.pop('chart')
    assert a == dict(symbol='A', network='base', mint=full['mint'], fomo_theses=dict(state='known', count=2, reason=None),
                     traders=1, story_matches=3, research=True, web=True, dossier=True)
    assert b['fomo_theses'] == dict(state='unknown', count=None, reason='outside_research_shortlist')
    assert (b['traders'], b['story_matches'], b['research'], b['web'], b['dossier']) == (None, None, False, False, False)


def test_evidence_receipt_keeps_followed_trader_flow_separate_from_theses(tmp_path):
    from sniper_office.services.omo_pipeline import evidence_receipts, trader_flow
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
            ('base', '0x' + 'aa' * 20, 'thesis', 1.0, now - 10), ('base', '0x' + 'aa' * 20, 'buy', 7.0, now + 5),
            ('bsc', '0x' + 'aa' * 20, 'sell', 90.0, now - 150), ('base', '0x' + 'aa' * 20, 'sell', 1.0, now - 3600),
            ('solana', cold['mint'].lower(), 'sell', 120.0, now - 50)])
    h, c = evidence_receipts([hot, cold], [], now, trader_flow(str(j7), [hot, cold], now))
    assert h['flow_60m'] == dict(state='known', basis='stored_j7_signals', buys=2, buy_usd=50.0, buy_usd_n=1,
                                sells=1, sell_usd=30.0, sell_usd_n=1, reason=None)
    assert c['flow_60m'] == dict(state='known', basis='stored_j7_signals', buys=0, buy_usd=0.0, buy_usd_n=0,
                                sells=0, sell_usd=0.0, sell_usd_n=0, reason=None)
    assert c['thesis_facts'] == dict(state='unknown', fetched_at=None, reason='rate_limited')
    missing = evidence_receipts([hot], [], now, trader_flow(str(tmp_path / 'none.db'), [hot], now))[0]['flow_60m']
    assert missing == dict(state='unknown', basis='stored_j7_signals', buys=None, buy_usd=None, buy_usd_n=None,
                           sells=None, sell_usd=None, sell_usd_n=None, reason='j7_unavailable')


def test_copy_flow_handles_lossy_move_type_keys_and_unrepresentable_totals(tmp_path):
    now = 10_000
    evm = dict(network='base', mint='0x' + 'ab' * 20)
    move = dict(network='sui', mint='0x42::Coin::Asset')
    j7 = tmp_path / 'j7.db'
    with closing(sqlite3.connect(j7)) as conn, conn:
        conn.execute('CREATE TABLE j7_signals(chain TEXT, token TEXT, side TEXT, usd REAL, recv_at REAL)')
        conn.executemany('INSERT INTO j7_signals VALUES(?,?,?,?,?)', [
            ('base', evm['mint'], 'buy', 1e308, now - 10), ('base', evm['mint'], 'buy', 1e308, now - 20),
            ('sui', move['mint'].lower(), 'sell', 300, now - 20)])
    rows = [evm, move]
    extreme, ambiguous = [doc['flow_60m'] for doc in P.evidence_receipts(rows, [], now, P.trader_flow(j7, rows, now))]
    assert (extreme['buys'], extreme['buy_usd_n'], extreme['buy_usd']) == (2, 2, None)
    assert extreme['reason'] == 'j7_usd_total_unavailable'
    assert ambiguous['state'] == 'unknown' and ambiguous['reason'] == 'j7_token_identity_case_unavailable'
    assert ambiguous['sells'] is None


@pytest.mark.parametrize('stalk', [False, True])
def test_model_gets_exact_market_facts_and_receipted_copy_flow(tmp_path, stalk):
    from sniper_office.services.omo_runtime import bounded_prompt

    now = 10_000
    mint = '0x' + 'aa' * 20
    row = dict(symbol='A', model_symbol='A', network='base', mint=mint, pool='p',
               market=dict(state='observed', listed_links=[dict(kind='social', url='https://example.com/a')],
                           run_up_pct=dict(m5=None, h1=0, h6=-10.5, h24=float('inf'))),
               real=False, chg5m=0, chg24h=0)
    j7 = tmp_path / 'j7.db'
    with closing(sqlite3.connect(j7)) as conn, conn:
        conn.execute('CREATE TABLE j7_signals(chain TEXT, token TEXT, side TEXT, usd REAL, recv_at REAL)')
        conn.executemany('INSERT INTO j7_signals VALUES(?,?,?,?,?)', [
            ('base', mint, 'buy', 200, now - 10), ('base', mint, 'sell', None, now - 20)])
    package = dict(candidates=[row], **(dict(follow_up={}) if stalk else {}))
    inputs = []

    def reason(_, supplied):
        inputs.append(json.loads(bounded_prompt(supplied)))
        return dict(text='{"verdict":{"status":"pass","reason":"late"}}' if stalk else '{"verdicts":[]}')

    with closing(sqlite3.connect(':memory:')) as conn:
        doc = P.cycle(conn, gather=lambda _: package, reason=reason, place=None, charts=False, clock=lambda: now,
                      stalk=stalk, j7_db=str(j7))
    candidate, = inputs[0]['candidates']
    assert (candidate['chg5m'], candidate['chg1h'], candidate['chg6h'], candidate['chg24h']) == (None, 0, -10.5, None)
    assert (candidate['real'], candidate['has_site'], candidate['socials']) == (False, False, ['https://example.com/a'])
    assert candidate['flow_60m'] == doc['evidence_receipts'][0]['flow_60m']
    assert candidate['flow_60m']['sells'] == 1 and candidate['flow_60m']['sell_usd'] is None

    row['market'] = dict(state='unknown', presence_state='unknown', listed_links=[])
    candidate, = json.loads(bounded_prompt(package))['candidates']
    assert candidate['socials'] is None and candidate['has_site'] is None
    assert all(candidate[key] is None for key in ('chg5m', 'chg1h', 'chg6h', 'chg24h'))


def test_model_preserves_provider_site_presence_beyond_display_byte_budget():
    from sniper_office.desk.feed import listed_links
    from sniper_office.services.omo_runtime import bounded_prompt

    url = 'https://example.com/' + '界' * 100
    links = listed_links(dict(info=dict(websites=[dict(url=url)], socials=[dict(url=url)])))
    assert len(url) == 120 and len(url.encode()) == 320 and len(links) == 2
    row = dict(symbol='A', model_symbol='A', network='base', mint='x', pool='p',
               market=dict(state='observed', listed_links=links))
    candidate, = json.loads(bounded_prompt(dict(candidates=[row])))['candidates']
    assert candidate['has_site'] is True and candidate['socials'] == []


def test_ten_theses_reach_model_and_receipt_as_facts_instead_of_a_saturated_score():
    from sniper_office.services.omo_runtime import bounded_prompt

    now = 10_000
    timestamp = datetime.fromtimestamp(now - 60, timezone.utc).isoformat()
    board = dict(state='known', fetched_at=now - 3, thesis_total=18, limited=True,
                 theses=[dict(time=timestamp, text='bullish') for _ in range(10)])
    row = dict(symbol='A', model_symbol='A', network='base', mint='a', pool=None,
               market=dict(fomo_theses=board, crowd_heat=dict(score=100)))
    inputs = []

    def reason(_, package):
        inputs.append(json.loads(bounded_prompt(package)))
        return dict(text='{"verdicts":[],"fomo":0}')

    with closing(sqlite3.connect(':memory:')) as conn:
        cycle = P.cycle(conn, gather=lambda _: dict(candidates=[row]), reason=reason,
                        place=None, charts=False, clock=lambda: now)
    market = inputs[0]['candidates'][0]['market']
    facts = market['thesis_facts']
    assert facts['theses_all_time'] == facts['theses_15m'] == facts['theses_60m'] == 'at least 10'
    assert facts['sample_size'] == 10 and facts['provider_total_hint'] == 18
    assert facts['fetched_at'] == now - 3 and facts['as_of'] == now
    assert market['fomo_theses']['text_sample_size'] == len(market['fomo_theses']['theses']) == 1
    assert 'crowd_heat' not in market
    assert cycle['evidence_receipts'][0]['thesis_facts'] == facts
    assert 'heat' not in cycle['evidence_receipts'][0]


@pytest.mark.parametrize('stalk', [False, True])
def test_empty_thesis_board_uses_a_small_model_projection_but_retains_its_facts(stalk):
    from sniper_office.services.omo_runtime import bounded_prompt

    board = dict(state='known', fetched_at=990, thesis_total=0, limited=False, theses=[])
    row = dict(model_symbol='A', market=dict(fomo_theses=board))
    facts = P.omo_theses.facts(board, 1000)
    row['market']['thesis_facts'] = facts
    package = dict(candidates=[row])
    if stalk:
        package['follow_up'] = {}
    market = json.loads(bounded_prompt(package))['candidates'][0]['market']
    assert market == dict(thesis_facts=dict(state='known', fetched_at=990, sample_size=0))
    assert facts['theses_15m'] == facts['theses_all_time'] == 0

    uncertain = dict(board, limited=True, thesis_total=8)
    row['market']['thesis_facts'] = P.omo_theses.facts(uncertain, 1000)
    market = json.loads(bounded_prompt(package))['candidates'][0]['market']
    assert market['thesis_facts']['sample_limited'] and market['thesis_facts']['provider_total_hint'] == 8


def test_required_and_followed_coins_get_two_text_excerpts_without_shrinking_fact_counts():
    from sniper_office.services.omo_runtime import bounded_prompt

    theses = [dict(text=f'Thesis {i}') for i in range(5)]
    board = dict(state='known', theses=theses, thesis_total=5)
    facts = P.omo_theses.facts(board, 1000)
    rows = [dict(model_symbol=str(i), market=dict(fomo_theses=board, thesis_facts=facts), **fields)
            for i, fields in enumerate(({}, dict(required_verdict=True), dict(source='j7')))]
    markets = [row['market'] for row in json.loads(bounded_prompt(dict(candidates=rows)))['candidates']]
    assert [market['fomo_theses']['theses'] for market in markets] == [theses[:1], theses[:2], theses[:2]]
    assert all(market['thesis_facts']['sample_size'] == 5 for market in markets)
    assert board['theses'] == theses


def test_full_look_can_place_a_buy_without_model_generated_fomo():
    row = dict(symbol='A', model_symbol='A', network='base', mint='a', pool='p')
    response = json.dumps(dict(verdicts=[dict(symbol='A', call='buying', reason='buyers led')]))
    with closing(sqlite3.connect(':memory:')) as conn:
        cycle = P.cycle(conn, gather=lambda _: dict(candidates=[row]), charts=False,
                        reason=lambda *_: dict(text=response), place=lambda *_: dict(state='queued'), clock=lambda: 1000)
    assert cycle['state'] == 'completed' and len(cycle['model_attempts']) == 1
    assert cycle['orders'][0]['state'] == 'queued'


def test_thesis_windows_direction_and_latest_known_author_position():
    now = 10_000
    rows = [
        (900, 'Alice', 'bullish and accumulating', 'holding', 10),
        (901, 'alice', 'selling', 'closed', 200),
        (3600, 'bob', 'I don’t buy, short term only', 'closed', -5),
        (3601, 'cat', 'Bullish but selling', 'holding', 25),
        (-1, None, None, None, None),
    ]
    board = dict(state='known', fetched_at=now, thesis_total=5, limited=False, theses=[
        dict(time=datetime.fromtimestamp(now - age, timezone.utc).isoformat(),
             author=author, text=body, position_state=position, pnl_pct=pnl)
        for age, author, body, position, pnl in rows])
    facts = P.evidence_receipts([dict(network='base', mint='a', market=dict(fomo_theses=board))], [], now)[0]['thesis_facts']
    assert facts['theses_15m'] == 'at least 1' and facts['theses_60m'] == 'at least 3'
    assert facts['theses_all_time'] == 5 and facts['undated_or_future'] == 1 and facts['newest_thesis_age_s'] == 900
    assert facts['direction'] == dict(bullish=1, bearish=1, unclear=3)
    assert facts['authors'] == dict(holding=2, closed=1, unknown=0, pnl_sample_size=3,
                                    median_pnl_pct=10, max_pnl_pct=25)
