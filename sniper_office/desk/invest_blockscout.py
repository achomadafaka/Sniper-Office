"""Host-only, read-only Blockscout access for Robinhood Chain research."""

from contextlib import closing
from datetime import datetime
from http.client import HTTPException
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .. import public_quote_pace as pace
from ..services.creator._abi import keccak
from . import chain_data as C
from . import invest_providers as providers

NETWORK = 'robinhood'
CHAIN_ID = 4663
ROOT = f'https://api.blockscout.com/{CHAIN_ID}'
TOKEN_ROOT = ROOT + '/api/v2/tokens/'
BLOCKS_URL = ROOT + '/api/v2/main-page/blocks'
RPC_URL = ROOT + '/json-rpc'
ROUTER = '0x89e5db8b5aa49aa85ac63f691524311aeb649eba'
L2_GATEWAY = '0x1e324b9316138ca9a73f960213621ad1aaf01b89'
L1_USDC = '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48'
USDC = '0x80e0e24718dbfcad49ecaa6f1e6c89a190586ca8'
USDC_DECIMALS = 6
# ponytail: bound both lanes to 2,000 requests per UTC day. Upgrade to a per-route
# credit tariff if more capacity is needed. Blockscout bills by endpoint, not request.
DAILY_REQUESTS = 2000
PACE_S = 2
PENDING_S = pace.PENDING_S
AUTH_STOP_S = 900
FAILURES_BEFORE_STOP = 3
FAILURE_STOP_S = 300
BODY_LIMIT = 256 * 1024
HOLDERS_LIMIT = 20
KEY = re.compile(r'proapi_[A-Za-z0-9_-]{1,128}', re.ASCII)
_REST = 'rest'
_RPC = 'rpc'
_STOP_STATUS = {401: 'provider_access_refused', 403: 'provider_access_refused',
                402: 'provider_credits_exhausted', 429: 'provider_rate_limited'}
_BRIDGE_SELECTOR = keccak(text='calculateL2TokenAddress(address)')[:4].hex()
_DECIMALS_CALL = '0x313ce567'
_QUOTE_SELECTOR = '0xd06ca61f'


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _make_opener():
    return build_opener(ProxyHandler({}), _NoRedirect())


_OPENER = _make_opener()


