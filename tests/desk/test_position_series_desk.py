import json
import sqlite3
from contextlib import closing

from sniper_office.desk import filler as FL, position_series as DPS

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
    from floor import routes
    cfg = dict(office_db=str(tmp_path / 'office.db'), ledgers=[ledger(tmp_path / 'l.db')], host='127.0.0.1')
    gets, _ = routes.routes(cfg, routes.databases(cfg))
    read = gets['/api/office/position_series']
    assert read({'pos_id': ['a']}, 170)['kind'] == 'paper'
    assert read({'pos_id': ['pos_abc']}, 170) == dict(state='unknown', reason='markets_ledger_missing')
    for bad in ([], ['x' * 200], ["a' OR 1=1"], ['a', 'b']):
        assert read({'pos_id': bad} if bad else {}, 1)['reason'] == 'pos_id_invalid'


def test_coin_candles_start_at_the_fill_and_say_why_and_a_bad_timeframe_is_refused(tmp_path):
    s = DPS.coin([ledger(tmp_path / 'l.db')], 'a', now=170, tf=60)
    assert s['tf_s'] == 60 and s['candles'][0]['t'] == 60 and s['pre_entry'] == dict(state='unavailable', reason='no_stored_price_before_the_fill')
    assert DPS.coin([ledger(tmp_path / 'm.db')], 'a', now=170, tf=7)['reason'] == 'tf_invalid'
    from floor import routes
    cfg = dict(office_db=str(tmp_path / 'office.db'), ledgers=[str(tmp_path / 'l.db')], host='127.0.0.1')
    read = routes.routes(cfg, routes.databases(cfg))[0]['/api/office/position_series']
    assert read({'pos_id': ['a'], 'tf': ['60']}, 170)['tf_s'] == 60 and read({'pos_id': ['a'], 'tf': ['x']}, 170)['reason'] == 'tf_invalid'
