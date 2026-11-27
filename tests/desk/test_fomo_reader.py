
from concurrent.futures import ThreadPoolExecutor

from sniper_office.desk import fomo_reader as F, seals
from sniper_office.plugins import load

MINT = 'So11111111111111111111111111111111111111112'
OTHER = '11111111111111111111111111111111'
ACTOR = 'actor'
EPOCH = 'epoch'
AT = 1000


def add_seal(path, mint=MINT, passed=True, at=AT):
    seals.persist(path, dict(request_id=f'{mint}-{at}', kind='order', mint=mint, network_id='solana',
                             actor_id=ACTOR, epoch_id=EPOCH, pool='pool', at=at),
                  [{'id':'rug_rails', 'pass':passed}], {})


def secret(tmp_path, mode=0o600):
    path = tmp_path / 'fomo.env'
    path.write_text(F.ENV_KEY + '=test-refresh\n# keep\n')
    path.chmod(mode)
    return path


def test_host_only_and_opt_in(tmp_path):
    cfg = dict(plugins=['sniper_office.desk.fomo_reader'], desk_db=str(tmp_path / 'desk.db'),
               fomo_env=str(tmp_path / 'fomo.env'))
    assert not load(dict(cfg, role='researcher')).tools
    assert set(load(dict(cfg, role='omo')).tools) == {'fomo_theses', 'fomo_heat_inputs'}
    assert F.reader_for_config(dict(cfg, role='omo')) is F.reader_for_config(dict(cfg, role='scout'))
    assert not load(dict(cfg, role='scout', fomo_env=None)).tools
    assert set(load(dict(cfg, role='scout')).tools) == {'fomo_theses', 'fomo_heat_inputs'}


def test_gate_rotation_rate_cache_and_redaction(tmp_path):
    store = tmp_path / 'seals.db'
    add_seal(store)
    add_seal(store, OTHER)
    env = secret(tmp_path)
    now = [AT]
    calls = []

    def request(url, headers, body=None):
        calls.append(url)
        assert headers['user-agent'].startswith('Mozilla/5.0')
        if url == F.SESSIONS:
            assert headers['privy-client'] == 'react-auth:2.28.1'
            assert body == {'refresh_token': 'test-refresh'}
            now[0] += 7
            return 200, dict(token='test-access', refresh_token='next-refresh')
        assert headers['authorization'] == 'Bearer test-access'
        return 200, {'responseObject': {'items': [
            {'tokenAddress': MINT, 'userHandle': 'tester', 'createdAt': '2026-11-25T12:00:00Z',
             'authorTrade': {'usdValue': 20, 'realizedPnlUsd': -1},
             'comment': {'comment': 'a thesis mentions test-access and next-refresh'}},
            {'tokenAddress': 'wrong', 'userHandle': 'wrong'},
        ]}}

    r = F.Reader(env, store, request=request, clock=lambda: now[0], timer=lambda: now[0])
    assert r.read(MINT, 'other-actor', EPOCH, AT)['reason'] == 'rug_pass_required'
    assert not calls
    doc = r.read(MINT, ACTOR, EPOCH, AT)
    assert doc['state'] == 'known' and len(doc['theses']) == 1
    row = doc['theses'][0]
    assert (row['author'], row['position_size_usd'], row['realized_pnl_usd'], row['unrealized_pnl_usd']) == ('tester', 20, -1, None)
    assert 'test-access' not in str(doc) and 'next-refresh' not in str(doc)
    assert env.read_text() == F.ENV_KEY + '=next-refresh\n# keep\n'
    assert env.stat().st_mode & 0o777 == 0o600
    assert r.read(MINT, ACTOR, EPOCH, AT+1) == doc
    now[0] = AT + 12
    assert r.read(OTHER, ACTOR, EPOCH, AT+12)['reason'] == 'rate_limited'
    assert len(calls) == 2
    now[0] = AT + 17
    assert r.read(OTHER, ACTOR, EPOCH, AT+17)['reason'] == 'mint_unverified'
    assert len(calls) == 3 and calls.count(F.SESSIONS) == 1
    assert r.read(MINT, ACTOR, EPOCH, AT+121)['reason'] == 'rug_pass_required'
    assert len(calls) == 3
    add_seal(store, passed=False, at=AT+18)
    assert r.read(MINT, ACTOR, EPOCH, AT+18)['reason'] == 'rug_pass_required'


