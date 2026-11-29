"""Wake sources of the desk plug-in: a new feed ticket, a closed paper order, a position alert. Each says why a seat should wake and names the facts in the prompt (host data, not instructions).

Once-only per seat is a row in the seat's own office db (desk_wakes), written when the wake is handed to the seat, so a restart never repeats one.
Config keys, per seat: ticket_wakes (true to get ticket wakes; false or absent: none), ticket_wake_min_s (default 300), alert_loss_pct (15), alert_gain_pct (50), alert_trail_arm_pct (20),
alert_mark_max_age_s (300), wake_lookback_s (closed orders and tickets older than this never wake; default 86400 for orders, feed_window_s for tickets)."""
from contextlib import closing
import json
import re
import sqlite3
import time

from . import paper as P
from ..ledger_voids import active_orders

NO_FEED_ROLES = ('researcher', 'narrative', 'copy_desk')   # copy_desk is woken by its own J7 signals (copydesk.py), not by feed tickets
SCHEMA = 'CREATE TABLE IF NOT EXISTS desk_wakes(actor_id TEXT NOT NULL,kind TEXT NOT NULL,key TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(actor_id,kind,key))'


def _done(seat, kind, key):
    return seat.office.execute('SELECT 1 FROM desk_wakes WHERE actor_id=? AND kind=? AND key=?', (seat.actor, kind, key)).fetchone() is not None


def _mark(seat, kind, key, now):
    seat.office.execute('INSERT OR IGNORE INTO desk_wakes VALUES(?,?,?,?)', (seat.actor, kind, key, now))


def _ledger(seat):
    """A read-only connection to the Office ledger, or None."""
    path = P.path_of(seat, 'ledger_db')
    try:
        return P.ro(path) if path else None
    except (OSError, sqlite3.Error):
        return None


def _book(seat):
    return seat.cfg.get('ledger_epoch') or seat.cfg.get('epoch')


SHEET_KEYS = ('state', 'reason', 'pool', 'market_fetched_at', 'liquidity_usd', 'holders', 'top10_pct', 'pool_share_pct', 'flow', 'crowd_heat')
ENUM = re.compile(r'[a-z0-9_:.\-]{1,64}\Z')
ADDRESS = re.compile(r'(0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})\Z')


def _numbers(value, depth=0):
    """What of a provider-fed sheet may enter a wake prompt: numbers, booleans, short lower-case enum strings and addresses. Links, names and any
    other free text are dropped; the seat reads them through its tools, where tool output is data."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value if ENUM.match(value) or ADDRESS.match(value) else None
    if isinstance(value, dict) and depth < 4:
        keys = SHEET_KEYS if depth == 0 else [k for k in value if isinstance(k, str) and ENUM.match(k)]
        out = {k: _numbers(value[k], depth + 1) for k in keys if k in value}
        return {k: v for k, v in out.items() if v is not None}
    return None


def _fresh(seat, network, mint, pool, now):
    """A live re-read of one coin (desk/watch.sheet, the numbers the rug rails use), as prompt text. A failure says so; it never blocks the wake."""
    from . import watch as W
    try:
        sheet = W.sheet(seat, network, mint, now, pool=pool)   # the ticket's exact pool
        return 'fresh sheet %s: %s' % (time.strftime('%H:%M:%SZ', time.gmtime(now)), json.dumps(_numbers(sheet), sort_keys=True)[:1500])
    except Exception as exc:      # a provider or store failure must not stop the seat from waking
        return 'fresh sheet unavailable: %s' % type(exc).__name__


def _passing(seat, now, max_age_s):
    """PASS tickets no older than max_age_s, newest first, not hidden by the seat's own feed filter."""
    cfg = seat.cfg
    rows, _, bad = P._stored_tickets(seat, now, 200)
    if bad or not rows:
        return []
    row = seat.office.execute('SELECT rules_json FROM desk_feed_filters WHERE epoch_id=? AND actor_id=? ORDER BY seq DESC LIMIT 1', (cfg.get('epoch'), seat.actor)).fetchone()
    rules = json.loads(row[0]) if row else []
    keep = [r for r in rows if (max_age_s is None or now - (P._stamp(r[3]) or 0) <= max_age_s) and not any(P.rule_hides(rule, P._checks(r[4])) for rule in rules)]
    return sorted(keep, key=lambda r: P._stamp(r[3]) or 0, reverse=True)


def _worth_a_look(row):
    """A scanner SKIP the trading seat should still see: its data was unverified, or the only kill in its original evidence is the mcap band."""
    verdict, reason = row[7], row[8] or ''
    if verdict != 'SKIP':     # PASS has its own wakes; WATCH wakes only when the early-watch collector promotes it
        return False
    if P.ticket_status(verdict, reason) == 'unverified':
        return True
    kills = {k for k, v in P._checks(row[4]).items() if isinstance(v, dict) and v.get('status') == 'kill'}
    return kills == {'mcap'}


