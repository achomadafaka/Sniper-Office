from datetime import datetime, timezone
import json
import sqlite3
from threading import Event, Thread

import pytest

from sniper_office.desk import gt_shared as GS


NOW = 1_800_000_000.
POOL = '0x' + '3' * 40
MINT = '0x' + 'a' * 40
QUOTE = '0x' + 'b' * 40
URL = f'https://api.geckoterminal.com/api/v2/networks/bsc/pools/{POOL}/trades'


def trade(ident, usd, age, *, buy=True, mint=MINT):
    other_side, candidate = QUOTE, mint
    if not buy:
        other_side, candidate = candidate, other_side
    return dict(id=ident, type='trade', attributes=dict(
        from_token_address=other_side, to_token_address=candidate,
        volume_in_usd=str(usd), kind='sell' if buy else 'buy',
        block_timestamp=datetime.fromtimestamp(NOW - age, timezone.utc).isoformat(),
    ))


def tape(tmp_path, rows, *, network='bsc', pool=POOL, mint=MINT):
    from sniper_office.services import omo_pool_trades as T

    def fetch(url):
        assert url == URL
        return dict(data=rows), None

    return T.read(network, pool, mint, NOW, get=fetch, cache_path=tmp_path / 'gt.db')


def test_exact_token_direction_usd_thresholds_and_ranked_prints(tmp_path):
    rows = [trade('a', 20, 3600), trade('b', 100, 1, mint='0x' + 'A' * 40),
            trade('c', 1000, 10), trade('d', 1010, 4), trade('e', 1300, 30),
            trade('f', 42, 20, buy=False), trade('g', 2200, 1, buy=False),
            trade('g', 2200, 1, buy=False), trade('old', 7000, 3601),
            trade('future', 7500, -1), trade('other', 6000, 1, mint='0x' + 'c' * 40)]
    result = tape(tmp_path, rows)
    assert result['state'] == 'fresh'
    assert result['window_s'] == 3600
    assert result['trades_n'] == 7
    assert result['buckets'] == {
        'retail': {'buy_n': 1, 'buy_usd': 20., 'sell_n': 1, 'sell_usd': 42.},
        'mid': {'buy_n': 2, 'buy_usd': 1100., 'sell_n': 0, 'sell_usd': 0.},
        'whale': {'buy_n': 2, 'buy_usd': 2310., 'sell_n': 1, 'sell_usd': 2200.},
    }
    assert result['largest_buys'] == [dict(usd=1300., age_s=30), dict(usd=1010., age_s=4), dict(usd=1000., age_s=10)]
    assert result['largest_sells'] == [dict(usd=2200., age_s=1), dict(usd=42., age_s=20)]
    assert result['net_whale_usd'] == 110.


def test_capped_recency_is_a_partial_sample(tmp_path):
    result = tape(tmp_path, [trade(str(i), 100, i) for i in range(300)])
    assert result['state'] == 'fresh' and result['trades_n'] == result['listed_n'] == 300
    assert result['sample_limited'] and result['reason'] == 'trade_list_capped_within_window'


def test_exact_mint_binding_and_malformed_rows_are_not_quiet_flow(tmp_path):
    wrong = tape(tmp_path / 'wrong', [trade('unrelated', 1010, 2, mint='0x' + 'c' * 40)])
    assert wrong['state'] == 'unavailable' and wrong['reason'] == 'trades_token_mismatch'
    for i, rows in enumerate(({}, [None], [trade('a', 'Infinity', 20)], [trade('b', -1, 20)])):
        bad = tape(tmp_path / str(i), rows)
        assert bad['state'] == 'unavailable' and bad['reason'] == 'trades_unreadable'
        assert 'net_whale_usd' not in bad


def test_valid_window_reports_quiet_sample_and_nonfinite_aggregate_is_rejected(tmp_path):
    quiet = tape(tmp_path / 'quiet', [trade('older', 8000, 3700)])
    assert quiet['state'] == 'fresh' and quiet['trades_n'] == 0 and quiet['net_whale_usd'] == 0
    extreme = tape(tmp_path / 'extreme', [trade('first', '1e308', 1), trade('second', '1e308', 2)])
    assert extreme['state'] == 'unavailable' and extreme['reason'] == 'trades_volume_unreadable'


