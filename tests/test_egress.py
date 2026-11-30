from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import socket
import ssl
import threading
import time

import pytest

from sniper_office import egress_proxy as E,netguard

DENY=Path(__file__).resolve().parents[1]/'config/egress_denylist.example.json'

@contextmanager
def _proxy(tmp_path,**kw):
    p=E.Proxy(str(tmp_path/'p.sock'),peer_uid=kw.pop('peer_uid',os.getuid()),deny=kw.pop('deny',frozenset({'jup.ag'})),allow=kw.pop('allow',frozenset({'test','com','org','127.0.0.1','169.254.169.254','10.0.0.1','::1','jup.ag'})) if 'ca' not in kw else None,log=str(tmp_path/'log'),**kw)
    p.start()
    try:yield p
    finally:p.stop()


def _connect(p,host):
    c=socket.socket(socket.AF_UNIX);c.settimeout(5);c.connect(p.path)
    c.sendall(b'CONNECT %s:443 HTTP/1.1\r\nHost: x\r\n\r\n'%host.encode())
    return c,c.recv(4096).decode()


@pytest.mark.parametrize('host,why',[('api.jup.ag','denied_funded_lane'),('JUP.AG','denied_funded_lane'),('lite-api.jup.ag.','denied_funded_lane'),
                                     ('127.0.0.1','address_denied'),('169.254.169.254','address_denied'),('10.0.0.1','address_denied'),('[::1]','address_denied')])
def test_refused(tmp_path,host,why):
    with _proxy(tmp_path) as p:
        c,reply=_connect(p,host);c.close()
        assert '403' in reply and why in reply


def test_suffix_is_not_substring():
    assert not E.on_list('notjup.ag',{'jup.ag'}) and E.on_list('a.jup.ag',{'jup.ag'})


@pytest.mark.parametrize('head',[b'GET http://a/ HTTP/1.1',b'CONNECT a.com:80 HTTP/1.1',b'CONNECT a.com:22 HTTP/1.1',b'CONNECT :443 HTTP/1.1'])
def test_only_connect_443(head):
    with pytest.raises(netguard.Denied):E.parse_connect(head+b'\r\n\r\n')


@pytest.mark.parametrize('authority',[
    'jup.ag/path:443','jup.ag?query:443','jup.ag#fragment:443',
    'user@jup.ag:443','jup.ag\\path:443','[jup.ag]:443',
    'jup.ag\t:443','jup.ag%2e:443',
])
def test_connect_rejects_non_authority_before_denylist(authority):
    with pytest.raises(netguard.Denied,match='request_denied'):
        E.parse_connect(('CONNECT '+authority+' HTTP/1.1\r\n\r\n').encode())


def test_equivalent_host_spellings_share_rate_budget(tmp_path):
    p=E.Proxy('x',peer_uid=os.getuid(),deny=frozenset(),allow=frozenset({'example.com'}),rate_per_min=1,clock=lambda:100.)
    assert p.decide('example.com') is None
    assert p.decide('EXAMPLE.COM.')=='denied_rate'


def test_wrong_peer_refused_before_any_read(tmp_path):
    with _proxy(tmp_path,peer_uid=os.getuid()+1) as p:
        try:reply=_connect(p,'example.com')[1]
        except ConnectionError:reply=''   # closed with our request unread: a reset is the same refusal
        assert reply==''


def test_rate_cap_and_harness_allowlist(tmp_path):
    p=E.Proxy('x',peer_uid=0,deny=frozenset(),allow=frozenset({'com'}),rate_per_min=2,clock=lambda:100.)
    assert [p.decide('a.com') for _ in range(3)]==[None,None,'denied_rate']
    assert p.decide('b.com') is None
    m=E.Proxy('x',peer_uid=0,deny=frozenset(),allow=frozenset({'anthropic.com'}))
    assert m.decide('api.anthropic.com') is None and m.decide('evil.com')=='denied_not_allowed'


def test_tunnel_pins_the_resolved_address_and_logs_host_only(tmp_path,monkeypatch):
    srv=socket.socket();srv.bind(('127.0.0.1',0));srv.listen(1)
    def echo():
        s,_=srv.accept();s.sendall(s.recv(100));s.close()
    threading.Thread(target=echo,daemon=True).start()
    target=netguard.Target('x.test',443,True,'/',socket.AF_INET,srv.getsockname())
    calls=[]
    monkeypatch.setattr(netguard,'resolve',lambda url:(calls.append(url),target)[1])
    with _proxy(tmp_path) as p:
        c,reply=_connect(p,'x.test')
        assert '200' in reply
        c.sendall(_hello('x.test'));assert c.recv(4096)[:1]==b'\x16';c.close()
    for _ in range(50):
        if (tmp_path/'log').exists() and (tmp_path/'log').read_text().endswith('\n'):break   # the file exists before its line lands
        time.sleep(.05)
    log=(tmp_path/'log').read_text()
    assert len(calls)==1 and json.loads(log)['host']=='x.test'


