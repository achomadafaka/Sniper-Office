"""Fixture-only coverage for the Investor's host Blockscout client."""

from contextlib import closing
from email.message import Message
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from urllib.error import HTTPError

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