def _skips(seat, now, window_s, n):
    if n <= 0:
        return []
    rows, _, bad = P._stored_tickets(seat, now, 400, all_verdicts=True)
    if bad or not rows:
        return []
    keep = [r for r in rows if len(r) > 8 and now - (P._stamp(r[3]) or 0) <= window_s and _worth_a_look(r)]
    return sorted(keep, key=lambda r: P._stamp(r[3]) or 0, reverse=True)[:n]


def _early_wake(seat, now):
    """Config early_watch_wakes: a PASS ticket the early-watch collector promoted (reason early_watch_confirmed) wakes the seat at once, ahead of
    normal tickets and with no rate limit, once per ticket, with a fresh sheet of its exact pair."""
    if seat.cfg.get('early_watch_wakes') is not True or seat.cfg.get('role') is None:
        return None
    rows, _, bad = P._stored_tickets(seat, now, 200, all_verdicts=True)
    if bad or not rows:
        return None
    hits = sorted([r for r in rows if len(r) > 8 and r[7] == 'PASS' and r[8] == 'early_watch_confirmed' and not _done(seat, 'ticket', r[0]) and not _done(seat, 'early', r[0])],
                  key=lambda r: P._stamp(r[3]) or 0, reverse=True)
    if not hits:
        return None
    r = hits[0]
    _mark(seat, 'early', r[0], now)      # its own kind: an early wake does not hold back the ticket rate limit
    return dict(type='early_watch', urgent=True, prompt='Early-watch confirmed ticket %s (mint %s, %d s old) passed after the early-watch recheck. Read it with sheet_read ticket_id=%s. %s' % (
        r[0], r[1], round(now - (P._stamp(r[3]) or now)), r[0], _fresh(seat, r[5], r[1], r[2], now)))


def _cycle_wake(seat, now):
    """Config cycle_wake_s: every that many seconds, the newest passing tickets (cycle_tickets, default 3, inside cycle_window_s, default 900) with a fresh sheet each.
    No passing ticket in the window: no wake."""
    cfg = seat.cfg
    every = cfg.get('cycle_wake_s')
    if not isinstance(every, (int, float)) or every <= 0 or cfg.get('role') is None:
        return None
    last = seat.office.execute("SELECT max(at) FROM desk_wakes WHERE actor_id=? AND kind='cycle'", (seat.actor,)).fetchone()[0]
    if last is not None and now - last < every:
        return None
    window = cfg.get('cycle_window_s', 900)
    rows = _passing(seat, now, window)[:max(1, int(cfg.get('cycle_tickets', 3)))]
    skips = _skips(seat, now, window, int(cfg.get('cycle_skips', 0) or 0))
    if not rows and not skips:
        return None
    _mark(seat, 'cycle', str(int(now)), now)
    lines = ['- ticket_id=%s mint %s, %d s old. %s' % (r[0], r[1], round(now - (P._stamp(r[3]) or now)), _fresh(seat, r[5] if len(r) > 5 else 'solana', r[1], r[2], now)) for r in rows]
    if skips:
        lines.append('Scanner skips worth a look (the only reason was the market-cap band or unverified data; the host rails still decide any order):')
        lines += ['- ticket_id=%s mint %s, %d s old, scanner %s. %s' % (r[0], r[1], round(now - (P._stamp(r[3]) or now)), r[8] if ENUM.match(r[8] or '') else 'reason withheld', _fresh(seat, r[5], r[1], r[2], now)) for r in skips]
    return dict(type='desk_cycle', urgent=False, prompt='Desk cycle: the %d newest passing tickets, each with a live re-read taken now (host data). Grade them in your loop; a refused or stale one is a pass with its reason.\n%s' % (len(rows), '\n'.join(lines)))


def _ticket_wake(seat, now):
    cfg = seat.cfg
    if cfg.get('ticket_wakes') is not True or cfg.get('role') in NO_FEED_ROLES or cfg.get('role') is None:
        return None
    gap = cfg.get('ticket_wake_min_s', 300)
    last = seat.office.execute("SELECT max(at) FROM desk_wakes WHERE actor_id=? AND kind='ticket'", (seat.actor,)).fetchone()[0]
    if last is not None and now - last < gap:
        return None
    fresh = [r for r in _passing(seat, now, cfg.get('ticket_wake_max_age_s')) if not _done(seat, 'ticket', r[0]) and not _done(seat, 'early', r[0])]
    if not fresh:
        return None
    for r in fresh:   # one wake covers every new ticket now visible: the rate limit would otherwise leave a backlog of wakes
        _mark(seat, 'ticket', r[0], now)
    more = len(fresh) - 1
    urgent = cfg.get('ticket_wake_urgent') is True
    sheet = (' ' + _fresh(seat, fresh[0][5] if len(fresh[0]) > 5 else 'solana', fresh[0][1], fresh[0][2], now)) if urgent or cfg.get('ticket_wake_sheet') else ''
    return dict(type='new_ticket', urgent=urgent, prompt='New feed ticket %s (mint %s, %d s old) passed the hard filter.%s Read it with sheet_read ticket_id=%s.%s' % (
        fresh[0][0], fresh[0][1], round(now - (P._stamp(fresh[0][3]) or now)), ' %d other new ticket(s) are in feed_list.' % more if more else '', fresh[0][0], sheet))


