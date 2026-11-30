import json
import sqlite3
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from sniper_office.desk import invest_sell_quotes as Q, invest_research as research
from test_desk_plugin import NOW, call
from test_investor_research import MINT_B, SOL, SOL_B, browser_page, configured, load_receipt
from sniper_office.services import invest_receipts as R
from sniper_office.services import invest_run_audit as audit
from sniper_office.services import invest_thesis as T


POOL = '5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9'


def payload(query, **updates):
    return dict(dict(inputMint=query['inputMint'][0], outputMint=Q.USDC, inAmount=query['amount'][0],
                     outAmount='49800000', swapMode='ExactIn', priceImpactPct='0.002',
                     routePlan=[dict(bps=10000, swapInfo=dict(ammKey=POOL, inputMint=query['inputMint'][0],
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
    assert Q.cached_decimals(tools.cfg['omo_pipeline_db'], SOL) is None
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


@pytest.mark.parametrize('network,mint,usd', [('monad', MINT_B, [50]), ('bsc', SOL, [50]),
                                             ('solana', SOL+'?op=write', [50]), ('solana', Q.USDC, [50]),
                                             ('solana', SOL, [50, 100, 150, 200, 250]), ('solana', SOL, [1]),
                                             ('solana', SOL, [5000.01]), ('solana', SOL, [50, 50.0])])
def test_invalid_requests_refuse_before_reference_or_network(tmp_path, monkeypatch, network, mint, usd):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **kw: pytest.fail('invalid request reached price source'))
    monkeypatch.setattr(tools, '_browse_json', lambda url: pytest.fail('invalid request reached quote endpoint'))
    error, response = call(tools, 'invest_sell_quote', network=network, mint=mint, usd_sizes=usd)
    assert error and response['receipt_id'] is None
    assert response['result']['reason'] == ('unsupported_network' if network == 'monad' else 'sell_quote_arguments_invalid')


@pytest.mark.parametrize('chain_decimals,reported,expected', [(None, 9, 'openocean_unconfirmed'),
                                                               (9, 9, 'chain_receipt'),
                                                               (8, 9, 'sell_quote_decimals_conflict')])
def test_evm_quote_checks_decimal_conflicts(tmp_path, monkeypatch, chain_decimals, reported, expected):
    from sniper_office.services import invest_network_reads as networks

    tools, _ = configured(tmp_path, monkeypatch)
    stable, stable_decimals = networks.OPENOCEAN_CHAINS['bsc'][1:]
    monkeypatch.setattr(research, '_recorded_evm_decimals', lambda *args: (chain_decimals, None), raising=False)
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **kw: (
        {'reserves': {'base_token': MINT_B}, 'price_usd': 100}, NOW - 5, None))
    seen = []

    def capture(_tools, url, _deadline, pace):
        seen.append((url, pace))
        query = parse_qs(urlsplit(url).query)
        assert query['amount'] == ['0.5']
        return {'code': 200, 'data': {'inToken': {'address': MINT_B, 'decimals': reported},
                                      'outToken': {'address': stable, 'decimals': stable_decimals},
                                      'inAmount': str(5*10**(reported-1)), 'outAmount': str(24*10**stable_decimals)}}, None

    monkeypatch.setattr(research, '_read_invest_provider', capture)
    error, result = call(tools, 'invest_sell_quote', network='bsc', mint=MINT_B, usd_sizes=[50])
    assert len(seen) == 1 and seen[0][0].startswith('https://open-api.openocean.finance/v4/bsc/quote?')
    if chain_decimals == 8:
        assert error and result['result']['reason'] == expected and result['receipt_id'] is None
    else:
        assert not error and result['result']['token_decimals_source'] == expected
        assert result['result']['quotes'][0]['expected_usdc'] == '24'
        assert result['result']['quotes'][0]['price_deviation_over_50pct'] is True
        assert load_receipt(tools, result)['mint'] == MINT_B


def test_evm_quote_proof_uses_only_exact_scoped_chain_and_recent_goplus(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3

    tools, _ = configured(tmp_path, monkeypatch)
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as journal:
        def record(kind, network, address, decimals, at, provider='goplus'):
            measured = kind == 'chain'
            R.record(journal, actor_id=tools.actor, kind=kind, source_url='https://example.com/report', text='Report',
                     now=at, query={}, scope=dict(network=network, mint=address),
                     structured={'tool': 'chain_token_decimals', 'provider': provider, 'scope_basis': 'exact_echo',
                                 'decimals': decimals}, observed_at=at if measured else None,
                     observed_basis='measured' if measured else 'unknown')

        record('chain', 'bsc', MINT_B, 9, NOW-100)
        record('provider_metrics', 'bsc', MINT_B, 9, NOW-90)
        record('provider_metrics', 'bsc', '0x'+'ab'*20, 8, NOW-60)
        record('chain', 'base', MINT_B, 6, NOW-60)
        record('provider_metrics', 'bsc', MINT_B, 1, NOW-50, provider='openocean')
    assert research._recorded_evm_decimals(tools, 'bsc', MINT_B, NOW) == (9, 9)
    assert research._recorded_evm_decimals(tools, 'bsc', MINT_B, NOW+86400) == (9, None)
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as journal:
        record('provider_metrics', 'bsc', MINT_B, 8, NOW-10)
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **kw: pytest.fail('decimal conflict reached price provider'))
    error, result = call(tools, 'invest_sell_quote', network='bsc', mint=MINT_B, usd_sizes=[50])
    assert error and result['result']['reason'] == 'sell_quote_decimals_conflict'


@pytest.mark.parametrize('failure', ['stable_input', 'stale', 'future', 'too_many_units'])
def test_evm_quote_refuses_bad_reference_or_size_before_a_provider_call(tmp_path, monkeypatch, failure):
    from sniper_office.services import invest_network_reads as networks
    tools, _ = configured(tmp_path, monkeypatch)
    token = networks.OPENOCEAN_CHAINS['bsc'][1] if failure == 'stable_input' else MINT_B
    delta = {'stale': -61, 'future': 2}.get(failure, 0)
    price = 5e-35 if failure == 'too_many_units' else 1
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **kw: (
        {'reserves': {'base_token': token}, 'price_usd': price}, NOW+delta, None))
    monkeypatch.setattr(research, '_read_invest_provider', lambda *args: pytest.fail('invalid request reached provider'))
    error, result = call(tools, 'invest_sell_quote', network='bsc', mint=token, usd_sizes=[50])
    assert error
    assert result['result']['reason'] == {'stable_input':'sell_quote_arguments_invalid', 'stale':'sell_quote_reference_unavailable',
                                          'future':'sell_quote_reference_unavailable', 'too_many_units':'quote_unavailable'}[failure]


def test_evm_quote_rounds_size_down_before_the_request(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research, '_recorded_evm_decimals', lambda *_: (2, None))
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **kw: (
        {'reserves': {'base_token': MINT_B}, 'price_usd': 3}, NOW, None))
    def capture(_tools, url, *_):
        assert parse_qs(urlsplit(url).query)['amount'] == ['16.66']
        return None, 'quote_provider_stop'
    monkeypatch.setattr(research, '_read_invest_provider', capture)
    assert call(tools, 'invest_sell_quote', network='bsc', mint=MINT_B, usd_sizes=[50])[0]


def test_evm_quote_stop_ends_remaining_sizes(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **kw: (
        {'reserves': {'base_token': MINT_B}, 'price_usd': 100}, NOW-5, None))
    calls = []

    def capture(*args):
        calls.append(args)
        return None, 'quote_provider_stop'

    monkeypatch.setattr(research, '_read_invest_provider', capture)
    error, result = call(tools, 'invest_sell_quote', network='bsc', mint=MINT_B, usd_sizes=[50, 100])
    assert error and result['result']['reason'] == 'quote_provider_stop' and len(calls) == 1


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


def test_quote_uses_keyless_exact_token_info_for_one_call_without_chain_confirmation(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg['desk_db'] = str(tmp_path/'desk.sqlite')
    def paused(*_):
        raise research.C._Refused('quota_suspected')

    monkeypatch.setattr(research.CW, 'PublicChain', lambda *_: SimpleNamespace(_paced_call=paused))
    monkeypatch.setattr(research.market, '_chain', lambda *_: pytest.fail('keyed RPC was used'))
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **_: (
        {'reserves': {'base_token': SOL_B}, 'price_usd': 2}, NOW, None))
    seen = []

    def capture(url):
        parsed = urlsplit(url)
        assert (parsed.scheme, parsed.netloc) == ('https', 'api.jup.ag')
        query = parse_qs(parsed.query)
        seen.append(parsed.path)
        if parsed.path == '/tokens/v2/search':
            assert query == {'query': [SOL_B]}
            return browser_page(url, text=json.dumps([{'id': SOL_B, 'decimals': 6}]))
        assert parsed.path == '/swap/v1/quote' and query['amount'] == ['25000000']
        return browser_page(url, text=json.dumps(payload(query)))

    monkeypatch.setattr(tools, '_browse_json', capture)
    args = dict(network='solana', mint=SOL_B, usd_sizes=[50])
    for _ in range(2):
        error, response = call(tools, 'invest_sell_quote', **args)
        assert not error
        receipt = load_receipt(tools, response)
        assert receipt['structured']['token_decimals'] == 6
        assert receipt['structured']['token_decimals_source'] == 'jupiter_token_info_unconfirmed'
    assert seen == ['/tokens/v2/search', '/swap/v1/quote'] * 2
    assert Q.cached_decimals(tools.cfg['omo_pipeline_db'], SOL_B) is None


def _legacy_cache(path, decimals):
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE invest_jupiter_decimals(mint TEXT PRIMARY KEY, decimals INTEGER)')
        db.execute('INSERT INTO invest_jupiter_decimals VALUES(?,?)', (SOL_B, decimals))


def _holder_proof(tools, decimals=6):
    at = NOW - 1200
    with sqlite3.connect(tools.cfg['omo_pipeline_db']) as db:
        R.record(db, actor_id=tools.actor, kind='chain', source_url=None, text='Mint decimals', now=at, query={},
                 scope=dict(network='solana', mint=SOL_B), observed_at=at, observed_basis='measured',
                 structured=dict(tool='chain_token_holders', token_program=research.CW.TOKEN, decimals=decimals))


def test_matching_chain_receipt_confirms_old_cache_and_drives_the_quote(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    journal = tools.cfg['omo_pipeline_db']
    _legacy_cache(journal, 6)
    _holder_proof(tools)
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **_: (
        {'reserves': {'base_token': SOL_B}, 'price_usd': 2}, NOW, None))

    def capture(url):
        parts = urlsplit(url)
        assert parts.path == '/swap/v1/quote'
        query = parse_qs(parts.query)
        assert query['amount'] == ['25000000']
        return browser_page(url, text=json.dumps(payload(query)))

    monkeypatch.setattr(tools, '_browse_json', capture)
    error, response = call(tools, 'invest_sell_quote', network='solana', mint=SOL_B, usd_sizes=[50])
    assert not error and load_receipt(tools, response)['structured']['token_decimals_source'] == 'holder_receipt'
    assert Q.cached_decimals(journal, SOL_B) == 6


@pytest.mark.parametrize('old_cache', [True, False])
def test_onchain_conflict_refuses_quote_and_records_both_values(tmp_path, monkeypatch, old_cache):
    tools, _ = configured(tmp_path, monkeypatch)
    journal = tools.cfg['omo_pipeline_db']
    if old_cache:
        _legacy_cache(journal, 9)
    else:
        Q.remember_decimals(journal, SOL_B, 9)
    _holder_proof(tools)
    monkeypatch.setattr(tools, '_browse_json', lambda _: pytest.fail('conflicting decimals reached Jupiter'))
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **_: pytest.fail('conflicting decimals reached the price read'))
    out = tools.call('invest_sell_quote', dict(network='solana', mint=SOL_B, usd_sizes=[50]))
    response = json.loads(out['content'][0]['text'])
    assert out['isError'] and response['receipt_id'] is None
    assert response['result']['reason'] == 'sell_quote_decimals_conflict'
    fields, _ = audit._outcome('invest_sell_quote', out)
    assert (fields['outcome'], fields['reason'], fields['cached_decimals'], fields['observed_decimals']) == (
        'refused', 'sell_quote_decimals_conflict', 9, 6)
    with sqlite3.connect(tools.db_path) as db:
        text, = db.execute("SELECT text FROM office_v2_events WHERE kind='tool_result'").fetchone()
    assert json.loads(text) == response


