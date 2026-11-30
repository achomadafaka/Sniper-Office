from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

import pytest

from sniper_office.markets import common as C, head_reads as H
from sniper_office.markets.stocks import MINUTES_SQL


@pytest.fixture
def head(tmp_path):
    office, ledger = tmp_path/'office.db', tmp_path/'ledger.db'
    with closing(sqlite3.connect(office)) as db, db:
        db.execute('CREATE TABLE office_v2_roster (actor_id,role,epoch_id,sealed,incarnation)')
        db.executemany('INSERT INTO office_v2_roster VALUES(?,?,?,?,?)',
                       [('head-actor','head','epoch',0,3), ('other','researcher','epoch',0,3)])
    with closing(C.connect(ledger,C.LEDGER_SCHEMA)):
        pass
    return SimpleNamespace(db_path=office,cfg={'markets_ledger_db':ledger},actor='head-actor',
                           epoch='epoch',incarnation=3,clock=lambda:110)


def _read(output):
    return json.loads(output['content'][0]['text'])


def test_book_order_receipts_pin_book_window_and_ledger_only_coverage(head):
    ledger = head.cfg['markets_ledger_db']
    entries = [('perps-rules','fill-a',100,'open',{'instrument':'BTC'}),
               ('perps-rules',None,101,'refused',{'reason':'book_halted','role':'rules','strategy':'x'}),
               ('perps-rules','fill-a',102,'close',{'reason':'stop_loss'}),
               ('perps-other',None,103,'refused',{'reason':'book_halted'}),
               ('perps-rules',None,104,'refused',{'reason':'missing_quote'}),
               ('perps-rules',None,105,'refused',{'reason':'outside_window'})]
    with closing(sqlite3.connect(ledger)) as db, db:
        db.executemany('INSERT INTO bk_events(book_id,pos_id,at,kind,detail_json) VALUES(?,?,?,?,?)',
                       [(*row[:4],json.dumps(row[4])) for row in entries])
    first=_read(H.book_orders(head,'perps-rules',100,105,limit=2))
    assert first['counts']=={'attempted':3,'filled':1,'refused':2,'unfilled':2}
    assert [r['reason'] for r in first['rows']]==['missing_quote','book_halted']
    assert first['coverage']=='persisted_ledger_receipts' and first['earlier_tool_attempts']=='unavailable'
    second=_read(H.book_orders(head,'perps-rules',100,105,before_id=first['next_before_id']))
    assert [r['pos_id'] for r in second['rows']]==['fill-a'] and second['next_before_id'] is None
    assert second['counts']==first['counts']


def test_head_receipt_reads_are_scoped_and_fail_closed(head,tmp_path):
    assert _read(H.book_orders(head,'missing',100,105))['reason']=='book_unknown'
    assert _read(H.book_orders(head,'missing',100,111))['reason']=='book_order_window_invalid'
    head.actor='other'
    assert _read(H.book_orders(head,'missing',100,105))['reason']=='head_role_required'
    head.actor='head-actor'
    head.incarnation+=1
    assert _read(H.book_orders(head,'missing',100,105))['reason']=='head_role_required'
    head.incarnation-=1
    head.cfg['markets_ledger_db']=tmp_path/'missing.db'
    assert _read(H.book_orders(head,'missing',100,105))['reason']=='head_read_unavailable'
    assert not head.cfg['markets_ledger_db'].exists()


@pytest.mark.parametrize('side,reason,mid,mark,fill,operator,threshold', [
    ('long','stop_loss',95,96,94.98,'<=',95),
    ('short','take_profit',None,95,95,'<=',95),
])
def test_exit_receipt_uses_frozen_levels_and_exact_close_tick(head,tmp_path,side,reason,mid,mark,fill,operator,threshold):
    ledger,feed=head.cfg['markets_ledger_db'],tmp_path/'feed.db'
    head.cfg['markets_db']=feed
    sl,tp=(95,107) if side=='long' else (107,95)
    entry={'model':'perp-mid-v1','slip_bps':2,'rule_signal':{'atr':1.7,'features':{'rsi':20},'bar_end':92}}
    with closing(sqlite3.connect(ledger)) as db,db:
        db.execute('''INSERT INTO bk_positions(pos_id,book_id,lane,instrument,side,qty,entry_price,entry_at,leverage,
            margin,notional,sl_price,tp_price,strategy_id,status,exit_price,exit_at,exit_reason,proof_json)
            VALUES('pos_1234','perps-rules','perps','hyperliquid:BTC',?,1,100,100,1,100,100,?,?,
            'catalog-v1-rsi','closed',?,107,?,?)''',(side,sl,tp,fill,reason,json.dumps(entry)))
        db.execute("INSERT INTO bk_events(book_id,pos_id,at,kind,detail_json) VALUES('perps-rules','pos_1234',107,'close',?)",
                   (json.dumps(dict(price=fill,reason=reason,proof={'quote_at':106,'source':'test'})),))
    with closing(C.connect(feed,C.FEED_SCHEMA)) as db:
        db.executemany('INSERT INTO mk_perp_ticks(venue,coin,mid,mark,source,fetched_at) VALUES(?,?,?,?,?,?)',
                       [('hyperliquid','BTC',800,801,'other',106),('hyperliquid','HYPE',8,9,'test',106),
                        ('hyperliquid','BTC',mid,mark,'test',106),('hyperliquid','BTC',90,92,'test',108)])
    receipt=_read(H.perp_exit_receipt(head,'pos_1234'))
    assert receipt['state']=='known' and receipt['frozen_stop']==sl and receipt['frozen_target']==tp
    assert receipt['entry_atr']==1.7 and receipt['entry_signal']['features']=={'rsi':20}
    assert receipt['rule_id']=='catalog-v1-rsi' and receipt['rule_version'] is None
    assert receipt['tick']['field']==('mid' if mid else 'mark') and receipt['tick']['value']==(mid or mark)
    assert receipt['comparison']=={'operator':operator,'threshold':threshold,'value':fill}
    assert receipt['slippage_applied']==(fill!=(mid or mark))
    with closing(sqlite3.connect(feed)) as db,db:
        db.execute("DELETE FROM mk_perp_ticks WHERE coin='BTC' AND source='test' AND fetched_at=106")
    partial=_read(H.perp_exit_receipt(head,'pos_1234'))
    assert partial['state']=='partial' and partial['tick']=={'state':'unavailable','at':106,'source':'test'}
    assert partial['comparison']==receipt['comparison'] and partial['slippage_applied'] is None


