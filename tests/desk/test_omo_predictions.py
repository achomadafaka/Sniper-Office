from contextlib import closing
import json
import sqlite3

import pytest

from sniper_office.services import omo_dossiers as D, omo_misses as M, omo_pipeline as P


MINT = '0x' + 'a' * 40
POOL = '0x' + 'b' * 40
OTHER_POOL = '0x' + 'c' * 40
NOW = 1000


def candidate(**market):
    observed = dict(state='observed', pool=POOL, market_fetched_at=NOW, price_usd=2, market_cap_usd=20_000)
    return dict(symbol='X', model_symbol='X', network='base', mint=MINT, pool=POOL, market=dict(observed, **market))


def forecast(**fields):
    return dict(dict(claim='New buyers keep arriving', horizon_min=240, target_price_usd=3,
                     target_basis='Liquidity depth supports a move if bids keep refilling', stop_price_usd=1.5), **fields)


def reply(thesis, **fields):
    return dict(verdicts=[dict(symbol='X', call='buying', reason='buyers lead', my_thesis=thesis, **fields)])


@pytest.mark.parametrize('horizon', [15, 60, 240, 1440])
def test_prediction_retains_typed_usd_levels_and_supported_horizon(horizon):
    row, = P._parse(json.dumps(reply(forecast(horizon_min=horizon))), [candidate()])['verdicts']
    thesis = row['my_thesis']
    assert row['status'] == 'buying'
    assert thesis['state'] == 'valid' and thesis['reason'] is None
    assert thesis['horizon_min'] == horizon
    assert thesis['target_price_usd'] == 3 and thesis['stop_price_usd'] == 1.5
    assert thesis['entry_price_usd'] == 2
    assert thesis['target_basis'] == 'Liquidity depth supports a move if bids keep refilling'


def test_market_cap_target_compares_against_observed_market_cap_only():
    thesis = forecast(target_price_usd=None, target_mcap_usd=30_000, target_basis='Comparable market cap')
    raw = json.dumps(reply(thesis))
    valid, = P._parse(raw, [candidate()])['verdicts']
    assert valid['my_thesis']['state'] == 'valid'
    assert valid['my_thesis']['target_mcap_usd'] == 30_000
    assert valid['my_thesis']['entry_mcap_usd'] == 20_000
    for evidence, why in [(dict(market_cap_usd=None, fdv_usd=21_000), 'entry_mcap_unavailable'),
                          (dict(market_cap_usd=30_000), 'target_mcap_not_above_entry')]:
        bad, = P._parse(raw, [candidate(**evidence)])['verdicts']
        assert bad['my_thesis']['state'] == 'invalid' and bad['my_thesis']['reason'] == why
        assert bad['status'] == 'buying'


@pytest.mark.parametrize(('fields', 'reason'), [
    ({'horizon_min': 120}, 'invalid_horizon'), ({'horizon_min': True}, 'invalid_horizon'),
    ({'target_price_usd': '3'}, 'invalid_target_price'), ({'target_price_usd': 10 ** 400}, 'invalid_target_price'),
    ({'target_price_usd': 2}, 'target_price_not_above_entry'), ({'target_price_usd': None}, 'target_missing'),
    ({'target_basis': ' '}, 'target_basis_missing'), ({'stop_price_usd': None}, 'invalid_stop_price'),
    ({'stop_price_usd': -1}, 'invalid_stop_price'), ({'stop_price_usd': 2}, 'stop_price_not_below_entry'),
])
def test_invalid_prediction_keeps_verdict(fields, reason):
    row, = P._parse(json.dumps(reply(forecast(**fields))), [candidate()])['verdicts']
    assert row['status'] == 'buying'
    assert row['my_thesis']['state'] == 'invalid' and row['my_thesis']['reason'] == reason
    json.dumps(row, allow_nan=False)


def test_nonfinite_prediction_does_not_poison_the_verdict_or_relax_other_fields():
    raw = json.dumps(reply(forecast(target_price_usd=float('nan'))))
    row, = P._parse(raw, [candidate()])['verdicts']
    assert row['status'] == 'buying'
    assert row['my_thesis']['state'] == 'invalid' and row['my_thesis']['reason'] == 'invalid_target_price'
    assert row['my_thesis']['target_price_usd'] is None
    with pytest.raises(ValueError, match='non_finite_json'):
        P._parse(raw.replace('"buyers lead"', 'NaN'), [candidate()])


