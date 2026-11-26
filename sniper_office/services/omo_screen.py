"""Multi-chain port of Omo market.server.ts and blocklist.ts (48a86f9).

Copyright (c) 2026 omo. MIT notice in omo_prompt.py.
"""
from functools import cache
from urllib.parse import quote
import re

from ..desk import chains as CH, feed as F

BASE = 'https://api.dexscreener.com'
QUERY_POOL = ('pump bonk cat dog raydium meteora frog moon ai coin pepe wif baby trump bird fomo inu fish bear bull'
              ' chill wojak grok agent mascot king goat monkey duck sigma retard gme usa elon pengu launch'
              ' community dao team founder protocol app creator streamer artist brand').split()
STABLE = frozenset('USDC USDT SOL WSOL JUP JTO RAY BONK WIF PYUSD MSOL JITOSOL'.split())
BLOCKED = frozenset('404 404LIFE 404LIFENOTFOUND WAWA POOPHORSI MACI SHEEP BIST KIO KIONGAZI CRASHIUS HANDSEM BASECAT ZOE'.split())


def _blocked(raw):
    symbol = re.sub(r'\s+', '', str(raw or '').removeprefix('$')).upper()
    return symbol in BLOCKED or symbol.startswith('404')


def _value(doc, *path):
    for key in path:
        if not isinstance(doc, dict):
            return 0
        doc = doc.get(key)
    return F.num(doc) or 0


def _presence(pair, four_meme=None):
    info = pair.get('info')
    if not isinstance(info, dict):
        info = {}
    rows = info.get('socials')
    socials = [row['type'].lower() for row in rows if isinstance(row, dict) and
               isinstance(row.get('type'), str) and row['type']] if isinstance(rows, list) else []
    websites = info.get('websites')
    site = isinstance(websites, list) and bool(websites)
    links = None
    if not socials and not site and four_meme is not None and pair.get('chainId') == 'bsc':
        links, _ = four_meme(pair['baseToken']['address'].lower())
        socials = [link['label'] for link in links or [] if link['kind'] == 'social']
        site = any(link['kind'] == 'website' for link in links or [])
    return socials[:4], site, links


def _fake(liq, age, fdv, v5, v1, v6, v24, buys, sells, c1, c6, c24):
    life = v24 if 0 < age < 24 else max(v24, v6 * 4)
    fees = life * .005
    trades = buys + sells
    return (
        (0 < age < 72 and fdv > 0 and fees < fdv * .03)
        or (0 < age < 24 and fdv < 150_000 and fees < 2000)
        or v1 > liq * 20 or v24 > liq * 150
        or (v1 > 50_000 and trades < 60)
        or (trades > 0 and v1 / trades > 2500 and liq < 150_000)
        or (trades > 40 and (buys == 0 or sells == 0))
        or (c1 < -25 and c6 < -40)
        or (c24 < -55 and c6 < -20)
        or (v1 < liq * .15 and v24 < liq * 3)
        or (v5 == 0 and v1 < 5000)
        or (v24 > 0 and v6 / v24 < .06)
        or (fdv > 0 and fdv / liq > 30)
    )


