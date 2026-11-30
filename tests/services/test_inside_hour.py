import json
from types import SimpleNamespace

import pytest

from sniper_office import markets
from sniper_office.plugins import Host


BASE = 'experiment-0162214833357250f3c46da3'
BUFFERED = 'experiment-8cbf6ed473619b2b2d43775f'
END = 1796022000  # Nov 30 07:00 UTC
HOUR = 3600


@pytest.fixture
def window():
    bars = [dict(start_ts=END - (5 - i) * HOUR, high=100.62, low=90, status='ok') for i in range(5)]
    bars[1]['high'] = 100.66
    bars[-1].update(high=100, low=95)
    coverage = dict(latest_close=END, missing_hours=0, stale=False)
    return bars, coverage


def run(window, experiment=BASE, now=END + 30):
    host = Host({})
    markets.register(host)
    tool = host.tools['inside_hour_prefilter']
    assert tool.group == 'office'
    bars, coverage = window
    result = tool.handler(SimpleNamespace(clock=lambda: now), experiment_id=experiment,
                          candles=bars, coverage=coverage)
    assert not result.get('isError')
    return json.loads(result['content'][0]['text'])


def test_applies_both_experiments_to_the_same_four_bar_ceiling(window):
    base, buffered = (run(window, experiment) for experiment in (BASE, BUFFERED))
    assert base['state'] == 'pending_live_checks'
    assert buffered['state'] == 'target_cannot_fit'
    for reply, target in [(base, 100.6503), (buffered, 100.67043006)]:
        assert reply['comparison_range'] == dict(start_ts=END - 2 * HOUR, end_ts=END - HOUR,
                                                 high=100.62, low=90)
        assert reply['prior_four_hour_high'] == 100.66
        assert reply['minimum_target'] == target


@pytest.mark.parametrize('experiment,target', [(BASE, 100.6503), (BUFFERED, 100.67043006)])
def test_target_touching_ceiling_still_requires_live_checks(window, experiment, target):
    bars, _ = window
    bars[0]['high'] = target
    bars[1]['high'] = 100.62
    assert run(window, experiment)['state'] == 'pending_live_checks'


@pytest.mark.parametrize('edge', ['high', 'low'])
def test_equal_predecessor_boundary_is_not_inside(window, edge):
    bars, _ = window
    bars[-1][edge] = bars[-2][edge]
    result = run(window)
    assert result['state'] == 'not_inside'
    assert result['comparison_range'][edge] == bars[-2][edge]
    assert result['minimum_target'] is None


def test_head_example_low_breaks_containment_for_both_experiments(window):
    bars, _ = window
    bars[-2].update(high=60605, low=60017)
    bars[-1].update(high=60187, low=59926)
    for experiment in (BASE, BUFFERED):
        assert run(window, experiment)['state'] == 'not_inside'


@pytest.mark.parametrize('now', [END - 1, END + HOUR, None])
def test_future_stale_or_unknown_clock_cannot_score(window, now):
    assert run(window, now=now)['state'] == 'data_unknown'


@pytest.mark.parametrize('which', ['short', 'gap', 'unordered', 'marked_missed', 'unaligned',
                                  'nonfinite', 'reversed_prices', 'reported_gap',
                                  'stale_coverage', 'absent_coverage', 'wrong_close',
                                  'wrong_coin', 'wrong_interval', 'partial_end'])
def test_incomplete_or_invalid_candle_evidence_cannot_score(window, which):
    bars, coverage = window
    if which == 'short':
        bars.pop(0)
    elif which == 'gap':
        bars[0]['start_ts'] -= HOUR
    elif which == 'unordered':
        bars[0], bars[1] = bars[1], bars[0]
    elif which == 'marked_missed':
        bars[0]['status'] = 'missed'
    elif which == 'unaligned':
        for bar in bars:
            bar['start_ts'] += 1
        coverage['latest_close'] += 1
    elif which == 'nonfinite':
        bars[0]['high'] = float('inf')
    elif which == 'reversed_prices':
        bars[0]['high'] = 1
    elif which == 'reported_gap':
        coverage['missing_hours'] = 1
    elif which == 'stale_coverage':
        coverage['stale'] = True
    elif which == 'absent_coverage':
        coverage.clear()
    elif which == 'wrong_close':
        coverage['latest_close'] -= HOUR
    elif which == 'wrong_coin':
        bars[0]['coin'] = 'ETH'
    elif which == 'wrong_interval':
        bars[0]['interval'] = '5m'
    elif which == 'partial_end':
        bars[0]['end_ts'] = bars[0]['start_ts'] + 300
    assert run(window)['state'] == 'data_unknown'
