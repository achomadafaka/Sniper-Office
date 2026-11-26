"""Coin desk hard rug rails (book policy rug_rails): pure checks shared by the order tool (paper.paper_order) and the fill engine (filler), so a queued entry is re-checked at fill."""
import math


RUG_DEFAULTS = dict(top10_pct_max=50.0, holders_min=100, liquidity_usd_min=20000.0, vol24h_mcap_max=10.0, young_pool_s=1800.0, young_pool_share_max=80.0, young_pool_holders_exempt=500, sheet_max_age_s=120.0)


def rug_numbers(evidence, snap, now):
    """The numbers the rug rails read: holder figures from the ticket's holder check, market figures from a live re-read (snap) when given, else the ticket's decision-time market. None is unknown.
    pool_share_pct is top10 with the pool minus top10 without it: the pool's share of supply, when the pool is among the largest accounts read."""
    h = ((evidence.get('checks') or {}).get('holders') or {}) if isinstance(evidence, dict) else {}
    m = snap if snap is not None else (evidence.get('market') if isinstance(evidence, dict) and isinstance(evidence.get('market'), dict) else {})
    num = lambda v: float(v) if type(v) in (int, float) and math.isfinite(v) else None
    top10, incl = num(h.get('top10_pct')), num(h.get('top10_incl_pool_pct'))
    vol, cap = num((m.get('volume_usd') or {}).get('h24')), num(m.get('market_cap_usd')) or num(m.get('fdv_usd'))
    created = num(m.get('pair_created_at_ms'))
    checks = (evidence.get('checks') or {}) if isinstance(evidence, dict) else {}
    hits = (checks.get('blacklist') or {}).get('hits') if isinstance(checks.get('blacklist'), dict) else None
    probe = checks.get('sell_probe') if isinstance(checks.get('sell_probe'), dict) else {}
    status = probe.get('status')   # the hard filter's vocabulary: pass, kill, unknown
    round_trip = num(probe.get('round_trip_loss_pct')) if status in (None, 'pass', 'unknown') else float('inf')   # any other verdict (kill, or a word we do not know) is unsellable; unknown or absent is recorded, not refused
    return dict(round_trip_loss_pct=round_trip, blacklisted=[str(x.get('kind'))[:32] for x in hits if isinstance(x, dict)] if isinstance(hits, list) else [],   # hook: checks.blacklist.hits [{kind, address}]
                bundled_pct=num((checks.get('bundle') or {}).get('bundled_pct')) if isinstance(checks.get('bundle'), dict) else None,   # hook: checks.bundle.bundled_pct
                top10_pct=top10, holders=num(h.get('holder_count')), liquidity_usd=num(m.get('liquidity_usd')),
                vol24h_mcap=vol / cap if vol is not None and cap else None,
                pool_age_s=now - created / 1000. if created is not None else None,
                pool_share_pct=incl - top10 if incl is not None and top10 is not None else None)


ADVISORY_RAILS = ('young_pool_share', 'holders_min', 'vol24h_mcap_max', 'top10_pct_max')   # the only rails a book may make advisory (book policy rug_rails_advisory); blacklist, bundle, liquidity (exit depth) and the sell round trip never are


def rug_refusal(rails, n, advisory=(), notes=None):
    """The first rug rail an entry breaks, as (reason, detail), or None. An unknown number a rail needs refuses: rug_check_unknown:<field>.
    advisory: rails of ADVISORY_RAILS this book only records: a hit is appended to notes as 'would_block:<reason>' and does not refuse. An unknown holder count or
    pool share is advisory with them; an unknown vol24h/mcap is missing market data and still refuses."""
    soft = set(advisory) & set(ADVISORY_RAILS)
    def block(name, reason, detail):
        if name in soft:
            if notes is not None:
                notes.append(dict(reason='would_block:' + reason, **detail))
            return None
        return reason, detail
    r = dict(RUG_DEFAULTS, **rails)
    if n.get('blacklisted'):
        return 'blacklisted:' + n['blacklisted'][0], dict(kinds=n['blacklisted'])
    if r.get('bundled_pct_max') is not None:   # enforced once the policy sets it (the bundle detector fills checks.bundle)
        if n.get('bundled_pct') is None:
            return 'rug_check_unknown:bundled_pct', {}
        if n['bundled_pct'] > r['bundled_pct_max']:
            return 'rug_rail:bundled_pct', dict(value=round(n['bundled_pct'], 4), limit=r['bundled_pct_max'])
    if r.get('round_trip_loss_pct_max') is not None:   # the sell round trip (the hard filter's sell probe): a known loss over the limit, or a failed probe, refuses; a ticket without a probe is recorded, not refused
        rt = n.get('round_trip_loss_pct')
        if rt is None:
            strict = r.get('round_trip_unknown_refuses')   # True: every network; a list: only those networks (the ones a sell simulation covers)
            if strict is True or isinstance(strict, list) and n.get('network') in strict:
                return 'rug_check_unknown:round_trip_loss_pct', dict(network=n.get('network'))
            if notes is not None:
                notes.append(dict(reason='would_block:rug_check_unknown:round_trip_loss_pct'))
        elif rt > r['round_trip_loss_pct_max']:
            return 'rug_rail:round_trip_loss_pct', dict(value=None if rt == float('inf') else round(rt, 4), limit=r['round_trip_loss_pct_max'])
    for field, rail, bad, limit in (('top10_pct', 'top10_pct_max', lambda v: v > r['top10_pct_max'], r['top10_pct_max']), ('holders', 'holders_min', lambda v: v < r['holders_min'], r['holders_min']),
                                    ('liquidity_usd', 'liquidity_usd_min', lambda v: v < r['liquidity_usd_min'], r['liquidity_usd_min']), ('vol24h_mcap', 'vol24h_mcap_max', lambda v: v > r['vol24h_mcap_max'], r['vol24h_mcap_max']),
                                    ('pool_age_s', None, lambda v: False, None)):
        if field != 'pool_age_s' and limit is None:
            continue   # a rail set to null is off
        if n[field] is None:   # unknown: advisory with its rail where the book made it advisory; unknown liquidity (exit depth) always refuses
            hit = block(rail if field in ('holders', 'top10_pct', 'vol24h_mcap') else None, 'rug_check_unknown:' + field, {})
        elif bad(n[field]):
            hit = block(rail, 'rug_rail:' + field, dict(value=round(n[field], 4), limit=limit))
        else:
            hit = None
        if hit:
            return hit
    if n['pool_age_s'] < r['young_pool_s']:
        if n['pool_share_pct'] is None:
            return block('young_pool_share', 'rug_check_unknown:pool_share_pct', {})
        if n['pool_share_pct'] > r['young_pool_share_max'] and not (n['holders'] is not None and r.get('young_pool_holders_exempt') is not None and n['holders'] > r['young_pool_holders_exempt']):
            return block('young_pool_share', 'rug_rail:young_pool_share', dict(pool_age_s=round(n['pool_age_s']), pool_share_pct=round(n['pool_share_pct'], 2), limit=[r['young_pool_s'], r['young_pool_share_max']]))
    return None
