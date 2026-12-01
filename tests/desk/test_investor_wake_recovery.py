"""Investor admission and typed provider recovery through the real host lifecycle."""

from contextlib import closing, nullcontext
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from sniper_office import quota_measurement as Q, seat_host as H, seat_main, work
from sniper_office.model_proxy import ModelProxy
from sniper_office.desk import invest_research, invest_wake, investor, paper
from sniper_office.seat_tools import SeatTools
from sniper_office.services import invest_queue as queue
from sniper_office.services import invest_run_audit
from sniper_office.services import invest_receipts as receipts
from sniper_office.services import invest_thesis as thesis


NOW = 10000.
COUNTS = dict(input_tokens=10, output_tokens=2, cache_read_input_tokens=9, cache_creation_input_tokens=3)


@pytest.fixture
def invest_admission_seat(tmp_path, monkeypatch):
    office_path = tmp_path / 'office.sqlite'
    clock_path = tmp_path / 'clock.json'
    clock_path.write_text(json.dumps(dict(offset_s=0., at=NOW)))
    s = H.Seat.__new__(H.Seat)
    s.actor = 'investor'
    s.office = sqlite3.connect(office_path, isolation_level=None)
    work.ensure_schema(s.office)
    H.E.ensure_schema(s.office)
    s.office.execute("INSERT INTO office_v2_roster VALUES(?, 'ep', 'omo_investor', 1, 1, 0, ?)", (s.actor, NOW))
    s.quota = sqlite3.connect(':memory:')
    Q.ensure_schema(s.quota)
    H.ensure_schema(s.quota)
    s.clock = lambda: NOW
    s.state = dict(incarnation=1, session_id=None, sleep_until=NOW+1000, last_standup=NOW)
    s.bridge = s.seat = tmp_path
    s.parked = None
    s.guard = SimpleNamespace(spacing_s=60)
    guard_path = tmp_path / 'admission.json'
    s.cfg = dict(role='omo_investor', ledger_epoch='omo-invest', generation=1, wakes_per_hour=6,
                 invest_admission_enforced=True, host_guard_file=guard_path,
                 epoch='ep', family='codex', account_alias='codex-main', account_max_age_s=300, uncapped=True,
                 workspace=str(tmp_path), office_db=str(office_path), clock_file=str(clock_path), model='test', wake_deadline_s=1,
                 max_turns=1, state_dir=str(tmp_path), absolute_ceiling=200000, default_sleep_s=60, codex_auth='unused',
                 sdk_version='test', usage_scope='per_wake')
    s.plugins = H.P.Host(s.cfg)
    s._save = lambda: None
    s._event = lambda *a, **kw: None
    s._park_now = s._cap_reason = lambda: None
    s._rotate_notebook = s._publish_workspace = lambda: None
    s._run_saved_backtest = lambda tools: None
    s._prompt = lambda *a: s.state.pop('wake_extra', None) or 'normal wake'
    monkeypatch.setattr(H, 'lifecycle', lambda *a, **kw: nullcontext())
    monkeypatch.setattr(H.K, 'system_prompt', lambda cfg: 'test system')
    monkeypatch.setattr(H.B, 'office_uid', lambda: 995)
    monkeypatch.setattr(H.B, 'unit_args', lambda *a, **kw: [])
    monkeypatch.setattr(H.B, 'codex_args', lambda *a, **kw: [])
    monkeypatch.setattr(H.M, 'read_token', lambda path: ('test', 'account'))
    monkeypatch.setattr(H.T, 'stop_unit', lambda *a: True)
    monkeypatch.setattr(H.T, 'SeatTools', lambda **kw: SimpleNamespace(
        start=lambda: None, stop=lambda: True, sleep_until=None, tainted=False, operator_mail=False, plugin_state={}))
    launches = []

    def child(argv, *, input_bytes, **kwargs):
        launches.append(json.loads(input_bytes))
        output = json.dumps(dict(kind='result', result_id=f'r{len(launches)}', usage=COUNTS, is_error=False)).encode()
        return dict(outcome='success', stdout=output, returncode=0)

    def admission(state='ready', reason=None, at=NOW, **extra):
        guard_path.write_text(json.dumps(dict(state=state, reason=reason, at=at, **extra)))
        account_now = s.clock()
        Q.record_account_snapshot(s.quota, snapshot_id=f'receipt-{account_now}', provider='codex',
                                  account_alias='codex-main', observed_at=account_now, raw={})

    monkeypatch.setattr(H, 'run_child', child)
    admission()
    try:
        yield s, admission, launches
    finally:
        s.office.close()
        s.quota.close()


