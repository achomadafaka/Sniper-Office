"""Live coin feed for the desk plug-in. A host process, never a seat: it finds new Solana pools from public sources, collects the evidence a hard filter needs, and writes one ticket per
pool into the Office's own desk db, in the schema desk/paper.py reads (table desk_tickets), so feed_list / sheet_read / paper_order work with no other project running.

    python3 -m sniper_office.desk.feed --config feed.json [--once]

Read-only and keyless by default: https GET/POST to a fixed host allowlist, no redirects, bounded bodies, 429 backoff per host. The optional research RPC (url in an env file named by
config research_env_file, key MEMECOIN_RESEARCH_HELIUS_RPC_URL) is used for six read-only methods only; its url is never logged or stored.

Every check row carries value, source, provider, fetched_at and the provider's claim. A check whose data is unknown is recorded status 'unknown' with a reason, never assumed to pass.
Verdict, ported from the source project's hard filter (hf2 + intake bounds): a kill on any check => SKIP; an unknown MANDATORY check (market_data, token_safety, sell_probe, liquidity,
mcap) or an unknown required-collected check (chart, holders) => SKIP; otherwise PASS. Unknown soft checks (lp, dump_group) never refuse; a kill from any of them does. Once the cluster check has run, a top funder over top_funder_kill_pct (25) is a kill (an unresolved cluster too, only with cluster_unresolved_kills, off by default); top10 kills at holders_top10_kill_pct (50). lp and cluster are ported in rugcheck.py (cluster runs last, only when every other check passes).
Dropped, because they need the source project's private tape: dump_group, mayhem flag, 60 s chart prints, pumpswap pool-math sell probe (replaced by a public route quote round trip)."""
import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from ..markets.common import _NoRedirect
from . import chains as CH
from . import gt_shared as GS
from . import launchpad_curve as LC
from . import omo as OMO
from . import rugcheck as RC
from . import seals as SL
from .rugcheck import WSOL, check

log = logging.getLogger('desk.feed')
TOKEN_2022 = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
B58 = re.compile(r'[1-9A-HJ-NP-Za-km-z]{32,44}')
HOSTS = {'api.dexscreener.com': 'dexscreener', 'api.geckoterminal.com': 'geckoterminal',
         'lite-api.jup.ag': 'jupiter', 'api.honeypot.is': 'honeypot', 'api.gopluslabs.io': 'goplus', 'four.meme': 'four_meme'}
RPC_METHODS = ('getAccountInfo', 'getMultipleAccounts', 'getTokenLargestAccounts', 'getTokenSupply', 'getSignaturesForAddress', 'getTransaction')
MAX_BODY = 2_000_000
DEFAULTS = dict(desk_db='desk.db', interval_s=60., max_new_per_cycle=15, retry_unknown_s=300., retention_days=7., max_rows=20000, probe_sol=0.1,
                mcap_safety=[5000., 50_000_000.], liq_min_quote_sol=10., round_trip_loss_pct_max=8., max_pair_age_s=86400., min_prints_m5=2, holders_top10_kill_pct=50., top_funder_kill_pct=25., cluster_unresolved_kills=False, cluster_deadline_s=12., cluster_workers=8, min_interval_s=dict(dexscreener=1., geckoterminal=2.5, jupiter=1.2, rpc=0.2, honeypot=2.5))
SCHEMA = '''
CREATE TABLE IF NOT EXISTS desk_tickets(id INTEGER PRIMARY KEY, ticket_id TEXT NOT NULL, network_id TEXT NOT NULL, mint TEXT NOT NULL, pool TEXT, stage TEXT NOT NULL, verdict TEXT NOT NULL,
  reason TEXT NOT NULL, ts TEXT NOT NULL, inputs_json TEXT NOT NULL, UNIQUE(ticket_id, stage));
CREATE INDEX IF NOT EXISTS desk_tickets_ts ON desk_tickets(ts);
CREATE TABLE IF NOT EXISTS feed_seen(mint TEXT PRIMARY KEY, first_seen REAL NOT NULL, source TEXT NOT NULL, claim_json TEXT NOT NULL, ticketed INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS feed_seen_first ON feed_seen(first_seen);
'''


def finite(v):
    return type(v) in (int, float) and math.isfinite(v)


