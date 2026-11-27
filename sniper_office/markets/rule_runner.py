"""Evaluate a fixed, paper-only catalog on retained observations. No network or venue orders."""

from collections import Counter, defaultdict
from contextlib import closing, nullcontext
import json
from dataclasses import asdict
import math
from pathlib import Path
import sqlite3

from . import books as B, common as C, rule_signals as S, stocks

DEFAULTS = dict(enabled=False, symbols=['SPY', 'QQQ'], coins=['BTC', 'ETH', 'SOL'],
                margin_usd=20, interval_s=30)
HISTORY = 8 * 86400
NATIVE_FRAMES = {300: '5m', 900: '15m', 3600: '1h', 14400: '4h'}
WARMUP_BARS = max(S.NEEDED.values())
SIGNAL_SQL = """
CREATE TABLE IF NOT EXISTS bk_rule_signals(
  book_id TEXT NOT NULL,strategy_id TEXT NOT NULL,bar_end REAL NOT NULL,
  PRIMARY KEY(book_id,strategy_id,bar_end));
CREATE TABLE IF NOT EXISTS bk_rule_state(
  strategy_id TEXT PRIMARY KEY,at REAL NOT NULL,outcome_json TEXT NOT NULL);
"""


def sample_bars(samples, seconds, now, session=None):
    """Bucket past samples with a later observation and at least three distinct sample times."""
    buckets = defaultdict(dict)
    anchor = session or 0
    newest = None
    for at, price in samples:
        if at <= now and price and price > 0:
            start = anchor + (at - anchor) // seconds * seconds
            buckets[start][at] = price
            newest = at if newest is None else max(at, newest)
    return [S.Bar(start, start + seconds, p[0], max(p), min(p), p[-1], len(p), session)
            for start, points in sorted(buckets.items()) if start + seconds <= newest and len(points) >= 3 and start + seconds - max(points) <= 180
            for p in [[price for _, price in sorted(points.items())]]]


def stock_bars(feed, symbol, seconds, now):
    """Aggregate complete provider minute bars, falling back to sampled quote bars per interval."""
    rows = feed.execute("""SELECT * FROM mk_stock_minutes WHERE symbol=? AND started_at>=? AND fetched_at<=?
                           ORDER BY started_at""", (symbol, now - HISTORY, now))
    buckets = defaultdict(list)
    for row in rows:
        start = row['regular_start'] + (row['started_at'] - row['regular_start']) // seconds * seconds
        buckets[start].append(row)
    bars = {}
    for start, group in buckets.items():
        if (len(group) == seconds // 60 and group[0]['started_at'] == start
                and group[-1]['started_at'] + 60 == start + seconds and start + seconds <= now):
            bars[start] = S.Bar(start, start + seconds, group[0]['open'], max(r['high'] for r in group),
                                min(r['low'] for r in group), group[-1]['close'], len(group),
                                group[0]['regular_start'], sum(r['volume'] for r in group),
                                sum((r['high'] + r['low'] + r['close']) / 3 * r['volume'] for r in group))
    sessions = defaultdict(list)
    rows = feed.execute("""SELECT quote_ts, price, regular_start, regular_end FROM mk_stock_quotes
                           WHERE symbol=? AND fetched_at>=? AND fetched_at<=? ORDER BY fetched_at,id""",
                        (symbol, now - HISTORY, now))
    for at, price, start, end in rows:
        if at and start and end and start <= at < end:
            sessions[start].append((at, price))
    for start, points in sessions.items():
        for bar in sample_bars(points, seconds, now, start):
            bars.setdefault(bar.start, bar)
    return sorted(bars.values(), key=lambda b: b.start)


def perp_bars(feed, coin, seconds, now):
    rows = feed.execute("""SELECT fetched_at, COALESCE(NULLIF(mid,0),mark) FROM mk_perp_ticks
                           WHERE venue='hyperliquid' AND coin=? AND fetched_at BETWEEN ? AND ?
                           ORDER BY fetched_at,id""", (coin, now - HISTORY, now))
    return sample_bars(rows, seconds, now)


def contiguous(bars):
    """Keep the newest covered run. An overnight stock session boundary is allowed."""
    for i in range(len(bars)-1, 0, -1):
        a, b = bars[i-1:i+1]
        if a.end != b.start and (a.session == b.session or b.start != b.session):
            return bars[i:]
    return bars


def _native_frame(history, coin, seconds, start, seam):
    rows = history.execute("""SELECT start, end, open, high, low, close, volume FROM bars
                              WHERE venue='hyperliquid' AND symbol=? AND timeframe=?
                                AND source='hyperliquid:candleSnapshot'
                                AND start>=? AND end<=? AND end=start+?""",
                           (coin, NATIVE_FRAMES[seconds], start, seam, seconds))
    return {at: S.Bar(at, end, op, hi, lo, close, 1, volume=volume)
            for at, end, op, hi, lo, close, volume in rows
            if all(isinstance(value, (int, float)) and math.isfinite(value)
                   for value in (op, hi, lo, close, volume))
            and 0 < lo <= min(op, close) <= max(op, close) <= hi and volume >= 0}


