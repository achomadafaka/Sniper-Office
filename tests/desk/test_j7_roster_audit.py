import json
import sqlite3

import pytest

from test_j7_copy import NOW, thesis, trade

from sniper_office.desk import j7


PUMP = 'So11111111111111111111111111111111111111112'
ROSTER = [
    {'id': 'u-koy', 'handle': 'koy', 'tier': 'armed'},
    {'id': 'u-missing', 'handle': 'missing', 'tier': 'watch'},
    {'id': 'pump:' + PUMP, 'handle': 'pumper', 'tier': 'watch'},
    {'handle': 'slime', 'tier': 'armed'},
]


def listener(tmp_path, now):
    cfg = {'j7_db': str(tmp_path / 'j7.db'), 'traders': ROSTER}
    return j7.Listener(cfg, clock=lambda: now[0]), cfg


def audit(cfg, now, **kwargs):
    from sniper_office.desk import j7_roster_audit

    return j7_roster_audit.report(cfg, now=now, **kwargs)


def test_initial_expected_lists_are_unseen_and_reconnect_invalidates_old_membership(tmp_path):
    now = [NOW]
    lis, cfg = listener(tmp_path, now)
    lis.start_roster_audit([0])
    before = audit(cfg, NOW, diff=True)
    assert [r['state'] for r in before['lists']] == ['unseen', 'unseen']
    assert before['membership'] == {'exact': 0, 'handle_only': 0, 'absent': 0, 'unknown': 4}
    lis.handle(0, 'tracked_fomo', {'fomo_users': [{'fomo_user_id': 'u-koy', 'handle': 'koy'}]})
    lis.handle(0, 'tracked_pump', {'pump_users': []})
    assert audit(cfg, NOW)['membership'] == {'exact': 1, 'handle_only': 0, 'absent': 3, 'unknown': 0}
    lis.reset_roster_account(0)
    lis.handle(0, 'tracked_pump', {'pump_users': []})
    after = audit(cfg, NOW, diff=True)
    assert after['membership'] == {'exact': 0, 'handle_only': 0, 'absent': 1, 'unknown': 3}
    assert after['diff']['unknown'] == ['handle:slime', 'u-koy', 'u-missing']


@pytest.mark.parametrize(('payload', 'state', 'reported', 'parsed'), [
    ({'other_key': []}, 'malformed', None, None),
    ({'fomo_users': {}}, 'malformed', None, None),
    ({'fomo_users': []}, 'complete', 0, 0),
    ({'fomo_users': [{'handle': 'missing'}, {'fomo_user_id': 'u-koy'}]}, 'partial', 2, 1),
    ({'fomo_users': [{'fomo_user_id': 'u-koy'}, {'fomo_user_id': 'u-koy'}]}, 'partial', 2, 1),
])
def test_frame_counts_distinguish_empty_malformed_partial_and_duplicate_rows(tmp_path, payload, state, reported, parsed):
    lis, cfg = listener(tmp_path, [NOW])
    lis.start_roster_audit([0])
    lis.handle(0, 'tracked_fomo', payload)
    result = audit(cfg, NOW)
    row = result['lists'][0]
    assert (row['state'], row['reported_count'], row['parsed_count'], row['received_at']) == (state, reported, parsed, NOW)
    assert result['membership']['absent'] == (2 if state == 'complete' else 0)


def test_audit_reports_fresh_per_kind_hits_overlap_and_read_only_diff(tmp_path, capsys):
    from sniper_office.desk import j7_roster_audit

    lis, cfg = listener(tmp_path, [NOW])
    lis.start_roster_audit([0, 1])
    lis.handle(0, 'tracked_fomo', {'fomo_users': [{'fomo_user_id': 'u-koy', 'handle': 'renamed'}]})
    lis.handle(1, 'tracked_fomo', {'fomo_users': [
        {'fomo_user_id': 'u-koy'}, {'fomo_user_id': 'u-slime', 'handle': 'SLIME'},
        {'fomo_user_id': 'u-other', 'handle': 'missing'},
    ]})
    lis.handle(0, 'tracked_pump', {'pump_users': [{'wallet': PUMP, 'username': 'pumper'}]})
    lis.handle(1, 'tracked_pump', {'pump_users': []})
    p = tmp_path / 'config.json'
    p.write_text(json.dumps(dict(cfg, j7_env=str(tmp_path / 'unused-secret.env'))))
    args = ['--config', str(p)]
    assert j7_roster_audit.main(args, clock=lambda: NOW) == 0
    output = capsys.readouterr().out
    assert 'koy' not in output and PUMP not in output and 'slime' not in output
    assert json.loads(output)['membership'] == {'exact': 2, 'handle_only': 1, 'absent': 1, 'unknown': 0}
    assert j7_roster_audit.main(args + ['--diff'], clock=lambda: NOW) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['diff']['absent'] == ['u-missing']
    assert result['diff']['exact']['u-koy'] == [{'account': 0, 'kind': 'fomo'}, {'account': 1, 'kind': 'fomo'}]
    assert result['diff']['exact']['pump:' + PUMP] == [{'account': 0, 'kind': 'pump'}]
    assert result['diff']['handle_only']['handle:slime'] == [{'account': 1, 'kind': 'fomo', 'id': 'u-slime'}]
    assert result['diff']['remote_only'] == ['u-other']
    assert audit(cfg, NOW + 11, max_age_s=10)['membership']['unknown'] == 4


