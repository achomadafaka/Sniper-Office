"""The floor's live board, read-only: market strip (perp marks and 1 h change), the US stock session, and the rule runner's 30-rule board.
No network. A value that is not stored is None; the page says unknown."""
import json
import re
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from . import rule_signals as S

COINS = ('BTC', 'ETH', 'SOL', 'HYPE')
ET = ZoneInfo('America/New_York')
# ponytail: NYSE calendar pinned for 2026-2027 (full closures and 13:00 ET early closes); past it the session reads unknown. Extend each December.
HOLIDAYS = {date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
            date(2026, 11, 26), date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
            date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24)}
EARLY = {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}
CAL_END = date(2027, 12, 31)
OPEN, CLOSE, EARLY_CLOSE = dtime(9, 30), dtime(16, 0), dtime(13, 0)
WARM = re.compile(r'warming: (\d+)/(\d+) bars')


def market_strip(feed, now, coins=COINS):
    """{coin: {price, change_1h_pct, at, age_s}} from the newest stored mark and the newest one at least an hour older."""
    out = {}
    for coin in coins:
        last = feed.execute('SELECT COALESCE(mark,mid),fetched_at FROM mk_perp_ticks WHERE coin=? AND fetched_at<=? ORDER BY fetched_at DESC LIMIT 1', (coin, now)).fetchone()
        ago = feed.execute('SELECT COALESCE(mark,mid) FROM mk_perp_ticks WHERE coin=? AND fetched_at<=? ORDER BY fetched_at DESC LIMIT 1', (coin, now - 3600)).fetchone() if last else None
        price = last[0] if last and last[0] else None
        out[coin] = dict(price=price, change_1h_pct=round(100 * (price / ago[0] - 1), 2) if price and ago and ago[0] else None,
                         at=last[1] if last else None, age_s=round(now - last[1]) if last else None)
    return out


def _trading_day(d):
    return d.weekday() < 5 and d not in HOLIDAYS


def _session(d):
    return datetime.combine(d, OPEN, ET).timestamp(), datetime.combine(d, EARLY_CLOSE if d in EARLY else CLOSE, ET).timestamp()


def stock_session(now):
    """{state: open|closed|unknown, reason, next_open, next_close, early_close} for the regular NYSE session; early_close is about the session in next_close."""
    today = datetime.fromtimestamp(now, ET).date()
    if today > CAL_END:
        return dict(state='unknown', reason='calendar_not_pinned', next_open=None, next_close=None, early_close=None)
    if _trading_day(today):
        start, end = _session(today)
        if start <= now < end:
            return dict(state='open', reason=None, next_open=None, next_close=end, early_close=today in EARLY)
    d = today if _trading_day(today) and now < _session(today)[0] else today + timedelta(days=1)
    while not _trading_day(d):
        d += timedelta(days=1)
        if d > CAL_END:
            return dict(state='closed', reason='calendar_not_pinned', next_open=None, next_close=None, early_close=None)
    start, end = _session(d)
    reason = 'holiday' if today in HOLIDAYS else 'weekend' if today.weekday() >= 5 else 'outside_hours'
    return dict(state='closed', reason=reason, next_open=start, next_close=end, early_close=d in EARLY)


def _status(outcome):
    """The runner's per-tick outcome counter as one board status."""
    if not outcome:
        return 'unknown', None
    keys = list(outcome)
    for k in keys:
        if (m := WARM.match(k)):
            return 'warming', dict(n=int(m.group(1)), needed=int(m.group(2)))
    for k, status in (('filled', 'fired'), ('position_open', 'open'), ('bar_already_filled', 'fired'), ('no_trigger', 'no_trigger'), ('inactive', 'inactive')):
        if k in outcome:
            return status, None
    return 'blocked', None


def rule_board(led, now):
    """One row per catalog rule: what it is, the runner's newest status (as_of), its open position with mark and unrealized USD, and its last close."""
    state = {}
    if led.execute("SELECT 1 FROM sqlite_master WHERE name='bk_rule_state'").fetchone():
        state = {sid: (at, json.loads(o)) for sid, at, o in led.execute('SELECT strategy_id,at,outcome_json FROM bk_rule_state')}
    rows = []
    for sid, (family, lane, tf, side, leverage, thesis) in S.CATALOG.items():
        at, outcome = state.get(sid, (None, None))
        status, warm = _status(outcome)
        pos = led.execute("SELECT instrument,side,entry_price,mark,mark_at,qty FROM bk_positions WHERE strategy_id=? AND status='open' ORDER BY entry_at DESC LIMIT 1", (sid,)).fetchone()
        last = led.execute("SELECT exit_at,realized,exit_reason FROM bk_positions WHERE strategy_id=? AND status='closed' ORDER BY exit_at DESC LIMIT 1", (sid,)).fetchone()
        position = None
        if pos:
            status = 'open'
            sign = 1 if pos[1] == 'long' else -1
            position = dict(instrument=pos[0], side=pos[1], entry=pos[2], mark=pos[3], mark_at=pos[4],
                            unrealized_usd=round(sign * (pos[3] - pos[2]) * pos[5], 2) if pos[3] is not None else None)   # before exit fees and funding
        elif status == 'open':          # the runner saw a position that has since closed
            status = 'closed' if last else 'unknown'
        rows.append(dict(strategy_id=sid, family=family, lane=lane, tf_s=tf, side=side, thesis=thesis, status=status, warm=warm,
                         outcome=outcome, as_of=at, position=position,
                         last_close=dict(at=last[0], pnl_usd=last[1], reason=last[2]) if last else None))
    return rows


