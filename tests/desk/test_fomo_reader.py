
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO
import json
from urllib.parse import parse_qsl, urlsplit
from urllib.response import addinfourl
import urllib.request

import pytest

from sniper_office.desk import fomo_reader as F, seals
from sniper_office.plugins import load

MINT = 'So11111111111111111111111111111111111111112'
OTHER = '11111111111111111111111111111111'
ACTOR = 'actor'
EPOCH = 'epoch'
AT = 1000
USER = '00000000-0000-4000-8000-000000000001'
OTHER_USER = '00000000-0000-4000-8000-000000000002'
API = 'https://prod-api.fomo.family'


def add_seal(path, mint=MINT, passed=True, at=AT):
    seals.persist(path, dict(request_id=f'{mint}-{at}', kind='order', mint=mint, network_id='solana',
                             actor_id=ACTOR, epoch_id=EPOCH, pool='pool', at=at),
                  [{'id':'rug_rails', 'pass':passed}], {})


def secret(tmp_path, mode=0o600):
    path = tmp_path / 'fomo.env'
    path.write_text(F.ENV_KEY + '=test-refresh\n# keep\n')
    path.chmod(mode)
    return path


@pytest.mark.parametrize('suffix, body', [
    ('/v2/users/userHandle/alice', {}), ('/v2/users/current/followingIds', {'userId': USER}),
    ('/v2/users/pin', None), ('/v2/transfers/with/'+USER, None), ('/swaps/v2', None),
    ('/v2/users/'+USER+'/balances/extra', None), ('/v2/users/userHandle/%2fbar', None),
    ('/feed/tradingActivity?limit=10&limit=1', None), ('/feed/tradingActivity?limit=20&cursor=other', None),
    ('/feed/tradingActivity?limit=5000', None), ('/feed/token/thesis?tokenAddress=x&write=true', None),
    ('/feed/tradingActivity?limit=10#extra', None),
    ('/v2/users?userIds='+USER+'&userIds='+OTHER_USER, None), ('/v2/users?userIds='+USER, {}),
    ('/v2/users/userHandle/alice#extra', None), ('/v2/users/userHandle/ali\tce', None),
    ('/v2/users/userHandle/ali\nce', None), ('/v2/users/userHandle/ali\rce', None),
    ('/v2/users/current/followingIds?x=1', None), ('/v2/users/'+USER+'/spotlight?', None),
    ('/v2/users/'+USER+'/balances?limit=1', None), ('/v2/users/userHandle/alice?', None),
])
def test_authenticated_fetch_refuses_unlisted_paths_methods_and_queries(monkeypatch, suffix, body):
    monkeypatch.setattr(F, 'build_opener', lambda *a: pytest.fail('unlisted request reached transport'))
    assert F.fetch(API+suffix, {}, body) == (None, None)
    assert F.fetch(F.SESSIONS, {}, {'refresh_token': 'test-refresh', 'extra': True}) == (None, None)
    assert F.fetch(API+'.invalid/feed/tradingActivity?limit=10', {}) == (None, None)


def test_fetch_bounds_body_and_only_uses_get_for_feed(monkeypatch):
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *exc): pass
        def read(self, limit):
            assert limit == 262145
            return b' '*limit

    class Opener:
        def open(self, request, *, timeout):
            assert timeout == 9 and request.get_method() == 'GET'
            assert request.full_url == API+'/feed/tradingActivity?limit=10'
            assert request.data is None
            return Response()

    monkeypatch.setattr(F, 'build_opener', lambda *a: Opener())
    assert F.fetch(API+'/feed/tradingActivity?limit=10', {}) == (200, None)


def test_url_size_cap_refuses_before_parsing(monkeypatch):
    monkeypatch.setattr(F, 'urlsplit', lambda *_: pytest.fail('oversized input reached the parser'))
    assert F.fetch(API+'/v2/users/userHandle/'+'a'*800, {}) == (None, None)


