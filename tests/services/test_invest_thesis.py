import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest

from sniper_office.services import invest_receipts as R
from sniper_office.services import invest_thesis as T


NOW = datetime(2026, 11, 29, tzinfo=timezone.utc).timestamp()
DAY = 86400
MINT = '0x' + 'aB' * 20
OTHER = '0x' + 'cD' * 20
IDENTITY = dict(network='bsc', mint=MINT, name='Harbor Tech', ticker='HARB',
                site='https://harbor.example', repo='https://github.com/harbor/project')
PASSAGE = 'The public settlement product supports interval receipts.'
ABOUT = f'Harbor Tech is deployed on BSC at {MINT}. {PASSAGE}'


@pytest.fixture
def db():
    with sqlite3.connect(':memory:') as conn:
        yield conn


def make_receipt(conn, *, url='https://harbor.example/docs', text=ABOUT, kind='web',
                 scope=None, observed=NOW - 30, retrieved=NOW - 1, query=None, structured=None):
    return R.record(conn, actor_id='test', kind=kind, source_url=url, text=text, now=retrieved,
                    query=query or {}, scope=scope or {}, structured=structured,
                    observed_at=observed, observed_basis='published' if observed is not None else 'unknown')


def cite(key, **kwargs):
    return dict(dict(receipt=key, stance='supports', passage=PASSAGE, proves='The feature was described.',
                     does_not_prove='There are no usage numbers here.'), **kwargs)


def claim(number=1, **kwargs):
    return dict(dict(id=f'C{number}', text='Settlement receipts are public.', label='inference', topic='product',
                     scope='subject', importance='material', citations=[], status='uncertain', review_by=NOW + DAY), **kwargs)


def thesis(*claims, **kwargs):
    return dict(dict(identity=IDENTITY, reason='Test the settlement thesis.', strategy='trade', action='watch',
                     readiness={'state': 'researching'}, conviction=40, **{'class': 'unknown'}, class_claims=[],
                     claims=list(claims), changes=[dict(claim=row['id'], why='Record the evidence.') for row in claims],
                     open_questions=['Who uses it?'], invalidators=['The published contracts never execute.'],
                     milestones=[], traders=[]), **kwargs)


def append(conn, doc, seq=0, *, now=NOW, mint=MINT):
    return T.append(conn, network='bsc', mint=mint, actor_id='test', expected_seq=seq, revision=doc, now=now)


def validated(doc, receipts=None, previous=None, now=NOW):
    return T.validate(doc, identity=IDENTITY, previous=previous, receipts=receipts or {}, now=now)


def test_revisions_append_and_history_keeps_every_conviction(db):
    for seq, conviction in enumerate((40, 'unknown', 55)):
        assert append(db, thesis(conviction=conviction), seq, now=NOW + seq)['state'] == 'appended'
    assert [row['conviction'] for row in T.history(db, 'bsc', MINT)] == [55, None, 40]
    assert T.latest(db, 'bsc', MINT)['seq'] == 3
    assert T.revision(db, 'bsc', MINT, 1)['doc']['conviction'] == 40


def test_replace_cannot_rewrite_a_revision(db):
    assert append(db, thesis())['state'] == 'appended'
    db.execute('PRAGMA recursive_triggers=OFF')
    for sql in ('UPDATE invest_theses SET conviction=90', 'DELETE FROM invest_theses',
                'INSERT OR REPLACE INTO invest_theses SELECT * FROM invest_theses'):
        with pytest.raises(sqlite3.IntegrityError, match='append_only'):
            db.execute(sql)
    assert T.latest(db, 'bsc', MINT)['doc']['conviction'] == 40


def test_evm_mint_case_folds_to_one_journal(db):
    assert append(db, thesis())['state'] == 'appended'
    assert append(db, thesis(), 1, mint=MINT.lower())['seq'] == 2
    assert [row['seq'] for row in T.history(db, 'bsc', MINT)] == [2, 1]


def test_concurrent_writers_one_wins_other_stale_seq(tmp_path):
    path = tmp_path / 'journal.sqlite'
    ready = Barrier(2, timeout=5)

    def writer():
        with sqlite3.connect(path, timeout=5) as conn:
            ready.wait()
            return append(conn, thesis())

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [job.result() for job in (pool.submit(writer), pool.submit(writer))]
    assert sorted((row['state'], row.get('reason')) for row in results) == [('appended', None), ('refused', 'stale_seq')]


def test_case1_clone_with_mismatched_mint_is_unverified(db):
    rid = make_receipt(db, text=ABOUT.replace(MINT, OTHER), scope={'entities': [OTHER]})
    doc, reason = validated(thesis(), R.get(db, [rid]))
    assert reason is None and doc['identity_verified'] is False
    verified = claim(label='verified_fact', status='intact', citations=[cite(rid)])
    assert validated(thesis(verified), R.get(db, [rid]))[1] == 'receipt_other_subject:C1'


