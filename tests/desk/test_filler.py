"""The desk fill engine: fills once at a recorded price, never on an unknown price, rails exit, restarts are idempotent, book_view values open positions."""
import json
import sqlite3

import pytest

from test_desk_plugin import NOW, call, seat, write_json

from sniper_office.desk import filler as F, paper as P

MINT, POOL, ACTOR = 'MintAAAA1111' * 2, 'PoolBBBB2222' * 2, 'ag_judge'
POLICY = dict(clip_usd=25., max_concurrent=3, daily_loss_usd=100., sl_pct=30., tp_pct=100., trail_pct=20., catastrophe_pct=60., max_hold_s=3600., entry_timeout_s=60., slippage_bps=50., fee_bps=100.)
RUG_OFF = dict(POLICY, rug_rails=dict(holders_min=None))
SEEN = dict(top10_pct=8., holders=None, liquidity_usd=90000., vol24h_mcap=2., pool_age_s=4000., pool_share_pct=60., blacklisted=[], bundled_pct=None, at=NOW)


class Market:
    def __init__(self, chain='solana', mint=MINT, pool=POOL, dex='pumpswap'):
        self.chain, self.mint, self.pool, self.dex, self.price, self.liq, self.status, self.calls, self.urls = chain, mint, pool, dex, 1.0, 100000., 200, 0, []

    def __call__(self, url):
        self.calls += 1
        self.urls.append(url)
        if self.status != 200:
            return self.status, None
        return 200, dict(pairs=[dict(chainId=self.chain, pairAddress=self.pool, dexId=self.dex, baseToken=dict(address=self.mint), priceUsd=str(self.price), liquidity=dict(usd=self.liq))])


class Rig:
    def __init__(self, tmp, policy=POLICY):
        self.tmp, self.now, self.market = tmp, NOW, Market()
        conn = sqlite3.connect(tmp / 'o.db')
        conn.executescript(P.SCHEMA + 'CREATE TABLE IF NOT EXISTS x(a);')
        conn.commit(); conn.close()
        self.cfg = dict(office_db=str(tmp / 'o.db'), ledger_db=str(tmp / 'ledger.db'), book_policy=write_json(tmp / 'pol.json', dict(policy=policy)), clock_file=write_json(tmp / 'clock.json', dict(offset_s=0., at=NOW)),
                        books=[dict(book_id='ep', actor_ids=[ACTOR], capital_usd=1000.)], mark_every_s=0.001)
        self.f = self.start()

    def start(self):
        return F.Filler(self.cfg, clock=lambda: self.now, fetch=self.market)

    def request(self, kind='order', rid='req1', order_id=None, rails=None, at=None, **detail):
        conn = sqlite3.connect(self.tmp / 'o.db')
        conn.execute('INSERT INTO desk_paper_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', (rid, kind, 'ep', ACTOR, 1, at or self.now, 't1', 'solana', MINT, POOL, order_id, 'because', json.dumps(dict(rails=rails or {}, **detail))))
        conn.commit(); conn.close()

    def tick(self, dt=5.):
        self.now += dt
        return self.f.tick()

    def q(self, sql, *a):
        with sqlite3.connect(self.cfg['ledger_db']) as c:
            return c.execute(sql, a).fetchall()


def test_entry_fills_once_at_the_fetched_price_with_slippage_fee_and_proof(tmp_path):
    r = Rig(tmp_path)
    r.request()
    assert r.tick()['results'][0] == 'filled'
    r.tick(); r.tick()
    (order,) = r.q("SELECT order_id,state,spend_usd,costs_usd,qty,entry_price_usd,fill_proof FROM orders")
    assert order[:4] == ('req1', 'open', 25., 0.25)
    slip = 50 + 2 * 25 / 100000 * 1e4   # base 50 bps + constant-product impact 5 bps
    assert abs(order[5] - 1.0 * (1 + slip / 1e4)) < 1e-12 and abs(order[4] - 25 / order[5]) < 1e-9
    proof = json.loads(order[6])
    assert proof['source'] == F.SOURCE and proof['price_usd'] == 1.0 and proof['fetched_at'] and proof['fee_bps'] == 100. and proof['slippage_bps'] == slip
    assert r.q('SELECT COUNT(*) FROM cashflows')[0][0] == 1 and r.q("SELECT outcome FROM request_outcomes") == [('filled',)]


