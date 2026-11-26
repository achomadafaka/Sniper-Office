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


def test_a_rule_position_receipt_shows_signal_proof_rails_funding_and_close(dbs):
    import json
    feed, led, _ = dbs
    proof = dict(quote_at=99., source='hl', mid=60.8, rule_signal=dict(bar_end=90., timeframe_s=900, atr=.26))
    led.execute("INSERT INTO bk_positions(pos_id,book_id,lane,instrument,side,qty,entry_price,entry_at,leverage,margin,notional,tp_price,sl_price,strategy_id,status,exit_price,exit_at,exit_reason,realized,exit_fee,funding_paid,meta_json,proof_json) "
                "VALUES('pos_abc','perps-rules','perps','hyperliquid:HYPE','short',1,60.8,100,3,20,60,60.3,61.1,'catalog-v1-perps-ema-900-short','closed',61.16,250,'stop_loss',-0.36,0.03,-0.00005,?,?)",
                (json.dumps(dict(max_hold_s=14400)), json.dumps(proof)))
    led.execute("INSERT INTO bk_events(book_id,pos_id,at,kind,detail_json) VALUES('perps-rules','pos_abc',250,'close',?)", (json.dumps(dict(reason='stop_loss', proof=dict(quote_at=249.5, source='hl'))),))
    r = FB.receipt(led, 'abc')
    assert r['state'] == 'known' and r['pos_id'] == 'pos_abc' and r['strategy_id'] == 'catalog-v1-perps-ema-900-short'
    assert r['entry'] == dict(at=100., price=60.8, fee_usd=0.0, quote_at=99., source='hl', quote=dict(state='unknown', reason='feed_not_read'), rule_signal=dict(bar_end=90., timeframe_s=900, atr=.26))
    assert r['rails'] == dict(sl_price=61.1, tp_price=60.3, max_hold_s=14400, leverage=3., margin_usd=20.)
    assert r['close'] == dict(at=250., price=61.16, reason='stop_loss', realized_usd=-0.36, fee_usd=0.03, funding_usd=-0.00005, quote_at=249.5, source='hl', trigger_quote=dict(state='unknown', reason='feed_not_read'))
    assert FB.receipt(led, 'nope')['state'] == 'unknown' and FB.receipt(led, "x' OR 1=1 --")['state'] == 'unknown'


def test_a_receipt_names_the_exact_stored_trigger_and_entry_quotes_or_says_pruned(dbs):
    import json
    feed, led, _ = dbs
    feed.execute("INSERT INTO mk_perp_ticks(venue,coin,mark,mid,oracle,funding,funding_h,oi,day_vol,prev_day,max_leverage,source,fetched_at) VALUES('hyperliquid','HYPE',61.143,61.1485,61,0,1,0,0,0,10,'hl',249.5)")
    tick = feed.execute('SELECT id FROM mk_perp_ticks WHERE fetched_at=249.5').fetchone()[0]
    led.execute("INSERT INTO bk_positions(pos_id,book_id,lane,instrument,side,qty,entry_price,entry_at,leverage,margin,notional,entry_fee,strategy_id,status,exit_price,exit_at,exit_reason,realized,proof_json) "
                "VALUES('pos_q','perps-rules','perps','hyperliquid:HYPE','short',1,60.8,100,3,20,60,0.027,'s','closed',61.16,250,'stop_loss',-0.36,?)", (json.dumps(dict(quote_at=99., source='hl')),))
    led.execute("INSERT INTO bk_events(book_id,pos_id,at,kind,detail_json) VALUES('perps-rules','pos_q',250,'close',?)", (json.dumps(dict(proof=dict(quote_at=249.5, source='hl'))),))
    r = FB.receipt(led, 'q', feed=feed)
    assert r['entry']['fee_usd'] == 0.027
    assert r['close']['trigger_quote'] == dict(state='known', tick_id=tick, mark=61.143, mid=61.1485, at=249.5, source='hl')
    assert r['entry']['quote'] == dict(state='unknown', reason='quote_pruned')
    assert FB.receipt(led, 'q')['close']['trigger_quote'] == dict(state='unknown', reason='feed_not_read')
