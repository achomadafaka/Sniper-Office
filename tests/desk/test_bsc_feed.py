import json

from sniper_office.desk import bsc_feed as B
from sniper_office.services.creator._abi import encode
from sniper_office.services.creator.venue_watch import FOUR, FOUR_CREATED


def addr(n):
    return '0x' + f'{n:040x}'


MINT = '0x24cad4c41aac46e794a6029c6b4879b11a2cffff'
POOL, CREATOR = addr(2), addr(3)
TX = '0x' + '11' * 32
BLOCK = '0x' + '22' * 32


def log():
    abi = ['address', 'address', 'uint256', 'string', 'string', 'uint256', 'uint256', 'uint256']
    payload = encode(abi, [CREATOR, MINT, 1, 'SpaceXCoin', 'SPACEX', 1000, 0, 0])
    return dict(address=FOUR, topics=[FOUR_CREATED], data='0x' + payload.hex(), blockHash=BLOCK,
                transactionHash=TX, blockNumber='0x64', transactionIndex='0x0', logIndex='0x2', removed=False)


def test_spacex_launch_becomes_bsc_skip_ticket_and_is_idempotent(tmp_path):
    now = 1795701000
    rpc = lambda method, args: dict(number='0x64', hash=BLOCK, timestamp=hex(now - 30), transactions=[TX])
    conn = B.open_db(tmp_path / 'desk.db')
    feed = B.Scanner(conn, tmp_path / 'watch.db', rpc, clock=lambda: now,
                     pair_reader=lambda **_: (dict(pair=POOL, liquidity_usd=13861.63, market_cap_usd=24340,
                       price_usd=.000024, pair_created_at_ms=(now-20)*1000), now, None))
    assert feed.replay([log()], MINT) == 1
    assert feed.replay([log()], MINT) == 0
    row = conn.execute('SELECT network_id,mint,pool,verdict,reason,inputs_json FROM desk_tickets').fetchone()
    assert row[:5] == ('bsc', MINT, POOL, 'SKIP', 'rug_rail:liquidity_usd')
    evidence = json.loads(row[5])['evidence']
    assert evidence['discovery']['creator'] == CREATOR and evidence['discovery']['tx_hash'] == TX
    assert evidence['links']['fomo'].endswith('/bsc/' + MINT)
    assert evidence['links']['dexscreener'].endswith('/bsc/' + POOL)
    assert evidence['checks']['holders']['holder_count'] is None
    conn.close()


def test_holder_replay_reconciles_supply_and_excludes_pool(tmp_path):
    def transfer(i, src, dest, qty):
        topic = lambda a: '0x' + '0' * 24 + a[2:]
        return dict(address=MINT, topics=[B.TRANSFER, topic(src), topic(dest)], data='0x' + f'{qty:064x}',
                    removed=False, blockNumber='0x64', logIndex=hex(i), transactionHash=TX, blockHash=BLOCK)
    logs = [transfer(0, B.ZERO, CREATOR, 1000), transfer(1, CREATOR, POOL, 850), transfer(2, CREATOR, addr(4), 100)]
    def rpc(method, args):
        return logs if method == 'eth_getLogs' else '0x' + f'{1000:064x}'
    h = B.holder_snapshot(rpc, MINT, POOL, 100, 100, 1795701000)
    assert h['holder_count'] == 2 and h['top10_pct'] == 15 and h['pool_share_pct'] == 85
    assert h['holder_count_at'] == 1795701000
    assert B.holder_snapshot(lambda m,p: logs if m == 'eth_getLogs' else '0x'+'0'*63+'1',
                             MINT,POOL,100,100,1795701000)['holder_count'] is None


