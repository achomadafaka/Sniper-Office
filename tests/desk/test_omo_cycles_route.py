import pytest

from floor import routes as floor


@pytest.mark.parametrize('host', ['127.0.0.1', '0.0.0.0'])
def test_retired_omo_cycles_and_book_routes_are_absent(tmp_path, host):
    cfg = dict(office_db=str(tmp_path / 'office.db'), host=host)
    gets, _ = floor.routes(cfg, floor.databases(cfg))
    assert '/api/office/omo-cycles' not in gets
    assert '/api/office/omo-book' not in gets
    assert '/api/office/proof' in gets
    assert '/api/office/position_series' in gets


def test_floor_service_poll_omits_retired_omo_units():
    argv = []
    floor.unit_states(lambda args: argv.extend(args) or '')
    assert 'office-omo-pipeline.service' not in argv
    assert 'office-seat@omo.service' not in argv
    assert 'office-paper-filler.service' in argv
