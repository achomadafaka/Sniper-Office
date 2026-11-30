import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import json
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
DIMENSIONS = ('technology', 'originality', 'feasibility', 'execution', 'market_demand', 'competitive_advantage',
              'token_value_capture', 'valuation', 'trader_conviction', 'evidence_quality', 'downside_risk',
              'upside_potential', 'community_quality_organic_adoption')
MODULES = ('product_test', 'technical', 'team', 'competitors', 'historical_analogues', 'market_size',
           'tokenomics', 'valuation', 'contradicting_search')


def test_revision_repairs_include_validator_compatible_examples():
    reply = T.revision_refusal('revision_invalid:valuation.cases')
    cases = reply['errors'][0]['example']
    assert set(cases) == {'bear', 'base', 'bull'}
    assert all(T._scenario(row, 'unknown', name) for name, row in cases.items())
    assert 'Example:' in reply['message']
    search = T.revision_refusal('contradicting_search_required')['errors'][0]
    assert search['field'] == 'modules.contradicting_search.receipts' and search['example']['status'] == 'completed'
    wrong = T.revision_refusal('research_receipt_other_subject:modules.technical.receipts')['errors'][0]
    assert wrong['example'] == ['<same_coin_host_receipt_id>']


def test_thesis_text_limit_is_1500_characters():
    assert T.revision_schema()['properties']['reason']['maxLength'] == 1500
    assert T._text('a'*1500) and not T._text('a'*1501)


@pytest.fixture
def db():
    with sqlite3.connect(':memory:') as conn:
        yield conn


def make_receipt(conn, *, url='https://harbor.example/docs', text=ABOUT, kind='web',
                 scope=None, observed=NOW - 30, retrieved=NOW - 1, query=None, structured=None, http_status=None,
                 actor='test', **host_fields):
    return R.record(conn, actor_id=actor, kind=kind, source_url=url, text=text, now=retrieved,
                    query=query or {}, scope=scope or {}, structured=structured, http_status=http_status,
                    observed_at=observed, observed_basis='published' if observed is not None else 'unknown', **host_fields)


def cite(key, **kwargs):
    return dict(dict(receipt=key, stance='supports', passage=PASSAGE, proves='The feature was described.',
                     does_not_prove='There are no usage numbers here.'), **kwargs)


def claim(number=1, **kwargs):
    return dict(dict(id=f'C{number}', text='Settlement receipts are public.', label='inference', topic='product',
                     scope='subject', importance='material', citations=[], status='uncertain', review_by=NOW + DAY), **kwargs)


def valuation():
    case = dict(mcap_usd='unknown', future_supply='unknown', implied_token_price='unknown',
                dilution_adjusted_multiple='unknown', horizon_days=90, key_assumptions=[], comparables=[],
                uncertainty='There is no measured price or supply yet.', what_must_happen='Measure the supply first.')
    return dict(mcap_usd='unknown', fdv_usd='unknown', circulating_supply='unknown', price_usd='unknown',
                receipts=[], cases={name: dict(case) for name in ('bear', 'base', 'bull')}, bull_history=[])


def thesis(*claims, **kwargs):
    assessment = {dim: dict(score='unknown', receipts=[]) for dim in DIMENSIONS}
    assessment['token_value_capture']['state'] = 'unknown'
    modules = {name: dict(status='unavailable', reason='Evidence unavailable.', receipts=[]) for name in MODULES}
    return dict(dict(identity=IDENTITY, reason='Test the settlement thesis.', strategy='trade', action='watch',
                     review_tier='health_check', demand_driver='attention', why_in='Settlement may gain users.',
                     readiness={'state': 'researching'}, conviction=40, **{'class': 'unknown'}, class_claims=[],
                     claims=list(claims), changes=[dict(claim=row['id'], why='Record the evidence.') for row in claims],
                     open_questions=['Who uses it?'], invalidators=['The published contracts never execute.'],
                     milestones=[], traders=[], conflicts='Evidence remains incomplete.', chart_nudge=0,
                     conviction_explain=dict(drivers=['Working tests'], deductions=['No measured adoption'],
                                             cause='Initial assessment.'),
                     assessment=assessment, modules=modules, valuation=valuation()), **kwargs)


def append(conn, doc, seq=0, *, now=NOW, mint=MINT, positions=()):
    return T.append(conn, network='bsc', mint=mint, actor_id='test', expected_seq=seq, revision=doc, now=now,
                    positions=positions)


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
    assert validated(thesis(verified, action='buy'), R.get(db, [rid]))[1] == 'receipt_other_subject:C1'


def test_case4_echoed_claim_counts_as_one_source(db):
    keys = [make_receipt(db, url=f'https://{name}.example/docs') for name in ('a', 'b', 'c')]
    keys.append(make_receipt(db, url='https://history.example/old', kind='fast_omo', text=ABOUT + ' Older reading.'))
    doc, reason = validated(thesis(claim(label='third_party_claim', citations=[cite(key) for key in keys])), R.get(db, keys))
    assert reason is None and doc['claims'][0]['independent_sources'] == 1


@pytest.mark.parametrize('kind', ['fomo_profile', 'fomo_following', 'fomo_activity', 'fomo_thesis', 'trader_signal'])
def test_trader_receipts_do_not_count_as_independent_or_support_third_party_claims(db, kind):
    receipt = make_receipt(db, url='https://provider.example/reading', kind=kind)
    written = R.get(db, [receipt])[receipt]
    assert written['independent'] == 0
    assert R.source_type(written, IDENTITY) == 'trader'
    cited = [cite(receipt)]
    # Previously recorded receipts may have an independent bit set.
    legacy = {receipt: dict(written, independent=1)}
    inferred, reason = validated(thesis(claim(citations=cited)), legacy)
    assert reason is None and inferred['claims'][0]['independent_sources'] == 0
    row = claim(label='third_party_claim', citations=cited)
    assert validated(thesis(row, action='buy'), legacy)[1] == 'label_unsupported:C1'
    separate = make_receipt(db, url='https://index.example/guide', text=ABOUT + ' Independent observation.')
    legacy.update(R.get(db, [separate]))
    accepted, reason = validated(thesis(dict(row, citations=[*cited, cite(separate)])), legacy)
    assert reason is None and accepted['claims'][0]['independent_sources'] == 1


@pytest.mark.parametrize('kind', ['search', 'fast_omo'])
def test_discovery_receipt_cannot_support_verified_fact(db, kind):
    key = make_receipt(db, kind=kind)
    row = claim(label='verified_fact', status='intact', citations=[cite(key)])
    assert append(db, thesis(row, action='buy'))['reason'] == 'label_unsupported:C1'


def test_dated_search_passage_cannot_validate_buy_readiness(db):
    dated = 'The contract was listed on November 29, 2026.'
    key = make_receipt(db, kind='search', text=ABOUT + ' ' + dated, observed=None)
    row = claim(label='inference', status='intact', citations=[cite(key, date_passage=dated)])
    saved = append(db, thesis(row))['doc']
    assert not T.readiness_claims_current(dict(saved, readiness=readiness()), NOW)
    new_search = make_receipt(db, kind='search', observed=None, retrieved=NOW + 1)
    buy = with_search(thesis(row, action='buy', readiness=readiness()), new_search)
    assert append(db, buy, 1, now=NOW + 1)['reason'] == 'readiness_claims_invalid'


def test_search_passage_cannot_refresh_a_firm_third_party_claim(db):
    dated = 'The contract was listed on November 29, 2026.'
    key = make_receipt(db, kind='search', text=ABOUT + ' ' + dated, observed=None)
    row = claim(label='third_party_claim', status='intact', citations=[cite(key, date_passage=dated)])
    assert append(db, thesis(row, action='buy'))['reason'] == 'claim_unverifiable_freshness:C1'


def test_citation_needs_exact_passage_and_proof_text(db):
    rid = make_receipt(db)
    receipts = R.get(db, [rid])
    for bad in (cite(rid, passage=PASSAGE.upper()), cite(rid, proves=''), cite(rid, does_not_prove=''), cite(rid, passage='public')):
        doc, reason = validated(thesis(claim(citations=[bad]), action='buy'), receipts)
        assert doc is None and reason == f'citation_invalid:C1:{rid}'


def test_receipt_for_another_coin_cannot_support_subject_claim(db):
    rid = make_receipt(db, kind='market', scope=dict(network='bsc', mint=OTHER))
    assert validated(thesis(claim(citations=[cite(rid)]), action='buy'), R.get(db, [rid]))[1] == 'receipt_other_subject:C1'


@pytest.mark.parametrize('wake', [None, {'wake_id': 'host-wake', 'leases': []}], ids=['legacy', 'live-wake'])
def test_chain_fact_cites_exact_query(db, wake):
    query = dict(mint=MINT, sample=20)
    rid = make_receipt(db, kind='chain', text='', query=query, scope=dict(network='bsc', mint=MINT), wake_context=wake)
    receipts = R.get(db, [rid])
    exact = dict(receipt=rid, stance='supports', chain_query=query, relation='token_accounts',
                 proves='These accounts were in the sample.', does_not_prove='This does not cover the full supply.')
    doc, reason = validated(thesis(claim(label='verified_fact', status='intact', citations=[exact])), receipts)
    assert reason is None and [row['citations'][0]['chain_query'] for row in doc['claims']] == [query]
    wrong = dict(exact, chain_query={'mint': OTHER, 'sample': 20})
    stamped = dict(exact, chain_query=dict(query, **{R.WAKE_CONTEXT: wake or {'wake_id': 'supplied'}}))
    for invalid in (wrong, stamped):
        assert validated(thesis(claim(label='verified_fact', citations=[invalid]), action='buy'),
                         receipts)[1] == f'citation_invalid:C1:{rid}'


@pytest.mark.parametrize('kind, query', [('web', {'mint': MINT}), ('chain', ['invalid'])])
def test_chain_query_citation_requires_a_chain_receipt_with_object_arguments(db, kind, query):
    key = make_receipt(db, kind=kind, text='', query=query, scope=dict(network='bsc', mint=MINT))
    citation = dict(receipt=key, stance='supports', chain_query={'mint': MINT}, relation='token_accounts',
                    proves='Account balances at capture.', does_not_prove='Balances at other times.')
    doc, reason = validated(thesis(claim(citations=[citation]), action='buy'), R.get(db, key))
    assert doc is None and reason == f'citation_invalid:C1:{key}'


def test_claim_id_cannot_be_repurposed(db):
    assert append(db, thesis(claim()))['state'] == 'appended'
    assert append(db, thesis(claim(topic='team'), action='buy'), 1)['reason'] == 'claim_repurposed:C1'
    assert append(db, thesis(action='buy'), 1)['reason'] == 'claim_dropped:C1'
    assert append(db, thesis(claim(status='invalidated'), action='buy', changes=[]), 1)['reason'] == 'claim_change_unexplained:C1'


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
    assert append(db, thesis(old, action='buy'), 1, now=NOW + 6)['reason'] == 'review_by_invalid:C1'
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
    assert append(db, thesis(dict(same, citations=same['citations'] + [cite(foreign)]), action='buy'), 2, now=NOW + 2)['reason'] == 'receipt_other_subject:C1'


def test_old_event_retrieved_today_remains_old(db):
    dated_text = 'The product launched on October 1, 2025.'
    key = make_receipt(db, text=ABOUT + ' ' + dated_text, observed=None)
    old = claim(label='verified_fact', status='intact', citations=[cite(key, date_passage=dated_text)])
    assert append(db, thesis(old, action='buy'))['reason'] == 'review_by_invalid:C1'


