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
    def __init__(self, tmp, policy=POLICY, *, book_id='ep'):
        self.tmp, self.now, self.market = tmp, NOW, Market()
        conn = sqlite3.connect(tmp / 'o.db')
        conn.executescript(P.SCHEMA + 'CREATE TABLE IF NOT EXISTS x(a);')
        conn.commit(); conn.close()
        self.cfg = dict(office_db=str(tmp / 'o.db'), ledger_db=str(tmp / 'ledger.db'), book_policy=write_json(tmp / 'pol.json', dict(policy=policy)), clock_file=write_json(tmp / 'clock.json', dict(offset_s=0., at=NOW)),
                        books=[dict(book_id=book_id, actor_ids=[ACTOR], capital_usd=1000.)], mark_every_s=0.001)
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


def _seed_omo_outcome(rig, order_id, at, *, book='omo-1', state='closed', spend=25., gross=20., costs=.5,
                      voided_at=None, cash=None, historical_exit=None):
    policy = json.dumps({'operator_changes': [{'closed_at': at, 'exit_usd': historical_exit}]} if historical_exit else {})
    close_at = at if state == 'closed' else None
    with sqlite3.connect(rig.cfg['ledger_db']) as conn:
        conn.execute('''INSERT INTO orders(order_id,book_id,epoch_id,mint,state,requested_at,filled_at,closed_at,spend_usd,
                                         exit_usd,costs_usd,policy_json,voided_at)
                        VALUES (?,?,'ep',?,?,?,?,?,?,?,?,?,?)''',
                     (order_id, book, 'seed-' + order_id, state, at - 10, at - 5, close_at, spend,   # history on other coins
                      gross if state == 'closed' else None, costs, policy, voided_at))
        if cash is not None:
            conn.executemany('INSERT INTO cashflows(order_id,kind,at,usd) VALUES(?,?,?,?)',
                             [(order_id, 'entry', at - 5, cash[0]), (order_id, 'exit', at, cash[1])])


def _try_omo_entry(rig, request_id='req1'):
    reqs, halts = rig.f.requests()
    request = next(req for req in reqs if req['request_id'] == request_id)
    return rig.f.fill_entry(request, rig.now, rig.now, halts)


def test_omo_clip_uses_only_settled_exact_book_net_after_fees(tmp_path):
    r = Rig(tmp_path, book_id='omo-1')
    yesterday = NOW - 86400
    _seed_omo_outcome(r, 'loss', yesterday - 3)
    _seed_omo_outcome(r, 'win', yesterday - 2, gross=26.)
    _seed_omo_outcome(r, 'flat', yesterday - 1, gross=25.5)
    _seed_omo_outcome(r, 'bad-costs', yesterday, costs='invalid')
    _seed_omo_outcome(r, 'void', yesterday + 1, gross=0., voided_at=yesterday + 2)
    _seed_omo_outcome(r, 'other-book', yesterday + 2, book='ep', gross=0.)
    _seed_omo_outcome(r, 'future', NOW + 10, gross=0.)
    _seed_omo_outcome(r, 'reopened', NOW - 5, state='open', historical_exit=1.)
    r.request(clip_usd=1000.)  # The model or operator request cannot pick the notional.
    assert _try_omo_entry(r) == 'filled' and _try_omo_entry(r) == 'skipped'
    [(spend, fees, quantity, price, peak, policy, fill)] = r.q('''SELECT spend_usd,costs_usd,qty,entry_price_usd,
                                                                            peak_value_usd,policy_json,fill_proof
                                                                     FROM orders WHERE order_id='req1' ''')
    assert spend == peak == 23.33
    assert quantity * price == pytest.approx(spend)
    assert fees == pytest.approx(.2333)
    assert json.loads(policy)['clip_usd'] == 25.
    proof = json.loads(fill)
    assert proof['impact_bps'] == pytest.approx(2 * spend / r.market.liq * 1e4)
    assert r.q("SELECT usd FROM cashflows WHERE order_id='req1'") == [(-(spend + fees),)]
    size = proof['sizing']
    assert size['as_of'] == NOW and size['base_clip_usd'] == 25. and size['clip_cap_usd'] == 25.
    assert size['derived_clip_usd'] == pytest.approx(23.3333333)
    assert size['applied_clip_usd'] == spend and size['factor'] == pytest.approx(.9333333)
    assert size['sample_order_ids'] == ['flat', 'win', 'loss'] and size['skipped_invalid'] == 1
    assert (size['sample_n'], size['wins'], size['flats'], size['losses']) == (3, 1, 1, 1)
    assert size['avg_win_pct'] == pytest.approx(2.) and size['avg_loss_pct'] == pytest.approx(-11.)
    assert size['expectancy_pct'] == pytest.approx(-20 / 3)


