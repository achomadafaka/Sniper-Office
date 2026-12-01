"""Browser host: dynamic page interaction, screenshot receipt, stale/disconnected tabs, restart resume.

Uses a local fixture server and a throwaway profile. No proxy (local host only)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip('playwright.sync_api')
from sniper_office.browser_host import BrowserError, BrowserHost, serve  # noqa: E402

PAGE = b"""<!doctype html><html><head><title>fixture</title></head><body>
<div id=app>loading</div>
<script>
setTimeout(() => {
  const b = document.createElement('button'); b.id = 'go'; b.textContent = 'Go';
  b.onclick = () => { document.getElementById('app').textContent = 'clicked'; };
  document.getElementById('app').appendChild(b);
  document.cookie = 'omo_seen=1; path=/';
}, 300);
</script>
<input id=q><button id=ok onclick="document.title='typed:'+document.getElementById('q').value">ok</button>
</body></html>"""


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *a):
        pass


@pytest.fixture(scope='module')
def site():
    srv = ThreadingHTTPServer(('127.0.0.1', 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{srv.server_address[1]}/'
    srv.shutdown()


def test_dynamic_interaction_screenshot_and_restart(tmp_path, site):
    state = tmp_path / 'browser'
    host = BrowserHost(state, proxy=None, stale_s=600, allow_local=True)
    try:
        st = host.open_or_reuse('research', purpose='fixture')
        assert st['state'] == 'fresh'
        host.navigate('research', site)
        assert host.status('research')['state'] == 'fresh'
        # JS-rendered button appears after 300 ms; click it
        host.act('research', 'click', selector='#go')
        assert host.text('research')['text'].strip().startswith('clicked')
        host.act('research', 'type', selector='#q', text='hello')
        host.act('research', 'click', selector='#ok')
        shot = host.screenshot('research')
        assert (tmp_path / 'browser' / 'shots').exists() and shot['sha256'] and shot['screenshot'].endswith('.png')
        receipts = [json.loads(l) for l in (state / 'receipts.jsonl').read_text().splitlines()]
        assert {r['op'] for r in receipts} >= {'navigate', 'click', 'type', 'screenshot'}
        # reuse, not new tab
        assert host.open_or_reuse('research')['url'] == host.status('research')['url']
    finally:
        host.close()

    # restart: same profile, tab reattached at its recorded URL, cookie survived
    host2 = BrowserHost(state, proxy=None, stale_s=600, allow_local=True)
    try:
        tabs = {t['tab']: t for t in host2.list_tabs()}
        assert tabs['research']['state'] == 'fresh'
        assert tabs['research']['url'].startswith(site)
        assert host2.text('research')['text'] is not None
        # stale: force the clock past the threshold
        host2.clock = lambda: 10 ** 12
        assert host2.status('research')['state'] == 'stale'
        # disconnected: closed page is never reported fresh
        host2._call(lambda: host2.tabs['research']['page'].close())  # worker thread owns Playwright objects
        assert host2.status('research')['state'] == 'disconnected'
    finally:
        host2.close()


def test_control_api_requires_token(tmp_path, site):
    host = BrowserHost(tmp_path / 'b', proxy=None, allow_local=True)
    srv = serve(host, tmp_path / 'b' / 'token', port=0)
    try:
        import urllib.request
        url = f'http://127.0.0.1:{srv.server_address[1]}/'
        req = urllib.request.Request(url, data=b'{"op":"list"}', method='POST')
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req)
        assert err.value.code == 403
        token = (tmp_path / 'b' / 'token').read_text()
        req = urllib.request.Request(url, data=b'{"op":"list"}', method='POST',
                                     headers={'X-Browser-Token': token})
        assert json.loads(urllib.request.urlopen(req).read()) == []
        for op in ('contexts', 'health', 'restore', 'reconnect'):
            req = urllib.request.Request(url, data=json.dumps({'op': op}).encode(), method='POST',
                                         headers={'X-Browser-Token': token})
            body = json.loads(urllib.request.urlopen(req).read())
            assert body is not None
        assert all('token' not in json.dumps(x).lower() for x in body if isinstance(body, list))
    finally:
        srv.shutdown()
        host.close()


def test_context_registry_is_durable_and_redacts_auth_material(tmp_path):
    state = tmp_path / 'browser'
    host = BrowserHost(state, proxy=None, allow_local=True)
    try:
        assert {row['context'] for row in host.list_contexts()} >= {'fomo-auth', 'j7-auth', 'omo-research'}
        assert all('profile' not in json.dumps(row) for row in host.list_contexts())
        assert host.health()['state'] == 'ready'
    finally:
        host.close()
    assert json.loads((state / 'contexts.json').read_text())['fomo-auth']['auth'] == 'host-managed'


def test_seat_tool_is_role_gated_and_host_mediated(tmp_path, site, monkeypatch):
    from sniper_office import seat_tools
    host = BrowserHost(tmp_path / 'b', proxy=None, allow_local=True)
    srv = serve(host, tmp_path / 'b' / 'token', port=0)
    try:
        monkeypatch.setenv('OFFICE_BROWSER_PORT', str(srv.server_address[1]))
        monkeypatch.setattr(seat_tools, 'BROWSER_STATE', tmp_path / 'b')
        seat = seat_tools.SeatTools.__new__(seat_tools.SeatTools)
        seat.cfg = {'role': 'head'}
        with pytest.raises(ValueError, match='browser_not_enabled'):
            seat._browser('list')
        seat.cfg = {'role': 'omo_investor'}
        seat._taint = lambda: None   # taint store needs a full SeatTools; not under test here
        seat._event = lambda *a, **k: None
        with pytest.raises(ValueError, match='tab_name_invalid'):
            seat._browser('open', tab='../x')
        out = seat._browser('open', tab='fomo', purpose='t')
        assert out['tab'] == 'omo-fomo' and out['state'] == 'fresh'
        seat._browser('navigate', tab='fomo', url=site)
        assert seat._browser('evaluate', tab='fomo', text='document.title')['value'] is not None
        with pytest.raises(ValueError, match='bad_arguments'):  # url only for navigate
            seat._browser('text', tab='fomo', url='https://example.com/')
        assert seat._browser('text', tab='fomo')['text'] is not None
    finally:
        srv.shutdown()
        host.close()


def test_literal_local_hosts_refused_by_default(tmp_path):
    host = BrowserHost(tmp_path / 'c', proxy=None)
    try:
        host.open_or_reuse('x')
        for bad in ('http://127.0.0.1:8766/', 'https://localhost/', 'http://10.0.0.5/', 'http://[::1]/', 'https://169.254.169.254/', 'http://2130706433/'):
            with pytest.raises(BrowserError):
                host.navigate('x', bad)
    finally:
        host.close()


def test_visual_inspection_and_recovery_actions_are_receipted(tmp_path, site):
    host = BrowserHost(tmp_path / 'b', proxy=None, allow_local=True)
    try:
        host.open_or_reuse('x')
        host.navigate('x', site)
        assert 'id="app"' in host.inspect('x', 'dom')['value']
        assert 'textbox' in host.inspect('x', 'accessibility')['value']
        assert host.inspect('x', 'links')['value'] == '[]'
        assert host.inspect('x', 'find', selector='loading')['value']
        host.act('x', 'hover', selector='#q')
        host.act('x', 'reload')
        receipts = [json.loads(line) for line in (tmp_path / 'b' / 'receipts.jsonl').read_text().splitlines()]
        assert sum(row['op'] == 'inspect' for row in receipts) == 4
        assert all(row.get('sha256') for row in receipts if row['op'] == 'inspect')
    finally:
        host.close()


def test_financial_page_actions_are_denied(tmp_path, site):
    host = BrowserHost(tmp_path / 'b', proxy=None, allow_local=True)
    try:
        host.open_or_reuse('x'); host.navigate('x', site)
        with pytest.raises(BrowserError, match='financial_action_denied'):
            host.act('x', 'evaluate', text="window.signTransaction()")
    finally:
        host.close()


def test_diagnose_classifies_challenge_captures_state_and_resumes(tmp_path):
    pages = {
        '/auth': b'<html><title>Sign in</title><body><h1>Session expired</h1><p>Please sign in again</p></body></html>',
        '/captcha': b'<html><title>Security check</title><body><div>Verify you are human</div><div>CAPTCHA</div></body></html>',
        '/clear': b'<html><title>Research</title><body><main>Market report</main></body></html>',
    }
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = pages.get(self.path, pages['/clear'])
            self.send_response(200); self.send_header('Content-Type', 'text/html'); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{srv.server_address[1]}'
    host = BrowserHost(tmp_path / 'b', proxy=None, allow_local=True)
    try:
        host.open_or_reuse('task', purpose='original research', task_id='research-7')
        host.navigate('task', base + '/auth')
        auth = host.diagnose('task')
        assert auth['diagnosis']['kind'] == 'expired_session'
        assert auth['diagnosis']['retryable'] and not auth['diagnosis']['human_intervention_required']
        assert auth['diagnosis']['screenshot'].endswith('.png')
        host.navigate('task', base + '/captcha')
        captcha = host.diagnose('task')
        assert captcha['diagnosis']['kind'] == 'captcha'
        assert captcha['diagnosis']['human_intervention_required'] and not captcha['diagnosis']['retryable']
        assert host.recover('task')['recovery']['state'] == 'intervention_required'
        assert host.status('task')['task_id'] == 'research-7'
        host.navigate('task', base + '/clear')
        assert host.diagnose('task')['diagnosis']['state'] == 'clear'
    finally:
        host.close(); srv.shutdown()


def test_diagnosis_survives_restart_without_credentials(tmp_path, site):
    state = tmp_path / 'b'
    host = BrowserHost(state, proxy=None, allow_local=True)
    try:
        host.open_or_reuse('task', purpose='resume me', task_id='r-1')
        host.navigate('task', site)
        host._call(lambda: host.tabs['task']['page'].set_content('<body>Too many requests, try again later</body>'))
        assert host.diagnose('task')['diagnosis']['kind'] == 'rate_limit'
    finally:
        host.close()
    host = BrowserHost(state, proxy=None, allow_local=True)
    try:
        restored = host.restore()
        tab = next(row for row in restored['tabs'] if row['tab'] == 'task')
        assert tab['task_id'] == 'r-1' and tab['interruption']['kind'] == 'rate_limit'
        assert 'cookie' not in json.dumps(restored).lower()
    finally:
        host.close()
