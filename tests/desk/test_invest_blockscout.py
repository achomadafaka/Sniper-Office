"""Fixture-only coverage for the Investor's host Blockscout client."""

from contextlib import closing
from email.message import Message
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import HTTPHandler, HTTPSHandler, build_opener
from urllib.response import addinfourl

import pytest

from sniper_office.desk import invest_blockscout as B
from sniper_office.desk import paper as P
from sniper_office.services import invest_run_audit as audit
from test_investor_research import MINT_A, MINT_B, call, configured, load_receipt

KEY = 'proapi_syntheticfixtureonly'
HOLDER = '0x' + 'd1' * 20

TOKEN = dict(address_hash=MINT_A.upper().replace('0X', '0x'), type='ERC-20', decimals='18',
             holders_count='234', total_supply='200000000000000000000', reputation='ok')
HOLDERS = dict(items=[dict(address=dict(hash=HOLDER), value='1000000000000000000', token_id=None)],
               next_page_params=dict(items_count=1, value='1000000000000000000'))


class Response(BytesIO):
    status = 200

    def __init__(self, url, body, **headers):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.url = url
        self.headers = Message()
        for name, value in headers.items():
            self.headers[name] = value

    def geturl(self):
        return self.url


@pytest.mark.parametrize('tool, args, returned, expected, match', [
    ('invest_token_security', dict(address=MINT_A), TOKEN, '/api/v2/tokens/' + MINT_A, 'exact_echo'),
    ('chain_token_holders', dict(mint=MINT_A), HOLDERS, '/api/v2/tokens/' + MINT_A + '/holders?items_count=20', 'url_bound'),
])
def test_blockscout_seat_tools_keep_key_host_side_and_exact_scope(
        tmp_path, monkeypatch, tool, args, returned, expected, match, caplog):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg['research_env_file'] = str(tmp_path / 'synthetic-research.fixture')
    keys = []
    def value(path, name):
        keys.append((path, name))
        return KEY
    monkeypatch.setattr(B.C, '_env_value', value)
    attempted = []

    def capture(request, **_):
        attempted.append((request.full_url, request.get_method(), request.get_header('Authorization')))
        assert request.get_header('Accept') == 'application/json'
        return Response(request.full_url, returned)
    monkeypatch.setattr(B._OPENER, 'open', capture)
    error, reply = call(tools, tool, network='robinhood', **args)
    assert not error and keys == [(tools.cfg['research_env_file'], 'BLOCKSCOUT_API_KEY')]
    assert attempted == [(B.ROOT + expected, 'GET', 'Bearer ' + KEY)]
    doc = reply['result']
    assert doc['scope_basis'] == match and doc['chain_id'] == 4663 and doc['state'] == 'partial'
    if tool == 'invest_token_security':
        assert doc['holder_count'] == 234 and doc['decimals'] == 18
        assert doc['is_honeypot'] is doc['buy_tax_pct'] is doc['sell_tax_pct'] is None
    else:
        assert doc['holders'] == [dict(address=HOLDER, balance_atomic='1000000000000000000')]
        assert doc['more_holders'] is True and doc['concentration'] is None
    receipt = load_receipt(tools, reply)
    assert (receipt['kind'], receipt['network'], receipt['mint'], receipt['source_url']) == (
        'provider_metrics', 'robinhood', MINT_A, B.ROOT + expected)
    assert receipt['observed_at'] is None
    summary = audit._outcome(tool, P.out(reply, error))[0]
    assert summary['reason'] in ('indexed_holder_sample', 'token_behavior_unverified')
    assert KEY not in json.dumps([reply, receipt, summary]) and KEY not in caplog.text
    path = tmp_path / 'blockscout_invest_reads.db'
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('bad', [
    dict(TOKEN, address_hash=MINT_B),
    dict(TOKEN, chain_id=1),
    dict(TOKEN, name='xx' + KEY),
    b'{"address_hash":"0x1111111111111111111111111111111111111111","address_hash":"0x1111111111111111111111111111111111111111","type":"ERC-20","holders_count":"2"}',
])
def test_blockscout_wrong_scope_or_secret_echo_never_creates_a_receipt(tmp_path, monkeypatch, bad):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(B, 'research_key', lambda _: KEY)
    monkeypatch.setattr(B._OPENER, 'open', lambda request, **_: Response(request.full_url, bad))
    error, reply = call(tools, 'invest_token_security', network='robinhood', address=MINT_A)
    assert error and reply['receipt_id'] is None and reply['result']['reason'] == 'provider_data_unverified'
    assert KEY not in json.dumps(reply)
    assert not tmp_path.joinpath('journal.sqlite').exists()


