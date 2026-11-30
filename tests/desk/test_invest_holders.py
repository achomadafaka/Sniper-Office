from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from sniper_office.desk import chain_data as C, cluster_watch as CW, invest_holders as H, invest_runs as R, rugcheck as RC
from sniper_office.seat_tools import result
from sniper_office.services import invest_run_audit as A


MINT = 'So11111111111111111111111111111111111111112'
ACCOUNTS = ('1' * 32, '5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9',
            '6LY1JzAFVZsP2a2xKrtU6znQMQ5h4i7tocWdgrkZzkzF', 'ASTyfSima4LLAdDgoFGkgqoKowG1LZFDr9fAQrg7iaJZ')
WALLET = 'AgmLJBMDCqWynYnQiPCuj9ewsNNsBJXyzoUhD9LJzN51'
EXCHANGE = ACCOUNTS[1]


def parsed(kind, **fields):
    return dict(owner=CW.TOKEN, data=dict(parsed=dict(type=kind, info=fields)))


def responses(method, params, *, mint=MINT):
    if method == 'getTokenLargestAccounts':
        return dict(context={'slot': 10}, value=[dict(address=addr, amount=str(n), decimals=6)
                   for addr, n in zip(ACCOUNTS, (600, 200, 100, 40))])
    if params[0] == [*ACCOUNTS, MINT]:
        assert method == 'getMultipleAccounts'
        return dict(context={'slot': 11}, value=[parsed('account', owner=owner, mint=mint,
                    tokenAmount=dict(amount=str(n), decimals=6)) for owner, n in
                    [(EXCHANGE, 600), (RC.INCINERATOR, 200), (WALLET, 100), (WALLET, 40)]]
                    + [parsed('mint', supply='1000', decimals=6)])
    assert method == 'getMultipleAccounts' and params[0] == [WALLET]
    return dict(value=[dict(owner=RC.SYSTEM_PROGRAM)])


def timed_clients(tmp_path, primary_status, *, bad_mint=False, edit=None):
    clock = SimpleNamespace(now=100., calls=[])

    def sleep(seconds):
        clock.now += seconds

    def rpc(origin, method, params):
        clock.calls.append((origin, method, clock.now))
        if origin == 'primary' and primary_status != 200:
            return primary_status, None
        result = responses(method, params, mint=WALLET if bad_mint else MINT)
        return 200, (edit(method, params, result) if edit else dict(result=result))

    def client(name):
        return C.ChainData(tmp_path/(name+'.db'), lambda: name, rpc=rpc,
                           clock=lambda: clock.now, monotonic=lambda: clock.now, sleep=sleep)

    return clock, client('primary'), client('public')


def test_fallback_respects_same_paced_public_cache_and_reports_owner_concentration(tmp_path):
    clock, primary, public = timed_clients(tmp_path, 503)
    # A preceding shared public lookup occupied the current slot.
    prior = MINT.replace('So', 'To')
    public.call('getTokenLargestAccounts', [prior, dict(commitment='finalized')])
    doc = H.read(primary, lambda: public, MINT, deadline=clock.now+11)
    assert clock.calls == [('public', 'getTokenLargestAccounts', 100.), ('primary', 'getTokenLargestAccounts', 100.),
                           ('public', 'getTokenLargestAccounts', 102.), ('public', 'getMultipleAccounts', 104.)]
    assert doc['provider'] == 'solana_public_rpc' and doc['state'] == 'partial'
    assert doc['concentration']['top1_pct'] == doc['concentration']['top10_pct'] == doc['concentration']['top20_pct'] == 14
    assert doc['concentration']['supply_atomic'] == '1000'
    assert doc['concentration']['excluded_accounts'] == {'exchange': 1, 'burn': 1, 'pool': 0}


