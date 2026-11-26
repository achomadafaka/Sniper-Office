import sqlite3
import types

import sniper_office.services as services


def _read(tmp_path, **cfg):
    from floor import routes

    cfg = dict(office_db=str(tmp_path / 'office.db'), ledgers=[], host='127.0.0.1', **cfg)
    return routes.routes(cfg, routes.databases(cfg))[0]['/api/office/omo-misses']


def test_misses_passes_pipeline_path_and_bounded_cursor(tmp_path, monkeypatch):
    payload = dict(state='known', book_id='omo-1', misses=[{'id': 4}], next_before_id=4)
    calls = []

    def recent(path, *, limit, before_id):
        calls.append((path, limit, before_id))
        return payload

    monkeypatch.setattr(services, 'omo_misses', types.SimpleNamespace(recent=recent), raising=False)
    read = _read(tmp_path, omo_pipeline_db=str(tmp_path / 'journal.db'))
    assert read({}, 0) == payload
    assert read({'limit': ['5'], 'before_id': ['8']}, 0) == payload
    for query in ({'limit': ['51']}, {'limit': ['5', '2']}, {'before_id': ['0']},
                  {'before_id': ['9223372036854775808']}, {'before_id': ['1', '2']}):
        assert read(query, 0)['reason'] == 'paging_invalid'
    assert calls == [(str(tmp_path / 'journal.db'), 20, None), (str(tmp_path / 'journal.db'), 5, 8)]


def test_misses_reports_unreadable_pipeline(tmp_path, monkeypatch):
    def recent(*args, **kwargs):
        raise sqlite3.OperationalError('failure')

    monkeypatch.setattr(services, 'omo_misses', types.SimpleNamespace(recent=recent), raising=False)
    assert _read(tmp_path)({}, 0) == dict(state='unknown', reason='pipeline_unreadable:OperationalError',
                                       book_id='omo-1', misses=[], next_before_id=None)