def _plan(seat, order_id):
    row = seat.office.execute("SELECT detail_json FROM desk_paper_requests WHERE kind='order' AND request_id=?", (order_id,)).fetchone()
    try:
        return json.loads(row[0]).get('plan') if row else None
    except ValueError:
        return None


def _price(proof):
    try:
        return json.loads(proof).get('price_usd')
    except (TypeError, ValueError, AttributeError):
        return None


def _close_wake(seat, now):
    if seat.cfg.get('role') == P.INVEST_ROLE or seat.cfg.get('role') not in P.ORDER_ROLES:
        return None
    with closing(_ledger(seat) or sqlite3.connect(':memory:')) as conn:
        try:
            active = active_orders(conn, alias='')
            rows = conn.execute(f"SELECT order_id,mint,state,exit_reason,entry_price_usd,exit_proof,spend_usd,closed_at,exit_usd FROM orders WHERE book_id=? AND state='closed' AND closed_at>=? AND {active} ORDER BY closed_at",
                                (_book(seat), now - seat.cfg.get('wake_lookback_s', 86400))).fetchall()
            for oid, mint, _, reason, entry, proof, spend, closed_at, gross in rows:
                if _done(seat, 'close', oid):
                    continue
                net = conn.execute('SELECT COALESCE(SUM(usd),0) FROM cashflows WHERE order_id=?', (oid,)).fetchone()[0]
                _mark(seat, 'close', oid, now)
                return dict(type='order_closed', urgent=False, prompt='Your paper order %s (mint %s) closed %d s ago. Exit reason: %s. Entry price USD %s, exit price USD %s (modelled, no landing proof). Net result USD %.2f on %.2f spent. Plan at entry: %s.' % (
                    oid, mint, round(now - closed_at), reason, entry, _price(proof), net, spend or 0., json.dumps(_plan(seat, oid), default=str)))
        except sqlite3.Error:
            return None
    return None


def _alert_wake(seat, now):
    if seat.cfg.get('role') == P.INVEST_ROLE or seat.cfg.get('role') not in P.ORDER_ROLES:
        return None
    cfg = seat.cfg
    loss, gain, arm, max_age = cfg.get('alert_loss_pct', 15.), cfg.get('alert_gain_pct', 50.), cfg.get('alert_trail_arm_pct', 20.), cfg.get('alert_mark_max_age_s', 300)
    with closing(_ledger(seat) or sqlite3.connect(':memory:')) as conn:
        try:
            for oid, mint, spend, peak, pol_json in conn.execute("SELECT order_id,mint,spend_usd,peak_value_usd,policy_json FROM orders WHERE book_id=? AND state='open'", (_book(seat),)).fetchall():
                mark = conn.execute('SELECT at,value_usd,price_usd FROM marks WHERE order_id=? AND value_usd IS NOT NULL ORDER BY at DESC,id DESC LIMIT 1', (oid,)).fetchone()
                if not mark or not spend or spend <= 0 or now - mark[0] > max_age:
                    continue
                pnl = (mark[1] / spend - 1.) * 100.
                try:
                    trail = json.loads(pol_json).get('trail_pct') or 0
                except (TypeError, ValueError, AttributeError):
                    trail = 0
                hits = [name for name, hit in (('loss', pnl <= -loss), ('gain', pnl >= gain), ('trail_armed', trail > 0 and (peak or 0) >= spend * (1 + arm / 100.))) if hit]
                for name in hits:
                    if _done(seat, 'alert', oid + ':' + name):
                        continue
                    _mark(seat, 'alert', oid + ':' + name, now)
                    return dict(type='position_alert', urgent=True, prompt='Position alert %s on your open paper order %s (mint %s): %.1f%% from entry on the newest modelled mark (%d s old, USD value %.2f on %.2f spent), peak value USD %s, trail %s%%. Close it with paper_exit if your plan says so.' % (
                        name, oid, mint, pnl, round(now - mark[0]), mark[1], spend, peak, trail))
        except sqlite3.Error:
            return None
    return None


def source(seat, urgent):
    """Seat.due hands over a wake source's answer only for its own urgency, so each call computes (and marks) only what the caller will take."""
    seat.office.executescript(SCHEMA + ';' + P.SCHEMA)
    now = P._now(seat)
    if now is None:
        return None   # no trusted clock: no wake rather than a wrong age
    hurry = seat.cfg.get('ticket_wake_urgent') is True     # a seat that trades fresh coins takes new tickets ahead of everything but alerts
    if urgent:
        return _alert_wake(seat, now) or _early_wake(seat, now) or (_ticket_wake(seat, now) if hurry else None)
    return _close_wake(seat, now) or (None if hurry else _ticket_wake(seat, now)) or _cycle_wake(seat, now)


def register(host):
    host.add_wake_source(source)
