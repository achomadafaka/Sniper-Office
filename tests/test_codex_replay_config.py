import builtins
import io
import json
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace
import tomllib

import pytest

from sniper_office import codex_child as child
from sniper_office import quota_read


COLD_FEATURES = {'apps', 'plugins', 'hooks', 'memories', 'multi_agent', 'goals'}
DISABLED_FEATURES = COLD_FEATURES | {'shell_tool', 'unified_exec', 'view_image',
                                    'browser_use', 'computer_use', 'image_generation'}


def request(**fields):
    return dict(account_id='fixture-account', model='fixture-model', system='Host test instruction.',
                prompt='Fixture question.', **fields)


def forbid_cli(*args, **kwargs):
    pytest.fail('the CLI must not run with an unverified replay config')


def test_offline_settings_live_at_the_expected_toml_paths(tmp_path):
    child.write_home(request(offline_replay=True), HOME=str(tmp_path))
    with (tmp_path / 'config.toml').open('rb') as handle:
        config = tomllib.load(handle)
    assert config['web_search'] == 'disabled'
    assert set(config['features']) == DISABLED_FEATURES
    assert all(value is False for value in config['features'].values())
    provider = config['model_providers']['office_openai']
    assert provider['request_max_retries'] == provider['stream_max_retries'] == 0


@pytest.mark.parametrize('event', [
    {'type': 'turn.failed', 'error': {'code': 'usage_limit_reached'}},
    {'type': 'error', 'message': 'unexpected status 429 Too Many Requests'},
    {'type': 'response.failed', 'response': {'error': {'code': 'subscription_sharing_usage_limit_exceeded'}}},
])
def test_cold_wake_ends_once_on_a_typed_provider_limit(tmp_path, monkeypatch, capsys, event):
    killed, launches = [], []

    def popen(argv, **kwargs):
        launches.append(argv)
        return SimpleNamespace(stdin=io.StringIO(), stdout=iter([json.dumps(event)]),
                               wait=lambda: -9, kill=lambda: killed.append(True))

    child_stubs(tmp_path, monkeypatch, lambda *a, **kw: SimpleNamespace(stdout='codex fixture'), popen)
    assert child.run(request(fresh_codex_home=True, session_id='ignored')) == 4
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result['error_reason'] == 'provider_usage_limit' and result['is_error'] is True
    assert len(launches) == len(killed) == 1


@pytest.mark.parametrize('offline_replay', [False, True])
@pytest.mark.parametrize('fail', [False, True])
def test_cold_launch_uses_only_new_home_files_and_cleans_up(tmp_path, monkeypatch, offline_replay, fail):
    old_home = tmp_path / 'persistent'
    old_home.mkdir()
    (old_home / 'hooks.json').write_text('fixture hook')
    (old_home / 'AGENTS.override.md').write_text('fixture instruction')
    homes = []

    def check(env, cwd, expected):
        home = Path(env['CODEX_HOME'])
        assert home.parent == tmp_path and home != old_home
        assert env['HOME'] == cwd == str(home) and env['TMPDIR'] == str(tmp_path)
        assert stat.S_IMODE(home.stat().st_mode) == 0o700 and home.stat().st_uid == child.os.geteuid()
        assert {entry.name for entry in home.iterdir()} == {'auth.json', 'config.toml'}
        config = tomllib.loads((home / 'config.toml').read_text())
        assert config['features'] == dict.fromkeys(expected, False)
        assert config.get('web_search') == ('disabled' if offline_replay else None)
        homes.append(home)

    expected = DISABLED_FEATURES if offline_replay else COLD_FEATURES

    def version(*args, env, cwd, **kwargs):
        check(env, cwd, expected)
        return SimpleNamespace(stdout='codex fixture')

    def popen(argv, *, env, cwd, **kwargs):
        check(env, cwd, expected)
        assert 'resume' not in argv
        if fail:
            raise subprocess.TimeoutExpired(argv, 1)
        (Path(env['CODEX_HOME']) / 'sessions').mkdir()
        return SimpleNamespace(stdin=io.StringIO(), stdout=iter(()), wait=lambda: 0)

    child_stubs(tmp_path, monkeypatch, version, popen)
    monkeypatch.setattr(child, 'HOME', str(old_home))
    doc = request(fresh_codex_home=True, offline_replay=offline_replay, session_id='fixture-resume')
    if fail:
        with pytest.raises(subprocess.TimeoutExpired):
            child.run(doc)
    else:
        assert child.run(doc) == 0
        child.attempt(doc, {}, 'fixture-retry')
    assert len(homes) == len(set(homes)) == (2 if fail else 3)
    assert all(not home.exists() for home in homes)
    assert {entry.name for entry in old_home.iterdir()} == {'hooks.json', 'AGENTS.override.md'}