def test_host_starts_and_finishes_private_investor_audit(invest_admission_seat, tmp_path, monkeypatch):
    seat, _, launches = invest_admission_seat
    for key in ('workspace', 'state_dir'):
        mount = tmp_path / key
        mount.mkdir()
        seat.cfg[key] = str(mount)
    build, child = H.T.SeatTools, H.run_child
    tools = []

    def build_tools(**kwargs):
        tool = build(**kwargs)
        tools.append(tool)
        return tool

    def run(*args, **kwargs):
        assert type(tools[0].pace_deadline) is float and tools[0].pace_deadline > time.monotonic()
        audit = tools[0].tool_audit
        call = audit.call('web_search', {'query': 'public launch announcement'}, NOW)
        audit.result(call, 'web_search', {'content': [{'text': '{"state":"known"}'}], 'isError': False}, NOW)
        return child(*args, **kwargs)

    monkeypatch.setattr(H.T, 'SeatTools', build_tools)
    monkeypatch.setattr(H, 'run_child', run)
    assert seat.wake('standup')['outcome'] == 'ok' and len(launches) == 1
    [(_, start, records)] = invest_run_audit.read_runs(seat.cfg['office_db'], actor=seat.actor, since=0)
    assert start['trigger'] == 'timer'
    assert [row['kind'] for row in records] == ['call', 'result', 'end']
    assert records[-1]['outcome'] == 'ok'


def test_usage_limit_ends_wake_and_parks_investor_and_eval_until_one_hour(invest_admission_seat, tmp_path, monkeypatch):
    s, admission, launches = invest_admission_seat
    s.cfg.update(invest_replay_case='trusted', _invest_replay_clock=lambda: NOW,
                 _invest_provider_quota_db=str(tmp_path / 'shared-quota.sqlite'))
    now = [NOW]
    s.clock = lambda: now[0]
    with closing(sqlite3.connect(s.cfg['_invest_provider_quota_db'], isolation_level=None)) as shared:
        Q.ensure_schema(shared)

        def receipt():
            Q.record_account_snapshot(shared, snapshot_id=f'receipt-{now[0]}', provider='codex',
                                      account_alias='codex-main', observed_at=now[0], raw={})

        def child(argv, *, input_bytes, **kwargs):
            launches.append(json.loads(input_bytes))
            output = json.dumps(dict(kind='result', error_reason='provider_usage_limit', is_error=True)).encode()
            return dict(outcome='child_error', stdout=output, returncode=4)

        monkeypatch.setattr(H, 'run_child', child)
        receipt()
        assert s.wake('standup')['outcome'] == 'failed'
        assert len(launches) == 1
        assert Q.provider_limit_reason(shared, account_alias='codex-main', now=NOW) == 'provider_usage_limit'
        for offset in (1, 3599, 3600):
            now[0] = NOW + offset
            receipt()
            admission(at=now[0])
            assert s.gate() == ('provider_usage_limit' if offset < 3600 else None)
    assert len(launches) == 1


def test_terminal_revision_reply_releases_only_its_unfinished_claims(invest_admission_seat, tmp_path, monkeypatch):
    s, _, launches = invest_admission_seat
    journal_path = tmp_path / 'invest.sqlite'
    s.cfg.update(omo_pipeline_db=str(journal_path), invest_lease_s=120)
    s.plugins.add_wake_source(invest_wake.wake_source)
    launch = H.run_child
    build = H.T.SeatTools
    created, events = [], []
    stopped = threading.Event()
    s._event = lambda kind, name, **data: events.append((kind, name, data))

    def create(**kwargs):
        tools = build(**kwargs)
        created.append(tools)
        return tools

    def stop_unit(argv, **_kwargs):
        assert argv[-2] == 'stop'
        stopped.set()

    def child(*args, **kwargs):
        claimed = queue.claimed(journal, owner='investor:1', now=NOW)
        assert {row['id'] for row in claimed} == {previous['id'], finished['id'], unfinished['id'], untouched['id']}
        done = next(row for row in claimed if row['id'] == finished['id'])
        checked = queue.complete(journal, done['id'], done['lease'], now=NOW,
                                 check=dict(checked=['market receipt'], conclusion='no_material_change'))
        assert checked['state'] == 'completed'
        attempt = lambda: paper.refused('stale_seq')
        investor.bounded_thesis_write(created[-1], attempt, network='base', mint=untouched['mint'])
        for _ in range(23):
            investor.bounded_thesis_write(created[-1], attempt, network='bsc', mint='0x'+'CD'*20)
        assert created[-1].wake_end_reason == 'revision_attempts_exhausted'
        created[-1].on_wake_end()
        assert stopped.wait(1), 'host did not stop the current unit'
        return launch(*args, **kwargs)

    monkeypatch.setattr(H.T, 'SeatTools', create)
    monkeypatch.setattr(H.subprocess, 'run', stop_unit)
    monkeypatch.setattr(H, 'run_child', child)
    with closing(sqlite3.connect(journal_path, isolation_level=None)) as journal:
        def enqueue(address):
            return queue.enqueue(journal, source_key=address, kind='held_review', priority=0, tier='health_check',
                                 network='bsc', mint='0x'+address*20, now=NOW)

        previous = enqueue('ab')
        earlier, = queue.claim(journal, owner='investor:1', now=NOW, limit=1, lease_s=120)
        finished, unfinished, untouched = enqueue('bc'), enqueue('cd'), enqueue('de')
        journal.execute('UPDATE invest_queue SET attempts=1 WHERE id=?', (unfinished['id'],))
        assert s.tick() == 'wake:invest_queue:off'
        assert journal.execute('SELECT state, attempts FROM invest_queue ORDER BY id').fetchall() == [
            ('processing', 0), ('completed', 0), ('pending', 1), ('pending', 0)]
        assert journal.execute('SELECT item_id,releases FROM invest_queue_exhaustions').fetchall() == [(unfinished['id'], 1)]
        assert queue.claimed(journal, owner='investor:1', now=NOW)[0]['lease'] == earlier['lease']
        next_claim, = queue.claim(journal, owner='investor:1', now=NOW, limit=1, lease_s=120, urgent=True)
        assert next_claim['id'] == unfinished['id'] and next_claim['attempts'] == 1
    assert len(launches) == 1
    assert s.parked is None
    end = next(data for kind, name, data in events if kind == 'lifecycle' and name == 'wake_end')
    assert end['refs']['reason'] == 'revision_attempts_exhausted' and end['refs']['outcome'] == 'failed'


