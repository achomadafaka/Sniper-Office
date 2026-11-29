import hashlib
import json
import sqlite3
from datetime import datetime, timezone

import pytest

from sniper_office.services import invest_receipts as R


ALPHA = '0x' + 'aB' * 20
BETA = '0x' + 'B3' * 20
IDENTITY = dict(network='bsc', mint=ALPHA, name='River Project', ticker='RIVR',
                site='https://river.example', repo='https://github.com/river/repo',
                accounts=['https://social.example/river'])
ASSOCIATION = f'River Project launched on BNB Smart Chain at {ALPHA}.'
GITHUB_REPOSITORY = 'https://github.com/river/repo'
GITHUB_API = 'https://api.github.com/repos/river/repo'
NOW = 1_800_000_000


@pytest.fixture
def db():
    with sqlite3.connect(':memory:') as conn:
        yield conn


def record(conn, source_url=None, **kwargs):
    fields = dict(actor_id='investor', kind='web', source_url=source_url, text=ASSOCIATION,
                  now=NOW, query={'offset': 0}, scope={}, http_status=200 if source_url else None)
    fields.update(kwargs)
    return R.record(conn, **fields)


def market_anchor(conn, *urls, **kwargs):
    claims = dict(reserves=dict(base_token=ALPHA), listed_links=[dict(kind='website', url=url) for url in urls])
    observed = kwargs.get('observed_at', kwargs.get('now', NOW))
    options = dict(kind='market', scope=dict(network='bsc', mint=ALPHA), text='market listing',
                   structured=dict(provider='dexscreener', provider_claim=claims), observed_at=observed,
                   observed_basis='measured' if observed is not None else 'unknown')
    return record(conn, **(options | kwargs))


def branch_proof(conn, *, endpoint=GITHUB_API, full_name='River/Repo', branch='main', status=200,
                 at=1_800_000_000, description='', requested_url=None, **observations):
    text = json.dumps(dict(description=description, full_name=full_name, default_branch=branch))
    structured = dict(url=endpoint, response_url=endpoint, status=status, offset=0, text_length=len(text),
                      next_offset=None, truncated=False, text=text)
    return record(conn, endpoint, kind='repo', text=text, now=at, http_status=status, requested_url=requested_url,
                  structured=structured | observations)


def test_record_hashes_full_text_and_bounds_extract(db):
    text = '€' * (R.EXTRACT_MAX + 6) + ' ' + ASSOCIATION
    key = record(db, 'https://river.example/docs', text=text, structured={'full': '€' * R.STRUCTURED_MAX})
    item = R.get(db, [key, 'unknown'])[key]
    assert item['sha256'] == hashlib.sha256(text.encode()).hexdigest()
    assert item['extract'] == text[:R.EXTRACT_MAX]
    assert item['structured'] is None
    assert len(item['windows']) <= R.WINDOWS_MAX
    assert all(len(window) <= R.WINDOW_CHARS for window in item['windows'])
    assert R.binding_of(item, IDENTITY) == 'associates'


def test_receipts_are_append_only_even_under_replace(db):
    key = record(db)
    db.execute('PRAGMA recursive_triggers=OFF')
    with pytest.raises(sqlite3.IntegrityError, match='append_only'):
        db.execute('UPDATE invest_receipts SET publisher=? WHERE id=?', ('elsewhere', key))
    with pytest.raises(sqlite3.IntegrityError, match='append_only'):
        db.execute('DELETE FROM invest_receipts WHERE id=?', (key,))
    with pytest.raises(sqlite3.IntegrityError, match='append_only'):
        db.execute('INSERT OR REPLACE INTO invest_receipts SELECT * FROM invest_receipts WHERE id=?', (key,))
    assert R.get(db, [key])[key]['extract'] == ASSOCIATION