def test_net_whale_uses_unrounded_bucket_totals(tmp_path):
    result = tape(tmp_path, [trade('a', '1100.004', 1), trade('b', '1200.006', 1, buy=False)])
    assert result['buckets']['whale']['buy_usd'] == 1100
    assert result['buckets']['whale']['sell_usd'] == 1200.01
    assert result['net_whale_usd'] == -100.


def test_unsupported_chain_and_unbound_pool_never_request(tmp_path):
    assert tape(tmp_path, [], network='robinhood')['reason'] == 'trades_not_available_on_chain'
    assert tape(tmp_path, [], pool='0x../path')['reason'] == 'bad_pool_or_mint'
    assert not (tmp_path / 'gt.db').exists()


def test_shared_chart_slot_applies_to_tape_and_cached_sample_labels_source_age(tmp_path):
    from sniper_office.services import omo_pool_trades as T

    db = tmp_path / 'gt.db'
    chart = URL.removesuffix('/trades') + '/ohlcv/minute'
    calls = []

    def fetch(url):
        calls.append(url)
        return {'data': [trade('a', 100, 1)]}, None

    assert GS.get(chart, fetch, now=NOW - 1, path=db)[1] is None
    limited = T.read('bsc', POOL, MINT, NOW, get=fetch, cache_path=db)
    fresh = T.read('bsc', POOL, MINT, NOW + 3, get=fetch, cache_path=db)
    cached = T.read('bsc', POOL, MINT, NOW + 18, get=fetch, cache_path=db)
    assert (limited['state'], limited['reason']) == ('unavailable', 'rate_limited')
    assert (fresh['state'], fresh['age_s']) == ('fresh', 0)
    assert (cached['state'], cached['age_s'], cached['fetched_at']) == ('cached', 15, NOW + 3)
    assert cached['largest_buys'] == [dict(usd=100., age_s=19)]
    assert calls == [chart, URL]


def test_tape_never_falls_back_to_unshared_read_and_labels_stale_cache_on_429(tmp_path):
    from sniper_office.services import omo_pool_trades as T

    db = tmp_path / 'gt.db'
    fresh = T.read('bsc', POOL, MINT, NOW, get=lambda url: ({'data': [trade('a', 650, 5)]}, None), cache_path=db)
    cached = T.read('bsc', POOL, MINT, NOW + 61, get=lambda url: (None, 'rate_limited'), cache_path=db)
    assert fresh['state'] == 'fresh'
    assert (cached['state'], cached['reason'], cached['age_s']) == ('cached', 'rate_limited', 61)

    def forbidden(url):
        raise AssertionError('shared pace could not authorize a new read')

    blocker = tmp_path / 'file'
    blocker.write_text('x')
    unavailable = T.read('bsc', POOL, MINT, NOW, get=forbidden, cache_path=blocker / 'gt.db')
    assert (unavailable['state'], unavailable['reason']) == ('unavailable', 'shared_cache_unavailable')
    assert GS.get(URL + '?unseen', forbidden, now=NOW + 62, path=db) == (None, 'rate_limited')
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE bodies SET fetched_at='corrupt-clock' WHERE url=?", (URL,))
    unavailable = T.read('bsc', POOL, MINT, NOW + 63, get=forbidden, cache_path=db)
    assert (unavailable['state'], unavailable['reason']) == ('unavailable', 'shared_cache_unavailable')


def test_cached_tape_reports_the_unobserved_tail_of_the_current_window(tmp_path):
    from sniper_office.services import omo_pool_trades as T

    db = tmp_path / 'gt.db'
    fresh = T.read('bsc', POOL, MINT, NOW, get=lambda _: ({'data': [trade('a', 20, 3)]}, None), cache_path=db)
    assert fresh['state'] == 'fresh' and not fresh['sample_limited']
    cached = T.read('bsc', POOL, MINT, NOW + 75, get=lambda _: (None, 'rate_limited'), cache_path=db)
    assert (cached['state'], cached['age_s'], cached['reason']) == ('cached', 75, 'rate_limited')
    assert cached['sample_limited'] and cached['missing_tail_s'] == 75
    assert cached['largest_buys'] == [dict(usd=20., age_s=78)]


def candidate(symbol, mint, required, *, pool=POOL):
    return dict(symbol=symbol, model_symbol=symbol, network='bsc', mint=mint, pool=pool,
                source='j7', required_verdict=required, market=dict(state='observed', price_usd=1.,
                    fomo_theses=dict(state='known', fetched_at=NOW, theses=[dict(author='example', pnl_pct=27)])))


