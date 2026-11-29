from contextlib import closing
import sqlite3

import pytest

from sniper_office.desk import filler, invest_scorecard as S
from sniper_office.services import invest_ingest as I, invest_queue as Q
from test_desk_plugin import call
from test_investor_tools import office, seed_thesis


NOW = 100_000.
BOOK = 'omo-invest'
MINT = 'A' * 32
POOL = 'B' * 32


@pytest.fixture
def databases():
    with closing(sqlite3.connect(':memory:', isolation_level=None)) as ledger, closing(sqlite3.connect(':memory:', isolation_level=None)) as journal:
        ledger.executescript(filler.SCHEMA)
        journal.execute('''CREATE TABLE invest_position_basis(order_id TEXT NOT NULL,seq INTEGER NOT NULL,at REAL NOT NULL,
                           strategy TEXT NOT NULL,material_supporting_claims TEXT,bull_at TEXT,thesis_seq INTEGER,
                           reason TEXT,PRIMARY KEY(order_id,seq))''')
        yield ledger, journal


def order(ledger, order_id, *, book=BOOK, fill=NOW-100, close=None, spend=100., entry_fee=1.,
          net_exit=100., exit_fee=1., voided=None, cashflows=True):
    ledger.execute("""INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,
                      requested_at,filled_at,closed_at,spend_usd,exit_usd,costs_usd,entry_price_usd,voided_at)
                      VALUES(?,?,'epoch','solana',?,?,?,?,?,?,?,?,?,1,?)""",
                   (order_id, book, MINT, POOL, 'open' if close is None else 'closed', fill-1, fill, close, spend,
                    None if close is None else net_exit+exit_fee, entry_fee if close is None else entry_fee+exit_fee, voided))
    if cashflows:
        ledger.execute("INSERT INTO cashflows(order_id,kind,at,usd) VALUES(?,'entry',?,?)",
                       (order_id, fill, -(spend+entry_fee)))
        if close is not None:
            ledger.execute("INSERT INTO cashflows(order_id,kind,at,usd) VALUES(?,'exit',?,?)",
                           (order_id, close, net_exit))


def mark(ledger, order_id, at, value, *, price=1., reason=None):
    ledger.execute('INSERT INTO marks(order_id,at,price_usd,value_usd,reason) VALUES(?,?,?,?,?)',
                   (order_id, at, price, value, reason))


def basis(journal, order_id, seq, at, strategy):
    journal.execute("INSERT INTO invest_position_basis VALUES(?,?,?,?,'[]','{}',?,'fixture')",
                    (order_id, seq, at, strategy, seq))


def test_pnl_uses_net_mark_without_double_fee(databases):
    ledger, journal = databases
    order(ledger, 'a')
    mark(ledger, 'a', NOW-10, 70.)
    report = S.scorecard(ledger, journal, now=NOW)
    assert report['state'] == 'known'
    assert report['deployed_usd'] == report['open_cost_usd'] == 101.
    assert report['marked_pnl_usd'] == -31.
    assert report['stale_pnl_usd'] == report['realized_pnl_usd'] == report['unpriced_cost_usd'] == 0.
    assert report['fees_usd'] == 1.
    assert report['zero_valuation_pnl_usd'] == -101.
    assert report['return_on_deployed_pct'] == pytest.approx(-31/101*100.)


def test_peak_concurrent_exposure_exact(databases):
    ledger, journal = databases
    order(ledger, 'closed', fill=NOW-90, close=NOW-40, spend=100, entry_fee=1, net_exit=123, exit_fee=2)
    order(ledger, 'same-edge', fill=NOW-40, spend=200, entry_fee=2)
    order(ledger, 'overlap', fill=NOW-45, close=NOW-20, spend=50, entry_fee=.5, net_exit=40, exit_fee=1)
    order(ledger, 'instant', fill=NOW-40, close=NOW-40, spend=500, entry_fee=1, net_exit=510, exit_fee=2)
    order(ledger, 'foreign-book', book='omo-1', spend=1_000_000)
    report = S.scorecard(ledger, journal, now=NOW)
    assert report['deployed_usd'] == 854.5
    assert report['peak_concurrent_exposure_usd'] == 252.5
    assert report['open_cost_usd'] == 202.
    assert report['realized_pnl_usd'] == 20.5
    assert report['fees_usd'] == 9.5
    assert report['unpriced_cost_usd'] == 202.
    assert report['zero_valuation_pnl_usd'] == -181.5


def test_voided_orders_excluded_by_default(databases):
    ledger, journal = databases
    order(ledger, 'live')
    order(ledger, 'void-open', spend=1000, voided=NOW-5)
    order(ledger, 'void-closed', spend=3000, close=NOW-10, voided=NOW-5, net_exit=3100)
    assert S.scorecard(ledger, journal, now=NOW)['deployed_usd'] == 101.
    assert S.scorecard(ledger, journal, now=NOW, include_voided=True)['deployed_usd'] == 4103.
    assert S.scorecard(ledger, journal, now=NOW, include_voided=True)['realized_pnl_usd'] == 99.