@pytest.mark.parametrize('mode', ['legacy-short-summary', 'non-page-text', 'contract-only'])
def test_prior_receipts_use_hashable_capture_only_for_page_evidence_and_keep_address_mentions(db, mode):
    kind = 'fast_omo' if mode == 'non-page-text' else 'web'
    content = f'The exact address {ALPHA} was recorded.' if mode == 'contract-only' else ASSOCIATION
    scope = {} if mode == 'contract-only' else dict(network='bsc', mint=ALPHA)
    structured = {
        'legacy-short-summary': {'text': 'Legacy summary.'},
        'non-page-text': {'text': 'This is structured provider context. ' * 15},
        'contract-only': None,
    }[mode]
    receipt = record(db, 'https://river.example/notice', kind=kind, text=content, scope=scope, structured=structured)
    rows = list(R.prior_coin_receipts(db, actor_id='investor', identity=IDENTITY, through=NOW))
    assert rows == [(receipt, NOW, hashlib.sha256(content.encode()).hexdigest(), content)]


def test_reserved_wake_context_cannot_be_supplied_in_a_query(db):
    with pytest.raises(ValueError, match='receipt_query_reserved'):
        record(db, query={R.WAKE_CONTEXT: {'wake_id': 'model-supplied'}})


def test_prior_receipts_return_retrieval_order_with_stable_insertion_ties(db):
    db.execute('PRAGMA reverse_unordered_selects=ON')
    latest = record(db, now=NOW)
    first = record(db, now=NOW-5)
    next_at_same_time = record(db, now=NOW-5)
    rows = R.prior_coin_receipts(db, actor_id='investor', identity=IDENTITY, through=NOW)
    assert [row[0] for row in rows] == [first, next_at_same_time, latest]


def test_replay_receipts_order_by_capture_time_even_when_imported_later(db):
    db.execute('CREATE TABLE invest_replay_receipt_sources (receipt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)')
    captures = [record(db, now=NOW + offset) for offset in (-4, 0, -3)]
    db.executemany('INSERT INTO invest_replay_receipt_sources VALUES (?,?)', [(key, 'replay') for key in captures])
    rows = R.prior_coin_receipts(db, actor_id='investor', identity=IDENTITY, through=NOW, replay_run_id='replay')
    assert [row[0] for row in rows] == [captures[0], captures[2], captures[1]]


def test_history_yields_older_valid_receipt_before_reporting_first_unverifiable_capture(db):
    db.execute('PRAGMA reverse_unordered_selects=ON')
    body = ASSOCIATION.ljust(R.EXTRACT_MAX + 1, 'x')
    wake = {'wake_id': 'host-wake', 'leases': []}
    record(db, now=NOW, text=body, wake_context=wake)
    earliest = record(db, now=NOW-5)
    first_bad = record(db, now=NOW-2, text=body, wake_context=wake)
    rows = R.prior_coin_receipts(db, actor_id='investor', identity=IDENTITY, through=NOW)
    assert next(rows)[0] == earliest
    with pytest.raises(R.ExitHistoryUnverifiable, match=first_bad):
        next(rows)


@pytest.mark.parametrize('wake', [False, True], ids=['legacy-prefix', 'verified-wake'])
def test_large_page_history_accepts_a_legacy_prefix_or_a_verified_wake_capture(db, wake):
    content = ASSOCIATION.ljust(R.EXTRACT_MAX + 1, 'x')
    key = record(db, text=content, structured={'text': content} if wake else None,
                 wake_context={'wake_id': 'host-wake', 'leases': []} if wake else None)
    [row] = R.prior_coin_receipts(db, actor_id='investor', identity=IDENTITY, through=NOW)
    assert row == (key, NOW, hashlib.sha256(content.encode()).hexdigest(),
                   content if wake else content[:R.EXTRACT_MAX])


