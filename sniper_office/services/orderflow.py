"""Import daily public Binance Vision USD-M aggTrades into paper research aggregates."""

import argparse
from contextlib import closing
import csv
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time as clock
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo


ARCHIVE = 'https://data.binance.vision/data/futures/um/daily/aggTrades'
BUCKETS = {key:Decimal(value) for key,value in zip(('BTCUSDT','ETHUSDT','SOLUSDT','DOGEUSDT','HYPEUSDT'),
                                                 ('5','.5','.05','.0001','.02'))}
PERIODS = (60,300,900,3600)
FOOTPRINT_BUCKETS = 8
MAX_BUCKETS = 50_000
MAX_COMPRESSED = 128 << 20
MAX_CSV = 1 << 30
MAX_DB_BYTES = 3 << 30
MIN_GAP_S = 3
DAY_S = 86400
DATASET_ID = 0x4f464c57
NY = ZoneInfo('America/New_York')
HEADER = ('agg_trade_id','price','quantity','first_trade_id','last_trade_id','transact_time','is_buyer_maker')
AMOUNT = re.compile(r'[0-9]{1,18}(?:\.[0-9]{1,18})?')
UINT = re.compile(r'[0-9]{1,18}')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS flow_days(
    symbol TEXT, day TEXT, starts_at INTEGER NOT NULL, ends_at INTEGER NOT NULL,
    archive_sha256 TEXT NOT NULL, agg_trades INTEGER NOT NULL, net_delta REAL NOT NULL, bucket_width REAL NOT NULL,
    PRIMARY KEY(symbol,day));
CREATE TABLE IF NOT EXISTS flow_bars(
    symbol TEXT, span_s INTEGER, starts_at INTEGER, ends_at INTEGER NOT NULL,
    taker_buy REAL NOT NULL,taker_sell REAL NOT NULL,delta REAL NOT NULL,cvd_day REAL NOT NULL,
    agg_trades INTEGER NOT NULL,vwap REAL NOT NULL,footprint TEXT NOT NULL,footprint_omitted_volume REAL NOT NULL,
    PRIMARY KEY(symbol,span_s,starts_at));
CREATE TABLE IF NOT EXISTS flow_profiles(
    symbol TEXT, session TEXT, starts_at INTEGER, ends_at INTEGER NOT NULL,
    poc REAL,value_area_low REAL,value_area_high REAL,volume REAL NOT NULL,
    PRIMARY KEY(symbol,session,starts_at));