def test_undated_first_party_product_existence_can_only_stay_intact(db):
    key = make_receipt(db, observed=None)
    existence = claim(label='verified_fact', status='intact', detail='product_existence', citations=[cite(key)])
    identity = dict(IDENTITY, receipts=[market_links(db)])
    assert append(db, thesis(existence, identity=identity))['state'] == 'appended'
    assert append(db, thesis(dict(existence, status='strengthening'), identity=identity, action='buy'), 1)['reason'] == 'claim_unverifiable_freshness:C1'


def test_product_test_receipt_required_for_directly_tested(db):
    page = make_receipt(db)
    tested = make_receipt(db, kind='product_test', scope=dict(network='bsc', mint=MINT))
    check = claim(label='directly_tested', status='intact', citations=[cite(page)], test_receipt=page)
    assert append(db, thesis(check, action='buy'))['reason'] == 'directly_tested_needs_product_receipt:C1'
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
    assert append(db, thesis(revised, action='buy'), 1, now=NOW + 1)['reason'] == 'claim_unverifiable_freshness:C1'


def test_journal_time_cannot_move_back_past_existing_revision(db):
    assert append(db, thesis())['state'] == 'appended'
    receipt = append(db, thesis(), 1, now=NOW - 1)
    assert receipt['state'] == 'refused' and receipt['reason'] == 'clock_regressed'


def market_links(db, *, network='bsc', mint=MINT, base=MINT, provider='dexscreener', url=IDENTITY['site'] + '/docs',
                 observed=NOW - 30, retrieved=NOW - 1):
    return make_receipt(db, kind='market', url=None, text='', scope=dict(network=network, mint=mint),
                        structured=dict(provider=provider, provider_claim=dict(
                            reserves=dict(base_token=base, quote_token=MINT),
                            listed_links=[dict(kind='website', url=url)])), observed=observed, retrieved=retrieved)


def test_verified_identity_needs_two_distinct_paths_and_upstream_sources(db):
    site = make_receipt(db)
    repo = make_receipt(db, url=IDENTITY['repo'], kind='repo', text=ABOUT + ' Repository notes.')
    market = market_links(db)
    receipts = R.get(db, [site, repo, market])
    doc = thesis(claim(citations=[cite(site), cite(repo)]))
    assert validated(doc, R.get(db, [site, repo]))[0]['identity_verified'] is False
    doc['identity'] = dict(IDENTITY, receipts=[market])
    anchored = append(db, doc)['doc']
    assert anchored['identity_verified'] is True
    assert anchored['identity_anchor_receipts'] == [market]
    assert anchored['identity_anchor_at'] == NOW - 30
    doc['claims'][0]['citations'][1]['restates'] = site
    assert validated(doc, receipts)[0]['identity_verified'] is False


@pytest.mark.parametrize('mismatch', [
    {'network': 'base'}, {'mint': OTHER}, {'base': OTHER}, {'provider': 'other'},
    {'url': 'http://harbor.example/docs'}, {'url': 'https://harbor.example/open-community'},
    {'url': 'https://harbor.example/doc'},
    {'url': 'https://fake.harbor.example'}, {'url': 'https://harbor.example.evil.test'},
])
def test_unrelated_market_link_cannot_anchor_project_identity(db, mismatch):
    site = make_receipt(db)
    repo = make_receipt(db, url=IDENTITY['repo'], kind='repo', text=ABOUT + ' Repository notes.')
    market = market_links(db, **mismatch)
    doc = thesis(claim(citations=[cite(site), cite(repo)]), identity=dict(IDENTITY, receipts=[market]))
    saved = append(db, doc)['doc']
    assert saved['identity_verified'] is False
    assert saved['identity_anchor_receipts'] == []


def test_social_platform_root_does_not_anchor_an_arbitrary_account(db):
    site = make_receipt(db)
    account = make_receipt(db, url='https://x.com/evil', text=ABOUT + ' Profile notes.')
    market = market_links(db, url='https://x.com/')
    identity = dict(IDENTITY, accounts=['https://x.com/evil'], receipts=[market])
    row = claim(citations=[cite(site), cite(account)])
    assert append(db, thesis(row, identity=identity))['doc']['identity_verified'] is False


def test_site_root_anchors_only_the_declared_own_host(db):
    site = make_receipt(db, url=IDENTITY['site'])
    repo = make_receipt(db, url=IDENTITY['repo'], kind='repo', text=ABOUT + ' Repository notes.')
    market = market_links(db, url=IDENTITY['site'])
    identity = dict(IDENTITY, receipts=[market])
    row = claim(citations=[cite(site), cite(repo)])
    assert append(db, thesis(row, identity=identity))['doc']['identity_verified']


@pytest.mark.parametrize('root', ['https://pump.fun', 'https://community-publisher.example'])
def test_root_anchor_cannot_corroborate_deep_user_content(db, root):
    site = make_receipt(db, url=root + '/users/evil')
    repo = make_receipt(db, url=IDENTITY['repo'], kind='repo', text=ABOUT + ' Repository notes.')
    market = market_links(db, url=root + '/')
    identity = dict(IDENTITY, site=root, receipts=[market])
    row = claim(citations=[cite(site), cite(repo)])
    stored = append(db, thesis(row, identity=identity))['doc']
    assert not stored['identity_verified']
    assert stored['claims'][0]['citations'][0]['source_type'] == 'secondary'


def test_identity_anchor_refuses_an_observation_newer_than_its_fetch(db):
    site = make_receipt(db)
    repo = make_receipt(db, url=IDENTITY['repo'], kind='repo', text=ABOUT + ' Repository notes.')
    market = market_links(db, observed=NOW)
    identity = dict(IDENTITY, receipts=[market])
    row = claim(citations=[cite(site), cite(repo)])
    assert append(db, thesis(row, identity=identity))['doc']['identity_anchor_receipts'] == []


def test_thesis_uses_newest_host_repo_default_even_when_old_metadata_is_cited(db):
    api = 'https://api.github.com/repos/harbor/project'

    def metadata(branch, at):
        raw = json.dumps(dict(full_name='harbor/project', default_branch=branch))
        return make_receipt(db, kind='repo', url=api, text=raw, observed=None, retrieved=at, http_status=200,
                            structured=dict(status=200, url=api, response_url=api, text=raw, offset=0,
                                            truncated=False, next_offset=None, text_length=len(raw)))

    old = metadata('main', NOW - 30)
    latest = metadata('trunk', NOW - 20)
    site = make_receipt(db)
    market = market_links(db)
    identity = dict(IDENTITY, receipts=[market, old])
    prior = make_receipt(db, url=IDENTITY['repo'] + '/blob/main/README.md', kind='repo', text=ABOUT + ' Old notes.')
    current = make_receipt(db, url=IDENTITY['repo'] + '/blob/trunk/README.md', kind='repo', text=ABOUT + ' New notes.')
    first = append(db, thesis(claim(citations=[cite(site), cite(prior)]), identity=identity))['doc']
    assert not first['identity_verified']
    assert latest not in identity['receipts']
    second = append(db, thesis(claim(citations=[cite(site), cite(current)]), identity=identity), 1)['doc']
    assert second['identity_verified']


def test_one_anchored_path_does_not_make_another_witness_primary(db):
    site = make_receipt(db)
    repo = make_receipt(db, url=IDENTITY['repo'], kind='repo', text=ABOUT + ' Repository notes.')
    market = market_links(db)
    identity = dict(IDENTITY, receipts=[market])
    row = claim(citations=[cite(site), cite(repo)])
    stored = append(db, thesis(row, identity=identity))['doc']
    assert stored['identity_verified']
    assert [item['source_type'] for item in stored['claims'][0]['citations']] == ['primary', 'secondary']
    claim_from_repo = dict(row, label='team_claim', status='intact', citations=[cite(repo)])
    assert append(db, thesis(claim_from_repo, identity=identity, action='buy'), 1)['reason'] == 'label_unsupported:C1'


@pytest.mark.parametrize('kind', ['search', 'fast_omo', 'trader_signal'])
def test_discovery_and_trader_receipts_do_not_support_valuation_numbers(db, kind):
    key = make_receipt(db, kind=kind)
    doc = thesis()
    doc['valuation'].update(price_usd=1, receipts=[key])
    assert append(db, doc)['reason'] == 'valuation_needs_exact_coin'


def readiness(state='ready_trade', claims=('C1',)):
    return dict(state=state, edge='Early adoption by integrators', material_supporting_claims=list(claims),
                critical_uncertainties=['Whether users remain'], why_buy_anyway='Contracts are deployed.',
                why_now='The integration is pending.', alternative='Wait for a deployment receipt.',
                risk_acceptance='The book can lose the clip.', horizon_days=14)


def with_search(doc, key):
    doc['modules']['contradicting_search'] = dict(status='partial', reason='First query returned.', receipts=[key])
    return doc


def position(*claims, strategy='trade'):
    first = dict(order_id='open-order', seq=1, at=NOW, strategy=strategy, material_supporting_claims=list(claims),
                 bull_at=dict(implied_token_price=2, mcap_usd=200), thesis_seq=1, reason='frozen_replay_entry')
    return dict(order_id='open-order', network='bsc', mint=MINT.lower(), pool='0x'+'ed'*20, filled_at=NOW,
                basis=first, entry_basis=first, basis_history=[first])


def exit_revision(*claims, kind='core_claim_false', details=None, **kwargs):
    row = dict(order_id='open-order', kind=kind, claims=[item['id'] for item in claims], new_material=[],
               impact_on_expected_outcome='There is less reason to expect settlement usage.')
    row.update(details or {})
    return thesis(*claims, action='exit', exit=row, **kwargs)


def exit_evidence(db, *, topic='deployed', kind='web', count=1, strategy='trade', entry_action='watch'):
    source = make_receipt(db)
    start = [claim(i, topic=topic, label='verified_fact', status='intact', citations=[cite(source)])
             for i in range(1, count + 1)]
    entry = thesis(*start, strategy=strategy, demand_driver='utility', action=entry_action)
    if entry_action == 'buy':
        entry['readiness'] = readiness(claims=tuple(claim['id'] for claim in start))
        with_search(entry, make_receipt(db, kind='search', observed=None))
    assert append(db, entry)['state'] == 'appended'
    update = 'The public settlement program has stopped issuing interval receipts.'
    observation = make_receipt(db, kind=kind, observed=NOW + 1, retrieved=NOW + 1,
                               text=ABOUT + ' ' + update, scope=dict(network='bsc', mint=MINT))
    end = [dict(earlier, label='contradicted', status='invalidated',
                citations=[cite(observation, passage=update, stance='contradicts')]) for earlier in start]
    return start, end


def test_assessment_needs_every_dimension_with_receipts(db):
    doc = thesis()
    missing = doc['assessment'].pop('community_quality_organic_adoption')
    buy = dict(doc, action='buy')
    assert append(db, buy).get('reason') == 'assessment_incomplete'
    sparse = append(db, doc)
    assert sparse['doc']['assessment']['community_quality_organic_adoption'] == {'score': 'unknown', 'receipts': []}
    doc['assessment']['community_quality_organic_adoption'] = dict(missing, score=75)
    assert append(db, doc, 1).get('reason') == 'dimension_unsupported:community_quality_organic_adoption'
    doc['assessment']['community_quality_organic_adoption']['receipts'] = [make_receipt(db)]
    assert append(db, doc, 1)['state'] == 'appended'


