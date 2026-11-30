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