def test_bsc_scan_publishes_reconciled_market_and_paper_pricer_matches_chain(tmp_path, monkeypatch):
    from sniper_office.desk import cluster_watch as W, filler

    now = 1795701000
    market = dict(pair=POOL, liquidity_usd=75000, market_cap_usd=50000, price_usd=.000025,
                  pair_created_at_ms=(now-60)*1000, volume_usd={'h24': 35000})
    def rpc(method, params):
        if method == 'eth_blockNumber':
            return '0x74'
        if method == 'eth_getBlockByNumber':
            return dict(number='0x64',hash=BLOCK,timestamp=hex(now-60),transactions=[TX])
        if method == 'eth_getLogs':
            assert params[0]['address'] == FOUR
            return [log()]
        if method == 'eth_call':   # not a vetted factory pair: the LP reads as unproven, the hard filter is unchanged
            return '0x' + f'{1000 if params[0]["data"] == "0x18160ddd" else 500:064x}'
        raise AssertionError(method)
    monkeypatch.setattr(B, 'holder_snapshot', lambda *a: dict(holder_count=120, holder_count_at=now, top10_pct=15,
        top10_incl_pool_pct=35, pool_share_pct=20, wallets=[addr(5)], through_block=100))
    path = tmp_path / 'watch.db'
    with B.open_db(tmp_path / 'desk.db') as conn:
        scanner = B.Scanner(conn, path, rpc, clock=lambda: now, pair_reader=lambda **_: (market, now, None))
        assert scanner.cycle() == 1
        assert conn.execute('SELECT network_id,verdict FROM desk_tickets').fetchone() == ('bsc', 'PASS')
        assert scanner.cycle() == 0
    assert W.bsc_count_for_order(MINT, POOL, path, now+60) == (120, None)
    assert W.bsc_count_for_order(MINT, POOL, path, now+91)[0] is None
    with W.connect(path) as watch:
        watch.execute('INSERT INTO blacklist VALUES(?,?,?,?)', ('creator', CREATOR.upper(), 'reviewed', now))
    assert W.entry_checks(path, 'bsc', MINT, POOL, now+60)['blacklist']['hits'][0]['kind'] == 'creator'

    urls = []
    def fetch(url):
        urls.append(url)
        p = dict(pairAddress=POOL, baseToken=dict(address=MINT), priceUsd='.000025', liquidity=dict(usd=75000))
        return 200, dict(pairs=[dict(p,chainId='base',priceUsd='999'),dict(p,chainId='bsc')])
    quote = filler.Prices(lambda: now, fetch=fetch).read(MINT,POOL,'bsc')
    assert quote['price_usd'] == .000025 and urls[0].endswith('/bsc/' + POOL)


def test_evm_lp_check_passes_only_a_burned_lp_on_a_vetted_factory_pair():
    pool, mint, wbnb = '0x' + 'ab' * 20, '0x' + 'cd' * 20, '0x' + 'ef' * 20
    factory = B.V2_FACTORIES['bsc']
    word = lambda a: '0x' + a[2:].rjust(64, '0')
    def rpc_for(total, dead, zero, *, pair_factory=factory, registered=pool):
        def rpc(method, params):
            to, data = params[0]['to'], params[0]['data']
            if to == factory:
                return word(registered)                                    # getPair(token0, token1)
            answers = {'0xc45a0155': word(pair_factory), '0x0dfe1681': word(mint), '0xd21220a7': word(wbnb),
                       '0x18160ddd': '0x' + f'{total:064x}'}
            if data in answers:
                return answers[data]
            return '0x' + f'{dead if data.endswith("dead") else zero:064x}'
        return rpc
    origin, lp = B.evm_lp_check(rpc_for(1000, 990, 1), pool, 1, mint=mint)
    assert origin['reason'] == 'creator_pool' and (lp['status'], lp['reason']) == ('pass', 'lp_burned')
    _, lp = B.evm_lp_check(rpc_for(1000, 0, 1), pool, 1, mint=mint)       # deployer still holds the LP: the rug path
    assert (lp['status'], lp['reason']) == ('unknown', 'lp_not_burned')
    fake = '0x' + '99' * 20                                                 # a fake pair that reports a fully burned LP
    assert B.evm_lp_check(rpc_for(1000, 1000, 0, pair_factory=fake), pool, 1, mint=mint)[1]['reason'] == 'lp_pool_not_factory_pair'
    assert B.evm_lp_check(rpc_for(1000, 1000, 0, registered=fake), pool, 1, mint=mint)[1]['reason'] == 'lp_pool_not_factory_pair'
    assert B.evm_lp_check(rpc_for(1000, 1000, 0), pool, 1, mint=wbnb.replace('ef', '12'))[1]['reason'] == 'lp_pool_not_factory_pair'
    def reverts(method, params):
        raise ValueError('execution reverted')                             # a V3 pool has no factory()/LP supply
    assert B.evm_lp_check(reverts, pool, 1, mint=mint)[1]['reason'] == 'lp_supply_unreadable'
    assert B.evm_lp_check(rpc_for(1000, 0, 0), '0x' + 'ab' * 32, 1, mint=mint)[1]['reason'] == 'lp_position_unprovable'
    assert B.evm_lp_check(rpc_for(1000, 1000, 0), pool, 1, mint=mint, network='base')[1]['reason'] == 'lp_factory_not_vetted'
