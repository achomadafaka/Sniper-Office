import json
import sqlite3
from types import SimpleNamespace

import pytest

from sniper_office import plugins, seat_events
from sniper_office.desk import watch


def test_watch_registration_is_limited_to_omo():
    config = dict(plugins=['sniper_office.desk'])
    omo = plugins.load(dict(config, role='omo'))
    assert {'watch_add', 'watch_list', 'fresh_sheet'} <= omo.tools.keys()
    assert watch.source in omo.wake_sources
    scout = plugins.load(dict(config, role='scout'))
    assert {'watch_add', 'watch_list', 'fresh_sheet'}.isdisjoint(scout.tools)
    assert watch.source not in scout.wake_sources


def test_watch_reschedules_caps_and_wakes_with_fresh_sheet(tmp_path, monkeypatch):
    path = tmp_path / 'office.db'
    with sqlite3.connect(path) as office:
        seat_events.ensure_schema(office)
        office.execute("INSERT INTO office_v2_roster VALUES('seat','epoch','omo',1,2,0,1000)")
    now = [1000]
    cfg = dict(epoch='epoch', generation=1, role='omo', office_db=path)
    tools = SimpleNamespace(actor='seat', epoch='epoch', generation=1, incarnation=2,
                            db_path=path, clock=lambda: now[0], cfg=cfg)
    monkeypatch.setattr(watch.P, '_now', lambda obj: obj.clock())
    first = '0x' + 'A' * 40
    assert watch.add(tools, first, 'base', 9, 'check')['reason'] == 'bad_recheck_interval'
    assert watch.add(tools, first, 'base', 10, 'check')['due_at'] == 1600
    assert watch.add(tools, first.lower(), 'base', 11, 'updated')['due_at'] == 1660
    for index in range(19):
        assert watch.add(tools, f'0x{index:040x}', 'base', 30, 'later')['state'] == 'scheduled'
    assert watch.add(tools, '0x' + 'b' * 40, 'base', 10, 'extra')['reason'] == 'watch_full'
    assert len(watch.list_active(tools)['watches']) == 20

    calls = []
    def fresh(seat, network, mint, at):
        calls.append((network, mint, at))
        return dict(liquidity_usd=50000, holders=None, listed_links=['https://example.com/untrusted'])
    monkeypatch.setattr(watch, 'sheet', fresh)
    with sqlite3.connect(path, isolation_level=None) as office:
        seat = SimpleNamespace(actor='seat', cfg=cfg, state=dict(incarnation=2), office=office, clock=tools.clock)
        now[0] = 1659
        assert watch.source(seat, False) is None
        now[0] = 1660
        assert watch.source(seat, True) is None
        wake = watch.source(seat, False)
        assert wake['type'] == 'coin_watch_due'
        data = json.loads(wake['prompt'].split('\n', 1)[1])
        assert data['watch']['note'] == 'updated'
        assert data['sheet'] == dict(liquidity_usd=50000, holders=None)
        assert calls == [('base', first.lower(), 1660)]
        assert watch.source(seat, False) is None
    assert len(watch.list_active(tools)['watches']) == 19


@pytest.mark.parametrize('collector, expected', [
    ({}, (25, 17, 940)),
    (dict(top10_pct=30, top10_incl_pool_pct=55, concentration_at=990), (30, 25, 990)),
    (dict(top10_pct=30, top10_incl_pool_pct=None, concentration_at=990), (30, None, 990)),
])
def test_watch_sheet_reads_candidate_heat_only_after_rails_pass(monkeypatch, collector, expected):
    mint, pool = '0x' + 'a' * 40, '0x' + 'b' * 40
    market = dict(pair=pool, liquidity_usd=50000, pair_created_at_ms=10000,
                  volume_usd=dict(h24=90000), market_cap_usd=100000,
                  txns=dict(h1=dict(buys=20, sells=10)),
                  listed_links=[dict(kind='social', url='https://x.com/project')])
    monkeypatch.setattr(watch.M, 'read_pair', lambda **kwargs: (market, 1000, None))
    monkeypatch.setattr(watch, '_recent_holders', lambda *args: dict(top10_pct=25, top10_incl_pool_pct=42, at=940))

    def exact_concentration(network, actual_mint, actual_pool, path, now):
        assert (network, actual_mint, actual_pool, now) == ('base', mint, pool, 1000)
        return collector

    monkeypatch.setattr(watch.CW, 'evm_holders_for_sheet', exact_concentration)
    monkeypatch.setattr(watch.CW, 'evm_count_for_order', lambda *args: (200, None))
    monkeypatch.setattr(watch.CW, 'entry_checks', lambda *args: dict(blacklist={'hits': []}, bundle={}))
    monkeypatch.setattr(watch.P, 'policy_of', lambda seat: dict(rug_rails={'young_pool_s': 0}))
    calls = []

    def heat(mint, now, *, network):
        calls.append((mint, now, network))
        return 60, now, None

    def board(mint, now, *, network):
        calls.append((mint, now, network, 'theses'))
        return dict(state='known', fetched_at=now, theses=[])

    monkeypatch.setattr(watch.FR, 'reader_for_config', lambda cfg: SimpleNamespace(
        score_for_order=heat, theses_for_order=board))
    seat = SimpleNamespace(cfg={'office_db': 'office.db'})
    doc = watch.sheet(seat, 'base', mint, 1000)
    assert doc['holders'] == 200
    assert (doc['top10_pct'], doc['pool_share_pct'], doc['concentration_at']) == expected
    assert doc['flow']['txns']['h1'] == dict(buys=20, sells=10)
    assert doc['omo_inputs']['socials'] == ['https://x.com/project']
    assert doc['market_fetched_at'] == 1000
    assert doc['crowd_heat'] == dict(score=60, fetched_at=1000, reason=None)
    followup = watch.sheet(seat, 'base', mint, 1000, fomo='theses')
    assert followup['fomo_theses'] == dict(state='known', fetched_at=1000, theses=[])
    assert 'crowd_heat' not in followup
    assert 'crowd_heat' not in watch.sheet(seat, 'base', mint, 1000, fomo=None)
    market['liquidity_usd'] = None
    assert watch.sheet(seat, 'base', mint, 1000)['crowd_heat']['reason'] == 'rug_check_unknown:liquidity_usd'
    assert calls == [(mint, 1000, 'base'), (mint, 1000, 'base', 'theses')]


def test_fresh_sheet_tool_refreshes_the_exact_pair_and_keeps_observation_time(monkeypatch):
    mint, pool = '0x' + 'a' * 40, '0x' + 'b' * 40
    calls = []
    monkeypatch.setattr(watch.P, 'role_of', lambda tools: 'omo')
    monkeypatch.setattr(watch.P, '_now', lambda tools: 1000)

    def fresh(seat, network, mint, now, *, pool):
        calls.append((network, mint, now, pool))
        return dict(state='observed', market_fetched_at=1001, holder_count_at=940)

    monkeypatch.setattr(watch, 'sheet', fresh)
    doc = watch.fresh_sheet(object(), mint, '8453', pool=pool)
    assert doc == dict(state='observed', market_fetched_at=1001, holder_count_at=940)
    assert calls == [('base', mint, 1000, pool)]
    assert watch.fresh_sheet(object(), mint, 'base', pool='bad')['reason'] == 'bad_network_mint_or_pool'