def candidate(pair, now, boosted, *, four_meme=None):
    base = pair.get('baseToken')
    if not isinstance(base, dict):
        return None
    network, mint, pool = pair.get('chainId'), base.get('address'), pair.get('pairAddress')
    if not CH.valid_chain(network) or not CH.valid_address(mint) or not CH.valid_address(pool):
        return None
    raw_symbol, raw_name = base.get('symbol'), base.get('name')
    symbol = raw_symbol.strip() if isinstance(raw_symbol, str) else ''
    if not symbol or symbol.upper() in STABLE or _blocked(symbol) or _blocked(raw_name):
        return None
    price, fdv = _value(pair, 'priceUsd'), _value(pair, 'fdv')
    liq, created = _value(pair, 'liquidity', 'usd'), _value(pair, 'pairCreatedAt')
    age = max(0, (now - created / 1000) / 3600) if created else 0
    if price <= 0 or liq < (6000 if 0 < age < 24 else 15000):
        return None
    v5, v1, v6, v24 = (_value(pair, 'volume', w) for w in ('m5', 'h1', 'h6', 'h24'))
    c5, c1, c6, c24 = (_value(pair, 'priceChange', w) for w in ('m5', 'h1', 'h6', 'h24'))
    buys, sells = (_value(pair, 'txns', 'h1', side) for side in ('buys', 'sells'))
    if _fake(liq, age, fdv, v5, v1, v6, v24, buys, sells, c1, c6, c24):
        return None
    if 0 < age < 24 and (v1 < 8000 or v5 < 500 or buys + sells < 60 or (v24 > 0 and v1 / v24 < .05)):
        return None
    socials, site, links = _presence(pair, four_meme)
    if not socials and not site:
        return None
    real = ('twitter' in socials and (site or len(socials) >= 2) and liq >= 40000 and v24 >= 150000
            and v1 >= 15000 and buys + sells >= 250 and age >= 6)
    snapshot = dict(F.snapshot(pair, now), fetched_at=now)
    if links:
        snapshot.update(listed_links=links, presence_state='known', presence_sources={'four_meme_token_info': 'known'})
    return dict(source='omo_screen', network=network, mint=mint, pool=pool, symbol=symbol[:30],
                name=raw_name.strip()[:100] if isinstance(raw_name, str) and raw_name.strip() else symbol[:30],
                boosted=_identity(network, mint) in boosted, real=real, price_usd=price, liquidity_usd=liq,
                fdv=fdv, vol24h=v24, vol1h=v1, chg5m=c5, chg1h=c1, chg6h=c6, chg24h=c24,
                buys1h=buys, sells1h=sells, age_h=age, socials=socials, has_site=site,
                snapshot=snapshot)


def _identity(network, mint):
    return network, mint.lower() if mint.startswith('0x') and '::' not in mint else mint