def test_fetch_never_uses_environment_proxy_or_follows_redirect(monkeypatch):
    seen = []
    opener = urllib.request.build_opener

    class Transport(urllib.request.HTTPSHandler):
        def https_open(self, request):
            seen.append((request.host, request.get_full_url()))
            headers = Message()
            status = 302 if len(seen) == 1 else 200
            if status == 302:
                headers['Location'] = 'https://elsewhere.example/redirect'
            reply = addinfourl(BytesIO(b'{}'), headers, request.get_full_url(), status)
            reply.msg = 'fixture'
            return reply

    monkeypatch.setattr(urllib.request, 'getproxies', lambda: {'https': 'http://relay.invalid:8080'})
    monkeypatch.setattr(urllib.request, 'proxy_bypass', lambda _: False)
    monkeypatch.setattr(F, 'build_opener', lambda *handlers: opener(*handlers, Transport()))
    url = API+'/feed/tradingActivity?limit=10'
    assert F.fetch(url, {'authorization': 'Bearer synthetic-secret'}) == (302, None)
    assert seen == [('prod-api.fomo.family', url)]


@pytest.mark.parametrize('value, expected', [
    ('1970-01-01T00:16:30Z', 990), ('1970-01-01T00:16:30+00:00', 990),
    ('1970-01-01T01:16:30.125+01:00', 990.125),
    ('1970-01-01T00:16:30', None), ('1970-01-01T00:16:41Z', None),
    ('1970-01-01T00:00:00Z', None), ('1970-01-01T00:16:30+00:65', None),
    ('1970-01-01 00:16:30Z', None), ('1970-02-30T00:16:30Z', None),
    ('1970-01-01T00:16:30.'+'1'*44+'Z', None),
    ('garbage', None), ('990', None), (990, 990),
])
def test_fomo_timestamp_needs_bounded_timezone_qualified_provider_time(value, expected):
    assert F._stamp(AT, value) == expected


def fomo_fixture(tmp_path, routes):
    env = secret(tmp_path)
    now = [AT]
    calls = []

    def request(url, headers, body=None):
        if url == F.SESSIONS:
            return 200, dict(token='test-access', refresh_token='next-refresh')
        path = urlsplit(url).path
        calls.append((path, now[0]))
        assert body is None and headers['authorization'] == 'Bearer test-access'
        if path == '/feed/profileActivity':
            assert parse_qsl(urlsplit(url).query) == [
                ('userId', USER), ('limit', '50'), ('paginationVersion', '2'),
                ('feedTypes', 'swap_buy'), ('feedTypes', 'perp_trade'), ('feedTypes', 'swap_sell'),
                ('feedTypes', 'thesis'), ('feedTypes', 'perp_thesis')]
        status, payload = routes[path]
        return status, dict(success=True, responseObject=payload) if payload is not None else None

    def sleep(seconds):
        now[0] += seconds

    return F.Reader(env, None, request=request, clock=lambda: now[0], timer=lambda: now[0], sleep=sleep), now, calls


def test_only_reader_owned_local_slot_waits_within_deadline(tmp_path):
    reader, now, calls = fomo_fixture(tmp_path, {F.ACTIVITY: (200, {'items': []})})
    assert reader.activity_for_investor(10, AT)['state'] == 'known'
    assert reader.activity_for_investor(10, AT, pace_deadline=AT+9)['reason'] == 'rate_limited'
    assert now[0] == AT and len(calls) == 1
    assert reader.activity_for_investor(10, AT, pace_deadline=AT+11)['state'] == 'known'
    assert [at for _, at in calls] == [AT, AT+10]


def test_provider_backoff_never_waits_even_in_its_last_five_seconds(tmp_path):
    reader, now, calls = fomo_fixture(tmp_path, {F.ACTIVITY: (429, None)})
    assert reader.activity_for_investor(10, AT, pace_deadline=AT+120)['reason'] == 'rate_limited'
    now[0] = AT+55
    assert reader.activity_for_investor(10, now[0], pace_deadline=AT+70)['reason'] == 'rate_limited'
    assert now[0] == AT+55 and len(calls) == 1


def test_cross_reader_deadline_is_not_proof_of_local_pace(tmp_path):
    reader, now, calls = fomo_fixture(tmp_path, {F.ACTIVITY: (200, {'items': []})})
    assert reader.activity_for_investor(10, AT)['state'] == 'known'
    other = F.Reader(reader.secret_path, None, request=reader.request, clock=reader.clock,
                     timer=reader.timer, sleep=reader.sleep)
    assert other.activity_for_investor(10, AT, pace_deadline=AT+15)['reason'] == 'rate_limited'
    assert now[0] == AT and len(calls) == 1