def test_long_model_tunnel_uses_its_idle_limit_in_both_directions(tmp_path, monkeypatch):
    origin, peer = socket.socketpair()
    target = netguard.Target('x.test', 443, True, '/', socket.AF_INET, ('127.0.0.1', 443))
    monkeypatch.setattr(netguard, 'resolve', lambda url: target)
    monkeypatch.setattr(netguard, 'connect', lambda *_: origin)
    timeouts = []

    def pump(proxy, client, upstream):
        client.recv(4096)
        timeouts.append((client.gettimeout(), upstream.gettimeout()))
        return 0, 0

    monkeypatch.setattr(E.Proxy, '_pump', pump)
    with closing(origin), closing(peer), _proxy(tmp_path, tunnel_idle_s=915) as proxy:
        client, response = _connect(proxy, 'x.test')
        with closing(client):
            assert '200' in response
            client.sendall(_hello('x.test'))
            assert client.recv(1) == b''
    assert timeouts == [(915, 915)]


def _ca(tmp_path):return E.load_or_create_ca(str(tmp_path/'ca'),'t')


def _fake_upstream(monkeypatch,reply):
    """A plain local server stands in for the origin; only netguard.resolve and connect are replaced."""
    srv=socket.socket();srv.bind(('127.0.0.1',0));srv.listen(4)
    seen=[]
    def serve():
        s,_=srv.accept();data=b''
        s.settimeout(1)
        try:
            while True:
                part=s.recv(4096)
                if not part:break
                data+=part
                if b'\r\n\r\n' in data:break
        except OSError:pass
        seen.append(data);s.sendall(reply);s.close()
    threading.Thread(target=serve,daemon=True).start()
    target=netguard.Target('site.test',443,True,'/',socket.AF_INET,srv.getsockname())
    monkeypatch.setattr(netguard,'resolve',lambda url:target)
    monkeypatch.setattr(netguard,'connect',lambda t,d:socket.create_connection(srv.getsockname()))
    return seen


def _tls(p,tmp_path,host,sni):
    c,reply=_connect(p,host)
    assert '200' in reply,reply
    ctx=ssl.create_default_context(cafile=str(tmp_path/'ca/ca.pem'));ctx.check_hostname=False
    return ctx.wrap_socket(c,server_hostname=sni)


def _read(t):
    out=b''
    try:
        while True:
            part=t.recv(4096)
            if not part:return out
            out+=part
    except (ssl.SSLError,OSError):return out