@pytest.mark.parametrize('variant', ['available', 'missing', 'legacy'])
def test_long_chain_receipt_preserves_its_prefix_with_or_without_structured_data(db, variant):
    body = 'Stored token account balances. ' * 180
    assert len(body) > R.EXTRACT_MAX
    wake = None if variant == 'legacy' else {'wake_id': 'host-wake', 'leases': []}
    structured = {'balances': [1, 2]} if variant == 'available' else None
    key = record(db, kind='chain', text=body, scope=dict(network='bsc', mint=ALPHA),
                 structured=structured, wake_context=wake)
    rows = list(R.prior_coin_receipts(db, actor_id='investor', identity=IDENTITY, through=NOW))
    assert rows == [(key, NOW, hashlib.sha256(body.encode()).hexdigest(), body[:R.EXTRACT_MAX])]


def test_address_alone_does_not_bind(db):
    cases = [(f'Contract address {ALPHA.lower()}.', 'mentions_contract'),
             (f'{ALPHA} ' + 'word ' * 50 + 'River Project on BSC', 'mentions_contract'),
             (f'River Project on BSC at {ALPHA}8', 'name_and_chain'),
             ('Lookup RIVR for price', 'ticker')]
    for text, expected in cases:
        key = record(db, 'https://river.example/docs', text=text)
        assert R.binding_of(R.get(db, [key])[key], IDENTITY) == expected
    key = record(db, 'https://river.example/docs', text='The River Project uses a base rate of 3%. ' + ALPHA)
    assert R.binding_of(R.get(db, [key])[key], dict(IDENTITY, network='base')) == 'mentions_contract'


def test_a_window_edge_cannot_turn_a_longer_address_into_the_exact_mint(db):
    prefix = f'{BETA} River Project on BSC'.ljust(R.WINDOW_CHARS - len(ALPHA))
    key = record(db, 'https://river.example/docs', text=prefix + ALPHA + '8')
    assert R.binding_of(R.get(db, [key])[key], IDENTITY) == 'name_and_chain'


def test_caller_subject_never_sets_scope(db):
    key = record(db, kind='market', scope=dict(network='bsc', mint=BETA), caller_subject=IDENTITY,
                 text=ASSOCIATION, structured={'provider': 'dexscreener', 'price': 1}, observed_at=1, observed_basis='measured')
    item = R.get(db, [key])[key]
    assert item['caller_subject'] == IDENTITY
    assert item['mint'] == BETA.lower()
    assert item['publisher'] == 'dexscreener'
    assert R.about(item, IDENTITY) == 'other'
    assert R.about(item, dict(IDENTITY, mint=BETA)) == 'coin'


def test_mirror_and_offset_share_content_root_discovery_does_not(db):
    discover = record(db, 'https://find.example/', kind='search', text='search results')
    site = record(db, 'https://team.example/sheet?offset=0#section', discovery=discover)
    offset = record(db, 'https://team.example/sheet?offset=900', discovery=discover,
                    text='later slice', query={'offset': 900})
    mirror = record(db, 'https://mirror.example/copy', discovery=discover)
    unrelated = record(db, 'https://elsewhere.example/note', discovery=discover, text='different')
    items = R.get(db, [discover, site, offset, mirror, unrelated])
    assert {items[k]['content_root'] for k in (site, offset, mirror)} == {'https://team.example/sheet'}
    assert len({items[k]['content_root'] for k in (discover, site, unrelated)}) == 3
    assert items[discover]['independent'] == 0
    assert items[mirror]['discovery'] == discover


def test_identity_paths_need_association_and_distinct_publishers(db):
    ids = [record(db, 'https://river.example/start'), record(db, GITHUB_REPOSITORY, kind='repo'),
           record(db, 'https://social.example/river/posts/1', text=ALPHA),
           record(db, 'https://social.example/river-clone/posts/1'), record(db, 'https://github.com/river/another-repo')]
    paths = R.identity_paths(R.get(db, ids).values(), IDENTITY)
    assert paths == {'project_site': ('river.example', '/'), 'repo': ('github.com', '/river/repo')}