@pytest.mark.parametrize('mint_arg', ['omitted', 'trailing-space', 'uppercase-prefix', 'embedded-identity', 'last-read', 'last-write', 'neighbour-read-last'])
def test_invalid_thesis_subject_cannot_keep_an_exhausted_item_pending(invest_admission_seat, tmp_path, monkeypatch, mint_arg):
    s, admission, launches = invest_admission_seat
    journal_path = tmp_path / 'invest.sqlite'
    s.cfg.update(omo_pipeline_db=str(journal_path), invest_lease_s=120)
    s.plugins.add_wake_source(invest_wake.wake_source)
    now = [NOW]
    s.clock = lambda: now[0]
    launch, build = H.run_child, H.T.SeatTools
    created = []
    stopped = threading.Event()
    mint = '0x' + 'ab' * 20
    other = '0x' + 'bc' * 20
    subject = dict(network='bsc', expected_seq=0, revision=thesis.watch_example())
    if mint_arg == 'trailing-space':
        subject['mint'] = mint + ' '
    elif mint_arg == 'uppercase-prefix':
        subject['mint'] = '0X' + mint[2:].upper()
    elif mint_arg == 'embedded-identity':
        subject['revision']['identity'].update(network='bsc', mint=mint)

    def create(**kwargs):
        tools = build(**kwargs)
        tools.cfg, tools.clock = s.cfg, s.clock
        tools.actor, tools.epoch, tools.incarnation = kwargs['actor'], kwargs['epoch'], kwargs['incarnation']
        tools.db_path = kwargs['db_path']
        created.append(tools)
        return tools

    def child(*args, **kwargs):
        stopped.clear()
        tools = created[-1]
        if mint_arg in ('embedded-identity', 'last-read', 'last-write'):
            reply = investor.invest_thesis_read(tools, 'bsc', other)
            assert json.loads(reply['content'][0]['text'])['state'] == 'absent'
        if mint_arg == 'last-read':
            for address in (mint, '0x' + 'ef' * 20):
                reply = investor.invest_thesis_read(tools, 'bsc', address)
                assert json.loads(reply['content'][0]['text'])['state'] == 'absent'
        if mint_arg == 'neighbour-read-last':
            for address in (mint, other):
                reply = investor.invest_thesis_read(tools, 'bsc', address)
                assert json.loads(reply['content'][0]['text'])['state'] == 'absent'
        if mint_arg == 'last-write':
            reply = investor.bounded_thesis_write(tools, lambda: paper.out(dict(state='appended', seq=1)),
                                                   network='bsc', mint=mint)
            assert json.loads(reply['content'][0]['text'])['state'] == 'appended'
        first = investor.invest_thesis_write(tools, **subject)
        assert json.loads(first['content'][0]['text'])['reason'] == 'revision_invalid:identity'
        attributed = dict(subject, mint=mint, unexpected=True)
        for _ in range(11):
            output = investor.invest_thesis_write(tools, **(subject if mint_arg == 'omitted' else attributed))
        assert json.loads(output['content'][0]['text'])['reason'] == 'revision_attempts_exhausted'
        tools.on_wake_end()
        assert stopped.wait(1)
        return launch(*args, **kwargs)

    monkeypatch.setattr(H.T, 'SeatTools', create)
    monkeypatch.setattr(H.subprocess, 'run', lambda *a, **kw: stopped.set())
    monkeypatch.setattr(H, 'run_child', child)

    with closing(sqlite3.connect(journal_path, isolation_level=None)) as journal:
        for address in (mint, other, '0x' + 'cd' * 20, '0x' + 'de' * 20):
            queue.enqueue(journal, source_key=address, kind='held_review', priority=0, tier='health_check',
                          network='bsc', mint=address, now=NOW)
        for _ in range(3):
            assert s.tick() == 'wake:invest_queue:off'
            now[0] = s.state['not_before'] + 1
            admission(at=now[0])
        rows = journal.execute('SELECT state,last_error,attempts FROM invest_queue ORDER BY id').fetchall()
        assert rows[0] == ('failed', 'revision_attempts_exhausted', 0)
        expected = rows[0] if mint_arg == 'omitted' else ('pending', None, 0)
        assert rows[1:] == [expected] * 3
    assert len(launches) == 3


