"""Investor's sealed paper entries and frozen position policy."""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

import pytest

from sniper_office.desk import candidate_tickets as T, filler as F, omo as OMO, paper as P
from test_desk_plugin import NOW, desk, seat, write_json
from test_filler import POLICY, Rig
from test_rug_rails import PLAN, j


BOOK, CONTROL = 'omo-invest', 'control-book'
ROLE = 'omo_investor'
FIXTURE = Path(__file__).with_name('fixtures') / 'book_policy_omo_invest.json'
MINT, POOL, CONTROL_POOL = ('0x' + char * 40 for char in ('1', '2', '3'))


def policy():
    return json.loads(FIXTURE.read_text())['policy']


def test_invest_policy_has_no_price_exits():
    active = policy()
    frozen = F.pol_of(active, {})
    assert OMO.exit_profile(active) == {'enabled': False}
    assert all(F.rail(frozen, 1., 100., 1000., mark, 30 * 86400.) is None for mark in (0., 30., 100., 1000.))
    assert active['omo'] == {'since': 0, 'gate': False, 'seal': True, 'exit': False}
    assert active['unpriced_writeoff_s'] == 0
    for invalid in (None, -1):
        fallback = F.pol_of(active | {'unpriced_writeoff_s': invalid}, {})
        assert fallback['unpriced_writeoff_s'] == F.DEFAULTS['unpriced_writeoff_s']
        assert 'unpriced_writeoff_s' in fallback['defaulted']


def test_invest_policy_rug_rails_match_archived_omo_1():
    archived = FIXTURE.parents[3] / 'config' / 'book_policy_omo.example.json'
    former = json.loads(archived.read_text())['policy']
    active = policy()
    retained = ('rug_rails', 'rug_rails_advisory', 'omo_newborn_fade', 'fee_bps', 'slippage_bps',
                'fill_model_version', 'max_impact_bps', 'mark_max_age_s', 'entry_timeout_s')
    assert {key: active[key] for key in retained} == {key: former[key] for key in retained}
    assert active['clip_usd'] == 100.
    assert active['max_concurrent'] is active['daily_loss_usd'] is None


def test_invest_source_writes_an_exact_ticket_without_pipeline(tmp_path, monkeypatch):
    config = write_json(tmp_path / 'network_feed.json', dict(book_policy=str(FIXTURE), networks=[dict(id='bsc', gecko='bsc')]))
    snapshot = dict(pair=POOL, price_usd=.01, liquidity_usd=30000., market_cap_usd=80000.,
                    volume_usd={'h24': 60000.}, pair_created_at_ms=(NOW - 3600) * 1000)
    calls = []

    def read_pair(**request):
        calls.append(request)
        return snapshot, NOW, None

    scanner = T.network_feed.Scanner
    monkeypatch.setattr(T.network_feed, 'Scanner', lambda *args, **kwargs: scanner(
        *args, pair_reader=read_pair, holder_reader=lambda *args: {'status': 'unknown'}, **kwargs))
    monkeypatch.setattr(T.market, 'net', lambda: object())
    monkeypatch.setattr(T.feed, 'public_presence', lambda *args, **kwargs: {})
    monkeypatch.setattr(T.CW, 'entry_checks', lambda *args: dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None)))
    monkeypatch.setattr(T.network_feed.evm_sell, 'probe', lambda *args: dict(status='pass', round_trip_loss_pct=2.))
    cfg = dict(desk_db=str(tmp_path / 'desk.db'), network_feed_config=config, book_policy=str(FIXTURE), ledger_epoch=BOOK)
    writer = T.TicketWriter(cfg, clock=lambda: NOW)
    ticket, result, reason = writer.ticket_for_pair('bsc', MINT, POOL, 'omo_invest', NOW)
    assert (result, reason) == ('PASS', 'network_hard_filter_pass')
    assert T.SOURCES == frozenset({'omo_screen', 'j7', 'omo_invest'})
    assert ticket.startswith('omo:omo_invest:')
    assert writer.ticket_for_pair('bsc', MINT, POOL, 'omo_invest', NOW) == (ticket, result, reason)
    assert calls == [dict(chain='bsc', mint=MINT, pool=POOL)]
    with closing(sqlite3.connect(cfg['desk_db'])) as conn:
        stage, recorded_pool, raw = conn.execute(
            'SELECT stage,pool,inputs_json FROM desk_tickets WHERE ticket_id=?', (ticket,)).fetchone()
    assert (stage, recorded_pool) == ('hard_filter', POOL)
    evidence = json.loads(raw)['evidence']
    assert evidence['discovery']['source'] == 'omo_invest'
    assert {row['reason'] for row in evidence['would_block']} == {
        'would_block:rug_check_unknown:top10_pct', 'would_block:rug_check_unknown:holders',
    }


