from hashlib import sha256
from pathlib import Path

import pytest

from sniper_office.desk import pump_page as P


MINT = 'FsptCEtQKEefuPXt78Pe7L2xXLdeB2YuCeiJxWh3pump'
OTHER_MINT = '7VF1tPyTR1KcAiN2XxZVzTGd5nt84G3FkcGwVzpVHpST'
HTML = (Path(__file__).parent / 'fixtures/pump_coin_ssr.html').read_bytes()


def fake_proxy(monkeypatch, body=HTML, *, length=None, status=200):
    events = []

    class Response:
        def getheader(self, name, default=None):
            return length if name == 'Content-Length' and length is not None else default

        def read(self, limit):
            events.append(('read', limit))
            return body[:limit]

    Response.status = status

    class Connection:
        def __init__(self, host, port, *, timeout, context):
            events.append(('proxy', host, port))

        def set_tunnel(self, host, port):
            events.append(('connect', host, port))

        def request(self, method, path, *, headers):
            events.append(('request', method, path, headers))

        def getresponse(self):
            return Response()

        def close(self):
            events.append(('close',))

    monkeypatch.setattr(P, 'HTTPSConnection', Connection)
    return events


def test_one_plain_proxied_get_reads_saved_escaped_hydration_and_hashes_original_bytes(monkeypatch):
    events = fake_proxy(monkeypatch)
    capture = P.capture(MINT)
    url = 'https://pump.fun/coin/' + MINT
    assert (capture['state'], capture['url'], capture['response_url'], capture['status']) == ('known', url, url, 200)
    assert capture['sha256'] == sha256(HTML).hexdigest()
    assert 'text' not in capture
    coin = capture['coin']
    assert (coin['mint'], coin['name'], coin['symbol'], coin['created_timestamp']) == (MINT, 'Sol Bro', 'SOLBRO', 1795982638000)
    assert coin['complete'] is True and coin['pool_address'] == coin['pump_swap_pool']
    assert coin['market_cap_usd'] == coin['usd_market_cap'] == 122980.73878324937
    assert coin['description'] == 'Lets do this!' and coin['ath_market_cap_timestamp'] == 1795985519000
    assert events == [
        ('proxy', '127.0.0.1', 3128), ('connect', 'pump.fun', 443),
        ('request', 'GET', '/coin/' + MINT,
         {'Accept': 'text/html', 'Accept-Encoding': 'identity', 'User-Agent': 'Mozilla/5.0'}),
        ('read', P.MAX_HTML_BYTES+1), ('close',)]


def test_mint_mismatch_returns_refusal_even_when_page_has_real_coin_data(monkeypatch):
    fake_proxy(monkeypatch)
    capture = P.capture(OTHER_MINT)
    assert (capture['state'], capture['reason']) == ('refused', 'pump_mint_mismatch')
    assert 'coin' not in capture and 'sha256' not in capture


@pytest.mark.parametrize('declared', [False, True])
def test_html_size_cap_before_parse(monkeypatch, declared):
    limit = P.MAX_HTML_BYTES
    events = fake_proxy(monkeypatch, HTML.ljust(limit+1, b' '), length=str(limit+1) if declared else None)
    capture = P.capture(MINT)
    assert capture['reason'] == 'response_too_large'
    assert [event for event in events if event[0] == 'read'] == ([] if declared else [('read', limit+1)])


def test_complete_coin_inside_truncated_transport_is_not_receipted(monkeypatch):
    fake_proxy(monkeypatch, length=str(len(HTML)+100))
    result = P.capture(MINT)
    assert result['reason'] == 'pump_transport_unavailable' and 'sha256' not in result


def test_ordinary_html_without_our_hydration_data_reports_parse_failure(monkeypatch):
    fake_proxy(monkeypatch, b'<div>' + HTML.split(b'<script>')[2].split(b'</script>')[0] + b'</div>')
    assert P.capture(MINT)['reason'] == 'pump_parse_failed'


@pytest.mark.parametrize('status', [302, 403, 429])
def test_capture_leaves_redirects_and_refusals_unfollowed(monkeypatch, status):
    events = fake_proxy(monkeypatch, status=status)
    assert P.capture(MINT)['status'] == status
    assert [event[0] for event in events] == ['proxy', 'connect', 'request', 'close']
