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
from contextlib import closing
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

from . import seals

NAME = 'fomo_theses'
ENV_KEY = 'FOMO_PRIVY_REFRESH_TOKEN'
APP_ID = 'cm6h485o300n3zj9yl6vpedq7'
BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36')
SESSIONS = 'https://auth.privy.io/api/v1/sessions'
THESES = 'https://prod-api.fomo.family/feed/token/thesis'
CHAIN = 1399811149
MINT = re.compile(r'[1-9A-HJ-NP-Za-km-z]{32,44}\Z')
SECRET = re.compile(r'[A-Za-z0-9._~+/=-]{1,4096}\Z')
MAX_AGE_S = 120


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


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


def eligible(path, actor, epoch, mint, now):
    """Require a recent sealed, exact-mint rug pass from this Scout and epoch."""
    with closing(seals.readonly(path)) as conn:
        for row in conn.execute('SELECT request_id,version,sha256,nonce,preimage FROM seals ORDER BY seq DESC LIMIT 128'):
            status, doc = seals.inspect_record(*row)
            if status['state'] != 'verified':
                continue
            request = doc['request']
            accepted_at = numeric(request.get('at'))
            if (accepted_at is not None and 0 <= now - accepted_at <= MAX_AGE_S
                    and request.get('kind') == 'order' and request.get('network_id') == 'solana'
                    and request.get('actor_id') == actor and request.get('epoch_id') == epoch
                    and request.get('mint') == mint and request.get('pool')):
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

    def read(self, mint, actor, epoch, now):
        if numeric(now) is None:
            return dict(state='unknown', reason='clock_unavailable')
        if not isinstance(mint, str) or not MINT.fullmatch(mint):
            return dict(state='refused', reason='invalid_solana_mint')
        try:
            if not eligible(self.seal_path, actor, epoch, mint, now):
                return dict(state='refused', reason='rug_pass_required')
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            return dict(state='unknown', reason='rug_evidence_unavailable')
        with self.lock:
            hit = self.cache.get(mint)
            wall_now = self.clock()
            if hit is not None and 0 <= wall_now - hit['fetched_at'] < 60:
                return hit
            elapsed = self.timer()
            if elapsed < self.next_read:
                return dict(state='unknown', reason='rate_limited', retry_after_s=math.ceil(self.next_read - elapsed))
            self.next_read = elapsed + 10
            try:
                previous, refresh = read_secret(self.secret_path)
                access, rotated = self.session(wall_now, previous, refresh)
            except (OSError, ValueError):
                return dict(state='unknown', reason='session_unavailable')
            if not access:
                return dict(state='unknown', reason='session_unavailable')
            params = urlencode(dict(tokenAddress=mint, networkId=CHAIN, limit=10, threshold=0))
            self.next_read = self.timer() + 10
            status, data = self.request(THESES + '?' + params,
                                        {'authorization': 'Bearer ' + access, 'accept': 'application/json',
                                         'user-agent': BROWSER_UA,
                                         'origin': 'https://fomo.family', 'x-supported-chains': str(CHAIN)})
            if status == 429:
                self.next_read = self.timer() + 60
            if status == 401:
                self.access_token = None
            envelope = data.get('responseObject') if isinstance(data, dict) else None
            items = envelope.get('items') if isinstance(envelope, dict) else None
            if status != 200 or not isinstance(items, list):
                return dict(state='unknown', reason='thesis_feed_unavailable')
            rows = []
            for item in items[:10]:
                if not isinstance(item, dict) or item.get('tokenAddress') != mint:
                    continue
                trade, comment = item.get('authorTrade'), item.get('comment')
                trade = trade if isinstance(trade, dict) else {}
                comment = comment if isinstance(comment, dict) else {}
                private = (access, refresh, rotated)
                rows.append(dict(author=_text(item.get('userHandle') or item.get('displayName'), 100, private),
                                 text=_text(comment.get('comment'), 400, private),
                                 time=_text(item.get('createdAt'), 48, private), position_size_usd=numeric(trade.get('usdValue')),
                                 unrealized_pnl_usd=numeric(trade.get('unrealizedPnlUsd')),
                                 realized_pnl_usd=numeric(trade.get('realizedPnlUsd'))))
            if items and not rows:
                return dict(state='unknown', reason='mint_unverified')
            out = dict(state='known', mint=mint, fetched_at=self.clock(), theses=rows,
                       limited=len(items) >= 10 or len(rows) != len(items), note='Provider-reported position and thesis data.')
            if len(self.cache) >= 64 and mint not in self.cache:
                self.cache.pop(next(iter(self.cache)))
            self.cache[mint] = out
            return out


def register(host):
    cfg = host.cfg
    if cfg.get('role') != 'scout' or not cfg.get('fomo_env') or not cfg.get('desk_db'):
        return
    reader = Reader(cfg['fomo_env'], seals.config_path(cfg, cfg['desk_db']))

    def read(tools, mint):
        from .paper import role_of
        if role_of(tools) != 'scout':
            return dict(state='refused', reason='scout_only')
        return reader.read(mint, tools.actor, tools.epoch, tools.clock())

    host.add_tool(NAME, 'Read provider-reported FOMO theses for an exact Solana mint with a recent sealed rug pass.',
                  dict(mint={'type': 'string'}), ['mint'], read)
