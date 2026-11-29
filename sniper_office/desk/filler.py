"""Paper fill engine for the desk plug-in. A host process, never a seat: it reads desk_paper_requests from the office db, fills them in the Office's own ledger, marks open positions,
applies sl / tp / trail / catastrophe / max-hold rails and executes exits.

    python3 -m sniper_office.desk.filler --config filler.json

Paper only: no key, no signing, no chain write, no import from the source project. The one network read is a public price lookup (api.dexscreener.com, https, no redirects, no key).
That price is a PROVIDER CLAIM, not a proven fill: it carries no timestamp of its own, so every fill, mark and exit records the price, the source, the host and our fetch time.
Unknown price (or liquidity, or clock) => no fill and no mark value; the reason is written down. A price is never invented, defaulted or carried over from an earlier fetch.
Past max hold, a position without a priced mark for its unpriced_writeoff_s window may close as a zero-proceeds write-off.

At-most-once: an order's id IS its request id (primary key), and a request's final outcome (filled, refused or accepted) is written in the same ledger transaction as the rows it causes,
so a restart re-reads the requests and skips every one that already has an order or an outcome. The supervisor's apply_action receipts are turn/lease based and do not fit a poller;
the same idea (one durable key, one transaction) is used directly."""
import argparse
from contextlib import closing, nullcontext
import fcntl
import json
import logging
import math
from pathlib import Path
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import clock as K
from ..markets.common import _NoRedirect
from . import chains as CH, cluster_watch as CW, omo as OMO, omo_clip as OC, rugrails as RR, seals as SL, ticks as TK
from .feed import finite, reserve_checked_price
from ..ledger_voids import active_orders
from .ledger_voids import ensure_schema

log = logging.getLogger('desk.filler')
HOST = 'api.dexscreener.com'
SOURCE = 'dexscreener:provider_claim'
# Used only when book_policy does not carry the key; every fill records the values it used and where they came from.
DEFAULTS = dict(fill_model_version='desk-paper-v1', slippage_bps=50., fee_bps=100., max_impact_bps=1000., mark_max_age_s=120., entry_timeout_s=60., max_hold_s=3600.,
                unpriced_writeoff_s=1800., catastrophe_pct=60., sl_pct=30., tp_pct=100., trail_pct=20., liq_pull_pct=0.)
MAX_SLIP_BPS = 9500.
_INVEST_BOOK = 'omo-invest'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS orders(order_id TEXT PRIMARY KEY, book_id TEXT NOT NULL, epoch_id TEXT NOT NULL, network_id TEXT, mint TEXT NOT NULL, pool TEXT, state TEXT NOT NULL,
  reason TEXT, requested_at REAL NOT NULL, filled_at REAL, closed_at REAL, spend_usd REAL, exit_usd REAL, costs_usd REAL NOT NULL DEFAULT 0, exit_reason TEXT, exit_fill_kind TEXT,
  exit_requested_at REAL, qty REAL, entry_price_usd REAL, peak_value_usd REAL, policy_json TEXT, fill_proof TEXT, exit_proof TEXT,
  voided_at REAL, void_reason TEXT, voided_by TEXT);
