"""One wake of one GPT seat, inside the harness sandbox. Holds a fake token only: the host proxy swaps it on allowed routes.

The live tool boundary is the sandbox and proxies. Offline replay disables native tools. Reads a JSON request on stdin, prints seat_child's event shape."""
import base64
from contextlib import contextmanager
import queue
import threading
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid

sys.path.insert(0,'/opt/release')
from sniper_office import provider_limits,seat_child,seat_forward

CLI='/opt/codex'
HOME='/opt/workspace/.codex'
CA='/opt/ca.pem'
SANDBOX_TMP='/tmp'  # The harness mounts this as its own tmpfs, which also vanishes on unit kill.
_LIVE_FEATURES=('apps','plugins')
_FRESH_FEATURES=(*_LIVE_FEATURES,'hooks','memories','multi_agent','goals')
_REPLAY_FEATURES=(*_FRESH_FEATURES,'shell_tool','unified_exec','view_image','browser_use','computer_use','image_generation')
_NO_RETRIES = dict(request_max_retries=0, stream_max_retries=0)


def emit(kind,**fields):
    print(json.dumps(dict(kind=kind,**fields)),flush=True)


def fake_token(account_id):
    """Shape only: the CLI reads the account and expiry from it. Unsigned, worthless outside the proxy. The account id is not a secret."""
    def part(doc):return base64.urlsafe_b64encode(json.dumps(doc).encode()).rstrip(b'=').decode()
    return part(dict(alg='none'))+'.'+part({'exp':int(time.time())+30*86400,'sub':'seat','email':'seat@example.invalid','https://api.openai.com/auth':{'chatgpt_account_id':account_id,'chatgpt_plan_type':'pro'}})+'.c2ln'


def _bridge_env():
    return {k:os.environ[k] for k in ('PYTHONHOME','LD_LIBRARY_PATH') if k in os.environ}


def _cold(doc):
    return doc.get('fresh_codex_home') is True or doc.get('offline_replay') is True


def _features(doc):
    if doc.get('offline_replay') is True:
        return _REPLAY_FEATURES
    return _FRESH_FEATURES if _cold(doc) else _LIVE_FEATURES


def write_home(doc,HOME=HOME):
    os.makedirs(HOME,exist_ok=True)
    token=fake_token(doc['account_id'])
    # chatgptAuthTokens with an empty refresh token: the CLI never calls /oauth/token (offline matrix in the auth evidence).
    with open(os.open(HOME+'/auth.json',os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600),'w') as f:
        json.dump(dict(auth_mode='chatgptAuthTokens',OPENAI_API_KEY=None,tokens=dict(id_token=token,access_token=token,account_id=doc['account_id'],refresh_token=''),last_refresh='2026-10-30T00:00:00Z'),f)
    feature_lines=['[features]',*(f'{name}=false' for name in _features(doc)),'[analytics]','enabled=false']
    if 'model' not in doc:
        if _cold(doc):
            with open(HOME+'/config.toml','w') as f:f.write('\n'.join(feature_lines)+'\n')
        return   # a quota read has no model or bridge settings
    env=_bridge_env()
    # Websocket transport bypasses HTTPS_PROXY and has no route out of the sandbox, so every websocket attempt fails and the CLI backs off (2026-11-25 seat stalls).
    # Built-in providers cannot be overridden: same endpoint under our own id, HTTP streaming only, which the host proxy carries.
    provider=['[model_providers.office_openai]','name="OpenAI"','base_url="https://chatgpt.com/backend-api/codex"','wire_api="responses"','requires_openai_auth=true','supports_websockets=false']
    if _cold(doc):
        provider.extend(f'{key}={value}' for key, value in _NO_RETRIES.items())
    lines=['model=%s'%json.dumps(doc['model']),'model_provider="office_openai"','model_reasoning_effort=%s'%json.dumps(doc.get('effort','medium')),'developer_instructions=%s'%json.dumps(doc['system'])]
    if doc.get('remote_compaction_v2') is True:
        lines.append('remote_compaction_v2=true')
    if type(doc.get('auto_compact_token_limit')) is int and doc['auto_compact_token_limit'] > 0:
        lines.append('auto_compact_token_limit=%d' % doc['auto_compact_token_limit'])
    if doc.get('offline_replay') is True:
        lines.append('web_search="disabled"')
    lines.extend(feature_lines)
    lines.extend(['[mcp_servers.office]','command=%s'%json.dumps(sys.executable),'args=%s'%json.dumps(['-c',seat_child.BRIDGE]),'startup_timeout_sec=180','tool_timeout_sec=3600','[mcp_servers.office.env]']+['%s=%s'%(k,json.dumps(v)) for k,v in env.items()]+provider)
    with open(HOME+'/config.toml','w') as f:f.write('\n'.join(lines)+'\n')


