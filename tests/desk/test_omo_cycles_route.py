import json
import sys
import types

from floor import routes as F
import sniper_office.services as SERVICES
from test_desk_plugin import floor_get


def gets_for(tmp_path):
    return floor_get(tmp_path, '/api/office/omo-cycles')


def install(monkeypatch, recent):
    fake = types.ModuleType('sniper_office.services.omo_pipeline')
    fake.recent = recent
    monkeypatch.setitem(sys.modules, 'sniper_office.services.omo_pipeline', fake)
    monkeypatch.setattr(SERVICES, 'omo_pipeline', fake, raising=False)     # a from-import reads the package attribute once the module exists


def paged(cycles):
    def recent(path, *, limit=10, before_id=None):
        rows = [c for c in cycles if before_id is None or c['id'] < before_id][:limit]
        return dict(state='known', book_id='omo-1', cycles=rows, next_before_id=rows[-1]['id'] if len(rows) == limit else None)
    return recent


def test_the_route_validates_paging_and_passes_it_to_the_pipeline_reader(tmp_path, monkeypatch):
    seen = []
    install(monkeypatch, lambda path, *, limit=10, before_id=None: seen.append((path, limit, before_id)) or dict(state='known', book_id='omo-1', cycles=[], next_before_id=None))
    read = gets_for(tmp_path)
    got = read({'limit': ['5'], 'before_id': ['42']}, 1)
    assert 'pipeline' in got
    got.pop('pipeline')
    assert got.pop('today')['state'] == 'known' and got == dict(state='known', book_id='omo-1', cycles=[], next_before_id=None)
    assert (5, 42) in [x[1:] for x in seen] and seen[0][0].endswith('omo_pipeline.db')
    assert read({}, 1)['state'] == 'known' and (10, None) in [x[1:] for x in seen]
    for bad in ({'limit': ['0']}, {'limit': ['51']}, {'limit': ['x']}, {'before_id': ['-1']}, {'before_id': ['1', '2']}):
        assert read(bad, 1) == dict(state='unknown', reason='paging_invalid', book_id='omo-1', cycles=[], next_before_id=None)


def test_a_missing_pipeline_or_a_failing_reader_reads_unknown(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'sniper_office.services.omo_pipeline', None)      # import fails
    monkeypatch.delattr(SERVICES, 'omo_pipeline', raising=False)
    missing = gets_for(tmp_path)({}, 1)
    assert 'pipeline' in missing
    missing.pop('pipeline')
    assert missing == dict(state='unknown', reason='pipeline_not_installed', book_id='omo-1', cycles=[], next_before_id=None)
    install(monkeypatch, lambda *a, **k: 1 / 0)
    assert gets_for(tmp_path)({}, 1)['reason'] == 'pipeline_unreadable:ZeroDivisionError'


def test_the_route_adds_utc_day_totals_across_pages(tmp_path, monkeypatch):
    day = 1800000000 - 1800000000 % 86400
    cycles = [dict(id=i, at=day + 60 * i, completed_at=day + 60 * i + 30, state='completed', cost_usd=0.5,
                   orders=[dict(state='queued')] if i % 10 == 0 else [dict(state='refused', reason='omo_gate:liquidity_floor')]) for i in range(120, 0, -1)]
    cycles += [dict(id=0, at=day - 60, completed_at=day - 30, state='completed', cost_usd=9., orders=[dict(state='queued')])]      # yesterday: not counted
    install(monkeypatch, paged(cycles))
    doc = gets_for(tmp_path)({'limit': ['5']}, 1800000000)
    assert len(doc['cycles']) == 5 and doc['today'] == dict(state='known', day_start=day, cycles=120, orders_queued=12, cost_usd=60.0, cost_state='known')
    cycles[3]['cost_usd'] = None
    assert gets_for(tmp_path)({}, 1800000000)['today']['cost_state'] == 'partial'


