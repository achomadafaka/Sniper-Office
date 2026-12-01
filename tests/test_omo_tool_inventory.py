import json
from pathlib import Path

from scripts.omo_tool_inventory import inventory


def test_omo_inventory_loads_real_config_and_all_exposed_contracts():
    report = inventory(Path(__file__).parents[1] / 'run/config/seat_omo_investor.json')
    assert report['seat'] == 'omo_investor'
    assert report['counts']['invalid'] == 0
    names = {tool['name'] for tool in report['tools']}
    assert {'browse', 'brain_read', 'brain_note', 'invest_thesis_read',
            'invest_thesis_check', 'invest_portfolio', 'invest_trader_set'} <= names
    assert report['counts']['by_group']['invest'] > 0


def test_omo_inventory_is_json_serializable():
    report = inventory(Path(__file__).parents[1] / 'run/config/seat_omo_investor.json')
    json.dumps(report)