def _paced_clock(monkeypatch):
    now = NOW
    original = GS.read

    def wait(seconds):
        nonlocal now
        now += seconds

    def shared(*args, **kwargs):
        return original(*args, **dict(kwargs, sleep=wait))

    monkeypatch.setattr(GS, 'read', shared)
    return lambda: now


def test_cycle_waits_for_a_shared_slot_and_passes_delayed_tape_to_the_model(tmp_path, monkeypatch):
    from sniper_office.services import omo_pipeline as P, omo_runtime as R

    clock = _paced_clock(monkeypatch)
    monkeypatch.setattr(GS, 'PATH', tmp_path / 'gt.db')
    chart = URL.removesuffix('/trades') + '/ohlcv/minute'
    assert GS.get(chart, lambda _: ({'data': []}, None), now=NOW - 1)[1] is None
    calls, prompts = [], []
    row = candidate('BASE', MINT, True)

    def fetch(url):
        calls.append((url, clock()))
        return dict(data=[trade('after-cycle-start', 2200, -1)]), None

    def reason(_system, package):
        prompts.append(json.loads(R.bounded_prompt(package)))
        return dict(text=json.dumps(dict(verdicts=[dict(symbol='BASE', call='pass', reason='fixture')])))

    with sqlite3.connect(':memory:') as conn:
        cycle = P.cycle(conn, gather=lambda _: dict(candidates=[row]), reason=reason,
                        place=lambda *a: None, clock=clock, charts=False, pool_trade_get=fetch)
    assert cycle['state'] == 'completed'
    assert calls == [(URL, NOW + 2)]
    tape = cycle['evidence_receipts'][0]['pool_trades_60m']
    assert tape == prompts[0]['candidates'][0]['market']['pool_trades_60m']
    assert (tape['state'], tape['trades_n'], tape['fetched_at'], tape['net_whale_usd']) == ('fresh', 1, NOW + 2, 2200.)
    assert tape['fetched_at'] <= cycle['thinking_at']


def test_tape_batch_has_one_wait_budget_even_with_several_required_pools(tmp_path, monkeypatch):
    from sniper_office.services import omo_pool_trades as T

    clock = _paced_clock(monkeypatch)
    monkeypatch.setattr(GS, 'PATH', tmp_path / 'gt.db')
    chart = URL.removesuffix('/trades') + '/ohlcv/minute'
    assert GS.get(chart, lambda _: (None, 'rate_limited'), now=NOW)[1] == 'rate_limited'
    rows = [candidate(f'PAIR{n}', MINT, True, pool='0x' + str(n) * 40) for n in range(1, 5)]
    calls = []

    def fetch(url):
        calls.append((url, clock()))
        return dict(data=[trade('a', 2200, 3)]), None

    T.collect(rows, fetch, clock)
    assert calls == [(URL.replace(POOL, rows[i]['pool']), NOW + 30 + 3 * i) for i in range(2)]
    tapes = [row['market']['pool_trades_60m'] for row in rows]
    assert [tape['state'] for tape in tapes] == ['fresh', 'fresh', 'unavailable', 'unavailable']
    assert [tape['reason'] for tape in tapes] == [None, None, 'rate_limited', 'rate_limited']


