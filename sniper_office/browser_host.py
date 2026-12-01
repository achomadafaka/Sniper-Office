"""Host-owned persistent browser for OMO.

One Chromium persistent profile lives under state_dir. Playwright objects stay on one worker thread;
HTTP handlers only enqueue commands. Control API is loopback-only and needs the token in state_dir/token.
Seats never get the socket, profile, cookies or CDP endpoint; they reach this only through seat tools.

Health: a tab is `disconnected` when its page is closed or does not answer, `stale` when its last
successful observation is older than stale_s, else `fresh`. Nothing is reported fresh without a live check.
Restart: tabs.json names are reopened at their recorded URL in the same profile (cookies survive;
DOM and scroll do not). Context declarations are host-owned metadata: credentials are never
returned by this module.
"""
import hmac
import re
import json
import re
import os
import queue
import secrets
import threading
import time
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TAB_NAME = re.compile(r'[A-Za-z0-9_.-]{1,64}')
DEFAULT_PROXY = 'http://127.0.0.1:3128'
STALE_S = 600
PROBE_MS = 3000
CHROME_ARGS = ['--disable-dev-shm-usage', '--disable-quic', '--no-first-run',
               '--disable-background-networking', '--proxy-bypass-list=<-loopback>']
MUTATION_WORDS = re.compile(r'\b(send|sign(?:transaction)?|swap|buy|sell|trade|withdraw|deposit|transfer|approve|connect wallet|place order|confirm purchase)\b', re.I)
CHALLENGE_PATTERNS = {
    'captcha': re.compile(r'\b(captcha|recaptcha|hcaptcha|turnstile|i.am.human|verify you are human)\b', re.I),
    'authentication': re.compile(r'\b(sign in|log in|login|password|one[- ]time code|verification code|mfa|multi[- ]factor|authenticator)\b', re.I),
    'expired_session': re.compile(r'\b(session (has )?expired|session timeout|please sign in again|logged out|token expired)\b', re.I),
    'rate_limit': re.compile(r'\b(rate limit|too many requests|try again later|slow down|429|temporarily blocked)\b', re.I),
    'verification': re.compile(r'\b(verify your identity|identity verification|verification required|security check|unusual activity)\b', re.I),
}


