from contextlib import closing
import hashlib
import sqlite3

import pytest

from sniper_office.services import invest_receipts as R, invest_traders as T
from sniper_office.store import write_transaction


NOW = 1795910400.
MINT = '0x' + 'ab' * 20
OTHER_MINT = '0x' + 'cc' * 20


@pytest.fixture
def conn():
    with closing(sqlite3.connect(':memory:', isolation_level=None)) as db:
        yield db


def receipt(conn, trader_id, *, kind='trader_signal', structure=None, now=NOW, observed=None):
    if structure is None:
        structure = dict(trader_id=trader_id, signal_id='signal-' + trader_id, handle='renamed')
    return R.record(conn, actor_id='investor', kind=kind, source_url=None, text='', now=now,
                    query={}, scope=dict(network='bsc', mint=MINT), structured=structure,
                    observed_at=observed, observed_basis='published' if observed is not None else 'unknown')


def log(conn, trader='t-1', *, action='add', reason='Called the product before launch.', receipts=(), now=NOW, handle=None):
    return T.set_trader(conn, actor_id='investor', trader_id=trader, handle=handle,
                        action=action, reason=reason, receipts=receipts, now=now)


def observe(conn, **kwargs):
    arguments = dict(trader_id='t-1', network='bsc', mint=MINT, kind='buy', source_ref='signal-a', at=NOW)
    return T.observe(conn, **(arguments | kwargs))


def test_trader_list_is_latest_action_per_trader_with_logged_reasons(conn):
    first, second = receipt(conn, 't-1'), receipt(conn, 't-2')
    assert T.traders(conn) == T.trader_log(conn) == []
    added = log(conn, receipts=[first], handle='old_handle')
    assert added['state'] == 'recorded' and added['seq'] == 1
    log(conn, trader='t-2', receipts=[second], handle='independent', now=NOW + 1)
    dropped = log(conn, action='drop', reason='They shifted away from tech.', now=NOW + 2)
    assert dropped['receipts'] == [] and dropped['handle'] == 'old_handle'
    assert [row['trader_id'] for row in T.traders(conn)] == ['t-2']
    log(conn, receipts=[first], reason='Returned to product research.', handle='new_handle', now=NOW + 3)
    assert [(row['trader_id'], row['handle']) for row in T.traders(conn)] == [('t-1', 'new_handle'), ('t-2', 'independent')]
    assert [(row['seq'], row['action'], row['reason'], row['receipts']) for row in T.trader_log(conn, 't-1')] == [
        (1, 'add', 'Called the product before launch.', [first]),
        (3, 'drop', 'They shifted away from tech.', []),
        (4, 'add', 'Returned to product research.', [first]),
    ]


def test_trader_actions_require_stored_matching_signal_receipts(conn):
    other = receipt(conn, 'other')
    fomo = receipt(conn, 't-1', kind='fomo_thesis', structure={'theses': [{'author': 't-1'}]})
    handle = receipt(conn, 'other', structure={'trader_id': 'other', 'signal_id': 'actual', 'handle': 't-1'})
    unbound = receipt(conn, 't-1', structure={'trader_id': 't-1'})
    future = receipt(conn, 't-1', now=NOW + 10)
    future_signal = receipt(conn, 't-1', observed=NOW + 10)
    assert log(conn)['reason'] == 'trader_receipts_required'
    assert log(conn, receipts=['not-stored'])['reason'] == 'trader_receipt_unknown'
    for wrong in (other, fomo, handle, unbound):
        assert log(conn, receipts=[wrong])['reason'] == 'trader_receipt_mismatch'
    assert log(conn, receipts=[future])['reason'] == 'trader_receipt_future'
    assert log(conn, receipts=[future_signal])['reason'] == 'trader_receipt_future'
    assert log(conn, action='drop')['reason'] == 'trader_not_listed'
    assert T.trader_log(conn) == []
    stored = receipt(conn, 't-1')
    assert log(conn, receipts=[stored, other])['reason'] == 'trader_receipt_mismatch'
    assert log(conn, receipts=[stored])['state'] == 'recorded'


