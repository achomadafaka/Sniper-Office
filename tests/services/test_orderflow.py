from contextlib import closing
from datetime import date, datetime, timezone
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
from threading import Thread
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request
from zipfile import ZipFile

import pytest

from sniper_office.services import orderflow as O
from sniper_office.services import orderflow_read as Q
from sniper_office.services import replay_reports as R, replay_tools as T
from sniper_office.services.replay_workspace import LocalWorkspace
from sniper_office.markets import common as C


DAY = date(2026,11,26)
START = int(datetime(2026,11,26,tzinfo=timezone.utc).timestamp())


def archive(symbol,day,lines):
    raw = io.BytesIO()
    with ZipFile(raw,'w') as out:
        out.writestr(f'{symbol}-aggTrades-{day}.csv','\n'.join(lines)+'\n')
    raw.seek(0)
    return raw


def lines():
    yield 'agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker'
    for i,(sec,price,qty,maker) in enumerate([(10,100,2,'false'),(15,105,1,'true'),(80,110,3,'false'),
                                             (15*3600,115,4,'true'),(15*3600+15,110,1,'false')],1):
        yield f'{i},{price},{qty},{2*i-1},{2*i},{(START+sec)*1000},{maker}'


def test_archive_aggregates_side_vwap_cvd_levels_and_rollups(tmp_path,monkeypatch):
    monkeypatch.setattr(O,'FOOTPRINT_BUCKETS',1)
    raw=archive('BTCUSDT',DAY,list(lines()))
    data=O.aggregate(raw,'BTCUSDT',DAY)
    one,five = (data['bars'][seconds][0] for seconds in (60,300))
    assert one['taker_buy']==2 and one['taker_sell']==1 and one['delta']==one['cvd_day']==1
    assert one['vwap']==pytest.approx(305/3) and one['agg_trades']==2
    assert (one['open'],one['high'],one['low'],one['close'],one['volume'])==(100,105,100,105,3)
    assert one['footprint']==[[100,2,0]] and one['footprint_omitted_volume']==1
    assert five['taker_buy']==5 and five['taker_sell']==1 and five['vwap']==pytest.approx(635/6)
    assert data['bars'][60][-1]['cvd_day']==1 and len(data['bars'][60])==3
    profiles={row['session']:row for row in data['profiles']}
    assert profiles['utc_day']['poc']==110 and profiles['utc_day']['value_area_high']==115
    assert profiles['new_york']['poc']==115 and profiles['new_york']['volume']==5
    assert data['prefixes'][0]['ends_at']==START+15*3600+300 and data['prefixes'][0]['poc']==115
    path=tmp_path/'research.db'
    with closing(O.open_writer(path)) as db:
        O.store(db,'BTCUSDT',DAY,data,'a'*64)
        assert db.execute('SELECT COUNT(*) FROM flow_bars').fetchone()[0]==sum(map(len,data['bars'].values()))
        assert db.execute('SELECT net_delta FROM flow_days').fetchone()[0]==1
        O.store(db,'BTCUSDT',DAY,data,'a'*64)
        assert db.execute('SELECT count(*) FROM flow_days').fetchone()[0]==1
        size = O.projection(db)
        assert size['sample_symbol_days']==1 and size['target_symbol_days']==365*5
        assert size['projected_bytes']==size['sample_bytes']*365*5
        assert size['with_headroom_bytes']==size['projected_bytes']*5//4


def test_archive_refuses_malformed_or_out_of_day_coverage():
    rows=list(lines())
    for bad in (rows[:2]+rows[1:2], rows[:-1]+[rows[-1].replace(',false',',unknown')],
                rows[:-1]+[f'6,100,1,11,12,{(START+86400)*1000},false']):
        with pytest.raises(O.ArchiveError):
            O.aggregate(archive('BTCUSDT',DAY,bad),'BTCUSDT',DAY)


