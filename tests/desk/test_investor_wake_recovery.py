"""Investor admission and typed provider recovery through the real host lifecycle."""

from contextlib import closing, nullcontext
import json
import sqlite3
from types import SimpleNamespace

import pytest

from sniper_office import quota_measurement as Q, seat_host as H, seat_main, work
from sniper_office.desk import invest_wake
from sniper_office.services import invest_queue as queue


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
                 epoch='ep', family='codex', account_alias='a', account_max_age_s=300, uncapped=True,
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
        start=lambda: None, stop=lambda: True, sleep_until=None, tainted=False, operator_mail=False,
        actor=kw['actor'], epoch=kw['epoch'], generation=kw['generation'], incarnation=kw['incarnation'], plugin_state={}))
    launches = []

    def child(argv, *, input_bytes, **kwargs):
        launches.append(json.loads(input_bytes))
        output = json.dumps(dict(kind='result', result_id=f'r{len(launches)}', usage=COUNTS, is_error=False)).encode()
        return dict(outcome='success', stdout=output, returncode=0)

    def admission(state='ready', reason=None, at=NOW, **extra):
        guard_path.write_text(json.dumps(dict(state=state, reason=reason, at=at, **extra)))

    monkeypatch.setattr(H, 'run_child', child)
    admission()
    try:
        yield s, admission, launches
    finally:
        s.office.close()
        s.quota.close()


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


def test_investor_provider_lock_retry_rechecks_admission_and_keeps_exact_pending_operator_mail(invest_admission_seat, monkeypatch):
    s, admission, launches = invest_admission_seat
    current = [NOW]
    s.clock = lambda: current[0]
    s.state['session_id'] = '00000000-0000-0000-0000-000000000001'
    s._read_note = lambda: 'saved handover'
    message_id = _operator_dm(s)
    _provider_locked_child(monkeypatch, launches)
    admission('paused', 'invest_hourly_cap', operator_mail_only=True)

    assert s.tick() == 'wake:mail:off'
    assert len(launches) == 1 and launches[0]['require_host_admission_retry'] is True
    assert s.state['session_id'] is None and s.state['incarnation'] == 2 and s.state['note_pending'] is True
    assert s.office.execute('SELECT incarnation FROM office_v2_roster').fetchone() == (2,)
    assert s.office.execute('SELECT message_id FROM office_dm_pending').fetchone() == (message_id,)
    recorded = json.loads(s.quota.execute('SELECT payload_json FROM quota_wakes').fetchone()[0])
    assert (recorded['incarnation'], recorded['outcome']) == ('1', 'failed')

    current[0] = s.state['not_before'] + 1
    assert s.tick() == 'parked:host_guard:guard_stale'
    assert len(launches) == 1
    admission('paused', 'invest_hourly_cap', at=current[0], operator_mail_only=True)
    assert s.tick() == 'wake:mail:off'
    assert launches[1]['session_id'] is None and message_id in launches[1]['prompt']
    assert s.office.execute('SELECT message_id FROM office_dm_pending').fetchone() is None


def test_investor_provider_lock_releases_exact_old_lease_and_retry_reclaims(invest_admission_seat, tmp_path, monkeypatch):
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
        assert len(launches) == 1 and s.state['incarnation'] == 2
        assert queue.claimed(journal, owner='investor:1', now=NOW) == []
        assert journal.execute('SELECT state, attempts FROM invest_queue').fetchone() == ('pending', 0)
        current[0] = s.state['not_before'] + 1
        admission(at=current[0])
        assert current[0] < NOW + 120
        assert s.tick() == 'wake:invest_queue:off'
        assert len(launches) == 2 and launches[1]['session_id'] is None
        assert [(lease['owner'], lease['epoch']) for lease in leases] == [('investor:1', 1), ('investor:2', 2)]
        assert leases[0]['token'] != leases[1]['token']


@pytest.mark.parametrize('mismatch', [None, 'actor', 'epoch', 'generation', 'incarnation', 'roster'])
def test_investor_passes_only_exact_post_recovery_lease_bindings_to_host_tools(
        invest_admission_seat, tmp_path, monkeypatch, mismatch):
    s, _, launches = invest_admission_seat
    journal_path = tmp_path / 'invest.sqlite'
    s.cfg['omo_pipeline_db'] = str(journal_path)
    s.state['session_id'] = 'missing-session'
    s._read_note = lambda: 'saved handover'
    monkeypatch.setattr(H.R, 'session_exists', lambda *a, **kw: False)
    s.plugins.add_wake_source(invest_wake.wake_source)

    started = []
    original_tools = H.T.SeatTools

    def tools(**kwargs):
        tool = original_tools(**kwargs)
        if mismatch in ('actor', 'epoch', 'generation', 'incarnation'):
            current = getattr(tool, mismatch)
            setattr(tool, mismatch, current + 1 if isinstance(current, int) else 'different')
        tool.start = lambda: started.append(dict(tool.plugin_state))
        return tool

    monkeypatch.setattr(H.T, 'SeatTools', tools)
    if mismatch == 'roster':
        def prompt(*args):
            s.office.execute('UPDATE office_v2_roster SET epoch_id=? WHERE actor_id=?', ('changed', s.actor))
            return 'host prompt'

        s._prompt = prompt

    with closing(sqlite3.connect(journal_path)) as journal:
        item = queue.enqueue(journal, source_key='watch:one', kind='held_review', priority=0, tier='health_check',
                             network='bsc', mint='0x'+'ab'*20, now=NOW)
        assert s.tick() == 'wake:invest_queue:off'
        assert s.state['incarnation'] == 2 and len(launches) == 1
        claimed, = queue.claimed(journal, owner=f'{s.actor}:2', now=NOW)
        snapshot, = started
        if mismatch is None:
            binding, = snapshot['invest_wake_leases']
            assert binding['item_id'] == item['id']
            assert dict(binding['lease']) == claimed['lease']
            assert (binding['network'], binding['mint'], binding['claimed_at'], binding['baseline_seq']) == (
                claimed['network'], claimed['mint'], claimed['claimed_at'], claimed['baseline_seq'],
            )
        else:
            assert 'invest_wake_leases' not in snapshot
        assert all(value not in json.dumps(launches[0]) for value in (
            claimed['lease']['token'], claimed['lease']['owner'], claimed['mint'], 'lease_bindings',
        ))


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