def test_investor_profile_is_paced_and_rejects_cross_user_rows(tmp_path):
    profile = '/v2/users/userHandle/alice'
    balance = '/v2/users/'+USER+'/balances'
    spotlight = '/v2/users/'+USER+'/spotlight'
    activity = '/feed/profileActivity'
    raw = dict(type='swap_buy', id='activity1', userId=USER, userHandle='alice', createdAt=980,
               tokenAddress=MINT, networkId=F.NETWORKS['solana'], ticker='SOL', usdAmount=20)
    routes = {profile: (200, dict(id=USER, userHandle='alice', displayName='contains test-access and next-refresh',
                                 createdAt=900, followers=12, numTrades=4)),
              balance: (200, dict(balances=[dict(
                  balance=dict(tokenAddress=MINT, shiftedBalance='2'), userToken=dict(currentCostBasisUsd=15),
                  tokenFilterResult=dict(priceUSD=10, token=dict(address=MINT, networkId=F.NETWORKS['solana'], symbol='SOL')))])),
              spotlight: (200, dict(bestTrades=[dict(userId=USER, userHandle='alice', trade=dict(
                  tokenAddress=MINT, networkId=F.NETWORKS['solana'], closedAt=970, realizedPnlUsd=5))], bestComments=[])),
              activity: (200, dict(items=[raw, dict(raw, id='wrong', userId=OTHER_USER),
                                          dict(raw, id='undated', createdAt='2026-11-29')]))}
    reader, _, calls = fomo_fixture(tmp_path, routes)
    doc = reader.profile_for_investor('@Alice', AT)
    assert calls == [(profile, AT), (balance, AT+10), (spotlight, AT+20), (activity, AT+30)]
    assert doc['state'] == 'known' and doc['profile']['user_id'] == USER and doc['profile']['joined_at'] == 900
    assert doc['holdings'][0]['value_usd'] == 20 and doc['holdings'][0]['unrealized_pnl_usd'] == 5
    assert doc['top_trades'][0]['observed_at'] == 970
    assert [(item['id'], item['observed_at']) for item in doc['activity']] == [('activity1', 980), ('undated', None)]
    assert all(token not in json.dumps(doc) for token in ('test-access', 'test-refresh', 'next-refresh'))


def test_429_in_profile_aborts_batch_and_stops_the_shared_read_budget(tmp_path):
    profile = '/v2/users/userHandle/alice'
    balance = '/v2/users/'+USER+'/balances'
    reader, now, calls = fomo_fixture(tmp_path, {
        profile: (200, dict(id=USER, userHandle='alice')), balance: (429, None)})
    assert reader.profile_for_investor('alice', AT)['reason'] == 'rate_limited'
    assert calls == [(profile, AT), (balance, AT+10)]
    now[0] += 59
    assert reader.activity_for_investor(10, now[0])['reason'] == 'rate_limited'
    other = F.Reader(reader.secret_path, None, clock=lambda: now[0], timer=lambda: now[0],
                     request=lambda *_a, **_kw: pytest.fail('shared 429 stop was bypassed'))
    assert other.theses_for_evidence(MINT, now[0])['reason'] == 'rate_limited'
    assert len(calls) == 2


@pytest.mark.parametrize('status', [401, 403, 430, 431])
def test_fomo_auth_refusals_stop_profile_without_followup_requests(tmp_path, status):
    profile, balances = '/v2/users/userHandle/alice', '/v2/users/'+USER+'/balances'
    reader, _, calls = fomo_fixture(tmp_path, {
        profile: (200, dict(id=USER, userHandle='alice')), balances: (status, None),
        '/v2/users/'+USER+'/spotlight': (200, dict(bestTrades=[], bestComments=[])),
        '/feed/profileActivity': (200, dict(items=[])),
    })
    assert reader.profile_for_investor('alice', AT)['reason'] == 'session_unavailable'
    assert calls == [(profile, AT), (balances, AT+10)]
    assert (reader.access_token is None) == (status == 401)


def balance_row():
    return dict(balance=dict(tokenAddress=MINT, shiftedBalance='2'),
                tokenFilterResult=dict(priceUSD=10, token=dict(address=MINT, networkId=F.NETWORKS['solana'])),
                activeTrade={}, userToken={})