def test_only_unresolved_off_curve_owners_need_a_third_rpc_batch(tmp_path):
    clock, _, public = timed_clients(tmp_path, 200)
    pda = 'AgmLJBMDCqWynYnQiPCuj9ewsNNsBJXyzoUhD9LJzN52'
    assert RC.on_curve(WALLET) is True and RC.on_curve(pda) is False
    raw = public.rpc
    program = sorted(RC.POOL_PROGRAMS)[0]

    def rpc(origin, method, params):
        if method == 'getMultipleAccounts' and params[0] != [*ACCOUNTS, MINT]:
            clock.calls.append((origin, method, clock.now))
            return 200, dict(result=dict(value=[dict(owner=program if address == pda else RC.SYSTEM_PROGRAM)
                                                for address in params[0]]))
        status, doc = raw(origin, method, params)
        if method == 'getMultipleAccounts':
            doc['result']['value'][2]['data']['parsed']['info']['owner'] = pda
        return status, doc

    public.rpc = rpc
    measured = H.read(None, lambda: public, MINT, deadline=clock.now+10)
    assert measured['owners'] == 'known'
    assert measured['concentration']['top1_pct'] == 4
    assert measured['concentration']['excluded_accounts'] == {'exchange': 1, 'burn': 1, 'pool': 1}
    with sqlite3.connect(public.path) as db:
        cached = [json.loads(value) for value, in db.execute('SELECT doc FROM cache')]
    assert {'value': [dict(owner=program)]} in cached


@pytest.mark.parametrize('status,body,reason', [(429, None, 'provider_rate_limited'),
                                              (402, {'quota': True}, 'provider_quota_exhausted'),
                                              (403, {'error': {'code': -32429}}, 'provider_quota_exhausted')])
def test_holder_read_never_attempts_fallback_around_provider_stop(tmp_path, status, body, reason):
    clock, primary, public = timed_clients(tmp_path, status)
    primary.rpc = lambda *a: (status, body)
    doc = H.read(primary, lambda: pytest.fail('fallback bypassed provider stop'), MINT, deadline=clock.now+9)
    assert doc['state'] == 'unknown' and doc['reason'] == reason


def test_cross_mint_account_never_produces_concentration(tmp_path):
    clock, primary, public = timed_clients(tmp_path, 200, bad_mint=True)
    doc = H.read(primary, lambda: pytest.fail('unexpected fallback'), MINT, deadline=clock.now+9)
    assert doc['state'] == 'partial' and doc['concentration'] is None
    assert doc['coverage_reason'] == 'holder_owner_snapshot_unverified'


@pytest.mark.parametrize('status', [400, 404, 200])
def test_other_client_errors_and_malformed_200_do_not_enable_fallback(tmp_path, status):
    clock, primary, public = timed_clients(tmp_path, status, edit=lambda *a: None)
    fail = lambda: pytest.fail('bad request or auth refusal used fallback')
    doc = H.read(primary, fail, MINT, deadline=clock.now+9)
    assert doc['reason'] == 'provider_error'
    assert len(clock.calls) == 1


@pytest.mark.parametrize('status', [401, 402, 403])
def test_auth_refusal_allows_one_public_fallback_and_records_6_hour_pause(tmp_path, status):
    clock, primary, public = timed_clients(tmp_path, status)
    opened = []

    def fallback():
        opened.append(True)
        return public

    doc = H.read(primary, fallback, MINT, deadline=clock.now+12)
    assert opened == [True]
    assert doc['provider'] == 'solana_public_rpc' and doc['fallback_from'] == 'provider_auth_refused'
    assert doc['primary_auth_pause_until'] == 21700.
    assert doc['concentration']['top1_pct'] == 14
    assert len([row for row in clock.calls if row[0] == 'primary']) == 1
    with sqlite3.connect(primary.path) as db:
        assert db.execute('SELECT stop_until FROM investor_holder_auth_gate').fetchall() == [(21700.,)]
        assert db.execute('SELECT outcome,stop_until FROM calls').fetchall() == [('provider_auth_refused', 21700.)]
        assert db.execute('SELECT stop_until,stop_reason FROM gate').fetchall() == [(0., None)]
    summary, _ = A._outcome('chain_token_holders', result(json.dumps(doc)))
    assert summary['fallback_from'] == 'provider_auth_refused'
    run = R._run('a'*32, 100., 'timer')
    R._result(run, 'chain_token_holders', summary['outcome'], summary['reason'], summary)
    assert run['holder_primary_auth_pause_until'] == 21700.


