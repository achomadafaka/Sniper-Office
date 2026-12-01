# MIT License
#
# Copyright (c) 2026 omo
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""Authorized, host-only FOMO reads. Thesis sampling adapted from omo 48a86f9."""

import base64
import fcntl
from contextlib import closing
from datetime import datetime
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
from statistics import median
import tempfile
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import build_opener, ProxyHandler, Request

from ..markets.common import _NoRedirect as NoRedirect
from . import seals

NAME = 'fomo_theses'
ENV_KEY = 'FOMO_PRIVY_REFRESH_TOKEN'
APP_ID = 'cm6h485o300n3zj9yl6vpedq7'
BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36')
SESSIONS = 'https://auth.privy.io/api/v1/sessions'
API = 'https://prod-api.fomo.family'
THESES = API + '/feed/token/thesis'
FOLLOWING = '/v2/users/current/followingIds'
USERS = '/v2/users'
ACTIVITY = '/feed/tradingActivity'
PROFILE_ACTIVITY = '/feed/profileActivity'
HODLERS_TOP = '/hodlers/top'
TRADES = '/trades'
PROFILE_FEED_TYPES = ('swap_buy', 'perp_trade', 'swap_sell', 'thesis', 'perp_thesis')
ACTIVITY_MAX, FOLLOW_MAX, HANDLE_LOOKUPS = 20, 50, 5
PACE_S, BACKOFF_S = 10, 60
_HANDLE = re.compile(r'[A-Za-z0-9_-]{1,64}')
_UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
_USER_ID = re.compile(_UUID)
_EVENT_ID = re.compile(r'[A-Za-z0-9_:-]{1,128}')
_USER_READ = re.compile(rf'/v2/users/({_UUID})/(?:balances|spotlight)')
_ISO_STAMP = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?'
    r'(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])')
# FOMO public web client's spot network enum. Office uses bsc for its bnb slug.
NETWORKS = dict(solana=1399811149, bsc=56, base=8453, ethereum=1,
                monad=143, robinhood=4663, arc=5042, elysium=99901)
ALIASES = dict(bnb='bsc', eth='ethereum', robinhood_chain='robinhood')
EVM_ADDRESS = re.compile(r'0x[0-9a-fA-F]{40}\Z')
MINT = re.compile(r'[1-9A-HJ-NP-Za-km-z]{32,44}\Z')
SECRET = re.compile(r'[A-Za-z0-9._~+/=-]{1,4096}\Z')
MAX_AGE_S = 120


def handle_key(value):
    handle = value.removeprefix('@') if isinstance(value, str) else ''
    return handle.lower() if _HANDLE.fullmatch(handle) else None


def _profile_activity_url(user_id):
    return API + PROFILE_ACTIVITY + '?' + urlencode(
        dict(userId=user_id, limit=50, paginationVersion=2, feedTypes=PROFILE_FEED_TYPES), doseq=True)


def _allowed_request(url, body):
    if url == SESSIONS:
        return (isinstance(body, dict) and set(body) == {'refresh_token'}
                and isinstance(body['refresh_token'], str) and SECRET.fullmatch(body['refresh_token']) is not None)
    if body is not None or not isinstance(url, str) or len(url) > 800 or not url.startswith(API+'/'):
        return False
    if any(ord(char) <= 32 or ord(char) == 127 for char in url) or '#' in url:
        return False
    parts = urlsplit(url)
    path = parts.path
    if path == FOLLOWING or _USER_READ.fullmatch(path) or (
            path.startswith('/v2/users/userHandle/') and _HANDLE.fullmatch(path.split('/')[-1])
            and path.count('/') == 4):
        return '?' not in url
    try:
        query = parse_qs(parts.query, strict_parsing=True, max_num_fields=8)
    except ValueError:
        return False
    if path == ACTIVITY:
        return url in (f'{API}{ACTIVITY}?limit={n}' for n in range(1, ACTIVITY_MAX+1))
    if path == PROFILE_ACTIVITY:
        user = query.get('userId', [])
        return len(user) == 1 and bool(_USER_ID.fullmatch(user[0])) and url == _profile_activity_url(user[0])
    if path == USERS:
        user = query.get('userIds', [])
        return len(user) == 1 and bool(_USER_ID.fullmatch(user[0])) and url == f'{API}{USERS}?userIds={user[0]}'
    if path == '/feed/token/thesis':
        networks = {str(value): key for key, value in NETWORKS.items()}
        keys = ('tokenAddress', 'networkId', 'limit', 'threshold')
        if set(query) != set(keys) or any(len(query[key]) != 1 for key in keys):
            return False
        address, chain_id, limit, threshold = (query[key][0] for key in keys)
        return (chain_id in networks and token_key(address, networks[chain_id]) == address
                and limit == '10' and threshold == '0'
                and url == THESES+'?'+urlencode(dict(zip(keys, (address, chain_id, limit, threshold)))))
    if path == TRADES:
        user, mint = query.get('userId', []), query.get('tokenAddress', [])
        if set(query) != {'userId', 'orderBy', 'tokenAddress'} or len(user) != 1 or len(mint) != 1 or query['orderBy'] != ['closedAt']:
            return False
        return (bool(_USER_ID.fullmatch(user[0])) and bool(MINT.fullmatch(mint[0]) or EVM_ADDRESS.fullmatch(mint[0]))
                and url == _trades_url(user[0], mint[0]))
    if path == HODLERS_TOP:
        networks = {str(value): key for key, value in NETWORKS.items()}
        if set(query) != {'tokens'} or len(query['tokens']) != 1:
            return False
        try:
            tokens = json.loads(query['tokens'][0])
        except ValueError:
            return False
        if not (isinstance(tokens, list) and len(tokens) == 1 and isinstance(tokens[0], dict)):
            return False
        address, chain_id = tokens[0].get('address'), tokens[0].get('networkId')
        return (type(chain_id) is int and str(chain_id) in networks
                and token_key(address, networks[str(chain_id)]) == address
                and url == _holders_url(address, chain_id))
    return False


def _trades_url(user_id, mint):
    return API + TRADES + '?' + urlencode(dict(userId=user_id, orderBy='closedAt', tokenAddress=mint))


def _holders_url(mint, chain_id):
    return API + HODLERS_TOP + '?' + urlencode(dict(tokens=json.dumps([dict(address=mint, networkId=chain_id)],
                                                                     separators=(',', ':'))))


def fetch(url, headers, body=None):
    """One direct HTTPS request. Never include response bodies or headers in errors."""
    if not _allowed_request(url, body):
        return None, None
    opener = build_opener(ProxyHandler({}), NoRedirect())
    request = Request(url, headers=headers, data=json.dumps(body).encode() if body is not None else None)
    try:
        with opener.open(request, timeout=9) as response:
            raw = response.read(262145)
            return response.status, json.loads(raw) if len(raw) <= 262144 else None
    except HTTPError as exc:
        exc.close()
        return exc.code, None
    except (OSError, ValueError, RecursionError):
        return None, None


def read_secret(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'r', encoding='utf-8') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_size > 8192:
            raise ValueError('secret_permissions')
        contents = stream.read(8193)
        if len(contents) > 8192:
            raise ValueError('secret_size')
    matches = re.findall(r'^' + ENV_KEY + r'=([^\r\n]+)$', contents, re.M)
    if len(matches) != 1 or not SECRET.fullmatch(matches[0]):
        raise ValueError('secret_format')
    return contents, matches[0]


def rotate_secret(path, previous, token):
    """Atomic replacement of the dedicated private file, preserving other lines."""
    path = Path(path)
    contents = re.sub(r'^' + ENV_KEY + r'=[^\r\n]+$', ENV_KEY + '=' + token, previous, flags=re.M)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        if read_secret(path)[0] != previous:
            raise ValueError('secret_changed')
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def open_budget(secret_path):
    path = Path(secret_path).with_name(Path(secret_path).name + '.rate')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stream = os.fdopen(fd, 'r+', encoding='ascii')
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_size > 64:
            raise ValueError('rate_file_invalid')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, ValueError):
        stream.close()
        raise
    return stream


def set_budget(stream, deadline):
    stream.seek(0)
    stream.write(str(deadline) + '\n')
    stream.truncate()
    stream.flush()


def numeric(value):
    try:
        return value if type(value) in (int, float) and math.isfinite(value) else None
    except OverflowError:
        return None


def lifetime(token, now):
    try:
        part = token.split('.')[1]
        expires = numeric(json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))['exp'])
        if expires is not None:
            return min(expires - 60, now + 45 * 60)
    except (IndexError, ValueError, KeyError, TypeError):
        pass
    return now + 45 * 60


def network_slug(network):
    if not isinstance(network, str):
        return None
    key = network.lower()
    return ALIASES.get(key, key)


def token_key(mint, network):
    if not isinstance(mint, str):
        return None
    if network == 'solana':
        return mint if MINT.fullmatch(mint) else None
    return mint.lower() if EVM_ADDRESS.fullmatch(mint) else None


def eligible(path, actor, epoch, mint, now, network):
    """Require a recent sealed, exact-mint rug pass from this seat actor and epoch."""
    with closing(seals.readonly(path)) as conn:
        for row in conn.execute('SELECT request_id,version,sha256,nonce,preimage FROM seals ORDER BY seq DESC LIMIT 128'):
            status, doc = seals.inspect_record(*row)
            if status['state'] != 'verified':
                continue
            request = doc['request']
            accepted_at = numeric(request.get('at'))
            if (accepted_at is not None and 0 <= now - accepted_at <= MAX_AGE_S
                    and request.get('kind') == 'order' and network_slug(request.get('network_id')) == network
                    and request.get('actor_id') == actor and request.get('epoch_id') == epoch
                    and token_key(request.get('mint'), network) == mint and request.get('pool')):
                results = [rule for rule in doc.get('gate_results', [])
                           if isinstance(rule, dict) and rule.get('id') == 'rug_rails']
                return len(results) == 1 and results[0].get('pass') is True
    return False


def _text(value, size, secrets):
    if not isinstance(value, str):
        return None
    for secret in secrets:
        if secret:
            value = value.replace(secret, '[redacted]')
    return ' '.join(value.split())[:size] or None


def _posted_at(row, now):
    try:
        stamp = datetime.fromisoformat(row['time'])
        at = stamp.timestamp() if stamp.tzinfo is not None else None
        return at if at is not None and 0 <= at <= now else None
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def heat_inputs(theses, now):
    """Most recent sampled thesis per recognizable author for exposure and P&L."""
    authors, timestamps = {}, []
    for row in theses:
        at = _posted_at(row, now)
        if at is not None:
            timestamps.append(at)
        if not row.get('author'):
            continue
        author = row['author'].casefold()
        rank = at if at is not None else -1
        if author not in authors or rank > authors[author][0]:
            authors[author] = rank, row
    sizes, pnl = [], []
    for _, row in authors.values():
        size, percentage = numeric(row.get('position_size_usd')), numeric(row.get('pnl_pct'))
        if size is not None and size >= 0:
            sizes.append(size)
        if percentage is not None:
            pnl.append(percentage)
    return dict(thesis_count=len(theses), distinct_authors=len(authors),
                total_position_usd=numeric(sum(sizes)) if sizes or not theses else None,
                median_pnl_pct=numeric(median(pnl)) if pnl else None,
                newest_age_s=round(now - max(timestamps)) if timestamps else None,
                position_sample_n=len(sizes), pnl_sample_n=len(pnl))


def heat_score(summary):
    """Office heuristic. Use only observed provider inputs. Empty is cold."""
    count, authors = summary['thesis_count'], summary['distinct_authors']
    if count == 0:
        return 0
    size, pnl, age = (numeric(summary[k]) for k in ('total_position_usd', 'median_pnl_pct', 'newest_age_s'))
    sufficient = summary['position_sample_n'] == summary['pnl_sample_n'] == authors
    if not authors or not sufficient or None in (size, pnl, age) or size < 0 or age < 0:
        return None
    return round(min(12, 3 * count) + min(38, 6 * authors) + min(20, 5 * math.log10(1 + size))
                 + min(15, max(0, (pnl + 20) / 4)) + 15 * max(0, 1 - age / 3600))


def _object(value):
    return value if isinstance(value, dict) else {}


def _opaque(value, pattern, private):
    return (value if isinstance(value, str) and pattern.fullmatch(value)
            and not any(key and key in value for key in private) else None)


def _public_text(value, limit, private):
    text = _text(value, limit, private)
    return text.encode('utf-8', 'replace')[:limit].decode('utf-8', 'ignore') if text else None


def _stamp(now, *values):
    for value in values:
        at = numeric(value)
        if at is not None:
            at = at / 1000 if at >= 10**12 else at
        elif isinstance(value, str) and len(value) <= 40 and _ISO_STAMP.fullmatch(value):
            try:
                at = datetime.fromisoformat(value).timestamp()
            except (ValueError, OverflowError, OSError):
                continue
        if at is not None and 0 < at <= now:
            return at
    return None


def _amount(value):
    if isinstance(value, str) and len(value) <= 48 and re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?', value):
        value = float(value)
    return numeric(value)


def _coin(address, chain_id, private):
    if type(chain_id) not in (int, str) or not isinstance(address, str) or any(p and p in address for p in private):
        return None, None
    chain = next((name for name, value in NETWORKS.items() if str(chain_id) == str(value)), None)
    return (chain, token_key(address, chain)) if chain else (None, None)


def _holding(item, user_id, now, private):
    item = _object(item)
    balance, details = _object(item.get('balance')), _object(item.get('tokenFilterResult'))
    position, trade = _object(item.get('userToken')), _object(item.get('activeTrade'))
    if any(row.get('userId') not in (None, user_id) for row in (item, balance, position, trade)):
        return None
    token = _object(details.get('token'))
    network, mint = _coin(token.get('address'), token.get('networkId'), private)
    if (mint is None or token_key(balance.get('tokenAddress'), network) != mint
            or (balance.get('networkId') is not None and str(balance['networkId']) != str(NETWORKS[network]))):
        return None
    amount, price = _amount(balance.get('shiftedBalance')), numeric(details.get('priceUSD'))
    if amount is None or amount < 0:
        return None
    value = numeric(amount * price) if price is not None and price >= 0 else None
    realized, unrealized = _amount(position.get('totalRealizedPnlUsd')), _amount(trade.get('unrealizedPnlUsd'))
    cost = _amount(position.get('currentCostBasisUsd'))
    if unrealized is None and value is not None and cost is not None and cost >= 0:
        unrealized = numeric(value - cost)
    return dict(network=network, mint=mint, symbol=_public_text(token.get('symbol'), 28, private),
                amount=amount, value_usd=value, realized_pnl_usd=realized, unrealized_pnl_usd=unrealized,
                observed_at=_stamp(now, balance.get('updatedAt'), position.get('updatedAt'), trade.get('updatedAt')))


def _feed_row(row, now, private, *, user_id=None, handle=None):
    row = _object(row)
    kind = row.get('type')
    uid = _opaque(row.get('userId'), _USER_ID, private)
    author = _opaque(row.get('userHandle'), _HANDLE, private)
    if (kind not in PROFILE_FEED_TYPES or uid is None or (user_id and uid != user_id)
            or (handle and row.get('userHandle') is not None and handle_key(author) != handle)):
        return None
    network, mint = _coin(row.get('tokenAddress'), row.get('networkId'), private)
    if mint is None and kind not in ('perp_trade', 'perp_thesis'):
        return None
    event_id = _opaque(row.get('id'), _EVENT_ID, private)
    if event_id is None:
        return None
    comment = row.get('comment')
    text = _object(comment).get('comment') if isinstance(comment, dict) else comment
    return dict(id=event_id, kind=kind, user_id=uid, handle=author, network=network, mint=mint,
                symbol=_public_text(row.get('ticker'), 28, private), usd_amount=numeric(row.get('usdAmount')),
                text_untrusted=_public_text(text, 240, private),
                observed_at=_stamp(now, row.get('createdAt'), row.get('createdTimestamp'), row.get('timestamp')))


def _spotlight(row, user_id, handle, now, private):
    row = _object(row)
    if row.get('userId') != user_id or (row.get('userHandle') is not None and handle_key(row['userHandle']) != handle):
        return None
    trade, comment = _object(row.get('trade')), row.get('comment')
    token = _object(trade.get('token'))
    network, mint = _coin(trade.get('tokenAddress', token.get('address')),
                          trade.get('networkId', token.get('networkId')), private)
    if mint is None or trade.get('userId') not in (None, user_id):
        return None
    return dict(network=network, mint=mint, trade_id=_opaque(trade.get('id'), _EVENT_ID, private),
                realized_pnl_usd=_amount(trade.get('realizedPnlUsd')),
                text_untrusted=_public_text(_object(comment).get('comment') if isinstance(comment, dict) else comment, 240, private),
                observed_at=_stamp(now, trade.get('closedAt'), trade.get('updatedAt'), trade.get('createdAt')),
                comment_at=_stamp(now, _object(comment).get('createdAt')))


def _holder(row, now, private):
    row = _object(row)
    user = _object(row.get('user'))
    return dict(user_id=_opaque(user.get('id'), _USER_ID, private),
                handle=_opaque(user.get('userHandle'), _HANDLE, private),
                is_dev=row.get('isDev') is True, external_receive=row.get('isExternallyReceived') is True,
                amount=_amount(row.get('humanAmount')), value_usd=numeric(row.get('value')),
                price_usd=numeric(row.get('price')), cost_basis_usd=numeric(row.get('costBasis')),
                pnl_usd=numeric(row.get('pnl')), realized_pnl_usd=numeric(row.get('realizedPnl')),
                unrealized_pnl_usd=numeric(row.get('unrealizedPnl')),
                avg_entry_price_usd=numeric(row.get('averageEntryPrice')),
                avg_hold_s=numeric(row.get('averageHoldTimeSeconds')), observed_at=now)


def holders_from_doc(entry, mint, network, now, private):
    """Parse one hodlers/top entry. Holders with no verifiable user id stay, marked unlinked."""
    if not isinstance(entry, dict) or token_key(entry.get('tokenAddress'), network) != mint:
        return dict(state='unknown', reason='mint_unverified')
    holders = _sample(entry.get('topHolders'), lambda row: _holder(row, now, private), 20)
    if holders is None:
        return dict(state='unknown', reason='fomo_holders_unavailable')
    return dict(state='known', mint=mint, network=network, network_id=NETWORKS[network],
                total_holders=numeric(entry.get('totalHolders')), holders=holders,
                limited=len(entry.get('topHolders') or []) > len(holders))


def trader_trades_from_doc(page, uid, mint, now, private):
    """Parse one trader's trades in one coin. Thesis text is provider content, kept as untrusted text."""
    if not isinstance(page, dict):
        return dict(state='unknown', reason='fomo_trades_unavailable')

    def project(row):
        row = _object(row)
        trade, comment = _object(row.get('trade')), _object(row.get('comment'))
        if trade.get('userAddress') is not None and not isinstance(trade.get('userAddress'), str):
            return None
        closed = _stamp(now, trade.get('closedAt'))
        return dict(id=_opaque(trade.get('id'), _EVENT_ID, private), state='closed' if closed else 'open',
                    avg_entry_price_usd=numeric(trade.get('avgEntryPrice')), avg_exit_price_usd=numeric(trade.get('avgExitPrice')),
                    cost_basis_usd=numeric(trade.get('totalCostBasis')), realized_pnl_usd=numeric(trade.get('realizedPnlUsd')),
                    unrealized_pnl_usd=numeric(trade.get('unrealizedPnlUsd')), opened_at=_stamp(now, trade.get('createdAt')),
                    closed_at=closed, updated_at=_stamp(now, trade.get('updatedAt')),
                    swaps=len(row['swaps']) if isinstance(row.get('swaps'), list) else None,
                    transfers=len(row['transfers']) if isinstance(row.get('transfers'), list) else None,
                    verified=row.get('verified') is True,
                    thesis_untrusted=_public_text(comment.get('comment'), 240, private),
                    thesis_at=_stamp(now, comment.get('createdAt')))

    active = _sample(page.get('activeTrades'), project, 20)
    closed = _sample(page.get('closedTrades'), project, 20)
    if active is None or closed is None:
        return dict(state='unknown', reason='fomo_trades_unavailable')
    return dict(state='known', user_id=uid, mint=mint, closed_count=numeric(page.get('closedCount')),
                active=active, closed=closed, has_more=page.get('hasNextPage') is True)


