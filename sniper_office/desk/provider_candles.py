"""Exact-pool USD candles from GeckoTerminal for the floor's position charts, read-only.

The filler only marks a position from its fill onward, so a chart drawn from marks alone has nothing before the
entry. This reads the provider's OHLCV for the exact pool at the chart's timeframe, priced in USD for the
position's own token (either side of the pool), and returns closed candles only. Reads go through
desk.market.net() (host allowlist, pacing, 429 backoff) and are cached per pool, token and timeframe.
"""
import math

from . import chains as CH, gt_shared as GS, market

CACHE_S = 60
STALE_OK_S = 900
LIMIT = 300
PERIODS = {60: ('minute', 1), 300: ('minute', 5), 900: ('minute', 15), 3600: ('hour', 1), 14400: ('hour', 4)}
_CACHE = {}


def _finite(*values):
    return all(type(v) in (int, float) and math.isfinite(v) for v in values)


def pool_candles(network, pool, mint, tf, now, *, get=None):
    """([{t, o, h, l, c, v}] closed candles oldest first, reason). Reason is None when candles came back."""
    if tf not in PERIODS:
        return [], 'tf_unsupported'
    gecko = CH.gecko_network(network)
    if gecko is None:
        return [], 'chart_not_available_on_chain'
    if not (isinstance(pool, str) and CH.valid_address(pool) and isinstance(mint, str) and CH.valid_address(mint)):
        return [], 'bad_pool_or_mint'
    key = (network, pool, mint, tf)
    hit = _CACHE.get(key)
    if hit and 0 <= now - hit[2] < CACHE_S:
        return hit[0], hit[1]
    period, aggregate = PERIODS[tf]
    get = get or (lambda url: GS.get(url, market.net().get))
    doc, why = get(f'https://api.geckoterminal.com/api/v2/networks/{gecko}/pools/{pool}/ohlcv/{period}'
                   f'?aggregate={aggregate}&limit={LIMIT}&currency=usd&token={mint}')
    data = doc.get('data') if isinstance(doc, dict) else None
    attributes = data.get('attributes') if isinstance(data, dict) else None
    rows = attributes.get('ohlcv_list') if isinstance(attributes, dict) else None
    if not isinstance(rows, list):
        if hit and 0 <= now - hit[2] < STALE_OK_S and hit[0]:   # GeckoTerminal's limit is shared by every Office process: keep showing the last good read
            return hit[0], None
        return [], why or 'ohlcv_unreadable'
    meta = doc.get('meta') if isinstance(doc.get('meta'), dict) else {}
    sides = [(meta.get(side) or {}).get('address') for side in ('base', 'quote')]
    if not any(isinstance(a, str) and CH.same_address(a, mint) for a in sides):
        return [], 'ohlcv_token_mismatch'
    candles = sorted({int(r[0]): dict(t=int(r[0]), o=float(r[1]), h=float(r[2]), l=float(r[3]), c=float(r[4]), v=float(r[5]))
                      for r in rows[:LIMIT * 2]
                      if isinstance(r, list) and len(r) >= 6 and _finite(*r[:6]) and r[2] >= r[3] >= 0
                      and r[0] + tf <= now}.values(), key=lambda c: c['t'])   # closed periods only
    _CACHE[key] = (candles, None if candles else 'ohlcv_empty', now)
    if len(_CACHE) > 256:   # ponytail: drop the oldest entry; an LRU only if many charts are open at once
        _CACHE.pop(min(_CACHE, key=lambda k: _CACHE[k][2]))
    return candles, None if candles else 'ohlcv_empty'


def merge(provider, marks, tf):
    """Provider candles for every closed period they cover; mark candles only for periods the provider lacks."""
    have = {c['t'] for c in provider}
    return sorted([*provider, *(c for c in marks if c['t'] not in have)], key=lambda c: c['t'])
