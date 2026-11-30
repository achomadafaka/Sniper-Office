import pytest
from contextlib import closing
from types import SimpleNamespace
import time

from sniper_office import egress_proxy, netguard, public_quote_pace as Q
from sniper_office.desk import invest_providers as P
from sniper_office.desk import invest_research as research, paper
from sniper_office.services import invest_network_reads as N


MINT = 'FsptCEtQKEefuPXt78Pe7L2xXLdeB2YuCeiJxWh3pump'


def test_bound_risk_read_only_accepts_the_exact_report_endpoint(tmp_path):
    gate = N.gates(tmp_path)[N.RUGCHECK_HOST]
    report = f'/v1/tokens/{MINT}/report'.encode()
    assert gate.allow(report)
    assert not gate.allow(report + b'?key=abc')
    assert not gate.allow(report + b'/write')
    assert not gate.allow(b'/v1/tokens/short/report')
    assert not gate.allow(report.replace(b'report', b'../report'))
    assert gate.store.pace_s == 2


def test_rugcheck_requires_exact_mint_and_does_not_treat_missing_lock_metrics_as_safe():
    assert P.rugcheck_fields({'score': 1, 'lpLockedPct': 100}, MINT) is None
    assert P.rugcheck_fields({'mint': 'So11111111111111111111111111111111111111112'}, MINT) is None
    fields = P.rugcheck_fields({'mint': MINT, 'score': 1, 'lpLockedPct': 100}, MINT)
    assert fields['lp_locked_pct_by_pool'] is None and fields['rugged'] is None
    assert fields['provider_as_of'] is None


@pytest.mark.parametrize('missing,extra', [(True, 0), (False, 8)])
def test_rugcheck_marks_incomplete_pool_lock_coverage_unknown(missing, extra):
    def pool(i, pct):
        return {'pubkey': 'A' * 31 + 'BCDEFGHJKLMNP'[i], 'lp': {'lpLockedPct': pct}}

    rows = [pool(0, 100), pool(1, None if missing else 100)] + [pool(i, 100) for i in range(2, 2 + extra)]
    fields = P.rugcheck_fields({'mint': MINT, 'markets': rows, 'risks': [
        {'name': 'Risk\n\x00\u200b\u200f\u2028\u2029\u202e\u2069label'}]}, MINT)
    assert fields['pool_count'] == len(rows)
    assert fields['pools_without_lock_data'] == int(missing)
    assert fields['pools_truncated'] is bool(extra)
    assert fields['overall_lp_lock_state'] == 'unknown'
    assert fields['risks'][0]['name'] == 'Risklabel'


def test_bound_reads_have_a_small_sqlite_page_limit_and_missing_stores_fail_closed(tmp_path):
    rules = N.gates(tmp_path)
    store = rules[N.RUGCHECK_HOST].store
    assert type(store.reserve()) is float
    with closing(store._connect()) as conn:
        assert conn.execute('PRAGMA max_page_count').fetchone()[0] == 16
    proxy = egress_proxy.Proxy('/unused', peer_uid=0, deny=frozenset(), ca=object(), read_gates=N.gates(None))
    assert proxy.decide(N.RUGCHECK_HOST, count=False) == 'quote_pace_unavailable'
    assert proxy.decide(N.GOPLUS_HOST, count=False) == 'quote_pace_unavailable'
    assert proxy.decide('unbound.example', count=False) is None


@pytest.mark.parametrize('status, refusal, changed, expected', [(200, None, True, 'provider_read_unavailable'),
                                                                 (429, None, False, 'quote_provider_stop'),
                                                                 (403, 'quote_provider_stop', False, 'quote_provider_stop')])
