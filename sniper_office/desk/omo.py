# MIT License
#
# Copyright (c) 2026 omo
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""Office paper gates and optional full exits adapted from omo 48a86f9.

Entry thresholds come from audit.server.ts. Office cash, duplicate-position,
and halt checks stay in the desk engine. Crowd heat uses a host-computed score
from authenticated thesis observations. Its scoring formula is Office-specific.

The exit implementation and public limits were unavailable on 2026-11-26.
The optional profile uses conservative sufficient conditions from positive
cases in exit-rules.test.ts. It omits the unknown hard-stop, stale-thesis and
sell-gate limits, and all partial tranches. Office hard rails still apply.
"""

import math


def _number(value, *, signed=False):
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    return value if signed or value >= 0 else None


def _rule(rule_id, passed, detail):
    return dict(id=rule_id, **{'pass': passed is True}, detail='unknown' if passed is None else detail)


def newborn_fading(age_hours, change_1h_pct):
    return 0 < age_hours < 24 and change_1h_pct < -15


def entry_rules(n):
    """Market-evidence gate results in source order. Missing fields refuse."""
    liquidity = _number(n.get('liquidity_usd'))
    volume = _number(n.get('vol1h_usd'))
    buys = _number(n.get('buys1h'))
    sells = _number(n.get('sells1h'))
    age = _number(n.get('age_h'), signed=True)
    change = _number(n.get('chg1h_pct'), signed=True)
    heat = _number(n.get('fomo'))
    heat = heat if heat is not None and heat <= 100 else None
    socials, site = n.get('socials'), n.get('has_site')
    presence_known = isinstance(socials, (list, tuple)) and all(
        isinstance(url, str) and bool(url.strip()) for url in socials
    ) and type(site) is bool
    return [
        _rule('liquidity_floor', None if liquidity is None else liquidity >= 15000,
              f'pool USD {liquidity} (minimum 15000)'),
        _rule('volume_alive', None if volume is None else volume >= 8000,
              f'1h volume USD {volume} (minimum 8000)'),
        _rule('buy_pressure', None if buys is None or sells is None or not (buys or sells) else buys > sells,
              f'1h buys {buys}, sells {sells}'),
        _rule('not_newborn_fade', None if age is None or change is None else not newborn_fading(age, change),
              f'age {age}h, 1h price change {change}%'),
        _rule('public_presence', bool(socials or site) if presence_known else None,
              'provider lists public links' if socials or site else 'provider lists no public links'),
        _rule('crowd_heat', None if heat is None else 25 <= heat <= 90,
              f'host crowd heat {heat} (range 25 to 90)'),
    ]


# Numerical bounds from the upstream tests' positive cases, not EXIT_LIMITS.
_TEST_BOUNDS = dict(trailing_peak_pct=120, trailing_giveback_pp=50, liquidity_usd=4000,
                    thesis_change_6h_pct=-40, thesis_sells_per_buy=3)
_VERSION = 'omo-48a86f9-test-bounds-v1'
# Keep recognized versions and their evaluator semantics available for open positions.
_BOUNDS_BY_VERSION = {_VERSION: _TEST_BOUNDS}


def exit_profile(policy):
    """Freeze the optional profile. Office stop loss and max hold still apply."""
    cfg = policy.get('omo')
    if not isinstance(cfg, dict) or cfg.get('exit') is not True:
        return dict(enabled=False)
    return dict(enabled=True, version=_VERSION, **_TEST_BOUNDS)


def evaluate_exit(profile, inputs):
    """Return (fraction, fired rule IDs, tranche); no partial positions in v1."""
    if not profile or profile.get('enabled') is not True:
        return 0, [], None
    version = profile.get('version')
    bounds = _BOUNDS_BY_VERSION.get(version) if isinstance(version, str) else None
    if bounds is None or any(profile.get(field) != value for field, value in bounds.items()):
        return 0, [], None
    peak = _number(inputs.get('peakPct'), signed=True)
    unrealized = _number(inputs.get('unrealizedPct'), signed=True)
    liquidity = _number(inputs.get('liquidityUsd'))
    change = _number(inputs.get('chg6h'), signed=True)
    buys = _number(inputs.get('buys'))
    sells = _number(inputs.get('sells'))
    fired = []
    if (peak is not None and unrealized is not None and peak >= profile['trailing_peak_pct']
            and peak - unrealized >= profile['trailing_giveback_pp']):
        fired.append('exit_trailing_stop')
    if liquidity is not None and liquidity <= profile['liquidity_usd']:
        fired.append('exit_liquidity_break')
    if (change is not None and change <= profile['thesis_change_6h_pct']
            and buys is not None and sells is not None and sells >= max(buys, 1) * profile['thesis_sells_per_buy']):
        fired.append('exit_thesis_invalidated')
    return int(bool(fired)), fired, None
