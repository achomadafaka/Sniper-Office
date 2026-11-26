import json

from conftest import put_perp
from sniper_office.markets import books as B, position_series as PS


def lane_position(led, status='open'):
    led.execute("INSERT INTO bk_positions(pos_id,book_id,lane,instrument,side,qty,entry_price,entry_at,leverage,margin,notional,liq_price,tp_price,sl_price,entry_fee,funding_paid,strategy_id,status,exit_price,exit_at,exit_reason,meta_json) "
                "VALUES('pos_aa','perps-rules','perps','hyperliquid:BTC','long',1,100,1000,3,33.3,100,70,110,95,0.05,0,'s',?,?,?,?,?)",
                (status, 104 if status == 'closed' else None, 1500 if status == 'closed' else None, 'tp' if status == 'closed' else None, json.dumps(dict(max_hold_s=14400))))


def test_lane_series_downsamples_ticks_since_entry_and_values_with_the_book(dbs):
    feed, led, _ = dbs
    put_perp(feed, mid=99., at=900)                 # before entry: not in the series
    for i in range(600):
        put_perp(feed, mid=100. + i / 100, at=1000 + i)
    lane_position(led)
    s = PS.lane(feed, led, 'pos_aa', now=1600, points=300, pol=B.policy())
    assert s['state'] == 'known' and s['kind'] == 'lane' and len(s['points']) <= 300 and s['points'][0][0] >= 1000 and s['points'][-1] == [1599., 105.99]
    assert s['levels'] == dict(entry=100., stop=95., target=110., liquidation=70., catastrophe=None)
    assert s['fills'] == [dict(at=1000., price=100., kind='entry')] and s['held_s'] == 600 and s['mark']['age_s'] == 1
    assert s['pnl']['basis'] == 'book_live' and round(s['pnl']['usd'], 2) == round(B.live(dict(led.execute("SELECT * FROM bk_positions WHERE pos_id='pos_aa'").fetchone()), B.quote(feed, 'perps', 'hyperliquid:BTC', 1600, B.policy()), B.policy())['unrealized'], 2)
    assert PS.lane(feed, led, 'pos_none', now=1600, pol=B.policy())['state'] == 'unknown'


def test_a_closed_lane_series_ends_at_the_exit_with_an_exit_fill(dbs):
    feed, led, _ = dbs
    for i in range(10):
        put_perp(feed, mid=100. + i, at=1000 + i * 100)
    lane_position(led, 'closed')
    s = PS.lane(feed, led, 'pos_aa', now=5000, pol=B.policy())
    assert s['points'][-1][0] <= 1500 and s['fills'][-1] == dict(at=1500., price=104., kind='exit', reason='tp') and s['held_s'] == 500
