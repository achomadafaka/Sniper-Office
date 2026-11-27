from sniper_office.desk import gt_shared as GS

URL = 'https://api.geckoterminal.com/api/v2/networks/solana/pools/P/ohlcv/minute?aggregate=1'


def test_fresh_body_is_shared_and_a_second_request_waits_its_turn(tmp_path):
    db = tmp_path / 'gt.db'
    calls = []
    fetch = lambda url: (calls.append(url), ({'data': len(calls)}, None))[1]
    assert GS.get(URL, fetch, now=1000, path=db) == ({'data': 1}, None)
    assert GS.get(URL, lambda url: (_ for _ in ()).throw(AssertionError('must not fetch')), now=1030, path=db) == ({'data': 1}, None)   # another process, fresh
    other = URL + '&limit=5'
    assert GS.get(other, fetch, now=1001, path=db) == (None, 'rate_limited')       # shared pace: too soon, nothing cached for this URL
    assert GS.get(URL, fetch, now=1061.5, path=db) == ({'data': 2}, None)          # stale and its turn: refetched
    assert len(calls) == 2


def test_429_backs_off_for_everyone_and_serves_the_last_good_body(tmp_path):
    db = tmp_path / 'gt.db'
    GS.get(URL, lambda url: ({'data': 'good'}, None), now=1000, path=db)
    assert GS.get(URL, lambda url: (None, 'rate_limited'), now=1100, path=db) == ({'data': 'good'}, None)
    refused = lambda url: (_ for _ in ()).throw(AssertionError('backoff must hold'))
    assert GS.get(URL + '&x=1', refused, now=1120, path=db) == (None, 'rate_limited')
    assert GS.get(URL, lambda url: (None, 'http_500'), now=1000 + GS.STALE_S + 200, path=db) == (None, 'http_500')   # too old to serve


def test_unusable_cache_file_falls_back_to_the_direct_fetch(tmp_path):
    blocker = tmp_path / 'file'
    blocker.write_text('x')
    assert GS.get(URL, lambda url: ({'ok': 1}, None), now=1, path=blocker / 'gt.db') == ({'ok': 1}, None)