def test_unknown_price_never_fills_and_the_reason_is_recorded_then_censored(tmp_path):
    r = Rig(tmp_path)
    r.market.status = 503
    r.request()
    assert r.tick()['results'] == ['deferred:provider_unavailable']
    assert r.q('SELECT COUNT(*) FROM orders')[0][0] == 0 and r.q('SELECT reason FROM fill_attempts') == [('provider_unavailable',)]
    r.market.status = 200
    r.market.liq = None   # price known, liquidity not: still no fill, nothing assumed
    assert r.tick()['results'] == ['deferred:liquidity_unknown']
    r.tick(120.)   # past entry_timeout_s: the request is closed as censored with the last reason, never filled late
    assert r.q('SELECT COUNT(*) FROM orders')[0][0] == 0 and r.q('SELECT outcome,reason FROM request_outcomes') == [('censored', 'liquidity_unknown')]


@pytest.mark.parametrize('same_pool', [True, False])
def test_bound_quote_uses_a_tick_only_for_its_exact_pool(tmp_path, monkeypatch, same_pool):
    r = Rig(tmp_path)
    r.f.cfg['ticks_db'] = 'fixture'
    r.f.ticks = object()
    tick = dict(state='known', price_usd=20., pair=POOL if same_pool else 'OtherPool')
    monkeypatch.setattr(F.TK, 'latest', lambda *_: tick)
    quote = r.f.quote(MINT, POOL, 'solana')
    assert quote['pair'] == POOL and quote['price_usd'] == (20. if same_pool else r.market.price)


def test_a_request_never_tried_before_its_timeout_says_so(tmp_path):
    # Scout's 04c7b3 order: the filler only learned Scout's book on a restart 330 s later, so the entry was never priced.
    # "entry_timeout" read like a market problem; the outcome now says no attempt was made.
    r = Rig(tmp_path)
    r.request()
    r.tick(120.)
    assert r.q('SELECT outcome,reason FROM request_outcomes') == [('censored', 'entry_timeout_unattempted')] and r.market.calls == 0


def test_unknown_clock_does_not_tick(tmp_path):
    r = Rig(tmp_path)
    r.request()
    r.now += 7200   # the clock sample is now too old
    assert r.f.tick() == dict(state='clock_unknown') and r.market.calls == 0


def rails_exit(tmp_path, rails, path, expect):
    r = Rig(tmp_path)
    r.request(rails=rails)
    r.tick()
    for price in path:
        r.market.price = price
        r.tick()
    (row,) = r.q("SELECT state,exit_reason,exit_fill_kind,exit_usd,costs_usd,exit_proof FROM orders")
    assert row[:3] == ('closed', expect, 'priced_at_trigger_fetch') and json.loads(row[5])['source'] == F.SOURCE
    return r, row


def test_stop_rail_exits_and_books_the_loss(tmp_path):
    r, row = rails_exit(tmp_path, {}, [0.9, 0.6], 'stop')   # -40% on net value breaches sl 30
    net = r.q('SELECT SUM(usd) FROM cashflows')[0][0]
    assert 1000 + net < 1000 - 25 * .3 and row[3] < 25


def test_tp_and_trail_rails(tmp_path):
    rails_exit(tmp_path, {}, [1.5, 2.2], 'tp')
    (tmp_path / 'b').mkdir()
    rails_exit(tmp_path / 'b', {'tp_pct': 150., 'trail_pct': 15.}, [1.4, 1.15], 'trail')


def test_exit_request_closes_at_the_next_priced_tick_once(tmp_path):
    r = Rig(tmp_path)
    r.request()
    r.tick()
    r.request('exit', rid='x1', order_id='req1')
    r.tick(); r.tick(); r.tick()
    assert r.q('SELECT state,exit_reason FROM orders') == [('closed', 'requested:because')]
    assert r.q("SELECT outcome FROM request_outcomes WHERE request_id='x1'") == [('accepted',)] and r.q("SELECT COUNT(*) FROM cashflows WHERE kind='exit'")[0][0] == 1