def test_archive_accepts_bounded_scientific_quantity_as_in_doge_archive():
    stamp=(START+10)*1000
    row=f'976256527,0.14625,1.0876497E7,3125622726,3125622770,{stamp},true'
    result=O.aggregate(archive('DOGEUSDT',DAY,[row]),'DOGEUSDT',DAY)
    assert result['bars'][60][0]['taker_sell']==10_876_497
    with pytest.raises(O.ArchiveError):
        O.aggregate(archive('DOGEUSDT',DAY,[row.replace('E7','E99')]),'DOGEUSDT',DAY)


def test_archive_member_and_physical_line_limits(monkeypatch):
    with pytest.raises(O.ArchiveError,match='trade_row_too_long'):
        O.aggregate(archive('BTCUSDT',DAY,['9'*300]),'BTCUSDT',DAY)
    monkeypatch.setattr(O,'MAX_CSV',32)
    with pytest.raises(O.ArchiveError,match='unexpected_archive_member'):
        O.aggregate(archive('BTCUSDT',DAY,list(lines())),'BTCUSDT',DAY)


@pytest.mark.parametrize('length,body,reason,reads', [
    (None,b'0123456789','archive_size_refused',1),
    ('100',b'ab','archive_size_refused',0),
    ('4',b'ab','archive_length_mismatch',2),
])
def test_download_bounds_both_advertised_and_received_bytes(monkeypatch,length,body,reason,reads):
    monkeypatch.setattr(O,'MAX_COMPRESSED',8)
    seen=[]

    class Body(io.BytesIO):
        status=200
        headers={} if length is None else {'Content-Length':length}
        def geturl(self): return self.url
        def read(self,*args):
            seen.append(1)
            return super().read(*args)

    def fetch(req):
        response=Body(body)
        response.url=req.full_url
        return response

    with pytest.raises(O.ArchiveError,match=reason):
        O._download(io.BytesIO(),'BTCUSDT',DAY,fetch)
    assert len(seen)==reads


def test_archive_opener_never_follows_redirects():
    paths=[]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            paths.append(self.path)
            self.send_response(302 if self.path=='/original' else 200)
            if self.path=='/original':
                self.send_header('Location','/redirected')
            self.end_headers()

    with ThreadingHTTPServer(('127.0.0.1',0),Handler) as server:
        worker=Thread(target=server.serve_forever,daemon=True)
        worker.start()
        try:
            with pytest.raises(HTTPError,match='302'):
                O._fetch(Request(f'http://127.0.0.1:{server.server_port}/original'))
        finally:
            server.shutdown()
            worker.join(timeout=2)
    assert paths==['/original']


def test_download_checks_final_url_even_if_transport_returns_200():
    class Redirected(io.BytesIO):
        status=200
        headers={}
        def geturl(self): return 'https://different.example/file.zip'
    with pytest.raises(O.ArchiveError,match='archive_response_unavailable'):
        O._download(io.BytesIO(),'BTCUSDT',DAY,lambda req:Redirected(b'body'))


@pytest.mark.parametrize('status',[403,429])
def test_provider_stop_halts_the_remaining_batch(tmp_path,status):
    calls=[]

    def fetch(request):
        calls.append(request.full_url)
        raise HTTPError(request.full_url,status,'refused',{},None)

    with closing(O.open_writer(tmp_path/'throttled.db')) as db:
        with pytest.raises(O.ProviderStop,match=str(status)):
            list(O.ingest(db,tmp_path,('BTCUSDT','HYPEUSDT'),DAY,DAY,fetch=fetch))
        assert db.execute('SELECT count(*) FROM flow_days').fetchone()[0]==0
    assert len(calls)==1 and calls[0].startswith('https://data.binance.vision/data/futures/um/daily/aggTrades/BTCUSDT/')


def test_unrelated_database_is_refused(tmp_path):
    path=tmp_path/'unrelated.db'
    with closing(sqlite3.connect(path)) as db,db:
        db.execute('CREATE TABLE positions(id TEXT)')
    with pytest.raises(O.ArchiveError):
        O.open_writer(path)