def _sample(rows, project, limit, *, scan=200):
    if not isinstance(rows, list):
        return None
    items = [item for row in rows[:scan] if (item := project(row)) is not None]
    return items[:limit] if items or not rows else None


class _ReadStopped(Exception):
    pass


class Reader:
    def __init__(self, secret_path, seal_path, *, request=fetch, clock=time.time, timer=time.monotonic, sleep=time.sleep):
        self.secret_path, self.seal_path = secret_path, seal_path
        self.request, self.clock, self.timer = request, clock, timer
        self.sleep = sleep
        self.lock = Lock()
        self.next_read = -math.inf
        self.local_pace_at = None
        self.access_token = None
        self.expires_at = 0
        self.cache = {}

    def session(self, now, previous, refresh):
        if self.access_token and now < self.expires_at:
            return self.access_token, refresh
        status, doc = self.request(SESSIONS, {'content-type': 'application/json', 'privy-app-id': APP_ID,
                                             'privy-client': 'react-auth:2.28.1', 'user-agent': BROWSER_UA,
                                             'origin': 'https://fomo.family', 'referer': 'https://fomo.family/'},
                                   {'refresh_token': refresh})
        if status != 200 or not isinstance(doc, dict):
            if status == 429:
                self.next_read = self.timer() + 60
                self.local_pace_at = None
            return None, refresh
        token = doc.get('token')
        if not isinstance(token, str) or not SECRET.fullmatch(token):
            return None, refresh
        rotated = doc.get('refresh_token', doc.get('refreshToken'))
        if rotated is not None and rotated != refresh:
            if not isinstance(rotated, str) or not SECRET.fullmatch(rotated):
                return None, refresh
            rotate_secret(self.secret_path, previous, rotated)
        self.expires_at = lifetime(token, now)
        self.access_token = token if self.expires_at > now else None
        return self.access_token, rotated or refresh

    def _reserve(self, budget, seconds=PACE_S):
        self.next_read = self.timer() + seconds
        at = self.clock() + seconds
        self.local_pace_at = None
        set_budget(budget, at)
        if seconds == PACE_S:
            self.local_pace_at = at

    def _paced(self, at, seconds, *, local_hint):
        retry = math.ceil(seconds)
        reply = dict(state='unknown', reason='rate_limited', retry_after_s=retry)
        # An opaque on-disk deadline from a different reader could be provider backoff.
        if local_hint and at == self.local_pace_at and self.timer() < self.next_read:
            reply['_local_slot_wait'] = retry
        return reply

    def _with_slot(self, read, pace_deadline):
        reply = read(pace_deadline is not None)
        pause = reply.pop('_local_slot_wait', None)
        if (numeric(pause) is not None and 0 < pause <= 15 and numeric(pace_deadline) is not None
                and self.timer() + pause < pace_deadline):
            self.sleep(pause)
            if self.timer() < pace_deadline:
                reply = read(True)
                reply.pop('_local_slot_wait', None)
        return reply

    def _invest_reads(self, now, build, *, local_hint=False, pace_deadline=None):
        """One batch under the thesis budget. Each FOMO GET separately pays for its interval."""
        if numeric(now) is None:
            return dict(state='unknown', reason='clock_unavailable')
        if not self.lock.acquire(blocking=False):
            return dict(state='unknown', reason='rate_limited')
        try:
            with open_budget(self.secret_path) as budget:
                deadline = float(budget.read().strip() or 0)
                if not math.isfinite(deadline) or deadline < 0:
                    return dict(state='unknown', reason='rate_budget_unavailable')
                remaining = max(deadline - self.clock(), self.next_read - self.timer())
                if remaining > 0:
                    return self._paced(deadline, remaining, local_hint=local_hint)
                self._reserve(budget)
                try:
                    previous, refresh = read_secret(self.secret_path)
                    access, rotated = self.session(self.clock(), previous, refresh)
                except (OSError, ValueError):
                    raise _ReadStopped('session_unavailable') from None
                if self.next_read - self.timer() > PACE_S:
                    self._reserve(budget, BACKOFF_S)
                    raise _ReadStopped('rate_limited')
                if not access:
                    raise _ReadStopped('session_unavailable')
                headers = {'authorization': 'Bearer '+access, 'accept': 'application/json', 'user-agent': BROWSER_UA,
                           'origin': 'https://fomo.family', 'x-supported-chains': '1,56,143,4663,8453,1399811149'}
                first = True

                def get(url, raw=False):
                    nonlocal first
                    if not _allowed_request(url, None):
                        raise _ReadStopped('fomo_route_refused')
                    if not first:
                        pause = max(0, self.next_read - self.timer())
                        if numeric(pace_deadline) is not None and self.timer() + pause >= pace_deadline:
                            raise _ReadStopped('fomo_read_interrupted')
                        self.sleep(pause)
                        if self.timer() < self.next_read or self.clock() >= self.expires_at:
                            raise _ReadStopped('fomo_read_interrupted')
                    first = False
                    self._reserve(budget)
                    status, doc = self.request(url, headers)
                    if status == 429:
                        self._reserve(budget, BACKOFF_S)
                        raise _ReadStopped('rate_limited')
                    if status in (401, 403, 430, 431):
                        if status == 401:
                            self.access_token = None
                        raise _ReadStopped('session_unavailable')
                    if status != 200 or not isinstance(doc, dict) or doc.get('success') is False:
                        return [] if raw else {}
                    return doc.get('responseObject') if raw else _object(doc.get('responseObject'))

                private = (access, refresh, rotated)
                result = build(get, private)
                encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
                if any(key and key in encoded for key in private):
                    return dict(state='unknown', reason='fomo_redaction_required')
                return result
        except _ReadStopped as exc:
            return dict(state='unknown', reason=exc.args[0])
        except BlockingIOError:
            return dict(state='unknown', reason='rate_limited')
        except Exception:
            # No exception text can cross this boundary. Auth and provider errors may carry secrets.
            return dict(state='unknown', reason='fomo_read_unavailable')
        finally:
            self.lock.release()

    def profile_for_investor(self, handle, now, *, pace_deadline=None):
        key = handle_key(handle)
        if key is None:
            return dict(state='refused', reason='fomo_handle_invalid')

        def build(get, private):
            page = get(f'{API}/v2/users/userHandle/{key}')
            uid = _opaque(page.get('id'), _USER_ID, private)
            name = _opaque(page.get('userHandle'), _HANDLE, private)
            if uid is None or handle_key(name) != key:
                return dict(state='unknown', reason='fomo_profile_unverified')
            profile = dict(user_id=uid, handle=name, display_name=_public_text(page.get('displayName'), 96, private),
                           followers=numeric(page.get('followers')), trades=numeric(page.get('numTrades')),
                           swaps=numeric(page.get('swapCount')), joined_at=_stamp(now, page.get('createdAt')))
            base = f'{API}/v2/users/{uid}'
            balances = get(base+'/balances')
            spotlight = get(base+'/spotlight')
            activity = get(_profile_activity_url(uid))
            # All identity-bearing rows must agree with the verified profile. Holds and returns are provider estimates.
            holdings = (_sample(balances.get('balances'), lambda row: _holding(row, uid, now, private), 200)
                        if balances.get('userId') in (None, uid) else None)
            if holdings is not None:
                holdings = [row for row in holdings if row['amount'] > 0]
                holdings.sort(key=lambda row: row['value_usd'] if row['value_usd'] is not None else -1, reverse=True)
            top = _sample(spotlight.get('bestTrades'), lambda row: _spotlight(row, uid, key, now, private), 5)
            posts = _sample(spotlight.get('bestComments'), lambda row: _spotlight(row, uid, key, now, private), 4)
            recent = _sample(activity.get('items'), lambda row: _feed_row(row, now, private, user_id=uid, handle=key), 50, scan=50)
            if recent is not None:
                theses = [row for row in recent if row['kind'] in ('thesis', 'perp_thesis')][:8]
                trades = [row for row in recent if row['kind'] not in ('thesis', 'perp_thesis')][:8]
                recent = [row for row in recent if row in theses or row in trades]
            return dict(state='known' if None not in (holdings, top, posts, recent) else 'partial', profile=profile,
                        holdings=holdings[:10] if holdings is not None else None, top_trades=top, top_theses=posts,
                        activity=recent, activity_more=(activity.get('hasNextPage') is True or
                                                        recent is not None and len(activity['items']) > len(recent)),
                        holdings_limited=isinstance(balances.get('balances'), list) and len(balances['balances']) > 10)

        return self._with_slot(lambda hint: self._invest_reads(now, build, local_hint=hint, pace_deadline=pace_deadline),
                               pace_deadline)

    def following_for_investor(self, now, *, known=(), pace_deadline=None):
        def build(get, private):
            rows = get(API+FOLLOWING).get('followingIds')
            ids = _sample(rows, lambda value: _opaque(value, _USER_ID, private), FOLLOW_MAX, scan=FOLLOW_MAX)
            if ids is None:
                return dict(state='unknown', reason='fomo_following_unverified')
            ids = list(dict.fromkeys(ids))
            missing = [uid for uid in ids if uid not in known]
            resolved = {}
            for uid in missing[:HANDLE_LOOKUPS]:
                # The captured app contract confirms one ID per query.
                users = get(f'{API}{USERS}?userIds={uid}').get('users')
                if not isinstance(users, list):
                    continue
                names = {handle for item in users[:FOLLOW_MAX] if isinstance(item, dict) and item.get('id') == uid
                         and (handle := _opaque(item.get('userHandle'), _HANDLE, private))}
                if len(names) == 1:
                    resolved[uid] = names.pop()
            return dict(state='known', follows=[dict(user_id=uid, handle=resolved.get(uid)) for uid in ids],
                        limited=len(rows) > FOLLOW_MAX or len(ids) != len(rows),
                        lookup_limited=len(missing) > HANDLE_LOOKUPS)

        return self._with_slot(lambda hint: self._invest_reads(now, build, local_hint=hint, pace_deadline=pace_deadline),
                               pace_deadline)

    def activity_for_investor(self, limit, now, *, pace_deadline=None):
        if type(limit) is not int or not 1 <= limit <= ACTIVITY_MAX:
            return dict(state='refused', reason='fomo_limit_invalid')

        def build(get, private):
            page = get(f'{API}{ACTIVITY}?limit={limit}')
            items = _sample(page.get('items'), lambda row: _feed_row(row, now, private), limit, scan=limit)
            if items is None:
                return dict(state='unknown', reason='fomo_activity_unavailable')
            return dict(state='known', activity=items,
                        limited=page.get('hasNextPage') is True or len(page['items']) != len(items))

        return self._with_slot(lambda hint: self._invest_reads(now, build, local_hint=hint, pace_deadline=pace_deadline),
                               pace_deadline)

    def trades_for_investor(self, user_id, mint, now, *, pace_deadline=None):
        """One trader's trades in one coin. Solana mints or EVM addresses; network is not sent by the provider route."""
        uid = _opaque(user_id, _USER_ID, ())
        if uid is None:
            return dict(state='refused', reason='fomo_user_invalid')
        if not (MINT.fullmatch(mint) if isinstance(mint, str) else None) and not (
                isinstance(mint, str) and EVM_ADDRESS.fullmatch(mint)):
            return dict(state='refused', reason='invalid_network_mint')
        mint = mint if MINT.fullmatch(mint) else mint.lower()

        def build(get, private):
            return trader_trades_from_doc(get(_trades_url(uid, mint)), uid, mint, now, private)

        return self._with_slot(lambda hint: self._invest_reads(now, build, local_hint=hint, pace_deadline=pace_deadline),
                               pace_deadline)

    def holders_for_investor(self, mint, network, now, *, pace_deadline=None):
        network = network_slug(network)
        if network not in NETWORKS:
            return dict(state='refused', reason='unsupported_network')
        mint = token_key(mint, network)
        if mint is None:
            return dict(state='refused', reason='invalid_network_mint')

        def build(get, private):
            rows = get(_holders_url(mint, NETWORKS[network]), raw=True)
            if not isinstance(rows, list) or len(rows) != 1:
                return dict(state='unknown', reason='fomo_holders_unavailable')
            return holders_from_doc(rows[0], mint, network, now, private)

        return self._with_slot(lambda hint: self._invest_reads(now, build, local_hint=hint, pace_deadline=pace_deadline),
                               pace_deadline)

    def read(self, mint, actor, epoch, now, *, network='solana'):
        if numeric(now) is None:
            return dict(state='unknown', reason='clock_unavailable')
        network = network_slug(network)
        if network not in NETWORKS:
            return dict(state='refused', reason='unsupported_network')
        mint = token_key(mint, network)
        if mint is None:
            return dict(state='refused', reason='invalid_network_mint')
        try:
            if not eligible(self.seal_path, actor, epoch, mint, now, network):
                return dict(state='refused', reason='rug_pass_required')
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            return dict(state='unknown', reason='rug_evidence_unavailable')
        return self._read_budgeted_board(mint, network)

    def _validated_board(self, mint, now, *, network='solana', fresh=None, local_hint=False):
        network = network_slug(network)
        if network not in NETWORKS:
            return dict(state='unknown', reason='unsupported_network')
        mint = token_key(mint, network)
        if mint is None:
            return dict(state='unknown', reason='invalid_network_mint')
        if numeric(now) is None:
            return dict(state='unknown', reason='clock_unavailable')
        return self._read_budgeted_board(mint, network, fresh=fresh, local_hint=local_hint)

    theses_for_order = _validated_board      # host order path only: call after the current network rug gate passes

    def theses_for_evidence(self, mint, now, *, network='solana', fresh=None, pace_deadline=None):
        """Full-look model input: force a provider read or use only a current cached board."""
        board = self._with_slot(lambda hint: self._validated_board(mint, now, network=network, fresh=fresh, local_hint=hint),
                               pace_deadline)
        if fresh is None:
            return board
        if board['state'] == 'known':
            return dict(board, read_state='fresh' if fresh else 'cached')
        return dict(board, read_state='rate_limited' if board['reason'] == 'rate_limited' else 'unavailable')

    def score_for_order(self, mint, now, *, network='solana'):
        data = self.theses_for_order(mint, now, network=network)
        if data['state'] != 'known':
            return None, None, data['reason']
        at = data['fetched_at']
        score = heat_score(heat_inputs(data['theses'], max(now, at)))
        return score, at, 'heat_inputs_incomplete' if score is None else None

    def _read_budgeted_board(self, mint, network, *, fresh=None, local_hint=False):
        if not self.lock.acquire(blocking=fresh is not False and not local_hint):
            return dict(state='unknown', reason='rate_limited')
        try:
            hit = self.cache.get((network, mint))
            wall_now = self.clock()
            if fresh is not True and hit is not None and 0 <= wall_now - hit['fetched_at'] < 60:
                return hit
            if fresh is False:
                return dict(state='unknown', reason='rate_limited')
            try:
                with open_budget(self.secret_path) as budget:
                    deadline = float(budget.read().strip() or 0)
                    if not math.isfinite(deadline) or deadline < 0:
                        return dict(state='unknown', reason='rate_budget_unavailable')
                    remaining = deadline - self.clock()
                    if remaining > 0:
                        return self._paced(deadline, max(remaining, self.next_read-self.timer()), local_hint=local_hint)
                    board = self._read_uncached(mint, network, budget, wall_now)
                    if fresh is True and board['state'] != 'known' and (provider_backoff := self.next_read - self.timer()) > 10:
                        return dict(state='unknown', reason='rate_limited', retry_after_s=math.ceil(provider_backoff))
                    return board
            except BlockingIOError:
                return dict(state='unknown', reason='rate_limited', retry_after_s=10)
            except (OSError, ValueError):
                return dict(state='unknown', reason='rate_budget_unavailable')
        finally:
            self.lock.release()

    def _read_uncached(self, mint, network, budget, wall_now):
        elapsed = self.timer()
        if elapsed < self.next_read:
            return dict(state='unknown', reason='rate_limited', retry_after_s=math.ceil(self.next_read - elapsed))
        self._reserve(budget)
        try:
            previous, refresh = read_secret(self.secret_path)
            access, rotated = self.session(wall_now, previous, refresh)
            if self.next_read - self.timer() > 10:
                self._reserve(budget, BACKOFF_S)
        except (OSError, ValueError):
            return dict(state='unknown', reason='session_unavailable')
        if not access:
            return dict(state='unknown', reason='session_unavailable')
        chain_id = NETWORKS[network]
        params = urlencode(dict(tokenAddress=mint, networkId=chain_id, limit=10, threshold=0))
        self._reserve(budget)
        status, data = self.request(THESES + '?' + params,
                                    {'authorization': 'Bearer ' + access, 'accept': 'application/json',
                                     'user-agent': BROWSER_UA,
                                     'origin': 'https://fomo.family', 'x-supported-chains': str(chain_id)})
        if status == 429:
            self._reserve(budget, BACKOFF_S)
        if status == 401:
            self.access_token = None
        envelope = data.get('responseObject') if isinstance(data, dict) else None
        items = envelope.get('items') if isinstance(envelope, dict) else None
        if status != 200 or not isinstance(items, list):
            return dict(state='unknown', reason='thesis_feed_unavailable')
        if envelope.get('networkId') is not None and str(envelope['networkId']) != str(chain_id):
            return dict(state='unknown', reason='mint_unverified')
        rows = []
        beyond_sample = 0
        for item in items[:10]:
            if not isinstance(item, dict) or token_key(item.get('tokenAddress'), network) != mint:
                continue
            claim = item.get('networkId')
            if claim is not None and str(claim) != str(chain_id):
                continue
            trade, comment = item.get('authorTrade'), item.get('comment')
            trade = trade if isinstance(trade, dict) else {}
            comment = comment if isinstance(comment, dict) else {}
            if not rows:
                beyond_sample = sum(value for key in ('olderThesis', 'newerThesis')
                                    if type(value := comment.get(key)) is int and value >= 0)
            private = (access, refresh, rotated)
            closed_at = trade.get('closedAt')
            pnl_field = 'percentageRealizedPnl' if closed_at else 'percentageUnrealizedPnl'
            size = numeric(trade.get('usdValue'))
            position = ('closed' if isinstance(closed_at, str) and closed_at else
                        'holding' if closed_at is None and ((size is not None and size > 0)
                                      or numeric(trade.get('percentageUnrealizedPnl')) is not None) else 'unknown')
            rows.append(dict(author=_text(item.get('userHandle') or item.get('displayName'), 100, private),
                             text=_text(comment.get('comment'), 400, private),
                             time=_text(item.get('createdAt'), 48, private), position_size_usd=size, position_state=position,
                             unrealized_pnl_usd=numeric(trade.get('unrealizedPnlUsd')),
                             realized_pnl_usd=numeric(trade.get('realizedPnlUsd')), pnl_pct=numeric(trade.get(pnl_field))))
        if items and not rows:
            return dict(state='unknown', reason='mint_unverified')
        out = dict(state='known', network=network, network_id=chain_id, mint=mint, fetched_at=self.clock(), theses=rows,
                   thesis_total=len(rows) + beyond_sample,
                   limited=len(items) >= 10 or len(rows) != len(items) or beyond_sample > 0,
                   note='Provider-reported position and thesis data.')
        if len(self.cache) >= 64 and (network, mint) not in self.cache:
            self.cache.pop(next(iter(self.cache)))
        self.cache[network, mint] = out
        return out


