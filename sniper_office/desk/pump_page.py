"""Read one Pump.fun coin document through the sandbox proxy without loading its assets."""

from hashlib import sha256
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from itertools import islice
import json
import re
import ssl
import sys


HOST = 'pump.fun'
MAX_HTML_BYTES = 2 * 1024**2
MAX_OBJECT_CHARS = 32 * 1024
MAX_FIELDS_BYTES = 12 * 1024
_ADDRESS = r'[1-9A-HJ-NP-Za-km-z]{32,44}'
_MINT = re.compile(_ADDRESS)
_MINT_KEY = r'"mint"\s*:\s*"({})"'
_FLIGHT = 'self.__next_f.push('
_DECODER = json.JSONDecoder()


def coin_url(mint):
    return f'https://{HOST}/coin/{mint}'


def _coin_fields(coin, mint):
    if not isinstance(coin, dict) or coin.get('mint') != mint:
        return None
    creator = coin.get('creator')
    if not isinstance(creator, str) or not _MINT.fullmatch(creator) or type(coin.get('complete')) is not bool:
        return None
    fields = {key: coin.get(key) if isinstance(coin.get(key), str) else None
              for key in ('name', 'symbol', 'description', 'website', 'twitter', 'telegram')}
    if not (fields['name'] and fields['symbol']):
        return None
    fields.update(mint=mint, creator=creator, complete=coin['complete'])
    for key in ('raydium_pool', 'pump_swap_pool', 'pool_address'):
        value = coin.get(key)
        fields[key] = value if isinstance(value, str) and _MINT.fullmatch(value) else None
    for key in ('created_timestamp', 'reply_count', 'king_of_the_hill_timestamp',
                'ath_market_cap_timestamp', 'last_trade_timestamp'):
        value = coin.get(key)
        fields[key] = value if type(value) is int and value >= 0 else None
    for key in ('market_cap', 'market_cap_usd', 'usd_market_cap', 'ath_market_cap'):
        value = coin.get(key)
        fields[key] = value if type(value) in (int, float) and 0 <= value < float('inf') else None
    if fields['usd_market_cap'] is None:
        fields['usd_market_cap'] = fields['market_cap_usd']
    return fields


class _Flight(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.in_script = False
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self.in_script = True

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_script = False

    def handle_data(self, data):
        if not self.in_script:
            return
        data = data.lstrip()
        if not data.startswith(_FLIGHT):
            return
        try:
            value, end = _DECODER.raw_decode(data, len(_FLIGHT))
        except (ValueError, RecursionError):
            return
        if (isinstance(value, list) and len(value) == 2 and value[0] == 1 and isinstance(value[1], str)
                and data[end:].strip() in (')', ');')):
            self.chunks.append(value[1])


def _matching_object(payload, pattern, *, skip=None):
    for match in islice(re.finditer(pattern, payload), 64):
        mint = match.group(1)
        if mint == skip:
            continue
        left = max(0, match.start() - MAX_OBJECT_CHARS)
        cursor = match.start()
        for _ in range(32):
            cursor = payload.rfind('{', left, cursor)
            if cursor < 0:
                break
            try:
                coin, end = _DECODER.raw_decode(payload[cursor:cursor+MAX_OBJECT_CHARS])
            except (ValueError, RecursionError):
                continue
            if cursor + end >= match.end() and (fields := _coin_fields(coin, mint)) is not None:
                return fields
    return None


def _extract(body, mint):
    parser = _Flight()
    parser.feed(body.decode('utf-8'))
    parser.close()
    payload = ''.join(parser.chunks)
    fields = _matching_object(payload, _MINT_KEY.format(re.escape(mint)))
    if fields is not None:
        return fields, None
    if _matching_object(payload, _MINT_KEY.format(_ADDRESS), skip=mint) is not None:
        return None, 'pump_mint_mismatch'
    return None, 'pump_parse_failed'


def capture(mint):
    if not isinstance(mint, str) or not _MINT.fullmatch(mint):
        return dict(state='refused', reason='pump_mint_invalid')
    url = coin_url(mint)
    # The tunnel terminates at the local seat proxy. It verifies the origin's TLS certificate.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    conn = HTTPSConnection('127.0.0.1', 3128, timeout=15, context=context)
    conn.set_tunnel(HOST, 443)
    try:
        conn.request('GET', f'/coin/{mint}', headers={
            'Accept': 'text/html', 'Accept-Encoding': 'identity', 'User-Agent': 'Mozilla/5.0'})
        response = conn.getresponse()
        doc = dict(url=url, response_url=url, status=response.status)
        if response.status != 200:
            state = 'refused' if response.status in (403, 429) else 'unknown'
            return dict(doc, state=state, reason='pump_http_status')
        if (response.getheader('Content-Encoding') or 'identity').lower() != 'identity':
            return dict(doc, state='unknown', reason='pump_content_encoding')
        length = response.getheader('Content-Length', '')
        expected = None
        if length:
            if not length.isascii() or not length.isdecimal():
                return dict(doc, state='unknown', reason='pump_transport_unavailable')
            if len(length) > 10 or int(length) > MAX_HTML_BYTES:
                return dict(doc, state='unknown', reason='response_too_large')
            expected = int(length)
        body = response.read(MAX_HTML_BYTES+1)
        if len(body) > MAX_HTML_BYTES:
            return dict(doc, state='unknown', reason='response_too_large')
        if expected is not None and len(body) != expected:
            return dict(doc, state='unknown', reason='pump_transport_unavailable')
    except (OSError, HTTPException):
        return dict(state='unknown', reason='pump_transport_unavailable')
    finally:
        conn.close()
    try:
        fields, reason = _extract(body, mint)
        if fields is not None and len(json.dumps(fields, ensure_ascii=False).encode('utf-8')) > MAX_FIELDS_BYTES:
            return dict(doc, state='unknown', reason='response_too_large')
    except (ValueError, RecursionError):
        fields, reason = None, 'pump_parse_failed'
    if fields is None:
        return dict(doc, state='refused' if reason == 'pump_mint_mismatch' else 'unknown', reason=reason)
    return dict(doc, state='known', sha256=sha256(body).hexdigest(), coin=fields)


if __name__ == '__main__':
    print(json.dumps(capture(sys.argv[1]), ensure_ascii=False, separators=(',', ':')))