def test_old_unconfirmed_value_cannot_replace_an_unavailable_live_lookup(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    _legacy_cache(tools.cfg['omo_pipeline_db'], 6)
    monkeypatch.setattr(tools, '_browse_json', lambda url: browser_page(url, text='[]'))
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **_: pytest.fail('old cache reached the price read'))
    error, response = call(tools, 'invest_sell_quote', network='solana', mint=SOL_B, usd_sizes=[50])
    assert error and response['result']['reason'] == 'sell_quote_decimals_unavailable'


@pytest.mark.parametrize('rows,redirect', [([{'id': SOL, 'decimals': 6}], False),
                                          ([{'id': SOL_B, 'decimals': True}], False),
                                          ([{'id': SOL_B, 'decimals': '6'}], False),
                                          ([{'id': SOL_B, 'decimals': -1}], False),
                                          ([{'id': SOL_B, 'decimals': 256}], False),
                                          ([{'id': SOL_B, 'decimals': 6}, {'id': SOL_B, 'decimals': 9}], False),
                                          ([{'id': SOL_B, 'decimals': 6}], True)])
def test_token_info_refuses_unverified_metadata(rows, redirect):
    def capture(url):
        return {'status': 200, 'url': url,
                'response_url': url if not redirect else 'https://api.jup.ag/elsewhere',
                'text': json.dumps(rows)}, False

    value, _ = Q.token_decimals(capture, SOL_B, deadline=30, clock=lambda: 10)
    assert value is None


