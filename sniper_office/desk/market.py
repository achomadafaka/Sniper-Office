"""Public, keyless market reads for the desk plug-in, host side: one DexScreener pair on any chain (the provider's claim, never a fill price) and GeckoTerminal's recent trades for a pool.
Transport is feed.py's: https, fixed host allowlist, no redirects, 2 MB cap, per-host pause and 429 backoff, shared by every seat in the process."""
from datetime import datetime
from threading import Lock
import time
from urllib.parse import quote

from . import chains as CH, feed as F

FETCH = F.http_fetch          # tests replace this
INTERVALS = dict(F.DEFAULTS['min_interval_s'])
TRADE_CAP = 300               # GeckoTerminal returns at most this many recent trades
_NET = None
_NET_LOCK = Lock()


class _MarketNet(F.Net):
    def __init__(self, fetch, clock, sleep, intervals):
        super().__init__(fetch, clock, sleep, intervals)
        self._gecko_lock = Lock()
        self._dex_lock = Lock()

    def get(self, url, body=None):
        key = self._key(url)
        if key == 'geckoterminal':
            return self._get_gecko(url, body, wait=True)
        if key == 'dexscreener':
            with self._dex_lock:
                return super().get(url, body)
        return super().get(url, body)

    def get_tape(self, url):
        if self._key(url) != 'geckoterminal':
            return None, 'host_not_allowed'
        return self._get_gecko(url, None, wait=False)

    def _get_gecko(self, url, body, *, wait):
        # The tape worker shares Net's cooldown with foreground Gecko metadata and discovery.
        if not self._gecko_lock.acquire(blocking=False):
            return None, 'geckoterminal_read_in_flight'
        try:
            key = 'geckoterminal'
            if not wait:
                now = self.clock()
                if now < self.stop_until.get(key, 0.):
                    return None, 'geckoterminal_process_cooldown'
                if now < self.next_ok.get(key, 0.):
                    return None, 'geckoterminal_process_pace'
            return super().get(url, body)
        finally:
            self._gecko_lock.release()


def net():
    global _NET
    with _NET_LOCK:
        if _NET is None:
            _NET = _MarketNet(lambda url, body=None: FETCH(url, body), time.time, time.sleep, INTERVALS)
    return _NET


def _addr_ok(chain, v):
    return bool(F.B58.fullmatch(v)) if chain == 'solana' else CH.valid_address(v)


def read_pairs(keys, *, get, clock=time.time):
    """Fetch exact pools in chain-specific batches. Only pool-less keys may resolve by mint."""
    groups = {}
    for chain, mint, pool in dict.fromkeys(keys):
        if (CH.valid_chain(chain) and isinstance(mint, str) and _addr_ok(chain, mint)
                and (pool is None or isinstance(pool, str) and _addr_ok(chain, pool))):
            groups.setdefault((chain, pool is not None), []).append((chain, mint, pool))
    out = {}
    for (chain, exact), group in groups.items():
        root = f'https://api.dexscreener.com/latest/dex/pairs/{chain}/' if exact else 'https://api.dexscreener.com/latest/dex/tokens/'
        for offset in range(0, len(group), 30):
            batch = group[offset:offset + 30]
            query = ','.join(dict.fromkeys(quote(pool if exact else mint, safe='') for _, mint, pool in batch))
            body, _ = get(root + query)
            at = clock()
            rows = body.get('pairs') if isinstance(body, dict) else None
            if not isinstance(rows, list):
                continue
            rows = [row for row in rows if isinstance(row, dict) and row.get('chainId') == chain
                    and isinstance(row.get('baseToken'), dict)
                    and isinstance(row.get('pairAddress'), str) and _addr_ok(chain, row['pairAddress'])]
            for key in batch:
                _, mint, pool = key
                if exact:
                    pair = next((row for row in rows if CH.same_address(row['pairAddress'], pool)
                                 and CH.same_address(row['baseToken'].get('address'), mint)), None)
                else:
                    pair = F.best_pair({'pairs': rows}, mint, chain)
                if pair is not None:
                    out[key] = F.snapshot(pair, at), at
    return out