def num(v):
    """A provider number (they send strings too) as a finite float, or None."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if type(v) is not bool and math.isfinite(f) else None


RESERVE_GAP_MAX = 0.20   # a DexScreener price further than this from its own pool's reserves is a stale last-trade claim


def constant_product(pair):
    """A pool whose price is quote reserve / base reserve: PumpSwap, any v2 pool, Raydium AMM/CPMM. Concentrated-liquidity
    (v3/v4, CLMM, DLMM) and bonding-curve pools hold reserves that do not give the price, so they are never corrected."""
    dex = str(pair.get('dexId') or '').lower()
    labels = {str(x).lower() for x in (pair.get('labels') or [])}
    if labels & {'v3', 'v4', 'clmm', 'dlmm', 'dyn', 'dyn2'}:
        return False
    return dex == 'pumpswap' or 'v2' in labels or (dex == 'raydium' and bool(labels & {'amm', 'cpmm'}))


def reserve_checked_price(pair):
    """(price_usd, basis, provider_price_usd) for a DexScreener pair. On a constant-product pool whose provider price is
    more than RESERVE_GAP_MAX from quote/base reserves, the reserves are what the pool would actually pay: price from
    them (basis 'reserves'). Anything else keeps the provider price (basis 'provider'); None when it is missing."""
    price, native = num(pair.get('priceUsd')), num(pair.get('priceNative'))
    if price is None or price <= 0:
        return None, None, None
    liquidity = pair.get('liquidity') if isinstance(pair.get('liquidity'), dict) else {}
    base, quote = num(liquidity.get('base')), num(liquidity.get('quote'))
    if not (constant_product(pair) and native and native > 0 and base and base > 0 and quote is not None and quote >= 0):
        return price, 'provider', price
    implied = quote / base
    if abs(native / implied - 1) <= RESERVE_GAP_MAX if implied > 0 else False:
        return price, 'provider', price
    return implied * (price / native), 'reserves', price


# ---- http ---------------------------------------------------------------------------------------------------------------------------------------------------------------

_OPENER = urllib.request.build_opener(_NoRedirect)


def http_fetch(url, body=None):
    """(status, parsed json or None, retry_after_s). https only; a redirect is a failure; at most MAX_BODY bytes."""
    if urllib.parse.urlsplit(url).scheme != 'https':
        return None, None, None
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers={'User-Agent': 'sniper-office-desk/1', 'Content-Type': 'application/json', 'Accept': 'application/json'})
    try:
        timeout = 3 if req.host in ('api.honeypot.is', 'api.gopluslabs.io', 'four.meme') or (
            req.host == 'api.geckoterminal.com' and req.selector.endswith('/info')) else 10
        with _OPENER.open(req, timeout=timeout) as r:
            raw = r.read(MAX_BODY + 1)
            return (r.status, json.loads(raw), None) if len(raw) <= MAX_BODY else (r.status, None, None)
    except urllib.error.HTTPError as exc:
        retry = exc.headers.get('Retry-After') if exc.headers else None
        return exc.code, None, num(retry)
    except (OSError, ValueError):
        return None, None, None


class Net:
    """Fetch with a per-host pause between calls and a 429 backoff. Answers (doc or None, why or None); never raises."""
    def __init__(self, fetch, clock, sleep, intervals, rpc_url=None):
        self.fetch, self.clock, self.sleep, self.intervals, self.rpc_url = fetch, clock, sleep, intervals, rpc_url
        self.next_ok, self.stop_until = {}, {}
        self.rpc_host = urllib.parse.urlsplit(rpc_url).hostname if rpc_url else None

    def _key(self, url):
        host = urllib.parse.urlsplit(url).hostname
        return HOSTS.get(host) or ('rpc' if host and host == self.rpc_host else None)

    def get(self, url, body=None):
        key = self._key(url)
        if key is None:
            return None, 'host_not_allowed'
        if key == 'geckoterminal':
            if body is not None:
                return None, 'host_not_allowed'
            doc, why, _, cached = self.read_gecko(url)
            return doc, None if cached else why
        now = self.clock()
        if now < self.stop_until.get(key, 0.):
            return None, 'rate_limited'
        wait = self.next_ok.get(key, 0.) - now
        if wait > 0:
            self.sleep(wait)
        status, doc, retry = self.fetch(url, body)
        at = self.clock()
        self.next_ok[key] = at + self.intervals.get(key, 1.)
        if status == 429:
            self.stop_until[key] = at + min(max(retry or 60., 5.), 300.)
            return None, 'rate_limited'
        if status != 200 or doc is None:
            return None, 'http_%s' % status if status else 'unreachable'
        return doc, None

    def _gecko_fetch(self, url):
        """Raw transport for a request already admitted by gt_shared."""
        status, body, _ = self.fetch(url, None)
        if status == 429:
            return None, 'rate_limited'
        if status != 200 or body is None:
            return None, f'http_{status}' if status else 'unreachable'
        return body, None

    def read_gecko(self, url, **options):
        return GS.read(url, self._gecko_fetch, clock=self.clock, sleep=self.sleep, **options)

    def rpc(self, method, params):
        if self.rpc_url is None:
            return None, 'rpc_unconfigured'
        if method not in RPC_METHODS:
            raise ValueError('rpc_method_not_read_only')
        doc, why = self.get(self.rpc_url, dict(jsonrpc='2.0', id=1, method=method, params=params))
        if why:
            return None, why
        if not isinstance(doc, dict) or 'result' not in doc or doc.get('error'):
            return None, 'rpc_error'
        return doc['result'], None


def rpc_url_from(env_file):
    """The research RPC url from an env file (KEY=value lines), https only; None when unset or unreadable."""
    try:
        for line in Path(env_file).read_text().splitlines():
            key, sep, value = line.strip().partition('=')
            if sep and key.strip() == 'MEMECOIN_RESEARCH_HELIUS_RPC_URL':
                value = value.strip().strip('\'"')
                return value if urllib.parse.urlsplit(value).scheme == 'https' else None
    except (OSError, TypeError):
        pass
    return None


# ---- discovery ----------------------------------------------------------------------------------------------------------------------------------------------------------

def gecko_observation(net, url, clock, **options):
    if read := getattr(net, 'read_gecko', None):
        return read(url, **options)
    doc, why = net.get(url)
    return doc, why, clock(), False


def discover(net, clock):
    """New-token candidates [(mint, source, claim)] from the public sources. A source that fails contributes nothing; its reason is returned for the log."""
    found, notes = {}, {}
    for name, url in (('dexscreener:token-profiles', 'https://api.dexscreener.com/token-profiles/latest/v1'), ('dexscreener:token-boosts', 'https://api.dexscreener.com/token-boosts/latest/v1')):
        doc, why = net.get(url)
        at = clock()
        notes[name] = why or 'ok'
        for row in doc if isinstance(doc, list) else []:
            if isinstance(row, dict) and row.get('chainId') == 'solana' and isinstance(row.get('tokenAddress'), str) and B58.fullmatch(row['tokenAddress']):
                found.setdefault(row['tokenAddress'], (name, dict(fetched_at=at, url=url, claim=dict(chainId='solana', tokenAddress=row['tokenAddress']))))
    url = 'https://api.geckoterminal.com/api/v2/networks/solana/new_pools'
    doc, why, at, cached = gecko_observation(net, url, clock, wait_s=GS.DISCOVERY_WAIT_S, stale_s=180)
    age = max(0., clock() - at) if at is not None else None
    notes['geckoterminal:new_pools'] = why or 'ok'
    for row in (doc or {}).get('data', []) if isinstance(doc, dict) else []:
        try:
            base = row['relationships']['base_token']['data']['id']
            attrs = row['attributes']
            mint = base.split('_', 1)[1]
            if base.startswith('solana_') and B58.fullmatch(mint):
                found.setdefault(mint, ('geckoterminal:new_pools', dict(fetched_at=at, age_s=age, cached=cached, url=url,
                                 claim=dict(pool=attrs.get('address'), pool_created_at=attrs.get('pool_created_at')))))
        except (KeyError, TypeError, IndexError, AttributeError):
            continue
    return [(m, s, c) for m, (s, c) in found.items()], notes


# ---- evidence -----------------------------------------------------------------------------------------------------------------------------------------------------------

def best_pair(doc, mint, chain='solana'):
    """The deepest pair of `mint` on `chain` (DexScreener chainId). Solana pair addresses must be base58; other chains' are any plain address, EVM compared case-insensitively."""
    ok = (lambda a: isinstance(a, str) and B58.fullmatch(a)) if chain == 'solana' else CH.valid_address
    pairs = [p for p in (doc.get('pairs') or []) if isinstance(p, dict) and p.get('chainId') == chain and CH.same_address((p.get('baseToken') or {}).get('address'), mint) and ok(p.get('pairAddress'))] if isinstance(doc, dict) else []
    return max(pairs, key=lambda p: num((p.get('liquidity') or {}).get('usd')) or 0., default=None)