@pytest.mark.parametrize('mode,closed,configured,expected', [('positive', True, 40., 25.),
                                                            ('cold', False, 24.50, 24.50)])
def test_omo_clip_keeps_healthy_or_empty_calibration_within_policy_and_hard_cap(tmp_path, mode, closed, configured, expected):
    r = Rig(tmp_path, dict(POLICY, clip_usd=configured), book_id='omo-1')
    if closed:
        for i in range(60):
            _seed_omo_outcome(r, f'win-{i}', NOW - 86400 + i, gross=30.)
        _seed_omo_outcome(r, 'outside-window', NOW - 86401, gross=0.)
    r.request()
    assert _try_omo_entry(r) == 'filled'
    [(spend, proof)] = r.q("SELECT spend_usd,fill_proof FROM orders WHERE order_id='req1'")
    assert spend == expected
    size = json.loads(proof)['sizing']
    assert size['base_clip_usd'] == configured and size['clip_cap_usd'] == expected
    assert size['applied_clip_usd'] == expected and size['factor'] == 1.
    assert size['sample_n'] == (60 if mode == 'positive' else 0)
    assert 'outside-window' not in size['sample_order_ids']


@pytest.mark.parametrize('count,expected', [(6, 20.), (12, 15.), (20, 15.)])
def test_omo_clip_bounds_extreme_loss_with_sample_confidence(tmp_path, count, expected):
    r = Rig(tmp_path, book_id='omo-1')
    for i in range(count):
        _seed_omo_outcome(r, f'loss-{i}', NOW - 86400 + i, gross=0.)
    r.request()
    assert _try_omo_entry(r) == 'filled'
    assert r.q("SELECT spend_usd FROM orders WHERE order_id='req1'") == [(expected,)]


def test_omo_sample_limit_counts_usable_closes(tmp_path):
    r = Rig(tmp_path, book_id='omo-1')
    yesterday = NOW - 86400
    for i in range(12):
        _seed_omo_outcome(r, f'loss-{i}', yesterday + i, gross=0.)
    for i in range(60):
        _seed_omo_outcome(r, f'malformed-{i}', yesterday + 100 + i, costs='invalid')
    r.request()
    assert _try_omo_entry(r) == 'filled'
    [(spend, raw)] = r.q("SELECT spend_usd,fill_proof FROM orders WHERE order_id='req1'")
    assert spend == 15.
    sizing = json.loads(raw)['sizing']
    assert sizing['sample_n'] == 12 and sizing['skipped_invalid'] == 60


def test_omo_unresolved_scan_limit_does_not_imply_cold_start(tmp_path):
    r = Rig(tmp_path, book_id='omo-1')
    yesterday = NOW - 86400
    with sqlite3.connect(r.cfg['ledger_db']) as conn:
        conn.executemany('''INSERT INTO orders(order_id,book_id,epoch_id,mint,state,requested_at,filled_at,closed_at,
                                              spend_usd,exit_usd,costs_usd)
                            VALUES (?,'omo-1','ep',?,'closed',?,?,?,25.,20.,'invalid')''',
                         [(f'malformed-{i}', MINT, yesterday + i, yesterday + i, yesterday + i) for i in range(601)])
    r.request()
    assert _try_omo_entry(r) == 'deferred:omo_sizing_unavailable'
    assert not r.q("SELECT 1 FROM orders WHERE order_id='req1'")


