"""Candlestick chart images for omo, host side: GeckoTerminal OHLCV for the exact pool, rendered to a small PNG.

One OHLCV read per coin (1m candles, last 240 min) feeds both panels: 1m for the last 60 min and 5m, resampled
here, for the last 4 h, each with volume bars. The current price and any stalk trigger/cancel levels are drawn.
Reads go through desk.market.net() (fixed host allowlist, per-host pacing, 429 backoff) and are cached for
CACHE_S. The image is evidence for shape only; numbers the model cites come from the text fields.
"""
import base64
import io
import math

from ..desk import chains as CH, gt_shared as GS, market

CACHE_S = 60
MAX_CANDLES = 240
MAX_FULL_LOOK = 8
MAX_STALK = 1
WIDTH_PX, HEIGHT_PX, DPI = 800, 450, 100
MAX_PNG_BYTES = 72_000   # base64 <= 96,000 chars: 8 images + text fit run_child's 1 MB stdin cap
_CACHE = {}


def _finite(*values):
    return all(type(v) in (int, float) and math.isfinite(v) for v in values)


def ohlcv(network, pool, mint, now, *, get=None):
    """Return (closed candles oldest first, cutoff, reason), cached by pool and token."""
    gecko = CH.gecko_network(network)
    if gecko is None:
        return None, None, 'chart_not_available_on_chain'
    if not CH.valid_address(pool) or '::' in pool:
        return None, None, 'bad_pool'
    if not CH.valid_address(mint):
        return None, None, 'bad_mint'
    key = (network, pool, mint)
    hit = _CACHE.get(key)
    if hit and 0 <= now - hit[1] < CACHE_S:
        return hit
    get = get or (lambda url: GS.get(url, market.net().get_tape, priority=GS.OMO_CHART))
    doc, why = get(f'https://api.geckoterminal.com/api/v2/networks/{gecko}/pools/{pool}/ohlcv/minute'
                   f'?aggregate=1&limit={MAX_CANDLES}&currency=usd&token=base')
    data = doc.get('data') if isinstance(doc, dict) else None
    attributes = data.get('attributes') if isinstance(data, dict) else None
    rows = attributes.get('ohlcv_list') if isinstance(attributes, dict) else None
    if not isinstance(rows, list):
        return None, None, why or 'ohlcv_unreadable'
    meta = doc.get('meta')
    base = meta.get('base') if isinstance(meta, dict) else None
    address = base.get('address') if isinstance(base, dict) else None
    if not CH.valid_address(address):
        return None, None, 'ohlcv_token_unknown'
    if not CH.same_address(address, mint):
        return None, None, 'ohlcv_token_mismatch'
    candles = sorted({int(r[0]): tuple(float(x) for x in r[:6]) for r in rows[:MAX_CANDLES * 2]
                      if isinstance(r, list) and len(r) >= 6 and _finite(*r[:6]) and r[2] >= r[3] >= 0
                      and r[0] + 60 <= now}.values())   # provider timestamps mark the start of the minute
    if len(candles) < 5:
        return None, None, 'ohlcv_too_few_candles'
    result = (candles, now, None)
    _CACHE[key] = result
    if len(_CACHE) > 256:   # ponytail: drop the oldest entry, a real LRU only if the candidate set grows
        _CACHE.pop(min(_CACHE, key=lambda k: _CACHE[k][1]))
    return result


def resample(candles, seconds):
    """Group 1m candles into buckets of `seconds` (oldest first)."""
    out = {}
    for ts, o, h, l, c, v in candles:
        key = int(ts) // seconds * seconds
        if key not in out:
            out[key] = [key, o, h, l, c, v]
        else:
            bar = out[key]
            bar[2], bar[3], bar[4], bar[5] = max(bar[2], h), min(bar[3], l), c, bar[5] + v
    return [tuple(bar) for _, bar in sorted(out.items())]