def test_strategy_at_fill_vs_current(databases):
    ledger, journal = databases
    order(ledger, 'changed', fill=NOW-70)
    order(ledger, 'unchanged', fill=NOW-60, spend=200)
    order(ledger, 'not-reconciled', fill=NOW-50, spend=500)
    basis(journal, 'changed', 1, NOW-70, 'trade')
    basis(journal, 'changed', 2, NOW-25, 'investment')
    basis(journal, 'changed', 3, NOW+1, 'trade')
    basis(journal, 'unchanged', 1, NOW-60, 'trade')
    report = S.scorecard(ledger, journal, now=NOW)
    assert {k: v['deployed_usd'] for k, v in report['by_strategy_at_fill'].items()} == {'trade': 302., 'unknown': 501.}
    assert {k: v['deployed_usd'] for k, v in report['by_strategy_current'].items()} == {
        'investment': 101., 'trade': 201., 'unknown': 501.}
    assert report['by_strategy_current']['investment']['zero_valuation_pnl_usd'] == -101.


def test_stale_unpriced_and_exact_own_pool_mark_gaps(databases):
    ledger, journal = databases
    for ident in ('stale-age', 'stale-newer-error', 'unpriced', 'fresh'):
        order(ledger, ident, fill=NOW-8000)
    order(ledger, 'foreign', book='omo-1', fill=NOW-8000)
    mark(ledger, 'stale-age', NOW-4000, 70)
    mark(ledger, 'stale-newer-error', NOW-12, 90)
    mark(ledger, 'stale-newer-error', NOW-6, None, price=None, reason='provider_unavailable')
    mark(ledger, 'unpriced', NOW-5, float('inf'))
    mark(ledger, 'unpriced', NOW-9000, 999)
    mark(ledger, 'fresh', NOW-25, 120)
    mark(ledger, 'fresh', NOW+5, 999)
    mark(ledger, 'foreign', NOW-5, 900)
    ledger.execute('PRAGMA query_only=ON')
    journal.execute('PRAGMA query_only=ON')

    report = S.scorecard(ledger, journal, now=NOW)
    assert report['marked_pnl_usd'] == 19.
    assert report['stale_pnl_usd'] == -42.
    assert report['unpriced_cost_usd'] == 101.
    assert report['zero_valuation_pnl_usd'] == -404.
    assert report['return_on_deployed_pct'] == pytest.approx((19-42-101)/404*100.)
    assert report['pricing_counts'] == {'priced': 1, 'stale_price': 2, 'unpriced': 1}
    assert report['mark_gaps'] == [
        I.own_pool_mark_gap(ledger, dict(order_id=ident, state='open', pool=POOL, filled_at=NOW-8000), NOW)
        for ident in ('stale-age', 'unpriced')
    ]
    assert not ledger.in_transaction and not journal.in_transaction


def test_as_of_cutoff_does_not_include_future_fill_close_fee_or_mark(databases):
    ledger, journal = databases
    order(ledger, 'close-after', fill=NOW-50, close=NOW+1, exit_fee=3, net_exit=110)
    mark(ledger, 'close-after', NOW-20, 70)
    order(ledger, 'fill-after', fill=NOW+1, spend=1000)
    report = S.scorecard(ledger, journal, now=NOW)
    assert (report['deployed_usd'], report['open_cost_usd'], report['fees_usd']) == (101., 101., 1.)
    assert report['realized_pnl_usd'] == 0.
    assert report['marked_pnl_usd'] == -31.


def test_unpinned_order_cannot_claim_an_exact_pool_mark(databases):
    ledger, journal = databases
    order(ledger, 'untied')
    ledger.execute("UPDATE orders SET pool=NULL WHERE order_id='untied'")
    mark(ledger, 'untied', NOW-5, 500)
    report = S.scorecard(ledger, journal, now=NOW)
    assert report['marked_pnl_usd'] == 0.
    assert report['unpriced_cost_usd'] == 101.
    assert report['return_on_deployed_pct'] == -100.


def test_queue_stats_and_empty_book_return(databases):
    ledger, journal = databases
    assert Q.advance_cursor(journal, 'j7', 7, now=NOW-5)
    Q.enqueue(journal, source_key='review:fixture', kind='held_review', priority=2, tier='health_check',
              network='solana', mint=MINT, now=NOW-2)
    report = S.scorecard(ledger, journal, now=NOW)
    assert report['state'] == 'known'
    assert report['deployed_usd'] == 0.
    assert report['return_on_deployed_pct'] is None
    assert report['queue'] == Q.stats(journal, NOW)
    assert report['queue']['pending'] == 1
    assert report['queue']['ingest_lag_s'] == 5.


def test_investor_scorecard_is_exposed_through_the_book_tool(office):
    rig, tools, control = office
    seed_thesis(rig, tools)
    error, report = call(tools, 'invest_scorecard')
    assert not error and report['book'] == BOOK and report['deployed_usd'] == 0
    assert report['queue']['pending'] == 0
    assert call(control, 'invest_scorecard') == (True, 'unknown_tool')


def test_missing_cost_basis_is_unknown_and_legacy_void_columns_optional(databases):
    ledger, journal = databases
    ledger.execute('ALTER TABLE orders DROP COLUMN voided_at')
    ledger.execute('ALTER TABLE orders DROP COLUMN void_reason')
    ledger.execute('ALTER TABLE orders DROP COLUMN voided_by')
    ledger.execute("""INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,
                      requested_at,filled_at,spend_usd) VALUES('a',?,'epoch','solana',?,?,'open',?,?,100)""",
                   (BOOK, MINT, POOL, NOW-21, NOW-20))
    assert S.scorecard(ledger, journal, now=NOW)['state'] == 'unknown'
    ledger.execute("INSERT INTO cashflows(order_id,kind,at,usd) VALUES('a','entry',?,-101)", (NOW-20,))
    assert S.scorecard(ledger, journal, now=NOW)['deployed_usd'] == 101.