def test_failed_rug_or_insecure_file_never_makes_a_request(tmp_path):
    store = tmp_path / 'seals.db'
    add_seal(store, passed=False)
    add_seal(store, OTHER)
    env = secret(tmp_path, 0o644)

    def fail(*a, **k):
        raise AssertionError('outbound request forbidden for this fixture')

    r = F.Reader(env, store, request=fail)
    assert r.read(MINT, ACTOR, EPOCH, AT)['reason'] == 'rug_pass_required'
    assert r.read(OTHER, ACTOR, EPOCH, AT)['reason'] == 'session_unavailable'


def test_heat_inputs_deduplicate_authors_and_preserve_unknowns():
    rows = [
        dict(author='Alice', time='1970-01-01T00:16:00Z', position_size_usd=2000, pnl_pct=-20),
        dict(author='alice', time='1970-01-01T00:16:30Z', position_size_usd=3000, pnl_pct=2),
        dict(author='Bob', time='1970-01-01T00:16:20Z', position_size_usd=1000, pnl_pct=8),
        dict(author=None, time='1970-01-01T00:16:39Z', position_size_usd=9000, pnl_pct=60),
    ]
    summary = F.heat_inputs(rows, 1000)
    assert summary == dict(thesis_count=4, distinct_authors=2, total_position_usd=4000,
                           median_pnl_pct=5, newest_age_s=1, position_sample_n=2, pnl_sample_n=2)
    assert F.heat_score(summary) == 63
    assert F.heat_score(F.heat_inputs([], 1000)) == 0
    assert F.heat_score(F.heat_inputs([dict(author='a')], 1000)) is None
    assert F.heat_score(dict(summary, distinct_authors=9, position_sample_n=9, pnl_sample_n=9,
                             median_pnl_pct=70, total_position_usd=100000)) > 90
    assert F.heat_score(dict(summary, pnl_sample_n=1)) is None


def test_host_score_shares_cache_without_requiring_a_prior_seal(tmp_path):
    store = tmp_path / 'seals.db'
    env = secret(tmp_path)
    calls = []
    def request(url, headers, body=None):
        calls.append(url)
        if url == F.SESSIONS:
            return 200, dict(token='test-access')
        return 200, {'responseObject': {'items': [
            {'tokenAddress': MINT, 'userHandle': 'tester', 'createdAt': '1970-01-01T00:16:30Z',
             'authorTrade': {'usdValue': 200, 'percentageUnrealizedPnl': 10},
             'comment': {'olderThesis': 2, 'newerThesis': 1}},
        ]}}
    r = F.Reader(env, store, request=request, clock=lambda: AT, timer=lambda: AT)
    score, fetched_at, reason = r.score_for_order(MINT, AT)
    assert score is not None and fetched_at == AT and reason is None
    assert r.theses_for_evidence(MINT, AT)['limited'] is True
    assert r.read(MINT, ACTOR, EPOCH, AT)['reason'] == 'rug_evidence_unavailable'
    add_seal(store)
    assert r.read(MINT, ACTOR, EPOCH, AT)['theses'][0]['pnl_pct'] == 10 and len(calls) == 2


def test_readers_sharing_a_credential_share_the_http_budget(tmp_path):
    store = tmp_path / 'seals.db'
    env = secret(tmp_path)
    calls = []
    now = [AT]

    def request(url, headers, body=None):
        calls.append(url)
        if url == F.SESSIONS:
            return 200, dict(token='test-access')
        return 200, {'responseObject': {'items': []}}

    first, second = [F.Reader(env, store, request=request, clock=lambda: now[0], timer=lambda: now[0])
                     for _ in range(2)]
    assert first.score_for_order(MINT, AT) == (0, AT, None)
    assert second.score_for_order(OTHER, AT) == (None, None, 'rate_limited')
    assert len(calls) == 2
    now[0] += 10
    assert second.score_for_order(OTHER, now[0]) == (0, AT+10, None)
    assert len(calls) == 4