@pytest.mark.parametrize('location', [None, 'balance', 'activeTrade', 'userToken'])
def test_a_holding_cannot_belong_to_another_user(location):
    row = balance_row()
    assert F._holding(row, USER, AT, ())['value_usd'] == 20
    target = row if location is None else row[location]
    target['userId'] = OTHER_USER
    assert F._holding(row, USER, AT, ()) is None


def test_a_spotlight_trade_cannot_belong_to_another_user():
    row = dict(userId=USER, userHandle='alice', trade=dict(tokenAddress=MINT, networkId=F.NETWORKS['solana'],
                                                         closedAt=970, realizedPnlUsd=5))
    assert F._spotlight(row, USER, 'alice', AT, ())['observed_at'] == 970
    assert F._spotlight(dict(row, userId=OTHER_USER), USER, 'alice', AT, ()) is None
    assert F._spotlight(dict(row, trade=dict(row['trade'], userId=OTHER_USER)), USER, 'alice', AT, ()) is None


def test_a_profile_feed_row_needs_the_matching_handle_even_with_the_right_id():
    row = dict(type='swap_sell', id='activity1', userId=USER, userHandle='alice',
               tokenAddress=MINT, networkId=F.NETWORKS['solana'], createdAt=970)
    assert F._feed_row(row, AT, (), user_id=USER, handle='alice')['id'] == 'activity1'
    assert F._feed_row(dict(row, userHandle='bob'), AT, (), user_id=USER, handle='alice') is None


def test_a_mismatched_profile_handle_stops_before_reading_that_users_data(tmp_path):
    profile = '/v2/users/userHandle/alice'
    reader, _, calls = fomo_fixture(tmp_path, {profile: (200, dict(id=USER, userHandle='bob'))})
    assert reader.profile_for_investor('alice', AT)['reason'] == 'fomo_profile_unverified'
    assert calls == [(profile, AT)]


def test_a_mismatched_balance_envelope_never_contributes_holdings(tmp_path):
    reader, _, _ = fomo_fixture(tmp_path, {
        '/v2/users/userHandle/alice': (200, dict(id=USER, userHandle='alice')),
        '/v2/users/'+USER+'/balances': (200, dict(userId=OTHER_USER, balances=[balance_row()])),
        '/v2/users/'+USER+'/spotlight': (200, dict(bestTrades=[], bestComments=[])),
        '/feed/profileActivity': (200, dict(items=[])),
    })
    doc = reader.profile_for_investor('alice', AT)
    assert doc['state'] == 'partial' and doc['holdings'] is None


def test_provider_zero_balances_can_prove_empty_current_holdings(tmp_path):
    reader, _, _ = fomo_fixture(tmp_path, {
        '/v2/users/userHandle/alice': (200, dict(id=USER, userHandle='alice')),
        '/v2/users/'+USER+'/balances': (200, dict(balances=[dict(
            balance=dict(tokenAddress=MINT, shiftedBalance='0'),
            tokenFilterResult=dict(token=dict(address=MINT, networkId=F.NETWORKS['solana'])))])),
        '/v2/users/'+USER+'/spotlight': (200, dict(bestTrades=[], bestComments=[])),
        '/feed/profileActivity': (200, dict(items=[])),
    })
    doc = reader.profile_for_investor('alice', AT)
    assert doc['state'] == 'known' and doc['holdings'] == []


def test_following_resolves_at_most_five_single_ids_and_skips_known_ids(tmp_path):
    ids = [f'00000000-0000-4000-8000-{n:012d}' for n in range(1, 9)]
    reader, _, calls = fomo_fixture(tmp_path, {'/v2/users/current/followingIds': (200, dict(followingIds=ids)),
                                             '/v2/users': (200, dict(users=[dict(id=ids[3], userHandle='trader_d')]))})
    requested = []
    request = reader.request

    def get(url, headers, body=None):
        if urlsplit(url).path == '/v2/users':
            requested.append(urlsplit(url).query)
        return request(url, headers, body)

    reader.request = get
    doc = reader.following_for_investor(AT, known={ids[0], ids[1]})
    assert requested == [f'userIds={uid}' for uid in ids[2:7]]
    assert [row for row in doc['follows'] if row['handle']] == [dict(user_id=ids[3], handle='trader_d')]
    assert [started for _, started in calls] == [AT+n*10 for n in range(6)]
    assert doc['lookup_limited'] is True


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