def test_primary_only_for_host_confirmed_paths(db):
    page = record(db, 'https://river.example/protocol/product', text='product text without a mint')
    subdomain = record(db, 'https://docs.river.example/protocol/product', text='product text without a mint')
    sibling = record(db, 'https://river.example/protocol-v2/product', text='product text without a mint')
    impostor = record(db, 'https://mirror.example/copy')
    faked = dict(IDENTITY, verified_paths={('mirror.example', '/')})
    item = R.get(db, [page, subdomain, sibling, impostor])
    assert R.primary_paths(db, faked, now=NOW) == set()
    assert R.source_type(item[impostor], faked) == 'secondary'
    proof = record(db, 'https://river.example/protocol/docs')
    assert R.source_type(R.get(db, [proof])[proof], IDENTITY) == 'secondary'
    assert R.primary_paths(db, IDENTITY, now=NOW) == set()
    market_anchor(db, 'https://river.example/protocol')
    paths = R.primary_paths(db, IDENTITY, now=NOW)
    assert paths == {('river.example', '/protocol')}
    assert R.source_type(item[page], IDENTITY, verified_paths=paths) == 'primary'
    assert R.source_type(item[subdomain], IDENTITY, verified_paths=paths) == 'secondary'
    assert R.source_type(item[sibling], IDENTITY, verified_paths=paths) == 'secondary'
    assert R.source_type(item[impostor], IDENTITY, verified_paths=paths) == 'secondary'


def test_another_repository_under_the_verified_owner_stays_secondary(db):
    api = branch_proof(db)
    branches = R.github_default_branches(R.get(db, [api]).values())
    market_anchor(db, GITHUB_REPOSITORY)
    record(db, 'https://github.com/river/repo/blob/main/README.md', kind='repo')
    official = record(db, 'https://github.com/river/repo/blob/main/docs/page.md', kind='repo', text='Another official page.')
    other = record(db, 'https://github.com/river/other-repo/blob/main/README.md', kind='repo',
                   text='Unrelated repository.', requested_url='https://github.com/river/repo/old-path')
    items = R.get(db, [official, other])
    paths = R.primary_paths(db, IDENTITY, now=NOW)
    assert paths == {('github.com', '/river/repo')}
    assert R.source_type(items[official], IDENTITY, verified_paths=paths, default_branches=branches) == 'primary'
    assert R.source_type(items[other], IDENTITY, verified_paths=paths, default_branches=branches) == 'secondary'


def test_unreserved_path_encoding_keeps_the_exact_repository(db):
    key = record(db, 'https://github.com/%52iver/%72epo', kind='repo')
    market_anchor(db, GITHUB_REPOSITORY)
    assert R.identity_paths(R.get(db, [key]).values(), IDENTITY) == {'repo': ('github.com', '/river/repo')}
    assert R.primary_paths(db, IDENTITY, now=NOW) == {('github.com', '/river/repo')}


@pytest.mark.parametrize('path', ('issues/1', 'discussions/1', '%69ssues/1', 'pull/1', 'wiki',
                                  'releases/tag/v1', 'releases/latest', 'commit/deadbeef', 'tree/other',
                                  'tree/main/deeper', 'blob/deadbeef/README.md', 'blob/other/README.md',
                                  'blob/main', 'blob/main//README.md', 'raw/main/README.md', 'actions'))
def test_repo_non_allowlisted_pages_stay_secondary_even_with_an_anchor(db, path):
    api = branch_proof(db)
    branches = R.github_default_branches(R.get(db, [api]).values())
    key = record(db, 'https://github.com/river/repo/' + path, kind='repo')
    listed = market_anchor(db, R.get(db, [key])[key]['source_url'])
    items = R.get(db, [key])
    assert R.identity_paths(items.values(), IDENTITY, default_branches=branches) == {}
    assert R.source_type(items[key], IDENTITY, verified_paths={('github.com', '/river/repo')},
                         default_branches=branches) == 'secondary'
    assert R.identity_paths(items.values(), dict(IDENTITY, repo=items[key]['source_url']), default_branches=branches) == {}
    assert R.market_link_paths(R.get(db, [listed])[listed], IDENTITY, default_branches=branches) == set()


