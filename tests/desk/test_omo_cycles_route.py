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
    assert read({'limit': ['5'], 'before_id': ['42']}, 1) == dict(state='known', book_id='omo-1', cycles=[], next_before_id=None)
    assert seen[-1][1:] == (5, 42) and seen[-1][0].endswith('omo_pipeline.db')
    assert read({}, 1)['state'] == 'known' and seen[-1][1:] == (10, None)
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