@pytest.mark.parametrize('book,expected', [('omo-1', 'filled'), ('ep', 'deferred:daily_loss_halted')])
def test_omo_daily_loss_precheck_uses_only_settlements_as_of_fill(tmp_path, book, expected):
    r = Rig(tmp_path, book_id=book)
    _seed_omo_outcome(r, 'future-loss', NOW + 5, book=book, spend=100., gross=0., costs=1., cash=(-101., 0.))
    r.request()
    assert _try_omo_entry(r) == expected
    if book == 'omo-1':
        [(spend, raw)] = r.q("SELECT spend_usd,fill_proof FROM orders WHERE order_id='req1'")
        assert spend == 25.
        assert json.loads(raw)['sizing']['realized_today_usd'] == 0.


def test_omo_loss_precheck_defers_when_a_current_close_has_a_future_cashflow(tmp_path):
    r = Rig(tmp_path, book_id='omo-1')
    _seed_omo_outcome(r, 'late-settlement', NOW - 5, spend=100., gross=0., costs=1., cash=(-101., 0.))
    with sqlite3.connect(r.cfg['ledger_db']) as conn:
        conn.execute("UPDATE cashflows SET at=? WHERE order_id='late-settlement' AND kind='exit'", (NOW + 5,))
    r.request()
    assert _try_omo_entry(r) == 'deferred:omo_sizing_unavailable'
    assert not r.q("SELECT 1 FROM orders WHERE order_id='req1'")


def test_omo_locked_sizing_preserves_daily_halt_if_a_close_arrived_during_quote(tmp_path, monkeypatch):
    r = Rig(tmp_path, book_id='omo-1')
    quote = r.f.quote

    def with_settlement(*args):
        _seed_omo_outcome(r, 'todays-close', NOW - 1, spend=100., gross=1., costs=1., cash=(-101., 1.))
        return quote(*args)

    monkeypatch.setattr(r.f, 'quote', with_settlement)
    r.request()
    assert _try_omo_entry(r) == 'deferred:daily_loss_halted'
    assert not r.q("SELECT 1 FROM orders WHERE order_id='req1'")


@pytest.mark.parametrize('loss,expected', [(95., 4.95), (99.995, None)])
def test_omo_daily_allowance_includes_the_entry_fee_and_rounds_down(tmp_path, loss, expected):
    r = Rig(tmp_path, book_id='omo-1')
    _seed_omo_outcome(r, 'todays-close', NOW - 10, spend=100., gross=101. - loss, costs=1., cash=(-101., 101. - loss))
    _seed_omo_outcome(r, 'future-win', NOW + 30, gross=200., cash=(-25.25, 199.))
    _seed_omo_outcome(r, 'voided-win', NOW - 15, gross=200., cash=(-25.25, 199.), voided_at=NOW - 2)
    _seed_omo_outcome(r, 'other-win', NOW - 20, book='scalp-1', gross=200., cash=(-25.25, 199.))
    r.request()
    result = _try_omo_entry(r)
    if expected is None:
        assert result == 'deferred:omo_daily_loss_capacity'
        assert r.q("SELECT reason FROM fill_attempts WHERE request_id='req1'") == [('omo_daily_loss_capacity',)]
        assert not r.q("SELECT 1 FROM orders WHERE order_id='req1'")
    else:
        assert result == 'filled'
        [(spend, fee, proof)] = r.q("SELECT spend_usd,costs_usd,fill_proof FROM orders WHERE order_id='req1'")
        assert spend == expected and spend + fee <= 100. - loss
        assert fee == pytest.approx(.0495)
        size = json.loads(proof)['sizing']
        assert size['realized_today_usd'] == -loss and size['daily_loss_remaining_usd'] == 100. - loss


