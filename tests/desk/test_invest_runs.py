from collections import Counter
from contextlib import closing
import json
import sqlite3

import pytest

from sniper_office import seat_events
from sniper_office.desk import invest_runs as A
from sniper_office.services import invest_run_audit, invest_thesis


MINT = 'A' * 32


@pytest.mark.parametrize('tool', ['invest_thesis_write', 'invest_thesis_check'])
@pytest.mark.parametrize(('raw', 'reported'), [
    ('dimension_unsupported:community_quality_organic_adoption', 'dimension_unsupported:community_quality_organic_adoption'),
    ('dimension_unsupported:technology', 'dimension_unsupported:technology'),
    ('revision_invalid:assessment.token_value_capture', 'assessment.token_value_capture'),
    ('revision_invalid:milestones', 'milestones'),
    ('revision_invalid:accounts', 'accounts'),
    ('trader_thesis_invalid', 'trader_thesis_invalid'),
    ('revision_invalid:traders', 'traders'),
    ('milestone_original_changed:M1', 'milestone_original_changed:M1'),
    ('milestone_dropped:M1', 'milestone_dropped:M1'),
])
def test_thesis_refusals_are_classified_in_legacy_and_new_audit(tool, raw, reported):
    body = invest_thesis.revision_refusal(raw, invest_thesis.watch_example())
    assert body['errors'][0]['field'] != 'revision'
    assert A.result_summary(tool, json.dumps(body), True)[:2] == ('refused', reported)
    response = {'content': [{'text': json.dumps(body)}], 'isError': True}
    assert invest_run_audit._outcome(tool, response)[0]['reason'] == reported


def test_legacy_database_decoder_requires_an_allowed_reason():
    assert A._db_read_reason('statement_invalid') == 'statement_invalid'
    assert A._db_read_reason('fixture_secret') is None


def test_legacy_runs_keep_refusals_and_dry_run_buy_check(tmp_path):
    office_path, journal_path = tmp_path / 'office.db', tmp_path / 'journal.db'
    with closing(sqlite3.connect(office_path)) as office, closing(sqlite3.connect(journal_path)) as journal:
        seat_events.ensure_schema(office)
        invest_thesis.ensure_schema(journal)

        def event(at, kind, text, **refs):
            seat_events.record_event(office, epoch_id='epoch', actor_id=A.ACTOR, generation=1, incarnation=1,
                                     at=at, kind=kind, text=text, refs=refs)

        event(100, 'lifecycle', 'wake_start', wake_id='a'*32, type='invest_queue')
        event(101, 'tool_call', 'browse', tool='browse')
        event(102, 'tool_result', json.dumps({'result': {'url': 'https://x.com/example/status/123',
              'status': 403, 'text': 'p' * 4500}}), tool='browse', is_error=True)
        event(103, 'tool_call', 'invest_thesis_write', tool='invest_thesis_write')
        event(104, 'tool_result', json.dumps(dict(state='refused', reason='revision_invalid:valuation.cases')),
              tool='invest_thesis_write', is_error=True)
        event(105, 'tool_call', 'invest_thesis_write', tool='invest_thesis_write')
        event(106, 'tool_result', json.dumps(dict(state='appended', seq=1, doc={'text': 'x' * 4600})),
              tool='invest_thesis_write', is_error=False)
        event(107, 'lifecycle', 'wake_end', wake_id='a'*32, outcome='ok')
        journal.execute('INSERT INTO invest_theses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                        ('solana', MINT, 1, 106, A.ACTOR, 'tech', 'trade', 'watch', 'unknown', None,
                         'reason text', json.dumps(dict(strategy='trade', action='watch', readiness={'state': 'unknown'}))))
        office.commit()
        journal.commit()

    report = A.report(office_path, journal_path, since=99)
    [wake] = report['runs']
    assert (wake['trigger'], wake['outcome']) == ('queue', 'ok')
    assert wake['tools']['invest_thesis_write'] == {'calls': 2, 'ok': 1, 'refused': 1}
    assert wake['theses'][0]['action'] == 'watch'
    assert wake['coins'][0]['buy_block'] == 'readiness_mismatch'
    assert report['rollup']['thesis_write'] == {'calls': 2, 'refused': 1, 'share': 0.5}
    assert report['rollup']['refusals']['browse']['x.com:http_403'] == 1
    assert report['rollup']['refusals']['invest_thesis_write']['valuation.cases'] == 1
    assert report['rollup']['coins_by_buy_block'] == {'readiness_mismatch': 1}