def usage_of(raw):
    """CLI names to the host's. All four are reported by the CLI; none is derived, so a missing one stays unknown."""
    return dict(input_tokens=raw.get('input_tokens'),output_tokens=raw.get('output_tokens'),cache_read_input_tokens=raw.get('cached_input_tokens'),cache_creation_input_tokens=raw.get('cache_write_input_tokens'))


IDLE_S=900   # no CLI event and no tool call in flight: the CLI is stuck, not working (2026-11-25 hang after a failed MCP start)
TOOL_S=3900  # a tool call in flight may take up to the MCP tool timeout
TOOL_ITEMS=frozenset({'mcp_tool_call','command_execution','web_search','file_change'})   # only these are work in flight; other started items get the idle limit


def lines(stream,idle_s=IDLE_S,tool_s=TOOL_S,busy=lambda:False):
    """Yields stream lines; stops with 'stalled' when nothing arrives within the limit. A tool call in flight gets the longer limit."""
    q=queue.Queue()
    def pump():
        for raw in stream:q.put(raw)
        q.put(None)
    threading.Thread(target=pump,daemon=True).start()
    while True:
        try:raw=q.get(timeout=tool_s if busy() else idle_s)
        except queue.Empty:
            yield 'stalled';return
        if raw is None:return
        yield raw


def relay(doc,stream,*,on_provider_limit=None,include_compactions=False,**limits):
    """Print events as they arrive, retaining native compaction receipts."""
    session,usage,failed,stalled,open_items=doc.get('session_id'),None,False,False,set()
    compactions=[]
    for raw in lines(stream,busy=lambda:bool(open_items),**limits):
        if raw=='stalled':stalled=True;break
        try:event=json.loads(raw)
        except ValueError:continue
        if on_provider_limit is not None and provider_limits.is_limit_error(event):
            on_provider_limit()
            failed=True
            break
        kind=event.get('type') if isinstance(event,dict) else None
        item=event.get('item') if isinstance(event,dict) and isinstance(event.get('item'),dict) else {}
        if kind=='item.started' and item.get('id') and item.get('type') in TOOL_ITEMS:open_items.add(item['id'])
        elif kind=='item.completed':open_items.discard(item.get('id'))
        if kind=='thread.started':
            session=event.get('thread_id');emit('session',session_id=session)
        elif 'compact' in str(kind).lower() or 'compact' in str(item.get('type','')).lower():
            # Keep identifiers and measured usage only; never forward raw provider payloads.
            receipt=dict(request_id=event.get('request_id') or event.get('compaction_request_id') or item.get('id'),
                         session_id=event.get('thread_id') or session,
                         pre_usage=usage_of(event['pre_usage']) if isinstance(event.get('pre_usage'),dict) else usage,
                         post_usage=usage_of(event['post_usage']) if isinstance(event.get('post_usage'),dict) else None,
                         state='failed' if 'fail' in str(kind).lower() else 'completed')
            compactions.append(receipt);emit('compaction',**receipt)
        elif kind=='item.completed' and item.get('type') in ('agent_message','reasoning') and isinstance(item.get('text'),str):
            emit('thought',text=item['text'][:4000])
        elif kind=='turn.completed' and isinstance(event.get('usage'),dict):usage=usage_of(event['usage'])
        elif kind=='turn.failed':failed=True
    result = session,usage,failed,stalled,compactions
    return result if include_compactions else result[:4]


PROVIDER_LOCK="Cannot change this thread's model provider"


class _LaunchConfigUnavailable(ValueError):
    pass


