"""Task 12 config examples through production plugin registration and the replay harness."""

from configparser import ConfigParser
import json
from pathlib import Path
import shlex
import socket
from urllib import request

import pytest

from sniper_office import plugins, seat_tools, skills
from sniper_office.desk import invest_research


FIXTURES = Path(__file__).with_name('fixtures')
CASE = FIXTURES.parents[1] / 'services' / 'fixtures' / 'invest_replay' / 'unproven_new.json'
PROMPTS = FIXTURES.parents[2] / 'sniper_office' / 'desk' / 'prompts'
RAW_ORDERS = {'paper_order', 'paper_exit', 'book_halt', 'feed_filter_set',
              'perp_order', 'perp_exit', 'pm_order', 'pm_exit', 'stock_order', 'stock_exit'}
EXPECTED = {'invest_buy', 'invest_sell', 'invest_thesis_write', 'invest_queue_claimed',
            'invest_candidate_add', 'invest_product_test', 'signal_read'}


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def _tools(cfg, tmp_path):
    host = plugins.load(cfg)
    tools = seat_tools.SeatTools(actor=cfg['actor'], epoch=cfg['epoch'], generation=cfg['generation'], incarnation=1,
                                 workspace=cfg['workspace'], path=str(tmp_path / 'host.sock'), db_path=cfg['office_db'],
                                 clock=lambda: 1795968000., office_uid=0, plugins=host, groups=cfg['tool_groups'], cfg=cfg)
    tools.denied = frozenset(cfg['denied_tools'])
    return tools


def test_investor_seat_fixture_loads_its_tools_and_not_the_raw_order_tools(tmp_path):
    cfg = _load('seat_omo_investor.json')

    assert cfg['actor'] == 'ag_0000000000000000'
    assert (cfg['role'], cfg['ledger_epoch'], cfg['family'], cfg['account_alias']) == ('omo_investor', 'omo-invest', 'codex', 'codex-main')
    assert cfg['plugins'] == ['sniper_office.desk', 'sniper_office.desk.investor']
    assert cfg['tool_groups'] == ['paper', 'chain', 'market', 'brain', 'copy', 'invest']
    assert cfg['skills'] == ['onchain', 'osint', 'grounded_citations']
    assert cfg['host_guard_file'] == cfg['invest_admission_file'] != cfg['invest_global_guard_file']
    assert cfg['invest_admission_enforced'] is True and cfg['account_poller'] is True and cfg['uncapped'] is True
    assert cfg['wakes_per_hour'] == 6 and cfg['default_sleep_s'] == 14400
    assert cfg['ticket_wakes'] is False and cfg['review_gate'] is True
    assert cfg['effort'] == 'medium' and 'invest_replay_case' not in cfg
    assert RAW_ORDERS <= set(cfg['denied_tools'])

    tools = _tools(cfg, tmp_path)
    assert EXPECTED | {'shell', 'browse'} <= tools._names()
    assert RAW_ORDERS.isdisjoint(tools._names())
    assert tools.extra['browse'].handler is invest_research.browse


def test_investor_prompt_loads_with_pinned_skills():
    cfg = _load('seat_omo_investor.json')
    draft = PROMPTS / Path(cfg['prompt_file']).name
    assert draft.name == 'omo_investor.md'
    prompt = skills.system_prompt(dict(cfg, prompt_file=str(draft)))
    assert prompt.startswith(draft.read_text())
    assert all(skills.read(name)[1] in prompt for name in cfg['skills'])


def test_eval_fixture_registers_offline_replay_for_a_prepared_run(tmp_path, monkeypatch):
    cfg = _load('seat_omo_investor_eval.json')
    from sniper_office.desk import invest_replay

    assert cfg['tool_groups'] == ['invest']
    assert {'sheet_read', 'chain_wallet_history', 'chain_funding_trace', 'cluster_check'} <= set(cfg['denied_tools'])
    assert cfg['invest_replay_case']

    def offline(*args, **kwargs):
        pytest.fail('replay tool attempted a network connection')

    monkeypatch.setattr(socket, 'getaddrinfo', offline)
    monkeypatch.setattr(socket.socket, 'connect', offline)
    monkeypatch.setattr(socket.socket, 'connect_ex', offline)
    monkeypatch.setattr(request, 'urlopen', offline)
    prepared = invest_replay.prepare_run(CASE, 'seat-fixture', tmp_path)
    assert cfg['plugins'] == prepared['plugins'] == ['sniper_office.desk.investor']
    for key in ('plugins', 'tool_groups', 'denied_tools'):
        prepared.pop(key, None)
    cfg.update(prepared)
    for key in ('office_db', 'omo_pipeline_db', 'ledger_db', 'workspace', 'state_dir'):
        path = Path(cfg[key]).resolve()
        assert path.is_relative_to(tmp_path) and path.exists()
    assert Path(cfg['invest_replay_case']).is_file()

    tools = _tools(cfg, tmp_path)
    assert EXPECTED | {'browse', 'market_data'} <= tools._names()
    assert RAW_ORDERS.isdisjoint(tools._names())
    assert tools.extra['browse'].handler is not invest_research.browse
    identity = json.loads(CASE.read_text())['identity']
    quote = tools.call('market_data', {'mint': identity['mint'], 'pool': identity['pool'], 'chain': identity['network']})
    assert quote['isError'] is False
    assert json.loads(quote['content'][0]['text'])['receipt_id']
    missing = tools.call('market_data', {'mint': '0x'+'0c'*20, 'chain': identity['network']})
    assert json.loads(missing['content'][0]['text'])['reason'] == 'replay_source_absent'


def test_invest_ingest_unit_fixture_uses_the_release_and_matching_config():
    unit = ConfigParser(interpolation=None)
    unit.read_string((FIXTURES / 'invest_ingest.service').read_text())
    service = unit['Service']
    assert service['Type'] == 'simple' and service['Restart'] == 'always'
    assert service['WorkingDirectory'] == '/srv/sniper-office/release'
    argv = shlex.split(service['ExecStart'])
    assert argv[:4] == ['/usr/bin/python3', '-m', 'sniper_office.services.invest_ingest', '--config']
    assert len(argv) == 5 and Path(argv[-1]).name == 'seat_omo_investor.json'