def test_host_artifact_fills_audit_even_after_events_expire(tmp_path):
    office_path, journal_path = tmp_path / 'office.db', tmp_path / 'journal.db'
    with closing(sqlite3.connect(office_path)) as office, closing(sqlite3.connect(journal_path)) as journal:
        seat_events.ensure_schema(office)
        invest_thesis.ensure_schema(journal)
        office.commit()
        journal.commit()
    audit = invest_run_audit.start(office_path, actor=A.ACTOR, wake_id='b'*32, at=200,
                                   trigger='mail', journal_path=journal_path,
                                   leases=[dict(item_id=12, network='solana', mint=MINT, lease_epoch=3)])
    call = audit.call('invest_queue_done', {'item_id': 12, 'lease': 'do-not-store'}, 201)
    audit.result(call, 'invest_queue_done', {'content': [{'text': '{"state":"completed","id":12}'}],
                                           'isError': False}, 202)
    audit.finish(203, outcome='ok')

    result = A.report(office_path, journal_path, since=99, details=True)
    [wake] = result['runs']
    assert wake['source'] == 'host_audit'
    assert (wake['claimed'], wake['done']) == ([12], [12])
    assert wake['coins'][0]['buy_block'] == 'buy_revision_required'
    assert wake['tools']['invest_queue_done'] == {'calls': 1, 'ok': 1}
    assert len(wake['capture']) == 2 and 'do-not-store' not in json.dumps(wake)


@pytest.mark.parametrize('extra_event', [False, True])
def test_old_audit_recovers_reason_only_from_matching_legacy_totals(tmp_path, monkeypatch, extra_event):
    office_path, journal_path = tmp_path / 'office.db', tmp_path / 'journal.db'
    wake_id = 'c'*32
    with closing(sqlite3.connect(office_path)) as office, closing(sqlite3.connect(journal_path)) as journal:
        seat_events.ensure_schema(office)
        invest_thesis.ensure_schema(journal)

        def event(at, kind, text, **refs):
            seat_events.record_event(office, epoch_id='epoch', actor_id=A.ACTOR, generation=1, incarnation=1,
                                     at=at, kind=kind, text=text, refs=refs)

        event(100, 'lifecycle', 'wake_start', wake_id=wake_id, type='mail')
        event(101, 'tool_call', 'db_read', tool='db_read')
        if extra_event:
            # Equal outcome and reason totals leave the unmatched call as the only mismatch.
            event(101, 'tool_call', 'db_read', tool='db_read')
        event(102, 'tool_result', '{"state":"unknown","reason":"no such table: hidden_fixture"}',
              tool='db_read', is_error=True)
        event(103, 'lifecycle', 'wake_end', wake_id=wake_id, outcome='ok')
        office.commit()
        journal.commit()

    audit = invest_run_audit.start(office_path, actor=A.ACTOR, wake_id=wake_id, at=100, trigger='mail', journal_path=journal_path)
    monkeypatch.setattr(invest_run_audit, '_outcome', lambda *args: (dict(outcome='unknown', reason='unclassified_error'), {}))
    call = audit.call('db_read', {}, 101)
    audit.result(call, 'db_read', {}, 102)
    audit.finish(103, outcome='ok')
    [run] = A.report(office_path, journal_path, since=99)['runs']
    assert run['refusals']['db_read'] == {('unclassified_error' if extra_event else 'db_read_no_such_table'): 1}
    assert run.get('reasons_recovered_from_events') == (None if extra_event else {'db_read': 1})


