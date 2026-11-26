from contextlib import closing
import json
import sqlite3

from sniper_office.services import omo_misses as M, omo_pipeline as P


def test_review_records_exact_horizons_and_exposes_reason_to_memory(tmp_path):
    journal = tmp_path / 'journal.db'
    tick_db = tmp_path / 'ticks.db'
    mint, pool, other = ('0x' + x * 40 for x in 'abc')
    candidate = dict(network='base', mint=mint, pool=pool, symbol='X', price_usd=1, price_at=1000)
    with closing(sqlite3.connect(tick_db)) as ticks, ticks:
        ticks.execute('CREATE TABLE ticks(at,chain,token,pair,price_usd,source)')
        for at, pair, price in [(1899, pool, 9), (1900, other, 12), (1902, pool, 1.5),
                               (4600, pool, 1.6), (15400, pool, 2.0)]:
            ticks.execute("INSERT INTO ticks VALUES(?,'base',?,?,?,'fixture')", (at, mint, pair, price))

    with closing(sqlite3.connect(journal)) as db, db:
        db.executescript(P.SCHEMA + M.SCHEMA)
        for id, state, reason, orders, verdicts in [
            (1, 'completed', None, [], [dict(candidate, status='pass', reason='thin')]),
            (2, 'completed', None, [dict(candidate, state='refused', reason='hard_gate')], []),
            (3, 'aborted', 'service_restarted', [], []),
            (4, 'completed', None, [dict(candidate, state='queued')], []),
        ]:
            doc = dict(id=id, at=1000, state=state, reason=reason, completed_at=1000,
                       candidate_observations=[candidate], orders=orders, verdicts=verdicts)
            db.execute('INSERT INTO cycles VALUES(?,?,?)', (id, 1000, json.dumps(doc)))

        M.sync(db, 1000)
        M.sample(db, [tick_db], 1902, None)
        first = M.recent(journal)['misses']
        assert {r['decision'] for r in first} == {'pass', 'refusal', 'abort'}
        assert all(r['marks']['15m']['return_pct'] == 50 and not r['missed'] for r in first)

        M.sample(db, [tick_db], 15400, None)
        notes = M.memories(db, 15400)
        assert any('pass (thin)' in note['note'] for note in notes)
        assert any('refusal (hard_gate)' in note['note'] for note in notes)
        assert M.memories(db, 1000 + 86401) == []

    page = M.recent(journal, limit=1)
    row, = page['misses']
    assert row['missed'] and page['next_before_id'] == row['id']
    assert row['marks']['4h']['price_usd'] == 2


def test_late_poll_marks_missing_without_substituting_current_price(tmp_path):
    with closing(sqlite3.connect(tmp_path / 'journal.db')) as db, db:
        db.executescript(P.SCHEMA + M.SCHEMA)
        event = dict(network='base', mint='0x' + 'a' * 40, pool='0x' + 'b' * 40)
        db.execute('INSERT INTO cycles VALUES(?,?,?)', (1, 1000, json.dumps(
            dict(id=1, at=1000, state='aborted', reason='service_restarted', triggers=[event]))))
        M.sync(db, 1000)

        def fetch(**identity):
            raise AssertionError('late provider quote must not replace a missed deadline')

        M.sample(db, [], 2200, fetch)
        row, = M.recent(tmp_path / 'journal.db')['misses']
        assert row['baseline']['state'] == 'unknown'
        assert row['marks']['15m']['state'] == 'unknown'
        assert row['marks']['1h']['state'] == 'pending'
        assert not row['missed']
