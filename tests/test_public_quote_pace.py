import os
import socket
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from sniper_office import egress_proxy as E, netguard, public_quote_pace as Q, seat_main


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

    def send(self, data):
        self.sendall(data)
        return len(data)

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
    assert Q.retry_delay([b'RETRY-AFTER: Thu, 01 Jan 2099 00:00:00 -0000'], 10.) == 60


@pytest.mark.parametrize('header', [b'9999999999', b'9'*5000, b'Thu, 01 Jan 2099 00:00:00 GMT'],
                         ids=['large_seconds', 'oversized_integer', 'far_future_date'])
def test_oversized_retry_after_cannot_wedge_the_gate(tmp_path, caplog, header):
    clock = SimpleNamespace(now=100.)
    gate = Q.Gate(tmp_path/'pace.db', clock=lambda: clock.now)
    slot = gate.reserve()
    assert gate.settle(slot, 429, [b'Retry-After: ' + header])
    assert 'quote_retry_after_clamped' in caplog.text
    clock.now += 86399
    assert gate.reserve() == 'quote_provider_stop'
    clock.now += 1
    assert gate.reserve() == clock.now


def test_minimum_retry_after_is_logged_and_an_unsent_release_cannot_clear_a_stop(tmp_path, caplog):
    clock = SimpleNamespace(now=100.)
    gate = Q.Gate(tmp_path/'pace.db', clock=lambda: clock.now)
    slot = gate.reserve()
    assert gate.settle(slot, 429, [b'Retry-After: 5'])
    assert 'quote_retry_after_clamped stop_s=60' in caplog.text
    assert not gate.release_unsent(slot)
    clock.now = 159.9
    assert gate.reserve() == 'quote_provider_stop'
    clock.now = 160.
    assert gate.reserve() == 160.


def quote_request(gate):
    host = 'api.jup.ag'
    proxy = E.Proxy('socket', peer_uid=0, deny=frozenset(), ca=object(), quote_gate=gate)
    req = Stream(f'GET /endpoint HTTP/1.1\r\nHost: {host}\r\n\r\n'.encode())
    target = netguard.Target(host, 443, True, '/', socket.AF_INET, ('127.0.0.1', 1))
    return proxy._request(req, host, target)


@pytest.mark.parametrize('failure', ['connect', 'before_write', 'zero_bytes', 'first_write'])
def test_releases_slot_if_no_request_reached_jupiter(tmp_path, monkeypatch, failure):
    path = tmp_path/'pace.db'
    gate = Q.Gate(path, clock=lambda: 100.)

    class Broken(Stream):
        def settimeout(self, delay):
            if failure == 'before_write':
                raise OSError('setup failed')

        def send(self, data):
            if failure == 'first_write':
                assert len(data) == 1
                raise OSError('first write failed')
            assert failure == 'zero_bytes'
            return 0

    def connect(*_):
        if failure == 'connect':
            raise OSError('connect failed')
        return Broken(b'')

    monkeypatch.setattr(netguard, 'connect', connect)
    with pytest.raises(OSError):
        quote_request(gate)
    assert Q.Gate(path, clock=lambda: 100.).reserve() == 100.


def test_invalid_request_framing_never_consumes_a_slot(tmp_path, monkeypatch):
    gate = Q.Gate(tmp_path/'pace.db', clock=lambda: 100.)
    proxy = E.Proxy('socket', peer_uid=0, deny=frozenset(), ca=object(), quote_gate=gate)
    monkeypatch.setattr(netguard, 'connect', lambda *_: pytest.fail('invalid header reached upstream'))
    with pytest.raises(netguard.Denied, match='request_framing'):
        proxy._request(Stream(b'GET /'), 'api.jup.ag', None)
    assert gate.reserve() == 100.


@pytest.mark.parametrize('failure', ['response_framing', 'after_first_byte', 'settle'])
def test_keeps_uncertain_sent_request_reserved_for_200_seconds(tmp_path, monkeypatch, failure):
    clock = SimpleNamespace(now=100.)
    gate = Q.Gate(tmp_path/'pace.db', clock=lambda: clock.now)

    class Broken(Stream):
        def sendall(self, data):
            if failure == 'after_first_byte' and self.sent:
                raise OSError('request interrupted')
            super().sendall(data)

    body = b'HTTP/1.1 429 Too Many Requests\r\n\r\n' if failure == 'settle' else b''
    upstream = Broken(body)
    upstream.closed = False
    monkeypatch.setattr(upstream, 'close', lambda: setattr(upstream, 'closed', True))
    monkeypatch.setattr(netguard, 'connect', lambda *_: upstream)
    if failure == 'settle':
        monkeypatch.setattr(gate, 'settle', lambda *_: False)
    expected = {'response_framing': 'response_framing', 'after_first_byte': 'request interrupted',
                'settle': 'quote_pace_unavailable'}[failure]
    with pytest.raises((netguard.Denied, OSError), match=expected):
        quote_request(gate)
    assert upstream.closed
    clock.now = 299.9
    assert gate.reserve() == 'quote_paced'
    clock.now = 300.
    assert gate.reserve() == 300.