def snapshot(pair, now=None):
    """The provider's numbers for one pair, as received: run-up (priceChange), volume, txns, reserves, liquidity, age, fdv/mcap. A missing window stays None, never zero."""
    g = lambda d, k: d.get(k) if isinstance(d, dict) else None
    windows = ('m5', 'h1', 'h6', 'h24')
    txns = pair.get('txns') if isinstance(pair.get('txns'), dict) else {}
    liq = pair.get('liquidity') if isinstance(pair.get('liquidity'), dict) else {}
    created = num(pair.get('pairCreatedAt'))
    return dict(dex=pair.get('dexId'), pair=pair.get('pairAddress'), price_usd=num(pair.get('priceUsd')), price_native=num(pair.get('priceNative')),
                run_up_pct={w: num(g(pair.get('priceChange'), w)) for w in windows}, volume_usd={w: num(g(pair.get('volume'), w)) for w in windows},
                txns={w: dict(buys=num(g(txns.get(w), 'buys')), sells=num(g(txns.get(w), 'sells'))) for w in windows},
                reserves=dict(base=num(liq.get('base')), quote=num(liq.get('quote')), base_token=(pair.get('baseToken') or {}).get('address'), quote_token=(pair.get('quoteToken') or {}).get('address'),
                              quote_symbol=(pair.get('quoteToken') or {}).get('symbol')),
                liquidity_usd=num(liq.get('usd')), pair_created_at_ms=created, pair_age_s=None if created is None or now is None else round(now - created / 1000.),
                fdv_usd=num(pair.get('fdv')), market_cap_usd=num(pair.get('marketCap')), listed_links=listed_links(pair))


def listed_links(pair):
    """Website and social URLs the provider lists for the pair: untrusted claims, http(s) only, at most 10. None when the provider lists no info block."""
    info = pair.get('info')
    if not isinstance(info, dict):
        return None
    out = []
    for kind, rows in (('website', info.get('websites')), ('social', info.get('socials'))):
        for row in rows if isinstance(rows, list) else ():
            url = row.get('url') if isinstance(row, dict) else None
            if isinstance(url, str) and url.startswith(('https://', 'http://')) and len(url) <= 300:
                out.append(dict(kind=kind, label=str(row.get('label') or row.get('type') or '')[:40], url=url))
    return out[:10]


def four_meme_presence(mint, get):
    """Read the same unauthenticated token detail as the public Four.Meme page."""
    if not isinstance(mint, str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}', mint):
        return None, 'token_identity_unavailable'
    doc, why = get('https://four.meme/meme-api/v1/private/token/get/v2?address=' + mint.lower())
    if not isinstance(doc, dict) or doc.get('code') != 0:
        return None, why or 'metadata_unavailable'
    row = doc.get('data')
    if row is None:
        return None, 'token_record_missing'
    if not isinstance(row, dict) or not CH.same_address(row.get('address'), mint):
        return None, 'token_identity_unavailable'
    links = listed_links(dict(info=dict(websites=[dict(url=row.get('webUrl'))],
                                        socials=[dict(type=label, url=row.get(key)) for label, key in
                                                 (('twitter', 'twitterUrl'), ('telegram', 'telegramUrl'))])))
    return links, 'known'


