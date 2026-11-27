"""Pure, closed-bar entry rules and preselected paper catalog."""

from dataclasses import dataclass
from statistics import mean

CATALOG_PREFIX = 'catalog-v1-'
OWNER = 'rules'
BOOKS = {'perps': 'perps-rules', 'stocks': 'stocks-rules'}
# family, lane, timeframe seconds, fixed stock leverage (perps use policy), entry hypothesis
SPECS = (
    ('opening_range', 'stocks', 300, 2, 'Close crosses the first 30-minute range'),
    ('opening_range', 'stocks', 900, 2, 'Close crosses the first 30-minute range'),
    ('vwap', 'stocks', 300, 2, 'Close reclaims or rejects the session volume-weighted bar price'),
    *[('ema', lane, seconds, 3 if lane == 'stocks' else None, 'Close resumes the EMA9/21 trend after a pullback')
      for lane in BOOKS for seconds in (900, 3600)],
    *[('rsi', 'stocks', seconds, 2, 'RSI(2) extreme reverses toward session volume-weighted bar price')
      for seconds in (300, 900)],
    *[('rsi', 'perps', seconds, None, 'RSI(2) extreme reverses toward EMA21') for seconds in (300, 900)],
    ('donchian', 'perps', 14400, None, 'Close crosses the prior 20-bar channel'),
    ('funding', 'perps', 3600, None, 'Counter-trend entry on reversal at an extreme annualized funding rate'),
    ('gap_go', 'stocks', 300, 2, 'Opening gap extends in its original direction'),
    ('gap_fill', 'stocks', 300, 2, 'Opening gap starts to revert toward the previous close'),
)
CATALOG = {
    f'{CATALOG_PREFIX}{lane}-{family}-{seconds}-{side}': (family, lane, seconds, side, leverage, thesis)
    for family, lane, seconds, leverage, thesis in SPECS for side in ('long', 'short')
}
EXIT = '1 ATR stop, 2 ATR target (RSI and gap-fill capped by the reference); host liquidation, stock session flat and perp maximum 4h by default.'
KILL = 'Retire after at least 20 closes if mean net realized USD per trade is below zero. Retirement disables this catalog ID in runner and seat books.'

NEEDED = {'opening_range': 15, 'vwap': 15, 'ema': 22, 'rsi': 21, 'donchian': 21,
          'funding': 15, 'gap_go': 15, 'gap_fill': 15}


@dataclass(frozen=True)
class Bar:
    start: float
    end: float
    open: float
    high: float
    low: float
    close: float
    n: int
    session: float | None = None
    volume: float | None = None
    weighted_price_sum: float | None = None


@dataclass(frozen=True)
class Features:
    close: float
    previous: float
    upper: float | None = None
    lower: float | None = None
    reference: float | None = None
    prior_reference: float | None = None
    trend: float = 0
    rsi2: float = 50
    funding_apr: float = 0
    opening: float | None = None
    prior_close: float | None = None


def fires(family, side, f):
    direction = 1 if side == 'long' else -1
    advance = direction * (f.close - f.previous)
    if family in ('opening_range', 'donchian'):
        boundary = f.upper if direction == 1 else f.lower
        return boundary is not None and direction * (f.previous - boundary) <= 0 < direction * (f.close - boundary)
    if family in ('vwap', 'ema'):
        return (f.reference is not None and f.prior_reference is not None
                and direction * (f.previous - f.prior_reference) <= 0 < direction * (f.close - f.reference)
                and (family == 'vwap' or direction * f.trend > 0))
    if family == 'rsi':
        return (f.reference is not None and direction * (f.reference - f.close) > 0 and advance > 0
                and direction * (f.rsi2 - 50) <= -40)
    if family == 'funding':
        return advance > 0 and direction * f.funding_apr <= -.30
    if f.opening is None or not f.prior_close:
        return False
    gap = direction * (f.opening / f.prior_close - 1)
    if family == 'gap_go':
        return gap >= .01 and direction * (f.close - f.opening) > 0
    return gap <= -.01 and advance > 0 and direction * (f.prior_close - f.close) > 0


def ema(values, span):
    level = mean(values[:span])
    for value in values[span:]:
        level += 2 / (span + 1) * (value - level)
    return level


def atr(bars):
    return mean(max(b.high-b.low, abs(b.high-a.close), abs(b.low-a.close))
                for a, b in zip(bars[-15:-1], bars[-14:]))


def vwap(bars):
    volume = sum(b.volume or 0 for b in bars)
    if not volume or any(b.weighted_price_sum is None for b in bars):
        return None
    return sum(b.weighted_price_sum for b in bars) / volume