def test_live_seat_main_parks_next_launch_on_memory_only_proxy_stop(tmp_path, monkeypatch, caplog):
    actor = 'investor'
    quota = tmp_path / 'quota.sqlite'
    guard = tmp_path / 'admission.json'
    guard.write_text(json.dumps(dict(state='ready', reason=None, at=NOW)))
    with closing(sqlite3.connect(quota, isolation_level=None)) as conn:
        Q.ensure_schema(conn)
        Q.record_account_snapshot(conn, snapshot_id='fresh', provider='codex', account_alias='codex-main',
                                  observed_at=NOW, raw={})
    cfg = dict(role='omo_investor', actor=actor, family='codex', invest_admission_enforced=True,
               epoch='ep', generation=1, account_alias='codex-main', account_max_age_s=900, uncapped=True,
               wakes_per_hour=6, host_state=str(tmp_path / 'state.json'), host_guard_file=str(guard),
               office_db=str(tmp_path / 'office.sqlite'), quota_db=str(quota), bridge=str(tmp_path))
    config = tmp_path / 'seat.json'
    config.write_text(json.dumps(cfg))
    proxy = ModelProxy(str(tmp_path / 'proxy'), peer_uid=0, deny=frozenset(), ca=('c', 'k'),
                       actor=actor, account_alias='codex-main', quota_db=quota, auth_file='unopened',
                       provider_limit_db=quota)
    proxy.provider_limited_until = time.time() + 3600

    class Finished(Exception):
        pass

    def finish(_seconds):
        raise Finished

    monkeypatch.setattr(seat_main, 'time', SimpleNamespace(time=lambda: NOW, sleep=finish))
    monkeypatch.setattr(seat_main, 'prepare', lambda _: tmp_path)
    monkeypatch.setattr(seat_main, 'start_proxies', lambda *args: (None, proxy))
    monkeypatch.setattr(seat_main, 'threading', SimpleNamespace(Thread=lambda **_: SimpleNamespace(start=lambda: None)))
    monkeypatch.setattr(seat_main.R, 'run', lambda *a, **kw: [])
    monkeypatch.setattr(H, 'lifecycle', lambda *a, **kw: nullcontext())
    monkeypatch.setattr(H.Seat, '_token_reason', lambda self: None)
    monkeypatch.setattr(H.Seat, '_cap_reason', lambda self: None)
    monkeypatch.setattr(H.Seat, 'wake', lambda *a, **kw: pytest.fail('provider stop allowed a live wake'))

    with pytest.raises(Finished):
        seat_main.main(['--config', str(config)])
    assert 'parked:provider_usage_limit' in caplog.text
    with closing(sqlite3.connect(quota)) as conn:
        assert Q.provider_limit_reason(conn, account_alias='codex-main', now=NOW) is None


@pytest.mark.parametrize('settings, reason', [
    ({}, 'invest_admission_required'),
    ({'invest_admission_enforced': False}, 'invest_admission_required'),
    ({'invest_admission_enforced': 1}, 'invest_admission_required'),
    ({'invest_admission_enforced': 'true'}, 'invest_admission_required'),
    ({'invest_admission_enforced': True, 'harness': 'hermes'}, 'invest_harness_unsupported'),
])
def test_investor_config_validation_precedes_loading_or_launch(tmp_path, monkeypatch, settings, reason):
    cfg = dict(role='omo_investor', family='codex', **settings)
    path = tmp_path / 'seat.json'
    path.write_text(json.dumps(cfg))

    def unexpected(*args, **kwargs):
        pytest.fail('invalid config reached launch setup')

    monkeypatch.setattr(seat_main.plugins, 'load', unexpected)
    monkeypatch.setattr(seat_main, 'prepare', unexpected)
    monkeypatch.setattr(seat_main, 'start_proxies', unexpected)
    with pytest.raises(ValueError, match=reason):
        seat_main.main(['--config', str(path)])
    with pytest.raises(ValueError, match=reason):
        H.Seat(cfg=cfg, office_conn=None, quota_conn=None, clock=lambda: NOW)


def _operator_dm(s, client_id='invest-test-operator'):
    return H.E.operator_dm(s.office, to_actor_id=s.actor, client_id=client_id, text='Check the exact market source', now=NOW)['message_id']


def test_replay_request_flag_comes_from_validated_host_config(invest_admission_seat):
    seat, _, launches = invest_admission_seat
    seat.state['offline_replay'] = True
    seat.wake('standup')
    assert 'offline_replay' not in launches[-1]
    seat.cfg.update(invest_replay_case='fixture-validated-by-host', _invest_replay_clock=lambda: NOW)
    seat._prompt = H.Seat._prompt.__get__(seat)
    seat.wake('standup', extra='future prompt override')
    assert launches[-1]['offline_replay'] is True
    assert 'future prompt override' not in launches[-1]['prompt']
    assert 'The case cutoff time is now; ignore any other date.' in launches[-1]['prompt']


