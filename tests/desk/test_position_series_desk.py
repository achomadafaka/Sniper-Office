import json
import sqlite3
from contextlib import closing

import pytest

from test_desk_plugin import floor_get
from sniper_office.desk import filler as FL, position_series as DPS, provider_candles as DPC
from sniper_office.services import omo_hold_reviews as HR, omo_pipeline as OP

POL = dict(sl_pct=30., tp_pct=100., trail_pct=20., catastrophe_pct=50., max_hold_s=3600)


def ledger(path, state='open'):
    with closing(FL.open_ledger(path)) as c, c:
        c.execute("INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,requested_at,filled_at,closed_at,spend_usd,exit_usd,costs_usd,exit_reason,qty,entry_price_usd,peak_value_usd,policy_json) "
                  "VALUES('a','omo-1','omo-1','solana','MINT','POOL',?,100,101,?,25,?,0.5,?,1000,0.025,26,?)",
                  (state, 400 if state == 'closed' else None, 30 if state == 'closed' else None, 'tp' if state == 'closed' else None, json.dumps(POL)))
        for i in range(50):
            c.execute('INSERT INTO marks(order_id,at,price_usd,value_usd,source) VALUES(?,?,?,?,?)', ('a', 102 + i, 0.025 + i / 10000, 24 + i / 10, 'dex'))
        c.execute("INSERT INTO marks(order_id,at,source,reason) VALUES('a',160,'dex','price_unknown')")
    return str(path)


def test_coin_series_from_filler_marks_with_rail_levels_and_mark_value_pnl(tmp_path):
    s = DPS.coin([ledger(tmp_path / 'l.db')], 'a', now=170, points=20)
    assert s['state'] == 'known' and s['kind'] == 'paper' and len(s['points']) <= 20 and s['points'][-1][0] == 151. and abs(s['points'][-1][1] - 0.0299) < 1e-12
    assert s['levels_pct'] == dict(stop=-30., target=100., catastrophe=-50., trail=20.) and s['levels']['entry'] == 0.025 and abs(s['levels']['stop'] - 0.025 * 0.7) < 1e-12
    assert s['pnl'] == dict(usd=round(28.9 - 25, 4), pct=round(100 * (28.9 / 25 - 1), 2), basis='mark_net_value')   # the newest priced mark; the unpriced one is skipped
    assert abs(s['mark'].pop('price') - 0.0299) < 1e-12 and s['mark'] == dict(at=151., age_s=19, last_unpriced_at=160., last_unpriced_reason='price_unknown')
    assert s['fills'] == [dict(at=101., price=0.025, kind='entry')]


def test_unknown_ids_and_missing_ledgers_read_unknown(tmp_path):
    assert DPS.coin([], 'a', now=1)['state'] == 'unknown'
    assert DPS.coin([ledger(tmp_path / 'l.db')], 'zz', now=1)['state'] == 'unknown'


def test_the_route_validates_ids_and_picks_the_ledger_by_namespace(tmp_path):
    read = floor_get(tmp_path, '/api/office/position_series', ledgers=[ledger(tmp_path / 'l.db')])
    assert read({'pos_id': ['a']}, 170)['kind'] == 'paper'
    assert read({'pos_id': ['pos_abc']}, 170) == dict(state='unknown', reason='markets_ledger_missing')
    for bad in ([], ['x' * 200], ["a' OR 1=1"], ['a', 'b']):
        assert read({'pos_id': bad} if bad else {}, 1)['reason'] == 'pos_id_invalid'


def test_coin_candles_start_at_the_fill_and_say_why_and_a_bad_timeframe_is_refused(tmp_path):
    s = DPS.coin([ledger(tmp_path / 'l.db')], 'a', now=170, tf=60)
    assert s['tf_s'] == 60 and s['candles'][0]['t'] == 60 and s['pre_entry'] == dict(state='unavailable', reason='no_stored_price_before_the_fill')
    assert DPS.coin([ledger(tmp_path / 'm.db')], 'a', now=170, tf=7)['reason'] == 'tf_invalid'
    read = floor_get(tmp_path, '/api/office/position_series', ledgers=[str(tmp_path / 'l.db')])
    assert read({'pos_id': ['a'], 'tf': ['60']}, 170)['tf_s'] == 60 and read({'pos_id': ['a'], 'tf': ['x']}, 170)['reason'] == 'tf_invalid'


def test_position_series_shows_exact_stored_market_cap_target_and_revision(tmp_path):
    path = tmp_path / 'forecast.db'
    ledgers = [ledger(tmp_path / 'l.db')]
    assert DPS.coin(ledgers, 'a', now=170, omo_journal=path)['forecast']['state'] == 'unavailable'
    coin = dict(network='solana', mint='MINT', pool='POOL')
    thesis = dict(state='valid', target_mcap_usd=5000, stop_price_usd=.02, horizon_min=15)
    entry = dict(coin, status='buying', my_thesis=thesis)
    cycle = dict(id=1, state='completed', at=98, thinking_at=99, completed_at=100.5,
                 orders=[dict(coin, request_id='a', state='queued')], verdicts=[entry],
                 candidate_observations=[dict(coin, held_entry_context=dict(at=99, price_usd=.024, market_cap_usd=2500))])
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(OP.SCHEMA + HR.SCHEMA)
        db.execute('INSERT INTO cycles VALUES(1,98,?)', (json.dumps(cycle),))
        db.execute('INSERT INTO omo_held_forecasts VALUES(?,?,?,?,?,?,?,?)',
                   ('a', 101, 'solana', 'MINT', 'POOL', 2, 150,
                    json.dumps(dict(forecast=dict(thesis, target_mcap_usd=None, target_price_usd=.057, horizon_min=60)))))
        db.execute('INSERT INTO omo_held_forecasts VALUES(?,?,?,?,?,?,?,?)',
                   ('a', 102, 'solana', 'MINT', 'POOL', 3, 151,
                    json.dumps(dict(forecast=dict(thesis, target_price_usd=.9)))))
    entry_series = DPS.coin(ledgers, 'a', now=149, omo_journal=path)
    assert entry_series['forecast']['target_price_usd'] == pytest.approx(.048)
    assert entry_series['forecast']['target_mcap_usd'] == 5000
    assert entry_series['forecast']['stop_price_usd'] == .02
    assert entry_series['forecast']['horizon_ends_at'] == 999
    assert entry_series['levels']['stop'] == pytest.approx(.0175)
    latest = DPS.coin(ledgers, 'a', now=170, omo_journal=path)['forecast']
    assert latest['target_price_usd'] == .057 and latest['horizon_ends_at'] == 3750


def test_floor_reads_closed_omo_history_without_opening_its_forecast_journal(tmp_path, monkeypatch):
    monkeypatch.setattr(HR, 'chart_forecast', lambda *args, **kwargs: pytest.fail('opened the retired journal'))
    monkeypatch.setattr(DPC, 'pool_candles', lambda *args: ([], 'test_unavailable'))
    path = tmp_path / 'ledger.db'
    ledgers = [ledger(path, state='closed')]
    before = path.read_bytes()
    read = floor_get(tmp_path, '/api/office/position_series', ledgers=ledgers,
                     omo_pipeline_db=str(tmp_path / 'forecast.db'))
    series = read({'pos_id': ['a']}, 450)
    assert series['book_id'] == 'omo-1' and series['status'] == 'closed'
    assert series['pnl'] == dict(usd=4.5, pct=18.0, basis='ledger_closed')
    assert [fill['kind'] for fill in series['fills']] == ['entry', 'exit']
    assert 'forecast' not in series
    assert path.read_bytes() == before
