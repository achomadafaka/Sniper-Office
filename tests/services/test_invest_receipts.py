import hashlib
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


@pytest.fixture
def db():
    with sqlite3.connect(':memory:') as conn:
        yield conn


def record(conn, source_url=None, **kwargs):
    fields = dict(actor_id='investor', kind='web', source_url=source_url, text=ASSOCIATION,
                  now=1_800_000_000, query={'offset': 0}, scope={})
    fields.update(kwargs)
    return R.record(conn, **fields)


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
    ids = [record(db, 'https://river.example/start'), record(db, 'https://github.com/river/repo/tree/main', kind='repo'),
           record(db, 'https://social.example/river/posts/1', text=ALPHA),
           record(db, 'https://social.example/river-clone/posts/1'), record(db, 'https://github.com/river/another-repo')]
    paths = R.identity_paths(R.get(db, ids).values(), IDENTITY)
    assert paths == {'project_site': ('river.example', '/'), 'repo': ('github.com', '/river/repo')}


def test_primary_only_for_host_confirmed_paths(db):
    page = record(db, 'https://river.example/product', text='product text without a mint')
    subdomain = record(db, 'https://docs.river.example/product', text='product text without a mint')
    impostor = record(db, 'https://mirror.example/copy')
    faked = dict(IDENTITY, verified_paths={('mirror.example', '/')})
    item = R.get(db, [page, subdomain, impostor])
    assert R.primary_paths(db, faked) == set()
    assert R.source_type(item[impostor], faked) == 'secondary'
    record(db, 'https://river.example/docs')
    paths = R.primary_paths(db, IDENTITY)
    assert paths == {('river.example', '/')}
    assert R.source_type(item[page], IDENTITY, verified_paths=paths) == 'primary'
    assert R.source_type(item[subdomain], IDENTITY, verified_paths=paths) == 'secondary'
    assert R.source_type(item[impostor], IDENTITY, verified_paths=paths) == 'secondary'


def test_another_repository_under_the_verified_owner_stays_secondary(db):
    record(db, 'https://github.com/river/repo/blob/main/README.md', kind='repo')
    official = record(db, 'https://github.com/river/repo/docs/page', kind='repo', text='Another official page.')
    other = record(db, 'https://github.com/river/other-repo/blob/main/README.md', kind='repo',
                   text='Unrelated repository.', requested_url='https://github.com/river/repo/old-path')
    items = R.get(db, [official, other])
    paths = R.primary_paths(db, IDENTITY)
    assert paths == {('github.com', '/river/repo')}
    assert R.source_type(items[official], IDENTITY, verified_paths=paths) == 'primary'
    assert R.source_type(items[other], IDENTITY, verified_paths=paths) == 'secondary'


def test_unreserved_path_encoding_keeps_the_exact_repository(db):
    key = record(db, 'https://github.com/%52iver/%72epo/docs', kind='repo')
    assert R.identity_paths(R.get(db, [key]).values(), IDENTITY) == {'repo': ('github.com', '/river/repo')}
    assert R.primary_paths(db, IDENTITY) == {('github.com', '/river/repo')}


@pytest.mark.parametrize('path', ('issues/1', 'discussions/1', '%69ssues/1', 'pull/1'))
def test_repo_community_pages_cannot_verify_or_inherit_primary_status(db, path):
    key = record(db, 'https://github.com/river/repo/' + path, kind='repo')
    items = R.get(db, [key])
    assert R.identity_paths(items.values(), IDENTITY) == {}
    assert R.source_type(items[key], IDENTITY, verified_paths={('github.com', '/river/repo')}) == 'secondary'
    assert R.identity_paths(items.values(), dict(IDENTITY, repo=items[key]['source_url'])) == {}


def test_github_host_alone_cannot_be_an_official_site(db):
    key = record(db, 'https://github.com/river/repo/docs', kind='repo')
    broad_site = dict(IDENTITY, site='https://github.com', repo=None)
    assert R.identity_paths(R.get(db, [key]).values(), broad_site) == {}


@pytest.mark.parametrize('path', [
    '/river/repo/../evil', '/river/repo/./note', '/river/repo/%2e%2E/evil',
    '/river/repo/docs%2F..%2fevil', '/river/repo/docs%5c..%5Cevil', '/river/repo/docs\\..\\evil',
])
def test_ambiguous_repository_paths_never_verify(db, path):
    record(db, 'https://github.com/river/repo/docs', kind='repo')
    key = record(db, 'https://github.com' + path, kind='repo')
    items = R.get(db, [key])
    assert R.identity_paths(items.values(), IDENTITY) == {}
    assert R.source_type(items[key], IDENTITY, verified_paths=R.primary_paths(db, IDENTITY)) == 'secondary'


def test_dated_passage_parses_only_exact_substrings():
    text = 'The paper shipped on October 1, 2025. Dated 2025-09-07.'
    assert R.dated_observed_at(text, 'shipped on October 1, 2025') == datetime(2025, 10, 1, tzinfo=timezone.utc).timestamp()
    assert R.dated_observed_at(text, 'Dated 2025-09-07') == datetime(2025, 9, 7, tzinfo=timezone.utc).timestamp()
    assert R.dated_observed_at(text, 'october 1, 2025') is None
    assert R.dated_observed_at(text, text) is None
    assert R.dated_observed_at('posted 2025-02-29', '2025-02-29') is None
