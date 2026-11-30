"""Read-only exact-input Jupiter route quotes for Investor Omo."""

from decimal import Decimal, InvalidOperation
import json
import re
import time
from urllib.parse import urlencode

from ..public_quote_pace import PACE_S
from ..seat_tools import MAX_OUTPUT
from . import rugcheck as RC
from .invest_holders import _atomic


ENDPOINT = 'https://api.jup.ag/swap/v1/quote'
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
WAIT_S = 15
MAX_ROUTE_LEGS = 12  # Four quotes must fit the bounded receipt and tool response.
_LABEL = re.compile(r'[A-Za-z0-9 &+_.-]{1,48}')


def sizes(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 4:
        return None
    values = [Decimal(str(value)) for value in raw if type(value) in (int, float)]
    if len(values) != len(raw) or not all(value.is_finite() and 50 <= value <= 5000
                                        and value == value.quantize(Decimal('.01')) for value in values):
        return None
    return values if len(set(values)) == len(values) else None


def _impact(value):
    try:
        if isinstance(value, str) and len(value) <= 32 and (impact := Decimal(value)).is_finite() and abs(impact) <= 100:
            return value
    except InvalidOperation:
        pass
    return None


def _leg(raw):
    hop = raw.get('swapInfo') if isinstance(raw, dict) else None
    if not isinstance(hop, dict) or any(RC._decode(hop.get(key)) is None for key in ('ammKey', 'inputMint', 'outputMint')):
        return None
    label = hop.get('label')
    bps = raw.get('bps')
    return dict(pool=hop['ammKey'], input_mint=hop['inputMint'], output_mint=hop['outputMint'],
                label=label if isinstance(label, str) and _LABEL.fullmatch(label) else None,
                bps=bps if type(bps) is int and 0 < bps <= 10000 else None)


def _response(page, url, mint, amount):
    raw = page.get('text')
    if (page.get('status') != 200 or page.get('url') != url or page.get('response_url') != url
            or not isinstance(raw, str) or len(raw.encode('utf-8')) > MAX_OUTPUT):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(data, dict) or (data.get('inputMint'), data.get('outputMint'), data.get('swapMode')) != (mint, USDC, 'ExactIn')
            or _atomic(data.get('inAmount')) != amount or not (out := _atomic(data.get('outAmount')))
            or (impact := _impact(data.get('priceImpactPct'))) is None):
        return None
    plan = data.get('routePlan')
    if not isinstance(plan, list) or not 1 <= len(plan) <= MAX_ROUTE_LEGS:
        return None
    route = [_leg(item) for item in plan]
    if None in route:
        return None
    return dict(input_amount_atomic=str(amount), output_amount_atomic=str(out),
                expected_usdc=format((Decimal(out) / 10**6).normalize(), 'f'),
                price_impact_pct=impact, route=route)


def _fetch(fetch, url, deadline, clock, sleep):
    while clock() < deadline:
        page, error = fetch(url)
        refusal, status = page.get('proxy_refusal'), page.get('status')
        if status == 403 and refusal == 'quote_paced' and page.get('url') == page.get('response_url') == url:
            if clock() + PACE_S >= deadline:
                break
            sleep(PACE_S)
            continue
        if status == 429 or refusal == 'quote_provider_stop':
            return None, 'quote_provider_stop'
        if refusal or status in (401, 403) or error:
            return None, 'quote_endpoint_unavailable'
        return page, None
    return None, 'quote_local_deadline'


def read(fetch, mint, values, *, price, decimals, deadline, clock=time.monotonic, sleep=time.sleep, observed_clock=time.time):
    rows, failures = [], []
    price = Decimal(str(price))
    reason = None
    for size in values:
        amount = int(size * 10**decimals / price)
        if not 0 < amount < 2**64:
            failures.append(dict(requested_usd=float(size), reason='quote_amount_unavailable'))
            continue
        url = ENDPOINT + '?' + urlencode(dict(inputMint=mint, outputMint=USDC, amount=amount,
                                               swapMode='ExactIn', slippageBps=50))
        page, reason = _fetch(fetch, url, deadline, clock, sleep)
        if reason:
            break
        quote = _response(page, url, mint, amount)
        if quote is None:
            failures.append(dict(requested_usd=float(size), reason='quote_unavailable'))
        else:
            rows.append(dict(quote, requested_usd=float(size), fetched_at=observed_clock()))
    state = 'known' if len(rows) == len(values) else 'partial' if rows else 'unknown'
    return dict(state=state, reason=reason or ('quote_unavailable' if failures else None), quotes=rows,
                failed_sizes=failures, provider='jupiter_quote', unit_price_reference_usd=float(price),
                note='Sizing uses the timestamped reference price. Output is in USDC; price impact is reported by Jupiter.')
