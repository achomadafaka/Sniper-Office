from contextlib import closing
import json

from sniper_office.desk import cluster_watch as CW


MINT = '0x' + '1' * 40
POOL = '0x' + '2' * 40
NOW = 1795704000


def test_evm_identity_is_not_shared_between_networks(tmp_path):
    path = tmp_path / 'watch.db'
    with closing(CW.connect(path)) as db:
        CW.record_evm_identity(db, 'base', MINT, POOL, dict(creator=None, wallets=[MINT],
                               holders=200, holder_at=NOW, top10_pct=34., top10_incl_pool_pct=58.), NOW)
        with db:
            db.execute("INSERT INTO network_blacklist VALUES('base','wallet',?,'example',?)", (MINT, NOW))
            db.execute("INSERT INTO network_clusters VALUES('base',?,?,?,NULL,'[]',12)", (MINT, POOL, NOW))
    assert CW.evm_count_for_order('base', MINT, POOL, path, NOW) == (200, None)
    assert CW.evm_holders_for_sheet('base', MINT, POOL, path, NOW) == dict(
        top10_pct=34., top10_incl_pool_pct=58., concentration_at=NOW)
    assert CW.evm_holders_for_sheet('base', MINT, POOL, path, NOW + 91) == {}
    assert CW.evm_holders_for_sheet('ethereum', MINT, POOL, path, NOW) == {}
    assert CW.evm_count_for_order('ethereum', MINT, POOL, path, NOW)[0] is None
    assert CW.evm_count_for_order('base', MINT, POOL, path, NOW + 91)[0] is None
    assert CW.entry_checks(path, 'base', MINT, POOL, NOW)['blacklist']['hits'][0]['address'] == MINT
    assert CW.entry_checks(path, 'ethereum', MINT, POOL, NOW)['blacklist']['hits'] == []
    assert CW.entry_checks(path, 'base', MINT, POOL, NOW)['bundle']['bundled_pct'] == 12
    assert CW.entry_checks(path, 'ethereum', MINT, POOL, NOW)['bundle']['bundled_pct'] is None


def test_scanner_preserves_pair_identity_and_shared_rails(tmp_path):
    from sniper_office.desk import feed, network_feed as N

    def read_pair(*, mint, pool, chain):
        assert (mint, pool, chain) == (MINT, POOL, 'elysium')
        return dict(pair=POOL, price_usd=.1, liquidity_usd=25000, fdv_usd=100000,
                    volume_usd={'h24': 10000}, pair_created_at_ms=(NOW - 600) * 1000), NOW, None

    row = dict(attributes=dict(address=POOL, pool_created_at='2026-11-26T14:30:00Z'),
               relationships=dict(base_token=dict(data=dict(id='elysium_' + MINT))))
    watch = tmp_path / 'watch.db'
    spec = N.Network('elysium', 'elysium', 99901)
    holder = dict(status='known', holder_count=150, holder_count_at=NOW, wallets=[],
                  top10_pct=20, top10_incl_pool_pct=50)
    with closing(feed.open_db(tmp_path / 'desk.db')) as db:
        scanner = N.Scanner(db, watch, clock=lambda: NOW, pair_reader=read_pair,
                            holder_reader=lambda *a: holder)
        assert scanner.scan(spec, [row, row]) == 1
        verdict, blob = db.execute('SELECT verdict,inputs_json FROM desk_tickets').fetchone()
        assert verdict == 'PASS'
        evidence = json.loads(blob)['evidence']
        assert evidence['network_id'] == 'elysium'
        assert evidence['checks']['holders']['holder_count'] == 150
        assert evidence['links']['dexscreener'] == 'https://dexscreener.com/elysium/' + POOL
        assert evidence['links']['fomo'] == 'https://fomo.family/tokens/elysium/' + MINT