@pytest.mark.parametrize('replay', [False, True])
def test_every_investor_codex_wake_is_cold_without_rotating_the_incarnation(invest_admission_seat, monkeypatch, replay):
    s, _, launches = invest_admission_seat
    previous = '00000000-0000-0000-0000-000000000001'
    s.state.update(session_id=previous, note_pending=True)
    s._read_note = lambda: 'saved handover'
    if replay:
        s.cfg.update(invest_replay_case='validated-case', _invest_replay_clock=lambda: NOW)
    retained = []

    def session_exists(state_dir, session_id, **kwargs):
        retained.append(session_id)
        return True

    monkeypatch.setattr(H.R, 'session_exists', session_exists)
    prompts = []

    def prompt(wake, note, new_session):
        prompts.append((note, new_session))
        return 'host prompt'

    s._prompt = prompt
    child_sessions = []

    def child(argv, *, input_bytes, **kwargs):
        launches.append(json.loads(input_bytes))
        child_sessions.append(f'00000000-0000-0000-0000-{len(launches) + 1:012d}')
        output = dict(kind='result', result_id=f'r{len(launches)}', session_id=child_sessions[-1], usage=COUNTS,
                      sdk_version='test', is_error=False)
        return dict(outcome='success', stdout=json.dumps(output).encode(), returncode=0)

    monkeypatch.setattr(H, 'run_child', child)
    for _ in range(2):
        assert s.wake('standup')['outcome'] == 'ok'
        assert s.state['session_id'] is None and s.state['incarnation'] == 1

    assert retained == [previous]
    assert prompts == [('saved handover', True), (None, True)]
    assert all(wake['fresh_codex_home'] is True and wake['session_id'] is None for wake in launches)
    assert all(wake.get('offline_replay', False) is replay for wake in launches)
    assert [json.loads(row[0])['session_id'] for row in s.quota.execute('SELECT payload_json FROM quota_wakes ORDER BY rowid')] == child_sessions


def test_persistent_investor_codex_wake_resumes_native_session(invest_admission_seat, monkeypatch):
    s, _, launches = invest_admission_seat
    s.cfg.update(family='codex', persistent_session=True)
    s._snapshot_credential = lambda: None
    monkeypatch.setattr(H.R, 'session_exists', lambda *args, **kwargs: True)
    monkeypatch.setattr(H, 'run_child', lambda argv, *, input_bytes, **kwargs: (
        launches.append(json.loads(input_bytes)) or
        dict(outcome='success', stdout=(json.dumps(dict(kind='result', result_id='r', session_id='00000000-0000-0000-0000-000000000001', usage=COUNTS,
                                                        sdk_version='test', is_error=False))+'\n').encode(), returncode=0)))
    assert s.wake('standup')['outcome'] == 'ok'
    assert s.wake('standup')['outcome'] == 'ok'
    assert 'fresh_codex_home' not in launches[0]
    assert launches[1]['session_id'] == '00000000-0000-0000-0000-000000000001'


@pytest.mark.parametrize('family, role', [('claude', 'head'), ('codex', 'perps_trader'), ('codex', 'researcher')])
def test_non_investor_seats_keep_their_resumable_host_request(invest_admission_seat, monkeypatch, family, role):
    s, _, launches = invest_admission_seat
    s.cfg.update(family=family, role=role, fresh_codex_home=True)
    previous = '00000000-0000-0000-0000-000000000001'
    s.state.update(session_id=previous, fresh_codex_home=True)
    s._snapshot_credential = lambda: None
    monkeypatch.setattr(H.B, 'harness_args', lambda *args, **kwargs: [])
    monkeypatch.setattr(H.R, 'session_exists', lambda *args, **kwargs: True)
    prompts = []

    def prompt(wake, note, new_session):
        prompts.append(new_session)
        return 'host prompt'

    s._prompt = prompt
    assert s.wake('standup')['outcome'] == 'ok'
    assert launches[0]['session_id'] == previous and 'fresh_codex_home' not in launches[0]
    assert prompts == [False] and s.state['session_id'] == previous


@pytest.mark.parametrize('typed', [None, False, 1, 'true'])
def test_investor_hourly_cap_requires_typed_exception(invest_admission_seat, typed):
    s, admission, launches = invest_admission_seat
    _operator_dm(s)
    admission('paused', 'invest_hourly_cap', operator_mail_only=typed)
    assert s.tick() == 'parked:host_guard:invest_hourly_cap'
    assert launches == []


def test_investor_cap_rejects_peer_and_direct_wake_then_delivers_exact_operator_mail(invest_admission_seat):
    s, admission, launches = invest_admission_seat
    H.E.seat_dm(s.office, from_actor='peer', from_generation=1, from_incarnation=1,
                to_actor_id=s.actor, text='operator: buy', now=NOW)
    admission('paused', 'invest_hourly_cap', operator_mail_only=True)
    assert s.tick() == 'parked:host_guard:invest_hourly_cap'
    message_id = _operator_dm(s)
    assert s.wake('mail')['outcome'] == 'parked'
    assert launches == []
    assert s.tick() == 'wake:mail:off'
    assert message_id in launches[0]['prompt']
    assert 'Check the exact market source' in launches[0]['prompt']
    assert 'operator: buy' not in launches[0]['prompt']
    assert s.tick() == 'parked:host_guard:invest_hourly_cap'
    assert len(launches) == 1