def test_provider_client_refuses_changed_response_or_stops_without_retry(status, refusal, changed, expected):
    url = f'https://{N.RUGCHECK_HOST}/v1/tokens/{MINT}/report'
    calls = []

    def run(command, **_):
        calls.append(command)
        return paper.out(dict(state='known', url=url, response_url=url + '/other' if changed else url,
                              status=status, proxy_refusal=refusal, text='{"score":1}'))

    tools = SimpleNamespace(_browser_visit=lambda _url: None, _run_tool=run)
    assert research._read_invest_provider(tools, url, time.monotonic()+12, 2) == (None, expected)
    assert len(calls) == 1


def test_goplus_only_allows_one_exact_contract_and_preserves_unknown_honeypot(tmp_path):
    address = '0x' + '12'*20
    other = '0x' + '34'*20
    path = f'/api/v1/token_security/56?contract_addresses={address}'.encode()
    gate = N.gates(tmp_path)[N.GOPLUS_HOST]
    assert gate.allow(path) and gate.store.pace_s == 3
    assert not gate.allow(path + b'&api_key=reject')
    assert not gate.allow(path + b',' + other.encode())
    assert not gate.allow(path.replace(b'/56?', b'/137?'))
    assert P.goplus_fields({'code': 1, 'result': {other: {}}}, address) is None
    assert P.goplus_fields({'code': 429, 'result': {address: {}}}, address) is None
    fields = P.goplus_fields({'code': 1, 'result': {address: {'holder_count': '50', 'is_proxy': '1'}}}, address)
    assert fields['holder_count'] == 50 and fields['is_proxy'] is True
    assert fields['is_honeypot'] is None and fields['sell_tax_fraction'] is None


def test_goplus_truncates_holder_lists_without_making_up_unknown_percentages():
    address = '0x' + '12'*20
    holders = [{'address': f'0x{i+1:040x}', 'percent': '0.2'} for i in range(25)]
    holders[1].update(percent='not measured')
    fields = P.goplus_fields({'code': 1, 'result': {address: {'holders': holders, 'is_honeypot': '0'}}}, address)
    assert len(fields['top_holders']) == 10
    assert fields['top_holders'][1]['share_fraction'] is None
    assert fields['is_honeypot'] is False


def test_goplus_coverage_and_unknown_values_are_explicit():
    address = '0x' + 'ab'*20
    alias = '0x' + 'AB'*20
    assert P.goplus_fields({'code': 1, 'result': {address: {}, alias: {}}}, address) is None
    assert P.goplus_fields({'code': 1, 'result': {address: {}}}, address)['state'] == 'unknown'
    assert P.goplus_fields({'code': 1, 'result': {address: {'holders': []}}}, address)['top_holders'] is None
    rows = [{'address': address, 'percent': '0.2'}, {'address': 'bad', 'percent': '0.1'},
            {'address': '0x' + 'c1'*20, 'percent': '1.1'}]
    fields = P.goplus_fields({'code': 1, 'result': {address: {'holders': rows, 'is_honeypot': '2'}}}, address)
    assert fields['is_honeypot'] is None and fields['top_holders'][1]['share_fraction'] is None
    assert fields['holders_dropped'] == 1 and fields['holders_truncated'] is False
    assert fields['top_holder_concentration'] is None
    assert P._evm('0x' + 'ab'*19) is None


@pytest.mark.parametrize('body', [b'{"code":4029,"message":"Please try again later"}', b'<html>no JSON</html>'])
def test_goplus_non_success_code_stops_only_its_own_store(tmp_path, monkeypatch, body):
    from test_public_quote_pace import Stream

    rules = N.gates(tmp_path)
    host = N.GOPLUS_HOST
    proxy = egress_proxy.Proxy('/unused', peer_uid=0, deny=frozenset(), ca=object(), read_gates=rules)
    assert rules[host].store.path != rules[N.RUGCHECK_HOST].store.path
    response = b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body
    monkeypatch.setattr(netguard, 'connect', lambda *_: Stream(response))
    address = '0x' + 'ab'*20
    stream = Stream(f'GET /api/v1/token_security/56?contract_addresses={address} HTTP/1.1\r\nHost: {host}\r\n\r\n'.encode())
    with pytest.raises(netguard.Denied, match='quote_provider_stop'):
        proxy._request(stream, host, netguard.Target(host, 443, False, '/', 2, ('198.51.100.15', 443)))
    assert rules[host].store.reserve() == 'quote_provider_stop'
    assert type(rules[N.RUGCHECK_HOST].store.reserve()) is float