def _time_valid(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _stop(status, headers, now):
    reason = _STOP_STATUS.get(status)
    if reason == 'provider_credits_exhausted' or status == 200 and headers.get('X-Credits-Remaining') == '0':
        return (int(now // 86400) + 1) * 86400, 'provider_credits_exhausted'
    if reason is None:
        return 0, None
    retry = headers.get('Retry-After', '')
    delay = pace.retry_delay([b'Retry-After: ' + retry.encode('ascii', 'ignore')], now)
    if status in (401, 403):
        delay = max(delay, AUTH_STOP_S)
    return now + delay, reason


class Budget:
    """Independent lane schedules, one account stop and one atomic request count."""

    def __init__(self, path, *, clock=time.time):
        self.store = pace.Gate(path, bounded=True)
        self.clock = clock

    def reserve(self, lane):
        now = self.clock()
        if lane not in (_REST, _RPC) or not _time_valid(now):
            return None, 'provider_pace_unavailable', 0
        day = int(now // 86400)
        try:
            with closing(self.store._connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('''CREATE TABLE IF NOT EXISTS account(
                    id INTEGER PRIMARY KEY CHECK(id=1), day INTEGER NOT NULL, used INTEGER NOT NULL,
                    last_at REAL NOT NULL, pending_until REAL NOT NULL, stop_until REAL NOT NULL, reason TEXT)''')
                db.execute('''CREATE TABLE IF NOT EXISTS schedules(
                    lane TEXT PRIMARY KEY CHECK(lane IN ('rest','rpc')), next_at REAL NOT NULL)''')
                db.execute('''CREATE TABLE IF NOT EXISTS health(
                    id INTEGER PRIMARY KEY CHECK(id=1), consecutive INTEGER NOT NULL)''')
                row = db.execute('SELECT day,used,last_at,pending_until,stop_until,reason FROM account WHERE id=1').fetchone()
                used = 0
                if row is not None:
                    prior_day, prior_used, last, pending, stop, reason = row
                    if (type(prior_day) is not int or type(prior_used) is not int or prior_day < 0 or prior_used < 0
                            or not all(map(_time_valid, (last, pending, stop))) or now < last or day < prior_day
                            or reason not in {*_STOP_STATUS.values(), 'provider_backoff', None}
                            or bool(stop) != (reason is not None)):
                        return None, 'provider_pace_unavailable', 0
                    if now < stop:
                        return None, reason, 0
                    used = prior_used if day == prior_day else 0
                    if used >= DAILY_REQUESTS:
                        return None, 'provider_daily_budget_exhausted', 0
                    if now < pending:
                        return None, 'provider_paced', pending - now
                schedule = db.execute('SELECT next_at FROM schedules WHERE lane=?', (lane,)).fetchone()
                if schedule is not None:
                    if not _time_valid(schedule[0]):
                        return None, 'provider_pace_unavailable', 0
                    if now < schedule[0]:
                        return None, 'provider_paced', schedule[0] - now
                db.execute('REPLACE INTO account VALUES(1,?,?,?,?,0,NULL)', (day, used + 1, now, now + PENDING_S))
                db.execute('REPLACE INTO schedules VALUES(?,?)', (lane, now + PACE_S))
                return now, None, 0
        except (OSError, sqlite3.Error, ValueError):
            return None, 'provider_pace_unavailable', 0

    def settle(self, lane, slot, status, headers, *, failed=False):
        clock = self.clock()
        if not _time_valid(clock):
            return False
        now = max(slot, clock)
        stop, reason = _stop(status, headers, now)
        try:
            with closing(self.store._connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                # Our own deadline leaves the streak alone. A completed successful
                # response or an explicit provider stop resets it.
                row = db.execute('SELECT consecutive FROM health WHERE id=1').fetchone()
                previous = row[0] if row is not None else 0
                if type(previous) is not int or not 0 <= previous < FAILURES_BEFORE_STOP:
                    return False
                count = (previous + int(bool(failed))) if failed is not False and reason is None else 0
                if count >= FAILURES_BEFORE_STOP:
                    stop, reason, count = now + FAILURE_STOP_S, 'provider_backoff', 0
                updated = db.execute('''UPDATE account SET pending_until=0,stop_until=?,reason=?
                                      WHERE id=1 AND last_at=? AND pending_until>0''', (stop, reason, slot))
                if updated.rowcount != 1:
                    return False
                db.execute('REPLACE INTO health VALUES(1,?)', (count,))
                db.execute('UPDATE schedules SET next_at=? WHERE lane=?', (now + PACE_S, lane))
                return True
        except (OSError, sqlite3.Error, ValueError):
            return False


def research_key(path):
    value = C._env_value(path, 'BLOCKSCOUT_API_KEY') if isinstance(path, str) and path else None
    return value if isinstance(value, str) and KEY.fullmatch(value) else None


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate_json_key')
    return fields


def _read_body(response, deadline, monotonic):
    body = bytearray()
    while len(body) <= BODY_LIMIT:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError()
        # urllib uses a buffered HTTPResponse over a socket. Read one chunk at a
        # time and shorten each socket timeout to the remaining body deadline.
        raw = getattr(getattr(response, 'fp', None), 'raw', None)
        if (sock := getattr(raw, '_sock', None)) is not None:
            sock.settimeout(min(8., remaining))
        chunk = response.read1(min(16384, BODY_LIMIT + 1 - len(body)))
        if monotonic() >= deadline:
            raise TimeoutError()
        if not chunk:
            break
        body.extend(chunk)
    return body


def _rpc_stop(doc):
    if doc.get('jsonrpc') != '2.0' or type(doc.get('id')) is not int or doc['id'] != 1:
        return None
    # A called contract can control revert text. Only provider-owned codes
    # may originate a shared account stop.
    code = C._dict(doc.get('error')).get('code')
    if type(code) is not int:
        return None
    if code in (402, -32429):
        return 402
    if code in (429, -32005):
        return 429
    return None


class Client:
    def __init__(self, stem, key, *, deadline, clock=time.time, monotonic=time.monotonic, sleep=time.sleep):
        self._key = key
        self.budget = Budget(Path(stem) / 'blockscout_invest_reads.db', clock=clock)
        self.deadline, self.monotonic, self.sleep = deadline, monotonic, sleep

    def _request(self, lane, url, payload=None, *, response_type=dict):
        if not (lane == _REST and payload is None and url.startswith(ROOT + '/api/v2/')
                or lane == _RPC and url == RPC_URL and isinstance(payload, bytes)):
            return None, 'bad_arguments'
        while self.deadline - self.monotonic() >= .1:
            slot, reason, retry = self.budget.reserve(lane)
            if slot is not None:
                break
            if reason != 'provider_paced' or not 0 < retry <= 3 or self.monotonic() + retry >= self.deadline - .1:
                return None, reason
            self.sleep(retry)
        else:
            return None, 'provider_local_deadline'

        status, headers, raw = None, {}, None
        reason = 'provider_read_unavailable'
        try:
            request = Request(url, data=payload, headers={
                'Authorization': 'Bearer ' + self._key,
                'User-Agent': 'Sniper-Office/1',
                'Accept': 'application/json',
                'Accept-Encoding': 'identity',
                **({'Content-Type': 'application/json'} if payload is not None else {}),
            })
            # ponytail: keep urllib's socket timeout for TLS and headers from
            # this fixed trusted host. The body gets a total deadline.
            with _OPENER.open(request, timeout=min(8, max(.1, self.deadline - self.monotonic()))) as response:
                if response.geturl() == url:
                    status, headers = response.status, response.headers
                    if status == 200:
                        raw = _read_body(response, self.deadline, self.monotonic)
        except HTTPError as exc:
            status, headers = exc.code, exc.headers or {}
            exc.close()
        except (OSError, ValueError, HTTPException):
            pass
        local_deadline = raw is None and status in (None, 200) and self.monotonic() >= self.deadline
        if local_deadline:
            reason = 'provider_local_deadline'
        value = None
        if raw is not None:
            if len(raw) > BODY_LIMIT:
                reason = 'response_too_large'
            else:
                reason = 'provider_data_unverified'
                try:
                    parsed = json.loads(raw, object_pairs_hook=_unique)
                    if isinstance(parsed, response_type) and self._key not in json.dumps(parsed, ensure_ascii=False):
                        value = parsed
                except (ValueError, RecursionError):
                    pass
        rpc_error = lane == _RPC and isinstance(value, dict) and 'error' in value
        if rpc_error:
            status = _rpc_stop(value) or status
        failed = rpc_error or (value is None and (status is None or status == 200 or 500 <= status <= 599))
        if not self.budget.settle(lane, slot, status, headers, failed=None if local_deadline else failed):
            return None, 'provider_pace_unavailable'
        if status in _STOP_STATUS:
            return None, _STOP_STATUS[status]
        if status == 404:
            return None, 'provider_data_unavailable'
        return (value, None) if value is not None else (None, reason)

    def token(self, address):
        address = providers._evm(address)
        if address is None:
            return None, 'bad_arguments'
        return self._request(_REST, TOKEN_ROOT + address)

    def holders(self, address):
        address = providers._evm(address)
        if address is None:
            return None, 'bad_arguments'
        return self._request(_REST, holder_url(address))

    def latest_block(self):
        blocks, reason = self._request(_REST, BLOCKS_URL, response_type=list)
        if blocks is None:
            return None, reason
        row = C._dict(blocks[0]) if blocks else {}
        height, at = _uint(row.get('height')), _timestamp(row.get('timestamp'))
        if (height is None or not 0 < height < 1 << 64 or at is None
                or 'chain_id' in row and _uint(row['chain_id']) != CHAIN_ID):
            return None, 'provider_data_unverified'
        return (height, at), None

    def _eth_call(self, to, data, height):
        body = json.dumps(dict(jsonrpc='2.0', id=1, method='eth_call', params=[dict(to=to, data=data), hex(height)])).encode()
        doc, reason = self._request(_RPC, RPC_URL, body)
        if doc is None:
            return None, reason
        if doc.get('jsonrpc') != '2.0' or type(doc.get('id')) is not int or doc['id'] != 1:
            return None, 'provider_data_unverified'
        if 'error' in doc:
            return None, 'provider_contract_call_refused'
        value = doc.get('result')
        if not isinstance(value, str) or not re.fullmatch(r'0x[0-9a-fA-F]{64,256}', value):
            return None, 'provider_data_unverified'
        return value[2:].lower(), None

    def bridge_output(self, height):
        data = '0x' + _BRIDGE_SELECTOR + _address_word(L1_USDC)
        word, reason = self._eth_call(L2_GATEWAY, data, height)
        if word is None:
            return None, reason
        if word != _address_word(USDC):
            return None, 'quote_output_unverified'
        return USDC, None

    def decimals(self, address, height):
        address = providers._evm(address)
        if address is None:
            return None, 'bad_arguments'
        word, reason = self._eth_call(address, _DECIMALS_CALL, height)
        if word is None:
            return None, reason
        if len(word) != 64 or (value := int(word, 16)) > 255:
            return None, 'provider_data_unverified'
        return value, None

    def quote(self, address, amount, height):
        address = providers._evm(address)
        if address is None or address == USDC or type(amount) is not int or not 0 < amount < 1 << 256:
            return None, 'bad_arguments'
        data = _QUOTE_SELECTOR + f'{amount:064x}{64:064x}{2:064x}' + _address_word(address) + _address_word(USDC)
        words, reason = self._eth_call(ROUTER, data, height)
        if words is None:
            return None, 'quote_route_unavailable' if reason == 'provider_contract_call_refused' else reason
        if len(words) != 256:
            return None, 'quote_route_unavailable'
        offset, count, seen, output = (int(words[i:i+64], 16) for i in range(0, 256, 64))
        if (offset, count, seen) != (32, 2, amount) or output <= 0:
            return None, 'quote_route_unavailable'
        return output, None


def holder_url(address):
    return f'{TOKEN_ROOT}{address}/holders?items_count={HOLDERS_LIMIT}'


def _address_word(address):
    return '0' * 24 + address[2:]


def _timestamp(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 40:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.utcoffset() is not None else None
    except (ValueError, OSError, OverflowError):
        return None


def _uint(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,78}', value):
        value = int(value)
    return value if type(value) is int and 0 <= value < 1 << 256 else None


def token_fields(doc, address):
    if (providers._evm(doc.get('address_hash')) != address or doc.get('type') != 'ERC-20'
            or 'chain_id' in doc and _uint(doc['chain_id']) != CHAIN_ID):
        return None
    decimals, supply = _uint(doc.get('decimals')), _uint(doc.get('total_supply'))
    count = _uint(doc.get('holders_count'))
    if decimals is None and supply is None and count is None:
        return None
    reputation = doc.get('reputation')
    return dict(state='partial', reason='token_behavior_unverified', provider='blockscout', network=NETWORK,
                chain_id=CHAIN_ID, mint=address, scope_basis='exact_echo', observed_basis='provider_reported',
                token_type='ERC-20', decimals=decimals if decimals is not None and decimals <= 255 else None,
                total_supply_atomic=str(supply) if supply is not None else None, holder_count=count,
                explorer_reputation=reputation if reputation in ('ok', 'scam') else None,
                is_honeypot=None, buy_tax_pct=None, sell_tax_pct=None)


def holder_fields(doc, address):
    rows, cursor = doc.get('items'), doc.get('next_page_params')
    if (not isinstance(rows, list) or not 0 < len(rows) <= HOLDERS_LIMIT or 'next_page_params' not in doc
            or cursor is not None and not isinstance(cursor, dict)
            or 'chain_id' in doc and _uint(doc['chain_id']) != CHAIN_ID
            or 'token' in doc and providers._evm(C._dict(doc['token']).get('address_hash')) != address):
        return None
    holders = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get('token_id') is not None:
            return None
        holder = providers._evm(C._dict(row.get('address')).get('hash'))
        balance = _uint(row.get('value'))
        if holder is None or holder in seen or not balance:
            return None
        if 'token' in row and providers._evm(C._dict(row['token']).get('address_hash')) != address:
            return None
        seen.add(holder)
        holders.append(dict(address=holder, balance_atomic=str(balance)))
    return dict(state='partial', reason='indexed_holder_sample', provider='blockscout', network=NETWORK,
                chain_id=CHAIN_ID, mint=address, scope_basis='url_bound', observed_basis='provider_reported',
                holders=holders, holders_returned=len(holders), more_holders=cursor is not None,
                concentration=None)
