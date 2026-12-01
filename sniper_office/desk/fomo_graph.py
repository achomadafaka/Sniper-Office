"""Offline relationship view over FOMO observations: which traders share coins, and whether they entered together.

Inputs are parsed reader outputs (holders_from_doc, trader_trades_from_doc), never raw provider JSON. Timing comes only from
trade open times. A holder sample has no entry time, so it links traders but never counts as coordination.
This shows a pattern to check, not proof of coordination.
"""

from collections import defaultdict
from itertools import combinations

COORD_WINDOW_S = 3600   # entries within an hour of each other count as together
MIN_SHARED_TIMED = 2    # coordination needs at least two coins entered together


def observations_from_holders(doc):
    """(trader_id, mint, entry_time) for each holder linked to a FOMO account. Holders carry no entry time."""
    if not isinstance(doc, dict) or doc.get('state') != 'known':
        return []
    return [(h['user_id'], doc['mint'], None) for h in doc.get('holders') or [] if h.get('user_id')]


def observations_from_trades(doc):
    """(trader_id, mint, opened_at) for each trade in a known trader-history read."""
    if not isinstance(doc, dict) or doc.get('state') != 'known':
        return []
    return [(doc['user_id'], doc['mint'], t.get('opened_at')) for t in (doc.get('active') or []) + (doc.get('closed') or [])]


def relationships(observations):
    coins = defaultdict(set)
    entries = {}
    for trader, mint, at in observations:
        if not trader or not mint:
            continue
        coins[trader].add(mint)
        if at is not None and ((trader, mint) not in entries or at < entries[trader, mint]):
            entries[trader, mint] = at
    pairs = []
    for a, b in combinations(sorted(coins), 2):
        shared = coins[a] & coins[b]
        if not shared:
            continue
        timed = sorted(m for m in shared if (a, m) in entries and (b, m) in entries
                       and abs(entries[a, m] - entries[b, m]) <= COORD_WINDOW_S)
        pairs.append(dict(a=a, b=b, shared=sorted(shared), overlap=round(len(shared) / len(coins[a] | coins[b]), 3),
                          entered_together=timed, pattern=len(timed) >= MIN_SHARED_TIMED))
    pairs.sort(key=lambda p: (-p['pattern'], -len(p['shared']), p['a'], p['b']))
    return dict(traders=len(coins), pairs=pairs, window_s=COORD_WINDOW_S,
                note='Shared coins are links. A timing pattern is a lead to check, not proof of coordination.')


def demo():
    t0 = 1_800_000_000
    obs = [('t1', 'M1', t0), ('t1', 'M2', t0 + 100), ('t2', 'M1', t0 + 300), ('t2', 'M2', t0 + 500),
           ('t3', 'M1', t0 + 90_000), ('t3', 'M3', t0)]
    out = relationships(obs)
    assert out['traders'] == 3 and out['pairs'][0]['pattern'] and out['pairs'][0]['entered_together'] == ['M1', 'M2']
    assert [p['pattern'] for p in out['pairs'][1:]] == [False, False], out
    return out


if __name__ == '__main__':
    print(demo())