@pytest.mark.parametrize('rows', [
    [], [{'address': {}, 'value': '1'}],
    [*HOLDERS['items'], *HOLDERS['items']],
    [dict(HOLDERS['items'][0], token=dict(address_hash=MINT_B))],
    [dict(HOLDERS['items'][0], token_id='1')],
])
def test_blockscout_holder_shape_fails_closed(rows):
    assert B.holder_fields(dict(HOLDERS, items=rows), MINT_A) is None


def timed_client(tmp_path):
    clock = SimpleNamespace(now=100.)
    def advance(seconds):
        clock.now += seconds
    client = B.Client(tmp_path, KEY, deadline=200, clock=lambda: clock.now, monotonic=lambda: clock.now, sleep=advance)
    return client, clock


@pytest.mark.parametrize('status,reason,stop_until', [
    (403, 'provider_access_refused', 1000.),
    (429, 'provider_rate_limited', 225.),
    (402, 'provider_credits_exhausted', 86400.),
])
def test_blockscout_provider_stop_is_shared_and_no_retry(
        tmp_path, monkeypatch, status, reason, stop_until):
    client, clock = timed_client(tmp_path)
    attempted = []
    def refuse(request, **_):
        attempted.append(request.full_url)
        headers = Message()
        headers['Retry-After'] = '125'
        raise HTTPError(request.full_url, status, KEY, headers, BytesIO(KEY.encode()))

    monkeypatch.setattr(B._OPENER, 'open', refuse)
    assert client.token(MINT_A) == (None, reason)
    assert client.holders(MINT_A) == (None, reason)
    assert attempted == [B.TOKEN_ROOT + MINT_A]
    other = B.Budget(client.budget.store.path, clock=lambda: clock.now)
    assert other.reserve('rpc') == (None, reason, 0)
    with closing(sqlite3.connect(client.budget.store.path)) as db:
        assert db.execute('SELECT used, stop_until FROM account').fetchone() == (1, stop_until)


def test_blockscout_hard_daily_request_budget_is_atomic_across_lanes(tmp_path, monkeypatch):
    monkeypatch.setattr(B, 'DAILY_REQUESTS', 2)
    client, clock = timed_client(tmp_path)
    ledger = client.budget
    # In flight requests exclude every lane. After settlement only the touched lane is paced.
    slot, _, _ = ledger.reserve('rest')
    assert ledger.reserve('rpc')[1] == 'provider_paced'
    assert ledger.settle('rest', slot, 200, {})
    assert ledger.reserve('rest')[1] == 'provider_paced'
    slot, _, _ = ledger.reserve('rpc')
    assert ledger.settle('rpc', slot, 200, {})
    assert ledger.reserve('rest')[1] == ledger.reserve('rpc')[1] == 'provider_daily_budget_exhausted'
    clock.now = 86400
    new, reason, _ = B.Budget(ledger.store.path, clock=lambda: clock.now).reserve('rest')
    assert new == 86400 and reason is None


def test_blockscout_zero_provider_credits_stops_the_next_call(tmp_path, monkeypatch):
    client, _ = timed_client(tmp_path)
    monkeypatch.setattr(B._OPENER, 'open', lambda req, **_: Response(req.full_url, TOKEN, **{'X-Credits-Remaining': '0'}))
    assert client.token(MINT_A) == (TOKEN, None)
    assert client.token(MINT_A) == (None, 'provider_credits_exhausted')


def test_blockscout_never_reads_redirect_target_and_rejects_oversize(tmp_path, monkeypatch):
    client, clock = timed_client(tmp_path)
    assert B._NoRedirect().redirect_request(None, None, 302, '', {}, 'https://somewhere.example') is None
    def bad(url, **_):
        return Response('https://misdirected.example/', TOKEN)
    monkeypatch.setattr(B._OPENER, 'open', bad)
    assert client.token(MINT_A) == (None, 'provider_read_unavailable')
    monkeypatch.setattr(B._OPENER, 'open', lambda req, **_: Response(req.full_url, b'b' * (B.BODY_LIMIT + 1)))
    assert client.token(MINT_A) == (None, 'response_too_large')
    assert clock.now == 102.