def read_pair(mint=None, pool=None, chain='solana'):
    """(snapshot-or-None, fetched_at, why). By pool when given, else the deepest pool of the mint, on `chain` (a DexScreener chainId). The provider's claim at fetched_at."""
    if not CH.valid_chain(chain):
        return None, None, 'bad_chain'
    for v in (mint, pool):
        if v is not None and not (isinstance(v, str) and _addr_ok(chain, v)):
            return None, None, 'bad_address'
    if mint is None and pool is None:
        return None, None, 'mint_or_pool_required'
    n = net()
    if pool:
        doc, why = n.get('https://api.dexscreener.com/latest/dex/pairs/%s/%s' % (chain, pool))
        at = time.time()
        pairs = [p for p in (doc or {}).get('pairs') or [] if isinstance(p, dict) and p.get('chainId') == chain and CH.same_address(p.get('pairAddress'), pool)] if isinstance(doc, dict) else []
        pair = pairs[0] if pairs else None
        if pair is not None and mint and not CH.same_address((pair.get('baseToken') or {}).get('address'), mint):
            return None, at, 'mint_pool_mismatch'
    else:
        doc, why = n.get('https://api.dexscreener.com/latest/dex/tokens/' + mint)
        at = time.time()
        pair = F.best_pair(doc, mint, chain) if doc else None
    if pair is None:
        return None, at, why or 'pair_not_found'
    return F.snapshot(pair, at), at, None


def _ts(text):
    try:
        return datetime.fromisoformat(str(text).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def trades_window(pool, now, window_s=60, chain='solana'):
    """Trades of the last window_s seconds for a pool, from GeckoTerminal's recent-trades list. state known with counts and coverage, or unknown with a reason.
    covered is true only when the list reaches back past the window (or is not at its cap): a list full of newer trades proves nothing about the start of the window.
    The provider's trade time lags the chain by an unknown amount, so newest_trade_age_s is returned for the reader to judge."""
    if not (isinstance(pool, str) and _addr_ok(chain, pool)):
        return dict(state='unknown', reason='bad_address')
    gecko = CH.gecko_network(chain)
    if gecko is None:
        return dict(state='unknown', reason='trades_not_available_on_chain', source='geckoterminal:pool_trades')
    doc, why = net().get('https://api.geckoterminal.com/api/v2/networks/%s/pools/%s/trades' % (gecko, pool))
    at = time.time()
    rows = doc.get('data') if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return dict(state='unknown', reason=why or 'trades_unreadable', source='geckoterminal:pool_trades', fetched_at=at)
    stamps = []
    for r in rows:
        a = r.get('attributes') if isinstance(r, dict) else None
        t = _ts(a.get('block_timestamp')) if isinstance(a, dict) else None
        if t is not None and a.get('kind') in ('buy', 'sell'):
            stamps.append((t, a['kind'], F.num(a.get('volume_in_usd')) or 0.))
    inside = [s for s in stamps if now - window_s <= s[0] <= now + 5]
    covered = (len(rows) < TRADE_CAP and (bool(stamps) or not rows)) or bool(stamps) and min(s[0] for s in stamps) <= now - window_s
    return dict(state='known' if covered else 'unknown', reason=None if covered else 'list_does_not_reach_window_start',
                source='geckoterminal:pool_trades', fetched_at=at, window_s=window_s, trades_n=len(inside), buys_n=sum(s[1] == 'buy' for s in inside), sells_n=sum(s[1] == 'sell' for s in inside),
                volume_usd=round(sum(s[2] for s in inside), 2), newest_trade_age_s=round(now - max(s[0] for s in stamps)) if stamps else None, listed_n=len(rows))