@pytest.mark.parametrize('role', ['investor', 'head', 'perps_trader', 'researcher'])
@pytest.mark.parametrize('flag', [None, False, 1, 'true'])
def test_live_config_matches_prior_bytes(role, flag, tmp_path, monkeypatch):
    monkeypatch.setenv('PYTHONHOME', '/fixture/python')
    monkeypatch.setenv('LD_LIBRARY_PATH', '/fixture/lib')
    monkeypatch.setattr(child.sys, 'executable', '/fixture/python/bin/python3')
    monkeypatch.setattr(child.seat_child, 'BRIDGE', 'print("fixture")')
    text = f'{role}\nweb_search="disabled"\n[features]\nshell_tool=false\noffline_replay=true'
    doc = request(role=role)
    doc['system'] = text
    if flag is not None:
        doc['offline_replay'] = flag

    child.write_home(doc, HOME=str(tmp_path))

    previous = (
        'model="fixture-model"\n'
        'model_provider="office_openai"\n'
        'model_reasoning_effort="medium"\n'
        f'developer_instructions={json.dumps(text)}\n'
        '[features]\napps=false\nplugins=false\n'
        '[analytics]\nenabled=false\n'
        '[mcp_servers.office]\ncommand="/fixture/python/bin/python3"\n'
        f'args={json.dumps(["-c", 'print("fixture")'])}\n'
        'startup_timeout_sec=180\ntool_timeout_sec=3600\n'
        '[mcp_servers.office.env]\nPYTHONHOME="/fixture/python"\nLD_LIBRARY_PATH="/fixture/lib"\n'
        '[model_providers.office_openai]\nname="OpenAI"\n'
        'base_url="https://chatgpt.com/backend-api/codex"\n'
        'wire_api="responses"\nrequires_openai_auth=true\nsupports_websockets=false\n'
    )
    assert (tmp_path / 'config.toml').read_bytes() == previous.encode()
    config = tomllib.loads(previous)
    assert 'web_search' not in config and 'shell_tool' not in config['features']


def assert_refused(result, capsys):
    assert result == 4
    response = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert response['kind'] == 'result' and response['is_error'] is True
    assert response['error_reason'] == 'replay_config_unavailable'


