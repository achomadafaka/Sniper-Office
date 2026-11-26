from sniper_office.services import omo_screen as S

NOW = 1800000000


def pair(network='base', age=12, liquidity=10000, symbol='PUP', mint=None):
    return dict(chainId=network, pairAddress='0x' + 'b' * 40, pairCreatedAt=(NOW-age*3600)*1000,
                baseToken=dict(address=mint or '0x' + 'a' * 40, symbol=symbol, name=symbol),
                fdv=18000, priceUsd='0.01', liquidity={'usd': liquidity},
                volume=dict(m5=2000, h1=32000, h6=150000, h24=410000),
                txns={'h1': {'buys': 250, 'sells': 150}}, priceChange=dict(h1=4, h6=10),
                info=dict(websites=[dict(url='https://example.com')], socials=[dict(type='twitter')]))


def test_exact_upstream_screen_filters_and_depth_floors():
    good = pair()
    assert S.candidate(good, NOW, set())['vol1h'] == 32000
    assert S.candidate(pair(age=25), NOW, set()) is None
    assert S.candidate(pair(symbol='404 LIFE'), NOW, set()) is None
    fake = dict(good, txns={'h1': {'buys': 250, 'sells': 0}})
    assert S.candidate(fake, NOW, set()) is None
    assert S.candidate(dict(good, info={}), NOW, set()) is None
    assert S.candidate(dict(good, volume=dict(good['volume'], m5=499)), NOW, set()) is None


def test_screen_uses_profiles_boosts_queries_and_namespaced_pool_dedupe():
    good = pair()
    same_address_other_chain = pair('bsc')
    mint = good['baseToken']['address']
    urls = []

    def get(url):
        urls.append(url)
        if '/token-boosts/top/' in url:
            return [dict(chainId='base', tokenAddress=mint)], None
        if '/token-profiles/' in url:
            return [dict(chainId='bsc', tokenAddress=mint)], None
        if '/tokens/' in url:
            return dict(pairs=[good, same_address_other_chain]), None
        return {}, None

    board = S.scan(get, NOW, 1)
    assert {(c['network'], c['boosted']) for c in board} == {('base', True), ('bsc', False)}
    assert len([u for u in urls if '/search?' in u]) == len(S.NETWORKS)
    assert any('/token-boosts/latest/' in u for u in urls)
    assert S.research(get, 'base', mint)['pools'] == 1


def test_screen_keeps_bsc_candidate_with_exact_four_meme_presence():
    mint = '0x' + 'a' * 40
    good = dict(pair('bsc', mint=mint), info={})
    lookups = []
    metadata = dict(address=mint, twitterUrl='https://x.com/project')

    def get(url):
        if url.startswith('https://four.meme/'):
            lookups.append(url)
            return dict(code=0, data=metadata), None
        if '/search?' in url or '/latest/dex/tokens/' in url:
            return dict(pairs=[good, dict(good, pairAddress='0x' + 'c' * 40)]), None
        return {}, None

    row, = S.scan(get, NOW, 0)
    assert row['socials'] == ['twitter']
    assert row['snapshot']['listed_links'][0]['url'] == 'https://x.com/project'
    assert len(lookups) == 1
    assert S.research(get, 'bsc', mint)['socials'] == ['twitter']
    metadata.clear()
    assert S.scan(get, NOW, 0) == []


def test_chain_quota_keeps_two_for_each_chain_even_when_solana_dominates():
    chains = ('solana', 'base', 'elysium', 'ethereum')
    rows = [dict(network=chain, mint=f'{chain}-{i}') for chain in chains for i in range(12)]
    board = S.quota(rows, 16)
    assert len(board) == 16
    assert sum(r['network'] == 'solana' for r in board) <= 6
    assert all(sum(r['network'] == chain for r in board) >= 2 for chain in chains)


def test_gecko_discovery_adds_exact_chain_before_original_filter():
    mint = '0x' + 'a' * 40
    seen = []

    def get(url):
        seen.append(url)
        if 'geckoterminal.com' in url and '/elysium/' in url:
            return dict(data=[dict(relationships=dict(base_token=dict(data=dict(id='elysium_' + mint))))]), None
        if '/dex/tokens/' in url:
            assert url.endswith(mint)
            return dict(pairs=[pair('elysium', mint=mint)]), None
        return {}, None

    result, = S.scan(get, NOW, 0, ('elysium',))
    assert result['network'] == 'elysium'
    assert any('/elysium/new_pools' in url for url in seen)
    assert any('/elysium/trending_pools' in url for url in seen)
    assert any('q=elysium%20' in url for url in seen)
