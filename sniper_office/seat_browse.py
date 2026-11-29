"""Runs in the tool sandbox: one page in headless Chromium through the seat proxy. Prints JSON. Page text is hostile data.

The proxy ends TLS and verifies the origin itself, so Chromium's own check of the proxy's certificate is off. No profile survives the call."""
import json
import sys

PROXY='http://127.0.0.1:3128'
MAX_TEXT=12000
MAX_LINKS=40
MAX_WIRE=16384  # the host shell output limit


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


def browse(url,offset=0):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=True,proxy={'server':PROXY},
                                  args=['--ignore-certificate-errors','--no-sandbox','--disable-dev-shm-usage','--disable-quic','--no-first-run','--disable-background-networking'])
        try:
            page=browser.new_context(ignore_https_errors=True,accept_downloads=False).new_page()
            response=page.goto(url,wait_until='domcontentloaded',timeout=30000)
            page.wait_for_timeout(1500)
            text=page.inner_text('body')
            links=page.eval_on_selector_all('a[href]','els=>els.map(e=>e.href)')[:MAX_LINKS]
            doc=dict(state='known',url=page.url,status=response.status if response else None,
                     response_url=response.url if response else None,title=page.title(),links=links,**window(text,offset))
            if response and response.status==403 and (refusal:=response.headers.get('x-office-refusal')):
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
            return dict(state='known',url=response.url,response_url=response.url,status=response.status,text=raw.decode('utf-8'))
        finally:request.dispose()


if __name__=='__main__':
    from playwright.sync_api import Error,TimeoutError as PageTimeout
    offset=int(sys.argv[2]) if len(sys.argv)>2 and sys.argv[2].isdigit() else 0
    raw=len(sys.argv)>3 and sys.argv[3]=='--capture-json'
    try:out=capture_json(sys.argv[1]) if raw else browse(sys.argv[1],offset=offset)
    except (Error,PageTimeout,UnicodeError) as exc:out=dict(state='unknown',reason=type(exc).__name__,detail=str(exc)[:300])
    rendered=json.dumps(out,ensure_ascii=False) if raw else wire_json(out)
    if raw and len(rendered.encode('utf-8'))+1>MAX_WIRE:
        rendered=json.dumps(dict(state='unknown',reason='response_too_large'))
    print(rendered)