def public_presence(snapshot, mint, network, *, net=None, gecko_priority=GS.ORDER_INFO):
    """Public profile claims for this exact token. Metadata is a bounded fallback."""
    snapshot = snapshot or {}
    links = snapshot.get('listed_links')
    sources = {'dexscreener': 'known' if isinstance(links, list) else 'info_missing'}
    gecko = CH.gecko_network(network)
    if not links and net is not None and gecko and CH.valid_address(mint):
        url = 'https://api.geckoterminal.com/api/v2/networks/%s/tokens/%s/info' % (gecko, urllib.parse.quote(mint, safe=''))
        order_time = gecko_priority == GS.ORDER_INFO
        doc, why, _, _ = gecko_observation(net, url, time.time, priority=gecko_priority,
                                            fresh_s=0 if order_time else 30, stale_s=0, wait_s=3. if order_time else 0.)
        row = doc.get('data') if isinstance(doc, dict) else None
        attrs = row.get('attributes') if isinstance(row, dict) else None
        if isinstance(attrs, dict) and CH.same_address(attrs.get('address'), mint):
            websites = attrs.get('websites')
            profiles = [dict(url=url) for url in websites[:10]] if isinstance(websites, list) else []
            socials = []
            for key, host in (('twitter_handle', 'x.com'), ('telegram_handle', 't.me')):
                handle = attrs.get(key)
                if isinstance(handle, str) and re.fullmatch(r'[A-Za-z0-9_]{1,64}', handle):
                    socials.append(dict(url='https://' + host + '/' + handle))
            links = listed_links(dict(info=dict(websites=profiles, socials=socials)))
            sources['geckoterminal_token_info'] = 'known'
        else:
            links = None
            sources['geckoterminal_token_info'] = why or 'token_identity_unavailable'
    if not links and net is not None and network == 'bsc':
        four_links, state = four_meme_presence(mint, net.get)
        sources['four_meme_token_info'] = state
        if four_links is not None:
            links = four_links
    presence = dict(listed_links=links, presence_state='known' if isinstance(links, list) else 'unknown',
                    presence_sources=sources)
    if network == 'solana' and isinstance(mint, str) and B58.fullmatch(mint) and snapshot.get('dex') in ('pumpfun', 'pumpswap') and mint.endswith('pump'):
        # Listing provenance has no bearing on the project presence gate.
        presence['launchpad_url'] = 'https://pump.fun/coin/' + mint
    return presence


def market_checks(pair, now, cfg, at, *, src='dexscreener:pairs'):
    """Market data, liquidity, cap, chart and flow from one exact pair observation."""
    claim = {k: pair.get(k) for k in ('dexId', 'pairAddress', 'priceUsd', 'marketCap', 'fdv', 'pairCreatedAt', 'liquidity', 'txns', 'quoteToken')}
    price = num(pair.get('priceUsd'))
    checks = dict(market_data=check('pass' if price and price > 0 else 'unknown', 'price_present' if price and price > 0 else 'price_missing', src, at, price_usd=price, provider_claim=claim))
    liq, quote = pair.get('liquidity') or {}, pair.get('quoteToken') or {}
    sol = num(liq.get('quote')) if quote.get('address') == WSOL else None
    if sol is None:
        checks['liquidity'] = check('unknown', 'quote_sol_unknown' if quote.get('address') != WSOL else 'liquidity_missing', src, at, quote_token=quote.get('address'), liquidity_usd=num(liq.get('usd')))
    else:
        low = sol < cfg['liq_min_quote_sol']
        checks['liquidity'] = check('kill' if low else 'pass', 'liq_min' if low else 'liq_ok', src, at, quote_sol=sol, min_quote_sol=cfg['liq_min_quote_sol'], liquidity_usd=num(liq.get('usd')))
    cap = num(pair.get('marketCap')) or num(pair.get('fdv'))
    lo, hi = cfg['mcap_safety']
    if cap is None:
        checks['mcap'] = check('unknown', 'mcap_missing', src, at)
    else:
        out = not lo <= cap <= hi
        checks['mcap'] = check('kill' if out else 'pass', 'mcap_safety' if out else 'mcap_ok', src, at, mcap_usd=cap, band=[lo, hi], basis='marketCap' if num(pair.get('marketCap')) else 'fdv')
    created = num(pair.get('pairCreatedAt'))
    txns = (pair.get('txns') or {}).get('m5')
    if created is None or not isinstance(txns, dict):
        checks['chart'] = check('unknown', 'age_or_activity_unknown', src, at, pair_created_at_ms=created)
    else:
        age = now - created / 1000.
        use_omo_age = cfg.get('omo_newborn_fade') is True
        price_change = pair.get('priceChange')
        change = num(price_change.get('h1')) if use_omo_age and isinstance(price_change, dict) else None
        fade = use_omo_age and OMO.newborn_fading(age / 3600, change or 0.)
        max_age = None if use_omo_age else cfg['max_pair_age_s']
        old = max_age is not None and age > max_age
        b5, s5 = num(txns.get('buys')), num(txns.get('sells'))
        prints = None if b5 is None or s5 is None else b5 + s5   # a missing count is unknown, never 0 (a provider 0 stays 0)
        # Sniper's chart rule: fewer than 2 recent prints is an unknown chart (chart_60s_prints_lt_2), never a pass; here the window is the provider's m5 count
        quiet = prints is not None and prints < cfg['min_prints_m5']
        status, reason = (
            ('kill', 'not_newborn_fade') if fade else
            ('unknown', 'm5_txns_missing') if prints is None else
            ('kill', 'pair_too_old') if old else
            ('unknown', 'chart_prints_lt_2') if quiet else ('pass', 'age_and_activity_present')
        )
        checks['chart'] = check(status, reason, src, at, age_s=round(age), max_age_s=max_age,
                                txns_m5=txns, prints_m5=prints, min_prints_m5=cfg['min_prints_m5'])
        if use_omo_age:
            checks['chart']['chg1h_pct'] = change
    buys, sells = (num(txns.get(k)) if isinstance(txns, dict) else None for k in ('buys', 'sells'))
    if buys is not None and sells is not None and buys >= 20 and sells == 0:
        checks['flow'] = check('kill', 'buys_without_sells', src, at, buys_m5=buys, sells_m5=sells)
    else:
        checks['flow'] = check('pass' if buys is not None and sells is not None else 'unknown', 'flow_m5_present' if buys is not None and sells is not None else 'flow_unknown', src, at, buys_m5=buys, sells_m5=sells)
    return checks