@pytest.mark.parametrize('market', [dict(pool=OTHER_POOL), dict(state='unknown'),
                                     dict(price_usd=None), dict(market_fetched_at=NOW + 1),
                                     dict(market_fetched_at=NOW - 121)])
def test_prediction_rejects_missing_stale_future_or_wrong_pool_basis(market):
    row, = P._parse(json.dumps(reply(forecast())), [candidate(**market)], thinking_at=NOW)['verdicts']
    assert row['my_thesis']['state'] == 'invalid' and row['my_thesis']['reason'] == 'entry_price_unavailable'


@pytest.mark.parametrize(('horizon', 'mark'), [(240, '4h'), (1440, '24h')])
@pytest.mark.parametrize('order', [{'state': 'queued', 'request_id': 'req'},
                                  {'state': 'refused', 'reason': 'omo_gate:buy_pressure'}])
def test_dossier_grades_selected_long_horizon_from_exact_pool_even_when_refused(tmp_path, horizon, mark, order):
    coin = candidate()
    due = NOW + horizon * 60
    ticks = tmp_path / 'ticks.db'
    with closing(sqlite3.connect(ticks)) as ledger, ledger:
        ledger.execute('CREATE TABLE ticks(at,chain,token,pair,price_usd,source)')
        for ts, pool, price in [(due - 1, POOL, 8), (due, OTHER_POOL, 9),
                                (due + 2, POOL, 3.2), (due + 121, POOL, 10)]:
            ledger.execute("INSERT INTO ticks VALUES(?,'base',?,?,?,'fixture')", (ts, MINT, pool, price))
    with closing(sqlite3.connect(':memory:')) as conn:
        report = P.cycle(conn, gather=lambda _: dict(candidates=[coin]),
                         reason=lambda *_: dict(text=json.dumps(reply(forecast(horizon_min=horizon)))),
                         place=lambda *_: order, clock=lambda: NOW, charts=False)
        assert report['state'] == 'completed' and report['orders'][0]['state'] == order['state']
        M.sync(conn, NOW)
        D.sync(conn, NOW)
        M.sample(conn, [ticks], due + 2, None)
        call, = D.read(conn, [coin], due + 2)[0]['calls']
        assert call['my_thesis'] == report['verdicts'][0]['my_thesis']
        assert call['my_thesis']['state'] == 'valid'
        grade = call['outcome']['thesis_grade']
        assert grade['horizon_mark'] == mark
        assert grade['marks'][mark]['return_pct'] == pytest.approx(60)
        assert grade['prediction']['observed_price_usd'] == 3.2
        assert grade['prediction']['target_price_reached'] is True
        assert grade['prediction']['stop_price_reached'] is False
        if mark == '24h':
            review, = conn.execute('SELECT payload FROM omo_reviews').fetchone()
            assert not json.loads(review)['missed']


def test_host_trigger_keeps_prior_forecast_and_does_not_schedule_a_new_forecast():
    original, = P._parse(json.dumps(reply(forecast(horizon_min=1440))), [candidate()], thinking_at=NOW)['verdicts']
    coin = candidate(price_usd=4, market_fetched_at=NOW + 10)
    armed = dict(coin, trigger=dict(kind='price_above', value=3.5), prior_verdict=original)
    event = dict(kind='stalk', **{key: coin[key] for key in ('network', 'mint', 'pool', 'symbol')},
                 host_trigger=armed['trigger'])
    with closing(sqlite3.connect(':memory:')) as conn:
        report = P.cycle(conn, gather=lambda _: dict(candidates=[coin], follow_up=dict(prior_verdict=original)),
                         reason=P.host_trigger_buy(armed, 4), place=lambda *_: dict(state='queued'),
                         clock=lambda: NOW + 10, charts=False, stalk=True, triggers=[event])
        row, = report['verdicts']
        assert row['my_thesis'] == original['my_thesis'] and row['my_thesis']['state'] == 'valid'
        assert row['my_thesis']['authored_at'] == NOW
        assert row['thesis_inherited'] is True
        M.sync(conn, NOW + 10)
        review, = conn.execute('SELECT payload FROM omo_reviews').fetchone()
        assert '24h' not in json.loads(review)['marks']
        D.sync(conn, NOW + 10)
        grade = D.read(conn, [coin], NOW + 10)[0]['calls'][0]['outcome']['thesis_grade']
        assert grade['horizon_mark'] is None and grade['reason'] == 'no_new_forecast'


