import sys
import types

import sniper_office.services as SERVICES


def gets_for(tmp_path):
    from floor import routes
    cfg = dict(office_db=str(tmp_path / 'office.db'), ledgers=[], host='127.0.0.1')
    return routes.routes(cfg, routes.databases(cfg))[0]['/api/office/omo-cycles']


def test_the_route_validates_paging_and_passes_it_to_the_pipeline_reader(tmp_path, monkeypatch):
    seen = []
    fake = types.ModuleType('sniper_office.services.omo_pipeline')
    fake.recent = lambda path, *, limit=10, before_id=None: seen.append((path, limit, before_id)) or dict(state='known', book_id='omo-1', cycles=[], next_before_id=None)
    monkeypatch.setitem(sys.modules, 'sniper_office.services.omo_pipeline', fake)
    monkeypatch.setattr(SERVICES, 'omo_pipeline', fake, raising=False)     # a from-import reads the package attribute once the module exists
    read = gets_for(tmp_path)
    got = read({'limit': ['5'], 'before_id': ['42']}, 1)
    assert got.pop('today')['state'] == 'known' and got == dict(state='known', book_id='omo-1', cycles=[], next_before_id=None)
    assert (5, 42) in [x[1:] for x in seen] and seen[0][0].endswith('omo_pipeline.db')
    assert read({}, 1)['state'] == 'known' and (10, None) in [x[1:] for x in seen]
    for bad in ({'limit': ['0']}, {'limit': ['51']}, {'limit': ['x']}, {'before_id': ['-1']}, {'before_id': ['1', '2']}):
        assert read(bad, 1) == dict(state='unknown', reason='paging_invalid', book_id='omo-1', cycles=[], next_before_id=None)


def test_a_missing_pipeline_or_a_failing_reader_reads_unknown(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'sniper_office.services.omo_pipeline', None)      # import fails
    monkeypatch.delattr(SERVICES, 'omo_pipeline', raising=False)
    assert gets_for(tmp_path)({}, 1) == dict(state='unknown', reason='pipeline_not_installed', book_id='omo-1', cycles=[], next_before_id=None)
    fake = types.ModuleType('sniper_office.services.omo_pipeline')
    fake.recent = lambda *a, **k: 1 / 0
    monkeypatch.setitem(sys.modules, 'sniper_office.services.omo_pipeline', fake)
    monkeypatch.setattr(SERVICES, 'omo_pipeline', fake, raising=False)
    assert gets_for(tmp_path)({}, 1)['reason'] == 'pipeline_unreadable:ZeroDivisionError'


def test_the_route_adds_utc_day_totals_across_pages(tmp_path, monkeypatch):
    day = 1800000000 - 1800000000 % 86400
    cycles = [dict(id=i, at=day + 60 * i, completed_at=day + 60 * i + 30, state='completed', cost_usd=0.5,
                   orders=[dict(state='queued')] if i % 10 == 0 else [dict(state='refused', reason='omo_gate:liquidity_floor')]) for i in range(120, 0, -1)]
    cycles += [dict(id=0, at=day - 60, completed_at=day - 30, state='completed', cost_usd=9., orders=[dict(state='queued')])]      # yesterday: not counted
    def recent(path, *, limit=10, before_id=None):
        rows = [c for c in cycles if before_id is None or c['id'] < before_id][:limit]
        return dict(state='known', book_id='omo-1', cycles=rows, next_before_id=rows[-1]['id'] if len(rows) == limit else None)
    fake = types.ModuleType('sniper_office.services.omo_pipeline')
    fake.recent = recent
    monkeypatch.setitem(sys.modules, 'sniper_office.services.omo_pipeline', fake)
    monkeypatch.setattr(SERVICES, 'omo_pipeline', fake, raising=False)
    doc = gets_for(tmp_path)({'limit': ['5']}, 1800000000)
    assert len(doc['cycles']) == 5 and doc['today'] == dict(state='known', day_start=day, cycles=120, orders_queued=12, cost_usd=60.0, cost_state='known')
    cycles[3]['cost_usd'] = None
    assert gets_for(tmp_path)({}, 1800000000)['today']['cost_state'] == 'partial'
