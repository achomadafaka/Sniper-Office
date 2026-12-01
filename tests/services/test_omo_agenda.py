import sqlite3

import pytest

from sniper_office.services import omo_agenda as A


def test_agenda_is_idempotent_and_preserves_model_rationale():
    conn = sqlite3.connect(':memory:')
    first = A.propose(conn, question='What evidence would falsify this thesis?', why_now='The thesis is old',
                      expected_value='Avoid repeating a bad assumption', evidence_plan='Compare later marks', now=10)
    same = A.propose(conn, question='  what evidence would falsify this thesis? ', why_now='changed',
                     expected_value='changed', evidence_plan='changed', now=11)
    assert first['state'] == 'created' and same['state'] == 'existing'
    item = A.claim(conn, owner='omo:1', now=11)[0]
    assert item['why_now'] == 'The thesis is old'
    assert A.complete(conn, task_id=item['id'], owner='omo:1', outcome='Found two falsifiers',
                      follow_ups=['Test the first one on history'], now=12)['state'] == 'completed'
    assert A.read(conn, item['id'])['follow_ups'] == ['Test the first one on history']


def test_expired_claim_is_recoverable_and_wrong_owner_cannot_complete():
    conn = sqlite3.connect(':memory:')
    A.propose(conn, question='Study an unfamiliar technology', why_now='New dependency',
              expected_value='Know whether it changes research coverage', evidence_plan='Read primary docs', now=1)
    item = A.claim(conn, owner='omo:1', now=1, lease_s=1)[0]
    assert A.complete(conn, task_id=item['id'], owner='omo:2', outcome='no', now=1.5)['state'] == 'lease_lost'
    assert A.reap(conn, now=2) == 1
    recovered = A.claim(conn, owner='omo:2', now=2)[0]
    assert recovered['id'] == item['id'] and recovered['attempts'] == 2


def test_completion_requires_evidence_outcome():
    conn = sqlite3.connect(':memory:')
    A.propose(conn, question='Review a missed opportunity', why_now='Recent miss',
              expected_value='Improve future judgment', evidence_plan='Compare forecast to outcome', now=1)
    item = A.claim(conn, owner='omo:1', now=1)[0]
    with pytest.raises(ValueError, match='agenda_outcome_invalid'):
        A.complete(conn, task_id=item['id'], owner='omo:1', outcome='', now=2)