def render(candles, *, plt, price=None, levels=None, title=''):
    """PNG bytes: 1m/60m panel left, 5m/4h panel right, volume under each."""
    newest = candles[-1][0]
    panels = [('1m · 60m', [c for c in candles if c[0] > newest - 3600], 60),
              ('5m · 4h', [c for c in resample(candles, 300) if c[0] > newest - 4 * 3600], 300)]
    fig, axes = plt.subplots(2, 2, figsize=(WIDTH_PX / DPI, HEIGHT_PX / DPI), dpi=DPI, sharex='col',
                             gridspec_kw=dict(height_ratios=(3, 1), hspace=0.05, wspace=0.18))
    try:
        for col, (name, rows, width) in enumerate(panels):
            top, bottom = axes[0][col], axes[1][col]
            for ts, o, h, l, c, v in rows:
                color = '#26a69a' if c >= o else '#ef5350'
                top.vlines(ts, l, h, color=color, linewidth=0.8)
                top.bar(ts, max(abs(c - o), (h - l) * 0.01 or 1e-30), bottom=min(o, c), width=width * 0.7, color=color)
                bottom.bar(ts, v, width=width * 0.7, color=color)
            if _finite(price):
                top.axhline(price, color='#1e88e5', linewidth=0.8, linestyle='--')
            for label, value, color in levels or ():
                if _finite(value):
                    top.axhline(value, color=color, linewidth=0.9)
                    top.annotate(label, (rows[0][0] if rows else newest, value), fontsize=6, color=color, va='bottom')
            top.set_title(name, fontsize=8)
            top.tick_params(labelsize=6)
            bottom.tick_params(labelsize=6)
            top.ticklabel_format(axis='y', style='sci', scilimits=(-3, 4))
            bottom.set_xticks([])
        fig.suptitle(title, fontsize=8)
        buf = io.BytesIO()
        fig.savefig(buf, format='png', dpi=DPI)
        return buf.getvalue()
    finally:
        plt.close(fig)


def _levels(candidate):
    levels = []
    for key, label, color in (('trigger', 'trigger', '#43a047'), ('cancel', 'cancel', '#e53935')):
        cond = candidate.get(key) or (candidate.get('prior_verdict') or {}).get(key)
        if isinstance(cond, dict) and cond.get('kind') in ('price_below', 'price_above'):
            levels.append((f"{label} {cond['kind']}", cond.get('value'), color))
    return levels


def chart_for(candidate, now, *, get=None):
    """(chart dict for the package or None, receipt dict)."""
    network, pool = candidate.get('network'), candidate.get('pool') or (candidate.get('market') or {}).get('pool')
    try:
        import matplotlib
        matplotlib.use('Agg')
        from matplotlib import pyplot as plt

        candles, _, why = ohlcv(network, pool, candidate.get('mint'), now, get=get)
        if candles is None:
            return None, dict(state='unavailable', reason=why)
        price = (candidate.get('market') or {}).get('price_usd')
        png = render(candles, plt=plt, price=price if _finite(price) else candles[-1][4],
                     levels=_levels(candidate), title=f"{candidate.get('symbol')} {network}")
    except ImportError:
        return None, dict(state='unavailable', reason='matplotlib_unavailable')
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        return None, dict(state='unavailable', reason='render_' + type(exc).__name__)
    if len(png) > MAX_PNG_BYTES:
        return None, dict(state='unavailable', reason='png_too_large', bytes=len(png))
    age = max(0, round(now - candles[-1][0]))
    label = f"{candidate.get('symbol')} {network} chart: 1m/60m + 5m/4h, newest candle {age}s old"
    chart = dict(model_symbol=candidate.get('model_symbol'), symbol=candidate.get('symbol'), network=network,
                 label=label, media_type='image/png', data_b64=base64.b64encode(png).decode())
    return chart, dict(state='rendered', reason=None, data_age_s=age, bytes=len(png))


def charts_for(candidates, now, *, stalk=False, get=None):
    """(charts for the package, receipts keyed by candidate index). Required candidates first, then candidate order."""
    if get is None:
        return [], {i: dict(state='unavailable', reason='omo_chart_disabled_for_tape_budget') for i, _ in enumerate(candidates)}
    limit = MAX_STALK if stalk else MAX_FULL_LOOK
    order = sorted(range(len(candidates)), key=lambda i: (not candidates[i].get('required_verdict'),
                                                          candidates[i].get('source') != 'j7', i))
    charts, receipts, attempts = [], {}, 0
    for i in order:
        if attempts >= limit:   # caps provider reads, not just successful renders
            receipts[i] = dict(state='unavailable', reason='chart_limit')
            continue
        attempts += 1
        chart, receipts[i] = chart_for(candidates[i], now, get=get)
        if chart:
            charts.append(chart)
    return charts, receipts