CREATE TABLE IF NOT EXISTS marks(id INTEGER PRIMARY KEY, order_id TEXT NOT NULL, at REAL NOT NULL, lamports TEXT, price_usd REAL, value_usd REAL, source TEXT, reason TEXT);
CREATE INDEX IF NOT EXISTS marks_order_at ON marks(order_id, at);
CREATE TABLE IF NOT EXISTS cashflows(id INTEGER PRIMARY KEY, order_id TEXT NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL, usd REAL NOT NULL, UNIQUE(order_id, kind));
CREATE TABLE IF NOT EXISTS capital_flows(id INTEGER PRIMARY KEY, book_id TEXT NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, usd REAL NOT NULL, note TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS capital_initial ON capital_flows(book_id) WHERE kind='initial';
CREATE TABLE IF NOT EXISTS request_outcomes(request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS fill_attempts(id INTEGER PRIMARY KEY, request_id TEXT NOT NULL, at REAL NOT NULL, outcome TEXT NOT NULL, reason TEXT);
CREATE INDEX IF NOT EXISTS fill_attempts_request ON fill_attempts(request_id, id);
'''


def open_ledger(path):
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.executescript(SCHEMA)
    ensure_schema(conn)
    return conn


# ---- price source -------------------------------------------------------------------------------------------------------------------------------------------------------

_OPENER = urllib.request.build_opener(_NoRedirect)


def http_fetch(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'sniper-office-desk/1'})
    try:
        with _OPENER.open(req, timeout=5) as r:
            return r.status, json.loads(r.read(2_000_000))
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (OSError, ValueError):
        return None, None


class Prices:
    """USD price and liquidity for a mint from the public pair lookup. Every answer is typed: state known with the numbers, or state unknown with a reason. A 429 pauses all lookups 60 s."""
    def __init__(self, clock, fetch=http_fetch):
        self.clock, self.fetch, self.stop_until = clock, fetch, 0.

    def read(self, mint, pool, chain='solana'):
        now = self.clock()
        if now < self.stop_until:
            return dict(state='unknown', reason='provider_rate_limited')
        if not (CH.valid_address(mint) and (pool is None or CH.valid_address(pool)) and CH.valid_chain(chain)):   # any scanner network's address form, Move coin types included
            return dict(state='unknown', reason='bad_address')
        q = lambda v: urllib.parse.quote(v, safe='')
        url = 'https://%s/latest/dex/pairs/%s/%s' % (HOST, chain, q(pool)) if pool else 'https://%s/latest/dex/tokens/%s' % (HOST, q(mint))
        status, doc = self.fetch(url)
        at = self.clock()
        if status == 429:
            self.stop_until = at + 60.
            return dict(state='unknown', reason='provider_rate_limited')
        if status != 200 or not isinstance(doc, dict):
            return dict(state='unknown', reason='provider_unavailable')
        pairs = doc.get('pairs') or ([doc['pair']] if isinstance(doc.get('pair'), dict) else [])
        pairs = [p for p in pairs if isinstance(p, dict) and p.get('chainId') == chain and CH.same_address((p.get('baseToken') or {}).get('address'), mint) and (not pool or CH.same_address(p.get('pairAddress'), pool))]
        liq = lambda p: float((p.get('liquidity') or {}).get('usd') or 0) if finite((p.get('liquidity') or {}).get('usd')) else 0.
        pair = max(pairs, key=liq, default=None)
        if pair is None:
            return dict(state='unknown', reason='no_matching_pair')
        price, basis, claimed = reserve_checked_price(pair)
        if claimed is None:
            return dict(state='unknown', reason='price_missing')
        if not (math.isfinite(price) and price > 0):
            return dict(state='unknown', reason='price_invalid')
        return dict(state='known', price_usd=price, liquidity_usd=liq(pair) or None, pair=pair.get('pairAddress'), dex=pair.get('dexId'), source=SOURCE, provider=HOST, fetched_at=at,
                    price_basis=basis, provider_price_usd=claimed)


# ---- fill model ---------------------------------------------------------------------------------------------------------------------------------------------------------

def slip_bps(pol, notional_usd, liquidity_usd):
    """Base slippage plus a constant-product impact estimate, 2 * notional / liquidity (liquidity_usd is both sides, so the quote side is half). None when liquidity is unknown."""
    if not finite(liquidity_usd) or liquidity_usd <= 0:
        return None, None
    impact = 2. * notional_usd / liquidity_usd * 1e4
    return min(MAX_SLIP_BPS, pol['slippage_bps'] + impact), impact


def pol_of(policy, rails, *, book_id=None):
    """The frozen per-order policy: book_policy values where present, else DEFAULTS; seat rails override sl/tp/trail. 'defaulted' names what the book policy did not state."""
    pol, defaulted = {}, []
    for k, d in DEFAULTS.items():
        v = policy.get(k)
        valid = isinstance(v, str) if k == 'fill_model_version' else finite(v)
        if valid and k == 'unpriced_writeoff_s':
            valid = v > 0 or (v == 0 and book_id == _INVEST_BOOK)
        if not valid:
            v = d
            defaulted.append(k)
        pol[k] = v
    for k in ('sl_pct', 'tp_pct', 'trail_pct'):
        if finite(rails.get(k)):
            pol[k] = float(rails[k])
            if k in defaulted:
                defaulted.remove(k)
    pol['clip_usd'] = policy.get('clip_usd')
    pol['max_concurrent'] = policy.get('max_concurrent')
    pol['daily_loss_usd'] = policy.get('daily_loss_usd')
    pol['defaulted'] = sorted(defaulted)
    return pol


def rail(pol, filled_at, spend, peak, value, now):
    """The first rail hit, or None. value is the net exit value (after modelled exit slippage and fee)."""
    if pol['max_hold_s'] > 0 and now - filled_at >= pol['max_hold_s']:   # 0 means no time limit (omo-1: its own exits and the catastrophe stop only)
        return 'max_hold'
    if value is None or spend <= 0:
        return None
    pnl = (value / spend - 1.) * 100.
    if pol['catastrophe_pct'] > 0 and pnl <= -pol['catastrophe_pct']:
        return 'catastrophe'
    if pol['sl_pct'] > 0 and pnl <= -pol['sl_pct']:
        return 'stop'
    if pol['tp_pct'] > 0 and pnl >= pol['tp_pct']:
        return 'tp'
    if pol['trail_pct'] > 0 and peak > spend and value <= peak * (1 - pol['trail_pct'] / 100.):
        return 'trail'
    return None


def liquidity_pulled(pol, fill_proof, quote):
    """'liquidity_pull' when the pool's liquidity fell by liq_pull_pct or more from its level at the fill (source desk memecoin_lp_removal).
    USD liquidity also falls with price, but only about 30% for a 50% price drop on a constant-product pool, so an 80% fall is a pulled pool,
    not a sell-off. Off (0) unless the book sets it; unknown liquidity at either end never fires."""
    pct = pol.get('liq_pull_pct', 0.)
    if not (finite(pct) and pct > 0):
        return None
    try:
        at_fill = json.loads(fill_proof or '{}').get('liquidity_usd')
    except ValueError:
        return None
    now_liq = quote.get('liquidity_usd')
    if not (finite(at_fill) and finite(now_liq) and at_fill > 0):
        return None
    return 'liquidity_pull' if now_liq <= at_fill * (1 - pct / 100.) else None


def exit_value(pol, qty, quote):
    """(gross proceeds, fee, net, slip_bps) for selling qty at the quoted price, or None when liquidity is unknown."""
    notional = qty * quote['price_usd']
    slip, impact = slip_bps(pol, notional, quote['liquidity_usd'])
    if slip is None:
        return None
    gross = notional * (1 - slip / 1e4)
    fee = gross * pol['fee_bps'] / 1e4
    return gross, fee, gross - fee, slip


def book_cash(conn, book):
    """A book's cash: its capital plus the cashflows of orders still counted in the book."""
    cap = conn.execute('SELECT COALESCE(SUM(usd),0) FROM capital_flows WHERE book_id=?', (book,)).fetchone()[0]
    return cap + conn.execute('SELECT COALESCE(SUM(c.usd),0) FROM cashflows c JOIN orders o USING(order_id) '
                              f'WHERE o.book_id=? AND {active_orders(conn)}', (book,)).fetchone()[0]


# ---- the engine ---------------------------------------------------------------------------------------------------------------------------------------------------------

class Filler:
    def __init__(self, cfg, *, clock=time.time, fetch=http_fetch):
        self.cfg, self.clock, self.prices = cfg, clock, Prices(clock, fetch)
        self.books = {a: b['book_id'] for b in cfg['books'] for a in b['actor_ids']}
        self.ledger = open_ledger(cfg['ledger_db'])
        self.policies = {}   # a book may name its own policy file (book_policy); the rest share the top-level one
        for b in cfg['books']:
            try:
                doc = json.loads(Path(b.get('book_policy') or cfg['book_policy']).read_text())['policy']
            except (OSError, ValueError, KeyError, TypeError):
                raise SystemExit('book_policy_unreadable')
            self.policies[b['book_id']] = doc if isinstance(doc, dict) else {}
        self.mark_every = {b['book_id']: b.get('mark_every_s', cfg.get('mark_every_s', 15.)) for b in cfg['books']}
        self.ticks = None   # the 1 s recorder's db (config ticks_db): a tick fresher than tick_max_age_s is the quote, else one public lookup
        self.last_mark = {}
        now = clock()
        for b in cfg['books']:
            if not finite(b.get('capital_usd')) or b['capital_usd'] <= 0:
                raise SystemExit('capital_usd_required:' + b['book_id'])
            self.ledger.execute("INSERT OR IGNORE INTO capital_flows(book_id,at,kind,usd,note) VALUES(?,?,'initial',?,'paper capital, filler config')", (b['book_id'], now, float(b['capital_usd'])))

    def quote(self, mint, pool, chain):
        """The price answer for a coin: the newest recorded tick when fresh, else one public lookup. Unknown stays unknown."""
        chain = chain or 'solana'
        if self.cfg.get('ticks_db'):
            try:
                if self.ticks is None:
                    self.ticks = TK.ro(self.cfg['ticks_db'])
                hit = TK.latest(self.ticks, chain, mint, self.clock(), self.cfg.get('tick_max_age_s', 5.))
            except sqlite3.Error:
                self.ticks, hit = None, None
            if hit and (pool is None or CH.same_address(hit.get('pair'), pool)):
                return hit
        return self.prices.read(mint, pool, chain)

    def corrected(self):
        return K.corrected_now(self.cfg['clock_file'], host_now=self.clock())

    def requests(self):
        try:
            with closing(SL.readonly(self.cfg['office_db'])) as conn:
                rows = conn.execute('SELECT request_id,kind,epoch_id,actor_id,at,ticket_id,network_id,mint,pool,order_id,reason,detail_json FROM desk_paper_requests ORDER BY at,rowid').fetchall()
                halts = {r[0]: r[1] for r in conn.execute('SELECT epoch_id,action FROM desk_halts WHERE seq IN (SELECT MAX(seq) FROM desk_halts GROUP BY epoch_id)')}
        except sqlite3.Error:
            return [], {}
        keys = 'request_id kind epoch_id actor_id at ticket_id network_id mint pool order_id reason detail_json'.split()
        return [dict(zip(keys, r)) for r in rows], halts

    def done(self, request_id):
        return self.ledger.execute('SELECT 1 FROM request_outcomes WHERE request_id=?', (request_id,)).fetchone() is not None

    def outcome(self, req, outcome, reason, now):
        self.ledger.execute('INSERT OR IGNORE INTO request_outcomes VALUES(?,?,?,?,?)', (req['request_id'], req['kind'], outcome, reason, now))

    def attempt(self, req, outcome, reason, now):
        self.ledger.execute('INSERT INTO fill_attempts(request_id,at,outcome,reason) VALUES(?,?,?,?)', (req['request_id'], now, outcome, reason))

    def cash(self, book):
        return book_cash(self.ledger, book)

    def realized_today(self, book, now):
        return self.ledger.execute("SELECT COALESCE(SUM(c.usd),0) FROM cashflows c JOIN orders o USING(order_id) "
                                   "WHERE o.book_id=? AND o.state='closed' AND o.closed_at>=? AND o.voided_at IS NULL",
                                   (book, now - now % 86400)).fetchone()[0]

    # -- entries
    def fill_entry(self, req, now, now_host, halts):
        if self.done(req['request_id']) or self.ledger.execute('SELECT 1 FROM orders WHERE order_id=?', (req['request_id'],)).fetchone():
            return 'skipped'
        book = self.books.get(req['actor_id'])
        if book is None:
            return 'no_book'   # not this filler's seat: left alone, not recorded
        detail = json.loads(req['detail_json'] or '{}')
        seal = self.seal_check(req, book, now)
        if seal is not None:
            return seal
        override = detail.get('operator_override')
        if override is not None:
            omo = self.policies[book].get('omo')
            if (not isinstance(omo, dict) or omo.get('seal') is not True or omo.get('gate') is not True
                    or not finite(omo.get('since')) or req['at'] < omo['since']
                    or not isinstance(self.policies[book].get('rug_rails'), dict)
                    or not RR.valid_sell_override(override, book=book, network=req['network_id'], mint=req['mint'], pool=req['pool'])):
                self.outcome(req, 'refused', 'operator_override_not_verified', now)
                return 'refused'
        pol = pol_of(self.policies[book], detail.get('rails') or {}, book_id=book)
        if isinstance(detail.get('omo_exit'), dict):
            pol['omo_exit'] = detail['omo_exit']   # frozen at order time with the rest of the policy
        if now_host - req['at'] > pol['entry_timeout_s']:
            last = self.ledger.execute('SELECT reason FROM fill_attempts WHERE request_id=? ORDER BY id DESC LIMIT 1', (req['request_id'],)).fetchone()
            self.outcome(req, 'censored', last[0] if last else 'entry_timeout_unattempted', now)   # unattempted: never priced (e.g. the filler did not yet serve this seat's book)
            return 'censored'
        try:
            why = self.entry_refusal(req, book, pol, now, halts)
        except sqlite3.Error:
            if book != OC.BOOK:
                raise
            why = OC.UNAVAILABLE
        if why:
            return self.defer(req, why, now)
        quote = self.quote(req['mint'], req['pool'], req['network_id'])
        if quote['state'] != 'known':
            return self.defer(req, quote['reason'], now)
        if not finite(quote['liquidity_usd']):
            return self.defer(req, 'liquidity_unknown', now)
        rails, seen = self.policies[book].get('rug_rails'), detail.get('rug')
        if isinstance(rails, dict):   # the order tool's rug rails again at fill: the ticket-time holder numbers, this quote's liquidity, the pool older by the wait
            if not isinstance(seen, dict):
                self.outcome(req, 'refused', 'rug_check_unknown:order_time_numbers', now)
                return 'refused'
            age = seen.get('pool_age_s')
            fill_seen = dict(seen, liquidity_usd=quote['liquidity_usd'], pool_age_s=None if not finite(age) else age + max(0., now - (seen.get('at') or now)))
            # a blacklist hit or bundle reading stored after the order was queued (local reads, no network); default store beside the ledger, as the seats default beside desk_db
            stored = CW.entry_checks(CW.config_path(self.cfg, self.cfg['ledger_db']), req['network_id'] or 'solana', req['mint'], req['pool'], now)
            fill_seen['blacklisted'] = [*(seen.get('blacklisted') or []), *[str(h.get('kind'))[:32] for h in stored['blacklist']['hits']]]
            if stored['bundle']['bundled_pct'] is not None:
                fill_seen['bundled_pct'] = stored['bundle']['bundled_pct']
            adv = self.policies[book].get('rug_rails_advisory')
            hit = RR.rug_refusal(rails, fill_seen, adv if isinstance(adv, list) else (), allow_sell_probe_unknown=override is not None)
            if hit:
                self.outcome(req, 'refused', hit[0], now)
                return 'refused'
        if book != OC.BOOK:
            return self._fill_priced_entry(req, book, pol, quote, detail, now, now_host)
        # Read loss capacity and write the amount it authorizes on the same ledger snapshot.
        with self.ledger:
            self.ledger.execute('BEGIN IMMEDIATE')
            try:
                sizing, why = OC.sizing(self.ledger, now, configured=pol['clip_usd'],
                                        daily_loss=pol['daily_loss_usd'], fee_bps=pol['fee_bps'])
            except sqlite3.Error:
                return self.defer(req, OC.UNAVAILABLE, now)
            if why:
                return self.defer(req, why, now)
            return self._fill_priced_entry(req, book, pol, quote, detail, now, now_host, sizing=sizing)

    def _fill_priced_entry(self, req, book, pol, quote, detail, now, now_host, *, sizing=None):
        clip = pol['clip_usd'] if sizing is None else sizing['applied_clip_usd']
        slip, impact = slip_bps(pol, clip, quote['liquidity_usd'])
        if impact > pol['max_impact_bps']:
            return self.defer(req, 'impact_too_high', now)
        price = quote['price_usd'] * (1 + slip / 1e4)
        cap = detail.get('max_entry_price_usd')
        if finite(cap) and price > cap:
            return self.defer(req, 'above_max_entry_price', now)
        qty, fee = clip / price, clip * pol['fee_bps'] / 1e4
        if self.cash(book) < clip + fee:
            self.outcome(req, 'censored', 'insufficient_capital', now)
            return 'censored'
        proof = dict(quote, request_at=req['at'], filled_host_at=now_host, filled_at=now, slippage_bps=slip, impact_bps=impact, fill_price_usd=price, max_entry_price_usd=cap, fee_bps=pol['fee_bps'], fee_usd=fee, note='priced from one provider lookup at fill time; no landing proof')
        if detail.get('operator_override') is not None:
            proof['operator_override'] = detail['operator_override']
        if sizing is not None:
            proof['sizing'] = sizing
        else:
            self.ledger.execute('BEGIN IMMEDIATE')
        with (self.ledger if sizing is None else nullcontext()):
            self.ledger.execute("INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,requested_at,filled_at,spend_usd,costs_usd,qty,entry_price_usd,peak_value_usd,policy_json,fill_proof) VALUES(?,?,?,?,?,?,'open',?,?,?,?,?,?,?,?,?)",
                                (req['request_id'], book, req['epoch_id'], req['network_id'], req['mint'], req['pool'], req['at'], now, clip, fee, qty, price, clip, json.dumps(pol, sort_keys=True), json.dumps(proof, sort_keys=True)))
            self.ledger.execute("INSERT INTO cashflows(order_id,kind,at,usd) VALUES(?,'entry',?,?)", (req['request_id'], now, -(clip + fee)))
            self.outcome(req, 'filled', None, now)
        return 'filled'

    def seal_check(self, req, book, now):
        """omo books (book_policy omo: {since, seal}): from `since` on, a fill needs the order's seal to verify against the stored decision; the protocol comes from the book's
        policy file, so removing detail.seal from a request cannot skip it. Earlier requests verify when the store has a record for them and fill as before when it has none.
        A tampered or missing seal refuses; an unreadable store defers (retried). Returns the result string, or None to continue."""
        o = self.policies[book].get('omo')
        if not (isinstance(o, dict) and o.get('seal') is True and finite(o.get('since'))):
            return None
        required = req['at'] >= o['since']
        path = SL.config_path(self.cfg, self.cfg['ledger_db'])
        if not Path(path).is_file():   # no store: a request with no link is answered now (missing), only one that claims a seal waits for the store
            try:
                detail = json.loads(req['detail_json'] or '{}')
                link = detail.get('seal') if isinstance(detail, dict) else ValueError
            except ValueError:
                link = ValueError
            if not required and link is None:
                status = dict(state='not_required')
            elif link is ValueError:
                status = dict(state='tampered', reason='seal_mismatch:request')
            elif link is None:
                status = dict(state='missing', reason='seal_missing')
            else:
                status = dict(state='unavailable', reason='seal_store_unavailable')
        else:
            try:
                with closing(SL.readonly(path)) as conn:
                    status = SL.verify_request(conn, req, required=required)
            except sqlite3.Error:
                status = dict(state='unavailable', reason='seal_store_unavailable')
        if status['state'] in ('verified', 'not_required'):
            return None
        if status['state'] == 'unavailable':
            return self.defer(req, status['reason'], now)
        self.outcome(req, 'refused', status['reason'], now)
        return 'refused'

    def entry_refusal(self, req, book, pol, now, halts):
        if halts.get(req['epoch_id']) == 'halt':
            return 'book_halted'
        if not finite(pol['clip_usd']) or pol['clip_usd'] <= 0:
            return 'clip_usd_unknown'
        # One open position per coin per book, checked where the fill happens: request slots are per seat and re-entry may
        # free a spent slot, so two requests for one coin can both reach the filler; only the first may open a position.
        mint = req.get('mint')
        same = ' COLLATE NOCASE' if isinstance(mint, str) and CH.EVM_ADDRESS.fullmatch(mint) else ''
        if mint and self.ledger.execute(f"SELECT 1 FROM orders WHERE book_id=? AND mint=?{same} AND state IN ('pending','open') LIMIT 1",
                                        (book, mint)).fetchone():
            return 'coin_already_open'
        cap = pol['max_concurrent']
        if finite(cap) and self.ledger.execute("SELECT COUNT(*) FROM orders WHERE book_id=? AND state='open'", (book,)).fetchone()[0] >= cap:
            return 'max_concurrent'
        if finite(pol['daily_loss_usd']):
            realized = OC.realized_today(self.ledger, now) if book == OC.BOOK else self.realized_today(book, now)
            if realized is None:
                return OC.UNAVAILABLE
            if realized <= -pol['daily_loss_usd']:
                return 'daily_loss_halted'
        return None

    def defer(self, req, why, now):
        self.attempt(req, 'no_fill', why, now)
        return 'deferred:' + why

    # -- exits
    def take_exit_request(self, req, now):
        """Accept an exit request onto its order, once: the request outcome and the order's exit_requested_at are one transaction."""
        if self.done(req['request_id']) or req['actor_id'] not in self.books:
            return
        book = self.books[req['actor_id']]
        try:
            detail = json.loads(req.get('detail_json', '{}'))
        except (TypeError, ValueError, RecursionError):
            detail = None
        if not isinstance(detail, dict):
            self.outcome(req, 'refused', 'exit_request_invalid', now)
            return
        bound = 'expected_position' in detail
        if not bound:
            order = self.ledger.execute('SELECT state FROM orders WHERE order_id=? AND book_id=?', (req['order_id'], book)).fetchone()
            if order is None:
                if self.done(req['order_id']):   # its entry was censored: there is nothing to exit
                    self.outcome(req, 'refused', 'order_not_open', now)
                return   # entry not decided yet
            if order[0] != 'open':
                self.outcome(req, 'refused', 'order_not_open', now)
                return
        with self.ledger:
            self.ledger.execute('BEGIN IMMEDIATE')
            if bound:
                if self.done(req['request_id']):
                    return
                order = self.ledger.execute(f"""SELECT network_id,mint,pool,filled_at,exit_requested_at FROM orders o
                    WHERE o.order_id=? AND o.book_id=? AND o.state='open' AND {active_orders(self.ledger)}""",
                                            (req['order_id'], book)).fetchone()
                expected = detail['expected_position']
                if book == _INVEST_BOOK and (order is None or order[4] is not None):
                    self.outcome(req, 'refused', 'position_not_open', now)
                    return
                if (book not in (OC.BOOK, _INVEST_BOOK) or order is None or not finite(order[3]) or order[3] <= 0
                        or expected != dict(zip(('network', 'mint', 'pool', 'filled_at'), order[:4]))):
                    self.outcome(req, 'refused', 'position_changed', now)
                    return
            self.ledger.execute('UPDATE orders SET exit_requested_at=COALESCE(exit_requested_at,?),exit_reason=COALESCE(exit_reason,?) WHERE order_id=?', (now, 'requested:' + req['reason'][:100], req['order_id']))
            self.outcome(req, 'accepted', None, now)

    def manage(self, row, now, now_host):
        pol = json.loads(row['policy_json'])
        quote = self.quote(row['mint'], row['pool'], row['network_id'])
        ev = quote['state'] == 'known' and exit_value(pol, row['qty'], quote)
        if not ev:
            reason = quote.get('reason') if quote['state'] != 'known' else 'liquidity_unknown'
            self.ledger.execute('INSERT INTO marks(order_id,at,source,reason) VALUES(?,?,?,?)', (row['order_id'], now, SOURCE, reason))
            return self.write_off_if_due(row, pol, now, now_host, reason)
        _, fee, net, slip = ev
        peak = max(row['peak_value_usd'] or 0., net)
        self.ledger.execute('INSERT INTO marks(order_id,at,price_usd,value_usd,source) VALUES(?,?,?,?,?)', (row['order_id'], now, quote['price_usd'], net, SOURCE))
        reason = 'requested' if row['exit_requested_at'] is not None else rail(pol, row['filled_at'], row['spend_usd'], peak, net, now)
        if reason is None:
            reason = liquidity_pulled(pol, row['fill_proof'], quote)
        if reason is None and isinstance(pol.get('omo_exit'), dict) and row['spend_usd'] > 0:   # omo's exit rules after the Office rails; inputs this quote does not carry stay unknown and cannot fire
            spend = row['spend_usd']
            fraction, fired, _ = OMO.evaluate_exit(pol['omo_exit'], dict(unrealizedPct=(net / spend - 1.) * 100., peakPct=(peak / spend - 1.) * 100., liquidityUsd=quote.get('liquidity_usd'),
                                                                        buys=quote.get('buys'), sells=quote.get('sells'), chg6h=quote.get('chg6h')))
            if fraction == 1 and fired:
                reason = 'omo:' + fired[0]
        if reason is None:
            self.ledger.execute('UPDATE orders SET peak_value_usd=? WHERE order_id=?', (peak, row['order_id']))
            return 'marked'
        proof = dict(quote, exit_host_at=now_host, exit_at=now, slippage_bps=slip, fee_bps=pol['fee_bps'], fee_usd=fee, rail=reason, note='priced from the same provider lookup that triggered the exit; no landing proof')
        return self.close_order(row, now, reason, proof, ev, peak)

    def write_off_if_due(self, row, pol, now, now_host, unpriced_reason):
        interval = pol.get('unpriced_writeoff_s', DEFAULTS['unpriced_writeoff_s'])
        if interval == 0:
            if row['book_id'] == _INVEST_BOOK:
                return 'unpriced'
            interval = DEFAULTS['unpriced_writeoff_s']
        if pol['max_hold_s'] > 0 and now - row['filled_at'] < pol['max_hold_s']:   # with no time limit, the unpriced window alone decides
            return 'unpriced'
        mark = self.ledger.execute("""SELECT at,price_usd,value_usd,source FROM marks
                                       WHERE order_id=? AND price_usd IS NOT NULL AND value_usd IS NOT NULL
                                       ORDER BY at DESC,id DESC LIMIT 1""", (row['order_id'],)).fetchone()
        last_priced_mark = dict(mark) if mark is not None else None
        unpriced_since = max(row['filled_at'], mark['at']) if mark is not None else row['filled_at']
        if now - unpriced_since < interval:
            return 'unpriced'
        reason = 'written_off_unpriced'
        proof = dict(state='unpriced', exit_host_at=now_host, exit_at=now, rail=reason, unpriced_reason=unpriced_reason,
                     unpriced_since=unpriced_since, unpriced_writeoff_s=interval, last_priced_mark=last_priced_mark,
                     note='zero-proceeds paper write-off; no executable exit value observed')
        return self.close_order(row, now, reason, proof, (0., 0., 0., None), row['peak_value_usd'], kind='write_off')

    def close_order(self, row, now, reason, proof, ev, peak, *, kind='priced_at_trigger_fetch'):
        gross, fee, net, _ = ev
        override = reason if kind == 'write_off' else None
        try:
            self.ledger.execute('BEGIN IMMEDIATE')
            cur = self.ledger.execute("UPDATE orders SET state='closed',closed_at=?,exit_usd=?,costs_usd=costs_usd+?,exit_reason=COALESCE(?,exit_reason,?),exit_fill_kind=?,exit_proof=?,peak_value_usd=? WHERE order_id=? AND state='open'",
                                      (now, gross, fee, override, reason, kind, json.dumps(proof, sort_keys=True), peak, row['order_id']))
            if cur.rowcount == 1:
                self.ledger.execute("INSERT INTO cashflows(order_id,kind,at,usd) VALUES(?,'exit',?,?)", (row['order_id'], now, net))
            self.ledger.execute('COMMIT')
        except sqlite3.Error:
            if self.ledger.in_transaction:
                self.ledger.execute('ROLLBACK')
            raise
        return 'closed:' + reason

    def tick(self):
        now_host = self.clock()
        now = self.corrected()
        if now is None:
            return dict(state='clock_unknown')
        reqs, halts = self.requests()
        results = []
        for req in reqs:
            if req['kind'] == 'order':
                results.append(self.fill_entry(req, now, now_host, halts))
        for req in reqs:
            if req['kind'] == 'exit':
                self.take_exit_request(req, now)
        self.ledger.row_factory = sqlite3.Row
        try:
            for row in self.ledger.execute("SELECT * FROM orders WHERE state='open' ORDER BY filled_at").fetchall():
                if row['exit_requested_at'] is None and now_host - self.last_mark.get(row['order_id'], -1e18) < self.mark_every.get(row['book_id'], 15.):
                    continue
                self.last_mark[row['order_id']] = now_host
                results.append(self.manage(row, now, now_host))
        finally:
            self.ledger.row_factory = None
        return dict(state='ok', at=now, results=[r for r in results if r not in ('skipped', 'no_book')])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--once', action='store_true', help='one tick, then exit')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    cfg = json.loads(args.config.read_text())
    Path(cfg['ledger_db']).parent.mkdir(parents=True, exist_ok=True)
    with open(str(cfg['ledger_db']) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # one filler per ledger
        filler = Filler(cfg)
        while True:
            try:
                out = filler.tick()
                if out['state'] != 'ok' or out['results']:
                    log.info(json.dumps(out, default=str))
            except Exception:   # loud and alive: the next tick re-reads everything from the durable tables
                log.exception('tick failed')
            if args.once:
                return
            time.sleep(cfg.get('tick_s', 5.))


if __name__ == '__main__':
    main()