def test_github_host_alone_cannot_be_an_official_site(db):
    key = record(db, 'https://github.com/river/repo/docs', kind='repo')
    broad_site = dict(IDENTITY, site='https://github.com', repo=None)
    assert R.identity_paths(R.get(db, [key]).values(), broad_site) == {}


@pytest.mark.parametrize('path', [
    '/river/repo/../evil', '/river/repo/./note', '/river/repo/%2e%2E/evil',
    '/river/repo/docs%2F..%2fevil', '/river/repo/docs%5c..%5Cevil', '/river/repo/docs\\..\\evil',
])
def test_ambiguous_repository_paths_never_verify(db, path):
    record(db, GITHUB_REPOSITORY, kind='repo')
    market_anchor(db, GITHUB_REPOSITORY)
    key = record(db, 'https://github.com' + path, kind='repo')
    items = R.get(db, [key])
    assert R.identity_paths(items.values(), IDENTITY) == {}
    assert R.source_type(items[key], IDENTITY, verified_paths=R.primary_paths(db, IDENTITY, now=NOW)) == 'secondary'


def test_market_anchor_tracks_segment_boundaries(db):
    listed = market_anchor(db, 'https://river.example/protocol')
    market = R.get(db, [listed])[listed]
    assert R.market_link_paths(market, IDENTITY) == {('river.example', '/protocol')}
    witness = record(db, 'https://river.example/protocol-v2/docs')
    assert R.anchored_source_paths(R.get(db, [listed, witness]).values(), IDENTITY, now=NOW) == set()
    witness = record(db, 'https://river.example/protocol/docs')
    assert R.anchored_source_paths(R.get(db, [listed, witness]).values(), IDENTITY, now=NOW) == {('river.example', '/protocol')}


@pytest.mark.parametrize('homepage', ['', '/', '/index.html'])
def test_own_domain_root_anchors_only_the_declared_exact_host_homepage(db, homepage):
    listed = market_anchor(db, 'https://river.example/')
    witness = record(db, 'https://river.example' + homepage)
    subdomain = record(db, 'https://docs.river.example/witness')
    page = record(db, 'https://river.example/product', text='Extra product evidence.')
    rows = R.get(db, [listed, witness, subdomain, page])
    assert R.market_link_paths(rows[listed], IDENTITY) == {('river.example', '/')}
    assert R.anchored_source_paths((rows[listed], rows[subdomain]), IDENTITY, now=NOW) == set()
    site = dict(IDENTITY, site='https://docs.river.example')
    assert R.market_link_paths(rows[listed], site) == set()
    paths = R.primary_paths(db, IDENTITY, now=NOW)
    assert paths == {('river.example', '/')}
    assert R.source_type(rows[witness], IDENTITY, verified_paths=paths) == 'primary'
    assert R.source_type(rows[page], IDENTITY, verified_paths=paths) == 'secondary'
    assert R.source_type(rows[subdomain], IDENTITY, verified_paths=paths) == 'secondary'


@pytest.mark.parametrize('host, page', [('pump.fun', '/user/evil'), ('unknown-platform.example', '/user/evil'),
                                        ('river.example', '/docs/index.html'), ('river.example', '/?user=evil'),
                                        ('river.example', '/index.html#user'), ('river.example', '/index.html/')])
def test_provider_root_cannot_promote_a_deep_or_parameterized_association_witness(db, host, page):
    root = 'https://' + host
    identity = dict(IDENTITY, site=root)
    listed = market_anchor(db, root)
    witness = record(db, root + page)
    rows = R.get(db, [listed, witness])
    assert R.binding_of(rows[witness], identity) == 'associates'
    assert R.anchored_source_paths(rows.values(), identity, now=NOW) == set()
    assert R.primary_paths(db, identity, now=NOW) == set()