@pytest.mark.parametrize('strategy', ['trade', 'investment'])
def test_position_strategy_conversion_requires_full_assessment_even_on_watch(db, strategy):
    claim_receipt = make_receipt(db, scope=dict(network='bsc', mint=MINT))
    supported = claim(label='verified_fact', status='intact', citations=[cite(claim_receipt)])
    doc = thesis(supported, strategy=strategy, demand_driver='utility', strategy_reason='The holding horizon changed.',
                 readiness=readiness('ready_invest' if strategy == 'investment' else 'ready_trade'))
    dimension = doc['assessment'].pop('technology')
    held = [position('C1', strategy='trade' if strategy == 'investment' else 'investment')]
    assert append(db, doc, positions=held)['reason'] == 'assessment_incomplete'
    doc['assessment']['technology'] = dimension
    assert append(db, doc, positions=held)['state'] == 'appended'


@pytest.mark.parametrize('action', ['hold', 'exit'])
def test_investment_hold_and_exit_require_full_assessment(db, action):
    _, [changed] = exit_evidence(db, strategy='investment')
    held = [position('C1', strategy='investment')]
    overrides = dict(strategy='investment', demand_driver='revenue')
    doc = exit_revision(changed, **overrides) if action == 'exit' else thesis(changed, action=action, **overrides)
    dimension = doc['assessment'].pop('technology')
    assert append(db, doc, 1, now=NOW+2, positions=held)['reason'] == 'assessment_incomplete'
    doc['assessment']['technology'] = dimension
    assert append(db, doc, 1, now=NOW+2, positions=held)['state'] == 'appended'


@pytest.mark.parametrize('parts', [('assessment', 'technology'), ('modules', 'technical'), ('modules', 'contradicting_search')])
def test_assessment_and_modules_reject_evidence_bound_to_another_coin(db, parts):
    section, name = parts
    search = name == 'contradicting_search'
    metadata = dict(kind='search', observed=None) if search else {}
    foreign = make_receipt(db, scope=dict(network='bsc', mint=OTHER), **metadata)
    exact = make_receipt(db, scope=dict(network='bsc', mint=MINT.lower()), **metadata)
    doc = thesis(review_tier='full_reassessment' if search else 'health_check')
    entry = dict(score=75) if section == 'assessment' else dict(status='completed')
    doc[section][name] = dict(entry, receipts=[exact, foreign])
    refused = append(db, doc)
    assert refused['state'] == 'refused'
    assert refused['errors'][0]['field'] == f'{section}.{name}.receipts'
    doc[section][name]['receipts'] = [exact]
    assert append(db, doc)['state'] == 'appended'


def test_nonbuy_watch_keeps_valid_claims_and_records_only_bounded_text_for_bad_ones(db):
    valid = claim()
    bad = claim(2, text='A' * 500, label='verified_fact', status='intact',
                citations=[cite('missing-receipt')], test_receipt='another-missing-receipt')
    revision = thesis(valid, bad, **{'class': 'tech'}, class_claims=['C2'],
                      readiness=dict(state='ready_trade', material_supporting_claims=['C2']), open_questions=[])
    result = append(db, revision)
    assert result['state'] == 'appended', result
    assert [(item['claim_id'], item['reason']) for item in result['dropped_claims']] == [
        ('C2', 'receipt_unknown:another-missing-receipt')]
    assert result['dropped_claims'][0]['errors']
    saved = result['doc']
    assert [item['id'] for item in saved['claims']] == ['C1']
    note, = saved['unverified_notes']
    assert set(note) == {'claim_id', 'index', 'text', 'reason'}
    assert note['claim_id'] == 'C2' and 0 < len(note['text']) < len(bad['text'])
    assert 'missing-receipt' not in set(T._refs(saved))
    assert saved['class'] == 'unknown' and saved['class_claims'] == []
    assert saved['readiness'] == dict(state='watch', material_supporting_claims=[])
    assert saved['open_questions']
    assert append(db, dict(revision, action='buy'), 1)['reason'] == 'receipt_unknown:another-missing-receipt'
    assert append(db, thesis(action='add'), 1)['reason'] == 'revision_invalid:action'


def test_rejected_claim_receipt_cannot_complete_an_identity_anchor(db):
    site = make_receipt(db)
    repo = make_receipt(db, url=IDENTITY['repo'], kind='repo', text=ABOUT + ' Repository notes.')
    identity = dict(IDENTITY, receipts=[market_links(db)])
    valid = claim(citations=[cite(site)])
    rejected = claim(2, status='unverified', citations=[cite(repo)])
    first = append(db, thesis(valid, rejected, identity=identity))['doc']
    assert not first['identity_verified'] and first['identity_anchor_receipts'] == []
    assert repo not in set(T._refs(first))
    second = append(db, thesis(valid, dict(rejected, status='uncertain'), identity=identity), 1)['doc']
    assert second['identity_verified']


@pytest.mark.parametrize('invalid_id', ['C0', 'C01', 'memo ' * 120, 3], ids=['zero', 'leading-zero', 'free-text', 'number'])
def test_unverified_note_does_not_echo_an_invalid_claim_id(db, invalid_id):
    doc = thesis(claim())
    doc['claims'][0]['id'] = invalid_id
    result = append(db, doc)
    assert result['state'] == 'appended'
    assert result['dropped_claims'][0]['claim_id'] is None
    assert result['doc']['unverified_notes'][0]['claim_id'] is None


def test_dropped_claim_id_keeps_its_historical_meaning_for_later_buys(db):
    assert append(db, thesis(claim()))['state'] == 'appended'
    change = thesis(claim(topic='team'))
    refused = append(db, change, 1)
    assert refused['state'] == 'appended' and refused['doc']['claims'] == []
    assert refused['dropped_claims'][0]['reason'] == 'claim_repurposed:C1'
    assert append(db, thesis(), 2)['state'] == 'appended'
    assert append(db, dict(change, action='buy'), 3)['reason'] == 'claim_repurposed:C1'
    assert [row['seq'] for row in T.claim_history(db, 'bsc', MINT, 'C1')] == [1]


def test_exit_may_drop_an_unrelated_bad_claim_but_cannot_use_it_as_basis(db):
    _, [changed] = exit_evidence(db)
    bad = claim(2, citations=[cite('missing-receipt')])
    held = [position('C1')]
    bad_exit = exit_revision(changed, bad, details={'claims': ['C2']})
    assert append(db, bad_exit, 1, now=NOW+2, positions=held)['reason'] == 'exit_claim_not_material'
    valid_exit = exit_revision(changed, bad, details={'claims': ['C1']})
    result = append(db, valid_exit, 1, now=NOW+2, positions=held)
    assert result['state'] == 'appended' and result['doc']['exit']['claims'] == ['C1']
    assert result['dropped_claims'][0]['claim_id'] == 'C2'


def test_minimal_trade_watch_accepts_unknowns_without_a_valuation(db):
    doc = dict(identity={'name': 'Harbor Tech'}, strategy='trade', action='watch', conviction='unknown',
               **{'class': 'unknown'}, review_tier='health_check', readiness={'state': 'watch'}, demand_driver='unknown',
               reason='I cannot bind the project to this exact contract.',
               open_questions=['Which public source links this contract?'],
               invalidators=['The publisher disclaims this contract.'],
               assessment={'technology': 'unknown'}, modules={'technical': 'unknown'})
    output = append(db, doc)
    assert output['state'] == 'appended', output
    saved = output['doc']
    assert saved['conviction'] == 'unknown' and saved['readiness']['state'] == 'watch'
    assert all(item['score'] == 'unknown' for item in saved['assessment'].values())
    assert all(item['status'] == 'unavailable' for item in saved['modules'].values())
    assert not saved['valuation']['cases']
    revised = dict(doc, review_tier='full_reassessment')
    refused = append(db, revised, 1, now=NOW+2)
    assert refused['reason'] == 'contradicting_search_required'
    assert refused['errors'][0]['field'] == 'modules.contradicting_search.receipts'
    revised['modules']['contradicting_search'] = dict(status='partial', reason='First query yielded no reliable match.',
                                                       receipts=[make_receipt(db, kind='search', observed=None, retrieved=NOW+1)])
    assert append(db, revised, 1, now=NOW+2)['state'] == 'appended'


def test_case2_product_without_value_capture_caps_conviction(db):
    doc = thesis()
    doc['assessment']['token_value_capture']['state'] = 'none'
    assert append(db, doc).get('reason') == 'conviction_exceeds_value_capture'
    assert append(db, dict(doc, conviction=25))['state'] == 'appended'


def test_case3_missing_proof_is_unknown_with_questions(db):
    doc = thesis(conviction='unknown')
    assert append(db, dict(doc, open_questions=[])).get('reason') == 'open_questions_required'
    assert append(db, doc)['doc']['conviction'] == 'unknown'


def test_case5_price_drop_before_milestone_holds(db):
    assert append(db, thesis(action='hold', price_note='Observed a 30 percent mark decline.'))['state'] == 'appended'
    bad = exit_revision(kind='price_drop')
    assert append(db, bad, 1, positions=[position('C1')]).get('reason') == 'exit_reason_not_conviction_loss'


def test_case6_missed_critical_milestone_exits(db):
    _, [weakened] = exit_evidence(db)
    latest = NOW + 2
    event = dict(id='M1', deliverable='Public settlement release', verification='A dated launch document',
                 importance='critical', original_deadline=NOW, deadline=NOW, status='missed', history=[],
                 citations=[cite(weakened['citations'][0]['receipt'])])
    assert append(db, exit_revision(weakened, kind='milestone_missed'), 1, now=latest,
                  positions=[position('C1')]).get('reason') == 'exit_milestone_missing'
    output = append(db, exit_revision(weakened, kind='milestone_missed', milestones=[event]), 1,
                    now=latest, positions=[position('C1')])
    assert output['state'] == 'appended'


def test_trader_sell_alone_cannot_exit(db):
    _, [weakened] = exit_evidence(db, kind='trader_signal')
    assert append(db, exit_revision(weakened, kind='trader_thesis_invalidated'), 1, now=NOW + 2,
                  positions=[position('C1')]).get('reason') == 'trader_exit_needs_thesis_evidence'


def test_contradicting_search_by_tier(db):
    assert append(db, thesis())['state'] == 'appended'
    doc = thesis(review_tier='full_reassessment')
    assert append(db, doc, 1, now=NOW + 2).get('reason') == 'contradicting_search_required'
    old = make_receipt(db, kind='search', observed=None)
    assert append(db, with_search(doc, old), 1, now=NOW + 2).get('reason') == 'contradicting_search_required'
    new = make_receipt(db, kind='search', observed=None, retrieved=NOW + 1)
    assert append(db, with_search(doc, new), 1, now=NOW + 2)['state'] == 'appended'


def test_dilution_adjusted_multiple(db):
    doc = thesis()
    v = doc['valuation']
    v.update(circulating_supply=100, mcap_usd=100, price_usd=1, receipts=[make_receipt(db)])
    v['cases']['bull'].update(future_supply=200, mcap_usd=400, implied_token_price=2, dilution_adjusted_multiple=4)
    refused = append(db, doc)
    assert refused['reason'] == 'valuation_multiple_mismatch'
    assert refused['errors'][0]['field'] == 'valuation.cases.bull.dilution_adjusted_multiple'
    assert '400 / 200 = 2' in refused['message'] and '2 / 1 = 2' in refused['message']
    v['cases']['bull']['dilution_adjusted_multiple'] = 2
    assert append(db, doc)['state'] == 'appended'