def native_perp_prefix(history, coin, seconds, seam, count):
    """Return only the closed native run reaching the first current Office bar."""
    if history is None or seconds not in NATIVE_FRAMES or count <= 0:
        return []
    seam = int(seam)
    floor = seam - seconds * count
    try:
        native = _native_frame(history, coin, seconds, floor, seam)
        five = _native_frame(history, coin, 300, floor, seam) if seconds == 900 else {}
    except sqlite3.Error:
        return []
    prefix = []
    for start in range(seam - seconds, floor - 1, -seconds):
        bar = native.get(start)
        if bar is None:
            parts = [five.get(start + offset) for offset in (0, 300, 600)]
            if seconds != 900 or not all(parts):
                break
            bar = S.Bar(start, start + seconds, parts[0].open, max(b.high for b in parts),
                        min(b.low for b in parts), parts[-1].close, len(parts),
                        volume=sum(b.volume for b in parts))
        prefix.append(bar)
    return prefix[::-1]


def _history_reader(cfg):
    path = cfg.get('history_db') or Path(cfg['markets_db']).with_name('history.db')
    try:
        return closing(C.ro(path))
    except (OSError, sqlite3.Error):
        return nullcontext()


def signal_features(feed, family, lane, instrument, bars, seconds):
    current, previous = bars[-2:][::-1]
    session = [bar for bar in bars if bar.session == current.session] if lane == 'stocks' else []
    extra = {}
    if family == 'opening_range':
        edge = current.session + 1800
        opening = [bar for bar in session if bar.end <= edge]
        if len(opening) != 1800 // seconds or opening[0].start != current.session or current.start < edge or current.end > edge + 3600:
            return None
        extra.update(upper=max(b.high for b in opening), lower=min(b.low for b in opening))
    if family == 'donchian':
        extra.update(upper=max(b.high for b in bars[-21:-1]), lower=min(b.low for b in bars[-21:-1]))
    if family in ('vwap', 'rsi') and lane == 'stocks':
        if not session or session[0].start != current.session:
            return None
        ref, prior = S.vwap(session), S.vwap(session[:-1])
        if ref is None or prior is None:
            return None
        extra.update(reference=ref, prior_reference=prior)
    if family == 'ema':
        closes = [b.close for b in bars]
        fast, slow = S.ema(closes, 9), S.ema(closes, 21)
        extra.update(reference=fast, prior_reference=S.ema(closes[:-1], 9), trend=fast-slow)
    if family == 'rsi':
        a, b, c = [bar.close for bar in bars[-4:-1]]
        gain = max(b-a, 0) + max(c-b, 0)
        loss = max(a-b, 0) + max(b-c, 0)
        extra['rsi2'] = 100 * gain / (gain + loss) if gain + loss else 50
        if lane == 'perps':
            extra['reference'] = S.ema([b.close for b in bars], 21)
    if family == 'funding':
        funding = feed.execute("""SELECT funding,funding_h FROM mk_perp_ticks WHERE venue='hyperliquid' AND coin=?
                                AND fetched_at>=? AND fetched_at<=? ORDER BY fetched_at DESC,id DESC LIMIT 1""",
                               (instrument, current.end - 120, current.end)).fetchone()
        if not funding or funding['funding'] is None or not funding['funding_h'] or funding['funding_h'] <= 0:
            return None
        extra['funding_apr'] = funding['funding'] / funding['funding_h'] * 24 * 365
    if family in ('gap_go', 'gap_fill'):
        if not session or session[0].start != current.session or current.end > current.session + 1800:
            return None
        first = feed.execute("""SELECT price, prev_close FROM mk_stock_quotes WHERE symbol=? AND regular_start=?
                             AND quote_ts>=regular_start AND quote_ts<regular_start+120
                             AND fetched_at<=? AND prev_close>0 ORDER BY quote_ts,fetched_at LIMIT 1""",
                             (instrument, current.session, current.end)).fetchone()
        if not first:
            return None
        opening = session[0].open if session[0].volume is not None else first['price']
        extra.update(opening=opening, prior_close=first['prev_close'])
    return S.Features(current.close, previous.close, **extra)


