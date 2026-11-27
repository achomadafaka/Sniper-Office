"""Offline transport witnesses: no external network or funded resources."""
import socket

import pytest

from sniper_office import netguard as N


PUBLIC = "93.184.216.34"


def dns(*addresses):
    return lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                                    for ip in addresses]


class Wire:
    def __init__(self, response):
        self.response = response
        self.sent = b""
        self.closed = False

    def settimeout(self, value):
        assert value > 0

    def sendall(self, value):
        self.sent += value

    def recv(self, size):
        chunk, self.response = self.response[:size], self.response[size:]
        return chunk

    def close(self):
        self.closed = True


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://127.0.0.1", "http://[::1]", "http://169.254.169.254/", "http://user:pass@public.test", "http://public.test:22", "ws://public.test", "http://public.test/\r\nX: yes"])
def test_nonpublic_or_credentialled_url_denied(monkeypatch, url):
    monkeypatch.setattr(N.socket, "getaddrinfo", dns(PUBLIC))
    with pytest.raises(N.Denied):
        N.resolve(url)


def test_mixed_dns_answers_fail_closed(monkeypatch):
    monkeypatch.setattr(N.socket, "getaddrinfo", dns(PUBLIC, "10.0.0.1"))
    with pytest.raises(N.Denied):
        N.resolve("https://public.test")


def test_actual_socket_is_pinned_to_validated_ip(monkeypatch):
    monkeypatch.setattr(N.socket, "getaddrinfo", dns(PUBLIC))
    target = N.resolve("http://public.test/")
    wire = Wire(b"")
    connected = []
    wire.connect = connected.append
    monkeypatch.setattr(N.socket, "socket", lambda *a: wire)
    assert N.connect(target, N.time.monotonic() + 2) is wire
    assert connected == [(PUBLIC, 80)]
    assert target.host == "public.test"


def test_https_keeps_original_hostname_for_certificate_validation(monkeypatch):
    monkeypatch.setattr(N.socket, "getaddrinfo", dns(PUBLIC))
    target = N.resolve("https://public.test/")
    wire = Wire(b"")
    connected, names = [], []
    wire.connect = connected.append
    monkeypatch.setattr(N.socket, "socket", lambda *a: wire)

    class TLS:
        def wrap_socket(self, sock, *, server_hostname):
            names.append(server_hostname)
            return sock

    monkeypatch.setattr(N.ssl, "create_default_context", lambda: TLS())
    assert N.connect(target, N.time.monotonic() + 2) is wire
    assert connected == [(PUBLIC, 443)]
    assert names == ["public.test"]


def test_nonpublic_ipv6_site_local_and_zero_port_denied(monkeypatch):
    monkeypatch.setattr(N.socket, "getaddrinfo", dns(PUBLIC))
    for url in ("http://[fec0::1]/", "http://public.test:0/"):
        with pytest.raises(N.Denied):
            N.resolve(url)


def test_dns_failure_not_success(monkeypatch):
    monkeypatch.setattr(N.socket, "getaddrinfo", lambda *a, **kw: (_ for _ in ()).throw(socket.gaierror()))
    with pytest.raises(OSError):
        N.resolve("http://public.test")