def test_video_lab_status_links_only_the_saved_exact_rule_report(head):
    ledger=head.cfg['markets_ledger_db']
    def rule(rule_id,role,status,at,metadata):
        return rule_id,role,None,'test title','rule','BTC 4h',status,json.dumps(metadata),at

    with closing(sqlite3.connect(ledger)) as db,db:
        db.execute('CREATE TABLE bk_backtests (id TEXT,role TEXT,at REAL,report TEXT)')
        db.executemany('INSERT INTO bk_video_rules VALUES (?,?,?,?,?,?,?,?,?)',[
            rule('vr_pass','researcher','passed',101,{'source_timeframe':'4h','backtest_id':'bt_good'}),
            rule('vr_bad','researcher','tested',102,{'backtest_id':'bt_wrong'}),
            rule('vr_block','researcher','blocked',103,{'reason':'missing source bars'}),
            rule('vr_other','head','testing',104,{}), rule('vr_old','researcher','testing',99,{})])
        doc=dict(rule_id='vr_pass',symbols=['BTCUSDT'],venue='bybit',timeframe='4h',out_of_sample={'n':77,'mean_return':.002},
                 coverage_complete=True,coverage={'start':50,'end':100,'bars_by_symbol':{'BTCUSDT':1000}})
        db.executemany('INSERT INTO bk_backtests VALUES (?,?,?,?)',[
            ('bt_good','researcher',107,json.dumps(doc)),('bt_wrong','researcher',109,json.dumps(doc))])
    first=_read(H.video_lab_status(head,'researcher',100,105,limit=1))
    [blocked]=first['rows']
    assert blocked['rule_id']=='vr_block' and blocked['status']=='blocked' and blocked['holdout_trades'] is None
    second=_read(H.video_lab_status(head,'researcher',100,105,before_id=first['next_before_id']))
    bad, passed=second['rows']
    assert bad['backtest_state']=='unavailable' and bad['mean_net_return'] is None
    assert passed['backtest_id']=='bt_good' and passed['tested_timeframe']=='4h' and passed['symbols']==['BTCUSDT']
    assert passed['holdout_trades']==77 and passed['mean_net_return']==.002 and passed['coverage']['complete'] is True
    assert _read(H.video_lab_status(head,'researcher',100,105,rule_id='vr_other'))['rows']==[]


def test_db_schema_uses_the_seats_projection_without_opening_sources(head,tmp_path):
    path=tmp_path/'sources.json'
    source=tmp_path/'absent.db'
    path.write_text(json.dumps({'sources':{'s':str(source)},'tables':{
        'video_reports':{'source':'s','source_table':'private_backing_table','time_column':'created_at',
                         'time_kind':'epoch','columns':['id','created_at','status']}}}))
    head.data_sources=path
    head.cfg.clear()
    assert _read(H.db_schema(head))['tables']==['video_reports']
    named=_read(H.db_schema(head,'video_reports'))
    assert named['columns']==['id','created_at','status'] and named['time_column']=='created_at'
    assert str(source) not in str(named) and 'private_backing_table' not in str(named) and not source.exists()
    assert _read(H.db_schema(head,'private_backing_table'))['reason']=='db_schema_table_not_allowed'
    head.actor='other'
    assert _read(H.db_schema(head))['reason']=='head_role_required'