def seed(led, now):
    for lane, book_id in S.BOOKS.items():
        B.book(led, book_id, lane, role=S.OWNER, now=now, start_cash=1000)
    led.executemany("""INSERT OR IGNORE INTO bk_strategies
        (strategy_id,lane,owner_role,hypothesis,entry_rule,exit_rule,kill_criterion,status,created_at,min_n,kill_mean_lt)
        VALUES(?,?,?,?,?,?,?,'testing',?,20,0)""",
        [(sid, lane, S.OWNER, f'{thesis}: {side} ({seconds // 60}m)', thesis, S.EXIT, S.KILL, now)
         for sid, (_, lane, seconds, side, _, thesis) in S.CATALOG.items()])

    led.executemany("""UPDATE bk_strategies SET kill_criterion=?
                       WHERE strategy_id=? AND owner_role=? AND kill_criterion IS NOT ?""",
                    [(S.KILL, sid, S.OWNER, S.KILL) for sid in S.CATALOG])


def order_quote(feed, lane, instrument, now, pol):
    full = f'hyperliquid:{instrument}' if lane == 'perps' else instrument
    q = B.quote(feed, lane, full, now, pol)
    if (not q or not math.isfinite(q['price']) or q['price'] <= 0 or not 0 < q['at'] <= now
            or (lane == 'stocks' and (not B.session_open(q, now) or q['fetched_at'] > now))):
        return None
    return q


def plan(family, lane, side, bars, features, q, pol):
    risk = 100 * S.atr(bars) / q['price']
    reward = 2 * risk
    if family in ('rsi', 'gap_fill'):
        target = features.reference if family == 'rsi' else features.prior_close
        reward = min(reward, (1 if side == 'long' else -1) * (target / q['price'] - 1) * 100)
    low, high = pol['perp_sl_pct' if lane == 'perps' else 'stock_sl_pct']
    min_tp, max_tp = pol['perp_tp_pct' if lane == 'perps' else 'stock_tp_pct']
    costs = 2 * (pol['stock_cost_bps'] if lane == 'stocks' else pol['perp_slip_bps'] + pol['perp_fee_bps']) / 100
    if lane == 'perps' and q['funding'] is not None and q['funding_h'] > 0:
        adverse = q['funding'] * (1 if side == 'long' else -1)
        costs += 100 * max(0, adverse) / q['funding_h'] * (pol['perp_max_hold_s'] / 3600)
    if low <= risk <= high and min_tp <= reward <= max_tp and reward > 3 * costs:
        return risk, reward, costs
    return None


def book_block(led, book_id, lane, margin, leverage, stop, quote, pol):
    """Suppress routine refusals, with final enforcement inside books.place."""
    book = led.execute("""SELECT b.*, (SELECT COUNT(*) FROM bk_positions p
                          WHERE p.book_id=b.book_id AND p.status='open') AS open_count
                          FROM bk_books b WHERE b.book_id=?""", (book_id,)).fetchone()
    if book['halted']:
        return 'book_halted'
    pol = B.entry_policy(book, pol)
    if lane == 'perps':
        applied = B.perp_entry_leverage(quote, leverage, stop, pol)
        margin += B.perp_entry_fee(margin, applied, pol)
    if book['open_count'] >= pol['max_open'] or margin > book['cash'] + 1e-9:
        return 'book_full'
    return None


def signal_bar_current(lane, bar_end, now, seconds, pol):
    """Perps signals last until the next bar close. Stock entry windows stay short."""
    age = now - bar_end
    return (0 <= age < seconds if lane == 'perps'
            else 0 <= age <= min(seconds, pol['stock_quote_max_age_s']))