class MarketQuotes:
    def __init__(self):
        self.pairs = {}
        self.status = 200
        self.pools_read = []

    def __call__(self, url):
        prefix = 'https://api.dexscreener.com/latest/dex/pairs/bsc/'
        assert url.startswith(prefix), url
        pool = url.removeprefix(prefix)
        assert any(pool == key[1] for key in self.pairs), pool
        self.pools_read.append(pool)
        if self.status != 200:
            return self.status, None
        return 200, {'pairs': [dict(chainId='bsc', pairAddress=pair, baseToken=dict(address=mint),
                                    priceUsd=str(price), liquidity=dict(usd=liquidity))
                               for (mint, pair), (price, liquidity) in self.pairs.items()]}


class InvestorRig(Rig):
    def start(self):
        self.cfg['books'][0]['capital_usd'] = 1_000_000.
        self.cfg['seal_db'] = str(self.tmp / 'seals.db')
        return super().start()


def books(tmp_path, monkeypatch, *, two=False, binding_only=False):
    if binding_only:
        from sniper_office.desk import investor as I

        monkeypatch.setattr(I, 'queue_thesis_refusal', lambda *_: None)
    rig = InvestorRig(tmp_path, policy(), book_id=BOOK)
    rig.market = MarketQuotes()
    desk_db = desk(tmp_path / 'desk.db', [])
    state = dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None))
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *args: state)

    def no_market_refresh(**request):
        pytest.fail(f'fresh fixture ticket unexpectedly refreshed: {request}')

    monkeypatch.setattr(P.M, 'read_pair', no_market_refresh)
    investor = seat(tmp_path, monkeypatch, role=ROLE, cfg=dict(
        rig.cfg, desk_db=desk_db, ledger_epoch=BOOK, review_gate=False, omo_pipeline_db=str(tmp_path / 'invest.db'),
    ))
    rig.cfg['books'][0]['actor_ids'] = [investor.actor]
    investor.clock = lambda: rig.now
    control = None
    if two:
        other_policy = write_json(tmp_path / 'control_policy.json', dict(policy=POLICY))
        control_cfg = dict(rig.cfg, book_policy=other_policy, desk_db=desk_db, ledger_epoch=CONTROL, review_gate=False)
        control = seat(tmp_path, monkeypatch, role='judge_gpt', cfg=control_cfg)
        control.clock = lambda: rig.now
        rig.cfg['books'].append(dict(book_id=CONTROL, actor_ids=[control.actor], capital_usd=1000., book_policy=other_policy))
    rig.f.ledger.close()
    rig.f = rig.start()
    return rig, investor, control


def add_ticket(tools, rid, at, *, mint=MINT, pool=POOL, liquidity=100000.):
    market = dict(pair=pool, fetched_at=at, pair_created_at_ms=(at - 4000.) * 1000., liquidity_usd=liquidity,
                  market_cap_usd=80000., volume_usd={'h24': 8000.})
    checks = dict(holders=dict(holder_count=300, holder_count_at=at, top10_pct=8., top10_incl_pool_pct=25.),
                  sell_probe=dict(status='pass', round_trip_loss_pct=1.))
    ts = datetime.fromtimestamp(at, timezone.utc).isoformat()
    with closing(sqlite3.connect(tools.cfg['desk_db'])) as conn, conn:
        conn.execute("""INSERT INTO desk_tickets(ticket_id,network_id,mint,pool,ts,inputs_json,stage,verdict)
                        VALUES(?,'bsc',?,?,?,?,'hard_filter','PASS')""",
                     (rid, mint, pool, ts, json.dumps(dict(evidence=dict(market=market, checks=checks)))))


