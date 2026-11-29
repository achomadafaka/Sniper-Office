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


def proposal(**changes):
    return dict(topic='buyers', note='Bid and turnover rose together.', required=['buyers_lead_5m', 'volume_rising'],
                chains=['solana'], stance='favor', horizon_min=15, category='direction') | changes


def frozen_doc(**ctx):
    return cycle_doc(candidate_observations=[dict(network='solana', mint=MINT, pool=POOL, price_usd=1., price_at=NOW-5,
        held_entry_context=dict(at=NOW-5, buys_5m=18, sells_5m=4, buys_1h=75, sells_1h=30,
                                volume_5m_usd=200, volume_1h_usd=1000) | ctx)],
        evidence_receipts=[dict(network='solana', mint=MINT, story_matches=0, flow_60m=dict(state='known', buys=1))])


def test_matching_requires_two_tags_same_chain_and_all_conditions():
    setups = L.features(frozen_doc(), 0, NOW)
    version = L.hypothesis(proposal())
    assert L.match(version, 'solana', setups) == ['buyers_lead_5m', 'volume_rising']
    assert L.match(version, 'base', setups) is None
    assert L.match(version, 'solana', dict(setups, volume_rising=False)) is None
    assert L.hypothesis(proposal(chains=['*'])) is None
    assert L.hypothesis(proposal(required=['volume_rising'])) is None
    disqualified = L.hypothesis(proposal(disqualifiers=['story']))
    assert L.match(disqualified, 'solana', dict(setups, story=None)) is None


def test_post_decision_features_cannot_score():
    feats = L.features(frozen_doc(at=NOW+1), 0, NOW)
    assert feats['buyers_lead_5m'] is None and feats['volume_rising'] is None
    assert feats['story'] is False and feats['no_story'] is True and feats['trader_flow'] is True
    assert L.match(L.hypothesis(proposal()), 'solana', feats) is None


def test_unscorable_tag_rule_is_qualitative():
    version = L.hypothesis(proposal(required=['falsifier_exit', 'story']))
    assert version['scorable'] is False
    assert L.match(version, 'solana', L.features(frozen_doc(), 0, NOW)) is None


def test_remember_drops_unknown_tags_and_unbound_example_and_limits_citations():
    board = [dict(symbol='AAA', model_symbol='AAA@s', network='solana', mint=MINT, pool=POOL)]
    answer = {'verdicts': [{'symbol': 'AAA@s', 'call': 'pass', 'cited_rules': [1, True, 2, '3', 2, 4, 5, 6]}],
              'remember': [dict(proposal(), tags=['story','typo','trader_flow'], example='not on board')]}
    doc = P._parse(json.dumps(answer), board, lessons=True)
    assert doc['remember'][0]['tags'] == ['story', 'trader_flow']
    assert 'example' not in doc['remember'][0]
    assert doc['verdicts'][0]['cited_rules'] == [1, 2, 4, 5]


def test_record_proposal_builds_one_coin_scoped_version(db):
    doc = cycle_doc(remember=[dict(proposal(chains=['*']), example='AAA@s', tags=['volume_rising'])])
    L.record(db, doc, NOW)
    L.record(db, doc, NOW+10)
    assert db.execute('SELECT version,at,chains,category,sources FROM omo_rule_versions').fetchall() == [
        (1, NOW, '["solana"]', 'direction', '[1]')]


def test_shadow_keeps_system_and_package_identical():
    calls = []
    for mode in ('off', 'shadow'):
        with closing(sqlite3.connect(':memory:')) as conn:
            P.cycle(conn, gather=lambda at: {'candidates': []},
                    reason=lambda system, package: calls.append((system, P._json(package))) or {'text': '{"verdicts":[]}'},
                    place=lambda *_: None, lessons_mode=mode, charts=False, clock=lambda: NOW)
    assert calls[0] == calls[1]


def test_record_attribute_error_does_not_stop_completed_cycle(db, monkeypatch):
    def broken(*args):
        raise AttributeError('broken lesson adapter')

    monkeypatch.setattr(L, 'record', broken)
    saved = P.cycle(db, gather=lambda at: {'candidates': []}, reason=lambda *_: {'text': '{"verdicts":[]}'},
                    place=lambda *_: None, charts=False, lessons_mode='shadow', clock=lambda: NOW)
    assert saved['state'] == 'completed'
    assert (saved['lessons']['state'], saved['lessons']['stage']) == ('failed', 'record')