def test_legacy_position_writes_off_after_max_hold_and_retains_the_last_mark(tmp_path, monkeypatch):
    r = Rig(tmp_path)
    r.request()
    r.tick(1.)
    r.market.price = 1.05
    r.tick(60.)
    at, price, value, source = r.q('SELECT at,price_usd,value_usd,source FROM marks ORDER BY id DESC LIMIT 1')[0]
    with sqlite3.connect(r.cfg['ledger_db']) as conn:
        conn.execute("UPDATE orders SET policy_json=json_remove(policy_json,'$.unpriced_writeoff_s')")
    r.market.liq = None
    r.request('exit', rid='x1', order_id='req1')
    assert r.tick(3539.)['results'] == ['unpriced']
    assert r.q('SELECT state FROM orders') == [('open',)]
    write_json(tmp_path / 'clock.json', dict(offset_s=0., at=r.now))
    r.f = r.start()
    assert r.tick(1.)['results'] == ['closed:written_off_unpriced']
    state, reason, kind, proceeds, fees, raw = r.q(
        'SELECT state,exit_reason,exit_fill_kind,exit_usd,costs_usd,exit_proof FROM orders')[0]
    assert (state, reason, kind, proceeds, fees) == ('closed', 'written_off_unpriced', 'write_off', 0., .25)
    proof = json.loads(raw)
    assert proof['last_priced_mark'] == dict(at=at, price_usd=price, value_usd=value, source=source)
    assert proof['unpriced_reason'] == 'liquidity_unknown'
    assert r.q("SELECT outcome FROM request_outcomes WHERE request_id='x1'") == [('accepted',)]
    r.f = r.start()
    r.tick()
    assert r.q("SELECT kind,usd FROM cashflows ORDER BY id") == [('entry', -25.25), ('exit', 0.)]
    t = seat(tmp_path, monkeypatch, cfg=dict(ledger_db=r.cfg['ledger_db'], book_policy=r.cfg['book_policy'],
                                          ledger_epoch='ep', clock_file=r.cfg['clock_file']))
    write_json(tmp_path / 'clock.json', dict(offset_s=0., at=r.now))
    t.clock = lambda: r.now
    err, view = call(t, 'book_view')
    assert not err, view
    assert view['positions'] == []
    assert view['equity']['state'] == 'known' and view['equity']['usd'] == 974.75


@pytest.mark.parametrize('quote_recovers', [False, True])
def test_writeoff_respects_frozen_interval_and_prefers_a_current_priced_exit(tmp_path, quote_recovers):
    r = Rig(tmp_path, dict(POLICY, unpriced_writeoff_s=120.))
    r.request()
    r.tick(1.)
    r.tick(3481.)
    write_json(tmp_path / 'pol.json', dict(policy=POLICY))
    r.f = r.start()
    r.market.liq = None
    write_json(tmp_path / 'clock.json', dict(offset_s=0., at=r.now))
    assert r.tick(119.)['results'] == ['unpriced']
    assert r.q('SELECT state FROM orders') == [('open',)]
    if quote_recovers:
        r.market.liq = 100000.
    r.tick(1.)
    reason, kind = ('max_hold', 'priced_at_trigger_fetch') if quote_recovers else ('written_off_unpriced', 'write_off')
    assert r.q('SELECT state,exit_reason,exit_fill_kind FROM orders') == [('closed', reason, kind)]


def test_writeoff_uses_fill_time_when_no_priced_mark_exists(tmp_path):
    r = Rig(tmp_path, dict(POLICY, max_hold_s=60.))
    r.request()
    r.tick(1.)
    with sqlite3.connect(r.cfg['ledger_db']) as conn:
        conn.execute('DELETE FROM marks')
    r.market.status = 503
    assert r.tick(1799.)['results'] == ['unpriced']
    assert r.tick(1.)['results'] == ['closed:written_off_unpriced']
    proof = json.loads(r.q('SELECT exit_proof FROM orders')[0][0])
    assert proof['last_priced_mark'] is None
    assert proof['unpriced_since'] == NOW + 1.


def test_restart_does_not_fill_or_exit_twice(tmp_path):
    r = Rig(tmp_path)
    r.request()
    r.tick()
    r.f = r.start()   # restart with the order open
    r.tick(); r.tick()
    assert r.q('SELECT COUNT(*) FROM orders')[0][0] == 1 and r.q('SELECT COUNT(*) FROM cashflows')[0][0] == 1 and r.q('SELECT SUM(usd) FROM capital_flows')[0][0] == 1000.
    r.market.price = 0.5
    r.tick()
    r.f = r.start()   # restart after the exit
    r.request('exit', rid='x1', order_id='req1')
    for _ in range(3):
        r.f = r.start(); r.tick(); r.tick()
    assert r.q("SELECT state FROM orders") == [('closed',)] and r.q('SELECT COUNT(*) FROM cashflows')[0][0] == 2
    assert r.q("SELECT outcome,reason FROM request_outcomes WHERE request_id='x1'") == [('refused', 'order_not_open')]