def test_case4_echoed_claim_counts_as_one_source(db):
    keys = [make_receipt(db, url=f'https://{name}.example/docs') for name in ('a', 'b', 'c')]
    keys.append(make_receipt(db, url='https://history.example/old', kind='fast_omo', text=ABOUT + ' Older reading.'))
    doc, reason = validated(thesis(claim(label='third_party_claim', citations=[cite(key) for key in keys])), R.get(db, keys))
    assert reason is None and doc['claims'][0]['independent_sources'] == 1


def test_citation_needs_exact_passage_and_proof_text(db):
    rid = make_receipt(db)
    receipts = R.get(db, [rid])
    for bad in (cite(rid, passage=PASSAGE.upper()), cite(rid, proves=''), cite(rid, does_not_prove=''), cite(rid, passage='public')):
        doc, reason = validated(thesis(claim(citations=[bad])), receipts)
        assert doc is None and reason == f'citation_invalid:C1:{rid}'


def test_receipt_for_another_coin_cannot_support_subject_claim(db):
    rid = make_receipt(db, kind='market', scope=dict(network='bsc', mint=OTHER))
    assert validated(thesis(claim(citations=[cite(rid)])), R.get(db, [rid]))[1] == 'receipt_other_subject:C1'


def test_chain_fact_cites_exact_query(db):
    query = dict(mint=MINT, sample=20)
    rid = make_receipt(db, kind='chain', text='', query=query, scope=dict(network='bsc', mint=MINT))
    receipts = R.get(db, [rid])
    exact = dict(receipt=rid, stance='supports', chain_query=query, relation='token_accounts',
                 proves='These accounts were in the sample.', does_not_prove='This does not cover the full supply.')
    assert validated(thesis(claim(label='verified_fact', status='intact', citations=[exact])), receipts)[1] is None
    wrong = dict(exact, chain_query={'mint': OTHER, 'sample': 20})
    assert validated(thesis(claim(label='verified_fact', citations=[wrong])), receipts)[1] == f'citation_invalid:C1:{rid}'


def test_claim_id_cannot_be_repurposed(db):
    assert append(db, thesis(claim()))['state'] == 'appended'
    assert append(db, thesis(claim(topic='team')), 1)['reason'] == 'claim_repurposed:C1'
    assert append(db, thesis(), 1)['reason'] == 'claim_dropped:C1'
    assert append(db, thesis(claim(status='invalidated'), changes=[]), 1)['reason'] == 'claim_change_unexplained:C1'


def test_milestone_met_requires_evidence(db):
    event = dict(id='M1', deliverable='Public settlement release', verification='A dated launch document',
                 importance='critical', original_deadline=NOW, deadline=NOW, status='met', history=[], citations=[])
    assert validated(thesis(milestones=[event]))[1] == 'milestone_met_needs_evidence:M1'
    key = make_receipt(db)
    assert validated(thesis(milestones=[dict(event, citations=[cite(key)])]), R.get(db, [key]))[1] is None


def test_missing_trader_thesis_is_recorded_not_reconstructed(db):
    trader = dict(trader_id='observer', thesis_state='not_stored', thesis_receipt=None,
                  horizon='unknown', conviction='unknown', independent_of=[])
    assert validated(thesis(traders=[trader]))[0]['traders'][0] == trader
    rid = make_receipt(db, kind='trader_signal', scope=dict(network='bsc', mint=MINT))
    assert validated(thesis(traders=[dict(trader, thesis_receipt=rid)]), R.get(db, [rid]))[1] == 'trader_thesis_invalid'
    assert validated(thesis(traders=[dict(trader, thesis_state='stored', thesis_receipt=rid)]), R.get(db, [rid]))[1] is None


def test_expired_claim_keeps_old_deadline_when_uncertain(db):
    key = make_receipt(db)
    old = claim(label='verified_fact', status='intact', citations=[cite(key)], review_by=NOW + 5)
    assert append(db, thesis(old))['state'] == 'appended'
    assert T.effective_status(T.latest(db, 'bsc', MINT)['doc']['claims'][0], NOW + 5) == 'uncertain'
    assert append(db, thesis(old), 1, now=NOW + 6)['reason'] == 'review_by_invalid:C1'
    assert append(db, thesis(dict(old, status='uncertain')), 1, now=NOW + 6)['state'] == 'appended'
    assert len(T.claim_history(db, 'bsc', MINT, 'C1')) == 2
    assert T.diff(db, 'bsc', MINT, 1, 2)['claims']['changed']['C1']['status'] == ['intact', 'uncertain']