@pytest.mark.parametrize('body', [b'quota exhausted', b'usage limit reached', b'rate limit reached', b'{"quota":true}',
                                 b'{"error":{"code":-32429}}'])
def test_real_transport_treats_auth_status_with_quota_evidence_as_a_stop(tmp_path, monkeypatch, body):
    def refused(req, **_):
        raise HTTPError(req.full_url, 401, 'Unauthorized', {}, BytesIO(body))

    monkeypatch.setattr(C._OPENER, 'open', refused)
    primary = C.ChainData(tmp_path/'chain.db', lambda: 'https://rpc.example.invalid')
    doc = H.read(primary, lambda: pytest.fail('quota reply reached public RPC'), MINT, deadline=primary.monotonic()+10)
    assert doc['reason'] == 'provider_quota_exhausted'
    with sqlite3.connect(primary.path) as db:
        assert db.execute("SELECT stop_reason FROM gate WHERE id=1").fetchone() == ('provider_quota_exhausted',)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='investor_holder_auth_gate'").fetchall()


def test_real_transport_ordinary_429_keeps_the_shared_rate_backoff(tmp_path, monkeypatch):
    def refused(req, **_):
        raise HTTPError(req.full_url, 429, 'Too Many Requests', {}, BytesIO(b'rate limit reached'))

    monkeypatch.setattr(C._OPENER, 'open', refused)
    primary = C.ChainData(tmp_path/'chain.db', lambda: 'https://rpc.example.invalid', clock=lambda: 100.)
    doc = H.read(primary, lambda: pytest.fail('429 reached public RPC'), MINT, deadline=primary.monotonic()+10)
    assert doc['reason'] == 'provider_rate_limited'
    with sqlite3.connect(primary.path) as db:
        assert db.execute('SELECT stop_until,stop_reason FROM gate').fetchone() == (1000., 'provider_backoff')


def test_auth_on_owner_read_still_pauses_the_primary_and_falls_back(tmp_path):
    clock, primary, public = timed_clients(tmp_path, 200)
    upstream = primary.rpc

    def fail_on_owners(origin, method, params):
        if method == 'getMultipleAccounts':
            return 403, None
        return upstream(origin, method, params)

    primary.rpc = fail_on_owners
    doc = H.read(primary, lambda: public, MINT, deadline=clock.now+12)
    assert doc['provider'] == 'solana_public_rpc' and doc['fallback_from'] == 'provider_auth_refused'
    assert doc['primary_auth_pause_until'] == 21702.
    assert doc['owners'] == 'known'


def test_pause_survives_new_clients_skips_credentials_and_ends_at_six_hours(tmp_path):
    clock, primary, public = timed_clients(tmp_path, 401)
    H.read(primary, lambda: None, MINT, deadline=clock.now+12)
    _, reopened, _ = timed_clients(tmp_path, 401)
    reopened.clock = reopened.monotonic = lambda: clock.now
    reopened.url_of = lambda: pytest.fail('paused primary read credentials')
    reopened.rpc = lambda *a: pytest.fail('paused primary made a request')
    clock.now = 21699.9
    assert H.read(reopened, lambda: None, MINT, deadline=clock.now+12)['primary_auth_pause_until'] == 21700.
    with sqlite3.connect(primary.path) as db:
        assert db.execute('SELECT count(*) FROM calls').fetchone() == (1,)
    clock.now = 21700.
    H.read(primary, lambda: None, MINT, deadline=clock.now+12)
    assert len(clock.calls) == 2


def test_pause_recorded_between_preflight_and_admission_prevents_primary_request(tmp_path):
    clock, primary, _ = timed_clients(tmp_path, 401)

    def resolve():
        with sqlite3.connect(primary.path) as db:
            db.execute('CREATE TABLE investor_holder_auth_gate(id INTEGER PRIMARY KEY, stop_until REAL NOT NULL)')
            db.execute('INSERT INTO investor_holder_auth_gate VALUES(1,21700.)')
        return 'primary'

    primary.url_of = resolve
    doc = H.read(primary, lambda: None, MINT, deadline=clock.now+12)
    assert doc['reason'] == 'provider_auth_refused' and doc['primary_auth_pause_until'] == 21700.
    assert not clock.calls
    with sqlite3.connect(primary.path) as db:
        assert db.execute('SELECT count(*) FROM calls').fetchone() == (0,)