def test_bull_change_needs_reason_and_stays_traceable(db):
    assert append(db, thesis())['state'] == 'appended'
    doc = thesis()
    doc['valuation']['cases']['bull']['horizon_days'] = 180
    refused = append(db, doc, 1)
    assert refused['reason'] == 'bull_change_unexplained'
    assert refused['errors'][0]['field'] == 'valuation.bull_history'
    assert set(refused['errors'][0]['example']) == {'at', 'reason'}
    doc['valuation']['bull_history'] = [dict(reason='Integration shifted one quarter.', at=NOW)]
    changed = append(db, doc, 1)['doc']['valuation']['bull_history'][-1]
    assert [changed['before']['horizon_days'], changed['after']['horizon_days']] == [90, 180]


def test_research_receipt_refusal_identifies_receipt_and_its_coin(db):
    foreign = make_receipt(db, scope=dict(network='bsc', mint=OTHER))
    doc = thesis()
    doc['modules']['technical']['receipts'] = [foreign]
    refused = append(db, doc)
    assert refused['reason'] == 'research_receipt_other_subject:modules.technical.receipts'
    assert foreign in refused['message'] and f'bsc/{OTHER.lower()}' in refused['message']


def test_conviction_needs_drivers_deductions_and_cause(db):
    for missing in ('drivers', 'deductions', 'cause'):
        doc = thesis()
        del doc['conviction_explain'][missing]
        assert append(db, doc).get('reason') == 'conviction_explain_required'
    assert append(db, thesis())['state'] == 'appended'


def test_numeric_conviction_does_not_replace_readiness(db):
    search = make_receipt(db, kind='search', observed=None)
    doc = with_search(thesis(action='buy'), search)
    assert append(db, doc).get('reason') == 'readiness_mismatch'
    source = make_receipt(db)
    supported = claim(label='verified_fact', status='intact', citations=[cite(source)])
    buy = with_search(thesis(supported, action='buy', readiness=readiness()), search)
    assert append(db, buy)['state'] == 'appended'


def test_investment_needs_value_driver_trade_does_not(db):
    assert append(db, thesis(strategy='investment')).get('reason') == 'investment_needs_value_driver'
    assert append(db, thesis(strategy='investment', demand_driver='utility'))['state'] == 'appended'
    trade = thesis()
    trade['assessment']['token_value_capture']['state'] = 'proven'
    assert append(db, trade, 1).get('reason') == 'value_capture_needs_value_driver'
    assert append(db, thesis(), 1)['state'] == 'appended'


def test_cumulative_thesis_deterioration_exit(db):
    before, after = exit_evidence(db, count=2)
    positions = [position('C1', 'C2')]
    assert append(db, exit_revision(after[0], before[1], kind='cumulative_thesis_deterioration',
                                    details={'claims': ['C1']}), 1, now=NOW + 2,
                  positions=positions).get('reason') == 'exit_needs_deteriorated_claims'
    assert append(db, exit_revision(*after, kind='cumulative_thesis_deterioration'), 1,
                  now=NOW + 2, positions=positions)['state'] == 'appended'


def test_add_is_not_an_action(db):
    assert append(db, thesis(action='add')).get('reason') == 'revision_invalid:action'


def test_foreign_comparative_claim_cannot_carry_readiness(db):
    foreign = make_receipt(db, url='https://example.net/other', scope=dict(network='bsc', mint=OTHER))
    comparative = claim(label='third_party_claim', status='intact', scope='comparative',
                        compared_to=dict(network='bsc', mint=OTHER), citations=[cite(foreign)])
    search = make_receipt(db, kind='search', observed=None)
    doc = with_search(thesis(comparative, action='buy', readiness=readiness()), search)
    assert append(db, doc).get('reason') == 'readiness_claims_invalid'


def test_exit_needs_new_scoped_deterioration(db):
    [old], [new] = exit_evidence(db)
    positions = [position('C1')]
    assert append(db, exit_revision(old, details={'claims': []}), 1, now=NOW + 2,
                  positions=positions).get('reason') == 'exit_needs_deteriorated_claims'
    assert append(db, exit_revision(old), 1, now=NOW + 2,
                  positions=positions).get('reason') == 'exit_needs_new_observation'
    assert append(db, exit_revision(dict(new, importance='critical')), 1, now=NOW + 2,
                  positions=positions).get('reason') == 'exit_claim_promoted'
    outdated = dict(new, citations=[dict(old['citations'][0], stance='contradicts')])
    assert append(db, exit_revision(outdated), 1, now=NOW + 2,
                  positions=positions).get('reason') == 'exit_needs_new_observation'
    assert append(db, exit_revision(new), 1, now=NOW + 2, positions=positions)['state'] == 'appended'


def test_exit_is_bound_to_an_open_position(db):
    _, [new] = exit_evidence(db)
    doc = exit_revision(new, details={'order_id': 'not-open'})
    assert append(db, doc, 1, now=NOW + 2, positions=[position('C1')]).get('reason') == 'exit_position_unknown'


def test_current_strategy_governs_catalyst_exit_without_moving_the_entry_anchor(db):
    [kept], [new] = exit_evidence(db, topic='catalyst')
    doc = exit_revision(new, kind='catalyst_gone')
    held = position('C1')
    assert append(db, doc, 1, now=NOW + 2, positions=[held])['state'] == 'appended'
    reason = 'Adoption supports a longer holding horizon.'
    conversion = thesis(kept, strategy='investment', action='hold', strategy_reason=reason,
                        demand_driver='utility', readiness=readiness('ready_invest'))
    assert append(db, conversion, 2, now=NOW + 3, positions=[held])['state'] == 'appended'
    basis = dict(held['basis'], seq=2, at=NOW + 3, strategy='investment', thesis_seq=3, reason=reason)
    held = dict(held, basis=basis, basis_history=[held['entry_basis'], basis])
    assert append(db, doc, 3, now=NOW + 4, positions=[held])['reason'] == 'catalyst_exit_needs_trade_strategy'


def test_new_supporting_claim_after_conversion_is_anchored_at_adoption(db):
    [first, second], [first_drop, second_drop] = exit_evidence(db, count=2)
    held = position('C1')
    reason = 'New durable demand supports an investment.'
    conversion = thesis(first, second, action='hold', strategy='investment', strategy_reason=reason,
                        demand_driver='utility', readiness=readiness('ready_invest', ('C1', 'C2')))
    assert append(db, conversion, 1, now=NOW + 2, positions=[held])['state'] == 'appended'
    basis = dict(held['basis'], seq=2, at=NOW + 2, strategy='investment', thesis_seq=2,
                 reason=reason, material_supporting_claims=['C1', 'C2'])
    held = dict(held, basis=basis, basis_history=[held['entry_basis'], basis])
    assert append(db, exit_revision(second_drop), 2, now=NOW + 4,
                  positions=[held])['reason'] == 'exit_needs_new_observation'
    # A later conversion preserves the original fill anchor for premises it retained.
    assert append(db, exit_revision(first_drop), 2, now=NOW + 4, positions=[held])['state'] == 'appended'
    excerpt = 'The integration has revoked the ability to settle interval receipts.'
    receipt = make_receipt(db, text=ABOUT + ' ' + excerpt, observed=NOW + 3, retrieved=NOW + 3)
    second_drop['citations'] = [cite(receipt, passage=excerpt, stance='contradicts')]
    assert append(db, exit_revision(second_drop), 3, now=NOW + 4, positions=[held])['state'] == 'appended'


def test_uncited_receipt_between_fill_and_conversion_stays_pre_anchor_for_adopted_claim(db):
    originals, [_, adverse] = exit_evidence(db, count=2)
    held = position('C1')
    passage = 'The expansion has permanently stopped producing settlement proofs.'
    make_receipt(db, text=f'{ABOUT} {passage}', observed=NOW+1, retrieved=NOW+1)
    reason = 'The expansion supports a longer holding horizon.'
    conversion = thesis(*originals, action='hold', strategy='investment', strategy_reason=reason,
                        demand_driver='utility', readiness=readiness('ready_invest', ('C1', 'C2')))
    assert append(db, conversion, 1, now=NOW+2, positions=[held])['state'] == 'appended'
    basis = dict(held['basis'], seq=2, at=NOW+2, strategy='investment', thesis_seq=2,
                 reason=reason, material_supporting_claims=['C1', 'C2'])
    held.update(basis=basis, basis_history=[held['entry_basis'], basis])
    mirror = make_receipt(db, text=f'{ABOUT} {passage} Mirror.', url='https://mirror.example/expansion',
                          observed=NOW+3, retrieved=NOW+3)
    adverse['citations'] = [cite(mirror, passage=passage, stance='contradicts')]
    saved = append(db, exit_revision(adverse), 2, now=NOW+4, positions=[held])
    assert saved.get('reason') == 'exit_needs_new_observation', saved


@pytest.mark.parametrize('defect', [
    'first-row', 'last-row', 'entry-at', 'first-after-fill', 'first-strategy', 'first-action', 'first-claims',
    'first-bull', 'replay-at', 'conversion-time', 'conversion-action', 'conversion-strategy', 'conversion-claims',
    'conversion-reason', 'conversion-bull',
])
def test_exit_refuses_forged_position_basis(db, monkeypatch, defect):
    [initial], _ = exit_evidence(db, entry_action='buy')
    held = position('C1')
    fill, adopted = NOW + 1, NOW + 2
    frozen_bull = dict(implied_token_price='unknown', mcap_usd='unknown')
    entry = dict(held['entry_basis'], at=fill, reason='entry_filled', bull_at=frozen_bull)
    reason = 'The research supports a longer investment horizon.'
    conversion = thesis(initial, action='hold', strategy='investment', strategy_reason=reason,
                        demand_driver='utility', readiness=readiness('ready_invest'))
    assert append(db, conversion, 1, now=adopted, positions=[held])['state'] == 'appended'
    later = dict(entry, seq=2, at=adopted, strategy='investment', thesis_seq=2, reason=reason)
    held.update(filled_at=fill, entry_basis=entry, basis=later, basis_history=[deepcopy(entry), deepcopy(later)])
    key = ('bsc', MINT.lower())
    assert T._exit_anchors(db, key, held)['C1'][0] == fill

    first, last = held['basis_history']
    first_changes = {
        'first-strategy': ('strategy', 'investment'), 'first-action': ('action', 'hold'),
        'first-claims': ('readiness', {'material_supporting_claims': []}),
        'first-bull': ('valuation', {'cases': {'bull': {'implied_token_price': 5, 'mcap_usd': 500}}}),
    }
    conversion_changes = {
        'conversion-action': ('action', 'exit'), 'conversion-strategy': ('strategy', 'trade'),
        'conversion-claims': ('readiness', {'material_supporting_claims': []}),
        'conversion-reason': ('strategy_reason', 'Wrong conversion reason.'),
    }
    if defect in first_changes or defect in conversion_changes:
        fetch = T._revision
        seq, (field, value) = (1, first_changes[defect]) if defect in first_changes else (2, conversion_changes[defect])

        def forged(conn, network, mint, requested=None, **kwargs):
            row = fetch(conn, network, mint, requested, **kwargs)
            if requested == seq:
                row['doc'][field] = value
            return row

        monkeypatch.setattr(T, '_revision', forged)
    elif defect == 'first-row':
        first['reason'] = 'Wrong first row.'
    elif defect == 'last-row':
        held['basis']['reason'] = 'Wrong latest row.'
    elif defect == 'entry-at':
        held['filled_at'] = NOW + .5
    elif defect == 'first-after-fill':
        held['filled_at'] = first['at'] = entry['at'] = NOW - 1
    elif defect == 'replay-at':
        first['reason'] = entry['reason'] = 'frozen_replay_entry'
    elif defect == 'conversion-time':
        last['at'] = later['at'] = adopted + 1
    elif defect == 'conversion-bull':
        last['bull_at'] = later['bull_at'] = {'implied_token_price': 5, 'mcap_usd': 500}
    assert T._exit_anchors(db, key, held) is None, defect


