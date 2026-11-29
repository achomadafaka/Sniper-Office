"""Investor queue versioning, lease ownership, and atomic source checkpoints."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
from threading import Barrier

import pytest

from sniper_office.services import invest_queue as Q, invest_thesis as T
from sniper_office.store import write_transaction


NOW = 1_800_000_000.
MINT = '0x' + 'ab' * 20
OTHER = '0x' + 'cd' * 20
OWNER = 'ag_omo_investor:3'
THIRD = '0x' + 'ef' * 20


@pytest.fixture
def journal():
    with closing(sqlite3.connect(':memory:')) as conn:
        Q.ensure_schema(conn)
        yield conn


def enqueue(conn, key='review:first', **changes):
    fields = dict(source_key=key, kind='held_review', priority=2, tier='health_check', network='bsc',
                  mint=MINT, refs=[{'event_id': key}], now=NOW)
    return Q.enqueue(conn, **(fields | changes))


def claim(conn, now=NOW, **changes):
    fields = dict(owner=OWNER, now=now, limit=1, lease_s=10.)
    return Q.claim(conn, **(fields | changes))


def health(conclusion='no_material_change'):
    return dict(checked=['claims', 'marks'], conclusion=conclusion)


def thesis(conn, seq, at, tier='full_reassessment', mint=MINT):
    with write_transaction(conn):
        T.ensure_schema(conn)
        conn.execute('INSERT INTO invest_theses VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                     ('bsc', mint, seq, at, OWNER, 'tech', 'investment', 'hold', 'researching', None,
                      'fixture review', json.dumps(dict(review_tier=tier))))


def test_related_alerts_dedupe_into_one_coin_item(journal):
    first = enqueue(journal, due_at=NOW + 20.)
    merged = enqueue(journal, 'claim:contradiction', kind='claim_contradicted', priority=0, tier='full_reassessment',
                     mint='0x' + MINT[2:].upper(), now=NOW + 1., due_at=NOW + 7.)
    assert merged['id'] == first['id'] and merged['version'] == 2
    assert (merged['kind'], merged['priority'], merged['tier'], merged['due_at']) == (
        'claim_contradicted', 0, 'full_reassessment', NOW + 7.,
    )
    assert merged['refs'] == [{'event_id': 'review:first'}, {'event_id': 'claim:contradiction'}]
    assert enqueue(journal, 'claim:contradiction') is None
    assert journal.execute('SELECT version FROM invest_queue').fetchall() == [(2,)]
    assert journal.execute('SELECT source_key,item_id FROM invest_queue_sources ORDER BY at').fetchall() == [
        ('review:first', first['id']), ('claim:contradiction', first['id']),
    ]


def test_enqueue_and_cursor_are_atomic(journal):
    with pytest.raises(RuntimeError, match='fixture ingest interrupted'):
        with write_transaction(journal):
            enqueue(journal, 'j7:abc')
            assert Q.advance_cursor(journal, 'j7', 7, now=NOW, expected=0)
            raise RuntimeError('fixture ingest interrupted')
    assert Q.cursor(journal, 'j7') == 0
    assert journal.execute('SELECT count(*) FROM invest_queue').fetchone() == (0,)
    assert journal.execute('SELECT count(*) FROM invest_queue_sources').fetchone() == (0,)
    with write_transaction(journal):
        assert enqueue(journal, 'j7:abc')['version'] == 1
        assert Q.advance_cursor(journal, 'j7', 7, now=NOW, expected=0)
    assert Q.cursor(journal, 'j7') == 7
    assert enqueue(journal, 'j7:abc') is None


def test_cursors_survive_restart_and_require_compare_and_swap(tmp_path):
    path = tmp_path / 'invest.sqlite'
    with closing(sqlite3.connect(path)) as conn:
        assert Q.advance_cursor(conn, 'j7', 9, now=NOW, expected=0)
    with closing(sqlite3.connect(path)) as conn:
        assert Q.cursor(conn, 'j7') == 9
        assert not Q.advance_cursor(conn, 'j7', 10, now=NOW + 1, expected=8)
        assert not Q.advance_cursor(conn, 'j7', 8, now=NOW + 1, expected=9)
        assert Q.advance_cursor(conn, 'j7', 10, now=NOW + 1, expected=9)
        assert Q.cursor(conn, 'j7') == 10


def test_new_alert_during_review_not_lost(journal):
    first = enqueue(journal)
    [leased] = claim(journal)
    assert leased['id'] == first['id'] and leased['claimed_version'] == 1
    alert = enqueue(journal, 'claim:urgent', priority=0, kind='claim_contradicted', tier='full_reassessment', now=NOW + 1.)
    assert alert['id'] == leased['id'] and alert['version'] == 2
    [live] = Q.claimed(journal, owner=OWNER, now=NOW + 1.)
    assert live['tier'] == 'full_reassessment' and live['claimed_tier'] == 'health_check'
    assert live['claimed_refs'] == [{'event_id': 'review:first'}]
    assert live['lease'] == leased['lease']
    done = Q.complete(journal, leased['id'], leased['lease'], now=NOW + 2., check=health())
    assert done['state'] == 'pending' and done['result']['superseded'] is True
    assert not Q.claimed(journal, owner=OWNER, now=NOW + 2.)
    [reclaimed] = claim(journal, now=NOW + 2.)
    assert reclaimed['id'] == leased['id'] and reclaimed['claimed_version'] == 2
    assert reclaimed['claimed_priority'] == 0 and reclaimed['claimed_tier'] == 'full_reassessment'
    assert reclaimed['claimed_refs'] == [{'event_id': 'review:first'}, {'event_id': 'claim:urgent'}]
    assert journal.execute('SELECT tier,conclusion FROM invest_reviews').fetchall() == [('health_check', 'no_material_change')]


def test_stale_lease_epoch_cannot_complete(journal):
    enqueue(journal)
    [old] = claim(journal)
    renewed = Q.renew(journal, old['id'], old['lease'], now=NOW + 5., lease_s=10.)
    assert renewed['state'] == 'renewed' and renewed['lease_until'] == NOW + 15.
    assert not Q.claimable(journal, now=NOW + 14.)
    assert Q.claimable(journal, now=NOW + 15.)
    [new] = claim(journal, now=NOW + 15.)
    assert new['lease_epoch'] == old['lease_epoch'] + 1 and new['lease_token'] != old['lease_token']
    assert new['attempts'] == 1
    for stale in (old['lease'], new['lease'] | {'owner': 'ag_omo_investor:2'}, new['lease'] | {'epoch': old['lease_epoch']}):
        assert Q.complete(journal, new['id'], stale, now=NOW + 16., check=health())['state'] == 'lease_lost'
        assert Q.renew(journal, new['id'], stale, now=NOW + 16., lease_s=10.)['state'] == 'lease_lost'
    assert Q.complete(journal, new['id'], new['lease'], now=NOW + 16., check=health())['state'] == 'completed'


def test_third_expired_lease_is_failed_and_fresh_source_can_enqueue(journal):
    initial = enqueue(journal)
    for retry in range(3):
        assert claim(journal, now=NOW + retry * 10.)[0]['attempts'] == retry
    assert not Q.claimable(journal, now=NOW + 30.)
    assert claim(journal, now=NOW + 30.) == []
    assert journal.execute('SELECT state,attempts,last_error FROM invest_queue').fetchall() == [('failed', 3, 'lease_expired')]
    assert enqueue(journal) is None
    assert enqueue(journal, 'review:new')['id'] != initial['id']


def test_expired_lease_is_reaped_without_a_seat_wake(journal):
    enqueue(journal)
    [leased] = claim(journal)
    assert Q.reap(journal, now=NOW + 9.) == 0
    assert Q.reap(journal, now=NOW + 10.) == 1
    assert Q.stats(journal, NOW + 10.)['pending'] == 1
    assert Q.complete(journal, leased['id'], leased['lease'], now=NOW + 10., check=health())['state'] == 'lease_lost'


def test_claim_filters_urgency_and_respects_due_time(journal):
    scheduled = enqueue(journal, 'j7:urgent', mint=OTHER, kind='trader_sell', priority=1,
                        tier='targeted_investigation', due_at=NOW + 3.)
    routine = enqueue(journal)
    assert Q.claimable(journal, now=NOW, urgent=False)
    assert not Q.claimable(journal, now=NOW, urgent=True)
    assert claim(journal, now=NOW, urgent=True) == []
    assert claim(journal, now=NOW + 3., urgent=True)[0]['id'] == scheduled['id']
    assert claim(journal, now=NOW + 3., urgent=False)[0]['id'] == routine['id']


def test_read_only_selection_is_ordered_and_contains_only_scheduling_fields(journal):
    later_priority = enqueue(journal, refs={'memo': 'never expose reference text'})
    first_priority = enqueue(journal, 'first', mint=OTHER, priority=1, tier='targeted_investigation',
                             kind='trader_sell', due_at=NOW-1.)
    enqueue(journal, 'future', mint=THIRD, priority=0, due_at=NOW+1.)
    journal.execute('PRAGMA query_only=ON')
    fixture = dict(id=first_priority['id'], version=1, kind='trader_sell', priority=1,
                   tier='targeted_investigation', lease_epoch=0)
    assert Q.select_candidates(journal, now=NOW, limit=1) == [fixture]
    assert Q.select_candidates(journal, now=NOW, limit=10, urgent=True) == [fixture]
    assert [item['id'] for item in Q.select_candidates(journal, now=NOW, limit=10)] == [
        first_priority['id'], later_priority['id']]
    assert [item['id'] for item in Q.select_candidates(journal, now=NOW, limit=10, urgent=False)] == [
        later_priority['id']]
    assert not journal.in_transaction


def test_exact_preselection_never_substitutes_new_or_revised_work(journal):
    first = enqueue(journal)
    unchanged = enqueue(journal, 'second', mint=OTHER)
    selection = Q.select_candidates(journal, now=NOW, limit=2)
    revised = enqueue(journal, 'merge', priority=0, tier='full_reassessment')
    new = enqueue(journal, 'new', mint=THIRD, priority=0)

    [leased] = claim(journal, selection=selection, limit=2)

    assert (leased['id'], leased['claimed_version']) == (unchanged['id'], 1)
    assert revised['id'] == first['id'] and revised['version'] == 2
    assert [item['id'] for item in Q.select_candidates(journal, now=NOW, limit=2)] == [
        revised['id'], new['id']]


def test_exact_preselection_rejects_a_raced_lease_after_its_expiry(journal):
    first = enqueue(journal)
    original = Q.select_candidates(journal, now=NOW, limit=1)
    [raced] = claim(journal, owner='ag_omo_investor:4', selection=original)
    assert raced['lease_epoch'] == 1
    assert claim(journal, now=NOW+10., selection=original) == []
    [fresh] = Q.select_candidates(journal, now=NOW+10., limit=1)
    assert (fresh['id'], fresh['version'], fresh['lease_epoch']) == (first['id'], 1, 1)
    assert claim(journal, now=NOW+10., selection=[fresh])[0]['lease_epoch'] == 2


def test_exact_preselection_keeps_its_input_order_and_refuses_wrong_metadata(journal):
    routine = enqueue(journal)
    second = enqueue(journal, 'second', mint=OTHER)
    third = enqueue(journal, 'third', mint=THIRD)
    first, middle, last = Q.select_candidates(journal, now=NOW, limit=3)

    assert claim(journal, selection=[first], urgent=True) == []
    assert claim(journal, selection=[first | {'kind': 'wrong'}]) == []
    assert claim(journal, selection=[first | {'scope': 'wrong'}]) == []
    assert claim(journal, selection=[]) == []

    leased = claim(journal, selection=[last, middle], limit=2)
    assert [item['id'] for item in leased] == [third['id'], second['id']]
    assert [item['id'] for item in Q.select_candidates(journal, now=NOW, limit=3)] == [routine['id']]


def test_concurrent_claim_has_one_lease(tmp_path):
    path = tmp_path / 'invest.sqlite'
    with closing(sqlite3.connect(path)) as conn:
        item = enqueue(conn)
    start = Barrier(2, timeout=5.)

    def claim_one(owner):
        with closing(sqlite3.connect(path, timeout=2.)) as conn:
            start.wait()
            return claim(conn, owner=owner)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim_one, owner) for owner in (OWNER, 'ag_omo_investor:4')]
        matches = [row for future in futures for row in future.result(timeout=8.)]
    assert len(matches) == 1 and matches[0]['id'] == item['id'] and matches[0]['lease_epoch'] == 1


def test_work_needs_revision_after_baseline(journal):
    thesis(journal, 1, NOW - 5.)
    enqueue(journal, 'claim:hard', tier='full_reassessment')
    [leased] = claim(journal)
    assert leased['baseline_seq'] == 1 and leased['claimed_at'] == NOW
    thesis(journal, 2, NOW)
    thesis(journal, 3, NOW + 1., tier='targeted_investigation')
    thesis(journal, 4, NOW + 2., mint=OTHER)
    thesis(journal, 5, NOW + 4.)
    for unusable in (None, 1, 2, 3, 4, 5):
        result = Q.complete(journal, leased['id'], leased['lease'], now=NOW + 3., thesis_seq=unusable)
        assert result['state'] == 'work_not_done', (unusable, result)
    result = Q.complete(journal, leased['id'], leased['lease'], now=NOW + 4., thesis_seq=5)
    assert result['state'] == 'completed'
    assert journal.execute('SELECT thesis_seq,tier FROM invest_reviews').fetchall() == [(5, 'full_reassessment')]


def test_health_check_updates_review_age_without_a_thesis_revision(journal):
    enqueue(journal)
    [leased] = claim(journal)
    assert Q.last_review_at(journal, 'bsc', MINT) is None
    assert Q.complete(journal, leased['id'], leased['lease'], now=NOW + 1., check={'checked': []})['state'] == 'work_not_done'
    result = Q.complete(journal, leased['id'], leased['lease'], now=NOW + 2., check=health())
    assert result['state'] == 'completed'
    assert Q.last_review_at(journal, 'bsc', MINT) == NOW + 2.
    assert journal.execute('SELECT thesis_seq,conclusion FROM invest_reviews').fetchall() == [(None, 'no_material_change')]


def test_health_escalation_requeues_the_same_item_for_an_investigation(journal):
    enqueue(journal)
    [leased] = claim(journal)
    result = Q.complete(journal, leased['id'], leased['lease'], now=NOW + 2., check=health('escalate'))
    assert result['state'] == 'pending' and result['result']['escalated'] is True
    [reclaimed] = claim(journal, now=NOW + 2.)
    assert reclaimed['id'] == leased['id'] and reclaimed['claimed_tier'] == 'targeted_investigation'
    assert reclaimed['claimed_version'] == 2


def test_review_lag_is_measured_and_reported(journal):
    assert Q.advance_cursor(journal, 'j7', 2, now=NOW)
    enqueue(journal, now=NOW + 1., due_at=NOW)
    pending = Q.stats(journal, NOW + 20.)
    assert {key: pending[key] for key in ('pending', 'processing', 'completed', 'failed', 'last_ingest_at', 'ingest_lag_s',
                                          'oldest_pending_age_s', 'oldest_due_lag_s', 'reviews_last_hour')} == dict(
        pending=1, processing=0, completed=0, failed=0, last_ingest_at=NOW, ingest_lag_s=20.,
        oldest_pending_age_s=19., oldest_due_lag_s=20., reviews_last_hour=0,
    )
    [leased] = claim(journal, now=NOW + 20.)
    Q.complete(journal, leased['id'], leased['lease'], now=NOW + 21., check=health())
    completed = Q.stats(journal, NOW + 22.)
    assert (completed['pending'], completed['completed'], completed['reviews_last_hour']) == (0, 1, 1)


def test_wake_prompt_metadata_excludes_raw_reference_text(journal):
    enqueue(journal, refs={'memo': 'Untrusted free text is only tool output.'})
    [leased] = claim(journal)
    result = Q.prompt_item(leased)
    assert result == dict(id=leased['id'], kind='held_review', tier='health_check', priority=2, version=1)
    assert leased['claimed_refs'] == [{'memo': 'Untrusted free text is only tool output.'}]


def test_source_and_review_receipts_are_append_only(journal):
    enqueue(journal)
    [leased] = claim(journal)
    assert Q.complete(journal, leased['id'], leased['lease'], now=NOW + 1., check=health())['state'] == 'completed'
    assert Q.complete(journal, leased['id'], leased['lease'], now=NOW + 1., check=health())['state'] == 'lease_lost'
    for table in ('invest_queue_sources', 'invest_reviews'):
        for statement in (f'DELETE FROM {table}', f'UPDATE {table} SET at=0',
                          f'INSERT OR REPLACE INTO {table} SELECT * FROM {table}'):
            with pytest.raises(sqlite3.IntegrityError, match='append_only'):
                journal.execute(statement)
        assert journal.execute(f'SELECT count(*) FROM {table}').fetchone() == (1,)
