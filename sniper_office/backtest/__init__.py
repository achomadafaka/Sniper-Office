"""Chronological bar replay primitives for workspace strategies."""

from collections import defaultdict
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    start: int
    end: int
    open: float
    high: float
    low: float
    close: float
    volume: float


def replay(bars, on_bar, fill, *, observe_open=None, on_boundary=None):
    """Deliver completed bars and fill pending orders at the next symbol open.

    Callbacks at a shared boundary see completed bars before opening fills.
    A new order replaces an outstanding order for the same symbol.
    """
    openings = defaultdict(list)
    closings = defaultdict(list)
    last_end = {}
    for bar in sorted(bars, key=lambda item: (item.start, item.symbol)):
        values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
        if (not bar.symbol or bar.end <= bar.start
                or bar.start < last_end.get(bar.symbol, bar.start)
                or not all(map(isfinite, values))
                or not 0 < bar.low <= min(bar.open, bar.close)
                or bar.high < max(bar.open, bar.close) or bar.volume < 0):
            raise ValueError(f"invalid or overlapping bar for {bar.symbol} at {bar.start}")
        last_end[bar.symbol] = bar.end
        openings[bar.start].append(bar)
        closings[bar.end].append(bar)

    pending = {}
    for at in sorted(openings.keys() | closings.keys()):
        if at in closings:
            completed = tuple(sorted(closings[at], key=lambda item: item.symbol))
            pending.update(on_bar(at, completed))
        for bar in openings.get(at, ()):
            if observe_open is not None:
                observe_open(at, bar.symbol, bar.open)
            if bar.symbol in pending:
                fill(at, bar.symbol, bar.open, pending.pop(bar.symbol))
        if on_boundary is not None:
            on_boundary(at)