def token_checks(net, clock, mint, pool, kill_pct=60.):
    """token_safety (mint + freeze authority, transfer hook) and holders (top 10 share), from the research RPC. No RPC => both unknown."""
    src = 'rpc:getAccountInfo'
    res, why = net.rpc('getAccountInfo', [mint, dict(encoding='jsonParsed')])
    at = clock()
    value = (res or {}).get('value') if isinstance(res, dict) else None
    info = (((value or {}).get('data') or {}).get('parsed') or {}).get('info') if isinstance(value, dict) and isinstance((value.get('data')), dict) else None
    if not isinstance(info, dict):
        reason = why or 'mint_unreadable'
        return dict(token_safety=check('unknown', reason, src, at), holders=check('unknown', reason, 'rpc', at))
    open_ = lambda key: 'closed' if info.get(key) is None else 'open'
    hooks = [e for e in info.get('extensions') or [] if isinstance(e, dict) and e.get('extension') == 'transferHook' and ((e.get('state') or {}).get('programId'))]
    safety = dict(authority_mint=open_('mintAuthority'), authority_freeze=open_('freezeAuthority'), transfer_hook=hooks[0]['state']['programId'] if hooks else None, supply_atomic=str(info.get('supply')), decimals=info.get('decimals'),
                  owner_program=value.get('owner'), mint_context_slot=(res.get('context') or {}).get('slot'))
    bad = safety['authority_mint'] == 'open' or safety['authority_freeze'] == 'open' or hooks
    reason = 'mint_authority_open' if safety['authority_mint'] == 'open' else 'freeze_authority_open' if safety['authority_freeze'] == 'open' else 'transfer_hook' if hooks else 'mint_read'
    token = check('kill' if bad else 'pass', reason, src, at, **safety)
    return dict(token_safety=token, holders=holders_check(net, clock, mint, pool, info, kill_pct))


def holders_check(net, clock, mint, pool, info, kill_pct=60.):
    src = 'rpc:getTokenLargestAccounts'
    res, why = net.rpc('getTokenLargestAccounts', [mint])
    at = clock()
    rows = (res or {}).get('value') if isinstance(res, dict) else None
    supply = num(info.get('supply'))
    if not isinstance(rows, list) or not rows or not supply or supply <= 0:
        return check('unknown', why or 'largest_accounts_unreadable', src, at)
    accounts = [r.get('address') for r in rows[:20] if isinstance(r, dict)]
    amounts = [int(r['amount']) if isinstance(r.get('amount'), str) and r['amount'].isdigit() else None for r in rows[:20] if isinstance(r, dict)]
    owners, why = net.rpc('getMultipleAccounts', [accounts, dict(encoding='jsonParsed')])
    vals = (owners or {}).get('value') if isinstance(owners, dict) else None
    if not isinstance(vals, list) or len(vals) != len(accounts) or None in amounts:
        return check('unknown', why or 'owners_unreadable', src, at)
    who = []
    for v in vals:
        owner = ((((v or {}).get('data') or {}).get('parsed') or {}).get('info') or {}).get('owner') if isinstance(v, dict) and isinstance(v.get('data'), dict) else None
        if owner is None:
            return check('unknown', 'owner_unresolved', src, at)
        who.append(owner)
    excluded, why = RC.owner_exclusions(net, [o for o in set(who) if o != pool])    # program-owned (pool and curve authorities) and the incinerator are not holders
    if excluded is None:
        return check('unknown', why, 'rpc:getMultipleAccounts', clock())
    held = {}
    for owner, amount in zip(who, amounts):
        if owner != pool and excluded[owner] is None:    # the pool's own vault is not a holder
            held[owner] = held.get(owner, 0) + amount
    top10 = sum(sorted(held.values(), reverse=True)[:10]) / supply * 100.
    raw10 = sum(sorted(amounts, reverse=True)[:10]) / supply * 100.     # every account, pool vault included: what a creator-seeded pool looks like
    facts = dict(top10_pct=round(top10, 4), top10_incl_pool_pct=round(raw10, 4), creator_pct=None, exclusions_verified=len(held) < len(accounts), excluded_owner=pool, accounts_read=len(accounts),
                 excluded_program_owned=sorted(o for o, e in excluded.items() if e), _book=held)    # _book: the wallet book for the cluster check, removed by the collector
    return check('kill' if top10 >= kill_pct else 'pass', 'top10_concentrated' if top10 >= kill_pct else 'creator_unresolved', src, at, **facts)


