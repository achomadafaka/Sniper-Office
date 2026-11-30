from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

import pytest

from sniper_office.markets import common as C, head_reads as H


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
