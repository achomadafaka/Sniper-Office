import base64
import sys

import pytest

from sniper_office.services import omo_chart as C

NOW = 1_795_700_000
POOL = 'P' * 44
MINT = 'M' * 44
QUOTE = 'Q' * 44


def test_live_looks_skip_gecko_charts_without_calling_the_chart_reader(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('the live Omo wrapper should not start a chart read')

    monkeypatch.setattr(C, 'chart_for', unexpected)
    assert C.charts_for([{'pool': POOL, 'mint': MINT}], NOW) == (
        [], {0: {'state': 'unavailable', 'reason': 'omo_chart_disabled_for_tape_budget'}})


def ohlcv_doc(n=240, start=1e-5):
    rows, price = [], start
    for i in range(n):
        ts = NOW - (n - i) * 60
        rows.append([ts, price, price * 1.02, price * 0.98, price * 1.01, 100.0 + i])
        price *= 1.01
    return dict(data=dict(attributes=dict(ohlcv_list=list(reversed(rows)))),
                meta=dict(base=dict(address=MINT), quote=dict(address=QUOTE)))   # newest first


def fake_get(doc, calls):
    def get(url):
        calls.append(url)
        return doc, None
    return get


def test_one_read_per_coin_cached_rendered_and_bounded():
    C._CACHE.clear()
    calls = []
    cand = dict(symbol='DOG', model_symbol='DOG', network='solana', pool=POOL, mint=MINT, required_verdict=True,
                market=dict(price_usd=2e-5), trigger=dict(kind='price_above', value=3e-5, within_min=20))
    chart, receipt = C.chart_for(cand, NOW, get=fake_get(ohlcv_doc(), calls))
    assert len(calls) == 1 and f'/pools/{POOL}/ohlcv/minute?aggregate=1&limit=240&currency=usd&token=base' in calls[0]
    png = base64.b64decode(chart['data_b64'])
    assert png[:8] == b'\x89PNG\r\n\x1a\n' and receipt['state'] == 'rendered' and receipt['bytes'] == len(png)
    assert len(chart['data_b64']) <= 96_000 and chart['media_type'] == 'image/png' and 'DOG solana' in chart['label']
    C.chart_for(cand, NOW + 30, get=fake_get(ohlcv_doc(), calls))
    assert len(calls) == 1                       # 60 s cache


def test_resample_to_5m():
    candles = [(NOW // 300 * 300 + i * 60, 1 + i, 2 + i, 0.5, 1.5 + i, 10) for i in range(5)]
    (bar,) = C.resample(candles, 300)
    assert bar == (NOW // 300 * 300, 1, 6, 0.5, 5.5, 50)


def test_unavailable_reasons_and_limits():
    C._CACHE.clear()
    assert C.chart_for(dict(network='nochain', pool=POOL), NOW)[1] == dict(state='unavailable', reason='chart_not_available_on_chain')
    bad = C.chart_for(dict(network='solana', pool=POOL, mint=MINT), NOW, get=lambda url: (None, 'rate_limited'))
    assert bad == (None, dict(state='unavailable', reason='rate_limited'))
    C._CACHE.clear()
    rows = [dict(symbol=f'S{i}', model_symbol=f'S{i}', network='solana', pool=f'{i}' * 44,
                 mint=MINT, source='omo_screen') for i in range(10)]
    rows[9].update(source='j7')
    charts, receipts = C.charts_for(rows, NOW, get=lambda url: (ohlcv_doc(30), None))
    assert len(charts) == C.MAX_FULL_LOOK and charts[0]['symbol'] == 'S9'     # J7 first
    assert sum(r['reason'] == 'chart_limit' for r in receipts.values()) == 2
    one, _ = C.charts_for(rows, NOW, stalk=True, get=lambda url: (ohlcv_doc(30), None))
    assert len(one) == 1


def test_future_candles_dropped_and_attempts_capped():
    C._CACHE.clear()
    doc = ohlcv_doc(30)
    doc['data']['attributes']['ohlcv_list'].insert(0, [NOW + 600, 1, 2, 0.5, 1.5, 9])
    candles, _, _ = C.ohlcv('solana', POOL, MINT, NOW, get=lambda url: (doc, None))
    assert max(c[0] for c in candles) <= NOW
    calls = []
    rows = [dict(symbol=f'S{i}', network='solana', pool=f'{i}' * 44, mint=MINT) for i in range(10)]
    charts, receipts = C.charts_for(rows, NOW, get=fake_get(None, calls))
    assert charts == [] and len(calls) == C.MAX_FULL_LOOK
    assert C.chart_for(dict(network='solana', pool='../x'), NOW)[1]['reason'] == 'bad_pool'


@pytest.mark.parametrize('data', [[1], {'attributes': [1]}])
def test_malformed_ohlcv_envelope_is_unavailable(data):
    C._CACHE.clear()
    cand = dict(symbol='DOG', network='solana', pool=POOL, mint=MINT)
    charts, receipts = C.charts_for([cand], NOW, get=lambda url: (dict(ohlcv_doc(), data=data), None))
    assert charts == [] and receipts == {0: dict(state='unavailable', reason='ohlcv_unreadable')}


@pytest.mark.parametrize(('meta', 'reason'), [
    (dict(base=dict(address=QUOTE), quote=dict(address=MINT)), 'ohlcv_token_mismatch'),
    (dict(quote=dict(address=MINT)), 'ohlcv_token_unknown'),
    (dict(base=['unexpected'], quote=dict(address=MINT)), 'ohlcv_token_unknown'),
])
def test_chart_requires_gecko_base_to_match_the_candidate(meta, reason):
    C._CACHE.clear()
    cand = dict(symbol='DOG', network='solana', pool=POOL, mint=MINT, market=dict(price_usd=2e-5))
    chart, receipt = C.chart_for(cand, NOW, get=lambda url: (dict(ohlcv_doc(), meta=meta), None))
    assert chart is None and receipt == dict(state='unavailable', reason=reason)


def test_cached_pool_candles_cannot_be_used_for_its_other_token():
    C._CACHE.clear()
    calls = []
    get = fake_get(ohlcv_doc(), calls)
    cand = dict(symbol='DOG', network='solana', pool=POOL, mint=MINT)
    chart, _ = C.chart_for(cand, NOW, get=get)
    assert chart is not None
    chart, receipt = C.chart_for(dict(cand, mint=QUOTE), NOW + 1, get=get)
    assert chart is None and receipt == dict(state='unavailable', reason='ohlcv_token_mismatch')


def test_chart_excludes_an_unclosed_minute_even_if_it_started_before_cutoff():
    C._CACHE.clear()
    cand = dict(symbol='DOG', network='solana', pool=POOL, mint=MINT)
    doc = ohlcv_doc(30)
    doc['data']['attributes']['ohlcv_list'].insert(0, [NOW - 20, 1, 2, 0.5, 1.5, 9])
    chart, receipt = C.chart_for(cand, NOW, get=lambda url: (doc, None))
    assert chart is not None and receipt['data_age_s'] == 60


def test_missing_matplotlib_is_unavailable_without_an_ohlcv_read(monkeypatch):
    C._CACHE.clear()
    monkeypatch.setitem(sys.modules, 'matplotlib', None)
    calls = []
    cand = dict(symbol='DOG', network='solana', pool=POOL, mint=MINT)
    charts, receipts = C.charts_for([cand], NOW, get=fake_get(ohlcv_doc(), calls))
    assert charts == [] and receipts == {0: dict(state='unavailable', reason='matplotlib_unavailable')}
    assert calls == []