@pytest.mark.parametrize('failed', [False, True])
def test_background_tape_preserves_completed_aliases_and_leaves_inflight_read_out(tmp_path, monkeypatch, failed):
    from sniper_office.services import omo_pool_trades as T

    monkeypatch.setattr(GS, 'PATH', tmp_path / 'gt.db')
    pool_two, pool_three = '0x' + '4' * 40, '0x' + '5' * 40
    rows = [candidate('BASE', MINT, True), candidate('QUOTE', QUOTE, True),
            candidate('OPTIONAL', MINT, False, pool=pool_three),
            candidate('LATE', MINT, True, pool=pool_two), candidate('CANCELLED', MINT, True, pool=pool_three)]
    in_flight, release, returned = Event(), Event(), Event()
    now = NOW
    calls, workers = [], []

    def thread(*args, **kwargs):
        worker = Thread(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(T, 'Thread', thread)

    def get(url):
        nonlocal now
        calls.append(url)
        now += GS.MIN_INTERVAL_S
        if url == URL:
            if failed:
                raise RuntimeError('provider transport failed')
            return {'data': [trade('a', 2200, 1)]}, None
        in_flight.set()
        assert release.wait(2)
        returned.set()
        return {'data': [trade('b', 4300, 1)]}, None

    job = T.TapeRead(rows, get, lambda: now)
    try:
        assert in_flight.wait(2)
        tapes = job.finish()
        assert not returned.is_set()
        assert tapes[2:] == [None, None, None]
        assert all(T.FIELD not in row['market'] for row in rows)
        if failed:
            assert [(t['state'], t['reason']) for t in tapes[:2]] == [('unavailable', 'trades_read_failed')] * 2
        else:
            assert [t['net_whale_usd'] for t in tapes[:2]] == [2200., -2200.]
    finally:
        release.set()
    (worker,) = workers
    worker.join(2)
    assert returned.is_set() and not worker.is_alive()
    assert job.finish() == tapes
    assert calls == [URL, URL.replace(POOL, pool_two)]


@pytest.mark.parametrize('bad_deadline', ['bad-allowance', float('inf'), float('-inf')])
def test_invalid_shared_pace_keeps_optional_tape_out_of_ordinary_order_path(tmp_path, monkeypatch, bad_deadline):
    from sniper_office.services import omo_pipeline as P

    db = tmp_path / 'gt.db'
    monkeypatch.setattr(GS, 'PATH', db)
    chart = URL.removesuffix('/trades') + '/ohlcv/minute'
    assert GS.get(chart, lambda _: ({'data': []}, None), now=NOW - 5) == ({'data': []}, None)
    with sqlite3.connect(db) as conn:
        conn.execute('UPDATE pace SET next_ok=?', (bad_deadline,))

    def forbidden(_):
        raise AssertionError('an invalid shared allowance cannot authorize a tape request')

    verdicts = [dict(symbol='BASE', call='buying', reason='observed entry evidence')]
    with sqlite3.connect(':memory:') as conn:
        cycle = P.cycle(conn, gather=lambda _: dict(candidates=[candidate('BASE', MINT, True)]),
                        reason=lambda *_: dict(text=json.dumps(dict(verdicts=verdicts))),
                        place=lambda *_: dict(state='queued'), clock=lambda: NOW, charts=False, pool_trade_get=forbidden)
    assert cycle['state'] == 'completed'
    assert cycle['orders'][0]['state'] == 'queued'
    assert cycle['evidence_receipts'][0]['pool_trades_60m']['reason'] == 'shared_cache_unavailable'
    assert GS.get(chart, lambda _: ({'data': 'legacy-fallback'}, None), now=NOW + GS.FRESH_S) == (
        {'data': 'legacy-fallback'}, None)


def test_a_failed_pool_read_is_shared_by_exact_pool_aliases(monkeypatch):
    from sniper_office.services import omo_pool_trades as T

    pool = '0x' + 'c' * 40
    rows = [candidate('BASE', MINT, True, pool=pool),
            candidate('QUOTE', QUOTE, True, pool='0x' + 'C' * 40)]
    calls = []

    def shared(url, fetch, *, now, **kwargs):
        calls.append((url, now))
        return None, 'rate_limited', None, False

    monkeypatch.setattr(GS, 'read', shared)
    T.collect(rows, None, lambda: NOW)
    assert calls == [(URL.replace(POOL, pool), NOW)]
    assert [r['market']['pool_trades_60m']['reason'] for r in rows] == ['rate_limited', 'rate_limited']


def test_required_pool_reads_are_once_per_pool_and_visible_in_receipt_and_same_candidate_prompt(tmp_path, monkeypatch):
    from sniper_office.services import omo_pipeline as P, omo_runtime as R

    monkeypatch.setattr(GS, 'PATH', tmp_path / 'gt.db')
    rows = [candidate('BASE', MINT, True), candidate('QUOTE', QUOTE, True),
            candidate('OPTIONAL', '0x' + 'c' * 40, False, pool='0x' + '4' * 40)]
    fetches, packages = [], []

    def fetch(url):
        fetches.append(url)
        return dict(data=[trade('buy', 2000, 1)]), None

    def reason(system, package):
        packages.append(json.loads(R.bounded_prompt(package)))
        verdicts = [dict(symbol=row['symbol'], call='pass', reason='fixture') for row in rows]
        return dict(text=json.dumps(dict(verdicts=verdicts)))

    with sqlite3.connect(':memory:') as conn:
        cycle = P.cycle(conn, gather=lambda _: dict(candidates=rows), reason=reason, place=lambda *a: None,
                        clock=lambda: NOW, charts=False, pool_trade_get=fetch)
    assert fetches == [URL]
    assert cycle['state'] == 'completed'
    expected = {'BASE': 2000., 'QUOTE': -2000.}
    (prompt,) = packages
    for visible, receipt in zip(prompt['candidates'], cycle['evidence_receipts']):
        market = visible['market']
        assert market['thesis_facts']['authors']['median_pnl_pct'] == 27
        if visible['symbol'] in expected:
            assert receipt['pool_trades_60m'] == market['pool_trades_60m']
            assert market['pool_trades_60m']['net_whale_usd'] == expected[visible['symbol']]
        else:
            assert 'pool_trades_60m' not in receipt and 'pool_trades_60m' not in market


def test_pool_trade_additions_never_evict_existing_prompt_facts(tmp_path, monkeypatch):
    from sniper_office.services import omo_runtime as R

    summary = tape(tmp_path, [trade('a', 2000, 25)])
    row = candidate('BASE', MINT, True)
    package = dict(candidates=[row], notes='Existing context', triggers=[dict(kind='scanner')])
    baseline = R.bounded_prompt(package)
    row['market']['pool_trades_60m'] = summary
    enriched = json.loads(R.bounded_prompt(package))
    assert enriched['candidates'][0]['market'].pop('pool_trades_60m') == summary
    assert enriched == json.loads(baseline)
    monkeypatch.setattr(R, 'PROMPT_BYTES', len(baseline.encode('utf-8')))
    dropped = []
    assert R.bounded_prompt(package, dropped=dropped) == baseline
    assert 'pool_trades_60m' in dropped


def test_optional_tape_never_uses_space_after_held_positions_were_omitted(tmp_path, monkeypatch):
    from sniper_office.services import omo_runtime as R

    row = candidate('BASE', MINT, True)
    package = dict(candidates=[row], follow_up=dict(entry='reclaim 1'))
    baseline = R.bounded_prompt(package)
    row['market']['pool_trades_60m'] = tape(tmp_path, [trade('a', 2000, 25)])
    tape_bytes = len(R.bounded_prompt(package).encode('utf-8'))
    monkeypatch.setattr(R, 'STALK_PROMPT_BYTES', tape_bytes)
    package['held_positions'] = [dict(order_id='held', evidence='a' * tape_bytes)]
    dropped = []
    assert R.bounded_prompt(package, dropped=dropped) == baseline
    assert dropped == ['held_positions', 'pool_trades_60m']


def test_modeled_stalk_carries_tape_only_when_the_existing_prompt_also_fits(tmp_path, monkeypatch):
    from sniper_office.services import omo_pipeline as P, omo_runtime as R

    monkeypatch.setattr(GS, 'PATH', tmp_path / 'gt.db')
    row = candidate('BASE', MINT, True)
    package = dict(candidates=[row], follow_up=dict(entry='reclaim 1'))
    calls, prompts = [], []

    def fetch(url):
        calls.append(url)
        return dict(data=[trade('a', 2300, 12)]), None

    def reason(system, package):
        prompts.append(json.loads(R.bounded_prompt(package)))
        return dict(text=json.dumps(dict(verdicts=[dict(symbol='BASE', call='pass', reason='fixture')])))

    with sqlite3.connect(':memory:') as conn:
        cycle = P.cycle(conn, gather=lambda _: package, reason=reason, place=lambda *a: None,
                        clock=lambda: NOW, stalk=True, charts=False, pool_trade_get=fetch)
    assert calls == [URL]
    assert cycle['state'] == 'completed'
    assert prompts[0]['candidates'][0]['market']['pool_trades_60m']['net_whale_usd'] == 2300
    tape_read = row['market'].pop('pool_trades_60m')
    baseline = R.bounded_prompt(package)
    row['market']['pool_trades_60m'] = tape_read
    monkeypatch.setattr(R, 'STALK_PROMPT_BYTES', len(baseline.encode('utf-8')))
    omitted = []
    assert R.bounded_prompt(package, dropped=omitted) == baseline
    assert omitted == ['pool_trades_60m']