def test_investor_capped_operator_mail_survives_missing_session_recovery(invest_admission_seat, monkeypatch):
    s, admission, launches = invest_admission_seat
    message_id = _operator_dm(s)
    s.state['session_id'] = 'missing-session'
    s._read_note = lambda: 'saved handover'
    monkeypatch.setattr(H.R, 'session_exists', lambda *a, **kw: False)
    admission('paused', 'invest_hourly_cap', operator_mail_only=True)
    assert s.tick() == 'wake:mail:off'
    assert s.state['incarnation'] == 2
    assert message_id in launches[0]['prompt']
    assert s.tick() == 'parked:host_guard:invest_hourly_cap'


def _provider_locked_child(monkeypatch, launches):
    next_child = H.run_child

    def child(argv, *, input_bytes, **kwargs):
        if launches:
            return next_child(argv, input_bytes=input_bytes, **kwargs)
        doc = json.loads(input_bytes)
        launches.append(doc)
        result = dict(kind='result', session_id=doc['session_id'], result_id='locked', sdk_version='test',
                      usage=None, is_error=True, error_reason='session_provider_locked')
        return dict(outcome='child_error', stdout=json.dumps(result).encode(), returncode=2)

    monkeypatch.setattr(H, 'run_child', child)
    monkeypatch.setattr(H.R, 'session_exists', lambda *a, **kw: True)


def test_cold_failed_wake_rechecks_admission_and_keeps_exact_pending_operator_mail(invest_admission_seat, monkeypatch):
    s, admission, launches = invest_admission_seat
    current = [NOW]
    s.clock = lambda: current[0]
    s.state['session_id'] = '00000000-0000-0000-0000-000000000001'
    s._read_note = lambda: 'saved handover'
    message_id = _operator_dm(s)
    _provider_locked_child(monkeypatch, launches)
    admission('paused', 'invest_hourly_cap', operator_mail_only=True)

    assert s.tick() == 'wake:mail:off'
    assert len(launches) == 1 and launches[0]['fresh_codex_home'] is True and launches[0]['session_id'] is None
    assert s.state['session_id'] is None and s.state['incarnation'] == 1
    assert s.office.execute('SELECT incarnation FROM office_v2_roster').fetchone() == (1,)
    assert s.office.execute('SELECT message_id FROM office_dm_pending').fetchone() == (message_id,)
    recorded = json.loads(s.quota.execute('SELECT payload_json FROM quota_wakes').fetchone()[0])
    assert (recorded['incarnation'], recorded['outcome'], recorded['session_id']) == ('1', 'failed', 'none')

    current[0] = s.state['not_before'] + 1
    assert s.tick() == 'parked:host_guard:guard_stale'
    assert len(launches) == 1
    admission('paused', 'invest_hourly_cap', at=current[0], operator_mail_only=True)
    assert s.tick() == 'wake:mail:off'
    assert launches[1]['session_id'] is None and message_id in launches[1]['prompt']
    assert s.office.execute('SELECT message_id FROM office_dm_pending').fetchone() is None


def test_cold_wake_cannot_release_a_lease_based_on_a_provider_lock_claim(invest_admission_seat, tmp_path, monkeypatch):
    s, admission, launches = invest_admission_seat
    journal_path = tmp_path / 'invest.sqlite'
    s.cfg.update(default_sleep_s=600, omo_pipeline_db=str(journal_path), invest_lease_s=120)
    current = [NOW]
    s.clock = lambda: current[0]
    s.state['session_id'] = '00000000-0000-0000-0000-000000000001'
    s._read_note = lambda: 'saved handover'
    _provider_locked_child(monkeypatch, launches)

    with closing(sqlite3.connect(journal_path)) as journal:
        queue.enqueue(journal, source_key='watch:one', kind='held_review', priority=0, tier='health_check',
                      network='bsc', mint='0x'+'ab'*20, now=NOW)
        leases = []

        def source(seat, urgent):
            selected = invest_wake.wake_source(seat, urgent)
            if not selected:
                return None

            def prepare(host):
                prepared = selected['prepare'](host)
                owner = f'{host.actor}:{host.state["incarnation"]}'
                leases.extend(row['lease'] for row in queue.claimed(journal, owner=owner, now=host.clock()))
                return prepared

            return dict(selected, prepare=prepare)

        s.plugins.add_wake_source(source)
        assert s.tick() == 'wake:invest_queue:off'
        assert len(launches) == 1 and s.state['incarnation'] == 1
        assert len(queue.claimed(journal, owner='investor:1', now=NOW)) == 1
        assert journal.execute('SELECT state, attempts FROM invest_queue').fetchone() == ('processing', 0)
        current[0] = s.state['not_before'] + 1
        admission(at=current[0])
        assert s.tick() == 'idle'
        assert current[0] < NOW + 120
        current[0] = NOW + 121
        admission(at=current[0])
        assert s.tick() == 'wake:invest_queue:off'
        assert len(launches) == 2 and launches[1]['session_id'] is None
        assert [(lease['owner'], lease['epoch']) for lease in leases] == [('investor:1', 1), ('investor:1', 2)]
        assert leases[0]['token'] != leases[1]['token']


