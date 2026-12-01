"""Describe archive completeness before running any strategy."""

from math import isfinite

from . import orderflow_read as F, replay_reports as R


GAP_LIMIT = 12
SYMBOL_LIMIT = 32


def archived_symbols(db, venue):
    if venue == F.VENUE:
        rows = db.execute("SELECT DISTINCT symbol FROM flow_bars ORDER BY symbol LIMIT ?", (SYMBOL_LIMIT + 1,))
    else:
        rows = db.execute("SELECT DISTINCT symbol FROM bars WHERE venue=? ORDER BY symbol LIMIT ?",
                          (venue, SYMBOL_LIMIT + 1))
    names = [row[0] for row in rows]
    return dict(state="known", symbols=names[:SYMBOL_LIMIT], symbols_truncated=len(names) > SYMBOL_LIMIT)


def has_contract(db, venue, contract):
    if venue == F.VENUE:
        return db.execute("SELECT 1 FROM flow_bars WHERE symbol=? LIMIT 1", (contract,)).fetchone() is not None
    return db.execute("SELECT 1 FROM bars WHERE venue=? AND symbol=? LIMIT 1", (venue, contract)).fetchone() is not None


def candles(bars, start, end, step, *, gap_limit=None):
    available = gap_count = 0
    invalid = 0
    cursor = start
    gaps = []

    def gap(at):
        nonlocal gap_count
        gap_count += 1
        if gap_limit is not None and len(gaps) < gap_limit:
            gaps.append(dict(start=cursor, end=at, missing=(at - cursor) // step))

    for bar in bars:
        if (bar.end != bar.start + step or bar.start % step or bar.start < cursor
                or not all(isinstance(x, (int, float)) and isfinite(x)
                           for x in (bar.open, bar.high, bar.low, bar.close, bar.volume))
                or not 0 < bar.low <= min(bar.open, bar.close)
                or bar.high < max(bar.open, bar.close) or bar.volume < 0):
            invalid += 1
            continue
        if bar.start > cursor:
            gap(bar.start)
        available += 1
        cursor = bar.end
    if cursor < end:
        gap(end)
    expected = (end - start) // step
    counts = dict(expected=expected, available=available, missing=expected - available, gap_count=gap_count)
    if gap_limit is not None:
        counts.update(gaps=gaps, gaps_truncated=len(gaps) < gap_count)
    if invalid:
        counts["invalid"] = invalid
    return counts


def _funding(db, venue, contract, span, step, bars):
    lookup, _ = F.funding_terms(db, span) if venue == F.VENUE else R.terms(db, venue, span=span)
    opens_and_closes = {at for bar in bars for at in (bar.start, bar.end)}
    available = missing_on_replay_boundaries = 0
    for at in range(span[0], span[1] + 1, step):
        rate, _ = lookup(contract, at)
        if rate is not None:
            available += 1
        elif at in opens_and_closes:
            missing_on_replay_boundaries += 1
    expected = (span[1] - span[0]) // step + 1
    return dict(expected=expected, available=available, missing=expected - available,
                replay_boundaries=len(opens_and_closes), missing_on_replay_boundaries=missing_on_replay_boundaries)


def period(db, venue, contract, span, step, bars):
    subset = [bar for bar in bars if span[0] <= bar.start and bar.end <= span[1]]
    return dict(span=span, candles=candles(subset, *span, step),
                funding=_funding(db, venue, contract, span, step, subset))
