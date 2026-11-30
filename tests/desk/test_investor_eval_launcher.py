import json
import os
from pathlib import Path
import socket
import sqlite3

import pytest

from sniper_office import plugins
from sniper_office import seat_main as M
from sniper_office.desk import invest_replay as R


@pytest.fixture
def proxy_start(tmp_path, monkeypatch):
    real_class = M.P.Proxy
    monkeypatch.setattr(M.P.S, 'from_config', lambda _: None)
    monkeypatch.setattr(M.B, 'office_uid', lambda: 12)
    events = []

    def certificate(directory, actor):
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        (path / 'ca.pem').write_bytes(b'fixture public certificate')
        return object()

    class Proxy:
        def __init__(self, sock, **options):
            self.sock = Path(sock).name
            self.options = options

        def start(self):
            events.append((self.sock, self.options))

    monkeypatch.setattr(M.P, 'load_or_create_ca', certificate)
    monkeypatch.setattr(M.P, 'Proxy', Proxy)
    monkeypatch.setattr(M.MP, 'ModelProxy', Proxy)

    def start(cfg, host, *, real_tool=False, policy=None):
        seat = tmp_path / 'seat'
        seat.mkdir(exist_ok=True)
        source = tmp_path / 'policy.json'
        source.write_text(json.dumps(policy if policy is not None else dict(
            domains=['private.example'], read_only_host_exceptions=['docs.issuer.example'])))
        cfg.update(denylist=str(source), codex_auth='unopened-auth-path',
                   account_alias='codex-main', family='codex')
        if real_tool:
            monkeypatch.setattr(M.P, 'Proxy', real_class)
            monkeypatch.setattr(real_class, 'start', lambda self: None)
            monkeypatch.setattr(M.B, 'office_uid', os.getuid)
            return M.start_proxies(cfg, seat, host)[0]
        M.start_proxies(cfg, seat, host)
        return dict(events)

    return start


@pytest.mark.parametrize('role', ['omo_investor', 'head', 'perps_trader', 'researcher'])
def test_live_role_keeps_original_proxy_options(tmp_path, proxy_start, role):
    cfg = dict(role=role, actor='ag_fixture', ca_dir=str(tmp_path/'ca'), proxy_log_dir=str(tmp_path/'logs'),
               quota_db=str(tmp_path/'quota.db'), invest_admission_enforced=True)
    options = proxy_start(cfg, plugins.Host(cfg))
    assert set(options['tool-proxy.sock']) == {'peer_uid','deny','ca','log','search_broker','read_only_hosts','read_gates'}
    assert options['tool-proxy.sock']['read_gates'] == dict.fromkeys((
        'api.rugcheck.xyz', 'api.gopluslabs.io', 'open-api.openocean.finance', 'r.jina.ai'))
    assert options['tool-proxy.sock']['deny'] == {'private.example'}
    assert options['tool-proxy.sock']['read_only_hosts'] == frozenset({'docs.issuer.example'})
    model_keys = {'peer_uid','deny','ca','actor','account_alias','quota_db','auth_file','log'}
    if role == 'omo_investor':
        model_keys.add('provider_limit_db')
        assert options['model-proxy.sock']['provider_limit_db'] == cfg['quota_db']
    assert set(options['model-proxy.sock']) == model_keys
    assert options['model-proxy.sock']['account_alias'] == 'codex-main'
    assert options['model-proxy.sock']['auth_file'] == 'unopened-auth-path'


def test_read_only_policy_is_tool_only_and_preserves_live_funded_sources(tmp_path, proxy_start):
    cfg = dict(role='omo_investor', actor='ag_fixture', ca_dir=str(tmp_path/'ca'), proxy_log_dir=str(tmp_path/'logs'),
               quota_db=str(tmp_path/'quota.db'), invest_admission_enforced=True)
    host = plugins.Host(cfg)
    host.add_deny_hosts(lambda: {'funded.jup.ag', 'fomo.family'})
    policy = dict(domains=['jup.ag', 'trade.jup.ag', 'fomo.family'],
                  read_only_domains=['jup.ag', 'fomo.family', 'li.quest'])
    options = proxy_start(cfg, host, policy=policy)
    assert options['tool-proxy.sock']['read_only_domains'] == frozenset(policy['read_only_domains'])
    assert 'read_only_domains' not in options['model-proxy.sock']
    assert {'jup.ag', 'li.quest', 'funded.jup.ag', 'fomo.family'} <= options['model-proxy.sock']['deny']
    tool = proxy_start(cfg, host, policy=policy, real_tool=True)
    assert tool.decide('www.jup.ag') is None
    for name in ('trade.jup.ag', 'funded.jup.ag', 'fomo.family', 'api.fomo.family'):
        assert tool.decide(name) == 'denied_funded_lane'


