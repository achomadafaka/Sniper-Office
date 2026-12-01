from sniper_office.desk import fomo_graph as G


def test_demo_flags_only_timed_shared_coins():
    G.demo()


def test_holders_link_but_never_count_as_timing():
    obs = [('a', 'M1', None), ('a', 'M2', None), ('b', 'M1', None), ('b', 'M2', None)]
    pair = G.relationships(obs)['pairs'][0]
    assert pair['shared'] == ['M1', 'M2'] and pair['entered_together'] == [] and pair['pattern'] is False


def test_observation_builders_drop_unknown_and_unlinked():
    assert G.observations_from_holders(dict(state='unknown')) == []
    assert G.observations_from_holders(dict(state='known', mint='M1', holders=[dict(user_id=None), dict(user_id='u')])) == [('u', 'M1', None)]
    doc = dict(state='known', user_id='u', mint='M1', active=[dict(opened_at=5)], closed=[dict(opened_at=None)])
    assert G.observations_from_trades(doc) == [('u', 'M1', 5), ('u', 'M1', None)]