def test_sqlite_page_cap_and_read_deadline(tmp_path,monkeypatch):
    path=tmp_path/'flow.db'
    monkeypatch.setattr(O,'MAX_DB_BYTES',512*1024)
    with closing(O.open_writer(path)) as db:
        size=db.execute('PRAGMA page_size').fetchone()[0]
        assert db.execute('PRAGMA max_page_count').fetchone()[0]==(512*1024)//size
    with Q.reader(path,deadline=-1) as db,pytest.raises(sqlite3.OperationalError,match='interrupted'):
        db.execute('WITH RECURSIVE series(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM series WHERE x<10000) '
                   'SELECT count(*) FROM series').fetchone()


def test_funding_archive_is_month_and_symbol_bound_and_preserves_milliseconds():
    path='BTCUSDT-fundingRate-2026-11.csv'
    stamp=START*1000+1
    fixture=f'calc_time,funding_interval_hours,last_funding_rate\n{stamp},8,0.00007981\n{stamp+8*3600*1000},8,-0.0001\n'
    raw=io.BytesIO()
    with ZipFile(raw,'w') as z:
        z.writestr(path,fixture)
    raw.seek(0)
    assert O.funding_rows(raw,'BTCUSDT',date(2026,11,1))==[(stamp,8,.00007981),(stamp+8*3600*1000,8,-.0001)]
    with pytest.raises(O.ArchiveError):
        O.funding_rows(raw,'HYPEUSDT',date(2026,11,1))


@pytest.mark.parametrize('stamp,rate',[(START*1000,'-1.0001'),((START+5*86400)*1000,'.01')])
def test_funding_archive_refuses_unphysical_rate_or_future_month(stamp,rate):
    if rate.startswith('.'):
        rate='0'+rate
    raw=io.BytesIO()
    with ZipFile(raw,'w') as out:
        out.writestr('BTCUSDT-fundingRate-2026-11.csv',','.join(O.FUNDING_HEADER)+f'\n{stamp},8,{rate}\n')
    raw.seek(0)
    with pytest.raises(O.ArchiveError,match='funding_sample_invalid'):
        O.funding_rows(raw,'BTCUSDT',date(2026,11,1))


def test_read_snapshot_tracks_missing_days_and_never_exposes_future_bar_or_profile(tmp_path):
    from datetime import timedelta

    path=tmp_path/'flow.db'
    later=DAY+timedelta(days=2)
    start=START+2*86400
    original=list(lines())
    shifted=[original[0]] + [','.join(row.split(',')[:5]+[str(int(row.split(',')[5])+2*86400*1000),row.split(',')[6]])
                             for row in original[1:]]
    with closing(O.open_writer(path)) as db:
        O.store(db,'BTCUSDT',DAY,O.aggregate(archive('BTCUSDT',DAY,original),'BTCUSDT',DAY),'a'*64)
        O.store(db,'BTCUSDT',later,O.aggregate(archive('BTCUSDT',later,shifted),'BTCUSDT',later),'b'*64)
    with Q.reader(path) as db:
        early=Q.window(db,'BTCUSDT','1m',start,start+120,now=start+120,limit=1)
        [row]=early['rows']
        assert row['ends_at']==start+60 and row['cvd_day']==1 and row['cvd_observed']==2
        assert row['cvd_prior_gap_days']==1 and row['cvd_observed_from']==START
        assert early['next_start']==start+60 and all(p['ends_at']<=start+120 for p in early['profiles'])
        assert [p['session'] for p in early['profiles']]==['new_york','utc_day']
        assert all(p['ends_at']<=START+86400 for p in early['profiles'])
        second=Q.window(db,'BTCUSDT','1m',early['next_start'],start+120,now=start+120)
        assert second['next_start'] is None and second['rows'][0]['ends_at']==start+120
        with pytest.raises(sqlite3.OperationalError,match='readonly'):
            db.execute('DELETE FROM flow_days')
        assert Q.completed_at(db,'BTCUSDT',60,start+61) is None
        assert Q.completed_at(db,'BTCUSDT',60,start+60)['ends_at']==start+60
        with pytest.raises(ValueError,match='window'):
            Q.window(db,'BTCUSDT','1m',start,start+120,now=start+60)
        with pytest.raises(ValueError,match='window'):
            Q.window(db,'BTCUSDT','1m',start,start+120,now=start+120,limit=13)
        with pytest.raises(ValueError,match='window'):
            Q.window(db,'BTCUSDT','1m',start,start+31*86400+60,now=start+32*86400)
        with pytest.raises(ValueError,match='window'):
            Q.window(db,'XRPUSDT','1m',start,start+120,now=start+120)


