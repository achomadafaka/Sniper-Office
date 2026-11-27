"""Decision-time facts from the existing bounded FOMO thesis board."""
import re
from statistics import median

from ..desk import fomo_reader as FR


BULLISH = {'bullish', 'buy', 'buying', 'accumulate', 'accumulating'}
BEARISH = {'bearish', 'sell', 'selling', 'dump', 'dumping'}
NEGATED = {'not', 'no', 'never', 'without', 'dont', 'isnt'}


def _direction(text):
    words = re.findall(r'[a-z]+', text.casefold().replace('’', '').replace("'", '')) if isinstance(text, str) else []
    explicit = {word for i, word in enumerate(words) if not NEGATED.intersection(words[max(0, i - 2):i])}
    bullish, bearish = bool(BULLISH & explicit), bool(BEARISH & explicit)
    return 'bullish' if bullish and not bearish else 'bearish' if bearish and not bullish else 'unclear'


def _count(value, partial):
    return f'at least {value}' if partial else value


def facts(board, now):
    """Preserve source time, observed counts, and the coverage of sample statistics."""
    result = dict(state=board.get('state', 'absent'), fetched_at=FR.numeric(board.get('fetched_at')),
                  reason=board.get('reason'))
    raw = board.get('theses')
    if result['state'] != 'known' or not isinstance(raw, list):
        if result['state'] == 'known':
            result.update(state='unknown', reason='thesis_rows_unavailable')
        return result
    rows = [row for row in raw if isinstance(row, dict)]
    total = board.get('thesis_total')
    total = max(len(rows), total) if type(total) is int else len(rows)
    partial = board.get('limited') is True or len(raw) >= 10 or len(rows) != len(raw) or total > len(rows)
    direction = dict(bullish=0, bearish=0, unclear=0)
    authors, ages = {}, []
    as_of = FR.numeric(now)
    for row in rows:
        direction[_direction(row.get('text'))] += 1
        posted = FR._posted_at(row, as_of) if as_of is not None else None
        if posted is not None:
            ages.append(as_of - posted)
        author = row.get('author')
        if isinstance(author, str) and (key := author.strip().casefold()):
            rank = posted if posted is not None else -1
            if key not in authors or rank > authors[key][0]:
                authors[key] = rank, row
    positions = dict(holding=0, closed=0, unknown=0)
    pnl = []
    for _, row in authors.values():
        state = row.get('position_state')
        positions[state if state in ('holding', 'closed') else 'unknown'] += 1
        if (value := FR.numeric(row.get('pnl_pct'))) is not None:
            pnl.append(value)
    undated = len(rows) - len(ages)
    window_partial = partial or undated > 0
    result.update(as_of=as_of, sample_size=len(rows), sample_limited=partial, theses_all_time=_count(len(rows), partial),
                  theses_15m=_count(sum(age <= 900 for age in ages), window_partial) if ages or not rows else None,
                  theses_60m=_count(sum(age <= 3600 for age in ages), window_partial) if ages or not rows else None,
                  undated_or_future=_count(undated, partial), newest_thesis_age_s=round(min(ages)) if ages else None,
                  direction={key: _count(n, partial) for key, n in direction.items()},
                  authors=dict(positions, pnl_sample_size=len(pnl), median_pnl_pct=FR.numeric(median(pnl)) if pnl else None,
                               max_pnl_pct=max(pnl) if pnl else None))
    if total > len(rows):
        result['provider_total_hint'] = total
    return result