class _ProviderUsageLimit(Exception):
    pass


def _require_launch_config(home,doc,*,quota_only=False):
    # Check the entire config and the sole MCP bridge independently of the writer.
    expected=dict(features=dict.fromkeys(_features(doc),False),analytics=dict(enabled=False))
    if not quota_only:
        model,effort,system=doc.get('model'),doc.get('effort','medium'),doc.get('system')
        if not all(isinstance(value,str) for value in (model,effort,system)):
            raise _LaunchConfigUnavailable
        expected.update(
            model=model,model_provider='office_openai',model_reasoning_effort=effort,developer_instructions=system,
            mcp_servers=dict(office=dict(command=sys.executable,args=['-c',seat_child.BRIDGE],startup_timeout_sec=180,
                                        tool_timeout_sec=3600,env=_bridge_env())),
            model_providers=dict(office_openai=dict(name='OpenAI',base_url='https://chatgpt.com/backend-api/codex',
                                                   wire_api='responses',requires_openai_auth=True,supports_websockets=False)),
        )
        if doc.get('remote_compaction_v2') is True:
            expected['remote_compaction_v2'] = True
        if type(doc.get('auto_compact_token_limit')) is int and doc['auto_compact_token_limit'] > 0:
            expected['auto_compact_token_limit'] = doc['auto_compact_token_limit']
        if _cold(doc):
            expected['model_providers']['office_openai'].update(_NO_RETRIES)
        if doc.get('offline_replay') is True:
            expected['web_search']='disabled'
    try:
        with os.scandir(home) as entries:
            files={entry.name:entry.is_file(follow_symlinks=False) for entry in entries}
        if files != {'auth.json':True,'config.toml':True}:
            raise _LaunchConfigUnavailable
        with open(os.path.join(home,'config.toml'),'rb') as handle:
            config=tomllib.load(handle)
        # JSON comparison distinguishes boolean settings from TOML integers.
        matches=json.dumps(config,sort_keys=True,allow_nan=False)==json.dumps(expected,sort_keys=True,allow_nan=False)
    except (OSError,TypeError,ValueError) as exc:
        raise _LaunchConfigUnavailable from exc
    if not matches:
        raise _LaunchConfigUnavailable


@contextmanager
def _fresh_home(doc,*,quota_only=False):
    with tempfile.TemporaryDirectory(prefix='office-codex-',dir=SANDBOX_TMP) as home:
        try:
            write_home(doc,HOME=home)
        except (OSError,KeyError,TypeError,ValueError) as exc:
            raise _LaunchConfigUnavailable from exc
        _require_launch_config(home,doc,quota_only=quota_only)
        yield home


def _fresh_env(env,home):
    return dict(env,CODEX_HOME=home,HOME=home,TMPDIR=SANDBOX_TMP)


def run(doc):
    try:
        return _run(doc)
    except _LaunchConfigUnavailable:
        emit('result',sdk_version=None,session_id=None,result_id=uuid.uuid4().hex,usage=None,
             is_error=True,error_reason='replay_config_unavailable' if doc.get('offline_replay') is True else 'fresh_config_unavailable')
        return 4


def _run(doc):
    version_args=dict(capture_output=True,text=True,timeout=30)
    if _cold(doc):
        with _fresh_home(doc) as home:
            version=subprocess.run([CLI,'--version'],env=_fresh_env(os.environ,home),cwd=home,**version_args)
    else:
        write_home(doc)
        version=subprocess.run([CLI,'--version'],**version_args)
    version=version.stdout.split()[-1]
    env=dict(os.environ,**seat_forward.start(),CODEX_HOME=HOME,HOME='/opt/workspace',CODEX_CA_CERTIFICATE=CA,SSL_CERT_FILE=CA)
    env.setdefault('RUST_LOG','warn,codex_core=info,codex_api=info,codex_client=info')
    os.makedirs('/opt/workspace/tmp',exist_ok=True)
    session_id=None if _cold(doc) else doc.get('session_id')
    try:
        result = attempt(doc,env,session_id)
        if len(result) == 4:
            session,usage,failed,code = result
            compactions = []
        else:
            session,usage,failed,code,compactions = result
    except _ProviderUsageLimit as exc:
        session,usage=exc.args
        emit('result',sdk_version=version,session_id=session,result_id=uuid.uuid4().hex,usage=usage,
             is_error=True,error_reason='provider_usage_limit')
        return 4
    error = {}
    if session_id and provider_locked():
        # A thread made before the HTTP-only provider cannot resume under it: start a fresh session with the same prompt (2026-11-25 provider switch).
        if doc.get('require_host_admission_retry') is True:
            if failed or code != 0:
                error['error_reason'] = 'session_provider_locked'
        else:
            emit('thought',text='session could not resume after the provider change; started a fresh session')
            result = attempt(doc,env,None)
            if len(result) == 4:
                session,usage,failed,code = result
                compactions = []
            else:
                session,usage,failed,code,compactions = result
    emit('result',sdk_version=version,session_id=session,result_id=uuid.uuid4().hex,usage=usage,
         compaction_threshold=doc.get('auto_compact_token_limit'),compactions=compactions,
         is_error=failed or code!=0,**error)
    return code


