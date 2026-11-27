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
LIMIT = 1000   # GeckoTerminal's maximum: 1m bars cover ~16 h, 1h bars ~41 days
# Every chart timeframe is built from one of two provider reads per pool, so switching timeframe never spends
# another request on GeckoTerminal's shared per-IP limit. ponytail: 15m spans ~16 h of 1m bars; a 15m read if longer holds matter.
PERIODS = {60: ('minute', 60), 300: ('minute', 60), 900: ('minute', 60), 3600: ('hour', 3600), 14400: ('hour', 3600)}
_CACHE = {}


def _finite(*values):
    return all(type(v) in (int, float) and math.isfinite(v) for v in values)


WAIT_S = 10.   # a chart click queues this long for its shared GeckoTerminal turn rather than failing at once


def _shared_get(url):
    return GS.get(url, market.net().get_tape, wait_s=WAIT_S, priority=GS.FLOOR_CHART)


def resample(candles, tf):
    """Group closed base candles (oldest first) into tf buckets: first open, max high, min low, last close, summed volume."""
    out = {}
    for c in candles:
        t = c['t'] // tf * tf
        b = out.get(t)
        out[t] = dict(c, t=t) if b is None else dict(b, h=max(b['h'], c['h']), l=min(b['l'], c['l']), c=c['c'], v=b['v'] + c['v'])
    return [out[t] for t in sorted(out)]


def pool_candles(network, pool, mint, tf, now, *, get=None):
    """([{t, o, h, l, c, v}] closed candles oldest first, reason). Reason is None when candles came back."""
    if tf not in PERIODS:
        return [], 'tf_unsupported'
    period, base = PERIODS[tf]
    got, why = _base_candles(network, pool, mint, period, base, now, get=get)
    return [c for c in resample(got, tf) if c['t'] + tf <= now][-300:], why


def _base_candles(network, pool, mint, period, base, now, *, get=None):
    gecko = CH.gecko_network(network)
    if gecko is None:
        return [], 'chart_not_available_on_chain'
    if not (isinstance(pool, str) and CH.valid_address(pool) and isinstance(mint, str) and CH.valid_address(mint)):
        return [], 'bad_pool_or_mint'
    key = (network, pool, mint, base)
    hit = _CACHE.get(key)
    if hit and 0 <= now - hit[2] < CACHE_S:
        return hit[0], hit[1]
    get = get or _shared_get
    doc, why = get(f'https://api.geckoterminal.com/api/v2/networks/{gecko}/pools/{pool}/ohlcv/{period}'
                   f'?aggregate=1&limit={LIMIT}&currency=usd&token={mint}')
    tf = base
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
