import pytest

from sniper_office import egress_proxy, netguard, public_quote_pace as Q
from sniper_office.desk import invest_providers as P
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