def _local_target(url):
    """True when any address the host resolves to is loopback, private, link-local or reserved.
    getaddrinfo applies the platform's own parsing, so inet_aton forms like 2130706433 are caught too."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    host = (parts.hostname or '').rstrip('.').lower()
    if not host:
        return True
    try:
        infos = socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False   # unresolvable: the browser fails on its own
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split('%')[0])
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
            return True
    return False


class BrowserError(Exception):
    pass


class BrowserHost:
    def __init__(self, state_dir, *, proxy=DEFAULT_PROXY, headless=True, executable_path=None, cdp_url=None, stale_s=STALE_S, clock=time.time, ca_pem=None, allow_local=False):
        self.dir = Path(state_dir)
        self.allow_local = allow_local
        self.ca_pem = Path(ca_pem) if ca_pem else None
        (self.dir / 'shots').mkdir(parents=True, exist_ok=True)
        self.profile = self.dir / 'profile'
        self.tabs_path = self.dir / 'tabs.json'
        self.contexts_path = self.dir / 'contexts.json'
        self.receipts_path = self.dir / 'receipts.jsonl'
        self.proxy = proxy
        self.headless = headless
        self.executable_path = executable_path
        self.cdp_url = cdp_url
        self.stale_s = stale_s
        self.clock = clock
        self.tabs = {}
        self.contexts = self._load_contexts()
        self._last_error = None
        self.cdp_state = 'cdp_unreachable' if self.cdp_url else 'local_launch'
        self._q = queue.Queue()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name='browser-host')
        self._save_contexts()
        self._thread.start()
        self._ready.wait(60)
        if not self._ready.is_set():
            raise BrowserError('browser_start_timeout')
        if self._start_error:
            raise BrowserError(self._start_error)

    # ---- worker thread -------------------------------------------------
    def _run(self):
        self._start_error = None
        from playwright.sync_api import sync_playwright
        try:
            self._pw = sync_playwright().start()
            if self.cdp_url:
                delays = [0.5, 1, 2, 4, 8] + [1] * 44
                last = 'cdp_unreachable'
                for attempt, delay in enumerate(delays, 1):
                    try:
                        self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url, timeout=10000)
                        self.cdp_state = 'cdp_browser_ready'
                        if not self._browser.contexts:
                            raise BrowserError('cdp_context_missing')
                        self._ctx = self._browser.contexts[0]
                        if not self._ctx.pages:
                            self._ctx.new_page()
                        self.cdp_state = 'cdp_attached'
                        break
                    except Exception as exc:
                        last = 'cdp_context_missing' if 'context' in type(exc).__name__.lower() else 'cdp_attach_failed'
                        self.cdp_state = last
                        if attempt == len(delays):
                            raise BrowserError(last)
                        time.sleep(delay)
            else:
                kw = dict(headless=self.headless, args=CHROME_ARGS, accept_downloads=True)  # TLS validation stays on
                if self.executable_path:
                    kw['executable_path'] = self.executable_path
                if self.ca_pem:
                    kw['env'] = dict(os.environ, HOME=str(self._trust_home()))
                if self.proxy:
                    kw['proxy'] = {'server': self.proxy}
                self._ctx = self._pw.chromium.launch_persistent_context(str(self.profile), **kw)
        except Exception as exc:  # surface to the constructor
            self._start_error = (self.cdp_state if self.cdp_url else
                                 f'browser_launch_failed:{type(exc).__name__}')
            self._ready.set()
            return
        if not self.allow_local:
            self._ctx.route('**/*', self._guard_route)
        self._ready.set()
        # Startup readiness is independent of tab restoration. Reattach through
        # the worker queue after the control plane is available.
        self._q.put((self._reattach, (), {'done': threading.Event()}))
        while True:
            item = self._q.get()
            if item is None:
                break
            fn, args, box = item
            try:
                box['ok'] = fn(*args)
            except Exception as exc:
                box['err'] = exc
            box['done'].set()
        try:
            if not self.cdp_url:
                self._ctx.close()
            self._pw.stop()
        except Exception:
            pass

    def _trust_home(self):
        """A private HOME whose NSS database trusts only the egress proxy CA. Fails closed if certutil is missing."""
        home = self.dir / 'home'
        db = home / '.pki' / 'nssdb'
        db.mkdir(parents=True, exist_ok=True)
        if not (db / 'cert9.db').exists():
            import subprocess
            try:
                subprocess.run(['certutil', '-N', '-d', f'sql:{db}', '--empty-password'], check=True, timeout=30)
                subprocess.run(['certutil', '-A', '-d', f'sql:{db}', '-t', 'C,,', '-n', 'office-egress-ca',
                                '-i', str(self.ca_pem)], check=True, timeout=30)
            except (OSError, subprocess.SubprocessError) as exc:
                raise BrowserError(f'proxy_ca_trust_failed:{type(exc).__name__}')
        return home

    def _guard_route(self, route):
        # Every request, including redirects and subresources, is checked against the address policy.
        if _local_target(route.request.url):
            route.abort('blockedbyclient')
        else:
            route.continue_()

    def _call(self, fn, *args):
        box = {'done': threading.Event()}
        self._q.put((fn, args, box))
        if not box['done'].wait(120):
            raise BrowserError('browser_call_timeout')
        if 'err' in box:
            e = box['err']
            if isinstance(e, BrowserError):
                raise e
            raise BrowserError(f'browser_op_failed:{type(e).__name__}')
        return box['ok']

    def close(self):
        self._q.put(None)
        self._thread.join(30)

    # ---- state -----------------------------------------------------------
    def _load_contexts(self):
        """Load non-secret context metadata; missing auth is explicit, never inferred."""
        if self.contexts_path.exists():
            try:
                value = json.loads(self.contexts_path.read_text())
                if isinstance(value, dict):
                    return value
            except (OSError, ValueError):
                self._last_error = 'contexts_state_invalid'
        return {
            'omo-research': {'owner': 'omo', 'kind': 'research', 'auth': 'none', 'state': 'ready'},
            'fomo-auth': {'owner': 'omo', 'kind': 'authenticated', 'auth': 'host-managed', 'state': 'unconfigured'},
            'j7-auth': {'owner': 'omo', 'kind': 'authenticated', 'auth': 'host-managed', 'state': 'unconfigured'},
        }

    def _save_contexts(self):
        tmp = self.contexts_path.with_suffix('.tmp')
        safe = {k: {f: v for f, v in m.items() if f not in {'token', 'cookie', 'secret', 'credential_file'}}
                for k, m in self.contexts.items()}
        tmp.write_text(json.dumps(safe, indent=1, sort_keys=True))
        os.replace(tmp, self.contexts_path)

    def _health(self):
        tabs = self._list()
        return {'state': 'ready' if self._ctx else 'down', 'contexts': self._safe_contexts(),
                'tabs': tabs, 'last_error': self._last_error}

    def _safe_contexts(self):
        return [{**{'context': name}, **{k: v for k, v in meta.items()
                if k not in {'token', 'cookie', 'secret', 'credential_file'}}}
                for name, meta in sorted(self.contexts.items())]

    def _load_tabs(self):
        if self.tabs_path.exists():
            return json.loads(self.tabs_path.read_text())
        return {}

    def _receipt(self, op, name, **fields):
        rec = dict(op=op, tab=name, at=self.clock(), **fields)
        with self.receipts_path.open('a') as f:
            f.write(json.dumps(rec, sort_keys=True) + '\n')
        return rec

    def _reattach(self):
        self.tabs = self._load_tabs()
        for name, meta in self.tabs.items():
            url = meta.get('url') or 'about:blank'
            # CDP reconnect keeps Chrome's real pages alive. Reuse a matching
            # page first; only create a page when the browser did not retain it.
            page = next((p for p in self._ctx.pages
                         if not p.is_closed() and (p.url == url or url == 'about:blank')), None)
            page = page or self._ctx.new_page()
            meta['page'] = page
            if url != 'about:blank' and page.url != url:
                try:
                    page.goto(url, wait_until='domcontentloaded', timeout=30000)
                    meta['last_seen'] = self.clock()
                except Exception:
                    meta['last_seen'] = meta.get('last_seen', 0)  # left as stale, not trusted
        self._save_tabs_plain()

    def _save_tabs_plain(self):
        data = {k: {kk: vv for kk, vv in v.items() if kk != 'page'} for k, v in self.tabs.items()}
        tmp = self.tabs_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.replace(tmp, self.tabs_path)

    def _page(self, name):
        meta = self.tabs.get(name)
        if not meta:
            raise BrowserError('tab_unknown')
        return meta['page']

    # ---- operations (worker thread only) -----------------------------------
    def _open_or_reuse(self, name, purpose, task_id=None):
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', name) or name in ('.', '..'):
            raise BrowserError('tab_name_invalid')
        if name not in self.tabs:
            self.tabs[name] = dict(url='about:blank', purpose=str(purpose)[:200], task_id=str(task_id)[:128] if task_id else '',
                                   last_seen=self.clock(), page=self._ctx.new_page(), recovery_attempts=0)
        elif task_id:
            self.tabs[name]['task_id'] = str(task_id)[:128]
        self._save_tabs_plain()
        return self._status(name)

    def _navigate(self, name, url):
        if not url.startswith(('https://', 'http://')):
            raise BrowserError('url_scheme_denied')  # file:// and chrome:// would read host files; web schemes only
        if not self.allow_local and _local_target(url):
            raise BrowserError('address_denied')  # checked on every request too (route below)
        page = self._page(name)
        resp = page.goto(url, wait_until='domcontentloaded', timeout=30000)
        meta = self.tabs[name]
        meta['url'] = page.url
        meta['last_seen'] = self.clock()
        self._save_tabs_plain()
        self._receipt('navigate', name, url=page.url, status=resp.status if resp else None)
        return self._status(name)

    def _screenshot(self, name):
        page = self._page(name)
        data = page.screenshot(full_page=False, timeout=30000)
        digest = hashlib.sha256(data).hexdigest()
        shots = (self.dir / 'shots').resolve()
        path = (shots / f'{name}-{digest[:16]}.png').resolve()
        if path.parent != shots:
            raise BrowserError('tab_name_invalid')
        path.write_bytes(data)
        self.tabs[name]['last_seen'] = self.clock()
        self._save_tabs_plain()
        self._receipt('screenshot', name, path=str(path), sha256=digest)
        return dict(self._status(name), screenshot=str(path), sha256=digest)

    def _act(self, name, kind, selector=None, x=None, y=None, text=None, key=None, dy=None):
        page = self._page(name)
        if kind == 'click':
            if selector:
                label = page.locator(selector).first.evaluate("el => [el.innerText,el.getAttribute('aria-label'),el.getAttribute('name'),el.getAttribute('type')].filter(Boolean).join(' ')")
                if MUTATION_WORDS.search(label or ''): raise BrowserError('financial_action_denied')
                page.click(selector, timeout=10000)
            else:
                page.mouse.click(float(x), float(y))
        elif kind == 'type':
            if selector:
                page.fill(selector, text or '', timeout=10000)
            else:
                page.keyboard.type(text or '')
        elif kind == 'press':
            page.keyboard.press(key or 'Enter')
        elif kind == 'evaluate':
            expression = str(text or '1')
            if MUTATION_WORDS.search(expression): raise BrowserError('financial_action_denied')
            value = page.evaluate(expression)
            self._receipt('evaluate', name, url=page.url, sha256=hashlib.sha256(json.dumps(value, default=str).encode()).hexdigest())
            return dict(self._status(name), value=json.dumps(value, default=str)[:12000])
        elif kind == 'scroll':
            page.mouse.wheel(0, float(dy or 0))
        elif kind == 'hover':
            if not selector: raise BrowserError('selector_required')
            page.hover(selector, timeout=10000)
        elif kind == 'back':
            page.go_back(wait_until='domcontentloaded', timeout=30000)
        elif kind == 'forward':
            page.go_forward(wait_until='domcontentloaded', timeout=30000)
        elif kind == 'reload':
            page.reload(wait_until='domcontentloaded', timeout=30000)
        else:
            raise BrowserError('action_unknown')
        self.tabs[name]['url'] = page.url
        self.tabs[name]['last_seen'] = self.clock()
        self._save_tabs_plain()
        self._receipt(kind, name, selector=selector, url=page.url)
        return self._status(name)

    def _text(self, name, max_chars=12000):
        page = self._page(name)
        text = page.inner_text('body', timeout=10000)
        self.tabs[name]['last_seen'] = self.clock()
        self._save_tabs_plain()
        return dict(self._status(name), text=text[:max_chars], text_length=len(text))

    def _inspect(self, name, kind, selector=None, max_chars=24000):
        page = self._page(name)
        if kind == 'dom':
            value = page.locator('body').evaluate('el => el.outerHTML')
        elif kind == 'accessibility':
            try: value = page.locator('body').aria_snapshot(timeout=10000)
            except Exception: value = page.locator('body').evaluate("el => ({role:el.getAttribute('role'),name:document.title,text:el.innerText})")
        elif kind == 'links':
            value = page.locator('a').evaluate_all("els => els.slice(0,500).map(a => ({text:(a.innerText||'').trim().slice(0,300),href:a.href}))")
        elif kind == 'find':
            if not selector: raise BrowserError('selector_required')
            value = page.get_by_text(selector, exact=False).all_inner_texts()
        else: raise BrowserError('inspect_unknown')
        raw = json.dumps(value, ensure_ascii=False, default=str) if not isinstance(value, str) else value
        raw = raw[:max_chars]
        digest = hashlib.sha256(raw.encode()).hexdigest()
        self.tabs[name]['last_seen'] = self.clock(); self._save_tabs_plain()
        self._receipt('inspect', name, kind=kind, selector=selector, url=page.url, sha256=digest, content_length=len(raw))
        return dict(self._status(name), kind=kind, value=raw, sha256=digest)

    def _status(self, name):
        meta = self.tabs[name]
        page = meta['page']
        state = 'fresh'
        try:
            if page.is_closed():
                state = 'disconnected'
            else:
                # ponytail: no evaluate timeout in Playwright; a hung page blocks the worker. Upgrade: probe in a child thread.
                page.evaluate('() => document.readyState')
        except Exception:
            state = 'disconnected'
        if state == 'fresh' and self.clock() - meta.get('last_seen', 0) > self.stale_s:
            state = 'stale'
        return dict(tab=name, purpose=meta.get('purpose', ''), task_id=meta.get('task_id', ''), url=meta.get('url'), state=state,
                    last_seen=meta.get('last_seen', 0), interruption=meta.get('interruption'))

    def _diagnose(self, name):
        """Classify an interruption from page-visible signals; never returns page secrets."""
        page = self._page(name)
        meta = self.tabs[name]
        try:
            text = page.locator('body').inner_text(timeout=10000)[:24000]
            title = page.title()[:300]
            url = page.url[:1000]
            dom = page.locator('body').evaluate("el => el.outerHTML")[0:24000]
        except Exception:
            meta['interruption'] = {'kind': 'browser_unavailable', 'state': 'blocked', 'retryable': False}
            self._save_tabs_plain()
            return dict(self._status(name), diagnosis=meta['interruption'])
        haystack = '\n'.join((title, url, text, dom))
        matches = [(kind, len(pattern.findall(haystack))) for kind, pattern in CHALLENGE_PATTERNS.items()]
        kind, score = max(matches, key=lambda pair: pair[1])
        if not score:
            diagnosis = {'kind': 'none', 'state': 'clear', 'retryable': True}
        else:
            human = kind == 'captcha' or kind == 'verification'
            diagnosis = {'kind': kind, 'state': 'blocked', 'retryable': kind in ('authentication', 'expired_session', 'rate_limit'),
                         'human_intervention_required': human, 'evidence': {'title': title, 'url': url, 'signals': score}}
        meta['interruption'] = diagnosis
        meta['last_seen'] = self.clock()
        self._save_tabs_plain()
        if diagnosis['state'] == 'blocked':
            shot = self._screenshot(name)
            diagnosis['screenshot'] = shot.get('screenshot')
        self._receipt('diagnose', name, kind=diagnosis['kind'], state=diagnosis['state'], signals=diagnosis.get('evidence', {}).get('signals', 0))
        return dict(self._status(name), diagnosis=diagnosis)

    def _list(self):
        return [self._status(n) for n in sorted(self.tabs)]

    # ---- public (thread-safe) ------------------------------------------------
    def open_or_reuse(self, name, purpose='', task_id=None):
        return self._call(self._open_or_reuse, name, purpose, task_id)

    def open_child_tab(self, child_id, parent, purpose=''):
        """Allocate a research tab whose owner is durable and host-controlled."""
        if not isinstance(child_id, str) or not child_id or not isinstance(parent, str) or not parent:
            raise BrowserError('child_owner_invalid')
        name = 'omo-child-' + child_id
        result = self.open_or_reuse(name, purpose, child_id)
        self._call(lambda: self._set_child_owner(name, child_id, parent))
        return result

    def _set_child_owner(self, name, child_id, parent):
        meta = self.tabs.get(name)
        if not meta:
            raise BrowserError('tab_unknown')
        owner = meta.get('child_owner')
        if owner and owner.get('child_id') != child_id:
            raise BrowserError('child_tab_owner_mismatch')
        meta['child_owner'] = {'child_id': child_id, 'parent': parent}
        self._save_tabs_plain()
        self._receipt('child_open', name, child_id=child_id, parent=parent)
        return self._status(name)

    def release_child_tab(self, child_id):
        name = 'omo-child-' + str(child_id)
        def release():
            meta = self.tabs.get(name)
            if not meta:
                return {'state': 'absent', 'tab': name}
            owner = meta.get('child_owner', {})
            if owner.get('child_id') != child_id:
                raise BrowserError('child_tab_owner_mismatch')
            meta['released'] = True
            meta['state'] = 'stale'
            self._save_tabs_plain()
            self._receipt('child_release', name, child_id=child_id, state='stale')
            return dict(self._status(name), state='stale', released=True)
        return self._call(release)

    def navigate(self, name, url):
        return self._call(self._navigate, name, url)

    def screenshot(self, name):
        return self._call(self._screenshot, name)

    def act(self, name, kind, **kw):
        return self._call(lambda: self._act(name, kind, **kw))

    def text(self, name):
        return self._call(self._text, name)

    def inspect(self, name, kind, selector=None, max_chars=24000):
        return self._call(self._inspect, name, kind, selector, max_chars)

    def diagnose(self, name):
        return self._call(self._diagnose, name)

    def recover(self, name, max_attempts=2):
        def do_recover():
            meta = self.tabs.get(name)
            if not meta: raise BrowserError('tab_unknown')
            current = meta.get('interruption') or self._diagnose(name).get('diagnosis', {})
            if current.get('human_intervention_required'):
                return dict(self._status(name), recovery={'state': 'intervention_required', 'kind': current.get('kind')})
            if not current.get('retryable'):
                return dict(self._status(name), recovery={'state': 'not_retryable', 'kind': current.get('kind', 'none')})
            try: limit = max(0, min(int(max_attempts), 3))
            except (TypeError, ValueError): raise BrowserError('recovery_attempts_invalid')
            if meta.get('recovery_attempts', 0) >= limit:
                return dict(self._status(name), recovery={'state': 'retry_exhausted', 'attempts': meta.get('recovery_attempts', 0)})
            meta['recovery_attempts'] = meta.get('recovery_attempts', 0) + 1
            self._save_tabs_plain(); self._act(name, 'reload')
            result = self._diagnose(name)
            result['recovery'] = {'state': 'cleared' if result['diagnosis']['state'] == 'clear' else 'still_blocked', 'attempts': meta['recovery_attempts']}
            return result
        return self._call(do_recover)

    def list_tabs(self):
        return self._call(self._list)

    def status(self, name):
        return self._call(self._status, name)

    def list_contexts(self):
        return self._call(self._safe_contexts)

    def health(self):
        return self._call(self._health)

    def reconnect(self):
        """Reopen recorded tabs after a browser process loss, retaining the profile."""
        def do_reconnect():
            self._reattach()
            return self._health()
        return self._call(do_reconnect)

    def restore(self):
        """Return durable state without exposing profile paths or authentication material."""
        return self._call(lambda: {'contexts': self._safe_contexts(), 'tabs': self._list()})


class BrowserWorkstation:
    """One host service owning several isolated persistent Chromium profiles."""
    CONTEXTS = ('omo-research', 'fomo-auth', 'j7-auth')

    def __init__(self, state_dir, **kwargs):
        self.dir = Path(state_dir)
        cdp_urls = kwargs.pop('cdp_urls', {})
        # One real Chrome profile owns all authenticated platform tabs. OMO's
        # untrusted research has a separate profile and CDP connection.
        auth = BrowserHost(self.dir / 'omo-authenticated-chrome',
                           cdp_url=cdp_urls.get('omo-authenticated-chrome'), **kwargs)
        research = BrowserHost(self.dir / 'omo-research-chrome',
                               cdp_url=cdp_urls.get('omo-research-chrome'), **kwargs)
        self.contexts = {'fomo-auth': auth, 'j7-auth': auth, 'omo-research': research}

    def _host(self, context='omo-research'):
        if context not in self.contexts:
            raise BrowserError('context_unknown')
        return self.contexts[context]

    def list_contexts(self):
        return [{'context': name, 'owner': 'omo',
                 'kind': 'authenticated' if name.endswith('-auth') else 'research',
                 'auth': 'host-managed' if name.endswith('-auth') else 'none',
                 'state': self._auth_state(name) if name.endswith('-auth') else 'ready'} for name in self.CONTEXTS]

    def _auth_state(self, context):
        """Conservative provider-state check; freshness or HTTP 200 is never enough."""
        host = self._host(context)
        tab = 'fomo-home' if context == 'fomo-auth' else 'j7-home'
        try:
            text = host.text(tab).get('text', '').lower()
        except BrowserError:
            return 'auth_unknown'
        if context == 'fomo-auth':
            if 'login' in text and not any(x in text for x in ('log out', 'logout', 'portfolio', 'wallet')):
                return 'auth_required'
            if any(x in text for x in ('log out', 'logout', 'portfolio', 'wallet', 'account', 'deposit more', 'discover', 'trending tokens')):
                return 'authenticated'
        else:
            if 'login' in text and 'password' in text:
                return 'auth_required'
            if any(x in text for x in ('log out', 'logout', 'dashboard', 'wallets', 'account')):
                return 'authenticated'
        return 'auth_unknown'

    def auth_start(self, provider):
        """Start an allowlisted provider login without returning secrets."""
        if provider not in ('fomo', 'j7'):
            raise BrowserError('provider_unknown')
        context, tab = provider + '-auth', provider + '-home'
        host = self._host(context)
        host.open_or_reuse(tab, 'host-mediated authenticated platform')
        host.navigate(tab, 'https://fomo.family/' if provider == 'fomo' else 'https://j7tracker.io/')
        try:
            host.act(tab, 'click', selector='button:has-text("Login")')
        except BrowserError:
            return {'provider': provider, 'state': 'auth_unknown'}
        state = self._auth_state(context)
        return {'provider': provider, 'state': 'authenticated' if state == 'authenticated' else 'user_action_required',
                **({'reason': 'mfa_or_provider_challenge'} if state != 'authenticated' else {})}

    def auth_status(self, provider):
        if provider not in ('fomo', 'j7'):
            raise BrowserError('provider_unknown')
        return {'provider': provider, 'state': self._auth_state(provider + '-auth')}

    def list_tabs(self, context='omo-research'): return self._host(context).list_tabs()
    def open_or_reuse(self, name, purpose='', task_id=None, context='omo-research'): return self._host(context).open_or_reuse(name, purpose, task_id)
    def navigate(self, name, url, context='omo-research'): return self._host(context).navigate(name, url)
    def screenshot(self, name, context='omo-research'): return self._host(context).screenshot(name)
    def text(self, name, context='omo-research'): return self._host(context).text(name)
    def inspect(self, name, kind, selector=None, max_chars=24000, context='omo-research'): return self._host(context).inspect(name, kind, selector, max_chars)
    def diagnose(self, name, context='omo-research'): return self._host(context).diagnose(name)
    def status(self, name, context='omo-research'): return self._host(context).status(name)
    def act(self, name, kind, context='omo-research', **kw): return self._host(context).act(name, kind, **kw)
    def health(self): return {'state': 'ready', 'contexts': self.list_contexts(),
                              'tabs': {n: h.list_tabs() for n, h in self.contexts.items()}}
    def reconnect(self, context=None):
        selected = self.contexts if context is None else {context: self._host(context)}
        return {'state': 'ready', 'contexts': {n: h.reconnect() for n, h in selected.items()}}
    def restore(self):
        return {'contexts': self.list_contexts(),
                'tabs': {n: h.restore()['tabs'] for n, h in self.contexts.items()}}
    def browser_reconnect(self):
        return {'state': 'reconnected', 'contexts': self.list_contexts()}
    def browser_lifecycle(self):
        return {'state': 'host_owned', 'contexts': self.list_contexts(),
                'profiles': {n: 'host-owned' for n in self.contexts}}
    def close(self):
        for host in self.contexts.values(): host.close()


# ---- loopback control API ------------------------------------------------
def serve(host, token_path, port=0):
    token = secrets.token_urlsafe(32)
    Path(token_path).write_text(token)
    os.chmod(token_path, 0o600)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, doc):
            body = json.dumps(doc).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not hmac.compare_digest(self.headers.get('X-Browser-Token', ''), token):
                return self._send(403, dict(error='forbidden'))
            n = int(self.headers.get('Content-Length', 0) or 0)
            if n > 65536:
                return self._send(413, dict(error='too_large'))
            try:
                req = json.loads(self.rfile.read(n) or b'{}')
                op = req.pop('op')
                context = req.pop('context', 'omo-research')
                name = req.pop('tab', None)
                multi = isinstance(host, BrowserWorkstation)
                if op == 'list':
                    out = host.list_tabs(context) if multi else host.list_tabs()
                elif op == 'contexts':
                    out = host.list_contexts()
                elif op == 'health':
                    out = host.health()
                elif op == 'reconnect':
                    out = host.reconnect(context if multi and context != 'omo-research' else None) if multi else host.reconnect()
                elif op == 'restore':
                    out = host.restore()
                elif op == 'auth_start':
                    out = host.auth_start(req.get('provider'))
                elif op == 'auth_status':
                    out = host.auth_status(req.get('provider'))
                elif op == 'diagnose':
                    out = host.diagnose(name, context) if multi else host.diagnose(name)
                elif op == 'recover':
                    out = host.recover(name, req.get('max_attempts', 2), context) if multi else host.recover(name, req.get('max_attempts', 2))
                elif op == 'browser_reconnect':
                    out = host.browser_reconnect()
                elif op == 'browser_lifecycle':
                    out = host.browser_lifecycle()
                elif op == 'open':
                    out = host.open_or_reuse(name, req.get('purpose', ''), req.get('task_id'), context) if multi else host.open_or_reuse(name, req.get('purpose', ''), req.get('task_id'))
                elif op == 'navigate':
                    out = host.navigate(name, req['url'], context) if multi else host.navigate(name, req['url'])
                elif op == 'screenshot':
                    out = host.screenshot(name, context) if multi else host.screenshot(name)
                elif op == 'text':
                    out = host.text(name, context) if multi else host.text(name)
                elif op in ('click', 'type', 'press', 'scroll', 'hover', 'back', 'forward', 'reload', 'evaluate'):
                    args = {k: req[k] for k in ('selector', 'x', 'y', 'text', 'key', 'dy') if k in req}
                    out = host.act(name, op, context=context, **args) if multi else host.act(name, op, **args)
                elif op in ('dom', 'accessibility', 'links', 'find'):
                    out = host.inspect(name, op, req.get('selector'), int(req.get('max_chars', 24000)), context) if multi else host.inspect(name, op, req.get('selector'), int(req.get('max_chars', 24000)))
                else:
                    return self._send(400, dict(error='op_unknown'))
                return self._send(200, out)
            except BrowserError as exc:
                return self._send(409, dict(error=str(exc)))
            except Exception as exc:
                return self._send(400, dict(error=f'bad_request:{type(exc).__name__}'))

    srv = ThreadingHTTPServer(('127.0.0.1', port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main(argv=None):
    import sys
    state = Path((argv or sys.argv[1:] or ['run/browser'])[0])
    host = BrowserWorkstation(state, ca_pem=os.environ.get('OFFICE_BROWSER_CA'), headless=False,
                              executable_path=os.environ.get('OFFICE_BROWSER_CHROME', '/opt/google/chrome/chrome'),
                              cdp_urls={'omo-authenticated-chrome': os.environ.get('OFFICE_BROWSER_CDP_AUTH'),
                                        'omo-research-chrome': os.environ.get('OFFICE_BROWSER_CDP_RESEARCH')})
    srv = serve(host, state / 'token', port=int(os.environ.get('OFFICE_BROWSER_PORT', '8766')))
    print(json.dumps(dict(event='browser_host_up', port=srv.server_address[1],
                          contexts=len(host.contexts))), flush=True)
    try:
        threading.Event().wait()
    finally:
        srv.shutdown()
        host.close()


if __name__ == '__main__':
    main()
