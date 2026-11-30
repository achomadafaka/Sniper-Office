"""Read-only exact-input Jupiter route quotes for Investor Omo."""

from contextlib import closing
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlencode

from ..public_quote_pace import PACE_S
from ..seat_tools import MAX_OUTPUT
from . import rugcheck as RC
from .invest_holders import _atomic


ENDPOINT = 'https://api.jup.ag/swap/v1/quote'
TOKEN_INFO = 'https://api.jup.ag/tokens/v2/search'
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
WAIT_S = 15
CHAIN_LOOKUP_S = 4  # Leave most of a cold quote's budget for Jupiter when the public RPC is slow.
MAX_ROUTE_LEGS = 12  # Four quotes must fit the bounded receipt and tool response.
_LABEL = re.compile(r'[A-Za-z0-9 &+_.-]{1,48}')
_VERIFIED_CACHE = 'invest_verified_token_decimals'
_LEGACY_CACHE = 'invest_jupiter_decimals'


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


def _json_response(page, url):
    raw = page.get('text')
    if (page.get('status') != 200 or page.get('url') != url or page.get('response_url') != url
            or not isinstance(raw, str) or len(raw.encode('utf-8')) > MAX_OUTPUT):
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def _response(page, url, mint, amount):
    data = _json_response(page, url)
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


def token_info(fetch, mint, *, deadline, clock=time.monotonic, sleep=time.sleep):
    """Read one exact mint through the same paced, no-redirect GET as quotes."""
    if RC._decode(mint) is None:
        return None, 'sell_quote_decimals_unavailable'
    url = TOKEN_INFO + '?' + urlencode({'query': mint})
    page, reason = _fetch(fetch, url, deadline, clock, sleep)
    if reason:
        return None, reason
    rows = _json_response(page, url)
    if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get('id') == mint:
        return rows[0], None
    return None, 'sell_quote_decimals_unavailable'


def token_decimals(fetch, mint, **options):
    info, reason = token_info(fetch, mint, **options)
    if info is None:
        return None, reason
    decimals = info.get('decimals')
    return (decimals, None) if type(decimals) is int and 0 <= decimals <= 255 else (None, 'sell_quote_decimals_unavailable')


def _cached_value(db, mint, table):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        return None
    row = db.execute(f'SELECT decimals FROM {table} WHERE mint=?', (mint,)).fetchone()
    if row is not None and type(row[0]) is int and 0 <= row[0] <= 255:
        return row[0]
    return None


def cached_decimals(path, mint, *, legacy=False):
    """Legacy rows are readable for conflict checks only."""
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=.2)) as db:
            return _cached_value(db, mint, _LEGACY_CACHE if legacy else _VERIFIED_CACHE)
    except (OSError, sqlite3.Error, ValueError):
        return None


def remember_decimals(path, mint, decimals):
    """Store on-chain decimals. Return a conflicting cached value, or the observed value on success or I/O failure."""
    try:
        with closing(sqlite3.connect(path, timeout=.2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for table in (_VERIFIED_CACHE, _LEGACY_CACHE):
                cached = _cached_value(db, mint, table)
                if cached is not None and cached != decimals:
                    return cached
            db.execute('''CREATE TABLE IF NOT EXISTS invest_verified_token_decimals(
                mint TEXT PRIMARY KEY NOT NULL,
                decimals INTEGER NOT NULL CHECK(typeof(decimals)='integer' AND decimals BETWEEN 0 AND 255))''')
            db.execute('INSERT INTO invest_verified_token_decimals VALUES(?,?) ON CONFLICT(mint) DO NOTHING',
                       (mint, decimals))
    except (OSError, sqlite3.Error):
        pass
    return decimals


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