def test_new_minor_claim_cannot_be_promoted_into_an_exit_basis(db):
    [existing], [weakened] = exit_evidence(db)
    report = claim(2, text='The treasury signer is the published signer.', topic='deployed', importance='minor',
                   label='contradicted', status='invalidated', citations=weakened['citations'])
    details = {'claims': ['C2'], 'new_material': [dict(claim='C2', why_material='Treasury control can invalidate product use.')]}
    assert append(db, exit_revision(existing, report, kind='fraud', details=details), 1, now=NOW + 2,
                  positions=[position('C1')]).get('reason') == 'exit_claim_not_material'
    serious = dict(report, importance='critical')
    assert append(db, exit_revision(existing, serious, kind='fraud', details=details), 1, now=NOW + 2,
                  positions=[position('C1')])['state'] == 'appended'


def test_readiness_stops_at_the_exact_coin_observation_deadline(db):
    observation = make_receipt(db, observed=NOW - DAY + 20)
    key = make_receipt(db, kind='search', observed=None)
    current = claim(topic='liquidity', label='verified_fact', status='intact', review_by=NOW + 20,
                    citations=[cite(observation)])
    output = append(db, with_search(thesis(current, action='buy', readiness=readiness()), key))
    assert output['state'] == 'appended'
    assert T.readiness_claims_current(output['doc'], NOW + 19)
    assert not T.readiness_claims_current(output['doc'], NOW + 20)


def test_retrieving_the_same_observation_again_does_not_allow_exit(db):
    [old], [new] = exit_evidence(db)
    old_copy = make_receipt(db, retrieved=NOW + 1, observed=NOW - 30)
    repeated = dict(new, citations=[cite(old_copy, stance='contradicts')])
    assert append(db, exit_revision(repeated), 1, now=NOW + 2,
                  positions=[position('C1')]).get('reason') == 'exit_needs_new_observation'
    assert append(db, exit_revision(new), 1, now=NOW + 2, positions=[position('C1')])['state'] == 'appended'


def test_hold_can_record_deterioration_without_consuming_the_exit_evidence(db):
    _, [new] = exit_evidence(db)
    held = [position('C1')]
    assert append(db, thesis(new, action='hold'), 1, now=NOW + 2, positions=held)['state'] == 'appended'
    reply = append(db, exit_revision(new), 2, now=NOW + 3, positions=held)
    assert reply['state'] == 'appended', reply
    assert reply['doc']['exit']['entry_thesis_seq'] == 1
    assert reply['doc']['exit']['evidence_valid_until'] == NOW + 1 + T.LIFETIME_S['deployed']


@pytest.mark.parametrize('observed', [None, NOW - 1, NOW, NOW + 2.5, NOW + 4])
def test_postfill_retrieval_requires_its_own_valid_postfill_observation(db, observed):
    _, [new] = exit_evidence(db)
    excerpt = 'The production system has stopped processing settlement requests.'
    receipt = make_receipt(db, text=ABOUT + ' ' + excerpt, observed=observed, retrieved=NOW + 2)
    new['citations'] = [cite(receipt, passage=excerpt, stance='contradicts')]
    reply = append(db, exit_revision(new), 1, now=NOW + 3, positions=[position('C1')])
    assert reply['reason'] == 'exit_needs_new_observation'


def test_entry_thesis_time_cannot_stand_in_for_the_actual_delayed_fill(db):
    _, [new] = exit_evidence(db, entry_action='buy')
    held = position('C1')
    held['filled_at'] = NOW + 2
    held['entry_basis'].update(at=held['filled_at'], reason='entry_filled',
                               bull_at=dict(implied_token_price='unknown', mcap_usd='unknown'))
    excerpt = 'The production system has stopped processing settlement requests.'
    receipt = make_receipt(db, text=ABOUT + ' ' + excerpt, observed=NOW + 1, retrieved=NOW + 3)
    new['citations'] = [cite(receipt, passage=excerpt, stance='contradicts')]
    # The observation is new relative to authorization, but already true at the actual fill.
    assert append(db, exit_revision(new), 1, now=NOW + 4, positions=[held])['reason'] == 'exit_needs_new_observation'
    after_fill = 'Production settlement has been disabled across all networks.'
    receipt = make_receipt(db, text=ABOUT + ' ' + after_fill, observed=NOW + 3, retrieved=NOW + 3)
    new['citations'] = [cite(receipt, passage=after_fill, stance='contradicts')]
    assert append(db, exit_revision(new), 1, now=NOW + 4, positions=[held])['state'] == 'appended'


def test_redating_adverse_evidence_known_between_authorization_and_fill_is_refused(db):
    _, [new] = exit_evidence(db, entry_action='buy')
    held = position('C1')
    held['filled_at'] = NOW + 3
    held['entry_basis'].update(at=held['filled_at'], reason='entry_filled',
                               bull_at=dict(implied_token_price='unknown', mcap_usd='unknown'))
    assert append(db, thesis(new, action='watch'), 1, now=NOW + 2)['state'] == 'appended'
    key = new['citations'][0]['receipt']
    original = R.get(db, [key])[key]
    redated = make_receipt(db, text=original['extract'], url='https://mirror.example/notice',
                           observed=NOW + 4, retrieved=NOW + 4)
    new['citations'][0]['receipt'] = redated
    assert append(db, exit_revision(new), 2, now=NOW + 5, positions=[held])['reason'] == 'exit_needs_new_observation'


def test_refetched_postfill_evidence_expires_from_its_original_observation(db):
    _, [new] = exit_evidence(db, topic='catalyst')
    held = [position('C1')]
    assert append(db, thesis(new, action='hold'), 1, now=NOW + 2, positions=held)['state'] == 'appended'
    initial = R.get(db, new['citations'][0]['receipt'])[new['citations'][0]['receipt']]
    cutoff = NOW + 1 + T.LIFETIME_S['catalyst']
    later = make_receipt(db, text=initial['extract'], observed=cutoff - 1, retrieved=cutoff)
    replacement = dict(new, citations=[dict(new['citations'][0], receipt=later)])
    reply = append(db, exit_revision(replacement), 2, now=cutoff, positions=held)
    assert reply['reason'] == 'exit_needs_new_observation'


def relabeled_exit(row, *, citations=None, now=NOW):
    renamed = dict(row, id='C9', topic='deployed', text='Loss of settlement undermines the deployed product.',
                   review_by=now + DAY)
    if citations is not None:
        renamed['citations'] = citations
    return exit_revision(renamed, details={'new_material': [
        dict(claim='C9', why_material='Deployed settlement is a requirement for the position.')]})


@pytest.mark.parametrize('copy', ['receipt', 'excerpt'])
def test_expired_adverse_evidence_cannot_gain_a_longer_lifetime_under_a_new_claim(db, copy):
    _, [new] = exit_evidence(db, topic='catalyst')
    held = [position('C1')]
    assert append(db, thesis(new, action='hold'), 1, now=NOW + 2, positions=held)['state'] == 'appended'
    origin = new['citations'][0]
    cutoff = NOW + 1 + T.LIFETIME_S['catalyst'] + 10
    if copy == 'excerpt':
        passage = origin['passage'].upper()
        receipt = make_receipt(db, text=ABOUT + ' Mirror banner. ' + passage, url='https://mirror.example/incident',
                               observed=cutoff - 1, retrieved=cutoff)
        origin = dict(origin, receipt=receipt, passage=passage)
    assert append(db, exit_revision(new), 2, now=cutoff, positions=held).get('reason') == 'exit_needs_new_observation'
    assert append(db, relabeled_exit(new, citations=[origin], now=cutoff), 2, now=cutoff,
                  positions=held).get('reason') == 'exit_needs_new_observation'


@pytest.mark.parametrize('variant', ['date-line', 'mirror', 'mirror-tail', 'same-hash', 'changed', 'other-actor', 'other-coin'])
def test_uncited_prefill_receipts_are_checked_for_the_same_actor_and_coin(db, variant):
    _, [new] = exit_evidence(db)
    excerpt = 'The deployed settlement program no longer processes interval receipts.'
    spacer = 'x' * R.EXTRACT_MAX + '\n' if variant == 'mirror-tail' else ''
    old_text = f'{ABOUT}\n{spacer}{excerpt}\nPublished November 28, 2026.'
    scope = dict(network='bsc', mint=OTHER) if variant == 'other-coin' else {}
    make_receipt(db, text=old_text, url='https://harbor.example/incident', scope=scope,
                 actor='neighbor' if variant == 'other-actor' else 'test',
                 structured={'text': old_text} if variant == 'mirror-tail' else None)
    after_fill = NOW + DAY + 1
    if variant == 'changed':
        excerpt = 'The new production incident disabled settlement across all networks.'
    url = 'https://mirror.example/incident' if variant in ('mirror', 'mirror-tail') else 'https://harbor.example/incident'
    date = 'Published November 30, 2026.'
    text = (old_text if variant == 'same-hash' else f'{ABOUT}\n{excerpt}\n{date}')
    item = cite(make_receipt(db, text=text, url=url, observed=after_fill, retrieved=after_fill),
                passage=excerpt, stance='contradicts')
    if variant == 'date-line':
        item['date_passage'] = date
    if variant in ('mirror', 'mirror-tail'):
        text = f'{ABOUT} Banner. {excerpt.upper()}'
        item.update(receipt=make_receipt(db, text=text, url=url, observed=after_fill, retrieved=after_fill),
                    passage=excerpt.upper())
    if variant == 'same-hash':
        item.pop('passage')
        item.update(receipt=make_receipt(db, text=text, url=url, observed=after_fill, retrieved=after_fill,
                                        structured={'state': 'halted'}),
                    observation={'path': ['state'], 'value': 'halted'})
    result = append(db, exit_revision(dict(new, citations=[item])), 1, now=after_fill+1, positions=[position('C1')])
    if variant in ('changed', 'other-actor', 'other-coin'):
        assert result['state'] == 'appended', result
    else:
        assert result.get('reason') == 'exit_needs_new_observation', result


def test_later_exact_coin_support_supersedes_old_adverse_evidence(db):
    _, [new] = exit_evidence(db, topic='catalyst')
    held = [position('C1')]
    assert append(db, thesis(new, action='hold'), 1, now=NOW + 2, positions=held)['state'] == 'appended'
    excerpt = 'Settlement resumed and the production rollout is now active.'
    fresh = make_receipt(db, text=ABOUT + ' ' + excerpt, observed=NOW + 3, retrieved=NOW + 3)
    restored = dict(new, status='intact', label='verified_fact', citations=[cite(fresh, passage=excerpt)])
    assert append(db, thesis(restored, action='hold'), 2, now=NOW + 4, positions=held)['state'] == 'appended'
    renamed = dict(new, text='The settlement product exposes public proofs of receipt.')
    assert append(db, exit_revision(renamed), 3, now=NOW + 5,
                  positions=held)['reason'] == 'exit_needs_new_observation'
    assert append(db, relabeled_exit(new), 3, now=NOW + 5,
                  positions=held).get('reason') == 'exit_needs_new_observation'
    mirrored = new['citations'][0]['passage'].upper()
    copied = make_receipt(db, url='https://mirror.example/incident', text=ABOUT + ' ' + mirrored + ' New menu.',
                          observed=NOW + 5, retrieved=NOW + 5)
    cross_claim_copy = relabeled_exit(new, citations=[cite(copied, passage=mirrored, stance='contradicts')])
    assert append(db, cross_claim_copy, 3, now=NOW + 5,
                  positions=held).get('reason') == 'exit_needs_new_observation'
    failure = 'The relaunched system has halted production and removed all public receipts.'
    fresh = make_receipt(db, text=ABOUT + ' ' + failure, observed=NOW + 5, retrieved=NOW + 5)
    renamed['citations'] = [cite(fresh, passage=failure, stance='contradicts')]
    assert append(db, relabeled_exit(renamed), 3, now=NOW + 6, positions=held)['state'] == 'appended'