def test_book_view_values_an_open_position_and_goes_unknown_when_the_mark_is_stale(tmp_path, monkeypatch):
    r = Rig(tmp_path)
    write_json(tmp_path / 'clock.json', dict(offset_s=0., at=NOW - 100))
    r.now = NOW - 20   # the seat's clock is NOW; the filler's fill and mark are 20 s old
    r.request()
    r.tick(1.)
    t = seat(tmp_path, monkeypatch, cfg=dict(ledger_db=r.cfg['ledger_db'], book_policy=r.cfg['book_policy'], ledger_epoch='ep'))
    err, view = call(t, 'book_view')
    cash = 1000 - 25 - 0.25
    mark = r.q('SELECT value_usd FROM marks ORDER BY id DESC LIMIT 1')[0][0]
    assert 24 < mark < 25   # modelled net exit value after exit slippage and fee: below the 25 spent
    assert not err and len(view['positions']) == 1 and view['equity']['state'] == 'known' and abs(view['equity']['usd'] - (cash + mark)) < 1e-9
    assert abs(view['equity']['cash_usd'] - cash) < 1e-9 and view['equity']['unpriced_count'] == 0
    with sqlite3.connect(r.cfg['ledger_db']) as c:   # the only mark is now older than mark_max_age_s
        c.execute('UPDATE marks SET at=at-1000')
    _, view = call(t, 'book_view')
    assert view['equity']['state'] == 'unknown' and view['equity']['reason'] == 'position_unpriced' and view['equity']['usd'] is None and view['equity']['cash_usd'] == cash


def test_max_entry_price_defers_then_fills_when_price_comes_back(tmp_path):
    r = Rig(tmp_path)
    r.request(max_entry_price_usd=1.0)   # fill price is 1.0 plus slippage: above the cap
    assert r.tick()['results'] == ['deferred:above_max_entry_price']
    r.market.price = 0.9
    assert r.tick()['results'][0] == 'filled'
    assert json.loads(r.q('SELECT fill_proof FROM orders')[0][0])['max_entry_price_usd'] == 1.0


def test_rug_rails_are_rechecked_at_fill(tmp_path):
    def case(name, liq, **detail):
        (tmp_path / name).mkdir()
        r = Rig(tmp_path / name, RUG_OFF)
        r.market.liq = liq
        r.request(**detail)
        return r.tick()['results'][0], r.q('SELECT reason FROM request_outcomes')
    assert case('ok', 100000., rug=SEEN)[0] == 'filled'
    assert case('drained', 15000., rug=SEEN) == ('refused', [('rug_rail:liquidity_usd',)])          # the pool was drained while the order waited
    assert case('none', 100000.) == ('refused', [('rug_check_unknown:order_time_numbers',)])        # queued without order-time numbers


def test_a_blacklist_hit_stored_after_the_order_refuses_the_fill(tmp_path, monkeypatch):
    r = Rig(tmp_path, RUG_OFF)
    r.cfg['cluster_watch_db'] = str(tmp_path / 'cw.db')
    calls = []
    monkeypatch.setattr(F.CW, 'entry_checks', lambda path, net, mint, pool, now: calls.append((path, mint, pool)) or dict(blacklist=dict(hits=[dict(kind='funder', address='F')]), bundle=dict(bundled_pct=None)))
    r.f = r.start()
    r.request(rug=SEEN)
    assert r.tick()['results'][0] == 'refused' and r.q('SELECT reason FROM request_outcomes') == [('blacklisted:funder',)]
    assert calls == [(tmp_path / 'cw.db', MINT, POOL)]
    (tmp_path / 'd').mkdir()
    r = Rig(tmp_path / 'd', RUG_OFF)                             # no cluster_watch_db: the store beside the ledger
    r.f, calls[:] = r.start(), []
    r.request(rug=SEEN)
    r.tick()
    assert calls == [(tmp_path / 'd' / 'cluster_watch.db', MINT, POOL)]


def test_zero_max_hold_means_no_time_exit():
    from sniper_office.desk import filler as FL
    pol = dict(FL.DEFAULTS, max_hold_s=0., sl_pct=0., tp_pct=0., trail_pct=0., catastrophe_pct=50.)
    assert FL.rail(pol, filled_at=0., spend=25., peak=25., value=25., now=10 * 86400.) is None
    assert FL.rail(dict(pol, max_hold_s=3600.), filled_at=0., spend=25., peak=25., value=25., now=3600.) == 'max_hold'