def test_contrary_or_foreign_citation_does_not_refresh(db):
    old = make_receipt(db, observed=NOW - 2 * DAY)
    newer = make_receipt(db, observed=NOW, retrieved=NOW)
    undated = make_receipt(db, observed=None, retrieved=NOW)
    foreign = make_receipt(db, observed=NOW, retrieved=NOW, scope=dict(network='bsc', mint=OTHER))
    original = claim(label='verified_fact', topic='liquidity', status='uncertain', citations=[cite(old)])
    assert append(db, thesis(original))['state'] == 'appended'
    same = dict(original, citations=[cite(old), cite(newer, stance='contradicts'), cite(undated)])
    assert append(db, thesis(same), 1, now=NOW + 1)['state'] == 'appended'
    assert T.basis_at(db, 'bsc', MINT, 'C1', NOW + 1) == NOW - 2 * DAY
    assert append(db, thesis(dict(same, citations=same['citations'] + [cite(foreign)])), 2, now=NOW + 2)['reason'] == 'receipt_other_subject:C1'


def test_old_event_retrieved_today_remains_old(db):
    dated_text = 'The product launched on October 1, 2025.'
    key = make_receipt(db, text=ABOUT + ' ' + dated_text, observed=None)
    old = claim(label='verified_fact', status='intact', citations=[cite(key, date_passage=dated_text)])
    assert append(db, thesis(old))['reason'] == 'review_by_invalid:C1'


def test_undated_first_party_product_existence_can_only_stay_intact(db):
    key = make_receipt(db, observed=None)
    existence = claim(label='verified_fact', status='intact', detail='product_existence', citations=[cite(key)])
    assert append(db, thesis(existence))['state'] == 'appended'
    assert append(db, thesis(dict(existence, status='strengthening')), 1)['reason'] == 'claim_unverifiable_freshness:C1'


def test_product_test_receipt_required_for_directly_tested(db):
    page = make_receipt(db)
    tested = make_receipt(db, kind='product_test', scope=dict(network='bsc', mint=MINT))
    check = claim(label='directly_tested', status='intact', citations=[cite(page)], test_receipt=page)
    assert append(db, thesis(check))['reason'] == 'directly_tested_needs_product_receipt:C1'
    assert append(db, thesis(dict(check, citations=[cite(tested)], test_receipt=tested)))['state'] == 'appended'


def test_missed_milestone_needs_post_deadline_observation(db):
    event = dict(id='M1', deliverable='Public settlement release', verification='See the release notes',
                 importance='critical', original_deadline=NOW - 120, deadline=NOW - 120,
                 status='missed', history=[])
    undated = make_receipt(db, observed=None)
    assert append(db, thesis(milestones=[dict(event, citations=[cite(undated)])]))['reason'] == 'milestone_missed_needs_evidence:M1'
    measured = make_receipt(db, observed=NOW - 30)
    assert append(db, thesis(milestones=[dict(event, citations=[cite(measured)])]))['state'] == 'appended'


def test_two_propositions_in_one_topic_keep_separate_ids(db):
    one = claim()
    two = claim(2, text='An independent index stores the receipts.')
    assert append(db, thesis(one, two))['state'] == 'appended'
    assert [item['id'] for item in T.latest(db, 'bsc', MINT)['doc']['claims']] == ['C1', 'C2']


def test_changed_proposition_cannot_inherit_old_observation(db):
    key = make_receipt(db)
    original = claim(label='verified_fact', status='intact', citations=[cite(key)])
    assert append(db, thesis(original))['state'] == 'appended'
    undated = make_receipt(db, observed=None, retrieved=NOW + 1)
    revised = dict(original, text='The product has paid users.', citations=[cite(undated)])
    assert append(db, thesis(revised), 1, now=NOW + 1)['reason'] == 'claim_unverifiable_freshness:C1'


def test_journal_time_cannot_move_back_past_existing_revision(db):
    assert append(db, thesis())['state'] == 'appended'
    receipt = append(db, thesis(), 1, now=NOW - 1)
    assert receipt['state'] == 'refused' and receipt['reason'] == 'clock_regressed'


def test_verified_identity_needs_two_distinct_paths_and_upstream_sources(db):
    site = make_receipt(db)
    repo = make_receipt(db, url=IDENTITY['repo'] + '/docs', kind='repo', text=ABOUT + ' Repository notes.')
    receipts = R.get(db, [site, repo])
    doc = thesis(claim(citations=[cite(site), cite(repo)]))
    assert validated(doc, receipts)[0]['identity_verified'] is True
    doc['claims'][0]['citations'][1]['restates'] = site
    assert validated(doc, receipts)[0]['identity_verified'] is False