def test_verified_eval_has_an_empty_tool_allowlist_and_keeps_model_proxy(tmp_path, proxy_start):
    case = Path(__file__).parents[1] / 'services/fixtures/invest_replay/unproven_new.json'
    cfg = R.prepare_run(case, 'trusted', tmp_path / 'runs')
    cfg['_invest_provider_quota_db'] = str(tmp_path / 'shared-quota.db')
    host = plugins.load(cfg)
    options = proxy_start(cfg, host)
    assert options['tool-proxy.sock']['allow'] == frozenset()
    assert 'allow' not in options['model-proxy.sock']
    assert options['model-proxy.sock']['auth_file'] == 'unopened-auth-path'
    assert options['model-proxy.sock']['provider_limit_db'] == cfg['_invest_provider_quota_db']


def test_unverified_eval_never_opens_a_proxy(tmp_path, proxy_start):
    cfg = dict(role='omo_investor', actor='ag_fixture', ca_dir=str(tmp_path/'ca'),
               proxy_log_dir=str(tmp_path/'logs'), quota_db=str(tmp_path/'quota.db'),
               invest_admission_enforced=True, invest_replay_case='unverified-path')
    with pytest.raises(ValueError, match='replay_config_unavailable'):
        proxy_start(cfg, plugins.Host(cfg))
    assert not (tmp_path/'ca'/'ca.pem').exists()


def test_real_eval_proxy_refuses_connect_before_resolution(tmp_path, proxy_start, monkeypatch):
    case = Path(__file__).parents[1] / 'services/fixtures/invest_replay/unproven_new.json'
    cfg = R.prepare_run(case, 'deny-all', tmp_path / 'runs')
    host = plugins.load(cfg)
    tool = proxy_start(cfg, host, real_tool=True)
    events = []
    monkeypatch.setattr(tool, '_record', lambda host, outcome, *args: events.append((host, outcome)))
    monkeypatch.setattr(M.P.netguard, 'resolve', lambda *args: pytest.fail('eval CONNECT reached DNS'))
    for hostname in ('public.example', 'private.example', 'issuer.example'):
        client, server = socket.socketpair()
        with client, server:
            client.settimeout(1.)
            client.sendall(f'CONNECT {hostname}:443 HTTP/1.1\r\nHost: {hostname}:443\r\n\r\n'.encode())
            assert tool.slots.acquire(blocking=False)
            tool._handle(server)
            assert b'X-Office-Refusal: denied_not_allowed' in client.recv(1024)
    assert events == [(hostname, 'denied_not_allowed') for hostname in ('public.example', 'private.example', 'issuer.example')]


def test_eval_wake_prompt_uses_replay_as_of_time_not_host_clock(tmp_path, monkeypatch):
    from sniper_office import seat_host as H

    case = R.load_case(Path(__file__).parents[1] / 'services/fixtures/invest_replay/stx_633.json')
    cfg = R.prepare_run(case, 'prompt', tmp_path / 'runs')
    elapsed = [42000.]
    monkeypatch.setattr(R.time, 'monotonic', lambda: elapsed[0])
    plugins.load(cfg)
    seat = H.Seat.__new__(H.Seat)
    seat.cfg, seat.actor = cfg, cfg['actor']
    seat.state, seat.clock = {}, lambda: case['cutoff'] + 86400 * 3
    monkeypatch.setattr(H.E, 'pending_mail', lambda *args, **kwargs: 0)
    with sqlite3.connect(cfg['office_db']) as seat.office:
        seat.cfg['prompt_playbook'] = False
        for step in (0., 1., 19.):
            elapsed[0] = 42000. + step
            seat.state['wake_extra'] = 'Stored future discovery from the live seat.'
            prompt = seat._prompt('invest_queue')
            frame = json.loads(prompt.splitlines()[0].removeprefix('Wake frame (host data): '))
            assert frame['now'] == case['cutoff'] + step
            assert 'The case cutoff time is now; ignore any other date.' in prompt
            assert 'Stored future discovery' not in prompt
            assert 'wake_extra' not in seat.state
