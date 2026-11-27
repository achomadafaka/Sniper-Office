from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Event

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


def test_waiting_readers_queue_for_successive_turns_instead_of_failing(tmp_path):
    db, slept = tmp_path / 'gt.db', []
    GS.get(URL, lambda url: ({'data': 0}, None), now=1000, path=db)                 # turn taken until 1003
    fetch = lambda url: ({'data': url}, None)
    a = GS.read(URL + '&a', fetch, now=1001, path=db, wait_s=10, sleep=slept.append)
    b = GS.read(URL + '&b', fetch, now=1001, path=db, wait_s=10, sleep=slept.append)
    assert a[0] == {'data': URL + '&a'} and b[0] == {'data': URL + '&b'}
    assert slept == [2, 5] and (a[2], b[2]) == (1003, 1006)                           # reserved 1003, then 1006
    assert GS.read(URL + '&c', fetch, now=1001, path=db, wait_s=3)[1] == 'rate_limited'   # next turn 1009 is too far


def test_waiter_rechecks_shared_cooldown_after_waking(tmp_path, monkeypatch):
    db = tmp_path / 'gt.db'
    now = 1001.
    monkeypatch.setattr(GS.time, 'time', lambda: now)
    GS.get(URL, lambda _: ({'data': 'chart'}, None), now=1000, path=db)

    def wait(seconds):
        nonlocal now
        now += seconds
        with sqlite3.connect(db) as conn:
            conn.execute('UPDATE pace SET next_ok=?', (now + GS.BACKOFF_S,))

    calls = []
    result = GS.read(URL + '&tape', lambda url: (calls.append(url), None), path=db, wait_s=10, sleep=wait)
    assert result == (None, 'rate_limited', None, False)
    assert not calls


def test_waiter_rechecks_the_actual_slot_and_cache_after_a_competing_reader(tmp_path, monkeypatch):
    db = tmp_path / 'gt.db'
    now = 1001.
    monkeypatch.setattr(GS.time, 'time', lambda: now)
    GS.get(URL, lambda _: ({'data': 'chart'}, None), now=1000, path=db)
    shared = URL + '&tape'
    dispatch = []

    def fetch(url):
        dispatch.append((url, now))
        return {'data': 'tape'}, None

    def wait(seconds):
        nonlocal now
        now += seconds
        assert GS.read(shared, fetch, path=db) == ({'data': 'tape'}, None, 1003, False)

    assert GS.read(shared, fetch, path=db, wait_s=10, sleep=wait) == ({'data': 'tape'}, None, 1003, True)
    assert dispatch == [(shared, 1003)]


def test_429_backoff_is_based_on_response_clock_and_never_shortens_a_later_deadline(tmp_path, monkeypatch):
    now = 1000.
    monkeypatch.setattr(GS.time, 'time', lambda: now)
    for later_deadline in (None, 1050.):
        db = tmp_path / f'{later_deadline}.db'
        now = 1000.

        def rate_limited(_):
            nonlocal now
            now += 8
            if later_deadline is not None:
                with sqlite3.connect(db) as conn:
                    conn.execute('UPDATE pace SET next_ok=?', (later_deadline,))
            return None, 'rate_limited'

        assert GS.read(URL, rate_limited, path=db)[1] == 'rate_limited'
        with sqlite3.connect(db) as conn:
            assert conn.execute('SELECT next_ok FROM pace').fetchone() == (later_deadline or 1038.,)


def test_cancelling_a_pending_wait_wakes_the_reader_without_taking_a_slot(tmp_path, monkeypatch):
    db = tmp_path / 'gt.db'
    assert GS.get(URL, lambda _: ({'data': 'chart'}, None), now=1000, path=db)[1] is None
    stop, waiting = Event(), Event()
    wait = stop.wait
    calls = []

    def signal_wait(timeout):
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(stop, 'wait', signal_wait)
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(GS.read, URL + '&tape', lambda url: calls.append(url),
                                 now=1001, path=db, wait_s=10, stop=stop)
        try:
            assert waiting.wait(1)
        finally:
            stop.set()
        assert result.result(timeout=1) == (None, 'shared_wait_cancelled', None, False)
    assert not calls
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT next_ok FROM pace').fetchone() == (1003.,)
