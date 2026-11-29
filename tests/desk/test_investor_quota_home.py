import json
from types import SimpleNamespace

import pytest

from sniper_office import seat_main as M


@pytest.fixture
def poll_child(monkeypatch):
    launches = []
    reads = []

    def read_token(path):
        reads.append(path)
        return 'placeholder', 'fixture-account'

    def codex_args(actor, state_dir, *, bridge, host_sock):
        assert (actor, state_dir, bridge, host_sock) == ('fixture-seat', 'fixture-state', 'fixture-bridge', False)
        return ['fixture-sandbox']

    def run(argv, *, input, **kwargs):
        assert argv[-1] == '--poll'
        launches.append(json.loads(input))
        return SimpleNamespace(stdout='{"raw": {"fixture": true}, "error": null}\n')

    monkeypatch.setattr(M.MP, 'read_token', read_token)
    monkeypatch.setattr(M.B, 'codex_args', codex_args)
    monkeypatch.setattr(M.subprocess, 'run', run)
    return launches, reads


def config(**overrides):
    cfg = dict(actor='fixture-seat', state_dir='fixture-state', bridge='fixture-bridge', codex_auth='fixture-auth',
               role='omo_investor', family='codex', invest_admission_enforced=True)
    return cfg | overrides


def test_investor_quota_poll_requests_one_fresh_home(poll_child):
    launches, reads = poll_child

    assert M.poll_codex_sandboxed(config()) == ({'fixture': True}, None)

    assert reads == ['fixture-auth']
    assert launches == [{'account_id': 'fixture-account', 'fresh_codex_home': True}]


def test_other_codex_quota_poll_keeps_its_request(poll_child):
    launches, reads = poll_child

    assert M.poll_codex_sandboxed(config(role='researcher', fresh_codex_home=True)) == ({'fixture': True}, None)

    assert reads == ['fixture-auth']
    assert launches == [{'account_id': 'fixture-account'}]


@pytest.mark.parametrize('bad_config', [{'invest_admission_enforced': False}, {'harness': 'hermes'}])
def test_invalid_investor_quota_poll_refuses_before_launch(poll_child, bad_config):
    launches, reads = poll_child

    assert M.poll_codex_sandboxed(config(**bad_config)) == (None, 'transport')
    assert reads == launches == []
