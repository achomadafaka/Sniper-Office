"""Bounded reads of completed Binance USD-M aggregate-trade features."""

from bisect import bisect_right
from contextlib import closing,contextmanager
from functools import lru_cache
from heapq import merge
import json
from operator import itemgetter
from pathlib import Path
import sqlite3
import time

from ..backtest import Bar
from . import orderflow as O


PERIODS = {'1m':60,'5m':300,'15m':900,'1h':3600}
VENUE = 'binance_vision'
SYMBOLS = tuple(O.BUCKETS)


@contextmanager
def reader(path,*,deadline=1):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=.5)) as db:
        db.row_factory=sqlite3.Row
        until=time.monotonic()+deadline
        db.set_progress_handler(lambda: int(time.monotonic()>until),2000)
        if db.execute('PRAGMA application_id').fetchone()[0]!=O.DATASET_ID:
            raise ValueError('not an order-flow dataset')
        db.execute('BEGIN')
        yield db


def _prior(db,symbol,day):
    first,count,delta = db.execute('SELECT min(starts_at),count(*),coalesce(sum(net_delta),0) FROM flow_days '
                                    'WHERE symbol=? AND ends_at<=?',(symbol,day)).fetchone()
    return (first if first is not None else day,0 if first is None else (day-first)//O.DAY_S-count,delta)


def _bar(row,history):
    doc=dict(row)
    doc.pop('symbol',None)
    doc.pop('span_s',None)
    doc['footprint']=json.loads(doc['footprint'])
    start,gaps,delta=history
    return dict(doc,cvd_observed_from=start,cvd_prior_gap_days=gaps,cvd_observed=doc['cvd_day']+delta)


def completed_at(db,symbol,span,at):
    if symbol not in O.BUCKETS or span not in O.PERIODS or type(at) is not int or at%span:
        return None
    row=db.execute('SELECT * FROM flow_bars WHERE symbol=? AND span_s=? AND starts_at=? AND ends_at=?',
                   (symbol,span,at-span,at)).fetchone()
    return _bar(row,_prior(db,symbol,row['starts_at']//O.DAY_S*O.DAY_S)) if row else None


def profiles(db,symbol,at):
    return [dict(row) for name in ('new_york','utc_day') for row in db.execute(
        'SELECT session,starts_at,ends_at,poc,value_area_low,value_area_high,volume FROM flow_profiles '
        'WHERE symbol=? AND session=? AND starts_at<=? AND ends_at<=? ORDER BY starts_at DESC LIMIT 1',
        (symbol,name,at,at))]


def replay_bars(db,symbols,timeframe,start,end):
    def one(symbol):
        for row in db.execute('SELECT starts_at,ends_at,open,high,low,close,volume FROM flow_bars WHERE symbol=? AND span_s=? '
                              'AND starts_at>=? AND starts_at<=? AND ends_at=starts_at+? AND open IS NOT NULL ORDER BY starts_at',
                              (symbol,span,start,end-span,span)):
            yield Bar(symbol,*tuple(row))

    span=PERIODS[timeframe]
    return merge(*(one(symbol) for symbol in symbols),key=lambda bar: (bar.start,bar.symbol))


def features(db):
    @lru_cache(maxsize=32)
    def prior(symbol,day):
        return _prior(db,symbol,day)

    def capture(at,completed):
        outputs={}
        for bar in completed:
            if bar.end!=at:
                raise ValueError('order-flow cut does not match completed bar')
            row=db.execute('SELECT * FROM flow_bars WHERE symbol=? AND span_s=? AND starts_at=? AND ends_at=?',
                           (bar.symbol,bar.end-bar.start,bar.start,at)).fetchone()
            if row is None:
                raise ValueError('order-flow bar unavailable at cut')
            day=bar.start//O.DAY_S*O.DAY_S
            developing=db.execute('SELECT starts_at,ends_at,poc,value_area_low,value_area_high,volume FROM flow_profile_prefixes '
                                  'WHERE symbol=? AND ends_at>? AND ends_at<=? ORDER BY ends_at DESC LIMIT 1',
                                  (bar.symbol,at-300,at)).fetchone()
            outputs[bar.symbol]=dict(bar=_bar(row,prior(bar.symbol,day)),profiles=profiles(db,bar.symbol,at),
                                     developing_ny=dict(developing) if developing else None)
        return outputs

    return capture


def funding_rows(db,symbol,span):
    return [tuple(row) for row in db.execute('SELECT at_ms,interval_hours,rate FROM flow_funding WHERE symbol=? '
                                            'AND at_ms>=? AND at_ms<=? ORDER BY at_ms',
                                            (symbol,(span[0]-O.DAY_S-60)*1000,span[1]*1000))]


def funding_terms(db,span,*,paper_leverage=None):
    """Match previous settled rate only; convert the provider interval to the engine's hourly input."""
    missing=set()

    @lru_cache(maxsize=32)
    def prior(symbol):
        return funding_rows(db,symbol,span)

    def lookup(symbol,at):
        rows=prior(symbol)
        index=bisect_right(rows,at*1000,key=itemgetter(0))-1
        if index>=0:
            stamp,hours,rate=rows[index]
            if at*1000-stamp<=(hours*3600+60)*1000:
                return rate/hours,paper_leverage
        missing.add(symbol)
        return None,paper_leverage

    lookup.assumed=set()
    return lookup,missing


def archive_hashes(db,symbol,end):
    """Earlier days contribute to continuous CVD even if the date is before this replay window."""
    return [tuple(row) for row in db.execute('SELECT day,archive_sha256,data_version FROM flow_days WHERE symbol=? '
                                            'AND starts_at<? ORDER BY day',(symbol,end))]


def window(db,symbol,timeframe,start,end,*,now,limit=12):
    span=PERIODS.get(timeframe) if isinstance(timeframe,str) else None
    if (not isinstance(symbol,str) or symbol not in O.BUCKETS or span is None or type(start) is not int or type(end) is not int
            or not 0<=start<end<=now or end-start>31*O.DAY_S or start%span or end%span or type(limit) is not int or not 1<=limit<=12):
        raise ValueError('invalid completed order-flow window')
    args = (symbol,span,start,end-span,end)
    where = 'FROM flow_bars WHERE symbol=? AND span_s=? AND starts_at>=? AND starts_at<=? AND ends_at<=?'
    count = db.execute('SELECT count(*) '+where,args).fetchone()[0]
    rows=db.execute('SELECT * '+where+' ORDER BY starts_at LIMIT ?',(*args,limit+1)).fetchall()
    prior={}
    out=[]
    for row in rows[:limit]:
        day=row['starts_at']//O.DAY_S*O.DAY_S
        if day not in prior:
            prior[day]=_prior(db,symbol,day)
        out.append(_bar(row,prior[day]))
    days=[row[0] for row in db.execute('SELECT day FROM flow_days WHERE symbol=? AND starts_at<? AND ends_at>? ORDER BY day',
                                      (symbol,end,start))]
    expected=(end-start)//span
    return dict(state='known' if count==expected else 'partial',symbol=symbol,timeframe=timeframe,source='binance_vision_usdm_aggTrades',
                start=start,end=end,expected_bars=expected,observed_bars=count,archive_days=days,rows=out,profiles=profiles(db,symbol,end),
                next_start=rows[limit]['starts_at'] if len(rows)>limit else None)
