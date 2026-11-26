from datetime import datetime
from zoneinfo import ZoneInfo

from conftest import put_perp, put_stock
from sniper_office.markets import floor_board as FB, rule_signals as S

ET = ZoneInfo('America/New_York')
ts = lambda *a: datetime(*a, tzinfo=ET).timestamp()


def test_market_strip_price_and_one_hour_change_and_unknown_coins(dbs):
    feed, led, _ = dbs
    now = 1800000000
    put_perp(feed, coin='BTC', mid=100., at=now - 3700)
    put_perp(feed, coin='BTC', mid=110., at=now - 30)
    strip = FB.market_strip(feed, now)
    assert strip['BTC'] == dict(price=110., change_1h_pct=10.0, at=now - 30, age_s=30)
    assert strip['ETH'] == dict(price=None, change_1h_pct=None, at=None, age_s=None)


def test_stock_session_on_thanksgiving_the_early_close_and_a_normal_open():
    s = FB.stock_session(ts(2026, 11, 26, 12, 0))
    assert s['state'] == 'closed' and s['reason'] == 'holiday' and s['next_open'] == ts(2026, 11, 27, 9, 30) and s['next_close'] == ts(2026, 11, 27, 13, 0) and s['early_close'] is True
    s = FB.stock_session(ts(2026, 11, 27, 10, 0))
    assert s['state'] == 'open' and s['next_close'] == ts(2026, 11, 27, 13, 0) and s['early_close'] is True
    s = FB.stock_session(ts(2026, 11, 27, 14, 0))
    assert s['state'] == 'closed' and s['next_open'] == ts(2026, 11, 30, 9, 30) and s['early_close'] is False
    assert FB.stock_session(ts(2026, 12, 1, 9, 29))['state'] == 'closed' and FB.stock_session(ts(2026, 12, 1, 9, 30))['state'] == 'open'
    assert FB.stock_session(ts(2029, 1, 3, 10, 0))['state'] == 'unknown'      # past the pinned calendar


def test_rule_board_has_one_row_per_catalog_rule_with_status(dbs):
    feed, led, _ = dbs
    import json
    sids = list(S.CATALOG)
    led.executescript('CREATE TABLE IF NOT EXISTS bk_rule_state(strategy_id TEXT PRIMARY KEY,at REAL NOT NULL,outcome_json TEXT NOT NULL);')
    led.execute('INSERT INTO bk_rule_state VALUES(?,?,?)', (sids[0], 100., json.dumps({'warming: 3/15 bars': 1})))
    led.execute('INSERT INTO bk_rule_state VALUES(?,?,?)', (sids[1], 100., json.dumps({'no_trigger': 1})))
    led.execute("INSERT INTO bk_positions(pos_id,book_id,lane,instrument,side,qty,entry_price,entry_at,leverage,margin,notional,strategy_id,status,mark,mark_at) VALUES('p1','x','perps','BTC','long',2,100,90,2,100,200,?,'open',105,99)", (sids[2],))
    led.execute("INSERT INTO bk_positions(pos_id,book_id,lane,instrument,side,qty,entry_price,entry_at,leverage,margin,notional,strategy_id,status,exit_price,exit_at,exit_reason,realized) VALUES('p0','x','perps','BTC','short',1,100,50,2,50,100,?,'closed',90,60,'tp',9.5)", (sids[2],))
    rows = {r['strategy_id']: r for r in FB.rule_board(led, 130.)}
    assert len(rows) == len(S.CATALOG)
    assert rows[sids[0]]['status'] == 'warming' and rows[sids[0]]['warm'] == dict(n=3, needed=15) and rows[sids[0]]['as_of'] == 100.
    assert rows[sids[1]]['status'] == 'no_trigger'
    r = rows[sids[2]]
    assert r['status'] == 'open' and r['position'] == dict(instrument='BTC', side='long', entry=100., mark=105., mark_at=99., unrealized_usd=10.0)
    assert r['last_close'] == dict(at=60., pnl_usd=9.5, reason='tp')
    assert rows[sids[3]]['status'] == 'unknown' and rows[sids[3]]['as_of'] is None
    family, lane, tf, side, *_ = S.CATALOG[sids[0]]
    assert (rows[sids[0]]['family'], rows[sids[0]]['lane'], rows[sids[0]]['tf_s'], rows[sids[0]]['side']) == (family, lane, tf, side)
