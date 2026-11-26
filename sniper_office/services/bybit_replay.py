"""Read-only paper replay of Video Lab rule vr_99c48e36feea."""

from math import isfinite

from sniper_office.backtest.metrics import metrics
from sniper_office.markets.books import pnl
from . import bybit_history as H


def rising_close_prefilter(previous, latest, previous_end, latest_end, now):
    """A descending/equal pair blocks a strictly rising three-close window."""
    values = (previous, latest, previous_end, latest_end, now)
    if (not all(type(v) in (int, float) and isfinite(v) for v in values)
            or min(previous, latest) <= 0 or latest_end % 3600 or latest_end - previous_end != 3600
            or not 0 <= now - latest_end < 3600):
        return dict(state='unknown', skip_quote_and_funding=False)
    return dict(state='known', skip_quote_and_funding=latest <= previous,
                covered_close_at=latest_end, next_close_at=latest_end + 3600)


def replay(db, start, end, *, fee_bps=5.5, spread_bps=4.0):
    """Poll the minute-close list at ten-second boundaries and fill next bucket."""
    if start % 60 or end % 60 or not 60 <= end - start <= 3 * H.DAY:
        raise ValueError('use UTC minute boundaries and a range of one minute to three days')
    if not all(type(v) in (int, float) and isfinite(v) and 0 <= v <= 100
               for v in (fee_bps, spread_bps)):
        raise ValueError('fee and spread must be between 0 and 100 bps')
    cov = H.coverage(db, start, end)
    candles = H.minute_closes(db, start - 14 * 60, end)
    warmup = sum(at in candles for at in range(start - 14 * 60, start, 60))
    cov['warmup_minutes'] = warmup
    if (cov['candles'] != cov['candle_expected'] or cov['poll_buckets'] != cov['poll_expected']
            or warmup != 14):
        return dict(state='unknown', reason='incomplete_bybit_coverage', coverage=cov)
    funding = dict(db.execute("SELECT at_ms,rate FROM funding WHERE venue='bybit' "
                              "AND symbol='BTCUSDT' AND at_ms>=? AND at_ms<?",
                              (start * 1000, end * 1000)))
    expected = range(((start + 28799) // 28800) * 28800, end, 28800)
    if any(at * 1000 not in funding for at in expected):
        return dict(state='unknown', reason='funding_settlement_missing', coverage=cov)
    if any(at % 10000 for at in funding):
        return dict(state='unknown', reason='funding_settlement_off_poll_grid', coverage=cov)

    starting_cash = 1000.0
    cash = starting_cash
    fee, half_spread = fee_bps / 10000, spread_bps / 20000
    position, pending = None, False
    bars = H.read_poll_rows(db, start, end)
    trades, curve = [], []
    last_close = None
    for row, snapshot in zip(bars, H.polls(bars, candles)):
        at, op, high, low, close = row[:5]
        if position:
            rate = funding.get(at * 1000, 0)
            position['funding_paid'] += rate * position['qty'] * last_close
        if pending:
            entry = op * (1 + half_spread)
            position = dict(entry_at=row[7], entry_price=entry, margin=100.0, qty=100 / entry,
                            entry_fee=100 * fee, funding_paid=0.0)
        pending = False
        if position:
            entry = position['entry_price']
            stop, target = entry * .98, entry * 1.04
            trigger, reason = exit_trigger(op, high, low, stop, target)
            if reason:
                px = trigger * (1 - half_spread)
                qty = position['qty']
                exit_fee = qty * px * fee
                realized = pnl('long', entry, px, qty) - exit_fee - position['entry_fee'] - position['funding_paid']
                cash += realized
                trades.append(dict(position, exit_at=row[7] if trigger == op else at + 10,
                                   exit_price=px, exit_fee=exit_fee, exit_reason=reason,
                                   slippage_cost=(entry * half_spread / (1 + half_spread)
                                                  + trigger * half_spread) * qty,
                                   realized=realized))
                position = None
        oldest = candles.get(snapshot['candle_start'] - 14 * 60)
        if position is None and oldest is not None:
            pending = oldest / snapshot['close'] - 1 >= .01
        equity = cash
        if position:
            qty, entry = position['qty'], position['entry_price']
            px = close * (1 - half_spread)
            equity += pnl('long', entry, px, qty) - qty * px * fee - position['entry_fee'] - position['funding_paid']
        curve.append(dict(at=at + 10, equity=equity, open=int(position is not None)))
        last_close = close

    return dict(state='known', rule_id='vr_99c48e36feea', venue=H.VENUE, symbol=H.SYMBOL,
                coverage=cov, stats=metrics(trades, curve, starting_cash),
                fees_bps_per_side=fee_bps, spread_bps_full=spread_bps, trades=trades[-12:],
                trades_returned=min(len(trades), 12), open_at_end=position is not None,
                timestamps='UTC epoch seconds. Poll at bucket end, trades strictly before poll; '
                           'entry at next bucket first trade; funding at exchange settlement using prior trade close.',
                limits='Reconstructed exchange-event polls, no client latency or historical order book. '
                       'Adverse exit first when both levels occur within a bucket.')


def exit_trigger(op, high, low, stop, target):
    if op <= stop:
        return op, 'stop_loss'
    if op >= target:
        return op, 'take_profit'
    if low <= stop:
        return stop, 'stop_loss'
    if high >= target:
        return target, 'take_profit'
    return None, None