def test_zero_decimals_are_valid():
    def capture(url):
        return {'status': 200, 'url': url, 'response_url': url,
                'text': json.dumps([{'id': SOL_B, 'decimals': 0}])}, False

    assert Q.token_decimals(capture, SOL_B, deadline=30, clock=lambda: 10) == (0, None)


@pytest.mark.parametrize('status,refusal', [(429, None), (403, 'quote_provider_stop')])
def test_token_info_provider_stop_ends_quote_before_price_read(tmp_path, monkeypatch, status, refusal):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg.pop('desk_db', None)
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **_: pytest.fail('price read ran after provider stop'))
    seen = []

    def capture(url):
        seen.append(urlsplit(url).path)
        return research.P.out(dict(status=status, url=url, response_url=url, proxy_refusal=refusal))

    monkeypatch.setattr(tools, '_browse_json', capture)
    error, response = call(tools, 'invest_sell_quote', network='solana', mint=SOL_B, usd_sizes=[50])
    assert error and response['result']['reason'] == 'quote_provider_stop' and not response['receipt_id']
    assert seen == ['/tokens/v2/search']


def test_public_snapshot_is_preferred_and_can_populate_verified_cache(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg['desk_db'] = str(tmp_path/'desk.sqlite')

    def snapshot(method, params, *_):
        assert method == 'getMultipleAccounts' and params[0] == [SOL_B]
        return {'value': [{'owner': research.CW.TOKEN, 'data': {'parsed': {
            'type': 'mint', 'info': {'supply': '100', 'decimals': 4}}}}]}, False, NOW

    def capture(_):
        pytest.fail('verified public snapshot reached Jupiter token info')

    monkeypatch.setattr(research.CW, 'PublicChain', lambda *_: SimpleNamespace(_paced_call=snapshot))
    result = research._quote_decimals(tools, SOL_B, NOW, research.time.monotonic() + 5, capture)
    assert result == dict(state='known', token_decimals=4, token_decimals_source='solana_public_rpc')
    assert Q.cached_decimals(tools.cfg['omo_pipeline_db'], SOL_B) == 4


def test_mint_cache_does_not_reuse_another_mint_or_overwrite_a_verified_value(tmp_path):
    path = tmp_path/'journal.db'
    assert Q.remember_decimals(path, SOL_B, 0) == 0
    assert Q.remember_decimals(path, SOL_B, 6) == 0
    assert Q.cached_decimals(path, SOL_B) == 0
    assert Q.cached_decimals(path, SOL) is None


def test_cache_reads_use_mode_ro_and_do_not_create_missing_journal(tmp_path, monkeypatch):
    path = tmp_path/'missing.db'
    connect = sqlite3.connect
    seen = []

    def spy(database, **options):
        seen.append((database, options['uri']))
        return connect(database, **options)

    monkeypatch.setattr(Q.sqlite3, 'connect', spy)
    assert Q.cached_decimals(path, SOL_B) is None
    assert seen == [(path.resolve().as_uri() + '?mode=ro', True)] and not path.exists()


def test_verified_cache_rejects_out_of_range_rows_and_enforces_table_check(tmp_path):
    path = tmp_path/'journal.db'
    assert Q.remember_decimals(path, SOL_B, 6) == 6
    with sqlite3.connect(path) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('INSERT INTO invest_verified_token_decimals VALUES(?,?)', (SOL, -1))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('INSERT INTO invest_verified_token_decimals VALUES(?,?)', (SOL, 6.5))
        db.execute('PRAGMA ignore_check_constraints=ON')
        db.execute('UPDATE invest_verified_token_decimals SET decimals=256 WHERE mint=?', (SOL_B,))
    assert Q.cached_decimals(path, SOL_B) is None


def test_cache_write_failure_still_returns_the_verified_live_chain_value(tmp_path, monkeypatch):
    path = tmp_path/'journal.db'

    def unavailable(*_, **__):
        raise sqlite3.OperationalError('cache is unavailable')

    monkeypatch.setattr(Q.sqlite3, 'connect', unavailable)
    assert Q.remember_decimals(path, SOL_B, 6) == 6


def test_verified_cache_usable_without_rpc_or_live_token_info(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg.pop('desk_db', None)
    path = tools.cfg['omo_pipeline_db']
    assert Q.remember_decimals(path, SOL_B, 6) == 6
    result = research._quote_decimals(tools, SOL_B, NOW, research.time.monotonic() + 5,
                                      lambda _: pytest.fail('verified cache triggered a lookup'))
    assert result == dict(state='known', token_decimals=6, token_decimals_source='verified_cache')


@pytest.mark.parametrize('metadata_decimals', [6, 9])
def test_chain_confirmation_arriving_during_lookup_is_checked(tmp_path, monkeypatch, metadata_decimals):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg.pop('desk_db', None)

    def capture(url):
        Q.remember_decimals(tools.cfg['omo_pipeline_db'], SOL_B, 6)
        return {'status': 200, 'url': url, 'response_url': url,
                'text': json.dumps([{'id': SOL_B, 'decimals': metadata_decimals}])}, False

    result = research._quote_decimals(tools, SOL_B, NOW, research.time.monotonic() + 5, capture)
    if metadata_decimals == 6:
        assert result == dict(state='known', token_decimals=6, token_decimals_source='verified_cache')
    else:
        assert result['reason'] == 'sell_quote_decimals_conflict' and result['cached_decimals'] == 6