def test_shared_quota_stop_takes_precedence_and_holder_pause_does_not_stop_other_reads(tmp_path):
    clock, primary, public = timed_clients(tmp_path, 401)
    H.read(primary, lambda: None, MINT, deadline=clock.now+12)
    clock.now += 2
    with pytest.raises(C._Refused, match='provider_unavailable'):
        primary.call('getTokenLargestAccounts', [MINT, dict(commitment='finalized')])
    assert len(clock.calls) == 2
    with sqlite3.connect(primary.path) as db:
        db.execute("UPDATE gate SET stop_until=300,stop_reason='quota_suspected'")
    doc = H.read(primary, lambda: pytest.fail('shared quota stop reached public RPC'), MINT, deadline=clock.now+12)
    assert doc['reason'] == 'quota_suspected' and 'fallback_from' not in doc
    assert len(clock.calls) == 2


def test_public_rpc_keeps_its_own_pause_after_auth_fallback(tmp_path):
    clock, primary, public = timed_clients(tmp_path, 401)
    with public._conn() as db:
        db.execute("INSERT INTO gate VALUES(1,100,300,'provider_backoff')")
    doc = H.read(primary, lambda: public, MINT, deadline=clock.now+12)
    assert doc['fallback_from'] == 'provider_auth_refused' and doc['reason'] == 'provider_backoff'
    assert clock.calls == [('primary', 'getTokenLargestAccounts', 100.)]
    with sqlite3.connect(public.path) as db:
        assert db.execute('SELECT stop_until,stop_reason FROM gate').fetchall() == [(300., 'provider_backoff')]
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='investor_holder_auth_gate'").fetchall()


@pytest.mark.parametrize('fault', ['stale_slot', 'oversupply', 'zero_supply'])
def test_invalid_mint_amount_or_snapshot_has_no_concentration(tmp_path, fault):
    def edit(method, params, result):
        if method == 'getMultipleAccounts' and params[0] == [*ACCOUNTS, MINT]:
            if fault == 'stale_slot':
                result['context']['slot'] = 9
            elif fault == 'oversupply':
                result['value'][-1]['data']['parsed']['info']['supply'] = '939'
            else:
                result['value'][-1]['data']['parsed']['info']['supply'] = '0'
        return dict(result=result)

    clock, primary, _ = timed_clients(tmp_path, 200, edit=edit)
    doc = H.read(primary, lambda: pytest.fail('bad snapshot used fallback'), MINT, deadline=clock.now+9)
    assert doc['concentration'] is None and doc['coverage_reason'] == 'holder_owner_snapshot_unverified'


def test_outage_past_deadline_does_not_construct_public_client(tmp_path):
    clock, primary, _ = timed_clients(tmp_path, 503)

    def rpc(*args):
        clock.now = 120
        return 503, None

    primary.rpc = rpc
    data = H.read(primary, lambda: pytest.fail('fallback ran past deadline'), MINT, deadline=109)
    assert data['reason'] == 'provider_unavailable' and data['provider'] == 'helius_research_rpc'


def test_total_count_uses_only_fresh_exact_mint_and_program(tmp_path):
    with sqlite3.connect(tmp_path/'holder_counts.db') as conn:
        conn.executescript(CW.HOLDER_SCHEMA)
        conn.execute('INSERT INTO holder_counts VALUES(?,?,?,?,?,?)',
                     (MINT, CW.TOKEN, 100, 17, 'solana', None))
    cluster = tmp_path/'cluster.db'
    assert H.cached_count(cluster, MINT, CW.TOKEN, 110) == dict(count=17, at=100, source='solana')
    assert H.cached_count(cluster, MINT, CW.TOKEN, 99) is None
    assert H.cached_count(cluster, MINT, CW.TOKEN, 100 + CW.HOLDER_TTL) is None
    assert H.cached_count(cluster, WALLET, CW.TOKEN, 110) is None
    assert H.cached_count(cluster, MINT, CW.TOKEN_2022, 110) is None