@pytest.mark.parametrize('broken', ['owner', 'mode', 'hardlink', 'row'])
def test_private_store_and_row_are_required(tmp_path, monkeypatch, broken):
    clock = SimpleNamespace(now=100.)
    path = tmp_path/'pace.db'
    store = Q.Gate(path, clock=lambda: clock.now)
    assert store.settle(store.reserve(), 200, [])
    clock.now += 10
    if broken == 'owner':
        uid = os.geteuid()
        monkeypatch.setattr(Q.os, 'geteuid', lambda: uid+1)
    elif broken == 'mode':
        path.chmod(0o644)
    elif broken == 'hardlink':
        (tmp_path/'other.db').hardlink_to(path)
    else:
        with sqlite3.connect(path) as db:
            db.execute("UPDATE gate SET next_at='invalid'")
    assert store.reserve() == 'quote_pace_unavailable'


def test_header_deadline_is_30_seconds_and_body_idle_timeout_is_restored(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.)
    monkeypatch.setattr(E.time, 'monotonic', lambda: clock.now)
    gate = Q.Gate(tmp_path/'pace.db', clock=lambda: clock.now)
    chunks = iter([b'HTTP/1.1 200 OK\r\n', b'Content-Length: 4\r\n\r\n', b'body', b''])
    timeouts = []

    class Chunked(Stream):
        def recv(self, _):
            part = next(chunks)
            if part == b'HTTP/1.1 200 OK\r\n':
                assert timeouts[-1] == 30
                clock.now += 29
            elif part.startswith(b'Content-Length'):
                assert timeouts[-1] == 1
            else:
                assert timeouts[-1] == E.IDLE_S
            return part

        def settimeout(self, delay):
            timeouts.append(delay)

    monkeypatch.setattr(netguard, 'connect', lambda *_: Chunked(b''))
    quote_request(gate)


def test_incomplete_headers_expire_without_reading_more_bytes(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.)
    monkeypatch.setattr(E.time, 'monotonic', lambda: clock.now)
    gate = Q.Gate(tmp_path/'pace.db', clock=lambda: clock.now)

    class Slow(Stream):
        def recv(self, _):
            assert clock.now == 100., 'read after the header deadline'
            clock.now += 30
            return b'HTTP/1.1 200 OK\r\n'

    monkeypatch.setattr(netguard, 'connect', lambda *_: Slow(b''))
    with pytest.raises(netguard.Denied, match='response_timeout'):
        quote_request(gate)


@pytest.mark.parametrize('kind', ['missing_gate', 'tunnel'])
def test_jupiter_requires_the_gate_and_tls_termination(tmp_path, kind):
    kwargs = dict(ca=object()) if kind == 'missing_gate' else dict(allow={'jup.ag'}, quote_gate=Q.Gate(tmp_path/'pace.db'))
    proxy = E.Proxy('socket', peer_uid=0, deny=frozenset(), **kwargs)
    assert proxy.decide('api.jup.ag', count=False) == 'quote_pace_unavailable'


def test_all_live_tool_proxies_use_the_shared_office_path_and_replay_stays_offline(tmp_path, monkeypatch):
    ca = tmp_path/'ca'
    ca.mkdir()
    (ca/'ca.pem').write_bytes(b'test ca')
    policy = tmp_path/'policy.json'
    policy.write_text('{"domains":[]}')
    monkeypatch.setattr(E, 'load_or_create_ca', lambda *_: object())
    monkeypatch.setattr(E.Proxy, 'start', lambda _: None)
    monkeypatch.setattr(seat_main.B, 'office_uid', lambda: 0)
    monkeypatch.setattr(seat_main.H, 'offline_replay_enabled', lambda cfg: cfg.get('replay', False))
    shared = tmp_path/'shared'
    shared.mkdir()
    host = SimpleNamespace(deny_host_sources=[])

    def start(actor, replay=False, office_db=True):
        seat = tmp_path/actor
        seat.mkdir()
        return seat_main.start_proxies(dict(actor=actor, replay=replay, denylist=policy, ca_dir=ca,
                                            office_db=shared/'office.sqlite' if office_db else '',
                                            proxy_log_dir=seat/'logs'), seat, host)

    first, model = start('one')
    second, _ = start('two')
    replay, _ = start('offline', replay=True)
    no_store, _ = start('no-store', office_db=False)
    assert first.quote_gate.path == second.quote_gate.path == shared/'public_quote_pace.db'
    assert first.decide('api.jup.ag', count=False) is None
    assert model.quote_gate is None
    assert replay.quote_gate is None and replay.decide('api.jup.ag') == 'denied_not_allowed'
    for name in ('api.rugcheck.xyz', 'api.gopluslabs.io'):
        assert first.read_gates[name].store.path == second.read_gates[name].store.path
        assert no_store.decide(name, count=False) == 'quote_pace_unavailable'
        assert replay.decide(name) == 'denied_not_allowed'
