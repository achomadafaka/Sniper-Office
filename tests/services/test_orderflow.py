from contextlib import closing
from datetime import date, datetime, timezone
import io
import sqlite3
from urllib.error import HTTPError
from zipfile import ZipFile

import pytest

from sniper_office.services import orderflow as O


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
    assert one['footprint']==[[100,2,0]] and one['footprint_omitted_volume']==1
    assert five['taker_buy']==5 and five['taker_sell']==1 and five['vwap']==pytest.approx(635/6)
    assert data['bars'][60][-1]['cvd_day']==1 and len(data['bars'][60])==3
    profiles={row['session']:row for row in data['profiles']}
    assert profiles['utc_day']['poc']==110 and profiles['utc_day']['value_area_high']==115
    assert profiles['new_york']['poc']==115 and profiles['new_york']['volume']==5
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