@pytest.mark.parametrize('message', ['request limit reached', 'api call limit exceeded'])
def test_provider_quota_regex_detects_limit_message(message):
    body = ('{"code":4001,"message":"'+message+'"}').encode()
    response = b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body
    assert egress_proxy._quota_reply(response)


@pytest.mark.parametrize('bad', ['input', 'output', 'amount', 'zero_output', 'output_decimals'])
def test_openocean_exact_amount_and_echo(tmp_path, bad):
    from decimal import Decimal
    address, other = '0x' + '12'*20, '0x' + '34'*20
    stable, decimals = N.OPENOCEAN_CHAINS['bsc'][1:]
    raw = {'inToken': {'address': address, 'decimals': 2}, 'outToken': {'address': stable, 'decimals': decimals},
           'inAmount': '125', 'outAmount': str(3*10**decimals)}
    assert P.openocean_fields({'code': 200, 'data': raw}, address, stable, decimals, Decimal('1.25'))['expected_usdc'] == '3'
    if bad == 'input':
        raw['inToken']['address'] = other
    elif bad == 'output':
        raw['outToken']['address'] = other
    elif bad == 'amount':
        raw['inAmount'] = '126'
    elif bad == 'zero_output':
        raw['outAmount'] = '0'
    else:
        raw['outToken']['decimals'] = 6
    assert P.openocean_fields({'code': 200, 'data': raw}, address, stable, decimals, Decimal('1.25')) is None
    policy = N.gates(tmp_path)[N.OPENOCEAN_HOST]
    path = f'/v4/bsc/quote?inTokenAddress={address}&outTokenAddress={stable}&amount=1.25&gasPrice=3'.encode()
    assert policy.allow(path) and policy.store.pace_s == 3
    assert not policy.allow(path.replace(b'/quote?', b'/swap?'))
    assert not policy.allow(path.replace(stable.encode(), other.encode()))
    assert not policy.allow(path + b'&recipient=' + other.encode())
    assert not policy.allow(path.replace(b'amount=1.25', b'amount=0.00'))
    assert not policy.allow(path.replace(b'gasPrice=3', b'gasPrice=5'))


@pytest.mark.parametrize('precision,requested,raw_amount', [(2, '1.239', '123'), (0, '1.9', '1')])
def test_openocean_rejects_fractional_raw_input(precision, requested, raw_amount):
    from decimal import Decimal
    address = '0x' + '12'*20
    stable, decimals = N.OPENOCEAN_CHAINS['bsc'][1:]
    raw = {'inToken': {'address':address, 'decimals':precision}, 'outToken': {'address':stable, 'decimals':decimals},
           'inAmount': raw_amount, 'outAmount': '1'}
    assert P.openocean_fields({'code':200,'data':raw}, address, stable, decimals, Decimal(requested)) is None


def test_openocean_non_success_code_stops_the_provider(tmp_path, monkeypatch):
    from test_public_quote_pace import Stream

    host, address = N.OPENOCEAN_HOST, '0x' + '12'*20
    stable = N.OPENOCEAN_CHAINS['bsc'][1]
    rules = N.gates(tmp_path)
    p = egress_proxy.Proxy('/unused', peer_uid=0, deny=frozenset(), ca=object(), read_gates=rules)
    body = b'{"code":500,"message":"Wait and check again"}'
    response = b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body
    monkeypatch.setattr(netguard, 'connect', lambda *_: Stream(response))
    path = f'/v4/bsc/quote?inTokenAddress={address}&outTokenAddress={stable}&amount=1.25&gasPrice=3'
    client = Stream(f'GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n'.encode())
    with pytest.raises(netguard.Denied, match='quote_provider_stop'):
        p._request(client, host, netguard.Target(host, 443, False, '/', 2, ('198.51.100.15', 443)))
    assert rules[host].store.reserve() == 'quote_provider_stop'