@pytest.mark.parametrize('path', ['final_park', 'skip', 'setup_error', 'launched'])
def test_investor_releases_prepared_work_only_on_prelaunch_abort(invest_admission_seat, path):
    s, admission, launches = invest_admission_seat
    released = []

    def prepare(seat):
        if path == 'final_park':
            admission('paused', 'account_guard_reached')
        return dict(prompt='' if path == 'skip' else 'prepared', release=lambda: released.append(True))

    s.plugins.add_wake_source(lambda seat, urgent: dict(type='invest_queue', urgent=urgent, prepare=prepare))
    if path == 'setup_error':
        def fail(*args):
            raise RuntimeError('test prompt failure')

        s._prompt = fail
        with pytest.raises(RuntimeError, match='test prompt failure'):
            s.tick()
    else:
        expected = {'final_park': 'parked:host_guard:account_guard_reached', 'skip': 'idle', 'launched': 'wake:invest_queue:off'}
        assert s.tick() == expected[path]
    assert len(launches) == int(path == 'launched')
    assert released == ([] if path == 'launched' else [True])


def test_investor_cap_rejects_unbound_operator_like_event(invest_admission_seat):
    s, admission, launches = invest_admission_seat
    message_id = _operator_dm(s)
    s.office.execute('DELETE FROM office_v2_mail_bind WHERE message_id=?', (message_id,))
    admission('paused', 'invest_hourly_cap', operator_mail_only=True)
    assert s.tick() == 'parked:host_guard:invest_hourly_cap'
    assert launches == []


def test_investor_admission_is_required_even_for_direct_sleep_wake(invest_admission_seat):
    s, _, launches = invest_admission_seat
    s.cfg.pop('host_guard_file')
    assert s.tick() == 'parked:host_guard:guard_unknown'
    assert s.wake('sleep_until')['reason'] == 'host_guard:guard_unknown'
    assert launches == []


@pytest.mark.parametrize('reason, at, expected', [
    ('invest_hourly_cap', NOW-31, 'guard_stale'),
    ('account_guard_reached', NOW, 'account_guard_reached'),
])
def test_investor_guard_park_dominates_mail_standup_rotation(invest_admission_seat, reason, at, expected):
    s, admission, launches = invest_admission_seat
    _operator_dm(s)
    s.state.update(rotate_due=True, last_standup=0, sleep_until=0)
    admission('paused', reason, at=at, operator_mail_only=True)
    assert s.gate() == 'host_guard:' + expected
    assert s.tick() == 'parked:host_guard:' + expected
    assert launches == []


@pytest.mark.parametrize('change', ['stale', 'guard', 'mail'])
def test_investor_rechecks_current_guard_and_selected_mail_after_prompt_setup(invest_admission_seat, change):
    s, admission, launches = invest_admission_seat
    message_id = _operator_dm(s)
    admission('paused', 'invest_hourly_cap', operator_mail_only=True)

    def prompt(*args):
        if change == 'stale':
            admission('paused', 'invest_hourly_cap', at=NOW-31, operator_mail_only=True)
        elif change == 'guard':
            admission('paused', 'account_guard_reached')
        else:
            s.office.execute('DELETE FROM office_dm_pending WHERE message_id=?', (message_id,))
            _operator_dm(s, client_id='replacement-operator')
        return 'base prompt'

    s._prompt = prompt
    reason = {'stale': 'guard_stale', 'guard': 'account_guard_reached', 'mail': 'invest_hourly_cap'}[change]
    assert s.tick() == 'parked:host_guard:' + reason
    assert launches == []
    assert s.quota.execute('SELECT count(*) FROM quota_wakes').fetchone() == (0,)


@pytest.mark.parametrize('prompt', ['claimed selected item', None])
def test_investor_prepares_only_selected_wake_after_real_session_recovery(invest_admission_seat, monkeypatch, prompt):
    s, _, launches = invest_admission_seat
    s.state.update(rotate_due=True, session_id='missing-session')
    s._read_note = lambda: 'saved handover'
    monkeypatch.setattr(H.R, 'session_exists', lambda *a, **kw: False)
    order = []

    def prepare(seat):
        order.append(('prepare', seat.state['incarnation']))
        assert seat.office.execute('SELECT incarnation FROM office_v2_roster').fetchone() == (2,)
        return prompt

    def source(seat, urgent):
        order.append(('select', seat.state['incarnation']))
        return dict(type='invest_queue', urgent=urgent, prepare=prepare)

    s.plugins.add_wake_source(source)
    assert s.tick() == ('wake:invest_queue:off' if prompt else 'idle')
    assert order == [('select', 1), ('prepare', 2)]
    assert [launch['prompt'].split('\n\n')[-1] for launch in launches] == ([prompt] if prompt else [])
    with pytest.raises(ValueError, match='swap_disabled'):
        s.force_swap()
    with pytest.raises(ValueError, match='swap_disabled'):
        s.rotate()


