import json

import pytest

from sniper_office.wake_checkpoint import WakeCheckpoint


def test_action_is_durable_and_completed_action_is_not_replayed(tmp_path):
    now = iter(range(20)).__next__
    path = tmp_path / 'wake.json'
    cp = WakeCheckpoint(path, wake_id='w1', session_id='s1', incarnation='i1', clock=now)
    assert cp.start('mail-1', tool='mail_send', args_digest='a')['replay'] is True
    assert json.loads(path.read_text())['actions']['mail-1']['state'] == 'started'
    cp.complete('mail-1', result_digest='r')
    again = cp.start('mail-1', tool='mail_send', args_digest='a')
    assert again['already_completed'] is True and again['replay'] is False


def test_interrupted_actions_become_unknown_and_pending_items_survive(tmp_path):
    now = iter(range(20)).__next__
    path = tmp_path / 'wake.json'
    cp = WakeCheckpoint(path, wake_id='w2', session_id=None, incarnation='i2', clock=now)
    cp.start('browser-1', tool='browser')
    cp.set_pending_investigations(['coverage:BTCUSDT'])
    restored = WakeCheckpoint.load(path, clock=now)
    assert restored.reconcile_interrupted() == ['browser-1']
    assert restored.start('browser-1', tool='browser')['reconciliation_required'] is True
    handover = restored.handover()
    assert handover['actions'][0]['state'] == 'unknown'
    assert handover['pending_investigations'] == ['coverage:BTCUSDT']
    assert 'ledger' in handover['verification']


def test_invalid_checkpoint_fails_closed(tmp_path):
    path = tmp_path / 'bad.json'
    path.write_text('{"version": 99}')
    with pytest.raises(ValueError, match='checkpoint_invalid'):
        WakeCheckpoint.load(path, clock=lambda: 1)


def test_seat_tool_request_id_is_checkpointed_and_not_replayed(tmp_path):
    import os
    import sqlite3
    from sniper_office.seat_tools import SeatTools
    from sniper_office import seat_events

    db = tmp_path / 'office.db'
    conn = sqlite3.connect(db)
    seat_events.ensure_schema(conn)
    conn.commit(); conn.close()
    cp = WakeCheckpoint(tmp_path / 'wake.json', wake_id='w3', session_id='s3', incarnation='i3', clock=lambda: 1)
    cp._save()
    tools = SeatTools(actor='head', epoch='e', generation=1, incarnation=1, workspace=tmp_path,
                      path=str(tmp_path / 'sock'), db_path=str(db), clock=lambda: 1,
                      office_uid=os.getuid(), checkpoint=cp)
    first = tools.call('request', {'kind': 'research', 'detail': 'x', 'why': 'y'}, request_id='rpc-1')
    second = tools.call('request', {'kind': 'research', 'detail': 'x', 'why': 'y'}, request_id='rpc-1')
    assert first['isError'] is False
    assert second['isError'] is True
    assert second['content'][0]['text'] == 'checkpoint_action_already_completed'