@pytest.mark.parametrize('table,column', [('orders', 'spend_usd'), ('cashflows', 'usd')])
def test_omo_calibration_read_failure_defers_without_an_order(tmp_path, table, column):
    r = Rig(tmp_path, book_id='omo-1')
    r.request()

    def authorize(action, relation, field, _database, _trigger):
        if action == sqlite3.SQLITE_READ and (relation, field) == (table, column):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    r.f.ledger.set_authorizer(authorize)
    try:
        result = _try_omo_entry(r)
    finally:
        r.f.ledger.set_authorizer(None)
    assert result == 'deferred:omo_sizing_unavailable'
    assert not r.q("SELECT 1 FROM orders WHERE order_id='req1'")


def test_omo_missing_current_day_cashflows_defers_without_assuming_loss_capacity(tmp_path):
    r = Rig(tmp_path, book_id='omo-1')
    _seed_omo_outcome(r, 'todays-close', NOW - 10, gross=0.)
    r.request()
    assert _try_omo_entry(r) == 'deferred:omo_sizing_unavailable'
    assert not r.q("SELECT 1 FROM orders WHERE order_id='req1'")


def test_omo_sizes_and_records_entry_under_one_ledger_transaction(tmp_path):
    r = Rig(tmp_path, book_id='omo-1')
    r.request()
    r.f.ledger.execute('PRAGMA busy_timeout=0')
    with sqlite3.connect(r.cfg['ledger_db']) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            _try_omo_entry(r)
        assert not r.q("SELECT 1 FROM orders WHERE order_id='req1'")
        assert not r.q("SELECT 1 FROM request_outcomes WHERE request_id='req1'")
    statements = []
    r.f.ledger.set_trace_callback(statements.append)
    assert _try_omo_entry(r) == 'filled'
    r.f.ledger.set_trace_callback(None)
    assert statements.count('BEGIN IMMEDIATE') == statements.count('COMMIT') == 1
    sample = [i for i, sql in enumerate(statements) if 'SELECT order_id,filled_at,closed_at,spend_usd' in sql]
    orders = [i for i, sql in enumerate(statements) if 'INSERT INTO orders' in sql]
    assert sample and orders and statements.index('BEGIN IMMEDIATE') < sample[0] < orders[0] < statements.index('COMMIT')


@pytest.mark.parametrize('guard,reason', [('open', 'max_concurrent'), ('loss', 'daily_loss_halted'),
                                         ('seal', 'seal_missing'), ('liquidity', 'rug_rail:liquidity_usd')])
def test_omo_sizing_keeps_existing_entry_guards(tmp_path, guard, reason):
    pol = dict(POLICY)
    if guard == 'open':
        pol['max_concurrent'] = 0
    elif guard == 'seal':
        pol['omo'] = dict(since=NOW - 20, seal=True, gate=True)
    elif guard == 'liquidity':
        pol['rug_rails'] = dict(holders_min=None, liquidity_usd_min=150000.)
    r = Rig(tmp_path, pol, book_id='omo-1')
    if guard == 'loss':
        _seed_omo_outcome(r, 'todays-close', NOW - 10, spend=100., gross=1., costs=1., cash=(-101., 1.))
    r.request(rug=SEEN)
    result = _try_omo_entry(r)
    if guard in ('seal', 'liquidity'):
        assert result == 'refused' and r.q("SELECT reason FROM request_outcomes WHERE request_id='req1'") == [(reason,)]
    else:
        assert result == 'deferred:' + reason and r.market.calls == 0
    assert not r.q("SELECT 1 FROM orders WHERE order_id='req1'")


def test_another_book_keeps_its_configured_clip(tmp_path):
    r = Rig(tmp_path, dict(POLICY, clip_usd=40.))
    _seed_omo_outcome(r, 'loss', NOW - 86400, book='ep', gross=0.)
    r.request()
    assert _try_omo_entry(r) == 'filled'
    [(spend, proof)] = r.q("SELECT spend_usd,fill_proof FROM orders WHERE order_id='req1'")
    assert spend == 40. and 'sizing' not in json.loads(proof)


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