def test_replay_uses_same_trade_bars_and_cuts_funding_and_profiles_at_completion(tmp_path):
    path=tmp_path/'flow.db'
    first=START+15*3600
    sequence=list(lines())+[f'6,125,40,11,12,{(first+301)*1000},false']
    with closing(O.open_writer(path)) as db:
        O.store(db,'BTCUSDT',DAY,O.aggregate(archive('BTCUSDT',DAY,sequence),'BTCUSDT',DAY),'a'*64)
        with db:
            db.executemany('INSERT INTO flow_funding VALUES (?,?,?,?)',
                           [('BTCUSDT',(first+300)*1000+1,8,.0008),('BTCUSDT',(first+600)*1000+1,8,-.0016)])
    with Q.reader(path) as db:
        bars = list(Q.replay_bars(db,['BTCUSDT'],'5m',first,first+600))
        assert [(bar.open,bar.close,bar.volume) for bar in bars]==[(115,110,5),(125,125,40)]
        context=Q.features(db)
        data=context(first+300,bars[:1])['BTCUSDT']
        assert data['bar']['ends_at']==first+300 and data['bar']['delta']==-3
        assert data['developing_ny']['volume']==5 and data['developing_ny']['poc']==115
        assert data['profiles']==[]
        assert context(first+600,bars[1:])['BTCUSDT']['developing_ny']['poc']==125
        with pytest.raises(ValueError,match='cut'):
            context(first+300,bars[1:])
        lookup,missing=Q.funding_terms(db,(first,first+600))
        assert lookup('BTCUSDT',first+300)==(None,None) and missing=={'BTCUSDT'}
        assert lookup('BTCUSDT',first+301)==(.0001,None)
        assert lookup('BTCUSDT',first+600)==(.0001,None)
        expires=first+300+8*3600+60
        lookup,missing=Q.funding_terms(db,(first,first+600))
        assert lookup('BTCUSDT',expires)==(.0001,None)
        assert lookup('BTCUSDT',expires+1)==(None,None) and missing=={'BTCUSDT'}


def test_replay_engine_sends_only_completed_orderflow_to_worker_and_keeps_unknown_funding(tmp_path,monkeypatch):
    path=tmp_path/'flow.db'
    sequence=list(lines())[:4]
    with closing(O.open_writer(path)) as db:
        O.store(db,'BTCUSDT',DAY,O.aggregate(archive('BTCUSDT',DAY,sequence),'BTCUSDT',DAY),'a'*64)
    cuts=[]

    class Worker:
        def __init__(self,code,params,**opts): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def on_bar(self,at,bars,positions,*,orderflow):
            assert all(bar.end==at for bar in bars)
            assert orderflow['BTCUSDT']['bar']['ends_at']==at
            cuts.append((at,orderflow['BTCUSDT']['bar']['cvd_day']))
            return {}

    monkeypatch.setattr(R,'Jail',Worker)
    real_run=R.bar_book.run
    def check_terms(bars,on_bar,*,terms,policy):
        assert terms('BTCUSDT',START)==(None,3)
        return real_run(bars,on_bar,terms=terms,policy=policy)
    monkeypatch.setattr(R.bar_book,'run',check_terms)
    with Q.reader(path) as db:
        bars=list(Q.replay_bars(db,['BTCUSDT'],'1m',START,START+120))
        out=R.one(db,bars,['BTCUSDT'],b'..',{},(START,START+120),{'perp_max_leverage':3},time.monotonic()+5,venue=Q.VENUE)
    assert cuts==[(START+60,1),(START+120,4)]
    assert out['missing_terms']==['BTCUSDT'] and not out['coverage_complete']