def sell_probe(net, clock, mint, probe_sol):
    """Round trip through a public route quote: sell exactly what the buy quote returns. The loss is what the route says it costs, a provider claim, not a landed trade."""
    src = 'jupiter:quote'
    lamports = int(probe_sol * 1e9)
    base = 'https://lite-api.jup.ag/swap/v1/quote?slippageBps=50&swapMode=ExactIn&'
    buy, why = net.get(base + urllib.parse.urlencode(dict(inputMint=WSOL, outputMint=mint, amount=lamports)))
    at = clock()
    out = int(buy['outAmount']) if isinstance(buy, dict) and str(buy.get('outAmount', '')).isdigit() else 0
    if out <= 0:
        return check('unknown', why or 'no_route_buy', src, at)
    sell, why = net.get(base + urllib.parse.urlencode(dict(inputMint=mint, outputMint=WSOL, amount=out)))
    at = clock()
    back = int(sell['outAmount']) if isinstance(sell, dict) and str(sell.get('outAmount', '')).isdigit() else 0
    if back <= 0:
        return check('unknown', why or 'no_route_sell', src, at, buy_out_atomic=out)
    return check('pass', 'route_round_trip', src, at, round_trip_loss_pct=round((1 - back / lamports) * 100., 4), exact_quantity=True, in_lamports=lamports, buy_out_atomic=out, sell_back_lamports=back,
                 price_impact_pct=dict(buy=buy.get('priceImpactPct'), sell=sell.get('priceImpactPct')))


def pool_origin(pair, mint, holders, at, *, src='dexscreener:pairs'):
    """Who can pull the liquidity. A pump.fun mint on PumpSwap, or a Bonk mint on Raydium, came from a launchpad migration that burns the LP. Any other pool was
    seeded by someone who may still hold the LP. Kill: a Meteora pool whose top 10 (pool vault not excluded) is >= 90%, the creator-seeded single-sided
    launch that rugged 4 of 6 paper entries on 2026-11-25/26 (-$96, every one drained within 5 min). Mint suffix is a heuristic, not proof of a burn."""
    dex = str(pair.get('dexId') or '')
    migrated = (dex == 'pumpswap' and mint.endswith('pump')) or (dex == 'raydium' and mint.endswith('bonk'))
    top10 = holders.get('top10_incl_pool_pct', holders.get('top10_pct')) if holders.get('status') == 'pass' else None
    if dex == 'meteora' and finite(top10) and top10 >= 90:
        return check('kill', 'creator_seeded_meteora', 'dexscreener:pairs+rpc', at, dex=dex, top10_pct=top10)
    return check('pass', 'launchpad_migrated' if migrated else 'creator_pool', src, at, dex=dex, lp_burn_likely=migrated)


def verdict(checks, cfg):
    """(verdict, reason). Order as in the source: kill first, then unknown mandatory, then unknown required-collected."""
    for name, row in checks.items():
        if row['status'] == 'kill':
            return 'SKIP', 'kill:%s:%s' % (name, row['reason'])
    for name in ('market_data', 'token_safety', 'sell_probe', 'liquidity', 'mcap', 'chart', 'holders'):
        if checks[name]['status'] != 'pass':
            return 'SKIP', 'unknown:%s:%s' % (name, checks[name]['reason'])
    loss = checks['sell_probe'].get('round_trip_loss_pct')
    if not finite(loss):
        return 'SKIP', 'unknown:sell_probe:round_trip_loss_pct'
    if loss > cfg['round_trip_loss_pct_max']:
        return 'SKIP', 'kill:sell_probe:round_trip_loss_pct'
    cluster = checks.get('cluster') or {}
    if cluster.get('reason') != 'not_run_other_check_failed':   # the cluster check ran (it runs last, on a would-be PASS)
        funder = cluster.get('top_funder_pct')
        limit = cfg.get('top_funder_kill_pct')   # None: no funder kill (omo's exact J7/screen tickets)
        if finite(funder) and finite(limit) and funder > limit:
            return 'SKIP', 'kill:cluster:top_funder_pct'
        if cluster.get('status') != 'pass' and cfg.get('cluster_unresolved_kills') is True:
            return 'SKIP', 'kill:cluster:unresolved'
    return 'PASS', 'pass'


# ---- collector ----------------------------------------------------------------------------------------------------------------------------------------------------------

def open_db(path):
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.executescript(SCHEMA)
    return conn


def write_ticket(db, ticket):
    """Persist a collector verdict. The caller owns its evidence checks and transaction."""
    return db.execute("""INSERT OR IGNORE INTO desk_tickets(ticket_id,network_id,mint,pool,stage,verdict,reason,ts,inputs_json)
                         VALUES(?,?,?,?,'hard_filter',?,?,?,?)""",
                      tuple(ticket[k] for k in ('ticket_id', 'network_id', 'mint', 'pool', 'verdict',
                                                'reason', 'ts', 'inputs_json'))).rowcount == 1


