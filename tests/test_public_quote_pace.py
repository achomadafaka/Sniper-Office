import subprocess
import sys
from types import SimpleNamespace
import socket

import pytest

from sniper_office import egress_proxy as E, netguard, public_quote_pace as Q


def test_independent_processes_share_one_private_budget(tmp_path):
    path = tmp_path/'shared.db'
    script = ('import sys; from sniper_office.public_quote_pace import Gate; '
              'g=Gate(sys.argv[1], clock=lambda:float(sys.argv[2])); '
              'slot=g.reserve(); print(slot); '
              'g.settle(slot, 200, []) if type(slot) is float else None')

    def call(at):
        return subprocess.check_output([sys.executable, '-c', script, str(path), str(at)], text=True).strip()

    assert call(100) == '100.0'
    assert call(101.9) == 'quote_paced'
    assert call(102) == '102.0'
    assert path.stat().st_mode & 0o777 == 0o600


class Stream:
    def __init__(self, source):
        self.source, self.sent = source, []

    def recv(self, _):
        data, self.source = self.source, b''
        return data

    def sendall(self, data):
        self.sent.append(data)

    def settimeout(self, _):
        pass

    def close(self):
        pass


def test_a_429_from_either_hostname_stops_both_and_leaves_other_hosts_alone(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.)
    dials = []

    def connect(target, deadline):
        dials.append(target.host)
        status = b'429 Too Many Requests\r\nRetry-After: 90' if target.host == 'lite-api.jup.ag' else b'200 OK'
        return Stream(b'HTTP/1.1 ' + status + b'\r\nContent-Length: 0\r\n\r\n')

    monkeypatch.setattr(netguard, 'connect', connect)

    def call(host, gate):
        proxy = E.Proxy('socket', peer_uid=0, deny=frozenset(), ca=object(), quote_gate=gate)
        req = Stream(f'GET /endpoint HTTP/1.1\r\nHost: {host}\r\n\r\n'.encode())
        proxy._request(req, host, netguard.Target(host, 443, True, '/', socket.AF_INET, ('127.0.0.1', 1)))
        return b''.join(req.sent)

    path = tmp_path/'pace.db'
    gates = [Q.Gate(path, clock=lambda: clock.now) for _ in range(2)]
    assert b'429' in call('lite-api.jup.ag', gates[0])
    clock.now = 189.
    with pytest.raises(netguard.Denied, match='quote_provider_stop'):
        call('api.jup.ag', gates[1])
    assert b'200' in call('other.example', gates[1])
    clock.now = 190.
    assert b'200' in call('api.jup.ag', gates[1])
    assert dials == ['lite-api.jup.ag', 'other.example', 'api.jup.ag']


def test_unreadable_store_refuses_before_connect_and_retry_after_has_minimum(tmp_path, monkeypatch):
    path = tmp_path/'pace.db'
    path.symlink_to(tmp_path/'elsewhere.db')
    monkeypatch.setattr(netguard, 'connect', lambda *a: pytest.fail('unpaced proxy request'))
    proxy = E.Proxy('socket', peer_uid=0, deny=frozenset(), ca=object(), quote_gate=Q.Gate(path))
    client = Stream(b'GET / HTTP/1.1\r\nHost: api.jup.ag\r\n\r\n')
    with pytest.raises(netguard.Denied, match='quote_pace_unavailable'):
        proxy._request(client, 'api.jup.ag', SimpleNamespace(host='api.jup.ag', tls=True))
    assert Q.retry_delay([], 0.) == 60
    assert Q.retry_delay([b'retry-after: 2'], 0.) == 60
    assert Q.retry_delay([b'RETRY-AFTER: Thu, 01 Jan 1970 00:03:00 GMT'], 10.) == 170