def test_bound_omo_exit_closes_normally_at_the_next_priced_tick(tmp_path):
    r = Rig(tmp_path, book_id='omo-1')
    r.request()
    assert r.tick()['results'][0] == 'filled'
    [(filled_at,)] = r.q('SELECT filled_at FROM orders')
    r.request('exit', rid='x1', order_id='req1', expected_position=dict(
        filled_at=filled_at, mint=MINT, pool=POOL, network='solana'))
    r.tick()
    r.tick()
    [(state, reason, proceeds)] = r.q('SELECT state,exit_reason,exit_usd FROM orders')
    assert (state, reason) == ('closed', 'requested:because') and proceeds > 0
    assert r.q("SELECT outcome FROM request_outcomes WHERE request_id='x1'") == [('accepted',)]
    assert r.q("SELECT COUNT(*) FROM cashflows WHERE kind='exit'") == [(1,)]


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


def test_only_investor_can_freeze_zero_unpriced_writeoff():
    explicit_zero = dict(POLICY, unpriced_writeoff_s=0)
    assert F.pol_of(explicit_zero, {})['unpriced_writeoff_s'] == F.DEFAULTS['unpriced_writeoff_s']
    ordinary = F.pol_of(explicit_zero, {}, book_id='ordinary-paper')
    investor = F.pol_of(explicit_zero, {}, book_id='omo-invest')
    assert ordinary['unpriced_writeoff_s'] == F.DEFAULTS['unpriced_writeoff_s']
    assert 'unpriced_writeoff_s' in ordinary['defaulted']
    assert investor['unpriced_writeoff_s'] == 0
    assert 'unpriced_writeoff_s' not in investor['defaulted']


def test_ordinary_order_with_frozen_zero_uses_the_default_writeoff_window(tmp_path):
    r = Rig(tmp_path, dict(POLICY, max_hold_s=0.), book_id='ordinary-paper')
    r.request()
    assert r.tick(1.)['results'] == ['filled', 'marked']
    with sqlite3.connect(r.cfg['ledger_db']) as conn:
        conn.execute("UPDATE orders SET policy_json=json_set(policy_json,'$.unpriced_writeoff_s',0)")
    r.market.status = 503
    default_interval = F.DEFAULTS['unpriced_writeoff_s']
    assert r.tick(default_interval - 1)['results'] == ['unpriced']
    assert r.q('SELECT state FROM orders') == [('open',)]
    assert r.tick(1.)['results'] == ['closed:written_off_unpriced']
    [(state, kind, proceeds, proof)] = r.q('SELECT state,exit_fill_kind,exit_usd,exit_proof FROM orders')
    assert (state, kind, proceeds) == ('closed', 'write_off', 0.)
    assert json.loads(proof)['unpriced_writeoff_s'] == default_interval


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


def test_a_pulled_pool_exits_but_an_ordinary_sell_off_does_not():
    from sniper_office.desk import filler as FL
    proof = json.dumps(dict(liquidity_usd=80000.))
    pol = dict(liq_pull_pct=80.)
    assert FL.liquidity_pulled(pol, proof, dict(liquidity_usd=56000.)) is None          # -30%: what a 50% price drop does to a constant-product pool
    assert FL.liquidity_pulled(pol, proof, dict(liquidity_usd=9000.)) == 'liquidity_pull'
    assert FL.liquidity_pulled({}, proof, dict(liquidity_usd=1.)) is None              # off unless the book sets it
    assert FL.liquidity_pulled(pol, proof, dict(liquidity_usd=None)) is None and FL.liquidity_pulled(pol, '{}', dict(liquidity_usd=1.)) is None


def test_liquidity_pull_closes_the_position_at_the_current_quote(tmp_path):
    r = Rig(tmp_path, dict(POLICY, liq_pull_pct=80.))
    r.request()
    r.tick()
    r.market.liq = 15000.   # 85% of the pool pulled, price unchanged
    r.tick()
    assert r.q('SELECT state,exit_reason FROM orders') == [('closed', 'liquidity_pull')]
