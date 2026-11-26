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


def test_candles_start_before_entry_and_follow_the_chosen_timeframe(dbs):
    feed, led, _ = dbs
    for i in range(0, 3600, 30):                 # an hour of 30 s marks: 2 h to 1 h before now; entry at 1000 sits inside it
        put_perp(feed, mid=100. + (i % 300) / 100, at=-1000 + i)
    for i in range(600):
        put_perp(feed, mid=100. + i / 100, at=1000 + i)
    lane_position(led)
    s = PS.lane(feed, led, 'pos_aa', now=1600, pol=B.policy(), tf=300, before_s=1800)
    c = s['candles']
    assert s['tf_s'] == 300 and c[0]['t'] == -900 and all(b['t'] % 300 == 0 for b in c)      # buckets align to the timeframe; the first holds the window start
    assert all(set(b) == {'t', 'o', 'h', 'l', 'c', 'n'} and b['l'] <= min(b['o'], b['c']) <= max(b['o'], b['c']) <= b['h'] for b in c)
    last = c[-1]
    assert last['t'] == 1600 - 1600 % 300 and last['c'] == 105.99 and s['window'] == dict(start=-800., end=1600., entry=1000.)
    assert PS.lane(feed, led, 'pos_aa', now=1600, pol=B.policy(), tf=7)['reason'] == 'tf_invalid'


def test_candle_buckets_align_to_the_timeframe(dbs):
    feed, led, _ = dbs
    for i in range(0, 1200, 30):
        put_perp(feed, mid=100. + i, at=1000 + i)
    lane_position(led)
    c = PS.lane(feed, led, 'pos_aa', now=2200, pol=B.policy(), tf=60, before_s=0)['candles']
    assert [b['t'] for b in c[:3]] == [960, 1020, 1080] and c[1] == dict(t=1020, o=130., h=160., l=130., c=160., n=2)
