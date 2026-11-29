from contextlib import closing
import json
import sqlite3

import pytest

from sniper_office.services import omo_lessons as L, omo_pipeline as P


MINT = '3vnDZa5vZ1Tzw6iyCaqHtJW9MHSXV2ViUCCTeauEpump'
POOL = 'ECVhomTFKxnMMkTEC4t3mVDk8ESBphyhspGq7rWRtgLU'
NOW = 1795960000


@pytest.fixture
def db():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.executescript(P.SCHEMA + L.SCHEMA)
        yield conn


def cycle_doc(**changes):
    verdict = dict(symbol='AAA', model_symbol='AAA@s', network='solana', mint=MINT, pool=POOL)
    return dict(id=1, completed_at=NOW, verdicts=[verdict], orders=[dict(verdict, request_id='r1')],
                remember=[dict(topic='tape', note='Treat the new bid as context.', example='AAA')]) | changes


def test_record_links_lesson_to_cycle_coin_and_order(db):
    assert L.record(db, cycle_doc(), NOW) == [1]
    assert db.execute('SELECT cycle_id,network,mint,pool,order_id FROM omo_lessons').fetchone() == (
        1, 'solana', MINT, POOL, 'r1')


def test_cycle_replay_no_duplicates(db):
    L.record(db, cycle_doc(), NOW)
    L.record(db, cycle_doc(), NOW)
    assert db.execute('SELECT COUNT(*) FROM omo_lessons').fetchone() == (1,)


def test_immutable_tables_reject_update_delete_replace(db):
    L.record(db, cycle_doc(), NOW)
    with pytest.raises(sqlite3.IntegrityError, match='append_only'):
        db.execute("UPDATE omo_lessons SET note='changed'")
    with pytest.raises(sqlite3.IntegrityError, match='append_only'):
        db.execute('DELETE FROM omo_lessons')
    db.execute("INSERT OR REPLACE INTO omo_lessons(source,cycle_id,topic,note,tags) VALUES('cycle:1:0',1,'tape','changed','[]')")
    assert db.execute('SELECT note FROM omo_lessons').fetchall() == [('Treat the new bid as context.',)]


def test_backfill_reads_legacy_memory_once(db):
    db.executemany('INSERT INTO memory VALUES(?,?,?)', [('a', 'first', 1), ('b', 'second', 2), ('c', 'third', 3)])
    assert L.backfill(db) == 3
    assert db.execute('SELECT source,tags FROM omo_lessons ORDER BY id').fetchall() == [
        ('legacy:a:1', '[]'), ('legacy:b:2', '[]'), ('legacy:c:3', '[]')]
    db.execute("INSERT INTO memory VALUES('d','next',4)")
    assert L.backfill(db) == 0
    assert db.execute('SELECT COUNT(*) FROM omo_lessons').fetchone() == (3,)


def test_stalk_cycle_records_nothing(db):
    assert L.record(db, cycle_doc(triggers=[{'kind': 'stalk'}]), NOW) == []
    assert db.execute('SELECT COUNT(*) FROM omo_lessons').fetchone() == (0,)


def test_shadow_pipeline_preserves_legacy_memory_and_records_notes(db):
    answer = json.dumps({'verdicts': [], 'remember': [{'topic': 'replay', 'note': 'Wait for the next sample.'}]})
    saved = P.cycle(db, gather=lambda at: {'candidates': []}, reason=lambda *_: {'text': answer},
                    place=lambda *_: None, charts=False, lessons_mode='shadow', clock=lambda: NOW)
    assert saved['state'] == 'completed'
    assert saved['lessons']['recorded'] == 1
    assert db.execute('SELECT topic,note FROM memory').fetchone() == ('replay', 'Wait for the next sample.')
    assert db.execute('SELECT cycle_id,network FROM omo_lessons').fetchone() == (saved['id'], None)
