"""Offline FOMO thesis analysis: repeated or copied wording is one claim, not several.

Input is the stored thesis rows the reader already returns (author, text, time, ...). The text is provider
content and untrusted. This module only compares it. It never rewrites, summarizes or repairs a thesis.
"""

from itertools import combinations
import re

MIN_WORDS = 6        # shorter theses carry too little wording to compare
SHINGLE = 3          # word 3-grams
THRESHOLD = 0.6      # Jaccard overlap of shingle sets at or above this counts as the same claim
SAMPLE_CHARS = 240

_URL = re.compile(r'https?://\S+')
_WORD = re.compile(r"[a-z0-9$][a-z0-9$'_-]*")


def words(text):
    if not isinstance(text, str):
        return []
    return _WORD.findall(_URL.sub(' ', text.casefold()))


def shingles(text):
    tokens = words(text)
    if len(tokens) < MIN_WORDS:
        return frozenset()
    return frozenset(tuple(tokens[i:i + SHINGLE]) for i in range(len(tokens) - SHINGLE + 1))


def overlap(left, right):
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _author(row):
    value = row.get('author')
    return value.casefold() if isinstance(value, str) and value.strip() else None


def _groups(theses):
    """Union-find over pairwise overlap. Returns lists of thesis indexes, one list per claim."""
    sets = [shingles(row.get('text')) for row in theses]
    parent = list(range(len(theses)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, j in combinations(range(len(theses)), 2):
        if overlap(sets[i], sets[j]) >= THRESHOLD:
            parent[find(i)] = find(j)
    groups = {}
    for i in range(len(theses)):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def summarize(theses):
    """Count independent claims. Several authors repeating one claim count once and are flagged as copied."""
    theses = [row for row in theses if isinstance(row, dict)]
    claims = []
    for members in _groups(theses):
        rows = sorted((theses[i] for i in members), key=lambda row: str(row.get('time') or '￿'))
        authors = sorted({a for a in map(_author, rows) if a})
        origin = rows[0]
        claims.append(dict(
            posts=len(rows),
            authors=authors,
            copied=len(authors) > 1,                  # different people, same wording
            self_repeated=len(authors) == 1 and len(rows) > 1,  # one person posting the same claim again
            origin_author=_author(origin),
            origin_time=origin.get('time'),
            # Original provider text of the earliest post, truncated. Not a reconstruction.
            sample_text=(origin.get('text') or '')[:SAMPLE_CHARS] or None,
        ))
    claims.sort(key=lambda c: (-c['posts'], c['origin_time'] or ''))
    authors = {a for a in map(_author, theses) if a}
    return dict(
        thesis_count=len(theses),
        distinct_authors=len(authors),
        independent_claims=len(claims),
        copied_claims=sum(1 for c in claims if c['copied']),
        self_repeated_claims=sum(1 for c in claims if c['self_repeated']),
        claims=claims,
    )


def demo():
    base = 'Accumulating this before the listing goes live, the team has locked liquidity and volume is building'
    rows = [
        dict(author='alpha', text=base, time='2026-11-30T10:00:00Z'),
        dict(author='Beta', text=base + ' today', time='2026-11-30T10:05:00Z'),
        dict(author='gamma', text='Buying small on the pullback, exit if it loses the daily low', time='2026-11-30T11:00:00Z'),
        dict(author='gamma', text='Buying small on the pullback, exit if it loses the daily low', time='2026-11-30T12:00:00Z'),
        dict(author='delta', text='short', time='2026-11-30T13:00:00Z'),
    ]
    out = summarize(rows)
    assert out['thesis_count'] == 5 and out['distinct_authors'] == 4, out
    assert out['independent_claims'] == 3, out                      # copied pair, self-repeat, short thesis
    assert out['copied_claims'] == 1 and out['self_repeated_claims'] == 1, out
    assert out['claims'][0]['origin_author'] == 'alpha', out
    return out


if __name__ == '__main__':
    print(demo())