def test_erc20_cut_requires_predeployment_and_v4_pool_id_has_no_balance(monkeypatch):
    from sniper_office.desk import network_feed as N

    class Rpc:
        deployed_before_cut = False

        def __init__(self, *args, **kwargs):
            pass

        def close(self):
            pass

        def __call__(self, method, params):
            return {'eth_chainId': '0x1863d', 'eth_blockNumber': '0x80',
                    'eth_getCode': '0x01' if self.deployed_before_cut else '0x'}[method]

    monkeypatch.setattr(N, 'ResearchRpc', Rpc)
    calls = []
    monkeypatch.setattr(N, 'holder_snapshot', lambda rpc, mint, pool, start, end, now, **kw:
                        calls.append((pool, start, end, kw)) or dict(status='known'))
    spec = N.Network('elysium', 'elysium', 99901, 'https://rpc.elysium.kinetiq.xyz', 64)
    v4_pool = '0x' + '3' * 64
    assert N.read_holders(spec, MINT, v4_pool, NOW)['status'] == 'known'
    assert calls == [(None, 53, 116, dict(network='elysium', max_span=64, page_blocks=640))]
    Rpc.deployed_before_cut = True
    assert N.read_holders(spec, MINT, v4_pool, NOW)['status'] == 'unknown'
    assert len(calls) == 1


def test_sui_type_keeps_case_and_missing_counter_is_unknown():
    from sniper_office.desk import chains, network_feed as N

    mint = '0x' + '1' * 64 + '::token::TOKEN'
    pool = '0x' + '2' * 64
    spec = N.Network('sui', 'sui-network')
    row = dict(attributes=dict(address=pool, pool_created_at='2026-11-26T14:30:00Z'),
               relationships=dict(base_token=dict(data=dict(id='sui-network_' + mint))))
    assert N.candidates(spec, [row], NOW)[pool][0] == mint
    assert not chains.same_address(mint, mint.lower())
    assert chains.fomo_url(spec.id, mint) is None
    assert N.read_holders(spec, mint, pool, NOW)['reason'] == 'holder_counter_not_configured'


def test_omo_can_read_exact_network_cluster_without_rpc(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sniper_office import desk

    tools = SimpleNamespace(cfg={'desk_db': str(tmp_path / 'desk.db')}, clock=lambda: NOW)
    monkeypatch.setattr(desk.P, 'role_of', lambda tools: 'omo')
    reply = desk.cluster_check(tools, MINT, POOL, network='base')
    doc = json.loads(reply['content'][0]['text'])
    assert doc['state'] == 'unknown' and doc['network'] == 'base'
    assert doc['cluster']['reason'] == 'network_cluster_not_observed'
    monkeypatch.setattr(desk.P, 'role_of', lambda tools: 'head')
    assert desk.cluster_check(tools, MINT, POOL, network='base')['isError']


def test_elysium_replays_hours_in_one_bounded_transfer_read(monkeypatch):
    import pytest
    from sniper_office.desk import bsc_feed as B, network_feed as N

    logs = []
    calls = []
    through = 500000 - 64

    class Rpc:
        def __init__(self, *args, **kwargs):
            pass

        def close(self):
            pass

        def __call__(self, method, params):
            calls.append((method, params))
            return {'eth_chainId': hex(99901), 'eth_blockNumber': hex(500000),
                    'eth_getCode': '0x', 'eth_getLogs': logs, 'eth_call': '0x' + f'{100:064x}'}[method]

    spec = N.Network('elysium', 'elysium', 99901, 'https://rpc.elysium.kinetiq.xyz', 144000, 64)
    monkeypatch.setattr(N, 'ResearchRpc', Rpc)
    monkeypatch.setattr(N.time, 'sleep', lambda _: None)
    logs.append(dict(address=MINT, blockNumber=hex(through - 50000), logIndex='0x0',
                     blockHash='0x'+'1'*64, transactionHash='0x'+'2'*64,
                     topics=[B.TRANSFER, '0x'+'0'*64, '0x'+'0'*24+'3'*40], data='0x'+f'{100:064x}'))
    result = N.read_holders(spec, MINT, POOL, NOW)
    assert result['status'] == 'known' and result['top10_pct'] == 100
    assert [p[0] for m, p in calls if m == 'eth_getLogs'] == [
        dict(address=MINT, topics=[B.TRANSFER], fromBlock=hex(through-143999), toBlock=hex(through))]
    logs[:] = logs * (B.MAX_TRANSFERS + 1)
    assert N.read_holders(spec, MINT, POOL, NOW)['reason'] == 'holder_log_budget'
    for name, chain, blocks in [('base', 8453, 3201), ('elysium', 1, 3201), ('elysium', 99901, 144001)]:
        with pytest.raises(ValueError, match='invalid_replay_bounds'):
            N.Network(name, name, chain, replay_blocks=blocks)
