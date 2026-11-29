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


@pytest.fixture
def db():
    with sqlite3.connect(':memory:') as conn:
        yield conn


def record(conn, source_url=None, **kwargs):
    fields = dict(actor_id='investor', kind='web', source_url=source_url, text=ASSOCIATION,
                  now=1_800_000_000, query={'offset': 0}, scope={}, http_status=200 if source_url else None)
    fields.update(kwargs)
    return R.record(conn, **fields)


def market_anchor(conn, *urls, **kwargs):
    claims = dict(reserves=dict(base_token=ALPHA), listed_links=[dict(kind='website', url=url) for url in urls])
    options = dict(kind='market', scope=dict(network='bsc', mint=ALPHA), text='market listing',
                   structured=dict(provider='dexscreener', provider_claim=claims))
    return record(conn, **(options | kwargs))


def branch_proof(conn, *, endpoint=GITHUB_API, full_name='River/Repo', branch='main', status=200,
                 at=1_800_000_000, description='', **observations):
    text = json.dumps(dict(description=description, full_name=full_name, default_branch=branch))
    structured = dict(url=endpoint, response_url=endpoint, status=status, offset=0, text_length=len(text),
                      next_offset=None, truncated=False, text=text)
    return record(conn, endpoint, kind='repo', text=text, now=at, http_status=status, structured=structured | observations)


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
    assert R.primary_paths(db, faked) == set()
    assert R.source_type(item[impostor], faked) == 'secondary'
    proof = record(db, 'https://river.example/protocol/docs')
    assert R.source_type(R.get(db, [proof])[proof], IDENTITY) == 'secondary'
    assert R.primary_paths(db, IDENTITY) == set()
    market_anchor(db, 'https://river.example', 'https://river.example/protocol')
    paths = R.primary_paths(db, IDENTITY)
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
    paths = R.primary_paths(db, IDENTITY)
    assert paths == {('github.com', '/river/repo')}
    assert R.source_type(items[official], IDENTITY, verified_paths=paths, default_branches=branches) == 'primary'
    assert R.source_type(items[other], IDENTITY, verified_paths=paths, default_branches=branches) == 'secondary'


def test_unreserved_path_encoding_keeps_the_exact_repository(db):
    key = record(db, 'https://github.com/%52iver/%72epo', kind='repo')
    market_anchor(db, GITHUB_REPOSITORY)
    assert R.identity_paths(R.get(db, [key]).values(), IDENTITY) == {'repo': ('github.com', '/river/repo')}
    assert R.primary_paths(db, IDENTITY) == {('github.com', '/river/repo')}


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
    assert R.source_type(items[key], IDENTITY, verified_paths=R.primary_paths(db, IDENTITY)) == 'secondary'


def test_market_anchor_rejects_a_bare_host_and_tracks_segment_boundaries(db):
    listed = market_anchor(db, 'https://river.example/', 'https://river.example/protocol')
    market = R.get(db, [listed])[listed]
    assert R.market_link_paths(market, IDENTITY) == {('river.example', '/protocol')}
    witness = record(db, 'https://river.example/protocol-v2/docs')
    assert R.anchored_source_paths(R.get(db, [listed, witness]).values(), IDENTITY) == set()
    witness = record(db, 'https://river.example/protocol/docs')
    assert R.anchored_source_paths(R.get(db, [listed, witness]).values(), IDENTITY) == {('river.example', '/protocol')}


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


def test_dated_passage_parses_only_exact_substrings():
    text = 'The paper shipped on October 1, 2025. Dated 2025-09-07.'
    assert R.dated_observed_at(text, 'shipped on October 1, 2025') == datetime(2025, 10, 1, tzinfo=timezone.utc).timestamp()
    assert R.dated_observed_at(text, 'Dated 2025-09-07') == datetime(2025, 9, 7, tzinfo=timezone.utc).timestamp()
    assert R.dated_observed_at(text, 'october 1, 2025') is None
    assert R.dated_observed_at(text, text) is None
    assert R.dated_observed_at('posted 2025-02-29', '2025-02-29') is None
