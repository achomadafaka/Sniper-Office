"""Head's read-only tools over receipts already persisted by the Office."""

from contextlib import closing
from functools import wraps
import json
import math
import re
import sqlite3
import time

from . import common as C, tools as T


DAY = 86400
PAGE = 24
NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}')


def _reader(path):
    conn = C.ro(path)
    conn.execute('PRAGMA busy_timeout=500')
    deadline = time.monotonic()+1
    conn.set_progress_handler(lambda: int(time.monotonic()>deadline),2000)
    return conn


def _head_read(fn):
    @wraps(fn)
    def read(tools, *args, **kwargs):
        try:
            with closing(_reader(tools.db_path)) as office:
                seat = office.execute('SELECT role,epoch_id,sealed,incarnation FROM office_v2_roster WHERE actor_id=?',
                                      (tools.actor,)).fetchone()
            if seat is None or tuple(seat) != ('head',tools.epoch,0,tools.incarnation):
                return T.refused('head_role_required')
            path = tools.cfg.get('markets_ledger_db')
            if not path:
                return T.unknown('head_read_unavailable')
            with closing(_reader(path)) as ledger:
                ledger.execute('BEGIN')
                return fn(ledger,T.now_of(tools),*args,**kwargs)
        except (OSError,sqlite3.Error):
            return T.unknown('head_read_unavailable')
    return read


def _valid_name(value):
    return isinstance(value,str) and NAME.fullmatch(value) is not None


def _number(value):
    return type(value) in (int,float) and abs(value) <= 1e100 and math.isfinite(value)


def _window(left,right,now):
    return _number(left) and _number(right) and _number(now) and 0 <= left < right <= now and right-left <= 31*DAY


def _decode(text):
    try:
        doc = json.loads(text)
        return doc if isinstance(doc,dict) else {}
    except (TypeError,ValueError,RecursionError):
        return {}


def _small(text):
    return ' '.join(text[:400].split())[:200] if isinstance(text,str) else None


@_head_read
def book_orders(ledger,now,book_id,start,end,limit=PAGE,before_id=None):
    if not _valid_name(book_id) or not _window(start,end,now):
        return T.refused('book_order_window_invalid',hint='Use an exact book ID and a past [start,end) UTC epoch range of at most 31 days.')
    if type(limit) is not int or not 1 <= limit <= PAGE or (before_id is not None and
            (type(before_id) is not int or not 0 < before_id < 2**63)):
        return T.refused('book_order_page_invalid')
    where = "FROM bk_events WHERE book_id=? AND at>=? AND at<? AND kind IN ('open','refused')"
    args = (book_id,start,end)
    counts = dict(ledger.execute('SELECT kind,count(*) '+where+' GROUP BY kind',args).fetchall())
    if not counts and ledger.execute('SELECT 1 FROM bk_books WHERE book_id=?',(book_id,)).fetchone() is None:
        return T.unknown('book_unknown')
    if before_id is not None:
        where += ' AND id<?'
        args += (before_id,)
    page = ledger.execute('SELECT id,pos_id,at,kind,detail_json '+where+' ORDER BY id DESC LIMIT ?',(*args,limit+1)).fetchall()
    rows = []
    for row in page[:limit]:
        doc = _decode(row['detail_json'])
        rows.append(dict(event_id=row['id'],pos_id=row['pos_id'],at=row['at'],
                         state='filled' if row['kind']=='open' else 'refused',
                         **{key:_small(doc.get(key)) for key in ('reason','role','strategy','instrument','side')}))
    filled,refused = counts.get('open',0),counts.get('refused',0)
    totals = dict(attempted=filled+refused,filled=filled,refused=refused,unfilled=refused)
    return T.out(dict(state='known',book_id=book_id,start=start,end=end,counts=totals,rows=rows,
                      coverage='persisted_ledger_receipts',earlier_tool_attempts='unavailable',
                      next_before_id=rows[-1]['event_id'] if len(page)>limit else None))


TOOLS = (
    ('book_orders','Head: read persisted paper order attempts for an exact book, over [start,end) UTC epoch seconds. Filled/refused counts and receipt rows; checks before the ledger are unavailable.',
     dict(book_id=T.S,start=T.N,end=T.N,limit={'type':'integer'},before_id={'type':'integer'}),
     ['book_id','start','end'],book_orders),
)
