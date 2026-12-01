import sqlite3

import pytest

from sniper_office.services import omo_subagents as S


def db():
    conn = sqlite3.connect(':memory:')
    S.ensure_schema(conn)
    return conn


def test_child_is_durable_scoped_and_recoverable():
    conn = db()
    child = S.create(conn, parent='omo:inc-1', objective='test the competing thesis',
                      context=[{'kind':'dossier','ref':'d:1','summary':'known facts'}],
                      independent=True, permissions=['web_search'], now=10)
    assert child['state'] == 'queued' and child['independent'] is True
    claimed = S.claim(conn, worker='host-1', now=11)[0]
    assert claimed['state'] == 'running' and claimed['attempts'] == 1
    assert S.claim(conn, worker='host-2', now=12) == []
    assert S.finish(conn, child_id=child['id'], worker='host-1',
                    result={'observations':['x'], 'inferences':[], 'unknowns':['y']}, now=13)['state'] == 'completed'
    assert S.read(conn, child['id'])['result']['unknowns'] == ['y']


def test_expired_lease_can_be_reclaimed_but_execution_is_forbidden():
    conn = db()
    with pytest.raises(ValueError, match='permission_forbidden'):
        S.create(conn, parent='omo:i', objective='bad', permissions=['execute_orders'], now=1)
    child = S.create(conn, parent='omo:i', objective='recheck evidence', now=1)
    assert S.claim(conn, worker='a', now=2, lease_s=1)[0]['state'] == 'running'
    assert S.claim(conn, worker='b', now=4)[0]['attempts'] == 2
    assert S.transition(conn, child_id=child['id'], state='terminated', now=5)['state'] == 'terminated'
    assert S.finish(conn, child_id=child['id'], worker='b', result={}, now=6)['state'] == 'lease_lost'
