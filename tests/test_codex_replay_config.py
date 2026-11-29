import builtins
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tomllib

import pytest

from sniper_office import codex_child as child


DISABLED_FEATURES = {'apps', 'plugins', 'shell_tool', 'unified_exec', 'view_image',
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

    def write(_):
        if config is not None:
            (tmp_path / 'config.toml').write_text(config)

    monkeypatch.setattr(child, 'write_home', write)
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    monkeypatch.setattr(child.seat_forward, 'start', forbid_cli)
    assert_refused(child.run(request(offline_replay=True)), capsys)


def test_failed_write_refuses_even_if_a_safe_file_already_exists(tmp_path, monkeypatch, capsys):
    child.write_home(request(offline_replay=True), HOME=str(tmp_path))
    monkeypatch.setattr(child, 'HOME', str(tmp_path))

    def fail(_):
        raise PermissionError('synthetic write failure')

    monkeypatch.setattr(child, 'write_home', fail)
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    assert_refused(child.run(request(offline_replay=True)), capsys)


def child_stubs(tmp_path, monkeypatch, version, popen):
    home = str(tmp_path)
    original = child.write_home
    original_os = child.os

    class FixtureOS:
        environ = {}

        def __getattr__(self, attr):
            return getattr(original_os, attr)

        def makedirs(self, path, **kwargs):
            if path != '/opt/workspace/tmp':
                return original_os.makedirs(path, **kwargs)

    monkeypatch.setattr(child, 'os', FixtureOS())
    monkeypatch.setattr(child, 'HOME', home)
    monkeypatch.setattr(child, 'write_home', lambda doc: original(doc, HOME=home))
    monkeypatch.setattr(child.subprocess, 'run', version)
    monkeypatch.setattr(child.subprocess, 'Popen', popen)
    monkeypatch.setattr(child.seat_forward, 'start', lambda: {})
    monkeypatch.setattr(child, 'open', lambda path, *args, **kw: io.StringIO()
                        if path == '/opt/workspace/tmp/codex-wake.log' else builtins.open(path, *args, **kw), raising=False)


def test_rechecks_generated_config_after_version_before_exec(tmp_path, monkeypatch, capsys):
    config = tmp_path / 'config.toml'

    def version(*args, **kwargs):
        assert tomllib.loads(config.read_text())['features']['shell_tool'] is False
        config.write_text('web_search="disabled"\n[features]\nshell_tool=true\n')
        return SimpleNamespace(stdout='codex fixture')

    child_stubs(tmp_path, monkeypatch, version, forbid_cli)
    assert_refused(child.run(request(offline_replay=True)), capsys)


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
    config = tmp_path / 'config.toml'
    monkeypatch.setattr(child, 'HOME', str(tmp_path))

    def write(doc):
        original(doc, HOME=str(tmp_path))
        config.write_text(change(config.read_text()))

    monkeypatch.setattr(child, 'write_home', write)
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    assert_refused(child.run(request(offline_replay=True)), capsys)


@pytest.mark.parametrize('missing', [True, False])
def test_verified_replay_executes_with_that_home_and_rechecks_before_retry(missing, tmp_path, monkeypatch, capsys):
    children = []

    def version(*args, env, **kwargs):
        assert Path(env['CODEX_HOME']) == tmp_path
        return SimpleNamespace(stdout='codex fixture')

    def popen(argv, *, env, **kwargs):
        file = Path(env['CODEX_HOME']) / 'config.toml'
        config = tomllib.loads(file.read_text())
        assert file == tmp_path / 'config.toml'
        assert config['web_search'] == 'disabled' and config['features']['shell_tool'] is False
        assert config['features']['unified_exec'] is False
        children.append(argv)
        return SimpleNamespace(stdin=io.StringIO(), stdout=iter(()), wait=lambda:1)

    def locked():
        path = tmp_path / 'config.toml'
        if missing:
            path.unlink()
        else:
            path.write_text(path.read_text().replace('browser_use=false', 'browser_use=true'))
        return True

    child_stubs(tmp_path, monkeypatch, version, popen)
    monkeypatch.setattr(child, 'provider_locked', locked)
    assert_refused(child.run(request(offline_replay=True, session_id='fixture-resume')), capsys)
    assert len(children) == 1 and 'resume' in children[0]


def test_auth_only_request_cannot_reuse_an_existing_replay_config(tmp_path, monkeypatch, capsys):
    child.write_home(request(offline_replay=True), HOME=str(tmp_path))
    monkeypatch.setattr(child, 'HOME', str(tmp_path))
    monkeypatch.setattr(child, 'write_home', lambda doc: None)
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    assert_refused(child.run(dict(account_id='fixture', offline_replay=True)), capsys)


def test_quota_poll_rejects_the_replay_flag_without_executing_cli(monkeypatch, capsys):
    monkeypatch.setattr(child, 'write_home', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'run', forbid_cli)
    monkeypatch.setattr(child.subprocess, 'Popen', forbid_cli)
    assert child.poll(dict(account_id='fixture', offline_replay=True)) == 4
    assert json.loads(capsys.readouterr().out) == dict(raw=None, error='replay_config_unavailable')