def test_bound_provider_pace_stops_across_proxy_instances_and_rejects_writes(tmp_path, monkeypatch):
    from dataclasses import replace
    from test_public_quote_pace import Stream

    now = 100.
    bound = N.gates(tmp_path)[N.RUGCHECK_HOST]
    path = f'/v1/tokens/{MINT}/report'
    seen = []

    def dial(target, _deadline):
        seen.append(target.host)
        return Stream(b'HTTP/1.1 429 Too Many Requests\r\nRetry-After: 60\r\nContent-Length: 0\r\n\r\n')

    monkeypatch.setattr(netguard, 'connect', dial)

    def request(*, method='GET', target_path=path, headers='', host=N.RUGCHECK_HOST, bound_store=True):
        store = Q.Gate(bound.store.path, clock=lambda: now, pace_s=2, bounded=True)
        rules = {N.RUGCHECK_HOST: replace(bound, store=store)} if bound_store else {}
        proxy = egress_proxy.Proxy('/unused', peer_uid=0, deny=frozenset(), ca=object(), read_gates=rules)
        stream = Stream(f'{method} {target_path} HTTP/1.1\r\nHost: {host}\r\n{headers}\r\n'.encode())
        proxy._request(stream, host, netguard.Target(host, 443, False, '/', 2, ('198.51.100.15', 443)))
        return b''.join(stream.sent)

    for args in (dict(method='POST'), dict(target_path='/v1/swap'), dict(headers='Authorization: foo\r\n'),
                 dict(headers='Cookie: a=b\r\n')):
        with pytest.raises(netguard.Denied, match='denied_read_only_host'):
            request(**args)
    assert b'429' in request()
    now = 159.9
    with pytest.raises(netguard.Denied, match='quote_provider_stop'):
        request()
    assert b'429' in request(host='unbound.example')
    assert b'429' in request(bound_store=False)
    assert seen == [N.RUGCHECK_HOST, 'unbound.example', N.RUGCHECK_HOST]


def test_typed_provider_quota_stops_before_the_reply_is_relayed(tmp_path, monkeypatch):
    from test_public_quote_pace import Stream

    host = N.RUGCHECK_HOST
    rules = N.gates(tmp_path)
    proxy = egress_proxy.Proxy('/unused', peer_uid=0, deny=frozenset(), ca=object(), read_gates=rules)
    body = b'{"code":429,"message":"rate limit exceeded"}'
    head = b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(body)).encode() + b'\r\nRetry-After: 1\r\n\r\n'
    monkeypatch.setattr(netguard, 'connect', lambda *_: Stream(head + body))
    stream = Stream(f'GET /v1/tokens/{MINT}/report HTTP/1.1\r\nHost: {host}\r\n\r\n'.encode())
    with pytest.raises(netguard.Denied, match='quote_provider_stop'):
        proxy._request(stream, host, netguard.Target(host, 443, False, '/', 2, ('198.51.100.15', 443)))
    assert not stream.sent
    assert N.gates(tmp_path)[host].store.reserve() == 'quote_provider_stop'


def test_bound_proxy_sends_identity_encoding_and_rejects_body_over_limit(tmp_path, monkeypatch):
    from test_public_quote_pace import Stream

    host = N.RUGCHECK_HOST
    proxy = egress_proxy.Proxy('/unused', peer_uid=0, deny=frozenset(), ca=object(), read_gates=N.gates(tmp_path))
    response = b'HTTP/1.1 200 OK\r\nContent-Length: 131073\r\n\r\n' + b'x'*131073
    upstream = Stream(response)
    monkeypatch.setattr(netguard, 'connect', lambda *_: upstream)
    stream = Stream(f'GET /v1/tokens/{MINT}/report HTTP/1.1\r\nHost: {host}\r\nAccept-Encoding: gzip\r\n\r\n'.encode())
    with pytest.raises(netguard.Denied, match='response_too_large'):
        proxy._request(stream, host, netguard.Target(host, 443, False, '/', 2, ('198.51.100.15', 443)))
    request = b''.join(upstream.sent)
    assert request.count(b'accept-encoding:') == 1 and b'accept-encoding: identity\r\n' in request
    assert not stream.sent