def test_host_trigger_does_not_copy_forecast_from_a_different_pool():
    prior, = P._parse(json.dumps(reply(forecast())), [candidate()], thinking_at=NOW)['verdicts']
    armed = dict(candidate(), pool='0x' + 'f' * 40, trigger=dict(kind='price_above', value=2.5), prior_verdict=prior)
    response = P.host_trigger_buy(armed, 2.6)(None, None)
    assert 'my_thesis' not in json.loads(response['text'])['verdict']


@pytest.mark.parametrize('stalk', [False, True])
def test_gathered_forecasts_use_observed_market_cap_in_both_prompt_modes(tmp_path, monkeypatch, stalk):
    from types import SimpleNamespace

    from sniper_office.services import omo_runtime as R

    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(actor='omo', role='omo', ledger_epoch='omo-1',
                                    desk_db=str(tmp_path / 'desk.db'), ledger_db=str(tmp_path / 'ledger.db'))))
    clock = [NOW]
    runtime = R.Runtime(dict(paper_seat_config=paper, model_seat=dict(actor='p'), networks=['base'], search_max=0),
                        clock=lambda: clock[0])
    monkeypatch.setattr(runtime, '_seat', object if stalk else lambda: None)
    cap = 20_000

    def market():
        return candidate(market_cap_usd=cap, fdv_usd=21_000)['market']

    monkeypatch.setattr(R.watch, 'sheet', lambda *_args, **_kwargs: market())
    monkeypatch.setattr(R.market, 'net', lambda: SimpleNamespace(get=lambda *_: None))
    monkeypatch.setattr(R.market, 'read_pairs', lambda keys, **_: {key: (dict(market(), pair=POOL), clock[0]) for key in keys})
    monkeypatch.setattr(R.P.FR, 'reader_for_config', lambda _: None)
    monkeypatch.setattr(R, '_copy_signals', lambda *_: dict(state='known', items=[]))
    monkeypatch.setattr(R, '_screen', lambda *_: [])
    monkeypatch.setattr(R.omo_screen, 'scan', lambda *_: [])
    source = dict(candidate(), expires_at=NOW + 120)

    def check():
        package = (runtime.gather_stalk(source, NOW) if stalk else
                   runtime.gather(NOW, triggers=[dict(kind='story', network='base', mint=MINT, symbol='X')]))
        row, = json.loads(R.bounded_prompt(package))['candidates']
        assert row['market']['market_cap_usd'] == cap
        raw = json.dumps(reply(forecast(target_price_usd=None, target_mcap_usd=30_000)))
        verdict, = P._parse(raw, package['candidates'], thinking_at=clock[0], stalk=stalk)['verdicts']
        return verdict['my_thesis']

    first = check()
    assert first['state'] == 'valid' and first['entry_mcap_usd'] == 20_000
    cap = None
    clock[0] += 46
    second = check()
    assert second['state'] == 'invalid' and second['reason'] == 'entry_mcap_unavailable'


def test_prompt_reserves_new_numeric_values_for_structured_forecasts():
    from sniper_office.services.omo_prompt import SYSTEM

    assert 'Only structured forecast fields may introduce numeric estimates' in SYSTEM
    assert 'Observed numbers must come from the snapshot' in SYSTEM
    # decision-first reply: compact verdicts only, no narrative sections the host never reads
    assert 'THREE TO FOUR checks' in SYSTEM and 'at most 2 other verdicts' in SYSTEM
    assert '"thoughts"' not in SYSTEM and '"watchlist"' not in SYSTEM and '"theses"' not in SYSTEM
    assert 'Nothing else' not in SYSTEM and 'position_reviews, close_reviews and decision_shadow sections below are REQUIRED' in SYSTEM
