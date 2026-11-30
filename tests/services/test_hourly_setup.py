import json
from types import SimpleNamespace

from sniper_office.services import hourly_setup as H, replay_tools as R


def candles(closes,coin='BTC'):
    return [dict(start_ts=i*3600,end_ts=(i+1)*3600,low=v-2,high=v+1,close=v,coin=coin,interval='1h')
            for i,v in enumerate(closes,1)]


def check(experiment,bars,coin='BTC',**kwargs):
    end=bars[-1]['end_ts']
    return H.prefilter(experiment,coin,bars,{'latest_close':end,'missing_hours':0,'stale':False},end+60,**kwargs)


def test_failed_breakout_uses_three_resistance_bars_and_both_strict_closes():
    bars=candles((99,100,99,102,100))
    assert check(H.FAILED_BREAKOUT,bars)['state']=='pending_live_checks'
    bars[-1]['close']=101
    assert check(H.FAILED_BREAKOUT,bars)['state']=='setup_absent'
    assert check(H.FAILED_BREAKOUT,candles((99,100,99,102,100),'HYPE'),'HYPE')['state']=='data_unknown'


def test_rising_close_checks_inclusive_return_and_close_range():
    bars=candles((100,100.2,100.3))
    bars[-1].update(low=100,high=100.4)
    assert check(H.RISING_CLOSE,bars)['state']=='pending_live_checks'
    bars[-1].update(high=100.5)
    assert check(H.RISING_CLOSE,bars)['state']=='setup_absent'
    bars[-1].update(close=100.29,high=100.3)
    assert check(H.RISING_CLOSE,bars)['state']=='setup_absent'


def test_retest_short_needs_a_dated_pre_rebound_low_and_handles_hype():
    bars=candles((9.5,),'HYPE')
    context=dict(breakdown_low=9.6,breakdown_at=6900,rebound_at=7000)
    assert check(H.CONFIRMED_BREAKDOWN,bars,'HYPE',breakdown=context)['state']=='pending_live_checks'
    assert check(H.CONFIRMED_BREAKDOWN,bars,'HYPE',breakdown=dict(context,breakdown_low=9.5))['state']=='setup_absent'
    assert check(H.CONFIRMED_BREAKDOWN,bars,'HYPE',breakdown=dict(context,rebound_at=7200))['state']=='data_unknown'
    assert check(H.CONFIRMED_BREAKDOWN,bars,'BTC',breakdown=context)['state']=='data_unknown'


def test_missing_incomplete_uncovered_and_stale_bars_stay_unknown():
    bars=candles((100,101,102))
    end=bars[-1]['end_ts']
    scope=dict(latest_close=end,missing_hours=0,stale=False)
    assert H.prefilter(H.RISING_CLOSE,'BTC',bars,scope,end+3600)['state']=='data_unknown'
    assert H.prefilter(H.RISING_CLOSE,'BTC',bars,dict(scope,missing_hours=1),end+60)['state']=='data_unknown'
    bars[1].update(status='missing')
    assert check(H.RISING_CLOSE,bars)['state']=='data_unknown'


def test_registered_read_uses_host_clock_and_returns_hype_reference():
    bars=candles((9.5,),'HYPE')
    end=bars[-1]['end_ts']
    host=SimpleNamespace(clock=lambda: end+3601)
    fn=next(entry[-1] for entry in R.TOOLS if entry[0]=='hourly_setup_prefilter')
    args=dict(experiment_id=H.RECLAIM_RETEST,coin='HYPE',candles=bars,
              coverage=dict(latest_close=end,missing_hours=0,stale=False))
    reply=lambda: json.loads(fn(host,**args)['content'][0]['text'])
    assert reply()['state']=='data_unknown'
    host.clock=lambda: end+30
    assert reply()['reference']['close']==9.5 and reply()['state']=='pending_live_checks'
