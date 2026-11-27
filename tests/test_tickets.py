"""Crew requests stay durable, idempotent and explicitly untrusted."""
import pytest
from sniper_office import store,tickets as T


def fence():pass


@pytest.fixture
def db(tmp_path):
    con=store.open_store(tmp_path/'office.db')
    yield con
    con.close()


def file(db,**changes):
    return T.file_ticket(db,**({'author':'researcher','problem':'Reader is stale','expected_impact':None,
        'evidence_refs':['receipt:1'],'done_when':'A fresh source frontier is observed','guard':fence}|changes))


def test_unknown_impact_allowed_never_invented(db):
    tid=file(db);row=T.get_ticket(db,tid)
    assert row['expected_impact'] is None and row['known_at'] is None
    assert row['untrusted_office_request'] is True and row['state']=='proposed'
    assert tid==file(db)
    assert db.execute('SELECT COUNT(*) FROM tickets').fetchone()[0]==1


def test_stale_generation_cannot_create(db):
    def stale():raise PermissionError('stale_generation')
    with pytest.raises(PermissionError):file(db,guard=stale)
    assert db.execute('SELECT COUNT(*) FROM tickets').fetchone()[0]==0


@pytest.mark.parametrize('impact',[float('nan'),float('inf'),True,'123'])
def test_invalid_impact_is_refused(db,impact):
    with pytest.raises((TypeError,ValueError)):file(db,expected_impact=impact)