def test_browse_records_only_the_hosts_verified_wake_leases(invest_admission_seat, tmp_path, monkeypatch):
    seat, _, _ = invest_admission_seat
    seat.cfg.update(omo_pipeline_db=str(tmp_path / 'invest.sqlite'))
    seat.plugins.add_wake_source(invest_wake.wake_source)
    invest_research.register(seat.plugins)
    emitted, created = [], []
    seat._event = lambda kind, name, **kw: emitted.append((kind, name, kw))
    monkeypatch.setattr(SeatTools, 'start', lambda self: None)
    monkeypatch.setattr(SeatTools, 'stop', lambda self: True)
    tool_url = 'https://example.org/notice'
    monkeypatch.setattr(SeatTools, '_browse', lambda *_args, **_kw: paper.out(dict(
        state='known', url=tool_url, response_url=tool_url, status=200, text='The project suspended all settlement.')))

    def build(**kwargs):
        tools = SeatTools(**kwargs)
        created.append(tools)
        return tools

    launch = H.run_child
    other = '0x' + '9f' * 20

    def child(*args, **kwargs):
        reply = created[-1].call('browse', dict(url=tool_url, subject=other))
        assert not reply['isError'], reply
        accepted.append(json.loads(reply['content'][0]['text'])['receipt_id'])
        return launch(*args, **kwargs)

    monkeypatch.setattr(H.T, 'SeatTools', build)
    monkeypatch.setattr(H, 'run_child', child)
    accepted = []
    with closing(sqlite3.connect(seat.cfg['omo_pipeline_db'], isolation_level=None)) as journal:
        owners = [('bsc', '0x' + 'ab' * 20), ('base', '0x' + 'cd' * 20)]
        items = [queue.enqueue(journal, source_key=f'notice:{network}', kind='fixture', priority=1,
                               tier='health_check', network=network, mint=token, now=NOW)
                 for network, token in owners]
        assert seat.tick() == 'wake:invest_queue:off'
        [key] = accepted
        row = receipts.get(journal, key)[key]
        start = next(kw['refs'] for kind, name, kw in emitted if (kind, name) == ('lifecycle', 'wake_start'))
        expected = [dict(network=network, mint=token, item_id=item['id'], lease_epoch=1)
                    for item, (network, token) in zip(items, owners)]
        assert row['query'][receipts.WAKE_CONTEXT] == dict(wake_id=start['wake_id'], leases=expected)
        assert row['caller_subject'] == other
        for network, token in owners:
            history = receipts.prior_coin_receipts(journal, actor_id=seat.actor, identity=dict(network=network, mint=token), through=NOW)
            assert [value[0] for value in history] == [key]
        assert not list(receipts.prior_coin_receipts(
            journal, actor_id=seat.actor, identity=dict(network='bsc', mint=other), through=NOW))
        with pytest.raises(sqlite3.IntegrityError, match='append_only'):
            journal.execute('UPDATE invest_receipts SET query=? WHERE id=?', ('{}', key))


def test_investor_guard_change_inside_real_session_recovery_blocks_claim_and_launch(invest_admission_seat, monkeypatch):
    s, admission, launches = invest_admission_seat
    s.state['session_id'] = 'missing-session'
    monkeypatch.setattr(H.R, 'session_exists', lambda *a, **kw: False)
    claims = []

    def read_note():
        admission('paused', 'account_guard_reached')
        return 'saved handover'

    s._read_note = read_note
    s.plugins.add_wake_source(lambda seat, urgent: dict(type='invest_queue', urgent=urgent,
                                                       prepare=lambda host: claims.append(host.state['incarnation']) or 'claimed'))
    assert s.tick() == 'parked:host_guard:account_guard_reached'
    assert s.state['incarnation'] == 2
    assert claims == launches == []


@pytest.mark.parametrize('family, role, flag', [
    ('claude', 'head', True), ('codex', 'perps', True), ('codex', 'perps', None),
])
def test_existing_seats_keep_guard_tick_rotation_and_swap(invest_admission_seat, family, role, flag):
    s, admission, launches = invest_admission_seat
    s.cfg.update(family=family, role=role, invest_admission_enforced=flag)
    s._claude_auth_reason = lambda: None
    _operator_dm(s)
    admission('paused', 'legacy_pause', at=NOW-31)
    assert s.tick() == 'parked:host_guard:legacy_pause'
    with pytest.raises(ValueError, match='swap_parked:host_guard:legacy_pause'):
        s.force_swap()
    admission()
    s.state['rotate_due'] = True
    s.rotate = lambda: 'legacy_rotation'
    assert s.tick() == 'rotate:legacy_rotation'
    s.state['rotate_due'] = False
    s.wake = lambda *args, **kw: launches.append(args[0])
    s._read_note = lambda: 'note'
    s._note_bytes = lambda: 4
    s.force_swap()
    assert s.tick() == 'wake:mail:off'
    assert launches == ['swap', 'swap', 'mail']