def test_blockscout_ignores_the_environment_https_proxy(monkeypatch):
    monkeypatch.setenv('https_proxy', 'http://proxy.example:9000')
    monkeypatch.setenv('no_proxy', '')
    requests = []

    class Capture(HTTPSHandler):
        def https_open(self, request):
            requests.append((request.host, request.has_proxy(), request._tunnel_host))
            response = addinfourl(BytesIO(), Message(), request.full_url, 200)
            response.msg = 'OK'
            return response

    monkeypatch.setattr(B, 'build_opener', lambda *handlers: build_opener(*handlers, Capture()))
    with B._make_opener().open('https://api.blockscout.com/4663/sealed-fixture') as reply:
        assert reply.status == 200
    assert requests == [('api.blockscout.com', False, None)]


def test_blockscout_opener_never_follows_a_302(monkeypatch):
    visited = []

    class RedirectFixture(HTTPHandler):
        def http_open(self, request):
            visited.append(request.full_url)
            headers = Message()
            status = 302 if len(visited) == 1 else 200
            headers['Location'] = 'http://different.example/redirected'
            response = addinfourl(BytesIO(), headers, request.full_url, status)
            response.msg = 'Found'
            return response

    monkeypatch.setattr(B, 'build_opener', lambda *handlers: build_opener(*handlers, RedirectFixture()))
    with pytest.raises(HTTPError, match='302'):
        B._make_opener().open('http://origin.example/start')
    assert visited == ['http://origin.example/start']


def test_blockscout_slow_drip_body_exceeds_total_deadline_before_it_finishes(tmp_path, monkeypatch):
    client, clock = timed_client(tmp_path)
    client.deadline = 105.
    reads = []

    class Slow(Response):
        def read(self, _size):
            pytest.fail('one unbounded body read used')

        def read1(self, _size):
            clock.now += 2
            reads.append(clock.now)
            return super().read(10)

    monkeypatch.setattr(B._OPENER, 'open', lambda req, **_: Slow(req.full_url, TOKEN))
    assert client.token(MINT_A) == (None, 'provider_local_deadline')
    assert reads == [102., 104., 106.]


def test_blockscout_three_transport_failures_start_one_shared_backoff(tmp_path, monkeypatch):
    client, clock = timed_client(tmp_path)
    seen = []

    def fail(request, **_):
        seen.append(request.full_url)
        if len(seen) == 2:
            raise TimeoutError()
        raise HTTPError(request.full_url, 503, '', Message(), BytesIO())

    monkeypatch.setattr(B._OPENER, 'open', fail)
    for _ in range(3):
        assert client.token(MINT_A)[0] is None
    assert client.holders(MINT_A) == (None, 'provider_backoff')
    assert B.Budget(client.budget.store.path, clock=lambda: clock.now).reserve('rpc')[1] == 'provider_backoff'
    assert len(seen) == 3
    with closing(sqlite3.connect(client.budget.store.path)) as db:
        assert db.execute('SELECT stop_until FROM account').fetchone() == (clock.now + 300,)


def test_blockscout_rpc_errors_count_toward_the_rest_backoff(tmp_path, monkeypatch):
    client, _ = timed_client(tmp_path)
    calls = []

    def revert(request, **_):
        calls.append(request.get_method())
        return Response(request.full_url, dict(jsonrpc='2.0', id=1, error={'code': 3, 'message': 'reverted'}))

    monkeypatch.setattr(B._OPENER, 'open', revert)
    for _ in range(3):
        assert client.quote(MINT_A, 12, 50) == (None, 'quote_route_unavailable')
    assert client.holders(MINT_A) == (None, 'provider_backoff')
    assert calls == ['POST', 'POST', 'POST']


@pytest.mark.parametrize('message', ['execution reverted: credits exhausted', 'execution reverted: rate limit'])
def test_blockscout_contract_revert_text_cannot_set_the_account_stop(tmp_path, monkeypatch, message):
    client, _ = timed_client(tmp_path)

    def revert(request, **_):
        doc = dict(jsonrpc='2.0', id=1, error=dict(code=3, message=message))
        return Response(request.full_url, doc if request.data else TOKEN)

    monkeypatch.setattr(B._OPENER, 'open', revert)
    assert client.quote(MINT_A, 12, 50) == (None, 'quote_route_unavailable')
    assert client.token(MINT_A) == (TOKEN, None)
    with closing(sqlite3.connect(client.budget.store.path)) as db:
        assert db.execute('SELECT stop_until,reason FROM account').fetchone() == (0., None)


