"""Read-only candle prefilter for the two BTC inside-hour paper experiments."""

from decimal import Decimal
from math import isfinite


HOUR = 3600
ENTRY_MULTIPLIERS = {
    'experiment-0162214833357250f3c46da3': Decimal('1'),
    'experiment-8cbf6ed473619b2b2d43775f': Decimal('1.0002'),
}
ADVERSE_ENTRY = Decimal('1.0005')
TARGET_GAIN = Decimal('1.006')


def _finite_number(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def _hour_range(candle, coin='BTC'):
    if (not isinstance(candle, dict) or candle.get('status', 'ok') != 'ok'
            or candle.get('coin', coin) != coin or candle.get('interval', '1h') != '1h'):
        return None
    start, high, low = (candle.get(key) for key in ('start_ts', 'high', 'low'))
    if (type(start) is not int or start < 0 or start % HOUR
            or candle.get('end_ts', start + HOUR) != start + HOUR
            or not _finite_number(high) or not _finite_number(low) or not 0 < low <= high):
        return None
    return dict(start_ts=start, end_ts=start + HOUR, high=high, low=low)


def prefilter(experiment_id, candles, coverage, now):
    """Evaluate the latest completed hour against its predecessor and prior four-hour high."""
    if not isinstance(experiment_id, str) or experiment_id not in ENTRY_MULTIPLIERS:
        return dict(state='data_unknown', reason='experiment_unsupported')
    if not isinstance(candles, list) or len(candles) != 5:
        return dict(state='data_unknown', reason='five_candles_required')
    hours = [_hour_range(candle) for candle in candles]
    if any(hour is None for hour in hours):
        return dict(state='data_unknown', reason='invalid_candle')
    if any(prior['end_ts'] != later['start_ts'] for prior, later in zip(hours, hours[1:])):
        return dict(state='data_unknown', reason='noncontiguous_candles')

    predecessor, inside = hours[-2:]
    latest_close = inside['end_ts']
    if (not isinstance(coverage, dict) or coverage.get('latest_close') != latest_close
            or type(coverage.get('missing_hours')) is not int or coverage['missing_hours'] != 0
            or coverage.get('stale') is not False):
        return dict(state='data_unknown', reason='coverage_unconfirmed')
    if not _finite_number(now) or not 0 <= now - latest_close < HOUR:
        return dict(state='data_unknown', reason='latest_close_not_fresh')

    ceiling = max(hour['high'] for hour in hours[:-1])
    reply = dict(state='not_inside', experiment_id=experiment_id, comparison_range=predecessor,
                 inside_range=inside, prior_four_hour_high=ceiling, minimum_target=None,
                 latest_age_s=now - latest_close)
    if not (predecessor['low'] < inside['low'] and inside['high'] < predecessor['high']):
        return reply

    # Compare in decimal so an exactly reachable target remains pending.
    target = Decimal(str(inside['high'])) * ENTRY_MULTIPLIERS[experiment_id] * ADVERSE_ENTRY * TARGET_GAIN
    if not isfinite(float(target)):
        return dict(state='data_unknown', reason='invalid_target')
    reply['minimum_target'] = float(target)
    reply['state'] = 'target_cannot_fit' if Decimal(str(ceiling)) < target else 'pending_live_checks'
    return reply
