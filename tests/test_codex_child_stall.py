import json,time
from types import SimpleNamespace

import pytest

import sniper_office.codex_child as C
class Slow:
    def __init__(s,items,hang):s.items=items;s.hang=hang
    def __iter__(s):
        yield from s.items
        time.sleep(s.hang)


def test_relay_stall():
    ev=lambda **k:json.dumps(k)
    # stalls with no tool in flight
    r=C.relay({},Slow([ev(type='thread.started',thread_id='t')],5),idle_s=0.3,tool_s=3)
    assert r[3] is True,r
    # tool in flight: longer limit, no stall within 1s
    r=C.relay({},Slow([ev(type='item.started',item=dict(id='a',type='mcp_tool_call'))],1),idle_s=0.3,tool_s=3)
    assert r[3] is False,r
    # normal end
    r=C.relay({},iter([ev(type='turn.completed',usage={'input_tokens':1})]),idle_s=0.3)
    assert r==(None,{'input_tokens':1,'output_tokens':None,'cache_read_input_tokens':None,'cache_creation_input_tokens':None},False,False),r


def test_non_tool_item_does_not_extend_the_limit():
    assert C.relay({},Slow([json.dumps(dict(type='item.started',item=dict(id='r',type='reasoning')))],2),idle_s=0.3,tool_s=5)[3] is True


def test_config_uses_http_only_provider(tmp_path):
    import tomllib
    import sniper_office.codex_child as C
    C.write_home(dict(account_id='a',model='m',system='s'),HOME=str(tmp_path))
    c=tomllib.load(open(tmp_path/'config.toml','rb'))
    assert c['model_provider']=='office_openai' and c['model_providers']['office_openai']['supports_websockets'] is False


def test_provider_lock_detected(tmp_path):
    import sniper_office.codex_child as C
    p=tmp_path/'l';p.write_text("Error: Cannot change this thread's model provider from `openai`")
    assert C.provider_locked(str(p)) and not C.provider_locked(str(tmp_path/'none'))


@pytest.mark.parametrize('flag', [None, False, 1, True])
def test_provider_lock_retry_requires_host_only_with_the_typed_flag(monkeypatch, capsys, flag):
    monkeypatch.setattr(C, 'write_home', lambda doc: None)
    monkeypatch.setattr(C.subprocess, 'run', lambda *a, **kw: SimpleNamespace(stdout='codex test'))
    monkeypatch.setattr(C.seat_forward, 'start', lambda: {})
    monkeypatch.setattr(C.os, 'makedirs', lambda *a, **kw: None)
    monkeypatch.setattr(C, 'provider_locked', lambda: True)
    attempts = []

    def attempt(doc, env, session_id):
        attempts.append(session_id)
        return (session_id, {'input_tokens': 1}, True, 2) if session_id else ('fresh', {'input_tokens': 2}, False, 0)

    monkeypatch.setattr(C, 'attempt', attempt)
    doc = dict(session_id='previous')
    if flag is not None:
        doc['require_host_admission_retry'] = flag

    code = C.run(doc)
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    if flag is True:
        assert attempts == ['previous']
        assert code == 2 and result['is_error'] is True and result['error_reason'] == 'session_provider_locked'
        assert result['session_id'] == 'previous' and result['usage'] == {'input_tokens': 1}
    else:
        assert attempts == ['previous', None]
        assert code == 0 and result['is_error'] is False and 'error_reason' not in result
        assert result['session_id'] == 'fresh' and result['usage'] == {'input_tokens': 2}