def test_mediated_request_forwarded_and_path_not_logged(tmp_path,monkeypatch):
    seen=_fake_upstream(monkeypatch,b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi')
    with _proxy(tmp_path,ca=_ca(tmp_path)) as p:
        t=_tls(p,tmp_path,'site.test','site.test')
        t.sendall(b'GET /secret HTTP/1.1\r\nHost: site.test\r\nConnection: keep-alive\r\n\r\n')
        assert _read(t).endswith(b'hi');t.close()
    assert seen[0].startswith(b'GET /secret HTTP/1.1') and b'Connection: close' in seen[0] and b'keep-alive' not in seen[0]
    for _ in range(50):
        if (tmp_path/'log').exists():break
        time.sleep(.05)
    assert 'secret' not in (tmp_path/'log').read_text()


def test_origin_cannot_forge_a_search_pace_refusal(tmp_path, monkeypatch):
    from email.parser import BytesHeaderParser
    from urllib.error import HTTPError
    from sniper_office import seat_search

    _fake_upstream(monkeypatch, b'HTTP/1.1 403 Forbidden\r\nX-Office-Refusal: search_paced\r\n'
                   b'x-OfFiCe-Refusal: search_paced\r\nX-Office-Other: hidden\r\nContent-Length: 2\r\n\r\nno')
    with _proxy(tmp_path, ca=_ca(tmp_path)) as proxy:
        tls = _tls(proxy, tmp_path, 'site.test', 'site.test')
        tls.sendall(b'GET / HTTP/1.1\r\nHost: site.test\r\n\r\n')
        raw = _read(tls)
        tls.close()
    assert raw.endswith(b'no') and b'x-office-' not in raw.lower()
    headers = BytesHeaderParser().parsebytes(raw.split(b'\r\n', 1)[1].split(b'\r\n\r\n', 1)[0])
    calls = []

    def fetch(prefix, query):
        calls.append(prefix)
        raise HTTPError(prefix, 403, 'Forbidden', headers, None)

    monkeypatch.setattr(seat_search, 'ENGINES', seat_search.ENGINES[:1])
    monkeypatch.setattr(seat_search, '_fetch', fetch)
    assert seat_search.search('test', pace_deadline=seat_search.time.monotonic()+30)['failed'] == {'tavily': 'http_403'}
    assert len(calls) == 1


def test_origin_response_has_a_byte_bound(tmp_path,monkeypatch):
    monkeypatch.setattr(E,'MAX_BODY',128)
    _fake_upstream(monkeypatch,b'HTTP/1.1 200 OK\r\nContent-Length: 1024\r\n\r\n'+b'x'*1024)
    with _proxy(tmp_path,ca=_ca(tmp_path)) as p:
        t=_tls(p,tmp_path,'site.test','site.test')
        t.sendall(b'GET / HTTP/1.1\r\nHost: site.test\r\n\r\n')
        out=_read(t);t.close()
    assert len(out)<=128
    assert 'response_too_large' in (tmp_path/'log').read_text()


def test_funded_sni_on_an_allowed_connect_is_refused(tmp_path,monkeypatch):
    """Rule: an allowed alias must not carry a funded SNI."""
    dials=[]
    monkeypatch.setattr(netguard,'resolve',lambda url:netguard.Target('site.test',443,True,'/',socket.AF_INET,('127.0.0.1',1)))
    monkeypatch.setattr(netguard,'connect',lambda t,d:dials.append(t))
    with _proxy(tmp_path,ca=_ca(tmp_path)) as p:
        c,reply=_connect(p,'site.test');assert '200' in reply
        ctx=ssl.create_default_context(cafile=str(tmp_path/'ca/ca.pem'));ctx.check_hostname=False
        try:
            t=ctx.wrap_socket(c,server_hostname='api.jup.ag')
            t.sendall(b'GET / HTTP/1.1\r\nHost: site.test\r\n\r\n');_read(t)
        except (ssl.SSLError,OSError):pass
    assert not dials


@pytest.mark.parametrize('request_bytes',[
    b'GET / HTTP/1.1\r\nHost: api.jup.ag\r\n\r\n',
    b'GET / HTTP/1.1\r\nHost: site.test\r\nHost: api.jup.ag\r\n\r\n',
    b'GET http://api.jup.ag/ HTTP/1.1\r\nHost: site.test\r\n\r\n',
    b'POST / HTTP/1.1\r\nHost: site.test\r\nTransfer-Encoding: chunked\r\n\r\n',
    b'GET / HTTP/1.1\r\nHost: site.test\r\nUpgrade: websocket\r\n\r\n',
    b'POST / HTTP/1.1\r\nHost: site.test\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n',
    b'GET / HTTP/1.1\nHost: site.test\r\n\r\n',
    b'SSH-2.0-x\r\n\r\n',
    b'GET / HTTP/1.1\r\nHost: site.test\r\n\r\nGET / HTTP/1.1\r\nHost: api.jup.ag\r\n\r\n'])
def test_request_refused_before_any_dial(tmp_path,monkeypatch,request_bytes):
    target=netguard.Target('site.test',443,True,'/',socket.AF_INET,('127.0.0.1',1))
    monkeypatch.setattr(netguard,'resolve',lambda url:target)
    dials=[];monkeypatch.setattr(netguard,'connect',lambda t,d:dials.append(t))
    with _proxy(tmp_path,ca=_ca(tmp_path)) as p:
        t=_tls(p,tmp_path,'site.test','site.test')
        t.sendall(request_bytes);assert b'403' in _read(t);t.close()
    assert not dials


def test_ip_literal_refused_in_tool_mode(tmp_path):
    with _proxy(tmp_path,ca=_ca(tmp_path)) as p:
        c,reply=_connect(p,'8.8.8.8');c.close();assert 'denied_ip_literal' in reply


def test_each_request_counts_against_the_cap():
    p=E.Proxy('x',peer_uid=0,deny=frozenset(),ca=object(),rate_per_min=1,clock=lambda:1.)
    assert p.decide('a.test',count=False) is None and p.decide('a.test') is None and p.decide('a.test')=='denied_rate'


def test_ca_key_is_private_and_reloaded(tmp_path):
    first=_ca(tmp_path);second=_ca(tmp_path)
    assert (tmp_path/'ca/ca.key').stat().st_mode&0o077==0 and first[0].serial_number==second[0].serial_number


def _hello(sni):
    a,b=ssl.MemoryBIO(),ssl.MemoryBIO()
    obj=ssl.create_default_context().wrap_bio(a,b,server_hostname=sni)
    try:obj.do_handshake()
    except ssl.SSLWantReadError:pass
    return b.read()


def test_harness_sni_parser_on_a_real_client_hello():
    assert E.client_hello_sni(_hello('api.anthropic.com'))=='api.anthropic.com'
    assert E.client_hello_sni(b'\x16\x03\x01') is None and E.client_hello_sni(b'GET / HTTP/1.1\r\n\r\n') is None


def test_harness_refuses_wrong_sni(tmp_path,monkeypatch):
    seen=_fake_upstream(monkeypatch,b'x')
    with _proxy(tmp_path,allow=frozenset({'test'})) as p:
        c,reply=_connect(p,'site.test');assert '200' in reply
        c.sendall(_hello('api.jup.ag'));assert b'denied_sni_mismatch' in c.recv(4096);c.close()
    assert seen==[]


DOCS=frozenset({'docs.vendor.test'})


def _docs_proxy(tmp_path,monkeypatch,reply=b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi',deny=frozenset({'vendor.test','jup.ag'})):
    seen=_fake_upstream(monkeypatch,reply)
    return None,seen,_proxy(tmp_path,ca=_ca(tmp_path),deny=deny,read_only_hosts=DOCS)


def test_the_config_excepts_only_the_docs_host_and_keeps_the_parent_denied():
    assert E.load_read_only_hosts(DENY)==DOCS and 'vendor.test' in E.load_denylist(DENY)[0]


@pytest.mark.parametrize('bad',[['vendor.test'],['*.vendor.test'],['.vendor.test'],['Docs.vendor.test'],'docs.vendor.test'])
def test_a_wide_exception_refuses_to_load(tmp_path,bad):
    path=tmp_path/'d.json';path.write_text(json.dumps(dict(domains=[],read_only_host_exceptions=bad)))
    with pytest.raises(ValueError,match='read_only_hosts_invalid'):E.load_read_only_hosts(path)


@pytest.mark.parametrize('method',[b'GET',b'HEAD'])
def test_docs_get_and_head_pass(tmp_path,monkeypatch,method):
    _,seen,proxy=_docs_proxy(tmp_path,monkeypatch)
    with proxy as p:
        t=_tls(p,tmp_path,'docs.vendor.test','docs.vendor.test')
        t.sendall(method+b' /guide HTTP/1.1\r\nHost: docs.vendor.test\r\n\r\n')
        assert b'200 OK' in _read(t);t.close()
    assert seen[0].startswith(method+b' /guide')
    assert json.loads((tmp_path/'log').read_text())['outcome'] == 'ok'


def test_docs_request_forwards_only_plain_read_headers(tmp_path,monkeypatch):
    """A credential can ride in any header, so the read-only exception forwards a fixed list and drops the rest."""
    _,seen,proxy=_docs_proxy(tmp_path,monkeypatch)
    with proxy as p:
        t=_tls(p,tmp_path,'docs.vendor.test','docs.vendor.test')
        t.sendall(b'GET /guide?page=2 HTTP/1.1\r\nHost: docs.vendor.test\r\nAccept: text/html\r\nX-Api-Key: k-123\r\nProxy-Authorization: Basic abc\r\nX-Session-Token: s-456\r\nReferer: https://elsewhere.test/secret\r\nUser-Agent: seat\r\n\r\n')
        assert b'200 OK' in _read(t);t.close()
    sent=seen[0].lower()
    assert sent.startswith(b'get /guide?page=2') and b'accept: text/html' in sent and b'user-agent: seat' in sent and b'host: docs.vendor.test' in sent
    for leaked in (b'x-api-key',b'k-123',b'proxy-authorization',b'x-session-token',b's-456',b'referer',b'elsewhere'):
        assert leaked not in sent


@pytest.mark.parametrize('request_bytes',[
    b'POST /x HTTP/1.1\r\nHost: docs.vendor.test\r\nContent-Length: 0\r\n\r\n',
    b'PUT /x HTTP/1.1\r\nHost: docs.vendor.test\r\n\r\n',
    b'GET /x HTTP/1.1\r\nHost: docs.vendor.test\r\nContent-Length: 1\r\n\r\nx',
    b'GET /x HTTP/1.1\r\nHost: docs.vendor.test\r\nAuthorization: Bearer k\r\n\r\n',
    b'GET /x HTTP/1.1\r\nHost: docs.vendor.test\r\nCookie: a=b\r\n\r\n'])
def test_docs_writes_and_credentials_never_dial(tmp_path,monkeypatch,request_bytes):
    target=netguard.Target('docs.vendor.test',443,True,'/',socket.AF_INET,('127.0.0.1',1))
    monkeypatch.setattr(netguard,'resolve',lambda url:target)
    dials=[];monkeypatch.setattr(netguard,'connect',lambda t,d:dials.append(t))
    with _proxy(tmp_path,ca=_ca(tmp_path),deny=frozenset({'vendor.test'}),read_only_hosts=DOCS) as p:
        t=_tls(p,tmp_path,'docs.vendor.test','docs.vendor.test')
        t.sendall(request_bytes);assert b'403' in _read(t);t.close()
    assert not dials


@pytest.mark.parametrize('host',['vendor.test','api.vendor.test','a.docs.vendor.test','docs.vendor.test.evil.vendor.test','frontend-api.vendor.test','billing.example','api.billing.example','pay.api.billing.example'])
def test_every_other_host_stays_denied(tmp_path,host):
    with _proxy(tmp_path,ca=_ca(tmp_path),deny=E.load_denylist(DENY)[0],read_only_hosts=E.load_read_only_hosts(DENY)) as p:
        assert p.decide(host)=='denied_funded_lane'   # a redirect is a new CONNECT, so it lands here too


def test_a_funded_docs_host_and_the_harness_proxy_get_no_exception(tmp_path):
    with _proxy(tmp_path,ca=_ca(tmp_path),deny=frozenset({'vendor.test','docs.vendor.test'}),read_only_hosts=DOCS) as p:
        assert p.decide('docs.vendor.test')=='denied_funded_lane'
    with _proxy(tmp_path,deny=frozenset({'vendor.test'}),allow=frozenset({'docs.vendor.test'}),read_only_hosts=DOCS) as m:
        assert m.decide('docs.vendor.test')=='denied_funded_lane'


def test_tool_denylist_loads_both_exception_types_with_one_policy(tmp_path):
    path = tmp_path/'policy.json'
    path.write_text(json.dumps(dict(domains=['jup.ag'], read_only_host_exceptions=['docs.vendor.test'],
                                    read_only_domains=['jup.ag', 'fomo.family'])))
    deny, version, hosts, domains = E.load_tool_denylist(path)
    assert (deny, version) == E.load_denylist(path)
    assert hosts == DOCS and domains == {'jup.ag', 'fomo.family'}
    assert E.load_tool_denylist(DENY)[3] == frozenset()


@pytest.mark.parametrize('bad', [
    'jup.ag', None, [123], ['Jup.ag'], ['*.jup.ag'], ['jup.*'], ['.jup.ag'], ['jup.ag.'], ['jup..ag'],
    ['vendor'], ['jup.ag:443'], [' jup.ag'], ['api_jup.ag'], ['-jup.ag'], ['a'*64+'.ag'],
    ['127.0.0.1'], ['127.1'], ['0x7f.0x1'], ['::1'], ['[::1]'], ['ab.c\n'],
])
def test_invalid_read_only_domains_refuse_to_load(tmp_path, bad):
    path = tmp_path/'policy.json'
    path.write_text(json.dumps(dict(domains=[], read_only_domains=bad)))
    with pytest.raises(ValueError, match='read_only_domains_invalid'):
        E.load_tool_denylist(path)


@pytest.mark.parametrize('host, method', [('jup.ag', b'GET'), ('www.jup.ag', b'GET'), ('api.jup.ag', b'HEAD')])
def test_read_only_domain_get_and_head_reach_origin_with_plain_headers(tmp_path, monkeypatch, host, method):
    seen = _fake_upstream(monkeypatch, b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n')
    with _proxy(tmp_path, ca=_ca(tmp_path), deny=frozenset({'jup.ag'}), read_only_domains=frozenset({'jup.ag'}),
                quote_gate=E.Q.Gate(tmp_path/'pace.db')) as p:
        t = _tls(p, tmp_path, host, host)
        t.sendall(method + b' /guide HTTP/1.1\r\nHost: ' + host.encode() +
                  b'\r\nAccept: text/html\r\nX-Api-Key: discarded\r\n\r\n')
        assert b'200 OK' in _read(t)
        t.close()
    assert len(seen) == 1 and seen[0].startswith(method+b' /guide')
    assert b'accept: text/html' in seen[0] and b'discarded' not in seen[0]
    assert json.loads((tmp_path/'log').read_text())['outcome'] == 'read_only_ok'


@pytest.mark.parametrize('method, trailer', [
    (b'POST', b'\r\n'), (b'GET', b'Content-Length: 1\r\n\r\n'), (b'GET', b'\r\nx'),
    (b'GET', b'Authorization: Bearer value\r\n\r\n'), (b'HEAD', b'Cookie: a=b\r\n\r\n'),
])
def test_read_only_domain_rejects_writes_and_credentials_before_origin_dial(tmp_path, monkeypatch, method, trailer):
    seen = _fake_upstream(monkeypatch, b'')
    with _proxy(tmp_path, ca=_ca(tmp_path), deny=frozenset(), read_only_domains=frozenset({'jup.ag'})) as p:
        t = _tls(p, tmp_path, 'www.jup.ag', 'www.jup.ag')
        t.sendall(method+b' /guide HTTP/1.1\r\nHost: www.jup.ag\r\n'+trailer)
        assert b'403' in _read(t)
        t.close()
    assert not seen
    assert json.loads((tmp_path/'log').read_text())['outcome'] == 'denied_read_only_host'


def test_read_only_domain_never_clears_static_descendant_or_live_denials(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sniper_office import seat_main

    def no_dns(*_):
        pytest.fail('hard denial reached DNS')

    monkeypatch.setattr(netguard, 'resolve', no_dns)
    with _proxy(tmp_path, ca=_ca(tmp_path), deny=frozenset({'jup.ag', 'private.jup.ag', 'Static.JUP.AG.'}),
                read_only_domains=frozenset({'jup.ag'}), live_deny=frozenset({'live.ag', 'Live.JUP.AG.'})) as p:
        assert p.decide('jup.ag', count=False) is None
        assert p.decide('myjup.ag', count=False) is None
        assert not p._read_only('myjup.ag')
        for host in ('private.jup.ag', 'a.private.jup.ag', 'static.jup.ag', 'live.jup.ag', 'sub.live.jup.ag', 'live.ag'):
            client, reply = _connect(p, host)
            client.close()
            assert 'denied_funded_lane' in reply
        source = SimpleNamespace(deny_host_sources=[lambda: {'JUP.AG.'}])
        seat_main.DenyRefresher(source, [p]).refresh()
        client, reply = _connect(p, 'www.jup.ag')
        client.close()
        assert 'denied_funded_lane' in reply


def test_read_only_domain_blocks_tunnel_even_if_the_allowlist_permits_it(tmp_path, monkeypatch):
    def no_dns(*_):
        pytest.fail('tunnel reached DNS for a read-only domain')

    monkeypatch.setattr(netguard, 'resolve', no_dns)
    with _proxy(tmp_path, deny=frozenset(), allow=frozenset({'jup.ag'}), read_only_domains=frozenset({'jup.ag'})) as p:
        for name in ('jup.ag', 'www.jup.ag'):
            client, reply = _connect(p, name)
            client.close()
            assert 'denied_funded_lane' in reply


def test_funded_refresh_rechecks_a_read_only_request_after_tls_connect(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sniper_office import seat_main

    host = 'live.jup.ag'
    target = netguard.Target(host, 443, True, '/', socket.AF_INET, ('127.0.0.1', 443))
    monkeypatch.setattr(netguard, 'resolve', lambda _: target)
    dials = []
    monkeypatch.setattr(netguard, 'connect', lambda *args: dials.append(args))
    source = SimpleNamespace(deny_host_sources=[lambda: {host}])
    with _proxy(tmp_path, ca=_ca(tmp_path), deny=frozenset({'jup.ag'}), read_only_domains=frozenset({'jup.ag'})) as p:
        t = _tls(p, tmp_path, host, host)
        seat_main.DenyRefresher(source, [p]).refresh()
        t.sendall(b'GET /guide HTTP/1.1\r\nHost: live.jup.ag\r\n\r\n')
        assert b'denied_funded_lane' in _read(t)
        t.close()
    assert not dials