def test_missing_handles_and_missing_lists_cannot_prove_absence(tmp_path):
    lis, cfg = listener(tmp_path, [NOW])
    lis.start_roster_audit([0, 1])
    lis.handle(0, 'tracked_fomo', {'fomo_users': [{'fomo_user_id': 'u-koy'}]})
    lis.handle(0, 'tracked_pump', {'pump_users': []})
    lis.handle(1, 'tracked_fomo', {'fomo_users': [{'fomo_user_id': 'u-unknown'}]})
    lis.handle(1, 'tracked_pump', {'pump_users': []})
    result = audit(cfg, NOW, diff=True)
    assert result['diff']['unknown'] == ['handle:slime']
    assert result['diff']['remote_only'] == []
    lis.db.execute("DELETE FROM j7_roster_snapshot WHERE account=1 AND kind='pump'")
    assert audit(cfg, NOW, diff=True)['diff']['unknown'] == ['handle:slime', 'pump:' + PUMP]


def test_counter_flush_reports_coverage_and_is_idempotent(tmp_path):
    now = [NOW]
    lis, cfg = listener(tmp_path, now)
    lis.start_roster_audit([0, 1])
    assert audit(cfg, NOW)['tracking'] == dict(since=NOW, through=NOW, last_event_at=None, counts={})
    assert lis.handle(0, 'fomo_event', trade()) == 'accepted'
    assert lis.handle(1, 'fomo_event', trade()) == 'duplicate'
    assert lis.handle(0, 'fomo_event', trade(tid='small', usd=10)) == 'below_size'
    assert lis.handle(0, 'fomo_event', thesis()) == 'accepted'
    now[0] += 3
    assert lis.handle(0, 'fomo_event', {}) == 'not_an_event'
    now[0] += 60
    lis.flush_roster_counts()
    lis.flush_roster_counts()
    result = audit(cfg, now[0])
    assert result['tracking'] == dict(since=NOW, through=NOW + 63, last_event_at=NOW + 3,
                                      counts={'accepted': 2, 'duplicate': 1, 'reject:below_size': 1, 'drop:not_an_event': 1})
    assert result['signals']['by_chain_side'] == [
        {'chain': 'base', 'side': 'buy', 'count': 1}, {'chain': 'base', 'side': 'thesis', 'count': 1},
    ]
    assert result['signals']['events'] == 2 and result['signals']['distinct_traders'] == 1
    assert result['signals']['configured_traders'] == 1 and result['signals']['verified_tracked_traders'] == 0


def test_counter_flush_can_retry_a_busy_database(tmp_path):
    lis, cfg = listener(tmp_path, [NOW])
    lis.start_roster_audit([0])
    assert lis.handle(0, 'fomo_event', trade()) == 'accepted'
    lis.db.execute('PRAGMA busy_timeout=0')
    with sqlite3.connect(cfg['j7_db']) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        lis.flush_roster_counts()
    lis.flush_roster_counts()
    assert audit(cfg, NOW)['tracking']['counts'] == {'accepted': 1}


def test_audit_leaves_missing_or_legacy_database_untouched(tmp_path):
    path = tmp_path / 'old.db'
    cfg = {'j7_db': str(path), 'traders': ROSTER}
    assert audit(cfg, NOW)['state'] == 'database_unavailable'
    assert not path.exists()
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE j7_signals(chain TEXT, side TEXT, recv_at REAL)')
        db.execute('INSERT INTO j7_signals VALUES (?, ?, ?)', ('solana', 'sell', NOW))
    result = audit(cfg, NOW)
    assert result['state'] == 'not_collected' and result['tracking'] is None
    assert result['membership']['unknown'] == len(ROSTER)
    assert result['signals']['by_chain_side'] == [{'chain': 'solana', 'side': 'sell', 'count': 1}]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('j7_signals',)]
