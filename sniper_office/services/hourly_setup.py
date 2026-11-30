"""Completed-candle checks from specific registered paper experiments."""

from decimal import Decimal

from .inside_hour import HOUR, _finite_number, _hour_range


FAILED_BREAKOUT = 'experiment-e93502c5b880e0cdc850a66b'
CONFIRMED_BREAKDOWN = 'experiment-5a20a5ff404ac4dacb88e381'
RISING_CLOSE = 'experiment-4c1877ed6443fc3025c80b8e'
RECLAIM_RETEST = 'experiment-6a46666c500df9b935b8c888'
WINDOWS = {FAILED_BREAKOUT:5, CONFIRMED_BREAKDOWN:1, RISING_CLOSE:3, RECLAIM_RETEST:1}


def prefilter(experiment_id, coin, candles, coverage, now, breakdown=None):
    if not isinstance(experiment_id,str) or experiment_id not in WINDOWS:
        return dict(state='data_unknown',reason='experiment_unsupported')
    if coin!='BTC' and not (coin=='HYPE' and experiment_id in (CONFIRMED_BREAKDOWN,RECLAIM_RETEST)):
        return dict(state='data_unknown',reason='instrument_unsupported')
    n = WINDOWS[experiment_id]
    if not isinstance(candles,list) or len(candles)!=n:
        return dict(state='data_unknown',reason='candle_count',expected=n)
    hours = []
    for candle in candles:
        hour = _hour_range(candle,coin)
        close = candle.get('close') if hour else None
        if not hour or not _finite_number(close) or not hour['low']<=close<=hour['high']:
            return dict(state='data_unknown',reason='invalid_candle')
        hours.append(dict(hour,close=close))
    if any(a['end_ts']!=b['start_ts'] for a,b in zip(hours,hours[1:])):
        return dict(state='data_unknown',reason='noncontiguous_candles')
    end = hours[-1]['end_ts']
    if (not isinstance(coverage,dict) or coverage.get('latest_close')!=end
            or type(coverage.get('missing_hours')) is not int or coverage['missing_hours']!=0
            or coverage.get('stale') is not False or not _finite_number(now) or not 0<=now-end<HOUR):
        return dict(state='data_unknown',reason='candle_coverage_unconfirmed')

    last = hours[-1]
    close = Decimal(str(last['close']))
    reply = dict(experiment_id=experiment_id,coin=coin,latest_completed_at=end,close=last['close'])
    if experiment_id==FAILED_BREAKOUT:
        barrier = max(hour['high'] for hour in hours[:3])
        breakout = hours[3]
        midpoint = (Decimal(str(breakout['high']))+Decimal(str(breakout['low'])))/2
        ok = breakout['close']>barrier and last['close']<barrier and close<midpoint
        reply.update(resistance=barrier,breakout_midpoint=float(midpoint),window_low=min(h['low'] for h in hours))
    elif experiment_id==RISING_CLOSE:
        first,second = (Decimal(str(hour['close'])) for hour in hours[:2])
        low,high = Decimal(str(last['low'])),Decimal(str(last['high']))
        ok = first<second<close and close>=first*Decimal('1.003') and high>low and close-low>=(high-low)*Decimal('.75')
    elif experiment_id==CONFIRMED_BREAKDOWN:
        context = breakdown if isinstance(breakdown,dict) else {}
        low,at,rebound = (context.get(key) for key in ('breakdown_low','breakdown_at','rebound_at'))
        if not all(_finite_number(value) for value in (low,at,rebound)) or low<=0 or not 0<at<=rebound-60<end-60:
            return dict(state='data_unknown',reason='pre_rebound_sample_required')
        ok = last['close']<low
        reply.update(breakdown_low=low,breakdown_at=at,rebound_at=rebound)
    else:
        ok = True  # Only the completed reference is checked. The reclaim/retest is a live sequence.
        reply.update(reference=last)
    return dict(reply,state='pending_live_checks' if ok else 'setup_absent')