@pytest.mark.parametrize('variant', ['firm-same-time', 'uncertain', 'unrelated'])
def test_only_firm_support_on_a_related_claim_at_or_after_the_adverse_event_supersedes(db, variant):
    [_, unrelated], [adverse, _] = exit_evidence(db, count=2)
    held = [position('C1')]
    assert append(db, thesis(adverse, unrelated, action='hold'), 1, now=NOW + 2, positions=held)['state'] == 'appended'
    passage = 'The restored system supports public settlement receipts again.'
    at = NOW + 1 if variant == 'firm-same-time' else NOW + 3
    restored = dict(unrelated if variant == 'unrelated' else adverse, label='verified_fact',
                    status='uncertain' if variant == 'uncertain' else 'intact',
                    citations=[cite(make_receipt(db, text=ABOUT + ' ' + passage, observed=at, retrieved=NOW + 3),
                                    passage=passage)])
    claims = (adverse, restored) if variant == 'unrelated' else (restored, unrelated)
    assert append(db, thesis(*claims, action='hold'), 2, now=NOW + 4, positions=held)['state'] == 'appended'
    result = append(db, exit_revision(adverse), 3, now=NOW + 5, positions=held)
    if variant == 'firm-same-time':
        assert result.get('reason') == 'exit_needs_new_observation', result
    else:
        assert result['state'] == 'appended', result


def test_fresh_reclassification_inherits_the_original_shorter_deadline(db):
    _, [adverse] = exit_evidence(db, topic='catalyst')
    held = [position('C1')]
    assert append(db, thesis(adverse, action='hold'), 1, now=NOW + 2, positions=held)['state'] == 'appended'
    saved = append(db, relabeled_exit(adverse), 2, now=NOW + 3, positions=held)
    assert saved['state'] == 'appended', saved
    assert saved['doc']['exit']['evidence_valid_until'] == NOW + 1 + T.LIFETIME_S['catalyst']


@pytest.mark.parametrize('variant', ['short-line', 'inline-date'])
def test_c9_cannot_renew_a_known_sentence_from_another_actors_accepted_receipt(db, variant):
    _, [adverse] = exit_evidence(db, topic='catalyst')
    held = [position('C1')]
    sentence = 'The settlement rollout was suspended after the gateway shutdown.'
    old = sentence.replace('The ', 'The May 12, 2026 ') if variant == 'inline-date' else sentence
    later = sentence + '\nAmended notice.' if variant == 'short-line' else sentence
    original = make_receipt(db, actor='archivist', text=f'{ABOUT} {old}', observed=NOW+1, retrieved=NOW+1)
    adverse['citations'] = [cite(original, passage=old, stance='contradicts')]
    assert append(db, thesis(adverse, action='hold'), 1, now=NOW+2, positions=held)['state'] == 'appended'
    now = NOW+4*DAY
    mirror = make_receipt(db, url='https://mirror.example/notice', text=f'{ABOUT} {later}', observed=now, retrieved=now)
    result = append(db, relabeled_exit(adverse, now=now, citations=[cite(mirror, passage=later, stance='contradicts')]),
                    2, now=now+1, positions=held)
    assert result.get('reason') == 'exit_needs_new_observation', result


def test_uncited_postfill_receipt_with_inline_date_still_blocks_an_old_sentence(db):
    _, [adverse] = exit_evidence(db)
    old = 'The May 12, 2026 rollout lost every production gateway and settlement node.'
    make_receipt(db, text=f'{ABOUT} {old.upper()}', observed=NOW+1, retrieved=NOW+1)
    sentence = 'The rollout lost every production gateway and settlement node.'
    copied = make_receipt(db, url='https://mirror.example/rollout', text=f'{ABOUT} {sentence}',
                          observed=NOW+3, retrieved=NOW+3)
    cited = dict(adverse, citations=[cite(copied, passage=sentence, stance='contradicts')])
    reply = append(db, exit_revision(cited), 1, now=NOW+4, positions=[position('C1')])
    assert reply.get('reason') == 'exit_needs_new_observation', reply


@pytest.mark.parametrize('variant', ['date-first', 'date-last', 'mirror-date', 'tight-date', 'new', 'mixed'])
def test_exit_requires_a_new_substantive_sentence_instead_of_a_new_date(db, variant):
    _, [adverse] = exit_evidence(db)
    old = 'The settlement program was suspended indefinitely.'
    update = 'The backup processing network also permanently stopped clearing redemptions.'
    original = make_receipt(db, text=ABOUT + '\n' + old)
    held = [position('C1')]
    seq = 1
    if variant == 'mixed':
        old_adverse = dict(adverse, citations=[cite(original, stance='contradicts', passage=old)])
        assert append(db, thesis(old_adverse, action='hold'), 1, now=NOW+2, positions=held)['state'] == 'appended'
        seq = 2
    quotes = {
        'date-first': 'Last updated December 1, 2026. ' + old,
        'date-last': old + '\nPosted 2026-12-01.',
        'mirror-date': 'Updated December 1.\n' + old.upper(),
        'tight-date': 'Last updated:2026-12-01. ' + old,
        'new': update,
        'mixed': old + ' ' + update,
    }
    at = NOW + 3 * DAY
    passage = quotes[variant]
    url = 'https://mirror.example/reports' if variant == 'mirror-date' else 'https://harbor.example/incident'
    key = make_receipt(db, url=url, text=ABOUT+'\n'+passage, observed=at, retrieved=at)
    cited = dict(adverse, citations=[cite(key, stance='contradicts', passage=passage)])
    saved = append(db, exit_revision(cited), seq, now=at+1, positions=held)
    if variant in ('new', 'mixed'):
        assert saved['state'] == 'appended', saved
    else:
        assert saved.get('reason') == 'exit_needs_new_observation', saved


@pytest.mark.parametrize('line', [
    'Rendered at 12:01:33.',
    'Last updated 29/11/2026.',
    'Last updated 2 hours ago.',
    'Generated at 1796126400.',
    'Last updated 29.11.2026.',
], ids=['clock', 'slash-date', 'relative', 'counter', 'dotted-date'])
def test_exit_refuses_an_old_adverse_sentence_with_a_volatile_line(db, line):
    _, [adverse] = exit_evidence(db)
    sentence = adverse['citations'][0]['passage']
    passage = sentence + '\n' + line
    key = make_receipt(db, text=f'{ABOUT}\n{passage}', observed=NOW+3, retrieved=NOW+3)
    updated = dict(adverse, citations=[cite(key, passage=passage, stance='contradicts')])
    reply = append(db, exit_revision(updated), 1, now=NOW+4, positions=[position('C1')])
    assert reply.get('reason') == 'exit_needs_new_observation', reply