@pytest.mark.parametrize('config', [
    None, 'invalid TOML', 'web_search="disabled"\n', '[features]\nshell_tool=false\n',
    'web_search="live"\n[features]\nshell_tool=false\n',
    'web_search="disabled"\n[features]\nshell_tool="false"\n',
    '[features]\nweb_search="disabled"\nshell_tool=false\n',
])
def test_missing_or_wrong_config_refuses_before_executing_cli(config, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(child, 'HOME', str(tmp_path))

    def write(_, *, HOME):
        if config is not None:
            (Path(HOME) / 'config.toml').write_text(config)

    monkeypatch.setattr(child, 'write_home', write)
    monkeypatch.setattr(child, 'SANDBOX_TMP', str(tmp_path))
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    monkeypatch.setattr(child.seat_forward, 'start', forbid_cli)
    assert_refused(child.run(request(offline_replay=True)), capsys)


def test_failed_write_refuses_even_if_a_safe_file_already_exists(tmp_path, monkeypatch, capsys):
    child.write_home(request(offline_replay=True), HOME=str(tmp_path))
    monkeypatch.setattr(child, 'HOME', str(tmp_path))

    def fail(_, **_kwargs):
        raise PermissionError('synthetic write failure')

    monkeypatch.setattr(child, 'write_home', fail)
    monkeypatch.setattr(child, 'SANDBOX_TMP', str(tmp_path))
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    assert_refused(child.run(request(offline_replay=True)), capsys)


def child_stubs(tmp_path, monkeypatch, version, popen):
    original_os = child.os

    class FixtureOS:
        environ = {}

        def __getattr__(self, attr):
            return getattr(original_os, attr)

        def makedirs(self, path, **kwargs):
            if path != '/opt/workspace/tmp':
                return original_os.makedirs(path, **kwargs)

    monkeypatch.setattr(child, 'os', FixtureOS())
    monkeypatch.setattr(child, 'SANDBOX_TMP', str(tmp_path))
    monkeypatch.setattr(child.subprocess, 'run', version)
    monkeypatch.setattr(child.subprocess, 'Popen', popen)
    monkeypatch.setattr(child.seat_forward, 'start', lambda: {})
    monkeypatch.setattr(child, 'open', lambda path, *args, **kw: io.StringIO()
                        if path == '/opt/workspace/tmp/codex-wake.log' else builtins.open(path, *args, **kw), raising=False)


def test_verifies_the_fresh_exec_config_after_a_successful_version_probe(tmp_path, monkeypatch, capsys):
    original = child.write_home
    probed = False

    def version(*args, env, **kwargs):
        nonlocal probed
        config = Path(env['CODEX_HOME']) / 'config.toml'
        assert tomllib.loads(config.read_text())['features']['shell_tool'] is False
        probed = True
        return SimpleNamespace(stdout='codex fixture')

    def write(doc, *, HOME):
        original(doc, HOME=HOME)
        if probed:
            path = Path(HOME) / 'config.toml'
            path.write_text(path.read_text().replace('shell_tool=false', 'shell_tool=true'))

    child_stubs(tmp_path, monkeypatch, version, forbid_cli)
    monkeypatch.setattr(child, 'write_home', write)
    assert_refused(child.run(request(offline_replay=True)), capsys)


@pytest.mark.parametrize('name', ['hooks.json', 'AGENTS.override.md'])
def test_unexpected_file_in_new_home_blocks_launch(tmp_path, monkeypatch, capsys, name):
    original = child.write_home

    def write(doc, *, HOME):
        original(doc, HOME=HOME)
        (Path(HOME) / name).write_text('fixture')

    child_stubs(tmp_path, monkeypatch, forbid_cli, forbid_cli)
    monkeypatch.setattr(child, 'write_home', write)
    assert_refused(child.run(request(offline_replay=True)), capsys)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('change', [
    lambda text: text.replace('web_search="disabled"', 'web_search="disabled"\nprofile="unsafe"'),
    lambda text: text.replace('model_provider="office_openai"\n', ''),
    lambda text: text.replace('enabled=false', 'enabled=false\nextra=true'),
    lambda text: text.replace('tool_timeout_sec=3600\n', ''),
    lambda text: text.replace(f'command={json.dumps(child.sys.executable)}', 'command="/fixture/unexpected"'),
    lambda text: text + '\n[mcp_servers.extra]\ncommand="/fixture/unexpected"\n',
    lambda text: text.replace('base_url="https://chatgpt.com/backend-api/codex"', 'base_url="https://example.invalid"'),
    lambda text: text.replace('[mcp_servers.office.env]', '[mcp_servers.office.env]\nEXTRA="unexpected"'),
    lambda text: text.replace('plugins=false\n', ''),
    lambda text: text.replace('plugins=false', 'plugins=0'),
    lambda text: text.replace('apps=false', 'apps=true'),
    lambda text: text.replace('plugins=false', 'plugins=false\nunexpected_feature=false'),
    *[pytest.param(lambda text, name=name: text.replace(f'{name}=false\n', ''), id=f'missing-{name}')
      for name in sorted(DISABLED_FEATURES - {'apps', 'plugins'})],
    *[pytest.param(lambda text, name=name: text.replace(f'{name}=false', f'{name}=true'), id=f'enabled-{name}')
      for name in sorted(DISABLED_FEATURES - {'apps', 'plugins'})],
])
def test_unexpected_missing_or_enabled_config_setting_blocks_cli(change, tmp_path, monkeypatch, capsys):
    original = child.write_home
    monkeypatch.setattr(child, 'SANDBOX_TMP', str(tmp_path))

    def write(doc, *, HOME):
        original(doc, HOME=HOME)
        config = Path(HOME) / 'config.toml'
        config.write_text(change(config.read_text()))

    monkeypatch.setattr(child, 'write_home', write)
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    assert_refused(child.run(request(offline_replay=True)), capsys)


@pytest.mark.parametrize('missing', [True, False])
def test_replay_verifies_again_before_a_second_attempt(missing, tmp_path, monkeypatch):
    children = []
    original = child.write_home

    def version(*args, env, **kwargs):
        assert Path(env['CODEX_HOME']).parent == tmp_path
        return SimpleNamespace(stdout='codex fixture')

    def popen(argv, *, env, **kwargs):
        file = Path(env['CODEX_HOME']) / 'config.toml'
        config = tomllib.loads(file.read_text())
        assert file.parent.parent == tmp_path
        assert config['web_search'] == 'disabled' and config['features']['shell_tool'] is False
        assert config['features']['unified_exec'] is False
        children.append(argv)
        return SimpleNamespace(stdin=io.StringIO(), stdout=iter(()), wait=lambda: 0)

    def write(doc, *, HOME):
        original(doc, HOME=HOME)
        if children:
            path = Path(HOME) / 'config.toml'
            if missing:
                path.unlink()
            else:
                path.write_text(path.read_text().replace('browser_use=false', 'browser_use=true'))

    child_stubs(tmp_path, monkeypatch, version, popen)
    monkeypatch.setattr(child, 'write_home', write)
    doc = request(offline_replay=True, session_id='fixture-resume')
    assert child.run(doc) == 0
    with pytest.raises(child._LaunchConfigUnavailable):
        child.attempt(doc, {}, 'fixture-resume')
    assert len(children) == 1 and 'resume' not in children[0]


def test_auth_only_request_cannot_reuse_an_existing_replay_config(tmp_path, monkeypatch, capsys):
    child.write_home(request(offline_replay=True), HOME=str(tmp_path))
    monkeypatch.setattr(child, 'HOME', str(tmp_path))
    monkeypatch.setattr(child, 'SANDBOX_TMP', str(tmp_path))
    monkeypatch.setattr(child, 'write_home', lambda doc, **kw: None)
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    assert_refused(child.run(dict(account_id='fixture', offline_replay=True)), capsys)


def test_quota_poll_rejects_the_replay_flag_without_executing_cli(monkeypatch, capsys):
    monkeypatch.setattr(child, 'write_home', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    assert child.poll(dict(account_id='fixture', offline_replay=True)) == 4
    assert json.loads(capsys.readouterr().out) == dict(raw=None, error='replay_config_unavailable')


def test_cold_quota_poll_uses_a_verified_two_file_home(tmp_path, monkeypatch, capsys):
    homes = []

    def start(argv, *, env, cwd, **kwargs):
        home = Path(env['CODEX_HOME'])
        assert home.parent == tmp_path
        assert env['HOME'] == cwd == str(home)
        assert {entry.name for entry in home.iterdir()} == {'auth.json', 'config.toml'}
        assert tomllib.loads((home / 'config.toml').read_text()) == {
            'features': dict.fromkeys(COLD_FEATURES, False), 'analytics': {'enabled': False},
        }
        assert argv == [child.CLI, 'app-server']
        homes.append(home)

    def poll(*, popen, timeout_s):
        popen(['codex', 'app-server'])
        return {'fixture': True}, None

    child_stubs(tmp_path, monkeypatch, forbid_cli, start)
    monkeypatch.setattr(quota_read, 'poll_codex', poll)
    child.poll(dict(account_id='fixture', fresh_codex_home=True))
    assert json.loads(capsys.readouterr().out) == dict(raw={'fixture': True}, error=None)
    assert len(homes) == 1 and not homes[0].exists()