@pytest.mark.parametrize('path', ['/?user=evil', '/index.html#user', '///'])
def test_parameterized_or_ambiguous_provider_homepage_never_anchors(db, path):
    market = market_anchor(db, 'https://river.example' + path)
    homepage = record(db, 'https://river.example')
    rows = R.get(db, [market, homepage])
    assert R.market_link_paths(rows[market], IDENTITY) == set()
    assert R.anchored_source_paths(rows.values(), IDENTITY, now=NOW) == set()


@pytest.mark.parametrize('host', ['t.me', 'telegram.me', 'm.twitter.com', 'www.x.com', 'gitlab.com',
                                   'discord.gg', 'river.medium.com', 'linktr.ee', 'youtu.be', 'docs.google.com',
                                   'instagram.com', 'mobile.facebook.com', 'old.reddit.com', 'river.github.io',
                                   'dev.to', 'hashnode.com', 'warpcast.com', 'four.meme', 'telegra.ph', 'bio.link', 'pastebin.com'])
def test_shared_platform_aliases_reject_roots_and_one_segment_listings(db, host):
    url = 'https://' + host
    identity = dict(IDENTITY, site=url)
    listed = market_anchor(db, url + '/', url + '/s')
    witness = record(db, url + '/s/river')
    rows = R.get(db, [listed, witness])
    assert R.market_link_paths(rows[listed], identity) == set()
    assert R.anchored_source_paths(rows.values(), identity, now=NOW) == set()
    assert R.source_type(rows[witness], identity, verified_paths={(host, '/')}) == 'secondary'


@pytest.mark.parametrize('site,account', [('https://t.me', 'https://t.me/s/river'),
                                          ('https://github.com', GITHUB_REPOSITORY)])
def test_a_listed_shared_platform_path_can_anchor_its_exact_account(db, site, account):
    identity = dict(IDENTITY, site=site, accounts=[account])
    listed = market_anchor(db, site, account)
    witness = record(db, account)
    rows = R.get(db, [listed, witness])
    host, prefix = account.removeprefix('https://').split('/', 1)
    assert R.market_link_paths(rows[listed], identity) == {(host, '/' + prefix)}
    assert R.anchored_source_paths(rows.values(), identity, now=NOW) == {(host, '/' + prefix)}


@pytest.mark.parametrize('observed,retrieved,accepted', [
    (NOW - 86400, NOW - 10, True), (NOW - 86401, NOW, False), (NOW - 1, NOW - 2, False),
    (NOW - 1, NOW + 1, False), (NOW + 1, NOW + 2, False), (None, NOW, False),
], ids=['boundary', 'stale-observation', 'after-retrieval', 'future-retrieval', 'future-observation', 'missing'])
def test_primary_proof_age_uses_its_observation_and_retrieval_order(db, observed, retrieved, accepted):
    listed = market_anchor(db, 'https://river.example/protocol', now=retrieved, observed_at=observed)
    witness = record(db, 'https://river.example/protocol/docs')
    rows = R.get(db, [listed, witness])
    expected = {('river.example', '/protocol')} if accepted else set()
    assert R.anchored_source_paths(rows.values(), IDENTITY, now=NOW) == expected
    assert R.primary_paths(db, IDENTITY, now=NOW) == expected


def test_stored_primary_paths_require_successful_witnesses_and_visible_anchors(db):
    protocol = 'https://river.example/protocol'
    now = 1_800_000_000
    market_anchor(db, protocol, now=now + 5)
    record(db, protocol + '/not-found', now=now - 1, http_status=404)
    assert R.primary_paths(db, IDENTITY, now=now + 5) == set()
    record(db, protocol + '/overview', now=now + 2)
    assert R.primary_paths(db, IDENTITY, now=now + 4) == set()
    assert R.primary_paths(db, IDENTITY, now=now + 5) == {('river.example', '/protocol')}