def reserve(tools, *, now, thesis_seq=1, mint=MINT, pool=POOL, ticket_id=None, order_id=None,
            position=None, key=None, ttl_s=60):
    from sniper_office.services import invest_auth as IA

    op = 'buy' if order_id is None else 'sell'
    basis = dict(strategy='investment', material_supporting_claims=['C1'],
                 bull_at=dict(implied_token_price=2., mcap_usd=200000.), thesis_seq=thesis_seq)
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as conn:
        return IA.reserve(conn, idempotency_key=key or ticket_id or f'exit-{thesis_seq}', op=op,
                          now=now, ttl_s=ttl_s, recheck=lambda conn, now: None, actor_id=tools.actor,
                          epoch_id=tools.epoch, incarnation=tools.incarnation, book_id=BOOK,
                          network='bsc', mint=mint, pool=pool, ticket_id=ticket_id,
                          order_id=order_id, position=position, thesis_seq=thesis_seq,
                          strategy='investment', basis=basis if op == 'buy' else None)


def reconcile(tools, now):
    from sniper_office.services import invest_auth as IA

    if not Path(tools.cfg['omo_pipeline_db']).exists():
        return None
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as journal, \
            closing(P.ro(tools.db_path)) as office, closing(P.ro(tools.cfg['ledger_db'])) as ledger:
        return IA.reconcile(journal, office, ledger, now)


def place(tools, rid, at, *, mint=MINT, pool=POOL, thesis_seq=1):
    add_ticket(tools, rid, at, mint=mint, pool=pool)
    if P.book_id(tools) != BOOK:
        return j(P.paper_order(tools, rid, **PLAN))
    reconcile(tools, at)
    decision = reserve(tools, now=at, ticket_id=rid, mint=mint, pool=pool, thesis_seq=thesis_seq)
    assert decision['state'] == 'reserved', decision
    return j(P._paper_order(tools, rid, **PLAN, invest_auth=decision['decision_id']))


def test_frozen_zero_writeoff_never_closes(tmp_path, monkeypatch):
    rig, investor, _ = books(tmp_path, monkeypatch, binding_only=True)
    rig.market.pairs = {(MINT, POOL): (1.0, 100000.)}
    order = place(investor, 'first', rig.now)
    assert order['state'] == 'queued', order
    assert rig.tick(1.)['results'] == ['filled', 'marked']
    rig.market.status = 503
    rig.f.ledger.close()
    write_json(Path(rig.cfg['book_policy']), dict(policy=policy() | {'unpriced_writeoff_s': 60}))
    rig.f = rig.start()
    duration = 30 * 86400.
    write_json(Path(rig.cfg['clock_file']), dict(offset_s=0., at=rig.now + duration))
    assert rig.tick(duration)['results'] == ['unpriced']
    [(state, frozen)] = rig.q('SELECT state,policy_json FROM orders WHERE order_id=?', order['request_id'])
    assert state == 'open'
    assert json.loads(frozen)['unpriced_writeoff_s'] == 0
    assert 'unpriced_writeoff_s' not in json.loads(frozen)['defaulted']
    assert rig.q('SELECT kind FROM cashflows WHERE order_id=?', order['request_id']) == [('entry',)]
    assert rig.q('SELECT price_usd,reason FROM marks WHERE order_id=? ORDER BY id DESC LIMIT 1', order['request_id']) == [
        (None, 'provider_unavailable'),
    ]


