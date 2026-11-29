from pathlib import Path

import pytest

from sniper_office import plugins
from sniper_office import seat_main as M
from sniper_office.desk import invest_replay as R


@pytest.fixture
def proxy_start(tmp_path, monkeypatch):
    monkeypatch.setattr(M.P, 'load_denylist', lambda _: ({'private.example'}, 'fixture'))
    monkeypatch.setattr(M.P, 'load_read_only_hosts', lambda _: frozenset({'issuer.example'}))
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

    def start(cfg, host):
        seat = tmp_path / 'seat'
        seat.mkdir(exist_ok=True)
        cfg.update(denylist='fixture-list', codex_auth='unopened-auth-path',
                   account_alias='codex-main', family='codex')
        M.start_proxies(cfg, seat, host)
        return dict(events)

    return start


@pytest.mark.parametrize('role', ['omo_investor', 'head', 'perps_trader', 'researcher'])
def test_live_role_keeps_original_proxy_options(tmp_path, proxy_start, role):
    cfg = dict(role=role, actor='ag_fixture', ca_dir=str(tmp_path/'ca'), proxy_log_dir=str(tmp_path/'logs'),
               quota_db=str(tmp_path/'quota.db'), invest_admission_enforced=True)
    options = proxy_start(cfg, plugins.Host(cfg))
    assert set(options['tool-proxy.sock']) == {'peer_uid','deny','ca','log','search_broker','read_only_hosts'}
    assert options['tool-proxy.sock']['deny'] == {'private.example'}
    assert options['tool-proxy.sock']['read_only_hosts'] == frozenset({'issuer.example'})
    assert set(options['model-proxy.sock']) == {'peer_uid','deny','ca','actor','account_alias','quota_db','auth_file','log'}
    assert options['model-proxy.sock']['account_alias'] == 'codex-main'
    assert options['model-proxy.sock']['auth_file'] == 'unopened-auth-path'


def test_verified_eval_has_an_empty_tool_allowlist_and_keeps_model_proxy(tmp_path, proxy_start):
    case = Path(__file__).parents[1] / 'services/fixtures/invest_replay/unproven_new.json'
    cfg = R.prepare_run(case, 'trusted', tmp_path / 'runs')
    host = plugins.load(cfg)
    options = proxy_start(cfg, host)
    assert options['tool-proxy.sock']['allow'] == frozenset()
    assert 'allow' not in options['model-proxy.sock']
    assert options['model-proxy.sock']['auth_file'] == 'unopened-auth-path'


def test_unverified_eval_never_opens_a_proxy(tmp_path, proxy_start):
    cfg = dict(role='omo_investor', actor='ag_fixture', ca_dir=str(tmp_path/'ca'),
               proxy_log_dir=str(tmp_path/'logs'), quota_db=str(tmp_path/'quota.db'),
               invest_admission_enforced=True, invest_replay_case='unverified-path')
    with pytest.raises(ValueError, match='replay_config_unavailable'):
        proxy_start(cfg, plugins.Host(cfg))
    assert not (tmp_path/'ca'/'ca.pem').exists()