@pytest.mark.parametrize('branch,path', [('main', 'tree/main'), ('main', 'blob/main/README.md'),
                                          ('stable/release', 'blob/stable/release/README.md')])
def test_default_branch_routes_need_a_matching_host_metadata_receipt(db, branch, path):
    source = record(db, GITHUB_REPOSITORY + '/' + path, kind='repo')
    api = branch_proof(db, branch=branch)
    listed = market_anchor(db, GITHUB_REPOSITORY + '/' + path)
    items = R.get(db, [source, api, listed])
    anchored = {('github.com', '/river/repo')}
    assert R.identity_paths([items[source]], IDENTITY) == {}
    assert R.source_type(items[source], IDENTITY, verified_paths=anchored) == 'secondary'
    branches = R.github_default_branches(items.values())
    assert branches == {'river/repo': dict(default_branch=branch, receipt_id=api, retrieved_at=1_800_000_000)}
    assert R.identity_paths([items[source]], IDENTITY, default_branches=branches) == {'repo': ('github.com', '/river/repo')}
    assert R.source_type(items[source], IDENTITY, verified_paths=anchored, default_branches=branches) == 'primary'
    assert R.source_type(items[api], IDENTITY, verified_paths=anchored, default_branches=branches) == 'secondary'
    assert R.market_link_paths(items[listed], IDENTITY, default_branches=branches) == {('github.com', '/river/repo/' + path)}


@pytest.mark.parametrize('updates', [
    dict(endpoint=GITHUB_API + '/releases'),
    dict(endpoint=GITHUB_API + '?anything=1'),
    dict(endpoint='https://api.github.com.evil.test/repos/river/repo'),
    dict(endpoint='http://api.github.com/repos/river/repo'),
    dict(full_name='unrelated/repo'),
    dict(status=404),
    dict(branch='deadbeef'),
    dict(branch='main/../../other'),
    dict(offset=1),
    dict(truncated=True),
    dict(response_url='https://untrusted.example/'),
    dict(text='{"full_name":"River/Repo","default_branch":"forged"}'),
])
def test_github_metadata_must_be_complete_host_captured_and_exact(db, updates):
    key = branch_proof(db, **updates)
    assert R.github_default_branches(R.get(db, [key]).values()) == {}


def test_default_branch_is_read_from_full_captured_json_after_the_extract_cap(db):
    key = branch_proof(db, description='x' * (R.EXTRACT_MAX + 10))
    row = R.get(db, [key])[key]
    assert '"default_branch"' not in row['extract']
    assert R.github_default_branches([row])['river/repo']['receipt_id'] == key


def test_default_branch_provenance_uses_latest_known_receipt_and_fails_closed_on_conflict(db):
    old = branch_proof(db, branch='main', at=1_799_999_990)
    newest = branch_proof(db, branch='stable/release')
    ambiguous = branch_proof(db, branch='another')
    items = R.get(db, [old, newest, ambiguous])
    assert R.github_default_branches([items[old], items[newest]]) == {
        'river/repo': dict(default_branch='stable/release', receipt_id=newest, retrieved_at=1_800_000_000),
    }
    assert R.github_default_branches(items.values()) == {}


def test_github_proof_rejects_changed_structured_branch_with_original_digest(db):
    key = branch_proof(db, branch='main')
    row = R.get(db, [key])[key]
    assert R.github_default_branches([row])['river/repo']['default_branch'] == 'main'
    page = row['structured']
    payload = json.loads(page['text'])
    replacement = json.dumps(dict(payload, default_branch='evil'))
    assert len(replacement) == page['text_length']
    changed = dict(row, structured=dict(page, text=replacement))
    assert changed['sha256'] == row['sha256']
    assert R.github_default_branches([changed]) == {}