'''


class ArchiveError(ValueError):
    pass


class ProviderStop(ArchiveError):
    pass


def _session(day, zone, opening, closing):
    return tuple(int(datetime.combine(day, at, zone).timestamp()) for at in (opening,closing))


def _add(levels, bucket, side, quantity):
    if bucket not in levels and len(levels) == MAX_BUCKETS:
        raise ArchiveError('price_bucket_limit')
    slots = levels.setdefault(bucket, [0.0, 0.0])
    slots[side] += quantity


def _rank(levels):
    return sorted(levels,key=lambda index:(-sum(levels[index]),index))


def _profile(levels, name, start, end, width):
    if not levels:
        return dict(session=name,starts_at=start,ends_at=end,poc=None,value_area_low=None,value_area_high=None,volume=0.)
    keys = sorted(levels)
    volumes = [sum(levels[key]) for key in keys]
    total = math.fsum(volumes)
    center = max(range(len(keys)),key=volumes.__getitem__)
    low = high = center
    selected = volumes[center]
    while selected < .7*total:
        if high+1<len(keys) and (low==0 or volumes[high+1]>volumes[low-1]):
            high+=1
            selected+=volumes[high]
        else:
            low-=1
            selected+=volumes[low]
    return dict(session=name,starts_at=start,ends_at=end,volume=total,poc=float(keys[center]*width),
                value_area_low=float(keys[low]*width),value_area_high=float(keys[high]*width))


class _Bar:
    def __init__(self, span, width):
        self.span, self.width = span,width
        self.start, self.cvd = None,0.
        self.rows = []

    def add(self, at, bucket, side, quantity, price):
        start = at//self.span*self.span
        if start != self.start:
            self.flush()
            self.start, self.qty, self.amount, self.count, self.levels = start,[0.,0.],0.,0,{}
        self.qty[side] += quantity
        self.amount += quantity*price
        self.count += 1
        _add(self.levels,bucket,side,quantity)

    def flush(self):
        if self.start is None:
            return
        buy,sell = self.qty
        total = buy+sell
        keep = _rank(self.levels)[:FOOTPRINT_BUCKETS]
        delta = buy-sell
        self.cvd += delta
        footprint = [[float(key*self.width),*self.levels[key]] for key in sorted(keep)]
        self.rows.append(dict(starts_at=self.start,ends_at=self.start+self.span,taker_buy=buy,taker_sell=sell,delta=delta,
                              cvd_day=self.cvd,agg_trades=self.count,vwap=self.amount/total,footprint=footprint,
                              footprint_omitted_volume=max(0.,total-math.fsum(sum(row[1:]) for row in footprint))))


def _values(row):
    if (len(row)!=7 or not all(UINT.fullmatch(row[index]) for index in (0,3,4,5))
            or not AMOUNT.fullmatch(row[1]) or not AMOUNT.fullmatch(row[2]) or row[6].lower() not in ('true','false')):
        raise ArchiveError('invalid_trade_row')
    identifier, first, last, stamp = (int(row[index]) for index in (0,3,4,5))
    price, quantity = Decimal(row[1]), float(row[2])
    if first>last or price<=0 or quantity<=0:
        raise ArchiveError('invalid_trade_value')
    return identifier, stamp, price, quantity, int(row[6].lower()=='true')


def aggregate(raw, symbol, day):
    width = BUCKETS[symbol]
    day_start = int(datetime.combine(day,time(),timezone.utc).timestamp())
    day_end = day_start+DAY_S
    ny_start,ny_end = _session(day,NY,time(9,30),time(16))
    utc_levels, ny_levels = {},{}
    bars = {span:_Bar(span,width) for span in PERIODS}
    prior_id,prior_at,count = -1,day_start*1000,0
    try:
        with ZipFile(raw) as bundle:
            expected = f'{symbol}-aggTrades-{day}.csv'
            members = bundle.infolist()
            if len(members)!=1 or members[0].filename!=expected or not 0<members[0].file_size<=MAX_CSV:
                raise ArchiveError('unexpected_archive_member')
            with bundle.open(members[0]) as data, io.TextIOWrapper(data,encoding='ascii',newline='') as stream:
                # Parse bounded physical lines so a malformed CSV field cannot allocate the member's full size.
                for number,line in enumerate(iter(lambda:stream.readline(256),'')):
                    if not line.endswith(('\n','\r')) and len(line)==256:
                        raise ArchiveError('trade_row_too_long')
                    row = next(csv.reader([line],strict=True))
                    if number==0 and tuple(row)==HEADER:
                        continue
                    identifier,stamp,price,quantity,side = _values(row)
                    if identifier<=prior_id or not prior_at<=stamp<day_end*1000:
                        raise ArchiveError('archive_order_or_day_mismatch')
                    prior_id,prior_at = identifier,stamp
                    at = stamp//1000
                    level = int(price//width)
                    if level<=0:
                        raise ArchiveError('price_below_bucket_width')
                    _add(utc_levels,level,side,quantity)
                    if ny_start<=at<ny_end:
                        _add(ny_levels,level,side,quantity)
                    px = float(price)
                    for bar in bars.values():
                        bar.add(at,level,side,quantity,px)
                    count+=1
    except (BadZipFile,UnicodeError,csv.Error,RuntimeError) as exc:
        raise ArchiveError('malformed_archive') from exc
    if not count:
        raise ArchiveError('empty_archive')
    for bar in bars.values():
        bar.flush()
    profiles = [_profile(utc_levels,'utc_day',day_start,day_end,width),
                _profile(ny_levels,'new_york',ny_start,ny_end,width)]
    return dict(bars={span:bar.rows for span,bar in bars.items()},profiles=profiles,starts_at=day_start,ends_at=day_end,
                agg_trades=count,bucket_width=float(width),net_delta=bars[60].cvd)


def open_writer(path):
    p = Path(path)
    os.close(os.open(p,os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW,0o600))
    db = sqlite3.connect(p,timeout=1)
    try:
        app_id, = db.execute('PRAGMA application_id').fetchone()
        if app_id!=DATASET_ID and (app_id or db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()):
            raise ArchiveError('unrelated_database')
        db.execute('PRAGMA max_page_count='+str(MAX_DB_BYTES//db.execute('PRAGMA page_size').fetchone()[0]))
        db.executescript(SCHEMA)
        db.execute(f'PRAGMA application_id={DATASET_ID}')
        return db
    except BaseException:
        db.close()
        raise


def store(db, symbol, day, data, digest):
    # A day and all its bars become visible together. Revision never stacks a second day's data.
    day = day.isoformat()
    start,end = data['starts_at'],data['ends_at']
    with db:
        db.execute('DELETE FROM flow_bars WHERE symbol=? AND starts_at>=? AND starts_at<?',(symbol,start,end))
        db.execute('DELETE FROM flow_profiles WHERE symbol=? AND starts_at>=? AND starts_at<?',(symbol,start,end))
        db.execute('INSERT OR REPLACE INTO flow_days VALUES (?,?,?,?,?,?,?,?)',
                   (symbol,day,start,end,digest,data['agg_trades'],data['net_delta'],data['bucket_width']))
        for span,rows in data['bars'].items():
            db.executemany('INSERT INTO flow_bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (
                (symbol,span,*[row[k] for k in ('starts_at','ends_at','taker_buy','taker_sell','delta','cvd_day','agg_trades','vwap')],
                 json.dumps(row['footprint'],separators=(',',':')),row['footprint_omitted_volume']) for row in rows))
        db.executemany('INSERT INTO flow_profiles VALUES (?,?,?,?,?,?,?,?)', (
            (symbol,*[row[k] for k in ('session','starts_at','ends_at','poc','value_area_low','value_area_high','volume')])
            for row in data['profiles']))


def projection(db, *, days=365, symbols=len(BUCKETS)):
    """Scale observed SQLite pages per symbol-day, including indexes and schema overhead."""
    n, = db.execute('SELECT count(*) FROM flow_days').fetchone()
    if not n:
        raise ArchiveError('projection_needs_sample')
    pages, = db.execute('PRAGMA page_count').fetchone()
    page_size, = db.execute('PRAGMA page_size').fetchone()
    sample = pages*page_size
    span = days*symbols
    estimate = (sample*span+n-1)//n
    return dict(sample_bytes=sample,sample_symbol_days=n,target_symbol_days=span,projected_bytes=estimate,
                with_headroom_bytes=estimate*5//4,dataset_cap_bytes=MAX_DB_BYTES)


class _NeverRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _fetch(request):
    return build_opener(ProxyHandler({}),_NeverRedirect()).open(request,timeout=30)


def _download(file, symbol, day, fetch):
    url = f'{ARCHIVE}/{symbol}/{symbol}-aggTrades-{day}.zip'
    request = Request(url,headers={'User-Agent':'Sniper-Office private paper research','Accept-Encoding':'identity'})
    sha,size = hashlib.sha256(),0
    try:
        with fetch(request) as response:
            if response.geturl()!=url or response.status!=200:
                if response.status in (403,429):
                    raise ProviderStop(f'archive_http_{response.status}')
                raise ArchiveError('archive_response_unavailable')
            advertised = response.headers.get('Content-Length')
            if advertised is not None and (not UINT.fullmatch(advertised) or int(advertised)>MAX_COMPRESSED):
                raise ArchiveError('archive_size_refused')
            while chunk := response.read(128*1024):
                size+=len(chunk)
                if size>MAX_COMPRESSED:
                    raise ArchiveError('archive_size_refused')
                sha.update(chunk)
                file.write(chunk)
            if size==0 or advertised is not None and size!=int(advertised):
                raise ArchiveError('archive_length_mismatch')
    except HTTPError as exc:
        if exc.code in (403,429):
            raise ProviderStop(f'archive_http_{exc.code}') from None
        if exc.code==404:
            return None
        raise ArchiveError(f'archive_http_{exc.code}') from None
    except (URLError,OSError) as exc:
        raise ArchiveError('archive_transport_unavailable') from exc
    file.seek(0)
    return sha.hexdigest(),size


def ingest(db, scratch, symbols, start, end, *, fetch=_fetch, wait=clock.sleep, monotonic=clock.monotonic):
    if (not symbols or any(symbol not in BUCKETS for symbol in symbols) or len(set(symbols))!=len(symbols)
            or not date(2019,1,1)<=start<=end<datetime.now(timezone.utc).date() or (end-start).days>=366):
        raise ArchiveError('unsupported_symbol_or_date_window')
    last = None
    for offset in range((end-start).days+1):
        day = start+timedelta(days=offset)
        for symbol in symbols:
            if db.execute('SELECT 1 FROM flow_days WHERE symbol=? AND day=?',(symbol,day.isoformat())).fetchone():
                continue
            if last is not None:
                if (delay:=MIN_GAP_S-(monotonic()-last))>0:
                    wait(delay)
            last=monotonic()
            with tempfile.TemporaryFile(dir=scratch) as raw:
                downloaded = _download(raw,symbol,day,fetch)
                if downloaded is None:
                    yield dict(symbol=symbol,day=day.isoformat(),state='archive_missing')
                    continue
                digest,size = downloaded
                data = aggregate(raw,symbol,day)
                store(db,symbol,day,data,digest)
            yield dict(symbol=symbol,day=day.isoformat(),state='stored',compressed_bytes=size,agg_trades=data['agg_trades'],
                       aggregate_bars=sum(map(len,data['bars'].values())),archive_sha256=digest)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True,type=Path)
    parser.add_argument('--symbols',nargs='+',choices=BUCKETS,default=list(BUCKETS))
    parser.add_argument('--start',type=date.fromisoformat,default=datetime.now(timezone.utc).date()-timedelta(days=1))
    parser.add_argument('--end',type=date.fromisoformat)
    args=parser.parse_args(argv)
    try:
        with os.fdopen(os.open(args.db.with_suffix('.lock'),os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW,0o600),'wb') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with closing(open_writer(args.db)) as db:
                for outcome in ingest(db,args.db.parent,args.symbols,args.start,args.end or args.start):
                    print(json.dumps(outcome,separators=(',',':')),flush=True)
    except (ArchiveError,OSError,sqlite3.Error) as exc:
        parser.exit(1,f'orderflow: {exc}\n')


if __name__=='__main__':
    main()
