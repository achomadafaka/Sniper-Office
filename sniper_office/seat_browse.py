"""Runs in the tool sandbox: one page in headless Chromium through the seat proxy. Prints JSON. Page text is hostile data.

The proxy ends TLS and verifies the origin itself, so Chromium's own check of the proxy's certificate is off. No profile survives the call."""
import json
import os
import subprocess
import sys

PROXY='http://127.0.0.1:3128'
MAX_TEXT=12000
MAX_LINKS=40
MAX_WIRE=16384  # the host shell output limit
SKIP_TYPES=frozenset(("image","media","font"))
SETTLE_MS=8000   # wait for a client-rendered page to fetch its data
RELEASE='/opt/release/sniper_office/'
NODE='/opt/runtime/node/bin/node'
PROXY_REFUSALS=frozenset((
    'request_denied','request_framing','denied_host_mismatch','denied_non_http','denied_funded_lane',
    'denied_not_allowed','denied_rate','denied_ip_literal','denied_sni_mismatch','denied_read_only_host',
    'response_too_large','url_denied','address_denied','dns_denied','search_config_unknown',
    'search_store_unknown','search_clock_unknown','budget_exhausted','search_stopped','search_paced',
    'quote_pace_unavailable','quote_provider_stop','quote_paced',
))


def window(text,offset=0):
    """One MAX_TEXT slice of the page text from offset (a character index), and where the next slice starts (None at the end)."""
    offset=max(0,int(offset))
    part=text[offset:offset+MAX_TEXT]
    nxt=offset+len(part)
    return dict(text=part,offset=offset,text_length=len(text),next_offset=nxt if nxt<len(text) else None,truncated=nxt<len(text))


def wire_json(doc):
    text=json.dumps(doc)
    if 'response_url' in doc and len(text)+1>=MAX_WIRE:
        return json.dumps({key:value for key,value in doc.items() if key!='response_url'})
    return text


def browse(url,offset=0,backend='playwright'):
    if backend=='patchright':
        from patchright.sync_api import sync_playwright
    elif backend=='puppeteer':
        raise ValueError('node_backend_requires_launcher')
    else:
        from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=True,proxy={'server':PROXY},
                                  args=['--ignore-certificate-errors','--no-sandbox','--disable-dev-shm-usage','--disable-quic','--no-first-run','--disable-background-networking'])
        try:
            page=browser.new_context(ignore_https_errors=True,accept_downloads=False).new_page()
            # Text only: skipping images, media and fonts keeps a page load under the proxy's per-host rate.
            page.route('**/*',lambda route:route.abort() if route.request.resource_type in SKIP_TYPES else route.continue_())
            response=page.goto(url,wait_until='domcontentloaded',timeout=30000)
            try:page.wait_for_load_state('networkidle',timeout=SETTLE_MS)
            except Exception:pass   # a page that keeps polling never idles; read what rendered
            page.wait_for_timeout(500)
            text=page.inner_text('body')
            links=page.eval_on_selector_all('a[href]','els=>els.map(e=>e.href)')[:MAX_LINKS]
            doc=dict(state='known',url=page.url,status=response.status if response else None,
                     response_url=response.url if response else None,title=page.title(),links=links,**window(text,offset))
            if response and response.status==403:
                refusal=response.headers.get('x-office-refusal','')
                if len(refusal)<=64 and refusal in PROXY_REFUSALS:
                    doc['proxy_refusal']=refusal
            return doc
        finally:browser.close()


def capture_json(url):
    """One bounded response through the same TLS-verifying proxy, with a fresh cookie jar."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        request=p.request.new_context(proxy={'server':PROXY},ignore_https_errors=True,user_agent='Sniper-Office')
        try:
            response=request.get(url,max_redirects=0,timeout=30000,headers={'Accept':'application/json'})
            raw=response.body() if 200<=response.status<=299 else b''
            if len(raw)>MAX_WIRE:
                return dict(state='unknown',reason='response_too_large')
            doc=dict(state='known',url=response.url,response_url=response.url,status=response.status,text=raw.decode('utf-8'))
            if response.status==403:
                refusal=getattr(response,'headers',{}).get('x-office-refusal','')
                if len(refusal)<=64 and refusal in PROXY_REFUSALS:doc['proxy_refusal']=refusal
            return doc
        finally:request.dispose()


def browse_puppeteer(url,offset=0):
    chromium=next((str(p) for p in __import__('pathlib').Path('/opt/runtime/browsers').rglob('*') if p.is_file() and os.access(p,os.X_OK)),None)
    if chromium is None:raise ValueError('chromium_missing')
    done=subprocess.run([NODE,RELEASE+'browser_node.cjs',url,str(offset)],capture_output=True,text=True,timeout=45,check=True,
                        env=dict(os.environ,NODE_EXTRA_CA_CERTS='/opt/ca.pem',OFFICE_CHROMIUM=chromium,NODE_PATH='/opt/runtime/node/node_modules'))
    return json.loads(done.stdout)


if __name__=='__main__':
    from playwright.sync_api import Error,TimeoutError as PageTimeout
    offset=int(sys.argv[2]) if len(sys.argv)>2 and sys.argv[2].isdigit() else 0
    raw='--capture-json' in sys.argv[3:]
    backend=next((x.split('=',1)[1] for x in sys.argv[3:] if x.startswith('--backend=')),'playwright')
    try:out=capture_json(sys.argv[1]) if raw else (browse_puppeteer(sys.argv[1],offset) if backend=='puppeteer' else browse(sys.argv[1],offset,backend))
    except (Error,PageTimeout,UnicodeError) as exc:out=dict(state='unknown',reason=type(exc).__name__,detail=str(exc)[:300])
    rendered=json.dumps(out,ensure_ascii=False) if raw else wire_json(out)
    if raw and len(rendered.encode('utf-8'))+1>MAX_WIRE:
        rendered=json.dumps(dict(state='unknown',reason='response_too_large'))
    print(rendered)