def test_journal_reconciles_branch_proof_for_named_repositories_as_of_cutoff(db):
    old = branch_proof(db, branch='main', at=NOW - 5)
    new = branch_proof(db, branch='stable/release', at=NOW)
    branch_proof(db, endpoint=GITHUB_API.rsplit('/', 1)[0] + '/unrelated',
                 full_name='River/Unrelated', branch='other', at=NOW)
    assert R.github_default_branches(R.get(db, [old]).values())['river/repo']['default_branch'] == 'main'
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW - 1) == {
        'river/repo': dict(default_branch='main', receipt_id=old, retrieved_at=NOW - 5),
    }
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW) == {
        'river/repo': dict(default_branch='stable/release', receipt_id=new, retrieved_at=NOW),
    }
    branch_proof(db, branch='unknown-new', at=NOW + 1, truncated=True)
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW)['river/repo']['receipt_id'] == new
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW + 1) == {}


def test_default_branch_proof_expires_at_the_known_now_not_a_future_receipt(db):
    age = 30 * 86400
    old = branch_proof(db, branch='main', at=NOW-age)
    future = branch_proof(db, branch='next', at=NOW+100)
    repo_home = GITHUB_REPOSITORY + '/tree/main'
    witness = record(db, repo_home, kind='repo')
    listed = market_anchor(db, repo_home)
    rows = R.get(db, [old, future, witness, listed])
    expected = {'river/repo': dict(default_branch='main', receipt_id=old, retrieved_at=NOW-age)}
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW) == expected
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW+1) == {}
    assert R.anchored_source_paths(rows.values(), IDENTITY, now=NOW) == {('github.com', '/river/repo/tree/main')}
    assert R.anchored_source_paths(rows.values(), IDENTITY, now=NOW+1) == set()
    assert R.primary_paths(db, IDENTITY, now=NOW+1) == set()


def test_newer_github_redirect_from_exact_requested_repo_shadows_old_branch_proof(db):
    old = branch_proof(db, branch='main', at=NOW-10)
    redirected = branch_proof(db, endpoint='https://api.github.com/repositories/12345', requested_url=GITHUB_API,
                              full_name='River/Renamed', branch='renamed')
    rows = R.get(db, [old, redirected])
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW-1)['river/repo']['receipt_id'] == old
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW) == {}
    assert R.github_default_branches(rows.values()) == {}
    new = branch_proof(db, branch='stable', at=NOW+1)
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW+1)['river/repo']['receipt_id'] == new


@pytest.mark.parametrize('changes', [
    {'requested_url': None},
    {'requested_url': GITHUB_API+'?redirect=1'},
    {'endpoint': 'https://api.github.com/repositories/not-an-id'},
    {'endpoint': 'https://api.github.com.example/repositories/12345'},
    {'response_url': 'https://api.github.com/repositories/99999'},
    {'status': 404},
])
def test_unconfirmed_github_redirect_does_not_shadow_exact_repository_proof(db, changes):
    old = branch_proof(db, branch='main', at=NOW-10)
    redirect = dict(endpoint='https://api.github.com/repositories/12345', requested_url=GITHUB_API)
    branch_proof(db, **(redirect | changes))
    assert R.journal_github_default_branches(db, [IDENTITY], now=NOW)['river/repo']['receipt_id'] == old


def test_dated_passage_parses_only_exact_substrings():
    text = 'The paper shipped on October 1, 2025. Dated 2025-09-07.'
    assert R.dated_observed_at(text, 'shipped on October 1, 2025') == datetime(2025, 10, 1, tzinfo=timezone.utc).timestamp()
    assert R.dated_observed_at(text, 'Dated 2025-09-07') == datetime(2025, 9, 7, tzinfo=timezone.utc).timestamp()
    assert R.dated_observed_at(text, 'october 1, 2025') is None
    assert R.dated_observed_at(text, text) is None
    assert R.dated_observed_at('posted 2025-02-29', '2025-02-29') is None