def test_evidence_cache_never_spends_budget_and_required_read_bypasses_cache(tmp_path, monkeypatch):
    clock = [AT]
    calls = []

    def request(url, *_):
        calls.append(url)
        return 200, {'responseObject': {'items': []}}

    monkeypatch.setattr(F, 'read_secret', lambda _: ('test', 'test-refresh'))
    r = F.Reader(tmp_path / 'private', tmp_path / 'seals.db', request=request,
                 clock=lambda: clock[0], timer=lambda: clock[0])
    r.access_token, r.expires_at = 'test-access', AT + 600
    assert r.theses_for_evidence(MINT, AT, fresh=True)['read_state'] == 'fresh'
    clock[0] += 5
    with monkeypatch.context() as m:
        def no_budget(*_):
            raise AssertionError('cache-only evidence must never open the provider budget')

        m.setattr(F, 'open_budget', no_budget)
        cached = r.theses_for_evidence(MINT, clock[0], fresh=False)
        assert cached['read_state'] == 'cached' and cached['fetched_at'] == AT
        assert r.theses_for_evidence(OTHER, clock[0], fresh=False)['read_state'] == 'rate_limited'
        assert r.theses_for_evidence(MINT, clock[0], network='base', fresh=False)['reason'] == 'invalid_network_mint'
    capped = r.theses_for_evidence(MINT, clock[0], fresh=True)
    assert capped['read_state'] == 'rate_limited' and capped['retry_after_s'] == 5
    assert len(calls) == 1
    clock[0] += 5
    assert r.theses_for_evidence(MINT, clock[0], fresh=True)['fetched_at'] == AT + 10
    assert len(calls) == 2
    assert 'read_state' not in r.theses_for_order(MINT, clock[0])
    with ThreadPoolExecutor(max_workers=1) as worker, r.lock:
        blocked = worker.submit(r.theses_for_evidence, MINT, clock[0], fresh=False)
        assert blocked.result(timeout=1)['read_state'] == 'rate_limited'
    clock[0] += 60
    assert r.theses_for_evidence(MINT, clock[0], fresh=False)['read_state'] == 'rate_limited'
    assert len(calls) == 2


def test_evidence_rate_limit_labels_provider_backoff_without_exposing_cached_board(tmp_path, monkeypatch):
    clock = [AT]
    calls = []

    def request(url, *_):
        calls.append(url)
        return 429, None

    monkeypatch.setattr(F, 'read_secret', lambda _: ('test', 'test-refresh'))
    r = F.Reader(tmp_path / 'private', tmp_path / 'seals.db', request=request,
                 clock=lambda: clock[0], timer=lambda: clock[0])
    r.access_token, r.expires_at = 'test-access', AT + 600
    limited = r.theses_for_evidence(MINT, AT, fresh=True)
    assert limited['read_state'] == 'rate_limited' and limited['retry_after_s'] == 60
    clock[0] += 10
    limited = r.theses_for_evidence(OTHER, clock[0], fresh=True)
    assert limited['read_state'] == 'rate_limited' and limited['retry_after_s'] == 50
    assert len(calls) == 1


def test_omo_thesis_registration_checks_current_role(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sniper_office.desk import paper

    cfg = dict(plugins=['sniper_office.desk.fomo_reader'], role='omo',
               desk_db=str(tmp_path / 'desk.db'), fomo_env=str(tmp_path / 'fomo.env'))
    tools = SimpleNamespace(actor=ACTOR, epoch=EPOCH, clock=lambda: AT)
    monkeypatch.setattr(paper, 'role_of', lambda _: 'scout')
    monkeypatch.setattr(F.Reader, 'read', lambda self, mint, actor, epoch, now, **kw: dict(state='known', mint=mint))
    read = load(cfg).tools['fomo_theses'].handler
    assert read(tools, MINT)['state'] == 'refused'
    monkeypatch.setattr(paper, 'role_of', lambda _: 'omo')
    assert read(tools, MINT) == dict(state='known', mint=MINT)


def test_evm_networks_keep_caches_and_provider_claims_separate(tmp_path):
    mint = '0x' + 'aB' * 20
    env = secret(tmp_path)
    store = tmp_path / 'seals.db'
    seals.persist(store, dict(request_id='bsc', kind='order', mint=mint, network_id='bsc',
                              actor_id=ACTOR, epoch_id=EPOCH, pool='pool', at=AT),
                  [{'id':'rug_rails', 'pass':True}], {})
    now = [AT]
    calls = []

    def request(url, headers, body=None):
        calls.append(url)
        if url == F.SESSIONS:
            return 200, dict(token='test-access')
        assert headers['x-supported-chains'] in ('56', '8453')
        return 200, {'responseObject': {'items': [
            {'tokenAddress': mint.lower(), 'networkId': 56},
        ]}}

    r = F.Reader(env, store, request=request, clock=lambda: now[0], timer=lambda: now[0])
    assert r.score_for_order(mint, AT, network='unsupported') == (None, None, 'unsupported_network')
    assert r.read(mint, ACTOR, EPOCH, AT, network='base')['reason'] == 'rug_pass_required'
    assert not calls
    data = r.read(mint.lower(), ACTOR, EPOCH, AT, network='bnb')
    assert data['network'] == 'bsc' and data['network_id'] == 56 and 'networkId=56' in calls[-1]
    assert r.score_for_order(mint, AT, network='base')[2] == 'rate_limited'
    now[0] += 10
    assert r.score_for_order(mint, now[0], network='base')[2] == 'mint_unverified'
    assert 'networkId=8453' in calls[-1]