def stock_position(head, tmp_path):
    head.clock = lambda: 4000
    feed = tmp_path / 'feed.db'
    head.cfg['markets_db'] = feed
    with closing(C.connect(feed, C.FEED_SCHEMA)) as db:
        db.execute(MINUTES_SQL)
    proof = dict(model='stock-last-v1', last=102.5, quote_ts=3540, fetched_at=3555,
                 source='yahoo:chart', filled_at=3600)
    with closing(sqlite3.connect(head.cfg['markets_ledger_db'])) as db, db:
        db.execute("""INSERT INTO bk_positions(pos_id,book_id,lane,instrument,side,qty,entry_price,
            entry_at,leverage,margin,notional,status,proof_json)
            VALUES('pos_spy','stocks-rules','stocks','SPY','long',1,102.52,3600,1,100,100,'open',?)""",
                   (json.dumps(proof),))
    return feed


def test_spy_quote_audit_distinguishes_market_age_and_first_fetch_age(head, tmp_path):
    feed = stock_position(head, tmp_path)
    with closing(C.connect(feed, C.FEED_SCHEMA)) as db:
        db.executemany('INSERT INTO mk_stock_quotes(symbol,price,quote_ts,fetched_at,source) VALUES(?,?,?,?,?)', [
            ('SPY', 100, 1600, 3500, 'yahoo:chart'),   # quote outside the window
            ('SPY', 100, 3300, 3200, 'yahoo:chart'),   # a future-dated trade at fetch
            ('SPY', 100, 3500, 3570, 'yahoo:chart'),
            ('SPY', 100, 3500, 3550, 'yahoo:chart'),   # first fetch of same quote
            ('SPY', 100, 3530, 3540, 'yahoo:chart'),   # later quote even though fetched earlier
            ('SPY', 100, 3490, 3901, 'yahoo:chart'),   # fetch outside the window
            ('QQQ', 200, 3560, 3590, 'yahoo:chart'),
            ('QQQ', 201, 3595, 3620, 'yahoo:chart'),   # did not know this at entry
            ('QQQ', 100, 3500, 3500, 'yahoo:chart'),
        ])
    doc = _read(H.spy_entry_quote_audit(head, 'pos_spy', spy_prices=[100], qqq_prices=[200, 201]))
    assert doc['state'] == 'known' and doc['entry_at'] == 3600
    assert doc['window'] == {'start':1800, 'end':3900}
    assert doc['entry_quote']['quote_at'] == 3540 and doc['entry_quote']['first_fetched_at'] == 3555
    first, qqq, after = doc['prices']
    assert (first['symbol'], first['quote_at'], first['first_fetched_at']) == ('SPY', 3500, 3550)
    assert (first['quote_age_s'], first['fetch_age_s'], first['available_at_entry']) == (100, 50, True)
    assert qqq['quote_at'] == 3560 and qqq['first_fetched_at'] == 3590
    assert after['quote_age_s'] == 5 and after['fetch_age_s'] == -20 and after['available_at_entry'] is False


def test_spy_quote_audit_minute_bounds_and_unobserved_prices(head, tmp_path):
    feed = stock_position(head, tmp_path)
    with closing(sqlite3.connect(feed)) as db, db:
        db.executemany('INSERT INTO mk_stock_minutes VALUES(?,?,?,?,?,?,?,?,?)', [
            ('SPY', 3480, 3000, 100., 105., 99., 101., 10., 3530.), # fetched before bar closed
            ('SPY', 3540, 3000, 100., 105., 99., 101., 10., 3610.),
            ('SPY', 3900, 3000, 103., 105., 102., 104., 10., 3960.), # outside cut
        ])
    doc = _read(H.spy_entry_quote_audit(head, 'pos_spy', spy_prices=[105, 103]))
    assert doc['state'] == 'partial'
    bounded, unknown = doc['prices']
    assert bounded['state'] == 'partial' and bounded['quote_at'] is None
    assert bounded['quote_time_bounds'] == [3540, 3600] and bounded['matched_ohlc_fields'] == ['high']
    assert bounded['first_fetched_at'] == 3610 and bounded['available_at_entry'] is False
    assert unknown['state'] == 'unknown' and unknown['reason'] == 'price_not_observed'


def test_spy_quote_audit_keeps_scope_and_never_creates_missing_db(head, tmp_path):
    feed = stock_position(head, tmp_path)
    assert any(name == 'spy_entry_quote_audit' for name, *_ in H.TOOLS)
    assert _read(H.spy_entry_quote_audit(head, 'pos_spy', spy_prices=[1,2,3,4]))['reason'] == 'stock_audit_arguments_invalid'
    assert _read(H.spy_entry_quote_audit(head, 'pos_other', spy_prices=[1]))['reason'] == 'stock_position_unknown'
    head.cfg['markets_db'] = tmp_path/'absent.db'
    assert _read(H.spy_entry_quote_audit(head, 'pos_spy', spy_prices=[1]))['reason'] == 'stock_quote_store_unavailable'
    assert not head.cfg['markets_db'].exists() and feed.exists()
    head.actor = 'other'
    assert _read(H.spy_entry_quote_audit(head, 'pos_spy', spy_prices=[1]))['reason'] == 'head_role_required'