def _quote(feed, lane, instrument, at, source):
    """The stored quote the engine used: same instrument, source and fetch time. Retention may have pruned it: unknown, never a nearby substitute."""
    if feed is None:
        return dict(state='unknown', reason='feed_not_read')
    if not isinstance(at, (int, float)) or not isinstance(instrument, str):
        return dict(state='unknown', reason='quote_time_unknown')
    if lane == 'perps':
        venue, _, coin = instrument.partition(':')
        row = feed.execute('SELECT id,mark,mid,fetched_at,source FROM mk_perp_ticks WHERE venue=? AND coin=? AND fetched_at=? AND (? IS NULL OR source=?) LIMIT 1', (venue, coin, at, source, source)).fetchone()
        return dict(state='known', tick_id=row[0], mark=row[1], mid=row[2], at=row[3], source=row[4]) if row else dict(state='unknown', reason='quote_pruned')
    if lane == 'stocks':
        row = feed.execute('SELECT id,price,fetched_at,source FROM mk_stock_quotes WHERE symbol=? AND fetched_at=? AND (? IS NULL OR source=?) LIMIT 1', (instrument, at, source, source)).fetchone()
        return dict(state='known', tick_id=row[0], price=row[1], at=row[2], source=row[3]) if row else dict(state='unknown', reason='quote_pruned')
    return dict(state='unknown', reason='lane_has_no_quote_table')


def receipt(led, pos_id, feed=None):
    """One position's receipt: what fired it (the rule signal proof), its rails, and how it closed, from bk_positions and its close event."""
    pid = str(pos_id or '')
    pid = pid if pid.startswith('pos_') else 'pos_' + pid
    if not re.fullmatch(r'pos_[A-Za-z0-9]{1,64}', pid):
        return dict(state='unknown', reason='pos_id_invalid')
    row = led.execute('SELECT pos_id,book_id,lane,instrument,side,strategy_id,status,entry_at,entry_price,leverage,margin,sl_price,tp_price,exit_at,exit_price,exit_reason,realized,exit_fee,'
                      'funding_paid,meta_json,proof_json,entry_fee FROM bk_positions WHERE pos_id=?', (pid,)).fetchone()
    if row is None:
        return dict(state='unknown', reason='position_not_found')
    (pid, book, lane, inst, side, sid, status, eat, eprice, lev, margin, sl, tp, xat, xprice, xreason, realized, xfee, funding, meta, proof, efee) = row
    load = lambda raw: (json.loads(raw) if raw else {}) if isinstance(raw, str) else {}
    meta, proof = load(meta), load(proof)
    close = led.execute("SELECT detail_json FROM bk_events WHERE pos_id=? AND kind='close' ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
    cproof = (load(close[0]).get('proof') or {}) if close else {}
    return dict(state='known', pos_id=pid, book_id=book, lane=lane, instrument=inst, side=side, strategy_id=sid, status=status,
                entry=dict(at=eat, price=eprice, fee_usd=efee, quote_at=proof.get('quote_at'), source=proof.get('source'), quote=_quote(feed, lane, inst, proof.get('quote_at'), proof.get('source')), rule_signal=proof.get('rule_signal')),
                rails=dict(sl_price=sl, tp_price=tp, max_hold_s=meta.get('max_hold_s'), leverage=lev, margin_usd=margin),
                close=dict(at=xat, price=xprice, reason=xreason, realized_usd=realized, fee_usd=xfee, funding_usd=funding, quote_at=cproof.get('quote_at'), source=cproof.get('source'),
                           trigger_quote=_quote(feed, lane, inst, cproof.get('quote_at'), cproof.get('source'))) if status == 'closed' else None)


def board(feed, led, now):
    return dict(as_of=now, market_strip=market_strip(feed, now), stock_session=stock_session(now), rules=rule_board(led, now))