def test_the_first_page_carries_the_latest_completed_cycle_past_a_run_of_aborts(tmp_path, monkeypatch):
    cycles = [dict(id=200, at=2000, completed_at=None, state='running', orders=[], cost_usd=None)]
    cycles += [dict(id=i, at=1000 + i, completed_at=1000 + i, state='unknown', reason='invalid_model_output', orders=[], cost_usd=None) for i in range(199, 60, -1)]
    cycles += [dict(id=60, at=1060, completed_at=1090, state='completed', fomo=71, verdicts=[dict(status='stalking')], orders=[], cost_usd=0.06)]
    cycles[-1]['triggers'] = [dict(kind='stalk')]
    cycles += [dict(id=59, at=1059, completed_at=1089, state='completed', triggers=[])]
    cycles += [dict(id=58, at=1058, completed_at=1088, state='completed', triggers=[dict(kind='heartbeat')])]
    install(monkeypatch, paged(cycles))
    read = gets_for(tmp_path)
    doc = read({'limit': ['3']}, 2100)
    assert doc['latest_completed']['id'] == 60 and doc['latest_completed']['fomo'] == 71
    assert doc['latest_completed_normal']['id'] == 59
    older = read({'limit': ['3'], 'before_id': ['150']}, 2100)
    assert 'latest_completed' not in older and 'latest_completed_normal' not in older


def test_halted_pipeline_and_interrupted_cycle_are_reported_without_changing_stored_rows(tmp_path, monkeypatch):
    cycle = dict(id=616, at=1000, thinking_at=1010, completed_at=None, state='running')
    install(monkeypatch, paged([cycle]))
    monkeypatch.setattr(F, 'unit_states', lambda **_: {
        'office-omo-pipeline': dict(active='inactive', enabled='disabled'),
    })
    monkeypatch.setattr(F, '_omo_last_stop', lambda: 1030, raising=False)
    doc = gets_for(tmp_path)({}, 1100)
    assert doc['pipeline'] == dict(state='halted', since=1030, age_s=70, last_cycle_at=1010)
    assert doc['cycles'][0]['outcome'] == dict(state='interrupted', reason='pipeline_halted', ended_by=None)
    assert doc['cycles'][0]['state'] == cycle['state'] == 'running'
    assert 'outcome' not in cycle


def test_recorded_model_timeouts_and_known_failures_are_not_completed_cycles(tmp_path, monkeypatch):
    rows = [dict(id=i, at=1000+i, completed_at=1020+i, state='unknown', reason=reason,
                 model_timing=dict(ended_by=ended)) for i, (reason, ended) in enumerate((
                     ('invalid_model_output', 'result'), ('model_ceiling', 'ceiling'),
                     ('model_stall', 'stall'), ('model_timeout', None)), 612)]
    install(monkeypatch, paged(rows[::-1]))
    monkeypatch.setattr(F, 'unit_states', lambda **_: None)
    doc = gets_for(tmp_path)({}, 4000)
    assert doc['pipeline']['state'] == 'unknown'
    assert [(r['id'], r['outcome']['state'], r['outcome']['reason'], r['outcome']['ended_by']) for r in doc['cycles']] == [
        (615, 'timed_out', 'model_timeout', None), (614, 'timed_out', 'model_stall', 'stall'),
        (613, 'timed_out', 'model_ceiling', 'ceiling'), (612, 'failed', 'invalid_model_output', 'result'),
    ]


def test_running_pipeline_uses_configured_ceiling_for_an_unfinished_cycle(tmp_path, monkeypatch):
    config = tmp_path / 'omo.json'
    config.write_text(json.dumps(dict(interval_s=300, model_seat=dict(ceiling_s=400))))
    cycle = dict(id=616, at=1000, thinking_at=1010, completed_at=None, state='running')
    install(monkeypatch, paged([cycle]))
    monkeypatch.setattr(F, 'unit_states', lambda **_: {
        'office-omo-pipeline': dict(active='active', enabled='enabled', activated_at=900),
    })
    read = floor_get(tmp_path, '/api/office/omo-cycles', omo_pipeline_config=config)
    current = read({}, 1450)
    assert current['pipeline']['state'] == 'running' and current['cycles'][0]['outcome']['state'] == 'running'
    expired = read({}, 1500)
    assert expired['pipeline'] == dict(state='stale', since=1470, age_s=490, last_cycle_at=1010)
    assert expired['cycles'][0]['outcome'] == dict(state='interrupted', reason='cycle_exceeded_runtime', ended_by=None)


def test_unreadable_cycle_data_does_not_hide_an_observed_halt(tmp_path, monkeypatch):
    install(monkeypatch, lambda *a, **kw: dict(state='known', book_id='omo-1', cycles=['bad row']))
    monkeypatch.setattr(F, 'unit_states', lambda **_: {
        'office-omo-pipeline': dict(active='inactive', enabled='disabled', inactive_at=1000),
    })
    doc = gets_for(tmp_path)({}, 1100)
    assert doc['state'] == 'unknown' and doc['cycles'] == []
    assert doc['pipeline']['state'] == 'halted'