def evaluate(feed, led, cfg, now, *, history=None):
    pol = B.policy(cfg)
    with C.txn(led):
        seed(led, now)
    cache, quotes, status = {}, {}, {}
    fills = 0
    for sid, (family, lane, seconds, side, stock_leverage, thesis) in S.CATALOG.items():
        book_id = S.BOOKS[lane]
        leverage = pol['perp_max_leverage'] if lane == 'perps' else stock_leverage
        outcome = Counter()
        if led.execute('SELECT status FROM bk_strategies WHERE strategy_id=?', (sid,)).fetchone()[0] not in ('testing', 'kept'):
            status[sid] = {'inactive': 1}
            continue
        if led.execute("SELECT 1 FROM bk_positions WHERE book_id=? AND strategy_id=? AND status='open'", (book_id, sid)).fetchone():
            status[sid] = {'position_open': 1}
            continue
        for instrument in dict.fromkeys(cfg['symbols' if lane == 'stocks' else 'coins']):
            key = lane, instrument
            if key not in quotes:
                quotes[key] = order_quote(feed, lane, instrument, now, pol)
            cache_key = (*key, seconds)
            q = quotes[key]
            if q is None:
                outcome['closed_session_or_quote_unavailable'] += 1
                continue
            if led.execute("SELECT 1 FROM bk_positions WHERE book_id=? AND instrument LIKE ? AND side!=? AND status='open'",
                           (book_id, f'%:{instrument}', side)).fetchone():
                outcome['opposite_side_open'] += 1
                continue
            if cache_key not in cache:
                make = stock_bars if lane == 'stocks' else perp_bars
                bars = contiguous(make(feed, instrument, seconds, now))
                if lane == 'perps' and 0 < len(bars) < WARMUP_BARS:
                    bars = native_perp_prefix(history, instrument, seconds, bars[0].start,
                                              WARMUP_BARS - len(bars)) + bars
                cache[cache_key] = bars
            bars = cache[cache_key]
            if len(bars) < S.NEEDED[family]:
                outcome[f'warming: {len(bars)}/{S.NEEDED[family]} bars'] += 1
                if lane == 'perps' and bars:
                    outcome[f'native_history_incomplete: {instrument}'] += 1
                continue
            bar = bars[-1]
            if (lane == 'stocks' and bar.session != q['start']
                    or not signal_bar_current(lane, bar.end, now, seconds, pol)
                    or q['at'] < bar.end):
                outcome['closed_bar_stale_or_session_mismatch'] += 1
                continue
            if led.execute('SELECT 1 FROM bk_rule_signals WHERE book_id=? AND strategy_id=? AND bar_end=?',
                           (book_id, sid, bar.end)).fetchone():
                outcome['bar_already_filled'] += 1
                continue
            features = signal_features(feed, family, lane, instrument, bars, seconds)
            if features is None:
                outcome['required_volume_or_session_or_funding_unavailable'] += 1
                continue
            if not S.fires(family, side, features):
                outcome['no_trigger'] += 1
                continue
            rails = plan(family, lane, side, bars, features, q, pol)
            if rails is None:
                outcome['atr_rails_or_target_cost_floor'] += 1
                continue
            sl, tp, costs = rails
            blocked = book_block(led, book_id, lane, cfg['margin_usd'], leverage, sl, q, pol)
            if blocked:
                outcome[blocked] += 1
                if blocked == 'book_halted':
                    break
                continue
            args = dict(strategy=sid, side=side, margin_usd=cfg['margin_usd'], leverage=leverage, sl_pct=sl, tp_pct=tp,
                        thesis=f'{thesis}. Estimated round-trip cost {costs:.4g}% of notional.',
                        disproof='The price reaches the ATR stop or the host time stop.', exit_plan=S.EXIT,
                        **{'symbol' if lane == 'stocks' else 'coin': instrument})
            proof = dict(bar_end=bar.end, signal_age_s=now-bar.end, timeframe_s=seconds, samples=bar.n,
                         bar_source='provider_minute_ohlcv' if bar.volume is not None else 'sampled_quotes',
                         sampled_atr_bars=sum(b.volume is None for b in bars[-15:]), atr=S.atr(bars), cost_pct=costs, features=asdict(features))
            if lane == 'perps':
                proof['native_warmup_bars'] = sum(b.volume is not None for b in bars)
            result = B.place(led, feed, book_id, lane, args, now, pol, role=S.OWNER, rule_signal=proof)
            outcome[result.get('reason', result['state'])] += 1
            if result['state'] == 'filled':
                fills += 1
                break
        status[sid] = dict(outcome)
    return dict(fills=fills, strategies=status)


def tick(cfg, now):
    cfg = {**DEFAULTS, **cfg}
    if cfg['enabled'] is not True:
        return json.dumps({'state': 'disabled'})
    if cfg['margin_usd'] != 20:
        raise ValueError('rules_margin_must_be_20')
    with (closing(C.connect(cfg['markets_db'], C.FEED_SCHEMA)) as feed,
          closing(C.connect(cfg['ledger_db'], C.LEDGER_SCHEMA)) as led,
          _history_reader(cfg) as history):
        feed.execute(stocks.MINUTES_SQL)
        led.executescript(SIGNAL_SQL)
        feed.execute('BEGIN')  # pin the same quote snapshot for signals and the paper fill
        try:
            result = evaluate(feed, led, cfg, now, history=history)
        finally:
            feed.execute('ROLLBACK')
        with C.txn(led):   # the newest outcome per rule, for the floor's rule board
            led.executemany('INSERT OR REPLACE INTO bk_rule_state VALUES(?,?,?)', [(sid, now, json.dumps(o, sort_keys=True)) for sid, o in result['strategies'].items()])
        totals = Counter()
        for states in result['strategies'].values():
            totals.update(states)
        C.status(feed, 'rules', True, json.dumps(dict(fills=result['fills'], counts=totals)), now)
        return json.dumps(result, sort_keys=True)


def main(argv=None):
    return C.main_loop('markets-rules', tick, argv, DEFAULTS['interval_s'])


if __name__ == '__main__':
    raise SystemExit(main())
