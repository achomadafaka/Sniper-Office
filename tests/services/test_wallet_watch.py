import sqlite3

import pytest

from sniper_office.desk import j7
from sniper_office.services import wallet_watch as W

EV = dict(evidence=['fomo:profile/abc'], at=1795910400.0)


@pytest.fixture
def conn(tmp_path):
    db = W.open_db(tmp_path / 'ww.db')
    yield db
    db.close()


@pytest.fixture
def j7db(tmp_path):
    db = j7.open_db(str(tmp_path / 'j7.db'))
    yield db
    db.close()


def signal(db, sid, trader, side, recv, token='0xtoken', chain='bsc', usd=300.0):
    db.execute('INSERT INTO j7_signals(signal_id,kind,trader_id,chain,token,side,usd,recv_at) VALUES(?,?,?,?,?,?,?,?)',
               (sid, 'fomo', trader, chain, token, side, usd, recv))


def test_add_requires_reason_and_evidence_and_is_not_repeatable(conn):
    assert W.add(conn, actor='omo', wallet='w1', category='notify', reason='', evidence=['x'], at=1.0)['reason'] == 'reason_required'
    assert W.add(conn, actor='omo', wallet='w1', category='notify', reason='r', evidence=[], at=1.0)['reason'] == 'category_or_evidence_invalid'
    assert W.add(conn, actor='omo', wallet='w1', category='notify', reason='r', **EV)['state'] == 'recorded'
    assert W.add(conn, actor='omo', wallet='w1', category='research', reason='r', **EV)['reason'] == 'already_listed'


def test_arm_disarm_remove_replay_and_keep_history(conn):
    W.add(conn, actor='omo', wallet='w1', category='notify', reason='early buyer', **EV)
    W.arm(conn, actor='omo', wallet='w1', reason='watch live', at=2.0)
    assert W.state(conn)['w1'] == dict(listed=True, category='notify', armed=True)
    W.remove(conn, actor='omo', wallet='w1', reason='rug pattern', at=3.0)
    assert W.state(conn)['w1'] | {'category': None} == dict(listed=False, category=None, armed=False)
    hist = W.explain(conn, 'w1')
    assert [h['action'] for h in hist] == ['add', 'arm', 'remove']
    assert hist[-1]['reason'] == 'rug pattern' and W.verify(conn) == (True, None)


def test_arm_refused_for_unlisted_wallet(conn):
    assert W.arm(conn, actor='omo', wallet='nobody', reason='r', at=1.0)['reason'] == 'not_listed'


def test_execution_keys_refused_and_journal_untouched(conn):
    before = W.verify(conn)
    out = W.discover(conn, actor='omo', wallet='w1', source='fomo', reason='r', evidence=[], at=1.0)
    assert out['state'] == 'recorded'
    bad = W._append(conn, 'omo', 'add', 'w2', 1.0, dict(category='notify', reason='r', evidence=['x'], copy=True))
    assert bad['reason'] == 'execution_capability_refused'
    assert W.explain(conn, 'w2') == [] and W.verify(conn) == before


def test_journal_is_append_only(conn):
    W.discover(conn, actor='omo', wallet='w1', source='fomo', reason='r', evidence=['x'], at=1.0)
    with pytest.raises(sqlite3.IntegrityError, match='append_only'):
        conn.execute('DELETE FROM ww_journal')
    with pytest.raises(sqlite3.IntegrityError, match='append_only'):
        conn.execute('UPDATE ww_journal SET actor="x"')


def test_ingest_routes_dedupes_and_recovers_late_rows(conn, j7db):
    W.add(conn, actor='omo', wallet='t1', category='notify', reason='r', **EV)
    W.arm(conn, actor='omo', wallet='t1', reason='r', at=1.0)
    signal(j7db, 's1', 't1', 'buy', 1000.0)
    signal(j7db, 's2', 't1', 'sell', 1001.0)
    assert W.ingest(conn, j7db, now=1002.0) == dict(state='ingested', new=2, seen=2)
    # a burst replay must not duplicate
    assert W.ingest(conn, j7db, now=1003.0)['new'] == 0
    # a late row with an older recv_at, committed after the cursor moved, is still picked up
    signal(j7db, 's0', 't2', 'buy', 999.0)
    assert W.ingest(conn, j7db, now=1004.0)['new'] == 1
    rows = {r['event_id']: r for r in W.pending(conn)}
    assert rows['s1']['route'] == 'discovery' and rows['s1']['notify'] == 1
    assert rows['s2']['route'] == 'investigation' and rows['s2']['notify'] == 1
    assert rows['s0']['notify'] == 0


def test_resolve_marks_event_and_journals_research(conn, j7db):
    signal(j7db, 's1', 't9', 'buy', 5.0)
    W.ingest(conn, j7db, now=6.0)
    out = W.resolve(conn, actor='omo', event_id='s1', verdict='research', reason='fresh token, holder check next', evidence=['x'], at=7.0)
    assert out['state'] == 'recorded'
    assert W.resolve(conn, actor='omo', event_id='s1', verdict='reject', reason='r', evidence=['x'], at=8.0)['reason'] == 'event_not_pending'
    assert W.pending(conn) == []
    assert W.explain(conn, 't9')[0]['action'] == 'research'
