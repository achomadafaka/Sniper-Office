import pytest

from floor import routes as floor


@pytest.mark.parametrize('host', ['127.0.0.1', '0.0.0.0'])
def test_retired_omo_misses_route_is_absent(tmp_path, host):
    cfg = dict(office_db=str(tmp_path / 'office.db'), host=host)
    gets, _ = floor.routes(cfg, floor.databases(cfg))
    assert '/api/office/omo-misses' not in gets
