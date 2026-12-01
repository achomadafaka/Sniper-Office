import json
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
    result = {key: [] for key in S.FINDING_KEYS}
    result['observations'] = ['x']; result['unknowns'] = ['y']
    assert S.finish(conn, child_id=child['id'], worker='host-1', result=result, now=13)['state'] == 'completed'
    assert S.read(conn, child['id'])['result']['unknowns'] == ['y']


def test_expired_lease_can_be_reclaimed_but_execution_is_forbidden():
    conn = db()
    with pytest.raises(ValueError, match='permission_forbidden'):
        S.create(conn, parent='omo:i', objective='bad', permissions=['execute_orders'], now=1)
    child = S.create(conn, parent='omo:i', objective='recheck evidence', now=1)
    assert S.claim(conn, worker='a', now=2, lease_s=1)[0]['state'] == 'running'
    assert S.claim(conn, worker='b', now=4)[0]['attempts'] == 2
    assert S.transition(conn, child_id=child['id'], state='terminated', now=5)['state'] == 'terminated'
    assert S.finish(conn, child_id=child['id'], worker='b', result=None, now=6)['state'] == 'lease_lost'


def test_result_requires_findings_and_receipt_before_brain_acceptance():
    conn = db()
    child = S.create(conn, parent='omo:i', objective='compare two sources', now=1)
    S.claim(conn, worker='host', now=2)
    with pytest.raises(ValueError, match='finding'):
        S.finish(conn, child_id=child['id'], worker='host', result={'observations': []}, now=3)
    result = {'observations':['a'], 'verified_facts':[], 'source_claims':['claim'], 'inferences':[],
              'speculation':[], 'contradictions':['b'], 'unknowns':['c'], 'evidence_refs':['https://x']}
    assert S.finish(conn, child_id=child['id'], worker='host', result=result, now=3)['state'] == 'completed'
    assert S.accept(conn, child_id=child['id'], parent='omo:i', decision='accepted', now=4)['state'] == 'accepted'
    assert S.accept(conn, child_id=child['id'], parent='omo:i', decision='accepted', now=5)['state'] == 'already_reviewed'


def test_reconcile_never_retries_unknown_execution():
    conn = db()
    child = S.create(conn, parent='omo:i', objective='survive crash', now=1)
    S.claim(conn, worker='host', now=2)
    assert S.reconcile(conn, now=3, live_ids=set(), completed_ids=set()) == [{'id': child['id'], 'state': 'unknown'}]
    assert S.claim(conn, worker='host-2', now=4) == []


def test_launch_persists_scoped_request_and_never_completes_transport_failure(tmp_path):
    conn = db()
    child = S.create(conn, parent='omo:i', objective='inspect protocol', context=[{'kind':'thesis','ref':'t1'}], now=1)
    seen = {}
    def runner(argv, input_bytes):
        seen.update(json.loads(input_bytes))
        return {'outcome': 'timeout', 'stdout': ''}
    result = S.launch_claimed(conn, worker='host', now=2, state_dir=tmp_path, argv=['fixture'], run=runner)
    assert result['state'] == 'failed'
    assert seen['child_id'] == child['id'] and seen['tool_groups'] == ['research', 'browser']
    assert S.read(conn, child['id'])['state'] == 'failed'


def test_launch_uses_child_owned_browser_tab_and_releases_on_completion(tmp_path):
    conn = db()
    child = S.create(conn, parent='omo:i', objective='inspect a source', now=1)
    calls = []
    class Browser:
        def open_child_tab(self, child_id, parent, purpose):
            calls.append(('open', child_id, parent, purpose))
        def release_child_tab(self, child_id):
            calls.append(('release', child_id))
    result = {key: [] for key in S.FINDING_KEYS}
    def runner(argv, input_bytes):
        return {'outcome': 'success', 'stdout': json.dumps({'findings': result}) + '\n'}
    assert S.launch_claimed(conn, worker='host', now=2, state_dir=tmp_path,
                            argv=['fixture'], run=runner, browser=Browser())['state'] == 'completed'
    assert calls[0][0] == 'open' and calls[-1] == ('release', child['id'])