@pytest.mark.parametrize('investor_first', [False, True])
def test_second_entry_same_coin_refused_other_book_unaffected(tmp_path, monkeypatch, investor_first):
    rig, investor, control = books(tmp_path, monkeypatch, two=True, binding_only=True)
    rig.market.pairs = {(MINT, POOL): (1.0, 100000.)}
    index = "SELECT sql FROM sqlite_master WHERE name='desk_paper_requests_coin'"
    with closing(sqlite3.connect(investor.db_path)) as conn:
        assert 'actor_id' not in conn.execute(index).fetchone()[0]
    first, second = (investor, control) if investor_first else (control, investor)
    assert place(first, 'first', rig.now)['state'] == 'queued'
    assert 'filled' in rig.tick(1.)['results']
    assert place(second, 'other-book', rig.now)['state'] == 'queued'
    assert 'filled' in rig.tick(1.)['results']
    rejected = place(investor, 'duplicate', rig.now, thesis_seq=2)
    assert (rejected['state'], rejected['reason']) == ('duplicate', 'coin_already_ordered')
    assert rig.q('SELECT book_id,mint,state FROM orders ORDER BY book_id') == [(CONTROL, MINT, 'open'), (BOOK, MINT, 'open')]
    with closing(sqlite3.connect(investor.db_path)) as conn:
        assert 'actor_id' in conn.execute(index).fetchone()[0]
        assert conn.execute('SELECT count(*) FROM desk_paper_requests').fetchone() == (2,)


def test_capital_never_censors_at_1m(tmp_path, monkeypatch):
    rig, investor, _ = books(tmp_path, monkeypatch, binding_only=True)
    for index in range(1, 12):
        mint, pool = f'0x{index:040x}', f'0x{index + 100:040x}'
        rig.market.pairs[mint, pool] = (1.0, 100000.)
        queued = place(investor, f'order-{index}', rig.now, mint=mint, pool=pool)
        assert queued['state'] == 'queued', queued
    assert rig.tick(1.)['results'].count('filled') == 11
    assert rig.q("SELECT count(*),sum(spend_usd),sum(costs_usd) FROM orders WHERE book_id=? AND state='open'", BOOK) == [
        (11, 1100., 11.),
    ]
    assert rig.q('SELECT outcome,reason,count(*) FROM request_outcomes GROUP BY outcome,reason') == [('filled', None, 11)]
    assert rig.f.cash(BOOK) == 1_000_000. - 1111.


def test_two_books_different_pools_marked_by_own_pool(tmp_path, monkeypatch):
    rig, investor, control = books(tmp_path, monkeypatch, two=True, binding_only=True)
    rig.market.pairs = {(MINT, POOL): (2.5, 100000.), (MINT, CONTROL_POOL): (3.25, 200000.)}
    assert place(control, 'control', rig.now, pool=CONTROL_POOL)['state'] == 'queued'
    assert place(investor, 'investor', rig.now)['state'] == 'queued'
    assert rig.tick(1.)['results'] == ['filled', 'filled', 'marked', 'marked']
    # Each provider response offers both pools, with deeper liquidity in the control pool.
    assert rig.q('''SELECT o.book_id,o.pool,m.price_usd FROM orders o JOIN marks m USING(order_id)
                    ORDER BY o.book_id''') == [(CONTROL, CONTROL_POOL, 3.25), (BOOK, POOL, 2.5)]
    assert sorted(rig.market.pools_read) == sorted([POOL, POOL, CONTROL_POOL, CONTROL_POOL])


def test_pricing_states(tmp_path):
    from sniper_office.desk.investor import pricing_state

    rows = [('fresh', NOW - 10., 5.), ('stale', NOW - 400., 5.), ('stale', NOW + 1., 8.),
            ('failed', NOW - 10., 5.), ('failed', NOW - 1., None), ('unpriced', NOW - 1., None),
            ('tied', NOW - 10., 5.), ('tied', NOW - 10., None), ('future', NOW + 1., 8.)]
    with closing(F.open_ledger(tmp_path / 'prices.db')) as conn, conn:
        conn.executemany('INSERT INTO marks(order_id,at,price_usd) VALUES(?,?,?)', rows)
        assert pricing_state(conn, 'fresh', NOW) == 'priced'
        assert pricing_state(conn, 'fresh', NOW, max_age_s=9.) == 'stale_price'
        assert pricing_state(conn, 'stale', NOW) == 'stale_price'
        assert pricing_state(conn, 'failed', NOW) == 'stale_price'
        assert pricing_state(conn, 'tied', NOW) == 'stale_price'
        assert pricing_state(conn, 'unpriced', NOW) == 'unpriced'
        assert pricing_state(conn, 'absent', NOW) == 'unpriced'
        assert pricing_state(conn, 'future', NOW) == 'unpriced'