class Feed:
    def __init__(self, cfg, *, fetch=http_fetch, clock=time.time, sleep=time.sleep):
        from .early_watch import EarlyWatch

        self.cfg = {**DEFAULTS, **cfg, 'min_interval_s': {**DEFAULTS['min_interval_s'], **cfg.get('min_interval_s', {})}}
        self.clock = clock
        self.net = Net(fetch, clock, sleep, self.cfg['min_interval_s'], rpc_url_from(cfg['research_env_file']) if cfg.get('research_env_file') else None)
        self.db = open_db(self.cfg['desk_db'])
        self.early_watch = EarlyWatch(self)

    def observe(self, mint, source, claim, now):
        """Remember a mint the first time a source names it. True when it is new."""
        cur = self.db.execute('INSERT OR IGNORE INTO feed_seen(mint,first_seen,source,claim_json) VALUES(?,?,?,?)', (mint, now, source, json.dumps(claim, default=str)))
        return cur.rowcount == 1

    def _followed_buy(self, mint, now):
        path = self.cfg.get('j7_db') or Path(self.cfg['desk_db']).with_name('j7.db')
        try:
            with closing(SL.readonly(path)) as db:
                return db.execute("""SELECT 1 FROM j7_signals s JOIN desk_tickets t ON t.ticket_id=s.ticket_id
                    WHERE s.chain='solana' AND s.token=? AND s.side='buy' AND s.recv_at<=? AND s.watch_until>?
                      AND t.network_id=s.chain AND t.mint=s.token AND t.stage='hard_filter'
                      AND t.verdict='PASS' AND t.reason='j7_signal'
                      AND json_extract(CASE WHEN json_valid(t.inputs_json) THEN t.inputs_json END,
                                       '$.evidence.trader.tier') IN ('armed','watch') LIMIT 1""", (mint, now, now)).fetchone() is not None
        except (OSError, sqlite3.Error):
            return False

    def _discovery_curve(self, mint, dex_pair):
        if dex_pair is not None:
            quote, liquidity = dex_pair.get('quoteToken'), dex_pair.get('liquidity')
            depth = num(liquidity.get('quote')) if isinstance(liquidity, dict) else None
            if not isinstance(quote, dict) or quote.get('address') != WSOL or depth is None or depth >= self.cfg['liq_min_quote_sol']:
                return None
        if not self._followed_buy(mint, self.clock()):
            return None
        # An independent SOL/USD claim from an exact WSOL/USDC pair, on the
        # same paced DexScreener lane. The candidate's price never sets the reference.
        doc, _ = self.net.get('https://api.dexscreener.com/latest/dex/tokens/' + WSOL)
        ref_at = self.clock()
        pairs = doc.get('pairs') if isinstance(doc, dict) else None
        if not isinstance(pairs, list):
            return None
        ref = best_pair(dict(pairs=[p for p in pairs if isinstance(p, dict)
                                    and all(isinstance(p.get(k), dict) for k in ('baseToken', 'quoteToken', 'liquidity'))
                                    and p['quoteToken'].get('address') == USDC]), WSOL)
        sol_usd = num(ref.get('priceUsd')) if ref else None
        if sol_usd is None or sol_usd <= 0 or not self._followed_buy(mint, ref_at):
            return None
        pair, _ = LC.read_market_pair(self.net.rpc, mint, sol_usd=sol_usd, clock=self.clock)
        if pair is None or not self._followed_buy(mint, self.clock()):
            return None
        pair['curve_proof']['sol_usd_ref'] = dict(source='dexscreener:pairs', pool=ref['pairAddress'],
                                                  price_usd=sol_usd, fetched_at=ref_at)
        return pair

    def evaluate(self, mint, source, claim, now, *, pair=None, early=False, watch_low_cap=True):
        """The ticket row for one mint, or None while it is too early to decide (a transport failure, retried until retry_unknown_s)."""
        curve_pair = None
        if pair is None:
            doc, _ = self.net.get('https://api.dexscreener.com/latest/dex/tokens/' + mint)
            pair = best_pair(doc, mint) if doc else None
            if not early:
                curve_pair = self._discovery_curve(mint, pair)
        if curve_pair is not None:
            pair = curve_pair
        at = self.clock()
        if pair is None:
            return None   # not indexed yet, or the provider failed: retried until retry_unknown_s, then written as unknown
        pool = pair['pairAddress']
        market_src = LC.SOURCE if curve_pair is not None else 'dexscreener:pairs'
        curve_proof = pair['curve_proof'] if curve_pair is not None else None
        market_at = at if curve_proof is None else curve_proof['fetched_at']
        check_now = now if curve_proof is None else market_at
        checks = market_checks(pair, check_now, self.cfg, market_at, src=market_src)
        market = dict(snapshot(pair, check_now), source=market_src, fetched_at=market_at)
        if curve_proof is None:
            market['note'] = 'provider claim at decision time'
        else:
            market['curve_proof'] = curve_proof
        checks.update(token_checks(self.net, self.clock, mint, pool, 50. if early else self.cfg['holders_top10_kill_pct']))
        book = checks['holders'].pop('_book', None)
        checks['sell_probe'] = sell_probe(self.net, self.clock, mint, self.cfg['probe_sol'])
        checks['pool_origin'] = pool_origin(pair, mint, checks['holders'], at, src=market_src)
        checks['lp'] = RC.lp_check(self.net, self.clock, pair, mint, pool)
        checks['dump_group'] = check('unknown', 'not_collected_here', 'none', at)
        checks['cluster'] = check('unknown', 'not_run_other_check_failed', 'none', at)
        v, reason = verdict(checks, self.cfg)
        watchable = False
        if not early and watch_low_cap and reason == 'kill:mcap:mcap_safety':
            from .early_watch import qualifies_initial

            watchable = (qualifies_initial(checks, self.cfg, at, market['pair_created_at_ms'])
                         and not self.early_watch.risk(mint, pool, at)[1])
        if (v == 'PASS' or watchable) and book:
            checks['cluster'] = RC.cluster_check(self.net, self.clock, book, self.cfg)
            v, reason = verdict(checks, self.cfg)
            if checks['cluster']['status'] == 'kill':
                watchable = False
        if watchable:
            v, reason = 'WATCH', 'early_watch:mcap_below_5000'
        if v == 'PASS':
            from . import cluster_watch as CW

            market.update(public_presence(market, mint, 'solana', net=self.net, gecko_priority=GS.DISCOVERY))
            CW.enrich_ticket_holders(checks, mint, CW.config_path(self.cfg, self.cfg['desk_db']), self.clock)
        return self.row(mint, pool, source, claim, now, checks, v, reason, market)

    def row(self, mint, pool, source, claim, now, checks, v, reason, market=None):
        evidence = dict(network_id='solana', mint=mint, pool=pool, known_at=datetime.fromtimestamp(claim['fetched_at'], timezone.utc).isoformat(), checks=checks,
                        market=market,
                        discovery=dict(source=source, **claim), policy=dict(round_trip_loss_pct_max=self.cfg['round_trip_loss_pct_max'], liq_min_quote_sol=self.cfg['liq_min_quote_sol'], mcap_safety=self.cfg['mcap_safety'],
                                                                         max_pair_age_s=None if self.cfg.get('omo_newborn_fade') is True else self.cfg['max_pair_age_s'],
                                                                         probe_sol=self.cfg['probe_sol']))
        ticket_id = 'office:feed:' + hashlib.sha256(('solana:%s:%s' % (mint, pool)).encode()).hexdigest()[:32]
        return dict(ticket_id=ticket_id, network_id='solana', mint=mint, pool=pool, verdict=v, reason=reason,
                    ts=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                    inputs_json=json.dumps(dict(evidence=evidence), default=str, sort_keys=True))

    def write(self, t):
        if t['verdict'] == 'WATCH':
            cut = json.loads(t['inputs_json'])['evidence']['market']['pair_created_at_ms'] / 1000.
            self.db.execute('BEGIN IMMEDIATE')
            with self.db:
                reason = self.early_watch.add(t, cut, self.clock())
                return self._write_row(dict(t, verdict='SKIP', reason=reason) if reason else t)
        return self._write_row(t)

    def _write_row(self, t):
        written = write_ticket(self.db, dict(t, network_id='solana'))
        self.db.execute('UPDATE feed_seen SET ticketed=1 WHERE mint=?', (t['mint'],))
        return written

    def retain(self, now):
        cut = datetime.fromtimestamp(now - self.cfg['retention_days'] * 86400., timezone.utc).isoformat()
        n = self.db.execute('DELETE FROM desk_tickets WHERE ts<?', (cut,)).rowcount
        self.db.execute('DELETE FROM feed_seen WHERE first_seen<?', (now - self.cfg['retention_days'] * 86400.,))
        n += self.db.execute('DELETE FROM desk_tickets WHERE id IN (SELECT id FROM desk_tickets ORDER BY id DESC LIMIT -1 OFFSET ?)', (self.cfg['max_rows'],)).rowcount
        return n

    def cycle(self):
        now = self.clock()
        promoted = self.early_watch.cycle()
        found, notes = discover(self.net, self.clock)
        for mint, source, claim in found:
            self.observe(mint, source, claim, now)
        pending = self.db.execute('SELECT mint,source,claim_json,first_seen FROM feed_seen WHERE ticketed=0 ORDER BY first_seen DESC LIMIT ?', (self.cfg['max_new_per_cycle'],)).fetchall()
        counts = dict(written=promoted, passed=promoted, deferred=0)
        for mint, source, claim_json, first_seen in pending:
            t = self.evaluate(mint, source, json.loads(claim_json), self.clock())
            if t is None and self.clock() - first_seen > self.cfg['retry_unknown_s']:
                t = self.row(mint, None, source, json.loads(claim_json), self.clock(), {}, 'SKIP', 'unknown:market_data:no_pair_or_provider_unavailable')
            if t is None:
                counts['deferred'] += 1
                continue
            if self.write(t):
                counts['written'] += 1
                counts['passed'] += t['verdict'] == 'PASS'
        return dict(sources=notes, discovered=len(found), pruned=self.retain(self.clock()), **counts)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--once', action='store_true', help='one cycle, then exit')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    cfg = json.loads(args.config.read_text())
    Path(cfg.get('desk_db', DEFAULTS['desk_db'])).parent.mkdir(parents=True, exist_ok=True)
    with open(str(cfg.get('desk_db', DEFAULTS['desk_db'])) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # one collector per desk db
        feed = Feed(cfg)
        while True:
            try:
                log.info(json.dumps(feed.cycle(), default=str))
            except Exception:   # loud and alive: the next cycle re-reads everything from the durable tables
                log.exception('cycle failed')
            if args.once:
                return
            time.sleep(feed.cfg['interval_s'])


if __name__ == '__main__':
    main()