def test_researcher_binance_replay_through_real_worker_and_missing_bar_refusal(tmp_path,monkeypatch):
    path,ledger=tmp_path/'flow.db',tmp_path/'ledger.db'
    with closing(C.connect(ledger,C.LEDGER_SCHEMA)):
        pass
    rows=[f'{i},100,2,{i},{i},{(START+i*60+1)*1000},false' for i in range(6)]
    with closing(O.open_writer(path)) as db:
        O.store(db,'BTCUSDT',DAY,O.aggregate(archive('BTCUSDT',DAY,rows),'BTCUSDT',DAY),'a'*64)
    workspace=LocalWorkspace(tmp_path)
    code=b'''class Strategy:
    def __init__(self, params): pass
    def on_bar(self, ctx):
        [bar] = ctx.bars
        [symbol] = ctx.orderflow
        assert symbol == bar.symbol
        assert bar.end == ctx.at == ctx.orderflow[symbol]['bar']['ends_at']
        assert ctx.orderflow[symbol]['bar']['delta'] == 2
        assert not ctx.orderflow[symbol]['profiles']
        return {}
'''
    role='researcher'
    monkeypatch.setattr(T.T,'role_of',lambda tools:role)
    tools=SimpleNamespace(actor='a',epoch='e',clock=lambda:START+1000,workspace=tmp_path,
                          cfg={'orderflow_db':path,'markets_ledger_db':ledger})
    def run():
        result=T._backtest_run(tools,'strategy.py',['BTCUSDT'],'1m',START,START+360,venue=Q.VENUE,snapshot=(workspace,code))
        return json.loads(result['content'][0]['text'])
    read=json.loads(T.orderflow_read(tools,'BTCUSDT','1m',START,START+360)['content'][0]['text'])
    assert read['state']=='known' and read['observed_bars']==6
    role='head'
    assert run()['reason']=='orderflow_researcher_required'
    role='researcher'
    first=run()
    assert first['state']=='known'
    assert run()['reason']==f'duplicate_of={first["backtest_id"]}'
    with closing(sqlite3.connect(ledger)) as db:
        stored=json.loads(db.execute('SELECT report FROM bk_backtests').fetchone()[0])
        assert stored['flow_source']==stored['price_source']=='binance_vision_usdm_aggTrades'
        assert stored['funding_coverage']=='unknown_or_incomplete' and not stored['passed']
    with closing(sqlite3.connect(path)) as db,db:
        db.execute('UPDATE flow_days SET archive_sha256=?',('b'*64,))
    revised=run()
    assert revised['state']=='known' and revised['backtest_id']!=first['backtest_id'] and 'reason' not in revised
    with closing(sqlite3.connect(path)) as db,db:
        db.execute('DELETE FROM flow_bars WHERE starts_at=? AND span_s=60',(START+60,))
    assert run()['reason']=='orderflow_bar_coverage_incomplete'


def test_binance_one_minute_budget_refuses_before_opening_workspace(monkeypatch):
    monkeypatch.setattr(T.T,'role_of',lambda _:'researcher')
    monkeypatch.setattr(T,'SandboxWorkspace',lambda *_:pytest.fail('budget must run before opening the workspace'))
    start,end=START,START+30*86400
    tools=SimpleNamespace(clock=lambda:end+1)
    reply=T._backtest_run(tools,'strategy.py',list(Q.SYMBOLS),'1m',start,end,venue=Q.VENUE)
    body=json.loads(reply['content'][0]['text'])
    assert body['reason']=='backtest_input' and '129600 completed 1m bars' in body['detail']