def _pairs(payload):
    rows = payload.get('pairs') if isinstance(payload, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _tokens(rows, count, networks):
    if not isinstance(rows, list):
        return {}
    allowed = [(row.get('chainId'), row.get('tokenAddress')) for row in rows
               if isinstance(row, dict) and row.get('chainId') in networks
               and CH.valid_address(row.get('tokenAddress'))]
    return {_identity(network, mint): mint for network, mint in allowed[:count]}


def _token_pairs(get, tokens):
    tokens = list(dict.fromkeys(tokens))
    out = []
    for i in range(0, len(tokens), 25):
        addresses = ','.join(quote(mint, safe='') for mint in tokens[i:i + 25])
        payload, _ = get(f'{BASE}/latest/dex/tokens/{addresses}')
        out.extend(_pairs(payload))
    return out


NETWORKS = ('solana', 'base', 'bsc', 'ethereum', 'monad', 'hyperevm', 'elysium', 'sui')


def _gecko_mints(get, network):
    gecko = CH.gecko_network(network)
    if not gecko or network == 'solana':
        return []
    found = []
    for endpoint in ('trending_pools', 'new_pools'):
        doc, _ = get(f'https://api.geckoterminal.com/api/v2/networks/{gecko}/{endpoint}')
        rows = doc.get('data') if isinstance(doc, dict) else None
        for row in (rows[:6] if isinstance(rows, list) else []):
            try:
                identifier = row['relationships']['base_token']['data']['id']
                prefix, mint = identifier.split('_', 1)
                if prefix == gecko and CH.valid_address(mint):
                    found.append(mint)
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
    return found


def scan(get, now, rotation, networks=NETWORKS):
    top, _ = get(BASE + '/token-boosts/top/v1')
    latest, _ = get(BASE + '/token-boosts/latest/v1')
    profiles, _ = get(BASE + '/token-profiles/latest/v1')
    boosted = _tokens(top, 25, networks)
    new_boosts = _tokens(latest, 30, networks)
    fresh = {**new_boosts, **_tokens(profiles, 30, networks)}
    searched = []
    for i, chain in enumerate(networks):
        term = QUERY_POOL[(rotation + i) % len(QUERY_POOL)]
        prefix = {'solana': 'SOL', 'ethereum': 'ETH', 'bsc': 'BNB'}.get(chain, chain)
        payload, _ = get(f'{BASE}/latest/dex/search?q={quote(prefix + " " + term)}')
        searched.extend(row for row in _pairs(payload) if row.get('chainId') == chain)
    pairs = _token_pairs(get, boosted.values())
    pairs += _token_pairs(get, [mint for key, mint in fresh.items() if key not in boosted])
    pairs += _token_pairs(get, [mint for chain in networks for mint in _gecko_mints(get, chain)])
    pairs += searched

    best = {}
    boost_keys = boosted.keys() | new_boosts.keys()
    four_meme = cache(lambda mint: F.four_meme_presence(mint, get))
    for pair in pairs:
        if pair.get('chainId') not in networks:
            continue
        row = candidate(pair, now, boost_keys, four_meme=four_meme)
        if row:
            key = _identity(row['network'], row['mint'])
            if key not in best or row['liquidity_usd'] > best[key]['liquidity_usd']:
                best[key] = row
    return [row for chain in networks for row in
            _rank({key: value for key, value in best.items() if key[0] == chain}, rotation)]


def quota(rows, limit):
    groups = {}
    for row in rows:
        group = groups.setdefault(row['network'], [])
        if len(group) < (6 if row['network'] == 'solana' else 16):
            group.append(row)
    reserved = sum(min(2, len(group)) for group in groups.values())
    ordered = [group[index] for index in range(16) for group in groups.values() if index < len(group)]
    return ordered[:max(limit, reserved)]


def _rank(best, rotation):
    flow = sorted(best.values(), key=lambda c: c['vol1h'], reverse=True)
    real = sorted((c for c in flow if c['real']), key=lambda c: c['vol24h'], reverse=True)[:5]
    newborns = [c for c in flow if 0 < c['age_h'] < 24 and c['vol1h'] > 5000
                and ('twitter' in c['socials'] or c['has_site'])][:3]
    movers = sorted((c for c in flow if c['vol1h'] > 10000), key=lambda c: c['chg1h'], reverse=True)[:2]
    board = {_identity(c['network'], c['mint']): c for c in real + flow[:4] + newborns + movers}
    rest = [c for c in flow if _identity(c['network'], c['mint']) not in board]
    if rest:
        start = rotation * 5 % len(rest)
        for c in (rest[start:] + rest[:start])[:5]:
            board[_identity(c['network'], c['mint'])] = c
    for c in flow:
        board.setdefault(_identity(c['network'], c['mint']), c)
    return list(board.values())[:16]


def research(get, network, mint):
    rows = [p for p in _token_pairs(get, [mint]) if p.get('chainId') == network and
            isinstance(p.get('baseToken'), dict) and CH.same_address(p['baseToken'].get('address'), mint)]
    if not rows:
        return None
    total = sum(_value(p, 'liquidity', 'usd') for p in rows)
    top = max(rows, key=lambda p: _value(p, 'liquidity', 'usd'))
    socials, has_site, _ = _presence(top, lambda address: F.four_meme_presence(address, get))
    return dict(pools=len(rows), total_liquidity_usd=total,
                top_pool_share=_value(top, 'liquidity', 'usd') / total if total > 0 else 1,
                vol6h=sum(_value(p, 'volume', 'h6') for p in rows),
                buys6h=sum(_value(p, 'txns', 'h6', 'buys') for p in rows),
                sells6h=sum(_value(p, 'txns', 'h6', 'sells') for p in rows),
                chg6h=_value(top, 'priceChange', 'h6'), socials=socials, has_site=has_site)