@pytest.mark.parametrize('code,expected', [(429, 'provider_rate_limited'), (-32005, 'provider_rate_limited'),
                                           (402, 'provider_credits_exhausted'), (-32429, 'provider_credits_exhausted')])
def test_blockscout_numeric_rpc_stop_works_without_message(tmp_path, monkeypatch, code, expected):
    client, _ = timed_client(tmp_path)
    seen = []

    def refuse(request, **_):
        seen.append(request.get_method())
        return Response(request.full_url, dict(jsonrpc='2.0', id=1, error=dict(code=code)))

    monkeypatch.setattr(B._OPENER, 'open', refuse)
    assert client.quote(MINT_A, 12, 50) == (None, expected)
    assert client.token(MINT_A) == (None, expected)
    assert seen == ['POST']


def test_blockscout_own_deadline_neither_advances_nor_clears_outage_streak(tmp_path, monkeypatch):
    client, clock = timed_client(tmp_path)
    attempts = []

    def fail(request, **_):
        attempts.append(request.full_url)
        if len(attempts) == 2:
            clock.now = client.deadline
            raise TimeoutError()
        raise HTTPError(request.full_url, 503, '', Message(), BytesIO())

    monkeypatch.setattr(B._OPENER, 'open', fail)
    client.token(MINT_A)
    assert client.token(MINT_A) == (None, 'provider_local_deadline')
    client.deadline = clock.now + 20
    client.token(MINT_A)
    with closing(sqlite3.connect(client.budget.store.path)) as db:
        assert db.execute('SELECT consecutive FROM health').fetchone() == (2,)
        assert db.execute('SELECT stop_until FROM account').fetchone() == (0.,)
    client.token(MINT_A)
    assert client.holders(MINT_A) == (None, 'provider_backoff')
    assert len(attempts) == 4


def test_robinhood_quote_missing_key_refuses_before_reference_read(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(B._OPENER, 'open', lambda *_a, **_k: pytest.fail('missing key sent a request'))
    error, reply = call(tools, 'invest_sell_quote', network='robinhood', mint=MINT_A, usd_sizes=[100])
    assert error and reply['receipt_id'] is None and reply['result']['reason'] == 'provider_key_missing'


def evm_word(value):
    return format(value, '064x') if isinstance(value, int) else '0' * 24 + value[2:]


def quote_fixture(tmp_path, monkeypatch, *, block_age=12, mode=None):
    from datetime import datetime, timezone
    from sniper_office.desk import invest_research as research
    from test_investor_research import NOW
    tools, _ = configured(tmp_path, monkeypatch)
    clock = SimpleNamespace(now=float(NOW))
    tools.clock = lambda: clock.now
    monkeypatch.setattr(B, 'research_key', lambda _: KEY)
    original = B.Client

    def advance(seconds):
        clock.now += seconds

    def client(stem, key, *, deadline):
        return original(stem, key, deadline=clock.now + 30, clock=lambda: clock.now,
                        monotonic=lambda: clock.now, sleep=advance)

    monkeypatch.setattr(B, 'Client', client)
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **kw: (
        dict(reserves=dict(base_token=MINT_A if mode != 'wrong_reference' else MINT_B), price_usd=3),
        clock.now - 61 if mode == 'stale_reference' else clock.now, None))
    chain_id = '0x1234'
    timestamp = datetime.fromtimestamp(NOW-block_age, timezone.utc).isoformat()
    seen = []

    def capture(request, **_):
        body = json.loads(request.data) if request.data else None
        seen.append((request.get_method(), request.full_url, body))
        assert request.get_header('Authorization') == 'Bearer ' + KEY
        if body is None:
            assert request.full_url == 'https://api.blockscout.com/4663/api/v2/main-page/blocks'
            return Response(request.full_url, [dict(height=int(chain_id, 16), timestamp=timestamp)])
        assert request.full_url == 'https://api.blockscout.com/4663/json-rpc'
        assert body.keys() == {'jsonrpc', 'id', 'method', 'params'}
        assert (body['jsonrpc'], body['id'], body['method']) == ('2.0', 1, 'eth_call')
        contract, block = body['params']
        assert block == chain_id and set(contract) == {'to', 'data'}
        to, data = contract['to'], contract['data']
        if to == '0x1e324b9316138ca9a73f960213621ad1aaf01b89':
            from sniper_office.services.creator._abi import keccak
            gateway_selector = keccak(text='calculateL2TokenAddress(address)')[:4].hex()
            assert data == '0x' + gateway_selector + evm_word('0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48')
            returned = evm_word(MINT_B if mode == 'wrong_gateway' else '0x80e0e24718dbfcad49ecaa6f1e6c89a190586ca8')
        elif data == '0x313ce567':
            if to == MINT_A:
                returned = evm_word(2)
            else:
                assert to == '0x80e0e24718dbfcad49ecaa6f1e6c89a190586ca8'
                returned = evm_word(18 if mode == 'wrong_output_decimals' else 6)
        else:
            assert to == '0x89e5db8b5aa49aa85ac63f691524311aeb649eba'
            assert data == '0xd06ca61f' + ''.join(map(evm_word, (
                3333, 64, 2, MINT_A, '0x80e0e24718dbfcad49ecaa6f1e6c89a190586ca8')))
            if mode == 'rate_limited':
                raise HTTPError(request.full_url, 429, '', Message(), BytesIO())
            if mode == 'rpc_rate_limited':
                return Response(request.full_url, dict(jsonrpc='2.0', id=1,
                    error=dict(code=-32005, message='request rate exceeded')), **{'Retry-After': '125'})
            returned = ''.join(map(evm_word, (32, 2, 3334 if mode == 'wrong_amount' else 3333, 92000000)))
        return Response(request.full_url, dict(jsonrpc='2.0', id=1, result='0x' + returned))

    monkeypatch.setattr(B._OPENER, 'open', capture)
    return tools, seen