def provider_locked(path='/opt/workspace/tmp/codex-wake.log'):
    try:
        with open(path) as f:return PROVIDER_LOCK in f.read()
    except OSError:return False


def attempt(doc,env,session_id):
    if _cold(doc):
        with _fresh_home(doc) as home:
            # The old home can also be a project-level .codex directory when the CLI starts there.
            return _attempt(doc,_fresh_env(env,home),None,cwd=home)
    return _attempt(doc,env,session_id)


def _attempt(doc,env,session_id,*,cwd='/opt/workspace'):
    """One CLI run. Its log (fake token only) is the latest wake's, so a hang shows where it stopped."""
    head=[CLI,'exec','--json','--skip-git-repo-check','--dangerously-bypass-approvals-and-sandbox']
    argv=head+(['resume',session_id,'-'] if session_id else ['-'])
    with open('/opt/workspace/tmp/codex-wake.log','w') as log:
        child=subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=log,text=True,env=env,cwd=cwd)
        child.stdin.write(doc['prompt']);child.stdin.close()
        limited=False

        def stop_for_provider_limit():
            nonlocal limited
            limited=True
            child.kill()

        session,usage,failed,stalled,compactions=relay(dict(doc,session_id=session_id),child.stdout,
                                                       on_provider_limit=stop_for_provider_limit if _cold(doc) else None,
                                                       include_compactions=True)
        if stalled:
            child.kill();emit('error',reason='cli_stalled')
        code=child.wait()
    if limited:
        raise _ProviderUsageLimit(session,usage)
    return session,usage,failed,code,compactions


def poll(doc):
    """The account's rate limits, on the fake token through the proxy. The CLI's managed-auth refresh cannot reach the real credential from here."""
    if doc.get('offline_replay') is True:
        print(json.dumps(dict(raw=None,error='replay_config_unavailable')),flush=True)
        return 4
    try:
        if _cold(doc):
            with _fresh_home(doc,quota_only=True) as home:
                raw,error=_poll(doc,home)
        else:
            home='/opt/workspace/.codex-poll'
            write_home(doc,home)
            raw,error=_poll(doc,home)
    except _LaunchConfigUnavailable:
        raw,error=None,'fresh_config_unavailable'
    print(json.dumps(dict(raw=raw,error=error)),flush=True)


def _poll(doc,home):
    from sniper_office import quota_read as R
    env=dict(os.environ,**seat_forward.start(),CODEX_HOME=home,HOME='/opt/workspace',CODEX_CA_CERTIFICATE=CA,SSL_CERT_FILE=CA)
    cwd={}
    if _cold(doc):
        env=_fresh_env(env,home)
        cwd={'cwd':home}
    return R.poll_codex(popen=lambda argv,**kw:subprocess.Popen([CLI]+argv[1:],env=env,**cwd,**kw),timeout_s=doc.get('timeout_s',30))


if __name__=='__main__':
    if sys.argv[1:]==['--poll']:sys.exit(poll(json.loads(sys.stdin.readline())))
    try:sys.exit(run(json.loads(sys.stdin.readline())))
    except Exception as exc:
        emit('error',reason=type(exc).__name__);sys.exit(4)