def test_implausible_ticks_are_quarantined_but_a_walked_down_rug_is_not():
    from sniper_office.desk import filler as FL
    assert FL.implausible_tick(0.0034, 17.1).startswith('quarantined_spike:') and 'up' in FL.implausible_tick(0.0034, 17.1)   # the 5000x phantom take-profit
    assert 'down' in FL.implausible_tick(2.5e-4, 6.3e-7)                                                                     # the 397x false collapse
    assert FL.implausible_tick(1.0, 9.0) is None and FL.implausible_tick(1.0, 0.06) is None                                  # big but believable moves pass
    ref = 1.0
    for price in (0.2, 0.04, 0.008, 0.0016):   # a real rug walks the reference down sweep by sweep: every step is accepted
        assert FL.implausible_tick(ref, price) is None
        ref = price
    assert FL.implausible_tick(None, 1.0) is None and FL.implausible_tick(1.0, 0) is None


def test_a_one_tick_phantom_spike_neither_takes_profit_nor_crashes_the_position(tmp_path):
    r = Rig(tmp_path)
    r.request()
    r.tick()
    for price in (1.05, 5000., 0.01, 1.02):   # phantom up, phantom down, back to normal
        r.market.price = price
        r.tick()
    assert r.q('SELECT state FROM orders') == [('open',)]
    reasons = [x for (x,) in r.q("SELECT reason FROM marks WHERE reason LIKE 'quarantined_spike:%' ORDER BY at")]
    assert len(reasons) == 2 and 'up' in reasons[0] and 'down' in reasons[1]
    r.market.price = 2.2
    r.tick()
    assert r.q('SELECT state,exit_reason FROM orders') == [('closed', 'tp')]   # a believable move still exits normally


def test_a_real_gap_that_holds_three_sweeps_re_anchors_instead_of_staying_quarantined(tmp_path):
    r = Rig(tmp_path)
    r.request()
    r.tick()
    for price in (30., 31., 29.5):   # a genuine 30x gap: quarantined twice, accepted on the third consistent sweep, and it takes profit
        r.market.price = price
        r.tick()
    assert r.q('SELECT state,exit_reason FROM orders') == [('closed', 'tp')]
    assert len(r.q("SELECT 1 FROM marks WHERE reason LIKE 'quarantined_spike:%'")) == 2


def test_partial_take_profit_sells_a_fraction_once_and_keeps_every_order_pnl_consistent(tmp_path):
    r = Rig(tmp_path, dict(POLICY, tp_pct=0., trail_pct=30., trail_arm_pct=15., partial_pct=20., partial_fraction=0.5))
    r.request()
    r.tick()
    (spend0, qty0), = r.q('SELECT spend_usd,qty FROM orders')
    for price in (1.3, 1.4, 1.6):   # +20% fires the partial once; the rest rides
        r.market.price = price
        r.tick()
    rows = dict((o, (s, st, q, er)) for o, s, st, q, er in r.q('SELECT order_id,spend_usd,state,qty,exit_reason FROM orders'))
    assert len(rows) == 2
    child = next(k for k in rows if k.endswith('_p1'))
    parent = next(k for k in rows if not k.endswith('_p1'))
    assert rows[child][1:] == ('closed', qty0 * .5, 'partial_tp') and rows[parent][1] == 'open'
    assert abs(rows[child][0] + rows[parent][0] - spend0) < 1e-9
    r.market.price = 1.0   # -37.5% from the 1.6 peak breaches the 30% trail (armed: the peak cleared +15%)
    r.tick()
    assert r.q('SELECT state,exit_reason FROM orders WHERE order_id=?', parent) == [('closed', 'trail')]
    cash = r.q('SELECT SUM(usd) FROM cashflows')[0][0]
    pnl = r.q('SELECT SUM(exit_usd-spend_usd-costs_usd) FROM orders')[0][0]
    assert abs(cash - pnl) < 1e-6   # cash moved exactly by the two legs' combined P&L


def test_trail_waits_for_its_arming_level():
    from sniper_office.desk import filler as FL
    pol = dict(FL.DEFAULTS, sl_pct=0., tp_pct=0., catastrophe_pct=0., max_hold_s=0., trail_pct=20., trail_arm_pct=15.)
    assert FL.rail(pol, 0., spend=25., peak=27., value=20., now=1.) is None           # peak only +8%: not armed
    assert FL.rail(pol, 0., spend=25., peak=30., value=23., now=1.) == 'trail'        # peak +20% armed, value 23 is 23% off the peak