def test_robinhood_quote_binds_canonical_usdc_route_sizes_and_block(tmp_path, monkeypatch):
    tools, seen = quote_fixture(tmp_path, monkeypatch)
    error, reply = call(tools, 'invest_sell_quote', network='robinhood', mint=MINT_A, usd_sizes=[100])
    assert not error, reply
    result = reply['result']
    assert (result['state'], result['reason']) == ('partial', 'quote_indicative')
    assert result['quote_kind'] == 'v2_reserve_quote' and result['sellability'] == 'unknown'
    assert result['quotes'][0]['expected_usdc'] == 92
    assert result['quotes'][0]['input_amount_atomic'] == '3333'
    assert result['block_height'] == 0x1234 and result['token_decimals'] == 2
    assert [method for method, _, _ in seen] == ['GET', 'POST', 'POST', 'POST', 'POST']
    receipt = load_receipt(tools, reply)
    assert (receipt['network'], receipt['mint'], receipt['source_url']) == (
        'robinhood', MINT_A, 'https://api.blockscout.com/4663/json-rpc')
    assert KEY not in json.dumps([reply, receipt])


def test_robinhood_quote_tool_cannot_accept_a_method_or_destination(tmp_path, monkeypatch):
    tools, seen = quote_fixture(tmp_path, monkeypatch)
    error, reply = call(tools, 'invest_sell_quote', network='robinhood', mint=MINT_A,
                        usd_sizes=[100], method='eth_sendRawTransaction', to=MINT_B)
    assert error and reply == 'bad_arguments' and not seen


@pytest.mark.parametrize('mode,block_age,reason,total', [
    ('wrong_reference', 12, 'sell_quote_reference_unavailable', 0),
    ('stale_reference', 12, 'sell_quote_reference_unavailable', 0),
    ('wrong_gateway', 12, 'quote_output_unverified', 2),
    ('wrong_output_decimals', 12, 'quote_output_unverified', 3),
    ('wrong_amount', 12, 'quote_route_unavailable', 5),
    ('rate_limited', 12, 'provider_rate_limited', 5),
    ('rpc_rate_limited', 12, 'provider_rate_limited', 5),
    (None, 61, 'quote_block_stale', 1),
])
def test_robinhood_quote_fails_closed_without_route_proof_or_current_data(
        tmp_path, monkeypatch, mode, block_age, reason, total):
    tools, seen = quote_fixture(tmp_path, monkeypatch, block_age=block_age, mode=mode)
    error, reply = call(tools, 'invest_sell_quote', network='robinhood', mint=MINT_A, usd_sizes=[100])
    assert error and reply['receipt_id'] is None and reply['result']['reason'] == reason, reply
    assert len(seen) == total
    assert audit._outcome('invest_sell_quote', P.out(reply, error))[0]['reason'] == reason
    assert not tmp_path.joinpath('journal.sqlite').exists()
