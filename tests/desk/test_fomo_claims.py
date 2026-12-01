from sniper_office.desk import fomo_claims as FC


def test_demo_counts_copied_and_self_repeated_claims():
    FC.demo()


def test_unrelated_and_missing_text_stay_separate():
    out = FC.summarize([dict(author='a', text=None), dict(author=None, text='x y z w v u'), 'junk'])
    assert out['thesis_count'] == 2 and out['independent_claims'] == 2 and out['copied_claims'] == 0


def test_url_only_difference_still_counts_as_copy():
    t = 'Strong accumulation here with clean chart and locked liquidity for the next leg'
    out = FC.summarize([dict(author='a', text=t, time='2026-12-01T01:00:00Z'),
                        dict(author='b', text=t + ' https://x.example/abc', time='2026-12-01T02:00:00Z')])
    assert out['copied_claims'] == 1 and out['independent_claims'] == 1