def test_successful_jupiter_reads_settle_and_release_on_normal_pace(tmp_path, monkeypatch):
    from test_public_quote_pace import Stream, quote_request

    now = 100.
    gate = Q.Gate(tmp_path/'jupiter.db', clock=lambda: now)
    monkeypatch.setattr(netguard, 'connect', lambda *_: Stream(b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n'))
    quote_request(gate)
    now += 2
    quote_request(gate)


@pytest.mark.parametrize('target', ['https://x.com/user/status/1', 'https://127.0.0.1/', 'https://example.com/?token=a',
                                    'https://user@example.com/', 'https://example.com/%2fsecret', 'https://example.com/../other',
                                    'https://example.com:444/', 'https://reader.jina.ai/', 'https://nitter.net/', 'https://xcancel.com/',
                                    'https://example.com/share/private', 'https://example.com/invite/private',
                                    'https://example.com/s/private','https://archive.ph/example',
                                    'https://webcache.googleusercontent.com/example',
                                    'https://example.com/public/1f233b5d77ab331905f8c131576ae116',
                                    'https://example.com/f/Ab1C3dE6f7G8H9iJ0klmNOPqRsTuVWxYz012_3-a',
                                    'https://example.com/address/0x'+'a'*64,
                                    'https://example.com/address/0X'+'A'*64,
                                    'https://example.com/file/'+'a'*32+'.pdf',
                                    'https://example.com/f/eyJhbGciOiJIUzI1NiJ9.eyJpc3MiOiJkb2NzIn0.aNa2q7H4sDb2nM4X',
                                    'https://example.com/f/'+'lk0x75gt9wnmn2tgv4j2nf3gf'+('w'*18),
                                    'https://example.com/f/a1B2C3d4E5f6Y7z8.pdf',
                                    'https://example.com/document/'+'a'*64])
def test_reader_proxy_rejects_unsafe_embedded_urls(tmp_path, target):
    bound = N.gates(tmp_path)[N.JINA_HOST]
    assert not bound.allow(('/' + target).encode())


def test_reader_allows_a_public_document_slug_with_year():
    for path in ('annual-project-delivery-documentation-2026','Project-Documentation-2026.pdf'):
        url='https://docs.example/'+path
        assert N.reader_url(url)==url


@pytest.mark.parametrize('path', ['/token/'+MINT, '/address/0x'+'ab'*20, '/tx/0x'+'a'*64, '/tx/'+'a'*64])
def test_reader_keeps_strict_public_address_and_explicit_tx_path(path):
    url='https://explorer.example'+path
    assert N.reader_url(url)==url


def test_reader_permit_is_path_bound_expiring_and_consumed_once(tmp_path):
    now = 100.
    gate = Q.Gate(tmp_path/'reader.db', clock=lambda: now, bounded=True)
    allowed = b'/https://example.com/page'
    permit = gate.issue_reader(allowed)
    assert permit is not None
    assert not gate.consume_reader(b'/https://other.example/page', permit)
    assert gate.consume_reader(allowed, permit)
    assert not gate.consume_reader(allowed, permit)
    next_permit = gate.issue_reader(allowed)
    now += 30
    assert not gate.consume_reader(allowed, next_permit)


def test_reader_proxy_cannot_reach_a_directly_denied_origin(tmp_path, monkeypatch):
    from test_public_quote_pace import Stream

    host = N.JINA_HOST
    denied = 'funded.example'
    bound = N.gates(tmp_path)[host]
    assert bound.store.pace_s == 4
    proxy = egress_proxy.Proxy('/unused', peer_uid=0, deny={denied}, ca=object(), read_gates={host: bound})
    monkeypatch.setattr(netguard, 'connect', lambda *_: pytest.fail('denied target reached the renderer'))
    path = f'/https://{denied}/news'
    permit = bound.store.issue_reader(path.encode()).decode()
    stream = Stream(f'GET {path} HTTP/1.1\r\nHost: {host}\r\nX-Office-Reader: {permit}\r\n\r\n'.encode())
    with pytest.raises(netguard.Denied, match='denied_funded_lane'):
        proxy._request(stream, host, netguard.Target(host, 443, False, '/', 2, ('198.51.100.15', 443)))


@pytest.mark.parametrize('origin,reason', [('internal.example', 'address_denied'), ('api.jup.ag','denied_funded_lane'),
                                            ('api.gopluslabs.io','denied_funded_lane'), ('search.brave.com','denied_funded_lane')])
def test_reader_rechecks_origin_access_after_permit_before_egress(tmp_path, monkeypatch, origin, reason):
    from test_public_quote_pace import Stream
    host = N.JINA_HOST
    rules = N.gates(tmp_path)
    proxy = egress_proxy.Proxy('/unused', peer_uid=0, deny=frozenset(), ca=object(), read_gates=rules)
    path = f'/https://{origin}/page'

    def resolve(url):
        assert url == f'https://{origin}/page'
        raise netguard.Denied('address_denied')

    monkeypatch.setattr(netguard, 'resolve', resolve)
    monkeypatch.setattr(netguard, 'connect', lambda *_: pytest.fail('unsafe destination reached provider'))
    template = f'GET {path} HTTP/1.1\r\nHost: {host}\r\n'
    target = netguard.Target(host, 443, False, '/', 2, ('198.51.100.15', 443))
    with pytest.raises(netguard.Denied, match='reader_permit_required'):
        proxy._request(Stream((template+'\r\n').encode()), host, target)
    permit = rules[host].store.issue_reader(path.encode()).decode()
    with pytest.raises(netguard.Denied, match=reason):
        proxy._request(Stream((template+f'X-Office-Reader: {permit}\r\n\r\n').encode()), host, target)


@pytest.mark.parametrize('relayed', [True, False])
def test_reader_origin_quota_does_not_stop_jina_and_permit_never_leaves_proxy(tmp_path, monkeypatch, relayed):
    from test_public_quote_pace import Stream

    host = N.JINA_HOST
    rules = N.gates(tmp_path)
    bound = rules[host]
    bound.store.clock = lambda: clock
    clock = 100.
    proxy = egress_proxy.Proxy('/unused', peer_uid=0, deny=frozenset(), ca=object(), read_gates=rules)
    target = netguard.Target(host, 443, False, '/', 2, ('198.51.100.15', 443))
    monkeypatch.setattr(netguard, 'resolve', lambda _: target)
    body = b'{"code":429,"message":"rate limit","data":{"httpStatus":429}}' if relayed else b'{"code":429}'
    reply = b'HTTP/1.1 429 Too Many Requests\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body
    upstream = Stream(reply)
    monkeypatch.setattr(netguard, 'connect', lambda *_: upstream)
    path = b'/https://example.com/page'
    permit = bound.store.issue_reader(path)
    request = b'GET '+path+b' HTTP/1.1\r\nHost: r.jina.ai\r\nX-Office-Reader: '+permit+b'\r\n\r\n'
    with pytest.raises(netguard.Denied, match='reader_origin_rate_limited' if relayed else 'quote_provider_stop'):
        proxy._request(Stream(request), host, target)
    assert b'office-reader' not in b''.join(upstream.sent).lower() and permit not in b''.join(upstream.sent)
    clock += 4
    assert bound.store.reserve() == (104. if relayed else 'quote_provider_stop')
