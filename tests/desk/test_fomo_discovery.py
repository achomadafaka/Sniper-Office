from sniper_office.desk import fomo_discovery as FD


def test_demo_ranks_repeat_winner_and_skips_devs():
    FD.demo()


def test_single_coin_and_excluded_traders_are_not_leads():
    docs = [dict(state='known', mint='M1', holders=[dict(user_id='x', realized_pnl_usd=9.0), dict(user_id='y', realized_pnl_usd=9.0)]),
            dict(state='known', mint='M2', holders=[dict(user_id='y', realized_pnl_usd=9.0)])]
    assert FD.candidates(docs, exclude=['y'])['candidates'] == []
    assert [c['user_id'] for c in FD.candidates(docs)['candidates']] == ['y']


def test_unknown_and_unlinked_rows_ignored():
    docs = [dict(state='unknown'), dict(state='known', mint='M1', holders=[dict(user_id=None, realized_pnl_usd=5.0)])]
    assert FD.candidates(docs)['candidates'] == []


def test_losers_never_become_leads():
    docs = [dict(state='known', mint='M1', holders=[dict(user_id='z', realized_pnl_usd=-3.0)]),
            dict(state='known', mint='M2', holders=[dict(user_id='z', realized_pnl_usd=-4.0)])]
    assert FD.candidates(docs)['candidates'] == []


def test_holder_changes_baseline_then_new_dev_and_moves():
    before = dict(state='known', holders=[dict(user_id='a', value_usd=10.0), dict(user_id='b', value_usd=4.0)])
    after = dict(state='known', holders=[dict(user_id='a', value_usd=30.0), dict(user_id='c', value_usd=1.0, is_dev=True)])
    assert FD.holder_changes(None, after) == dict(state='baseline', holders=2)
    out = FD.holder_changes(before, after)
    assert out['state'] == 'changed' and out['new'] == ['c'] and out['dropped'] == ['b']
    assert out['moved'] == [dict(user_id='a', before_usd=10.0, after_usd=30.0)] and out['new_dev_holders'] == ['c']
