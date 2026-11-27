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
"""Authorized, read-only FOMO thesis data adapted from omo 48a86f9."""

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
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler, Request

from ..markets.common import _NoRedirect as NoRedirect
from . import seals

NAME = 'fomo_theses'
ENV_KEY = 'FOMO_PRIVY_REFRESH_TOKEN'
APP_ID = 'cm6h485o300n3zj9yl6vpedq7'
BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36')
SESSIONS = 'https://auth.privy.io/api/v1/sessions'
THESES = 'https://prod-api.fomo.family/feed/token/thesis'
# FOMO public web client's spot network enum. Office uses bsc for its bnb slug.
NETWORKS = dict(solana=1399811149, bsc=56, base=8453, ethereum=1,
                monad=143, robinhood=4663, arc=5042, elysium=99901)
ALIASES = dict(bnb='bsc', eth='ethereum', robinhood_chain='robinhood')
EVM_ADDRESS = re.compile(r'0x[0-9a-fA-F]{40}\Z')
MINT = re.compile(r'[1-9A-HJ-NP-Za-km-z]{32,44}\Z')
SECRET = re.compile(r'[A-Za-z0-9._~+/=-]{1,4096}\Z')
MAX_AGE_S = 120


def fetch(url, headers, body=None):
    """One direct HTTPS request. Never include response bodies or headers in errors."""
    if not (url == SESSIONS and body is not None or url.startswith(THESES + '?') and body is None):
        return None, None
    opener = build_opener(ProxyHandler({}), NoRedirect())
    request = Request(url, headers=headers, data=json.dumps(body).encode() if body is not None else None)
    try:
        with opener.open(request, timeout=9) as response:
            raw = response.read(262145)
            return response.status, json.loads(raw) if len(raw) <= 262144 else None
    except HTTPError as exc:
        return exc.code, None
    except (OSError, ValueError):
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


class Reader:
    def __init__(self, secret_path, seal_path, *, request=fetch, clock=time.time, timer=time.monotonic):
        self.secret_path, self.seal_path = secret_path, seal_path
        self.request, self.clock, self.timer = request, clock, timer
        self.lock = Lock()
        self.next_read = -math.inf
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

    def _validated_board(self, mint, now, *, network='solana', fresh=None):
        network = network_slug(network)
        if network not in NETWORKS:
            return dict(state='unknown', reason='unsupported_network')
        mint = token_key(mint, network)
        if mint is None:
            return dict(state='unknown', reason='invalid_network_mint')
        if numeric(now) is None:
            return dict(state='unknown', reason='clock_unavailable')
        return self._read_budgeted_board(mint, network, fresh=fresh)

    theses_for_order = _validated_board      # host order path only: call after the current network rug gate passes

    def theses_for_evidence(self, mint, now, *, network='solana', fresh=None):
        """Full-look model input: force a provider read or use only a current cached board."""
        board = self._validated_board(mint, now, network=network, fresh=fresh)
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

    def _read_budgeted_board(self, mint, network, *, fresh=None):
        if not self.lock.acquire(blocking=fresh is not False):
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
                        return dict(state='unknown', reason='rate_limited', retry_after_s=math.ceil(remaining))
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
        self.next_read = elapsed + 10
        set_budget(budget, self.clock() + 10)
        try:
            previous, refresh = read_secret(self.secret_path)
            access, rotated = self.session(wall_now, previous, refresh)
            if self.next_read - self.timer() > 10:
                set_budget(budget, self.clock() + 60)
        except (OSError, ValueError):
            return dict(state='unknown', reason='session_unavailable')
        if not access:
            return dict(state='unknown', reason='session_unavailable')
        chain_id = NETWORKS[network]
        params = urlencode(dict(tokenAddress=mint, networkId=chain_id, limit=10, threshold=0))
        self.next_read = self.timer() + 10
        set_budget(budget, self.clock() + 10)
        status, data = self.request(THESES + '?' + params,
                                    {'authorization': 'Bearer ' + access, 'accept': 'application/json',
                                     'user-agent': BROWSER_UA,
                                     'origin': 'https://fomo.family', 'x-supported-chains': str(chain_id)})
        if status == 429:
            self.next_read = self.timer() + 60
            set_budget(budget, self.clock() + 60)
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