def test_trader_observations_append_with_later_outcome(conn):
    signal = observe(conn)
    base = 'obs_' + hashlib.sha256(b'signal-a').hexdigest()
    assert signal['id'] == base and signal['state'] == 'recorded'
    later = observe(conn, kind='outcome', source_ref='j7_window:signal-a', at=NOW + 600, outcome_of=base,
                    evidence={'watch_window': {'n_ticks': 4, 'ret_pct': -2., 'last_price': .98}})
    assert later['id'] != base and later['outcome_of'] == base
    nested = observe(conn, kind='outcome', source_ref='j7_window:another', at=NOW + 1200, outcome_of=later['id'],
                     evidence={'watch_window': {'n_ticks': 4}})
    assert nested['reason'] == 'trader_outcome_mismatch'
    rows = conn.execute('SELECT id,kind,outcome_of,at,evidence FROM invest_trader_observations ORDER BY at').fetchall()
    assert rows == [(base, 'buy', None, NOW, 'null'),
                    (later['id'], 'outcome', base, NOW + 600, '{"watch_window":{"last_price":0.98,"n_ticks":4,"ret_pct":-2.0}}')]


def test_trader_observations_dedupe_source_refs_without_overwriting(conn):
    recorded = observe(conn, evidence={'price_usd': 1.25, 'usd': 100.})
    assert observe(conn, mint='0x' + MINT[2:].upper(), evidence={'usd': 100., 'price_usd': 1.25}) == recorded
    assert observe(conn, trader_id='different')['reason'] == 'trader_observation_conflict'
    assert observe(conn, kind='sell')['reason'] == 'trader_observation_conflict'
    assert observe(conn, evidence={'price_usd': 2., 'usd': 100.})['reason'] == 'trader_observation_conflict'
    assert observe(conn, kind='buy', source_ref='signal-b')['id'] != recorded['id']
    assert conn.execute('SELECT count(*) FROM invest_trader_observations').fetchone()[0] == 2


@pytest.mark.parametrize('changes', [dict(trader_id='other'), dict(network='base'), dict(mint=OTHER_MINT), dict(at=NOW)])
def test_later_outcome_requires_exact_trader_and_coin(conn, changes):
    original = observe(conn)
    outcome = dict(kind='outcome', source_ref='watch', at=NOW + 100, outcome_of=original['id'],
                   evidence={'watch_window': {'n_ticks': 1}})
    assert observe(conn, **(outcome | changes))['reason'] == 'trader_outcome_mismatch'
    assert observe(conn, **(outcome | {'outcome_of': 'unknown'}))['reason'] == 'trader_outcome_mismatch'
    assert observe(conn, **outcome)['state'] == 'recorded'
    assert conn.execute('SELECT count(*) FROM invest_trader_observations').fetchone()[0] == 2


def test_trader_observations_keep_unknown_price_and_reject_scored_payloads(conn):
    assert observe(conn, evidence={'score': 99})['reason'] == 'trader_evidence_invalid'
    assert observe(conn, evidence={'usd': float('nan')})['reason'] == 'trader_evidence_invalid'
    assert observe(conn, evidence={'usd': True})['reason'] == 'trader_evidence_invalid'
    signal = observe(conn, kind='thesis')
    arguments = dict(kind='outcome', source_ref='watch', at=NOW + 100, outcome_of=signal['id'])
    assert observe(conn, **arguments, evidence={'watch_window': {'n_ticks': 0, 'ret_pct': 0.}})['reason'] == 'trader_evidence_invalid'
    assert observe(conn, **arguments, evidence={'watch_window': {'n_ticks': 0}})['evidence'] == {'watch_window': {'n_ticks': 0}}


def test_trader_tables_reject_updates_deletes_and_replaces(conn):
    log(conn, receipts=[receipt(conn, 't-1')])
    observe(conn)
    for table, field in (('invest_traders', 'reason'), ('invest_trader_observations', 'mint')):
        with pytest.raises(sqlite3.IntegrityError, match='append_only'):
            conn.execute(f"UPDATE {table} SET {field}='replacement'")
        with pytest.raises(sqlite3.IntegrityError, match='append_only'):
            conn.execute(f'DELETE FROM {table}')
        with pytest.raises(sqlite3.IntegrityError, match='append_only'):
            conn.execute(f'INSERT OR REPLACE INTO {table} SELECT * FROM {table}')


def test_observation_joins_ingest_transaction_and_does_not_commit_its_cursor(conn):
    conn.execute('CREATE TABLE cursor_log(rowid INTEGER)')
    with pytest.raises(RuntimeError):
        with write_transaction(conn):
            recorded = observe(conn)
            conn.execute('INSERT INTO cursor_log VALUES(1)')
            raise RuntimeError('source disconnected before commit')
    assert conn.execute('SELECT count(*) FROM cursor_log').fetchone()[0] == 0
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='invest_trader_observations'").fetchone()
    assert observe(conn) == recorded