@pytest.mark.parametrize('mirror, new_claim', [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('line', ['Rendered at 12:01:33.', 'Request ID: 9a8b7c6d.', 'Server clock shows Monday afternoon.'],
                         ids=['render-time', 'request-id', 'server-clock'])
def test_volatile_metadata_cannot_revive_adverse_evidence_after_a_restoration(db, mirror, new_claim, line):
    _, [adverse] = exit_evidence(db, topic='catalyst')
    held = [position('C1')]
    assert append(db, thesis(adverse, action='hold'), 1, now=NOW+2, positions=held)['state'] == 'appended'
    support = 'Settlement resumed, with live gateways processing receipts again.'
    fresh = make_receipt(db, text=f'{ABOUT} {support}', observed=NOW+3, retrieved=NOW+3)
    restored = dict(adverse, label='verified_fact', status='intact', citations=[cite(fresh, passage=support)])
    assert append(db, thesis(restored, action='hold'), 2, now=NOW+4, positions=held)['state'] == 'appended'

    date = 'Updated November 30, 2026.'
    passage = adverse['citations'][0]['passage'] + '\n' + line
    now = NOW+DAY+1
    url = 'https://mirror.example/incident' if mirror else 'https://harbor.example/docs'
    refetch = make_receipt(db, url=url, text=f'{ABOUT}\n{date}\n{passage}', observed=None, retrieved=now)
    update = dict(adverse, citations=[cite(refetch, passage=passage, date_passage=date, stance='contradicts')])
    doc = relabeled_exit(update, now=now) if new_claim else exit_revision(update)
    reply = append(db, doc, 3, now=now+1, positions=held)
    assert reply.get('reason') == 'exit_needs_new_observation', reply


@pytest.mark.parametrize('before, after', [
    ('Request ID: 550e8400-e29b-41d4-a716-446655440000.', 'Request ID: f47ac10b-58cc-4372-a567-0e02b2c3d479.'),
    ('Gateway trace ID: ab12cd34.', 'Gateway trace ID: f47ac10b.'),
    ('Server clock shows Monday afternoon.', 'Server clock shows Thurs. afternoon.'),
    ('Rendered at 12:01 PM EST.', 'Rendered at 11:59 AM EST.'),
    ('Cache buster v=ab12cd34.', 'Cache buster v=9a8b7c6d.'),
    ('The 3rd settlement instance stopped processing production requests.',
     'The 12th settlement instance stopped processing production requests.'),
    ('The production settlement gateway halted a moment ago.', 'The production settlement gateway halted an hour ago.'),
    ('Eligible users fell to 1,234 during the settlement suspension.',
     'Eligible users fell to 12,345,678 during the settlement suspension.'),
    ('The settlement suspension affected 1.234 listed accounts.',
     'The settlement suspension affected 12.345.678 listed accounts.'),
], ids=['uuid', 'hex-trace', 'weekday', 'ampm-zone', 'cache-buster', 'ordinal', 'indefinite-time', 'commas', 'dots'])
def test_exit_refuses_when_only_a_volatile_token_changed(db, before, after):
    _, [adverse] = exit_evidence(db)
    sentence = adverse['citations'][0]['passage']
    make_receipt(db, text=f'{ABOUT}\n{sentence}\n{before}', observed=NOW+2, retrieved=NOW+2)
    passage = sentence + '\n' + after
    key = make_receipt(db, text=f'{ABOUT}\n{passage}', observed=NOW+3, retrieved=NOW+3)
    updated = dict(adverse, citations=[cite(key, passage=passage, stance='contradicts')])
    reply = append(db, exit_revision(updated), 1, now=NOW+4, positions=[position('C1')])
    assert reply.get('reason') == 'exit_needs_new_observation', reply


@pytest.mark.parametrize('token', [
    '550e8400-e29b-41d4-a716-446655440000', 'ab12cd34', '0x123456', 'Monday', 'Thurs.',
    'AM', 'p.m.', 'UTC', 'GMT', 'EST', 'EDT', 'PST', 'PDT', 'CET', 'CEST', '3rd', '12th',
    'a moment ago', 'an hour ago', 'moments ago', '1,234', '12.345.678', '123456.7',
])
def test_each_volatile_identifier_or_time_token_masks_to_one_placeholder(token):
    assert T._masked_exit_text(token) == '#'


@pytest.mark.parametrize('update', [
    'Liquidity was removed by the deployer wallet.',
    'The deployer withdrew 12,345,678 units of initial liquidity.',
    'Deployer paused Sep. activation.',
], ids=['new-liquidity', 'new-wording-with-amount', 'abbreviated-month'])
def test_exit_accepts_new_adverse_wording_beside_old_text(db, update):
    _, [adverse] = exit_evidence(db)
    sentence = adverse['citations'][0]['passage']
    passage = sentence + '\n' + update
    key = make_receipt(db, text=f'{ABOUT}\n{passage}', observed=NOW+3, retrieved=NOW+3)
    updated = dict(adverse, citations=[cite(key, passage=passage, stance='contradicts')])
    reply = append(db, exit_revision(updated), 1, now=NOW+4, positions=[position('C1')])
    assert reply['state'] == 'appended', reply


@pytest.mark.parametrize('variant', ['number-only', 'month-only', 'relative-only', 'today', 'just-now',
                                    'new-numbered', 'raw-length'])
def test_exit_sentence_masks_volatile_tokens_and_keeps_substantive_new_words(db, variant):
    _, [adverse] = exit_evidence(db)
    passages = {
        'number-only': ('Eligible accounts fell to 241 during the settlement suspension.',
                        'Eligible accounts fell to 98 during the settlement suspension.'),
        'month-only': ('The Sep. rollout was suspended after losing all settlement endpoints.',
                       'The February rollout was suspended after losing all settlement endpoints.'),
        'relative-only': ('Settlement halted yesterday and public gateways remain unavailable.',
                          'Settlement halted 3 hours ago and public gateways remain unavailable.'),
        'today': ('Settlement halted yesterday and public gateways remain unavailable.',
                  'Settlement halted today and public gateways remain unavailable.'),
        'just-now': ('Settlement halted yesterday and public gateways remain unavailable.',
                     'Settlement halted just now and public gateways remain unavailable.'),
        'new-numbered': ('The operator previously confirmed settlement across 2 gateways.',
                         'The deployer paused the contract and closed 2 settlement gateways.'),
        'raw-length': ('Public settlement was available.', 'Paused all 1796126400 paths.'),
    }
    old, update = passages[variant]
    make_receipt(db, text=f'{ABOUT}\n{old}', observed=NOW+2, retrieved=NOW+2)
    key = make_receipt(db, url='https://harbor.example/notice', text=f'{ABOUT}\n{update}',
                       observed=NOW+3, retrieved=NOW+3)
    cited = dict(adverse, citations=[cite(key, passage=update, stance='contradicts')])
    reply = append(db, exit_revision(cited), 1, now=NOW+4, positions=[position('C1')])
    if variant in ('new-numbered', 'raw-length'):
        assert reply['state'] == 'appended', reply
    else:
        assert reply.get('reason') == 'exit_needs_new_observation', reply


@pytest.mark.parametrize('restore', [False, True], ids=['expired', 'restored'])
def test_second_sentence_from_earlier_postfill_page_cannot_authorize_reclassified_exit(db, restore):
    _, [adverse] = exit_evidence(db, topic='catalyst')
    held = [position('C1')]
    first = 'Customers could no longer create settlement requests.'
    second = 'The deployed processor lost its remaining public endpoints.'
    original = make_receipt(db, text=f'{ABOUT} {first} {second}', observed=NOW+1, retrieved=NOW+1)
    adverse['citations'] = [cite(original, passage=first, stance='contradicts')]
    assert append(db, thesis(adverse, action='hold'), 1, now=NOW+2, positions=held)['state'] == 'appended'
    seq = 2
    now = NOW + 4*DAY
    if restore:
        passage = 'A new release reactivated the settlement gateways and restored requests.'
        source = make_receipt(db, text=f'{ABOUT} {passage}', observed=NOW+3, retrieved=NOW+3)
        repaired = dict(adverse, label='verified_fact', status='intact', citations=[cite(source, passage=passage)])
        assert append(db, thesis(repaired, action='hold'), 2, now=NOW+4, positions=held)['state'] == 'appended'
        seq, now = 3, NOW+5
    mirrored = make_receipt(db, url='https://mirror.example/old-page', text=f'{ABOUT}\nNotice republished today. {second}',
                            observed=now, retrieved=now)
    result = append(db, relabeled_exit(adverse, now=now, citations=[cite(mirrored, passage=second, stance='contradicts')]),
                    seq, now=now+1, positions=held)
    assert result.get('reason') == 'exit_needs_new_observation', result


@pytest.mark.parametrize('linked', [True, False], ids=['verified-wake', 'legacy'])
def test_addressless_prior_receipt_is_attributed_only_by_verified_wake(db, linked):
    _, [adverse] = exit_evidence(db)
    excerpt = 'The settlement deployment lost all three operational endpoints.'
    wake = dict(wake_id='owned-wake', leases=[dict(network='bsc', mint=MINT.lower(), item_id=7, lease_epoch=2)])
    fields = dict(wake_context=wake) if linked else {}
    make_receipt(db, url='https://harbor.example/notice', text=f'Harbor Tech. {excerpt}', **fields)
    key = make_receipt(db, url='https://mirror.example/notice', text=f'{ABOUT} {excerpt}', observed=NOW+1, retrieved=NOW+1)
    cited = dict(adverse, citations=[cite(key, stance='contradicts', passage=excerpt)])
    result = append(db, exit_revision(cited), 1, now=NOW+2, positions=[position('C1')])
    if linked:
        assert result.get('reason') == 'exit_needs_new_observation', result
    else:
        assert result['state'] == 'appended', result


@pytest.mark.parametrize('damage', [
    'digest', 'prefix', 'short-capture', 'missing-capture', 'missing-at-limit', 'missing-page-text',
])
def test_tampered_prior_page_refuses_exit_even_with_different_new_evidence(db, caplog, damage):
    _, [adverse] = exit_evidence(db)
    limits = {'missing-at-limit': R.EXTRACT_MAX, 'short-capture': R.EXTRACT_MAX - 5}
    limit = limits.get(damage, R.EXTRACT_MAX + 60)
    body = ABOUT.ljust(limit, 'x')
    wake = dict(wake_id='host-wake', leases=[]) if damage.startswith('missing-') or damage == 'short-capture' else None
    old = make_receipt(db, text=body, scope=dict(network='bsc', mint=MINT), structured={'text': body}, wake_context=wake)
    db.execute('DROP TRIGGER invest_receipts_immutable_update')
    if damage in ('digest', 'short-capture'):
        altered = body+' altered' if damage == 'digest' else body[:-1]+'y'
        db.execute("UPDATE invest_receipts SET structured=json_set(structured,'$.text',?) WHERE id=?", (altered, old))
    elif damage == 'prefix':
        db.execute('UPDATE invest_receipts SET extract=? WHERE id=?', (body[:R.EXTRACT_MAX-1]+'y', old))
    else:
        db.execute('UPDATE invest_receipts SET structured=? WHERE id=?',
                   ('{}' if damage == 'missing-page-text' else None, old))
    result = append(db, exit_revision(adverse), 1, now=NOW+2, positions=[position('C1')])
    assert result.get('reason') == 'exit_history_unverifiable', result
    assert any(row.levelname == 'WARNING' and 'invest_exit_history_unverifiable' in row.message for row in caplog.records)


@pytest.mark.parametrize('kind', ['fomo_thesis', 'fast_omo', 'search', 'web'])
def test_oversized_wake_receipt_only_blocks_an_exit_if_it_needs_a_page_capture(db, kind):
    _, [adverse] = exit_evidence(db)
    wake = dict(wake_id='host-wake', leases=[dict(network='bsc', mint=MINT.lower(), item_id=7, lease_epoch=1)])
    structured = {'text': 'x' * (17 * 1024)}
    receipt = make_receipt(db, kind=kind, text=json.dumps(structured), structured=structured,
                           wake_context=wake, observed=None)
    saved = R.get(db, receipt)[receipt]
    assert saved['structured'] is None and len(saved['extract']) == R.EXTRACT_MAX
    reply = append(db, exit_revision(adverse), 1, now=NOW+2, positions=[position('C1')])
    if kind == 'web':
        assert reply.get('reason') == 'exit_history_unverifiable', reply
    else:
        assert reply['state'] == 'appended', reply


def test_same_revision_label_cannot_extend_the_evidence_lifetime(db):
    _, [adverse] = exit_evidence(db, topic='catalyst')
    request = relabeled_exit(adverse)
    request['claims'].append(adverse)
    request['changes'].append(dict(claim='C1', why='Record the same observation under the original topic.'))
    saved = append(db, request, 1, now=NOW+3, positions=[position('C1')])
    assert saved['state'] == 'appended', saved
    assert saved['doc']['exit']['evidence_valid_until'] == NOW+1+T.LIFETIME_S['catalyst']


@pytest.mark.parametrize('reason', ['receipt-id', 'digest', 'measurement', 'stance', 'prior-anchor', 'raw-anchor-id'])
def test_exit_evidence_guards_compare_keys_hashes_and_observation_history_independently(reason):
    item = dict(receipt='candidate', observed_at=NOW+2, retrieved_at=NOW+2, stance='contradicts')
    prior = dict(item, observed_at=NOW+1, retrieved_at=NOW+1)
    if reason == 'receipt-id':
        assert T._same_exit_evidence(item, prior)
    elif reason == 'digest':
        item['source_sha256'] = prior['source_sha256'] = 'same-content'
        prior['receipt'] = 'different-key'
        assert T._same_exit_evidence(item, prior)
    elif reason == 'measurement':
        item.update(observation={'path': ['liquidity'], 'value': 0}, source_sha256='capture-one')
        prior.update(receipt='different-key', source_sha256='capture-two',
                     observation={'path': ['liquidity'], 'value': 0}, observed_at=item['observed_at'])
        assert T._same_exit_evidence(item, prior)
        assert not T._same_exit_evidence(item, dict(prior, observed_at=NOW+1))
    elif reason == 'raw-anchor-id':
        assert T._exit_observation(item, [], [(item['receipt'], NOW, None, '', '')], NOW, NOW+4) is None
    else:
        at = NOW if reason == 'prior-anchor' else NOW+1
        if reason == 'stance':
            prior['stance'] = 'supports'
        assert T._exit_observation(item, [(at, {}, prior)], [], NOW, NOW+4) is None


@pytest.mark.parametrize('scope', ['comparative', 'subject'])
def test_restoration_requires_subject_scope_and_uses_only_earlier_history(scope):
    support = dict(receipt='proof', observed_at=NOW+1, retrieved_at=NOW+1, stance='supports',
                   about='coin', source_kind='web')
    meta = dict(id='C1', scope=scope, status='intact')
    later = dict(support, stance='contradicts', observed_at=NOW+3, retrieved_at=NOW+3)
    history = [(NOW+2, meta, support), (NOW+4, dict(meta, status='invalidated'), later)]
    assert T._restoration_at({'C1'}, history, [], NOW, NOW+5) == (NOW+1 if scope == 'subject' else None)


def test_exit_without_any_receipt_does_not_read_journal_evidence_history(db, monkeypatch):
    exit_evidence(db)

    def unexpected(*_args, **_kwargs):
        pytest.fail('exit with no citations must not inspect receipt history')

    monkeypatch.setattr(T, '_exit_citation_history', unexpected)
    monkeypatch.setattr(T, '_position_exit_context', unexpected)
    reply = append(db, exit_revision(claim(status='invalidated')), 1, now=NOW+2, positions=[position('C1')])
    assert reply['state'] == 'refused'


@pytest.mark.parametrize('variant', ['across-claims', 'nontrader'])
def test_exit_deadline_uses_each_required_claims_last_receipt_and_requires_nontrader_evidence(db, variant):
    base = make_receipt(db)
    before = [claim(1, topic='liquidity', label='verified_fact', status='intact', review_by=NOW + 3600,
                    citations=[cite(base)]),
              claim(2, topic='deployed', label='verified_fact', status='intact', citations=[cite(base)])]
    assert append(db, thesis(*before))['state'] == 'appended'
    scope = dict(network='bsc', mint=MINT)
    items = [('The reserve of the largest pool drained during morning trade.', 1, 'web'),
             ('The smaller backup pool also lost most of its liquidity.', 2, 'trader_signal' if variant == 'nontrader' else 'web'),
             ('The settlement contract permanently stopped processing deposits.', 3, 'trader_signal' if variant == 'nontrader' else 'web')]
    cited = [cite(make_receipt(db, text=ABOUT + ' ' + passage, scope=scope, kind=kind,
                              observed=NOW + at, retrieved=NOW + at), passage=passage, stance='contradicts')
             for passage, at, kind in items]
    adverse = [dict(old, label='contradicted', status='invalidated', citations=citations)
               for old, citations in zip(before, (cited[:2], cited[2:]))]
    saved = append(db, exit_revision(*adverse, kind='cumulative_thesis_deterioration'), 1,
                   now=NOW + 4, positions=[position('C1', 'C2')])
    assert saved['state'] == 'appended', saved
    assert saved['doc']['exit']['evidence_valid_until'] == NOW + (1 if variant == 'nontrader' else 2) + DAY


@pytest.mark.parametrize('issue', ['supports', 'search', 'fast_omo', 'mentions', 'unchanged_status'])
def test_exit_requires_new_exact_coin_contradiction_and_deteriorated_status(db, issue):
    _, [adverse] = exit_evidence(db)
    excerpt = 'The foundation has stopped servicing every settlement interface.'
    scope = {'entities': [MINT]} if issue == 'mentions' else dict(network='bsc', mint=MINT)
    kind = issue if issue in ('search', 'fast_omo') else 'web'
    receipt = make_receipt(db, kind=kind, text=excerpt, scope=scope, observed=NOW + 1, retrieved=NOW + 1)
    adverse['citations'] = [cite(receipt, passage=excerpt, stance='supports' if issue == 'supports' else 'contradicts')]
    if issue == 'supports':
        adverse['label'] = 'inference'
    if issue == 'unchanged_status':
        adverse['status'] = 'intact'
    result = append(db, exit_revision(adverse), 1, now=NOW + 2, positions=[position('C1')])
    assert result.get('reason') == 'exit_needs_new_observation', result


@pytest.mark.parametrize('url, kind', [('https://api.fxtwitter.com/anonymous/status/123', 'web'),
                                       ('https://frontend-api-v3.pump.fun/coins-v2/ABC123', 'web'),
                                       ('https://pump.fun/coin/ABC123', 'web'),
                                       ('https://prod-api.fomo.family/feed/tradingActivity', 'fomo_activity')])
def test_post_or_coin_description_dates_cannot_authorize_an_exit(db, url, kind):
    _, [adverse] = exit_evidence(db)
    passage = 'The foundation has stopped servicing every settlement interface.'
    update = 'Updated December 1, 2026.'
    raw = json.dumps(dict(tweet=dict(text=f'Harbor Tech on BSC at {MINT}. {passage} {update}')))
    source = make_receipt(db, url=url, kind=kind, observed=None,
                          retrieved=NOW+2*DAY+1, text=raw, structured=dict(text=raw))
    revision = dict(adverse, review_by=NOW+4*DAY,
                    citations=[cite(source, stance='contradicts', passage=passage, date_passage=update)])
    outcome = append(db, exit_revision(revision), 1, now=NOW+2*DAY+10, positions=[position('C1')])
    assert outcome.get('reason') == 'exit_claim_not_material', outcome


@pytest.mark.parametrize('numeric', [False, True])
def test_only_api_timestamp_from_a_captured_fx_post_can_authorize_exit(db, numeric):
    _, [adverse] = exit_evidence(db)
    passage = 'The foundation has stopped servicing every settlement interface.'
    text = f'Harbor Tech on BSC at {MINT}. {passage}'
    stored = dict(post_text=text, created_timestamp=int(NOW+1)) if numeric else dict(text=text)
    source = make_receipt(db, url='https://api.fxtwitter.com/anonymous/status/123', observed=NOW+1,
                          retrieved=NOW+2, text=json.dumps(stored) if numeric else text,
                          structured=stored, api_capture=numeric)
    revision = dict(adverse, citations=[cite(source, stance='contradicts', passage=passage)])
    outcome = append(db, exit_revision(revision), 1, now=NOW+3, positions=[position('C1')])
    if numeric:
        assert outcome['state'] == 'appended', outcome
    else:
        assert outcome.get('reason') == 'exit_needs_new_observation', outcome


@pytest.mark.parametrize('interim_action', ['watch', 'hold'])
def test_omitting_a_claim_cannot_reset_exit_observation_or_importance(db, interim_action):
    _, [new] = exit_evidence(db)
    interim = append(db, thesis(action=interim_action), 1, now=NOW + .5)
    assert interim['doc']['inactive_claim_versions'] == {'C1': 1}
    old_copy = make_receipt(db, retrieved=NOW + 1, observed=NOW - 30)
    repeated = dict(new, citations=[cite(old_copy, stance='contradicts')])
    details = {'new_material': [dict(claim='C1', why_material='This could invalidate product use.')]}
    held = [position('C1')]
    assert append(db, exit_revision(repeated, details=details), 2, now=NOW + 2,
                  positions=held)['reason'] == 'exit_needs_new_observation'
    assert append(db, exit_revision(dict(new, importance='critical'), details=details), 2, now=NOW + 2,
                  positions=held)['reason'] == 'exit_claim_promoted'
    assert append(db, exit_revision(new, details=details), 2, now=NOW + 2,
                  positions=held)['state'] == 'appended'


@pytest.mark.parametrize('variant', ['same-hash', 'redated-hash', 'same-root-and-excerpt'])
def test_exit_compares_observations_from_every_accepted_claim_version(db, variant):
    [first], [new] = exit_evidence(db)
    p = 'https://harbor.example/docs'
    q = make_receipt(db, url='https://harbor.example/other', text=ABOUT + ' Other source.')
    second = dict(first, citations=[cite(q)])
    assert append(db, thesis(second, action='hold'), 1, now=NOW + .5)['state'] == 'appended'
    assert append(db, thesis(action='watch'), 2, now=NOW + .75)['state'] == 'appended'
    text = ABOUT + ' Updated menu.' if variant == 'same-root-and-excerpt' else ABOUT
    observed = NOW + 1 if variant == 'redated-hash' else NOW - 30
    original_again = make_receipt(db, url=p, text=text, observed=observed, retrieved=NOW + 1)
    repeated = dict(new, citations=[cite(original_again, stance='contradicts')])
    held = [position('C1')]
    assert append(db, exit_revision(repeated), 3, now=NOW + 2, positions=held)['reason'] == 'exit_needs_new_observation'
    assert append(db, exit_revision(new), 3, now=NOW + 2, positions=held)['state'] == 'appended'


@pytest.mark.parametrize('variation', ['new-id', 'shorter', 'longer', 'mirror', 'changed-sentence'])
def test_exit_compares_normalized_passages_across_claims_and_hosts(db, variation):
    _, [new] = exit_evidence(db)
    excerpt = PASSAGE
    text = ABOUT + ' Navigation banner.'
    url = 'https://harbor.example/docs'
    if variation == 'shorter':
        excerpt = PASSAGE[:-1]
    if variation == 'longer':
        excerpt = PASSAGE + ' Navigation banner.'
    if variation == 'mirror':
        url = 'https://mirror.example/notice'
        excerpt = '  ' + PASSAGE.upper().replace(' ', '  ') + '  '
        text = ABOUT.replace(PASSAGE, excerpt) + ' Mirrored page with a banner.'
    if variation == 'changed-sentence':
        excerpt = 'The settlement product no longer accepts interval receipts.'
        text = ABOUT.replace(PASSAGE, excerpt)
    receipt = make_receipt(db, url=url, text=text, observed=NOW + 1, retrieved=NOW + 1)
    cited = dict(new, citations=[cite(receipt, passage=excerpt, stance='contradicts')])
    details = None
    if variation == 'new-id':
        cited['id'] = 'C9'
        details = {'new_material': [dict(claim='C9', why_material='A production failure undermines the thesis.')]}
    result = append(db, exit_revision(cited, details=details), 1, now=NOW + 2, positions=[position('C1')])
    if variation == 'changed-sentence':
        assert result['state'] == 'appended'
    else:
        assert result['reason'] == 'exit_needs_new_observation'


def test_identical_page_bytes_with_a_different_passage_are_not_new_exit_evidence(db):
    _, [new] = exit_evidence(db)
    again = make_receipt(db, observed=NOW + 1, retrieved=NOW + 1)
    other = f'Harbor Tech is deployed on BSC at {MINT}.'
    cited = dict(new, citations=[cite(again, passage=other, stance='contradicts')])
    result = append(db, exit_revision(cited), 1, now=NOW + 2, positions=[position('C1')])
    assert result['reason'] == 'exit_needs_new_observation'


def test_moving_a_pages_date_line_does_not_create_new_exit_evidence(db):
    old_date = 'Updated November 28, 2026.'
    new_date = 'Updated November 30, 2026.'
    old = make_receipt(db, text=ABOUT + '\n' + old_date, observed=None)
    start = claim(topic='deployed', label='verified_fact', status='intact',
                  citations=[cite(old, date_passage=old_date)])
    assert append(db, thesis(start))['state'] == 'appended'

    held = [position('C1')]
    republished = make_receipt(db, text=new_date + '\n' + ABOUT, observed=None, retrieved=NOW + DAY + 1)
    changed = dict(start, label='contradicted', status='invalidated',
                   citations=[cite(republished, stance='contradicts', date_passage=new_date)])
    assert append(db, exit_revision(changed), 1, now=NOW + DAY + 2, positions=held)['reason'] == 'exit_needs_new_observation'

    excerpt = 'The settlement program no longer processes any interval receipts.'
    new = make_receipt(db, text=new_date + '\n' + ABOUT.replace(PASSAGE, excerpt), observed=None, retrieved=NOW + DAY + 1)
    changed['citations'] = [cite(new, passage=excerpt, stance='contradicts', date_passage=new_date)]
    assert append(db, exit_revision(changed), 1, now=NOW + DAY + 2, positions=held)['state'] == 'appended'


def test_trader_signal_alone_cannot_authorize_an_exit_under_another_kind(db):
    _, [new] = exit_evidence(db, kind='trader_signal')
    assert append(db, exit_revision(new, kind='core_claim_false'), 1, now=NOW + 2,
                  positions=[position('C1')]).get('reason') == 'trader_exit_needs_thesis_evidence'