def test_event_recovery_rejects_legacy_reasons_that_disagree_with_known_labels():
    totals = {'db_read': Counter(calls=2, unknown=2)}
    captured = Counter(db_read_unavailable=1, unclassified_error=1)
    run = dict(tools=totals, refusals={'db_read': captured.copy()})
    # Old or incomplete events can lack a known reason even if the tool counts match.
    legacy = dict(ended_at=103, tools=totals, refusals={'db_read': Counter(db_read_no_such_table=1)})
    A._recover_event_reasons(run, legacy)
    assert run['refusals']['db_read'] == captured
    assert 'reasons_recovered_from_events' not in run


@pytest.mark.parametrize('old_audit', [False, True])
def test_queue_done_work_not_done_is_preserved_in_rollup(tmp_path, monkeypatch, old_audit):
    office_path, journal_path = tmp_path / 'office.db', tmp_path / 'journal.db'
    wake_id = 'd' * 32
    raw = '{"state":"refused","reason":"work_not_done","field":"check.checked[0]"}'
    with closing(sqlite3.connect(office_path)) as office, closing(sqlite3.connect(journal_path)) as journal:
        seat_events.ensure_schema(office)
        invest_thesis.ensure_schema(journal)
        for at, kind, text, refs in (
                (100, 'lifecycle', 'wake_start', dict(wake_id=wake_id, type='mail')),
                (101, 'tool_call', 'invest_queue_done', dict(tool='invest_queue_done')),
                (102, 'tool_result', raw, dict(tool='invest_queue_done', is_error=True)),
                (103, 'lifecycle', 'wake_end', dict(wake_id=wake_id, outcome='ok'))):
            seat_events.record_event(office, epoch_id='epoch', actor_id=A.ACTOR, generation=1, incarnation=1,
                                     at=at, kind=kind, text=text, refs=refs)
        office.commit()
        journal.commit()
    audit = invest_run_audit.start(office_path, actor=A.ACTOR, wake_id=wake_id, at=100,
                                   trigger='mail', journal_path=journal_path)
    if old_audit:
        monkeypatch.setattr(invest_run_audit, '_outcome', lambda *_: (dict(outcome='refused', reason='unclassified_error'), {}))
    call = audit.call('invest_queue_done', {}, 101)
    audit.result(call, 'invest_queue_done', {'content': [{'text': raw}], 'isError': True}, 102)
    audit.finish(103, outcome='ok')
    report = A.report(office_path, journal_path, since=99, details=True)
    [run] = report['runs']
    assert run['refusals']['invest_queue_done'] == {'work_not_done': 1}
    if old_audit:
        assert run['reasons_recovered_from_events'] == {'invest_queue_done': 1}
    else:
        assert run['capture'][-1]['result']['reason'] == 'work_not_done'


@pytest.mark.parametrize('missing_table_count', [1, 2, 3])
def test_event_recovery_requires_an_exact_mixed_reason_count(missing_table_count):
    totals = {'db_read': Counter(calls=4, unknown=4)}
    captured = Counter(db_read_unavailable=1, db_read_syntax_error=1, unclassified_error=2)
    events = Counter(db_read_unavailable=1, db_read_syntax_error=1, db_read_no_such_table=missing_table_count)
    run = dict(tools=totals, refusals={'db_read': captured.copy()})
    legacy = dict(ended_at=103, tools=totals, refusals={'db_read': events})
    A._recover_event_reasons(run, legacy)
    if missing_table_count == 2:
        assert run['refusals']['db_read'] == events
        assert run['reasons_recovered_from_events'] == {'db_read': 2}
    else:
        assert run['refusals']['db_read'] == captured
        assert 'reasons_recovered_from_events' not in run
