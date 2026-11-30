import json
from urllib.parse import parse_qs, urlsplit

import pytest

from sniper_office.desk import invest_sell_quotes as Q, invest_research as research
from test_desk_plugin import NOW, call
from test_investor_research import MINT_B, SOL, SOL_B, browser_page, configured, load_receipt
from sniper_office.services import invest_receipts as R
from sniper_office.services import invest_thesis as T


POOL = '5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9'


def payload(query, **updates):
    return dict(dict(inputMint=query['inputMint'][0], outputMint=Q.USDC, inAmount=query['amount'][0],
                     outAmount='49800000', swapMode='ExactIn', priceImpactPct='0.002',
                     routePlan=[dict(bps=10000, swapInfo=dict(ammKey=POOL, inputMint=SOL,
                         outputMint=Q.USDC, label='Raydium'))]), **updates)


def test_exact_mint_sell_quote_calls_only_the_fixed_get_path_and_records_receipt(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **kwargs: (
        {'reserves': {'base_token': SOL}, 'price_usd': 100}, NOW, None))
    requests = []

    def capture(url):
        target = urlsplit(url)
        keys = parse_qs(target.query)
        assert (target.scheme, target.netloc, target.path) == ('https', 'api.jup.ag', '/swap/v1/quote')
        assert set(keys) == {'inputMint', 'outputMint', 'amount', 'swapMode', 'slippageBps'}
        assert keys['outputMint'] == [Q.USDC] and keys['swapMode'] == ['ExactIn']
        assert keys['slippageBps'] == ['50']
        requests.append(keys['amount'][0])
        return browser_page(url, text=json.dumps(payload(keys, swapTransaction='unexpected_opaque_data')))

    monkeypatch.setattr(tools, '_browse_json', capture)
    error, response = call(tools, 'invest_sell_quote', network='solana', mint=SOL, usd_sizes=[50, 500])
    assert not error and requests == ['500000000', '5000000000']
    assert response['result']['quotes'][0]['expected_usdc'] == '49.8'
    assert response['result']['quotes'][0]['route'][0]['label'] == 'Raydium'
    assert 'unexpected_opaque_data' not in str(response)
    receipt = load_receipt(tools, response)
    assert receipt['source_url'] == Q.ENDPOINT and receipt['kind'] == 'market'
    assert R.about(receipt, dict(network='solana', mint=SOL)) == 'coin'
    assert R.about(receipt, dict(network='solana', mint=SOL_B)) == 'other'
    ident = dict(network='solana', mint=SOL)
    cited = [receipt['id']]
    evidence = {receipt['id']: receipt}
    assert T._assessment({'assessment': {'downside_risk': {'score': 50, 'receipts': cited}}}, evidence, ident,
                         full=False)['downside_risk']['receipts'] == cited
    assert T._modules({'modules': {'valuation': {'status': 'partial', 'reason': 'Liquidity quote only.',
                                                  'receipts': cited}}}, evidence, ident, full=False,
                      require_search=False, previous_at=None)['valuation']['receipts'] == cited


def test_waits_only_for_local_pace_then_stops_sizing_on_429():
    at = 20
    requests = []

    def sleep(delay):
        nonlocal at
        at += delay

    def capture(url):
        requests.append(at)
        if len(requests) == 1:
            return {'status': 403, 'proxy_refusal': 'quote_paced', 'url': url, 'response_url': url}, False
        return {'status': 429, 'url': url, 'response_url': url}, False

    doc = Q.read(capture, SOL, Q.sizes([50, 100, 200]), price=100, decimals=9, deadline=30,
                 clock=lambda: at, sleep=sleep)
    assert requests == [20, 22] and doc['quotes'] == [] and doc['reason'] == 'quote_provider_stop'


@pytest.mark.parametrize('network,mint,usd', [('bsc', SOL, [50]), ('bsc', MINT_B, [50]),
                                             ('solana', SOL+'?op=write', [50]), ('solana', Q.USDC, [50]),
                                             ('solana', SOL, [50, 100, 150, 200, 250]), ('solana', SOL, [1]),
                                             ('solana', SOL, [5000.01]), ('solana', SOL, [50, 50.0])])
def test_invalid_requests_refuse_before_reference_or_network(tmp_path, monkeypatch, network, mint, usd):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **kw: pytest.fail('invalid request reached price source'))
    monkeypatch.setattr(tools, '_browse_json', lambda url: pytest.fail('invalid request reached quote endpoint'))
    error, response = call(tools, 'invest_sell_quote', network=network, mint=mint, usd_sizes=usd)
    assert error and response['receipt_id'] is None
    assert response['result']['reason'] == ('unsupported_network' if network == 'bsc' else 'sell_quote_arguments_invalid')


def test_largest_quote_is_included_at_exactly_5000():
    assert Q.sizes([50, 5000]) == [50, 5000]


@pytest.mark.parametrize('change', ['redirect', 'inputMint', 'outputMint', 'inAmount', 'swapMode'])
def test_invalid_quote_cannot_satisfy_exact_input(change):
    def capture(url):
        query = parse_qs(urlsplit(url).query)
        values = {} if change == 'redirect' else {change: 'wrong'}
        return {'status': 200, 'url': url if change != 'redirect' else 'https://api.jup.ag/other',
                'response_url': url, 'text': json.dumps(payload(query, **values))}, False

    doc = Q.read(capture, SOL, Q.sizes([50]), price=100, decimals=9, deadline=30, clock=lambda: 10)
    assert doc['state'] == 'unknown' and doc['quotes'] == []
