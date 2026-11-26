import pytest

from sniper_office.desk import omo


def good_entry():
    return dict(liquidity_usd=15000, vol1h_usd=8000, buys1h=11, sells1h=10,
                chg1h_pct=-15, fomo=50, age_h=2, socials=['https://example.org/social'], has_site=False)


def rules(inputs):
    return {item['id']: item for item in omo.entry_rules(inputs)}


def test_entry_uses_audited_thresholds():
    assert all(item['pass'] for item in rules(good_entry()).values())
    rows = rules(dict(good_entry(), liquidity_usd=14999, vol1h_usd=7999, buys1h=10,
                      chg1h_pct=-15.01, socials=[]))
    assert list(rows) == ['liquidity_floor', 'volume_alive', 'buy_pressure', 'not_newborn_fade', 'public_presence', 'crowd_heat']
    assert [key for key, item in rows.items() if item['pass']] == ['crowd_heat']


@pytest.mark.parametrize('field,rule', [
    ('liquidity_usd', 'liquidity_floor'), ('vol1h_usd', 'volume_alive'), ('buys1h', 'buy_pressure'),
    ('age_h', 'not_newborn_fade'), ('chg1h_pct', 'not_newborn_fade'), ('socials', 'public_presence'),
    ('has_site', 'public_presence'), ('fomo', 'crowd_heat'),
])
def test_entry_unknown_is_never_a_pass(field, rule):
    assert rules(dict(good_entry(), **{field: None}))[rule] == {'id': rule, 'pass': False, 'detail': 'unknown'}


def test_zero_flow_is_unknown_and_24h_is_outside_newborn_window():
    assert rules(dict(good_entry(), buys1h=0, sells1h=0))['buy_pressure']['detail'] == 'unknown'
    assert rules(dict(good_entry(), age_h=24, chg1h_pct=-50))['not_newborn_fade']['pass']


@pytest.mark.parametrize('obs,reason', [
    ({'peakPct':120, 'unrealizedPct':70}, 'exit_trailing_stop'),
    ({'liquidityUsd':4000}, 'exit_liquidity_break'),
    ({'chg6h':-40, 'buys':100, 'sells':300}, 'exit_thesis_invalidated'),
    ({'chg6h':-45, 'buys':0, 'sells':50}, 'exit_thesis_invalidated'),
])
def test_full_exit_on_source_test_bounds_only_when_enabled(obs, reason):
    assert omo.evaluate_exit(omo.exit_profile({}), obs) == (0, [], None)
    profile = omo.exit_profile({'omo': {'exit': True}})
    assert omo.evaluate_exit(profile, obs) == (1, [reason], None)
    assert omo.evaluate_exit(profile, {}) == (0, [], None)


def test_subthreshold_peak_and_profit_alone_do_not_exit():
    profile = omo.exit_profile({'omo': {'exit': True}})
    for obs in ({'peakPct':40, 'unrealizedPct':-5}, {'unrealizedPct':150},
                {'chg6h':-40, 'buys':None, 'sells':300}, {'chg6h':-40, 'buys':0, 'sells':0},
                {'liquidityUsd':4001}):
        assert omo.evaluate_exit(profile, obs) == (0, [], None)


@pytest.mark.parametrize('score,passed', [(0,False), (24.9,False), (25,True), (90,True), (90.1,False), (100,False)])
def test_crowd_heat_band(score, passed):
    assert rules(dict(good_entry(), fomo=score))['crowd_heat']['pass'] is passed
