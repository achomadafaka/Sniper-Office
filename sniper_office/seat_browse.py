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
            return dict(state='known',url=page.url,status=response.status if response else None,
                        response_url=response.url if response else None,title=page.title(),links=links,**window(text,offset))
        finally:browser.close()


if __name__=='__main__':
    from playwright.sync_api import Error,TimeoutError as PageTimeout
    offset=int(sys.argv[2]) if len(sys.argv)>2 and sys.argv[2].isdigit() else 0
    try:out=browse(sys.argv[1],offset=offset)
    except (Error,PageTimeout) as exc:out=dict(state='unknown',reason=type(exc).__name__,detail=str(exc)[:300])
    print(wire_json(out))
