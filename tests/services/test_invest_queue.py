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
                     ('bsc', mint, seq, at, OWNER.rsplit(':', 1)[0], 'tech', 'investment', 'hold', 'researching', None,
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
    alert = enqueue(journal, 'claim:alert', priority=1, kind='claim_contradicted', tier='full_reassessment', now=NOW + 1.)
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
    assert reclaimed['claimed_priority'] == 1 and reclaimed['claimed_tier'] == 'full_reassessment'
    assert reclaimed['claimed_refs'] == [{'event_id': 'review:first'}, {'event_id': 'claim:alert'}]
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


def test_new_p0_preempts_live_lease_but_replayed_p0_keeps_new_lease(journal):
    enqueue(journal)
    for retry in range(3):
        [old] = claim(journal, now=NOW + retry * 10)
    assert old['attempts'] == 2

    alert = enqueue(journal, 'claim:urgent', priority=0, kind='claim_contradicted',
                    tier='full_reassessment', now=NOW + 21.)
    assert alert['state'] == 'pending' and alert['attempts'] == 2
    assert Q.renew(journal, old['id'], old['lease'], now=NOW + 21., lease_s=10.)['state'] == 'lease_lost'
    assert Q.complete(journal, old['id'], old['lease'], now=NOW + 21., check=health())['state'] == 'lease_lost'
    [select] = Q.select_candidates(journal, now=NOW + 21., limit=1, urgent=True)
    [urgent] = claim(journal, now=NOW + 21., urgent=True, selection=[select])
    assert (urgent['id'], urgent['claimed_version'], urgent['claimed_priority'], urgent['lease_epoch']) == (
        old['id'], 2, 0, old['lease_epoch'] + 1,
    )
    assert urgent['claimed_refs'][-1] == {'event_id': 'claim:urgent'}
    assert enqueue(journal, 'claim:urgent', priority=0, now=NOW + 22.) is None
    assert [row['lease'] for row in Q.claimed(journal, owner=OWNER, now=NOW + 22.)] == [urgent['lease']]

    newer = enqueue(journal, 'claim:other-critical', priority=0, now=NOW + 23.)
    assert newer['version'] == 3 and newer['state'] == 'processing' and newer['attempts'] == 2
    assert newer['lease'] == urgent['lease']
    assert not Q.claimable(journal, now=NOW + 23., urgent=True)
    assert Q.reap(journal, now=NOW + 31.) == 1
    [next_work] = Q.select_candidates(journal, now=NOW + 31., limit=1, urgent=True)
    assert next_work['id'] != old['id'] and next_work['priority'] == 0


def test_last_expiry_rolls_newer_evidence_into_fresh_urgent_work(journal):
    first = enqueue(journal, 'initial-critical', priority=0, kind='critical_claim_contradicted')
    for retry in range(3):
        [old] = claim(journal, now=NOW + retry * 10)
    merged = enqueue(journal, 'late-risk', priority=1, kind='mark_move', now=NOW + 25.)
    assert merged['version'] == 2 and old['claimed_version'] == 1

    assert Q.reap(journal, now=NOW + 30.) == 1
    [selection] = Q.select_candidates(journal, now=NOW + 30., limit=1, urgent=True)
    [carried] = claim(journal, now=NOW + 30., selection=[selection], urgent=True)
    assert carried['id'] != old['id'] and carried['attempts'] == 0
    assert carried['claimed_refs'] == [{'event_id': 'initial-critical'}, {'event_id': 'late-risk'}]
    assert journal.execute('SELECT state,attempts,last_error FROM invest_queue WHERE id=?', (first['id'],)).fetchone() == (
        'failed', 3, 'lease_expired',
    )
    assert journal.execute('SELECT previous_item_id,next_item_id FROM invest_queue_rollovers').fetchone() == (
        first['id'], carried['id'],
    )
    assert Q.ref_counts(journal, carried['id']) == {
        'critical_claim_contradicted': dict(events=1, refs=1), 'mark_move': dict(events=1, refs=1),
    }
    assert enqueue(journal, 'late-risk', priority=1, now=NOW + 30.) is None
    assert Q.release(journal, carried['id'], old['lease'], now=NOW + 31.)['state'] == 'lease_lost'


def test_unseen_routine_evidence_waits_for_next_normal_item(journal):
    first = enqueue(journal, 'old-critical', priority=0, kind='danger')
    for retry in range(3):
        claim(journal, now=NOW + retry * 10.)
    enqueue(journal, 'late-routine', priority=2, kind='milestone_due', now=NOW + 25.)
    assert Q.reap(journal, now=NOW + 30.) == 1
    assert not Q.claimable(journal, now=NOW + 30.)
    assert Q.stats(journal, NOW + 30.)['deferred_routine'] == 1
    assert enqueue(journal, 'late-routine', now=NOW + 31.) is None
    queued = enqueue(journal, 'fresh-routine', now=NOW + 32.)

    assert queued['id'] != first['id'] and queued['priority'] == 2
    assert queued['refs'] == [{'event_id': 'late-routine'}, {'event_id': 'fresh-routine'}]
    assert journal.execute('SELECT state FROM invest_queue WHERE id=?', (first['id'],)).fetchone() == ('failed',)
    assert Q.ref_counts(journal, queued['id']) == {'milestone_due': dict(events=1, refs=1),
                                                   'held_review': dict(events=1, refs=1)}
    assert Q.stats(journal, NOW + 32.)['deferred_routine'] == 0


def test_allowed_urgent_rollover_leaves_unseen_routine_for_normal_seed(journal):
    original = enqueue(journal, 'initial')
    for retry in range(3):
        claim(journal, now=NOW + retry * 10.)
    enqueue(journal, 'later-urgent', priority=1, kind='mark_move', now=NOW + 24.)
    enqueue(journal, 'later-routine', priority=2, kind='milestone_due', now=NOW + 25.)
    assert Q.reap(journal, now=NOW + 30.) == 1
    [renewed] = claim(journal, now=NOW + 30., urgent=True)
    assert renewed['claimed_refs'] == [{'event_id': 'initial'}, {'event_id': 'later-urgent'}]
    assert renewed['claimed_priority'] == 1
    assert Q.ref_counts(journal, renewed['id']) == {'held_review': dict(events=1, refs=1),
                                                  'mark_move': dict(events=1, refs=1)}
    assert Q.complete(journal, renewed['id'], renewed['lease'], now=NOW + 31., check=health())['state'] == 'completed'
    seeded = enqueue(journal, 'normal-seed', now=NOW + 32.)
    assert seeded['refs'] == [{'event_id': 'later-routine'}, {'event_id': 'normal-seed'}]
    assert journal.execute('SELECT previous_item_id,next_item_id FROM invest_queue_deferred_links').fetchone() == (
        original['id'], seeded['id'],
    )


def test_urgent_rollovers_are_capped_for_exact_coin_and_reset_at_utc_midnight(journal):
    def expire(base, symbol, sequence, *, open_item):
        if not open_item:
            enqueue(journal, f'initial:{sequence}', mint=symbol, now=base)
        for retry in range(3):
            [row] = claim(journal, now=base + retry * 10.)
            assert row['mint'] == symbol and row['attempts'] == retry
        enqueue(journal, f'late:{sequence}', priority=1, mint=symbol, now=base + 25.)
        assert Q.reap(journal, now=base + 30.) == 1

    for n in range(4):
        base = NOW + 40. * n
        expire(base, MINT, n, open_item=n != 0)
        assert Q.claimable(journal, now=base + 30., urgent=True) == (n < 3)
    assert journal.execute('SELECT count(*) FROM invest_queue_rollovers').fetchone() == (3,)
    assert Q.stats(journal, NOW + 150.)['deferred_urgent'] == 1
    expire(NOW + 200., OTHER, 4, open_item=False)
    assert Q.claimable(journal, now=NOW + 230., urgent=True)
    [other] = claim(journal, now=NOW + 230., urgent=True)
    assert other['mint'] == OTHER
    assert Q.complete(journal, other['id'], other['lease'], now=NOW + 231., check=health())['state'] == 'completed'
    tomorrow = (int(NOW // 86400) + 1) * 86400
    expire(tomorrow, MINT, 5, open_item=False)
    assert Q.claimable(journal, now=tomorrow + 30., urgent=True)
    assert journal.execute('SELECT count(*) FROM invest_queue_rollovers').fetchone() == (5,)


def test_successor_requires_new_work_even_with_legacy_preempted_revision_credit(journal):
    thesis(journal, 1, NOW - 1.)
    item = enqueue(journal, tier='full_reassessment')
    [old] = claim(journal)
    thesis(journal, 2, NOW + 1.)
    enqueue(journal, 'new-p0', priority=0, tier='full_reassessment', now=NOW + 2.)
    # Recreate an intermediate journal containing a stamp for work before the urgent evidence.
    with write_transaction(journal):
        journal.execute('DROP TABLE IF EXISTS invest_queue_preempted_items')
        journal.execute('''CREATE TABLE IF NOT EXISTS invest_queue_preemptions
            (item_id INTEGER PRIMARY KEY, lease_owner, lease_epoch, lease_token, claimed_at, baseline_seq,
            lease_until, preempted_at)''')
        journal.execute('INSERT OR IGNORE INTO invest_queue_preemptions VALUES (?,?,?,?,?,?,?,?)',
                        (item['id'], OWNER, old['lease']['epoch'], old['lease']['token'], NOW, 1, NOW + 10, NOW + 2))
        journal.execute('''CREATE TABLE IF NOT EXISTS invest_queue_revision_leases
            (item_id,network,mint,thesis_seq,lease_epoch,lease_owner,lease_token,at)''')
        journal.execute('INSERT INTO invest_queue_revision_leases VALUES (?,?,?,?,?,?,?,?)',
                        (item['id'], 'bsc', MINT, 2, old['lease']['epoch'], OWNER, old['lease']['token'], NOW + 1))
    [new] = claim(journal, now=NOW + 4.)
    assert new['baseline_seq'] == 2 and new['lease_epoch'] == old['lease_epoch'] + 1
    assert Q.complete(journal, item['id'], old['lease'], now=NOW + 5., thesis_seq=2)['state'] == 'lease_lost'
    assert Q.complete(journal, item['id'], new['lease'], now=NOW + 5., thesis_seq=2)['state'] == 'work_not_done'
    assert journal.execute("SELECT name FROM sqlite_master WHERE name IN ('invest_queue_preemptions', "
                           "'invest_queue_revision_leases')").fetchall() == []
    newer_p0 = enqueue(journal, 'second-p0', priority=0, now=NOW + 5.)
    assert newer_p0['lease'] == new['lease']
    thesis(journal, 3, NOW + 6.)
    reviewed = Q.complete(journal, item['id'], new['lease'], now=NOW + 7., thesis_seq=3)
    assert reviewed['state'] == 'pending'
    assert reviewed['result']['superseded'] is True and 'credited_lease_epoch' not in reviewed['result']


def test_release_keeps_new_version_and_does_not_consume_an_attempt(journal):
    enqueue(journal)
    claim(journal)
    [old] = claim(journal, now=NOW + 10.)
    enqueue(journal, 'late-trade', priority=1, kind='trader_sell', now=NOW + 11.)

    assert Q.release(journal, old['id'], old['lease'], now=NOW + 11.) == dict(state='released', id=old['id'])
    [new] = claim(journal, now=NOW + 11.)
    assert new['attempts'] == 1 and new['claimed_version'] == 2
    assert new['claimed_refs'][-1] == {'event_id': 'late-trade'}
    for stale in (new['lease'] | {'token': old['lease']['token']},
                  new['lease'] | {'epoch': old['lease']['epoch']},
                  new['lease'] | {'owner': 'ag_omo_investor:2'}):
        assert Q.release(journal, new['id'], stale, now=NOW + 11.)['state'] == 'lease_lost'
    assert Q.release(journal, new['id'], new['lease'], now=NOW + 21.)['state'] == 'lease_lost'
    assert Q.complete(journal, new['id'], new['lease'], now=NOW + 12., check=health())['state'] == 'completed'


def test_third_exhaustion_release_fails_and_surfaces_item_without_expiry_attempts(journal):
    item_id = enqueue(journal)['id']
    journal.execute('DROP TABLE IF EXISTS invest_queue_exhaustions')
    [unstarted] = claim(journal)
    assert Q.release(journal, item_id, unstarted['lease'], now=NOW)['state'] == 'released'
    for count in (1, 2, 3):
        [live] = claim(journal, now=NOW + count)
        outcome = Q.release(journal, item_id, live['lease'], now=NOW + count, exhausted=True)
        assert outcome['state'] == ('failed' if count == 3 else 'released')
        assert outcome['exhaustion_releases'] == count
        assert Q.release(journal, item_id, live['lease'], now=NOW + count, exhausted=True)['state'] == 'lease_lost'
    assert claim(journal, now=NOW + 4.) == []
    assert journal.execute('SELECT state,attempts,last_error,finished_at FROM invest_queue').fetchone() == (
        'failed', 0, 'revision_attempts_exhausted', NOW + 3.)
    assert Q.stats(journal, NOW + 4.)['failed_revision_exhaustion'] == 1


def test_exhausted_item_carries_unseen_urgent_evidence_into_a_new_item(journal):
    original = enqueue(journal)
    for now in (NOW, NOW + 1):
        [lease] = claim(journal, now=now)
        assert Q.release(journal, original['id'], lease['lease'], now=now, exhausted=True)['state'] == 'released'
    [lease] = claim(journal, now=NOW + 2)
    enqueue(journal, 'late-alert', kind='claim_contradicted', priority=1, now=NOW + 3)
    assert Q.release(journal, original['id'], lease['lease'], now=NOW + 4, exhausted=True)['state'] == 'failed'
    [successor] = claim(journal, now=NOW + 4, urgent=True)
    assert successor['id'] != original['id'] and successor['attempts'] == 0
    assert {'event_id': 'late-alert'} in successor['claimed_refs']
    assert Q.release(journal, successor['id'], successor['lease'], now=NOW + 4, exhausted=True)['exhaustion_releases'] == 1


def test_ref_retention_keeps_only_newest_200_and_counts_all_incoming_by_kind(journal):
    first = enqueue(journal, 'initial', refs=[{'event_id': 'repeat'}, {'event_id': 'discard'}])
    [leased] = claim(journal)
    for index in range(201):
        merged = enqueue(journal, f'later:{index}', priority=2, kind='milestone_due', refs=[dict(index=index)])
    latest = enqueue(journal, 'repeat', priority=2, refs=[{'event_id': 'repeat'}])
    assert merged['id'] == latest['id'] == first['id']
    assert latest['refs'] == [dict(index=index) for index in range(2, 201)] + [{'event_id': 'repeat'}]
    assert latest['claimed_refs'] == leased['claimed_refs']
    assert enqueue(journal, 'repeat', refs=[dict(invalidly_repeated=True)]) is None
    assert Q.ref_counts(journal, first['id']) == {
        'held_review': dict(events=2, refs=3), 'milestone_due': dict(events=201, refs=201),
    }


def test_empty_urgent_reseed_pass_takes_no_write_lock(journal):
    journal.execute('PRAGMA query_only=ON')
    assert Q.reseed_deferred_urgent(journal, now=NOW) == 0
    assert Q.deferred_urgent(journal) == 0
    assert not journal.in_transaction


def test_ref_migration_preserves_legacy_work_and_marks_unknown_historical_counts(journal):
    first = enqueue(journal, 'old-source')
    [leased] = claim(journal)
    enqueue(journal, 'old-merge', priority=1, kind='mark_move')
    # Model the previous schema, which had source keys and unbounded refs but lacked event kinds per key.
    with journal:
        journal.execute('DROP TABLE IF EXISTS invest_queue_ref_counts')
        journal.execute('DROP TABLE IF EXISTS invest_queue_rollovers')
        refs = json.dumps([{'fixture': index} for index in range(220)])
        journal.execute('UPDATE invest_queue SET refs=?,claimed_refs=? WHERE id=?', (refs, refs, first['id']))

    assert enqueue(journal, 'old-merge') is None
    merged = enqueue(journal, 'new-source', refs=[{'fixture': 220}])
    assert merged['lease'] == leased['lease']
    assert merged['claimed_refs'] == [{'fixture': index} for index in range(20, 220)]
    assert merged['refs'] == [{'fixture': index} for index in range(21, 221)]
    assert Q.ref_counts(journal, first['id']) == {
        'legacy_unknown': dict(events=2, refs=None), 'held_review': dict(events=1, refs=1),
    }


def test_queue_upgrade_keeps_unclassified_outstanding_sources_and_same_day_rollover_history(journal):
    initial = enqueue(journal, 'old-initial')
    [old] = claim(journal)
    enqueue(journal, 'old-merge', priority=1, kind='mark_move', now=NOW + 1.)
    earlier_rollover = enqueue(journal, 'old-rollover', mint=OTHER)
    with write_transaction(journal):
        journal.execute('INSERT INTO invest_queue_rollovers VALUES (?,?)', (1000, earlier_rollover['id']))
        for table in ('invest_queue_preempted_items', 'invest_queue_revision_leases', 'invest_queue_preemptions',
                      'invest_queue_daily_rollovers',
                      'invest_queue_deferred_links', 'invest_queue_unseen_counts', 'invest_queue_unseen'):
            journal.execute(f'DROP TABLE IF EXISTS {table}')

    Q.ensure_schema(journal)
    assert Q.claimed(journal, owner=OWNER, now=NOW + 1.)[0]['lease'] == old['lease']
    assert journal.execute('SELECT network,mint,day,count FROM invest_queue_daily_rollovers').fetchall() == [
        ('bsc', OTHER, int(NOW // 86400), 1),
    ]
    assert journal.execute('SELECT item_id,priority,refs FROM invest_queue_unseen').fetchall() == [
        (initial['id'], 2, '[{"event_id":"old-merge"}]'),
    ]
    assert enqueue(journal, 'old-merge', now=NOW + 2.) is None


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
    for unusable, issue in ((None, 'revision_required'), (1, 'revision_at_or_below_baseline'),
                            (2, 'revision_before_claim'), (3, 'revision_wrong_tier'),
                            (4, 'revision_missing_for_coin'), (5, 'revision_after_now')):
        result = Q.complete(journal, leased['id'], leased['lease'], now=NOW + 3., thesis_seq=unusable)
        assert result['state'] == 'work_not_done', (unusable, result)
        assert (result['field'], result['issue'], result['required_tier'], result['baseline_seq']) == (
            'thesis_seq', issue, 'full_reassessment', 1)
    assert journal.execute('SELECT COUNT(*) FROM invest_reviews').fetchone() == (0,)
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


@pytest.mark.parametrize(('check', 'field', 'hint'), [
    (None, 'check', 'no_material_change'),
    ({'conclusion': 'done', 'checked': ['positions']}, 'check.conclusion', 'escalate'),
    (health() | {'checked': []}, 'check.checked', '1 to 20'),
    (health() | {'checked': ['ok', 'x' * 195]}, 'check.checked[1]', '128'),
    (health() | {'checked': ['ok', {'source': 'quote'}]}, 'check.checked[1]', '128'),
    (health() | {'checked': [' ']}, 'check.checked[0]', '128'),
])
def test_health_check_refusal_names_the_invalid_field(journal, check, field, hint):
    enqueue(journal)
    [leased] = claim(journal)
    result = Q.complete(journal, leased['id'], leased['lease'], now=NOW + 1, thesis_seq=2, check=check)
    assert (result['state'], result['field'], result['required_tier']) == ('work_not_done', field, 'health_check')
    assert hint in result['message']
    assert Q.claimed(journal, owner=OWNER, now=NOW + 1)[0]['state'] == 'processing'
    assert journal.execute('SELECT COUNT(*) FROM invest_reviews').fetchone() == (0,)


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