@lru_cache(maxsize=8)
def _reader(secret_path, seal_path):
    return Reader(secret_path, seal_path)


def reader_for_config(cfg):
    if cfg.get('role') not in ('scout', 'omo') or not cfg.get('fomo_env') or not cfg.get('desk_db'):
        return None
    return _reader(Path(cfg['fomo_env']).absolute(), seals.config_path(cfg, cfg['desk_db']).absolute())


def register(host):
    role = host.cfg.get('role')
    reader = reader_for_config(host.cfg)
    if reader is None:
        return

    def read(tools, mint, network='solana'):
        from .paper import role_of
        if role_of(tools) != role:
            return dict(state='refused', reason='fomo_seat_required')
        return reader.read(mint, tools.actor, tools.epoch, tools.clock(), network=network)

    def summary(tools, mint, network='solana'):
        data = read(tools, mint, network)
        if data['state'] != 'known':
            return data
        as_of = max(tools.clock(), data['fetched_at'])
        return dict(state='known', mint=data['mint'], network=data['network'], network_id=data['network_id'], fetched_at=data['fetched_at'], as_of=as_of,
                    limited=data['limited'], **heat_inputs(data['theses'], as_of))

    host.add_tool(NAME, 'Read provider-reported FOMO theses for an exact network and mint with a recent sealed rug pass; network defaults to solana.',
                  dict(mint={'type': 'string'}, network={'type': 'string'}), ['mint'], read)
    host.add_tool('fomo_heat_inputs', 'Summarize sampled FOMO theses after a verified rug pass: count, distinct authors, exposure, median P&L and recency.',
                  dict(mint={'type': 'string'}, network={'type': 'string'}), ['mint'], summary)
