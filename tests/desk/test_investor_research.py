import hashlib
import json
import sqlite3
from contextlib import closing, nullcontext
import sys
from types import SimpleNamespace

import pytest

from sniper_office import plugins, seat_browse
from sniper_office.desk import invest_research as research
from sniper_office.desk import paper as P
from sniper_office.seat_tools import MAX_OUTPUT, RELEASE, SANDBOX_PYTHON
from sniper_office.services import invest_receipts as R, invest_run_audit as audit
from test_desk_plugin import NOW, call, seat


MINT_A = '0x' + '11' * 20
MINT_B = '0x' + '22' * 20
POOL_B = '0x' + '33' * 20
SOL = 'So11111111111111111111111111111111111111112'
SOL_B = '7VF1tPyTR1KcAiN2XxZVzTGd5nt84G3FkcGwVzpVHpST'
SITE = 'https://harbor.example'
PUMP_MINT = '2qEHjDLDLbuBgRYvsxhc5D6uDWAivNFZGan56P1tpump'
PUMP_PAGE = 'https://pump.fun/coin/' + PUMP_MINT


def configured(tmp_path, monkeypatch, *, role=P.INVEST_ROLE, book=P.INVEST_BOOK):
    cfg = dict(role=role, ledger_epoch=book, omo_pipeline_db=str(tmp_path / 'journal.sqlite'))
    tools = seat(tmp_path, monkeypatch, role=role, cfg=cfg, groups=['invest'])
    host = plugins.Host(cfg)
    research.register(host)
    tools.extra.update(host.tools)
    monkeypatch.setattr(research, '_read_invest_provider', lambda *_: (None, 'provider_read_unavailable'))
    return tools, host


def load_receipt(tools, result):
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as conn:
        return R.get(conn, [result['receipt_id']])[result['receipt_id']]


def browser_page(final_url, *, status=200, response_url=None, text=None):
    return P.out(dict(state='known', status=status, url=final_url, response_url=response_url or final_url,
                      title='Demo', links=[], text=text or f'Harbor demo for BSC token {MINT_B}.'))


def test_market_scope_from_returned_pair_not_caller_subject(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    seen = []

    def provider(*, clock, **request):
        seen.append(request)
        return dict(pair=POOL_B, reserves=dict(base_token=MINT_B, quote_token=MINT_A), price_usd=.014,
                    listed_links=[dict(kind='website', url='https://public.example/token-b')]), NOW - 11, None

    monkeypatch.setattr(research.market.M, 'read_pair', provider)
    error, result = call(tools, 'market_data', pool=POOL_B, chain='bsc', subject=MINT_A)
    assert not error and seen == [dict(mint=None, pool=POOL_B, chain='bsc')]
    receipt = load_receipt(tools, result)
    assert (receipt['kind'], receipt['publisher'], receipt['network'], receipt['mint']) == ('market', 'dexscreener', 'bsc', MINT_B)
    assert receipt['caller_subject'] == MINT_A
    assert receipt['structured']['pool'] == POOL_B
    assert (receipt['observed_at'], receipt['observed_basis']) == (NOW - 11, 'measured')
    assert R.about(receipt, dict(network='bsc', mint=MINT_A)) == 'other'
    assert R.about(receipt, dict(network='bsc', mint=MINT_B)) == 'coin'
    assert R.market_link_paths(receipt, dict(network='bsc', mint=MINT_A)) == set()
    assert R.market_link_paths(receipt, dict(network='bsc', mint=MINT_B)) == {('public.example', '/token-b')}


@pytest.mark.parametrize('request_pool', [False, True])
def test_market_receipt_uses_corrected_post_fetch_time(tmp_path, monkeypatch, request_pool):
    tools, _ = configured(tmp_path, monkeypatch)
    (tmp_path / 'clock.json').write_text(json.dumps(dict(offset_s=.375, at=NOW - 1)))
    host_now = NOW - 1

    def get(_url):
        nonlocal host_now
        host_now = NOW
        return dict(pairs=[dict(chainId='bsc', pairAddress=POOL_B, baseToken=dict(address=MINT_B))]), None

    monkeypatch.setattr(tools, 'clock', lambda: host_now)
    monkeypatch.setattr(research.market.M, 'net', lambda: SimpleNamespace(get=get))
    monkeypatch.setattr(research.market.M, 'time', SimpleNamespace(time=lambda: host_now))
    args = dict(mint=MINT_B, pool=POOL_B if request_pool else None, chain='bsc')

    public, error = research._response(research.market.market_data(tools, **args))
    assert not error
    assert public['fetched_at'] == NOW

    host_now = NOW - 1
    error, result = call(tools, 'market_data', **args)
    assert not error
    receipt = load_receipt(tools, result)
    corrected = NOW - .375
    assert result['result']['fetched_at'] == receipt['observed_at'] == receipt['retrieved_at'] == corrected
    assert R._current_market_anchor(receipt, corrected + 86400)
    assert not R._current_market_anchor(receipt, corrected + 86400.001)


@pytest.mark.parametrize('after_fetch, reason', [(NOW - .125, 'clock_regressed'), (None, 'clock_unavailable')])
def test_market_receipt_refuses_bad_clock_after_fetch(tmp_path, monkeypatch, after_fetch, reason):
    tools, _ = configured(tmp_path, monkeypatch)
    (tmp_path / 'clock.json').write_text(json.dumps(dict(offset_s=0., at=NOW - 1)))
    readings = None

    def get(_url):
        nonlocal readings
        readings = iter([NOW if after_fetch is not None else None])
        return dict(pairs=[dict(chainId='bsc', pairAddress=POOL_B, baseToken=dict(address=MINT_B))]), None

    monkeypatch.setattr(tools, 'clock', lambda: NOW if readings is None else next(readings, after_fetch))
    monkeypatch.setattr(research.market.M, 'net', lambda: SimpleNamespace(get=get))
    monkeypatch.setattr(research.market.M, 'time', SimpleNamespace(time=lambda: NOW))
    error, result = call(tools, 'market_data', mint=MINT_B, chain='bsc')
    assert error and result['receipt_id'] is None
    assert result['result']['reason'] == reason
    assert not (tmp_path / 'journal.sqlite').exists()


@pytest.mark.parametrize('status, classification', [
    (302, 'redirect'), (401, 'client_error'), (404, 'client_error'), (503, 'server_error'), (None, 'status_unknown'),
])
def test_browse_status_classification(tmp_path, monkeypatch, status, classification):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(tools, '_browse', lambda url, offset=0: browser_page(url, status=status))
    _, result = call(tools, 'browse', url=SITE + '/deny')
    assert result['receipt_id'] is None and result['http_class'] == classification
    assert not tmp_path.joinpath('journal.sqlite').exists()


@pytest.mark.parametrize('status,text', [(403, 'Access forbidden'), (200, 'Please enable JavaScript to continue.')])
def test_jina_fallback_records_third_party_render_and_strips_query(tmp_path, monkeypatch, status, text):
    tools, _ = configured(tmp_path, monkeypatch)
    target = SITE + '/docs'
    original = target + '?utm_campaign=public&session=private#fragment'
    monkeypatch.setattr(tools, '_browse', lambda url, offset=0: browser_page(url, status=status, text=text))
    seen = []

    def capture(_tools, url, _deadline, pace):
        seen.append((url, pace))
        return {'code': 200, 'data': {'url': target, 'finalUrl': target, 'httpStatus': 200,
                                      'title': 'Documentation', 'content': 'The public documentation is available.'}}, None

    monkeypatch.setattr(research, '_read_invest_provider', capture)
    error, reply = call(tools, 'browse', url=original)
    reader = 'https://r.jina.ai/' + target
    assert not error and seen == [(reader, 4)]
    receipt = load_receipt(tools, reply)
    assert (receipt['kind'], receipt['source_url'], receipt['requested_url']) == ('third_party_render', reader, target)
    assert R.source_type(receipt, dict(network='bsc', mint=MINT_B)) == 'secondary'
    assert receipt['observed_at'] is None and reply['result']['rendered_url'] == target
    assert 'private' not in json.dumps(receipt)


def test_jina_never_retries_a_proxy_refusal_or_accepts_a_changed_target(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    target = SITE + '/docs'
    page = dict(state='known', status=403, url=target, response_url=target, proxy_refusal='denied_funded_lane')
    monkeypatch.setattr(tools, '_browse', lambda *_args, **_kw: P.out(page))
    monkeypatch.setattr(research, '_read_invest_provider', lambda *_: pytest.fail('proxy refusal must not be retried'))
    assert call(tools, 'browse', url=target)[0]
    del page['proxy_refusal']
    target = SITE + '/different-doc'
    page.update(url=target, response_url=target)
    monkeypatch.setattr(research, '_read_invest_provider', lambda *_: (
        {'code': 200, 'data': {'url': target, 'finalUrl': 'https://elsewhere.example/', 'httpStatus': 200,
                               'content':'Unverified page.'}}, None))
    error, reply = call(tools, 'browse', url=target)
    assert error and reply['receipt_id'] is None and reply['result']['status'] == 403


def test_browse_stops_an_origin_after_429_but_other_origins_still_work(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    attempted = []

    def browse(url, offset=0):
        attempted.append(url)
        return browser_page(url, status=429 if url == SITE + '/limited' else 200)

    monkeypatch.setattr(tools, '_browse', browse)
    monkeypatch.setattr(research, '_read_invest_provider', lambda *_: pytest.fail('origin 429 reached the renderer'))
    assert call(tools, 'browse', url=SITE + '/limited')[1]['result']['status'] == 429
    error, stopped = call(tools, 'browse', url=SITE + '/another')
    assert error and stopped['result']['reason'] == 'browser_origin_rate_limited'
    other = 'https://another.example/'
    assert not call(tools, 'browse', url=other)[0]
    assert attempted == [SITE + '/limited', other]


@pytest.mark.parametrize('status', [403, 404])
def test_browse_remembers_terminal_urls_after_permitted_readers(tmp_path, monkeypatch, status):
    tools, _ = configured(tmp_path, monkeypatch)
    attempted = []

    def browse(url, offset=0):
        attempted.append(url)
        return browser_page(url, status=status if url == SITE + '/blocked' else 200)

    monkeypatch.setattr(tools, '_browse', browse)
    blocked = SITE + '/blocked'
    assert call(tools, 'browse', url=blocked)[1]['result']['status'] == status
    error, stopped = call(tools, 'browse', url=blocked + '#same-page')
    assert error and stopped['result']['reason'] == 'browser_url_refused_this_wake'
    assert not call(tools, 'browse', url=SITE + '/readable')[0]
    assert attempted == [blocked, SITE + '/readable']


def test_browse_types_chromium_tunnel_failure_and_remembers_the_url(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    url = 'https://missing.example/'
    monkeypatch.setattr(tools, '_browse', lambda *_args, **_kw: P.out(dict(
        state='unknown', reason='Error', detail=f'Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at {url}'), True))
    error, reply = call(tools, 'browse', url=url)
    assert error and reply['result']['reason'] == 'browser_tunnel_unavailable'
    assert audit._outcome('browse', P.out(reply, error))[0]['reason'] == 'browser_tunnel_unavailable'
    monkeypatch.setattr(tools, '_browse', lambda *_args, **_kw: pytest.fail('same failed tunnel retried'))
    assert call(tools, 'browse', url=url)[1]['result']['reason'] == 'browser_url_refused_this_wake'


@pytest.mark.parametrize('status, next_url, reason', [
    (404, 'https://twitter.com/harbor?source=link', 'browser_url_refused_this_wake'),
    (429, 'https://x.com/another', 'browser_origin_rate_limited'),
])
def test_fx_profile_failure_stops_another_request_to_the_reader(tmp_path, monkeypatch, status, next_url, reason):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(tools, '_browse', lambda *_args, **_kw: pytest.fail('public X page tried'))
    monkeypatch.setattr(tools, '_browse_json', lambda url: browser_page(url, text=json.dumps(dict(code=status))))
    assert call(tools, 'browse', url='https://x.com/Harbor')[1]['result']['status'] == status
    monkeypatch.setattr(tools, '_browse_json', lambda _url: pytest.fail('failed FxTwitter request retried'))
    error, reply = call(tools, 'browse', url=next_url)
    assert error and reply['result']['reason'] == reason


@pytest.mark.parametrize('host', ['r.jina.ai', 'jina.ai', 'r.jina.ai.', 'translate.jina.ai'])
def test_direct_jina_browse_never_reaches_chromium(tmp_path, monkeypatch, host):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(tools, '_browse', lambda *_a, **_kw: pytest.fail('direct renderer reached Chromium'))
    error, reply = call(tools, 'browse', url=f'https://{host}/https://example.com/')
    assert error and reply['result']['reason'] == 'direct_reader_refused'


def test_final_jina_redirect_never_becomes_a_web_receipt(tmp_path,monkeypatch):
    tools,_=configured(tmp_path,monkeypatch)
    final='https://r.jina.ai/https://other.example/'
    monkeypatch.setattr(tools,'_browse',lambda *_args,**_kwargs:browser_page(final))
    error,reply=call(tools,'browse',url=SITE+'/redirect')
    assert error and reply['receipt_id'] is None and reply['result']['reason']=='direct_reader_refused'
    assert not tmp_path.joinpath('journal.sqlite').exists()


@pytest.mark.parametrize('status,redirect', [(404, False), (410, False), (403, True)])
def test_reader_does_not_follow_redirected_or_missing_origin(tmp_path, monkeypatch, status, redirect):
    tools, _ = configured(tmp_path, monkeypatch)
    target = SITE + '/original'
    monkeypatch.setattr(tools, '_browse', lambda *a, **kw: browser_page(SITE + '/elsewhere' if redirect else target, status=status))
    monkeypatch.setattr(research, '_read_invest_provider', lambda *_: pytest.fail('origin must not be rendered'))
    error, reply = call(tools, 'browse', url=target)
    assert error and reply['result']['status'] == status


def test_browse_uses_final_document_url_and_its_status(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    final_url = 'https://docs.example/settlement#about'
    content = f'Harbor runs on BSC. Exact token address {MINT_B}.'
    monkeypatch.setattr(tools, '_browse', lambda url, offset=0: browser_page(
        final_url, response_url='https://docs.example/settlement', text=content))
    requested = SITE + '/redirect'
    error, result = call(tools, 'browse', url=requested, offset=17, subject=MINT_A)
    assert not error
    receipt = load_receipt(tools, result)
    assert (receipt['requested_url'], receipt['source_url'], receipt['http_status']) == (requested, final_url, 200)
    assert (receipt['network'], receipt['mint'], receipt['entities']) == (None, None, [MINT_B])
    assert receipt['sha256'] == hashlib.sha256(content.encode()).hexdigest()
    assert receipt['query']['offset'] == 17
    assert receipt['observed_at'] is None and receipt['observed_basis'] == 'unknown'

    monkeypatch.setattr(tools, '_browse', lambda url, offset=0: browser_page(final_url, response_url=requested))
    _, invalid = call(tools, 'browse', url=requested)
    assert invalid['receipt_id'] is None and invalid['http_class'] == 'status_unknown'


@pytest.mark.parametrize('host', ['x.com', 'www.twitter.com', 'mobile.x.com', 'fxtwitter.com', 'www.vxtwitter.com'])
@pytest.mark.parametrize('created_at, timestamp, observed', [
    ('Mon Nov 30 20:10:00 +0000 2026', 1796069400, 1796069400),
    ('Mon Nov 30 20:10:00 +0000 2026', 1796069401, None),
    ('Mon Nov 30 20:10:00 +0000 2026', None, None),
    ('2023-11-13', None, None),
    (None, 1796069400, 1796069400),
    (None, NOW+10, None),
    (None, True, None),
])
def test_x_status_browse_records_actual_response_and_structures_post(tmp_path, monkeypatch, host, created_at, timestamp, observed):
    tools, _ = configured(tmp_path, monkeypatch)
    url = f'https://{host}/Harbor/status/123?s=20#linked'
    target = 'https://api.fxtwitter.com/Harbor/status/123'
    text = f'Harbor ship update for BSC token {MINT_B}.'
    tweet = dict(id='123', text=text, created_at=created_at, author=dict(screen_name='Harbor', name='Harbor Labs'),
                 quote=dict(text='Quoted release.'), reply=dict(text='Parent announcement.'),
                 media=dict(all=[dict(alt_text='Screenshot of the release.')]), likes=0, retweets=12, views=901)
    if timestamp is not None:
        tweet['created_timestamp'] = timestamp
    raw = json.dumps(dict(code=200, tweet=tweet), indent=1)
    visits = []

    def fetch(address, offset=0, *, capture_json=False):
        visits.append((address, offset, capture_json))
        return browser_page(target, text=raw) if capture_json else browser_page(url, status=403, text='Forbidden')

    monkeypatch.setattr(tools, '_browse', fetch)
    monkeypatch.setattr(tools, '_browse_json', lambda address: fetch(address, capture_json=True))
    error, response = call(tools, 'browse', url=url)
    assert not error and visits == [(target, 0, True)]
    post = dict(original_url=url, post_text=text, author_handle='Harbor', author_name='Harbor Labs',
                created_at=created_at, quoted_text='Quoted release.', replied_text='Parent announcement.',
                media_alt_text=['Screenshot of the release.'], likes=0, reposts=12, views=901)
    assert response['result'] == dict(state='known', url=target, status=200, **post)
    receipt = load_receipt(tools, response)
    assert (receipt['source_url'], receipt['requested_url'], receipt['http_status']) == (target, url, 200)
    assert receipt['sha256'] == hashlib.sha256(raw.encode()).hexdigest()
    assert receipt['entities'] == [MINT_B]
    saved = dict(receipt['structured'])
    assert len(saved.pop('fx_capture_sha256')) == 64
    if type(timestamp) is int:
        assert saved.pop('created_timestamp') == timestamp
    assert saved == dict(url=target, response_url=target, status=200, **post)
    assert (receipt['observed_at'], receipt['observed_basis']) == (observed, 'published' if observed else 'unknown')
    identity = dict(network='bsc', mint=MINT_B, site='https://api.fxtwitter.com/Harbor')
    assert R.source_type(receipt, identity, verified_paths={('api.fxtwitter.com', '/Harbor')}) == 'secondary'


def test_x_profile_uses_public_profile_and_no_publisher_witness(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    url = 'https://x.com/Harbor'
    target = 'https://api.fxtwitter.com/2/profile/Harbor'
    raw = json.dumps(dict(code=200, user=dict(screen_name='harbor', name='Harbor Labs',
                                            description=f'Harbor on BSC. Token address {MINT_B}.')))
    visits = []

    def fetch(address, offset=0, *, capture_json=False):
        visits.append((address, capture_json))
        return browser_page(target if capture_json else url, text=raw if capture_json else 'Sign in to continue')

    monkeypatch.setattr(tools, '_browse', fetch)
    monkeypatch.setattr(tools, '_browse_json', lambda address: fetch(address, capture_json=True))
    error, response = call(tools, 'browse', url=url)
    assert not error and visits == [(target, True)]
    receipt = load_receipt(tools, response)
    assert receipt['structured']['original_url'] == url and receipt['source_url'] == target
    assert receipt['structured']['bio'] == response['result']['bio'] == f'Harbor on BSC. Token address {MINT_B}.'
    assert response['result']['author_handle'] == 'harbor'
    assert receipt['observed_at'] is None
    assert R._official_path(R._url(target)) is None


def test_x_canonical_post_url_reads_public_status_by_id(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    requested = 'https://x.com/i/web/status/123'
    target = 'https://api.fxtwitter.com/2/status/123'
    monkeypatch.setattr(tools, '_browse', lambda *args, **kw: pytest.fail('X web page was requested'))
    raw = json.dumps(dict(code=200, status=dict(id='123', text='An exact post.',
                                                author=dict(screen_name='Harbor', name='Harbor Labs'))))
    monkeypatch.setattr(tools, '_browse_json', lambda url: browser_page(url, text=raw))
    error, response = call(tools, 'browse', url=requested)
    assert not error and response['result']['url'] == target
    assert load_receipt(tools, response)['requested_url'] == requested


def test_large_fx_post_keeps_verifiable_full_text_and_raw_digest_without_the_response_body(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    url = 'https://x.com/Harbor/status/123'
    target = 'https://api.fxtwitter.com/Harbor/status/123'
    post = f'Harbor on BSC at {MINT_B}. ' + 'a'*8100 + ' End of the captured post.'
    raw = json.dumps(dict(code=200, tweet=dict(id='123', text=post, author=dict(screen_name='Harbor', name='Harbor'))))
    monkeypatch.setattr(tools, '_browse', lambda url, offset=0: browser_page(url, status=403))
    monkeypatch.setattr(tools, '_browse_json', lambda url: browser_page(url, text=raw))
    error, response = call(tools, 'browse', url=url)
    assert not error
    receipt = load_receipt(tools, response)
    assert 'text' not in receipt['structured'] and receipt['structured']['post_text'] == post
    assert receipt['sha256'] == hashlib.sha256(raw.encode()).hexdigest()
    scope = dict(actor_id=tools.actor, identity=dict(network='bsc', mint=MINT_B, name='Harbor'), through=NOW)
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as conn:
        assert list(R.prior_coin_receipts(conn, **scope)) == [(receipt['id'], NOW, receipt['sha256'], post)]
        conn.execute('DROP TRIGGER invest_receipts_immutable_update')
        conn.execute("UPDATE invest_receipts SET structured=json_set(structured,'$.post_text',?)", (post+' Different tail.',))
        with pytest.raises(R.ExitHistoryUnverifiable):
            list(R.prior_coin_receipts(conn, **scope))


@pytest.mark.parametrize('control', ['\t', '\r', '\n'])
def test_browse_refuses_raw_url_controls_before_fetch_or_receipt(tmp_path, monkeypatch, control):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(tools, '_browse', lambda *_a, **_kw: pytest.fail('URL with controls reached browse'))
    error, response = call(tools, 'browse', url=f'https://x.com/Har{control}bor/status/123')
    assert error and response['result']['reason'] == 'https_url_and_offset_required'
    assert not tmp_path.joinpath('journal.sqlite').exists()


@pytest.mark.parametrize('status, refusal', [(403, 'denied_funded_lane'), (403, 'denied_rate'), (429, None)])
def test_x_reader_does_not_retry_after_proxy_refusal_or_rate_limit(tmp_path, monkeypatch, status, refusal):
    tools, _ = configured(tmp_path, monkeypatch)
    url = 'https://x.com/Harbor/status/123'
    target = 'https://api.fxtwitter.com/Harbor/status/123'
    page = dict(state='known', status=status, url=target, response_url=target, text='')
    if refusal:
        page['proxy_refusal'] = refusal
    visits = []

    def fetch(address, offset=0, *, capture_json=False):
        visits.append(address)
        return P.out(page)

    monkeypatch.setattr(tools, '_browse', fetch)
    monkeypatch.setattr(tools, '_browse_json', lambda address: fetch(address, capture_json=True))
    error, response = call(tools, 'browse', url=url)
    assert error and response['result']['status'] == status
    assert response['result']['reason'] == 'x_reader_unavailable'
    assert visits == [target]


@pytest.mark.parametrize('host, body, status', [
    ('api.fxtwitter.com', '<html>Bad gateway</html>', 200),
    ('api.fxtwitter.com', '{"code": 429}', 429),
    ('api.fxtwitter.com', '{"code":200,"tweet":{"id":"456"}}', 200),
    ('mirror.example', '{"code":200,"tweet":{"id":"123"}}', 200),
    ('api.fxtwitter.com', '{"code":403}', 403),
])
def test_fx_failure_reports_actual_status_without_loading_x(tmp_path, monkeypatch, host, body, status):
    tools, _ = configured(tmp_path, monkeypatch)
    url = 'https://x.com/Harbor/status/123'
    page = dict(state='known', status=403, url=url, response_url=url, text='')
    visits = []

    def fetch(address, offset=0, *, capture_json=False):
        visits.append(address)
        actual = f'https://{host}/Harbor/status/123'
        return browser_page(actual, text=body, status=status) if capture_json else P.out(page)

    monkeypatch.setattr(tools, '_browse', fetch)
    monkeypatch.setattr(tools, '_browse_json', lambda address: fetch(address, capture_json=True))
    error, response = call(tools, 'browse', url=url)
    assert error and response['result']['reason'] == 'x_reader_unavailable'
    assert response['result']['status'] == (status if host == 'api.fxtwitter.com' else None)
    assert visits == ['https://api.fxtwitter.com/Harbor/status/123']
    assert not tmp_path.joinpath('journal.sqlite').exists()


@pytest.mark.parametrize('url', [
    'https://x.com/@evil.com/status/1', 'https://x.com/%2F%2Fevil.com/status/1', 'https://x.com.evil.example/Harbor/status/1',
    'https://x.com:444/Harbor/status/1', 'https://x.com/home', 'https://example.com/Harbor/status/1',
    'https://x.com/i/web/status/123/extra',
])
def test_non_x_post_or_profile_url_is_never_rewritten(tmp_path, monkeypatch, url):
    tools, _ = configured(tmp_path, monkeypatch)
    visits = []

    def fetch(address, offset=0, *, capture_json=False):
        visits.append((address, capture_json))
        return browser_page(address, text='Original page')

    monkeypatch.setattr(tools, '_browse', fetch)
    monkeypatch.setattr(tools, '_browse_json', lambda address: fetch(address, capture_json=True))
    error, response = call(tools, 'browse', url=url)
    assert not error and response['result']['text'] == 'Original page' and 'original_url' not in response['result']
    assert visits == [(url, False)]


def pump_coin(**updates):
    fields = dict(name='Harbor', symbol='HARB', mint=PUMP_MINT, creator=SOL, description='Updated November 13, 2023.',
                  website='https://harbor.example', twitter='https://x.com/Harbor', telegram='https://t.me/harbor',
                  market_cap=125.5, usd_market_cap=25000, complete=True, raydium_pool=SOL_B, pump_swap_pool=None,
                  reply_count=42, king_of_the_hill_timestamp=1796080011000)
    return dict(fields, **updates)


@pytest.mark.parametrize('host, timestamp, observed', [
    ('pump.fun', 1796080000, 1796080000),
    ('www.pump.fun', 1796080000123, 1796080000.123),
    ('pump.fun', None, None),
    ('pump.fun', (NOW+10)*1000, None),
    ('pump.fun', True, None),
])
def test_pump_coin_uses_one_exact_html_read_and_keeps_provider_fields(tmp_path, monkeypatch, host, timestamp, observed):
    tools, _ = configured(tmp_path, monkeypatch)
    url = f'https://{host}/coin/{PUMP_MINT}?ref=ignored#about'
    fields = pump_coin(created_timestamp=timestamp)
    if type(timestamp) is not int:
        fields['created_timestamp'] = None
    digest = hashlib.sha256(b'<html>Example original bytes</html>').hexdigest()
    calls = []

    def fetch(command, *, timeout_s):
        calls.append(command)
        return P.out(dict(state='known', url=PUMP_PAGE, response_url=PUMP_PAGE, status=200, sha256=digest, coin=fields))

    monkeypatch.setattr(tools, '_run_tool', fetch)
    monkeypatch.setattr(tools, '_browse_json', lambda *a: pytest.fail('coin read used the JSON/browser helper'))
    monkeypatch.setattr(tools, '_browse', lambda *a, **kw: pytest.fail('successful coin read opened the browser'))
    error, response = call(tools, 'browse', url=url, subject=MINT_A)
    assert not error and calls == [[SANDBOX_PYTHON, '-I', RELEASE+'desk/pump_page.py', PUMP_MINT]]
    assert response['result'] == dict(state='known', url=PUMP_PAGE, status=200, original_url=url, **fields)
    receipt = load_receipt(tools, response)
    assert (receipt['requested_url'], receipt['source_url']) == (url, PUMP_PAGE)
    assert (receipt['network'], receipt['mint'], receipt['caller_subject']) == ('solana', PUMP_MINT, MINT_A)
    assert receipt['sha256'] == digest
    assert receipt['structured']['description'] == fields['description']
    assert len(receipt['structured']['pump_capture_sha256']) == 64 and 'text' not in receipt['structured']
    assert (receipt['observed_at'], receipt['observed_basis']) == (observed, 'published' if observed else 'unknown')
    identity = dict(network='solana', mint=PUMP_MINT, site=PUMP_PAGE)
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as conn:
        assert list(R.prior_coin_receipts(conn, actor_id=tools.actor, identity=identity, through=NOW)) == [
            (receipt['id'], NOW, receipt['sha256'], '\n'.join((fields['name'], fields['symbol'], PUMP_MINT, fields['description'])))]
    assert R.source_type(receipt, identity, verified_paths={('pump.fun', '/coin/' + PUMP_MINT)}) == 'secondary'
    assert R._official_path(R._url(PUMP_PAGE)) is None


@pytest.mark.parametrize('url, page_allowed', [
    (f'https://example.com/coin/{PUMP_MINT}', True),
    (f'https://pump.fun.evil.example/coin/{PUMP_MINT}', True),
    (f'https://pump.fun@evil.example/coin/{PUMP_MINT}', False),
    ('https://pump.fun/coin/%2F%2Fevil.example', False),
    ('https://pump.fun/coin/' + '0'*32, False),
    ('https://pump.fun/coin/short', False),
    ('https://pump.fun/coin/' + 'a'*45, False),
])
def test_only_pump_coin_urls_with_strict_base58_use_the_reader(tmp_path, monkeypatch, url, page_allowed):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(tools, '_browse_json', lambda *_: pytest.fail('invalid origin or mint was rewritten'))
    monkeypatch.setattr(tools, '_run_tool', lambda *_a, **_kw: pytest.fail('invalid origin or mint reached the helper'))
    pages = []
    monkeypatch.setattr(tools, '_browse', lambda address, offset=0: pages.append(address) or browser_page(address, text='Normal page.'))
    error, response = call(tools, 'browse', url=url)
    if page_allowed:
        assert not error and pages == [url] and response['result']['text'] == 'Normal page.'
    else:
        assert error and pages == [] and not response['receipt_id']


def test_pump_parse_failure_preserves_normal_browse(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    url = 'https://pump.fun/coin/' + PUMP_MINT
    fetches = []

    def fetch(command, *, timeout_s):
        fetches.append(command[-1])
        return P.out(dict(state='unknown', reason='pump_parse_failed', url=PUMP_PAGE, status=200))

    monkeypatch.setattr(tools, '_run_tool', fetch)
    monkeypatch.setattr(tools, '_browse', lambda address, offset=0: fetches.append(address) or browser_page(address, text='Normal page.'))
    error, response = call(tools, 'browse', url=url)
    assert not error and fetches == [PUMP_MINT, url]
    assert response['reason'] == 'pump_reader_unavailable' and response['result']['text'] == 'Normal page.'
    assert load_receipt(tools, response)['source_url'] == url


@pytest.mark.parametrize('refusal', [
    dict(state='refused', status=429), dict(state='refused', status=403),
    dict(state='unknown', reason='pump_transport_unavailable'),
    dict(state='unknown', reason='response_too_large', status=200), dict(state='unknown', status=404),
    dict(state='known', url=PUMP_PAGE, response_url=PUMP_PAGE, status=200, sha256='a'*64, coin=pump_coin(mint=SOL_B)),
    dict(state='known', url=PUMP_PAGE, response_url=PUMP_PAGE, status=200, sha256='bad', coin=pump_coin()),
])
def test_pump_nonparse_failure_ends_without_browser_retry(tmp_path, monkeypatch, refusal):
    tools, _ = configured(tmp_path, monkeypatch)
    url = 'https://pump.fun/coin/' + PUMP_MINT
    calls = []
    monkeypatch.setattr(tools, '_run_tool', lambda command, **_: calls.append(command[-1]) or P.out(refusal))
    monkeypatch.setattr(tools, '_browse', lambda *a, **kw: pytest.fail('retry after a proxy or rate refusal'))
    error, response = call(tools, 'browse', url=url)
    assert error and calls == [PUMP_MINT] and response['receipt_id'] is None
    assert response['reason'] == 'pump_reader_unavailable' and response['result'] == refusal


def test_json_capture_uses_clean_seat_proxy_and_does_not_follow_redirects(monkeypatch):
    url = 'https://api.fxtwitter.com/Harbor'
    raw = '{ "user": { "name": "港" } }\n'
    visits = []

    def get(address, **opts):
        visits.append((address, opts))
        return SimpleNamespace(url=url, status=200, body=lambda: raw.encode())

    def new_context(**opts):
        visits.append(opts)
        return SimpleNamespace(get=get, dispose=lambda: visits.append('disposed'))

    playwright = SimpleNamespace(request=SimpleNamespace(new_context=new_context))
    monkeypatch.setitem(sys.modules, 'playwright.sync_api',
                        SimpleNamespace(sync_playwright=lambda: nullcontext(playwright)))
    assert seat_browse.capture_json(url) == dict(state='known', url=url, response_url=url, status=200, text=raw)
    assert visits == [dict(proxy={'server': seat_browse.PROXY}, ignore_https_errors=True, user_agent='Sniper-Office'),
                      (url, dict(max_redirects=0, timeout=30000, headers={'Accept': 'application/json'})), 'disposed']


def test_browse_preserves_complete_github_repo_metadata(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    url = 'https://api.github.com/repos/harbor/project'
    body = json.dumps(dict(full_name='Harbor/Project', description='x' * 4500, default_branch='trunk'))
    monkeypatch.setattr(tools, '_browse', lambda address, offset=0: P.out(
        dict(state='known', status=200, url=address, response_url=address, title='', links=[], text=body,
             offset=offset, text_length=len(body), next_offset=None, truncated=False)))
    error, result = call(tools, 'browse', url=url)
    assert not error
    receipt = load_receipt(tools, result)
    assert receipt['kind'] == 'repo' and receipt['structured']['text'] == body
    assert R.github_default_branches([receipt])['harbor/project']['default_branch'] == 'trunk'


def test_browse_preserves_tail_for_prefill_receipt_matching(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tail = 'Settlement stopped across all production endpoints.'
    body = f'Harbor on BSC at {MINT_B}. ' + 'x' * R.EXTRACT_MAX + ' ' + tail
    monkeypatch.setattr(tools, '_browse', lambda url, offset=0: browser_page(url, text=body))
    error, result = call(tools, 'browse', url=SITE + '/incident')
    assert not error
    receipt = load_receipt(tools, result)
    assert tail not in receipt['extract']
    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as conn:
        history = list(R.prior_coin_receipts(conn, actor_id=tools.actor, through=receipt['retrieved_at'],
                                            identity=dict(network='bsc', mint=MINT_B, name='Harbor')))
    assert history == [(receipt['id'], receipt['retrieved_at'], receipt['sha256'], body)]


def test_research_reads_return_a_receipt_for_a_measured_holder_sample(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(tools, '_browse_json', lambda url: browser_page(url, status=404))
    monkeypatch.setattr(research, '_read_invest_provider', lambda *args: (None, 'provider_read_unavailable'))
    monkeypatch.setattr(research.market, '_chain', lambda *_: object())
    monkeypatch.setattr(research.IH, 'read', lambda *_, **__: dict(
        state='partial', reason='top_20_only', asof=dict(at=NOW - 12), provider='solana_public_rpc',
        items=[dict(address=SOL_B, amount='100')]))
    _, holders = call(tools, 'chain_token_holders', mint=SOL)
    receipt = load_receipt(tools, holders)
    assert (receipt['network'], receipt['mint'], receipt['observed_at']) == ('solana', SOL, NOW - 12)
    assert receipt['structured']['provider'] == 'solana_public_rpc'
    assert receipt['structured']['items'] == [dict(address=SOL_B, amount='100')]


def test_investor_reports_transaction_provider_off_without_initializing_it(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research.market, '_chain', lambda *_: pytest.fail('disabled Helius path reached'))
    error, reply = call(tools, 'chain_transaction', signature='7' * 88)
    assert error and reply['receipt_id'] is None and reply['result']['reason'] == 'provider_off'
    summary, _ = audit._outcome('chain_transaction', P.out(reply, error))
    assert summary['reason'] == 'provider_off'


@pytest.mark.parametrize('tool, query', [
    ('chain_token_holders', dict(mint=SOL)),
    ('invest_token_security', dict(network='solana', address=SOL)),
])
def test_provider_report_is_usable_when_measured_holder_coverage_is_down(tmp_path, monkeypatch, tool, query):
    tools, _ = configured(tmp_path, monkeypatch)
    fetched = []

    def read(url):
        fetched.append(url)
        return browser_page(url, text=json.dumps([{'id': SOL, 'decimals': 9, 'holderCount': 37,
                                                   'audit': {'topHoldersPercentage': 21, 'mintAuthorityDisabled': True}}]))

    monkeypatch.setattr(tools, '_browse_json', read)
    monkeypatch.setattr(research.market, '_chain', lambda *_: None)
    monkeypatch.setattr(research.IH, 'read', lambda *_args, **_kw: dict(state='unknown', reason='quota_suspected'))
    monkeypatch.setattr(research, '_read_invest_provider', lambda *args: ({'mint': SOL, 'score': 100}, None), raising=False)
    error, reply = call(tools, tool, **query)
    assert not error and fetched == [research.SQ.TOKEN_INFO + '?query=' + SOL]
    result = reply['result']
    assert result['state'] == 'partial' and result['measured']['state'] == 'unknown'
    assert result['reason'] == 'quota_suspected'
    summary, _ = audit._outcome(tool, P.out(reply, error))
    assert (summary['state'], summary['reason']) == ('partial', 'quota_suspected')
    jupiter = result['provider_reports']['jupiter']
    assert jupiter['holder_count'] == 37 and jupiter['observed_basis'] == 'provider_reported'
    assert jupiter['freeze_authority_disabled'] is None
    receipt = load_receipt(tools, jupiter)
    assert (receipt['kind'], receipt['network'], receipt['mint'], receipt['observed_basis']) == (
        'provider_metrics', 'solana', SOL, 'unknown')
    assert result['provider_reports']['rugcheck']['score'] == 100


@pytest.mark.parametrize('name,args', [('chain_token_holders', dict(mint=SOL)),
                                      ('invest_token_security', dict(network='solana', address=SOL))])
def test_provider_only_coverage_reports_without_calling_the_chain(tmp_path, monkeypatch, name, args):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research, '_solana_provider_reports', lambda *_: dict(jupiter=dict(state='known', holder_count=37)))
    monkeypatch.setattr(research.IH, 'read', lambda *_args, **_kw: pytest.fail('provider-only started a holder RPC'))
    error, reply = call(tools, name, coverage='provider_only', **args)
    assert not error and reply['receipt_id'] is None
    result = reply['result']
    assert result['state'] == 'partial' and result['reason'] == 'measured_sample_not_requested'
    assert result['measured'] is None and result['provider_reports']['jupiter']['holder_count'] == 37
    assert audit._outcome(name, P.out(reply, error))[0]['reason'] == 'measured_sample_not_requested'


def test_measured_holder_sample_reuses_exact_receipts_until_original_time_expires(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research, '_solana_provider_reports', lambda *_: {})
    now = NOW
    tools.clock = lambda: now
    dials = []
    opened = []
    monkeypatch.setattr(research.market, '_chain', lambda *_: opened.append('helius'))

    def read(primary, _public, mint, **_kw):
        assert primary is None
        dials.append(mint)
        return dict(state='partial', reason='top_20_only', asof=dict(at=now - 5), provider='solana_public_rpc',
                    owners='known', items=[dict(address=SOL_B, amount='100')])

    monkeypatch.setattr(research.IH, 'read', read)
    first = call(tools, 'chain_token_holders', mint=SOL)[1]
    now += 54
    same = call(tools, 'invest_token_security', network='solana', address=SOL)[1]
    assert same['receipt_id'] == first['receipt_id']
    assert same['result']['asof']['at'] == NOW - 5
    call(tools, 'chain_token_holders', mint=SOL_B)
    assert dials == [SOL, SOL_B]
    now += 2
    fresh = call(tools, 'chain_token_holders', mint=SOL)[1]
    assert fresh['receipt_id'] != first['receipt_id']
    assert dials == [SOL, SOL_B, SOL] and not opened


def test_evm_security_tool_records_an_exact_provider_receipt(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    requests = []

    def capture(_tools, url, _deadline, pace):
        requests.append((url, pace))
        return {'code': 1, 'result': {MINT_B: {'holder_count': '12'}}}, None

    monkeypatch.setattr(research, '_read_invest_provider', capture)
    error, reply = call(tools, 'invest_token_security', network='bsc', address=MINT_B)
    assert not error and requests == [(f'https://api.gopluslabs.io/api/v1/token_security/56?contract_addresses={MINT_B}', 3)]
    receipt = load_receipt(tools, reply)
    assert (receipt['kind'], receipt['network'], receipt['mint']) == ('provider_metrics', 'bsc', MINT_B)
    assert reply['result']['is_honeypot'] is None
    assert R.source_type(receipt, dict(network='bsc', mint=MINT_B)) == 'aggregator'


def test_security_refuses_bad_evm_address_before_fetch(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research, '_read_invest_provider', lambda *_: pytest.fail('malformed address reached provider'))
    error, reply = call(tools, 'invest_token_security', network='bsc', address=MINT_B + '&other=1')
    assert error and reply['result']['reason'] == 'bad_arguments' and reply['receipt_id'] is None


def test_holder_research_declines_uncovered_network_before_rpc(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research.market, '_chain', lambda *args: pytest.fail('unsupported network reached RPC'))
    error, response = call(tools, 'chain_token_holders', mint=MINT_B, network='bsc')
    assert error and response['result']['reason'] == 'unsupported_network' and response['receipt_id'] is None


def test_security_audits_unsupported_chain_without_a_provider_call(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research, '_read_invest_provider', lambda *_: pytest.fail('unexpected provider call'))
    args = dict(network='elysium', address=MINT_A)
    error, reply = call(tools, 'invest_token_security', **args)
    assert error and reply['result']['reason'] == 'unsupported_network'
    summary, _ = audit._outcome('invest_token_security', P.out(reply, error))
    assert summary['reason'] == 'unsupported_network'
    assert audit._args('invest_token_security', args)['network'] == 'elysium'


@pytest.mark.parametrize('name, args', [('chain_token_holders', dict(mint=MINT_A)),
                                       ('invest_token_security', dict(address=MINT_A))])
def test_robinhood_missing_key_is_typed_and_does_not_create_a_pace_store(tmp_path, monkeypatch, name, args):
    tools, _ = configured(tmp_path, monkeypatch)
    error, reply = call(tools, name, network='robinhood', **args)
    assert error and reply['receipt_id'] is None
    assert reply['result']['reason'] == 'provider_key_missing'
    assert audit._outcome(name, P.out(reply, error))[0]['reason'] == 'provider_key_missing'
    assert not list(tmp_path.glob('blockscout*.db'))


@pytest.mark.parametrize('snapshot, fetched_at, why, expected', [
    (None, NOW, 'pair_not_found', 'pair_not_found'),
    (None, NOW, 'rate_limited', 'rate_limited'),
    (None, NOW, 'http_503', 'http_503'),
    (dict(reserves=dict(base_token=SOL_B), price_usd=1), NOW, None, 'reference_mint_mismatch'),
    (dict(reserves=dict(base_token=SOL), price_usd=0), NOW, None, 'reference_price_invalid'),
    (dict(reserves=dict(base_token=SOL), price_usd=1), NOW-61, None, 'reference_stale'),
])
def test_unusable_solana_reference_names_the_cause_without_quoting(
        tmp_path, monkeypatch, snapshot, fetched_at, why, expected):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research, '_quote_decimals', lambda *_: dict(state='known', token_decimals=9))
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **_: (snapshot, fetched_at, why))
    monkeypatch.setattr(research.SQ, 'read', lambda *_, **__: pytest.fail('no valid reference for a size quote'))
    error, reply = call(tools, 'invest_sell_quote', network='solana', mint=SOL, usd_sizes=[200])
    assert error and reply['receipt_id'] is None
    assert reply['result']['reason'] == 'sell_quote_reference_unavailable'
    assert reply['result']['reference_reason'] == expected
    summary, _ = audit._outcome('invest_sell_quote', P.out(reply, error))
    assert summary['reference_reason'] == expected


def test_search_keeps_unknown_observation_time(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    results = [dict(url=SITE, title='Harbor Tech', snippet=MINT_B)]
    monkeypatch.setattr(tools, '_web_search', lambda query: P.out(dict(state='known', fetched_at=NOW - 5, results=results)))
    _, search = call(tools, 'web_search', query='Harbor Tech harbor.example ' + MINT_B)
    receipt = load_receipt(tools, search)
    assert receipt['kind'] == 'search' and not receipt['independent']
    assert receipt['observed_at'] is None and receipt['structured']['results'] == results


def test_signal_receipt_uses_persisted_id_and_scope_even_with_a_large_result(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    signal = dict(state='known', signal_id='relay-persisted', ticket_id='alias-ticket', chain='bsc', token=MINT_B,
                  trade_at=None, j7_at=NOW - 2, recv_at=NOW - 1, side='thesis', trader_text_untrusted='€' * 10_000)
    monkeypatch.setattr(research.CD, 'signal_read', lambda *_, **__: P.out(signal))
    reply = tools.call('signal_read', dict(ticket_id='alias-ticket', subject=MINT_A))
    assert len(reply['content'][0]['text'].encode()) <= MAX_OUTPUT
    _, result = call(tools, 'signal_read', ticket_id='alias-ticket', subject=MINT_A)
    receipt = load_receipt(tools, result)
    assert receipt['structured']['signal_id'] == 'relay-persisted'
    assert (receipt['mint'], receipt['observed_at'], receipt['observed_basis']) == (MINT_B, NOW - 2, 'published')
    assert receipt['sha256'] == hashlib.sha256(signal['trader_text_untrusted'].encode()).hexdigest()


def test_product_test_needs_product_page_of_identity_site(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    seen = []
    observed_page = f'Harbor Tech runs on BSC with exact mint {MINT_B}. Host page shows a completed demonstration.'

    def browse(url, offset=0):
        seen.append(url)
        return browser_page('https://docs.harbor.example/product/demo' if url.endswith('/jump') else url,
                            text=observed_page)

    monkeypatch.setattr(tools, '_browse', browse)
    arguments = dict(network='bsc', mint=MINT_B, objective='Test settlement', steps=['Open demo'],
                     observed='Model claims that this was faster.', result='Model passed.', limitations='Read-only browser.')
    _, no_thesis = call(tools, 'invest_product_test', url=SITE + '/product', **arguments)
    assert no_thesis['receipt_id'] is None and not seen
    assert 'market_data' in no_thesis['result']['hint'] and 'invest_thesis_write' in no_thesis['result']['hint']
    _, marketplace = call(tools, 'invest_product_test', url=PUMP_PAGE, **arguments)
    assert marketplace['result']['reason'] == 'product_page_required' and 'browse' in marketplace['result']['hint']
    assert marketplace['receipt_id'] is None and not seen
    tmp_path.joinpath('journal.sqlite').touch()
    monkeypatch.setattr(research.T, 'latest', lambda *args: dict(seq=1, doc=dict(identity=dict(site=SITE, name='Harbor Tech'))))
    for url in (SITE + '/', SITE + '/index.html', SITE + '/app/../index.html', SITE + '/app%2f..%2findex.html',
                'https://harbor.example.evil.test/product', 'https://user@harbor.example/product'):
        _, denied = call(tools, 'invest_product_test', url=url, **arguments)
        assert denied['receipt_id'] is None
    assert not seen

    real_browse = tools._browse
    monkeypatch.setattr(tools, '_browse', lambda url, offset=0: browser_page('https://evil.test/demo'))
    _, off_site = call(tools, 'invest_product_test', url=SITE + '/product', **arguments)
    assert off_site['receipt_id'] is None
    monkeypatch.setattr(tools, '_browse', real_browse)
    error, result = call(tools, 'invest_product_test', url=SITE + '/jump', **arguments)
    assert not error
    receipt = load_receipt(tools, result)
    assert (receipt['kind'], receipt['mint'], receipt['observed_at']) == ('product_test', MINT_B, NOW)
    assert receipt['source_url'] == 'https://docs.harbor.example/product/demo'
    assert receipt['query']['caller_test_notes']['observed'] == arguments['observed']
    assert receipt['structured']['text'] == observed_page
    assert arguments['observed'] not in str(receipt['structured']) and arguments['observed'] not in receipt['extract']


def test_repository_community_page_cannot_be_a_product_test(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    repo = 'https://github.com/harbor/project'
    tmp_path.joinpath('journal.sqlite').touch()
    monkeypatch.setattr(research.T, 'latest', lambda *args: dict(seq=1, doc=dict(identity=dict(site=repo))))
    monkeypatch.setattr(tools, '_browse', lambda *args, **kw: pytest.fail('community page reached the browser'))
    _, refused = call(tools, 'invest_product_test', network='bsc', mint=MINT_B, url=repo + '/issues/1',
                      objective='Inspect settlement', steps=['Open the page'], observed='No product.',
                      result='Unavailable', limitations='Read-only browser.')
    assert refused['receipt_id'] is None and refused['result']['reason'] == 'product_page_required'


@pytest.mark.parametrize('host', ['x.com', 'x.com.', 'twitter.com.', 'x.com:444', 'pump.fun'])
def test_listing_or_social_refused_even_if_declared_as_project_site(tmp_path, monkeypatch, host):
    tools, _ = configured(tmp_path, monkeypatch)
    root = 'https://' + host.rstrip('.')
    url = 'https://' + host + '/user/status/1'
    assert research._listing_or_social(research._https_url(url))
    assert not research._product_url(url, research._https_url(root))
    monkeypatch.setattr(tools, '_browse', lambda *args, **kw: pytest.fail('non-product reached the browser'))
    _, refused = call(tools, 'invest_product_test', network='bsc', mint=MINT_B, url=url,
                      objective='Inspect demo', steps=['Open the link'], observed='No product.',
                      result='Unavailable', limitations='Read only.')
    assert refused['receipt_id'] is None and refused['result']['reason'] == 'product_page_required'


def test_product_receipt_requires_its_own_association_or_a_visible_verified_path(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(research.T, 'latest', lambda *args: dict(seq=1, doc=dict(identity=dict(site=SITE, name='Harbor Tech'))))
    monkeypatch.setattr(tools, '_browse', lambda url, offset=0: browser_page(url, text='Host sees the demo UI without a contract address.'))
    found = f'Harbor Tech runs on BSC at {MINT_B}.'

    def official(at):
        with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as conn:
            R.record(conn, actor_id=tools.actor, kind='web', source_url=SITE + '/product/about', text=found,
                     now=at, query={}, scope={}, http_status=200)

    official(NOW + 1)
    arguments = dict(network='bsc', mint=MINT_B, url=SITE + '/product', objective='Test settlement', steps=['Open demo'],
                     observed='Model notes', result='Review complete', limitations='Read-only browser.')
    _, unverified = call(tools, 'invest_product_test', **arguments)
    assert load_receipt(tools, unverified)['mint'] is None

    official(NOW - 1)
    _, self_asserted = call(tools, 'invest_product_test', **arguments)
    assert load_receipt(tools, self_asserted)['mint'] is None

    with closing(sqlite3.connect(tools.cfg['omo_pipeline_db'])) as conn:
        R.record(conn, actor_id=tools.actor, kind='market', now=NOW - 1, source_url=None, text='',
                 query={}, scope=dict(network='bsc', mint=MINT_B),
                 structured=dict(provider='dexscreener', provider_claim=dict(reserves=dict(base_token=MINT_B),
                                 listed_links=[dict(kind='website', url=SITE + '/product')])),
                 observed_at=NOW - 1, observed_basis='measured')
    _, verified = call(tools, 'invest_product_test', **arguments)
    assert load_receipt(tools, verified)['mint'] == MINT_B


@pytest.mark.parametrize('role,book', [('judge', P.INVEST_BOOK), (P.INVEST_ROLE, 'omo-1')])
def test_tools_refuse_any_other_role_or_book(tmp_path, monkeypatch, role, book):
    tools, host = configured(tmp_path, monkeypatch, role=role, book=book)
    assert not host.tools
    monkeypatch.setattr(research.market.M, 'read_pair', lambda **_: pytest.fail('unauthorized provider read'))
    reply = research.market_data(tools, pool=POOL_B, chain='bsc')
    assert reply['isError']


def test_stale_roster_refuses_research_before_browse(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    monkeypatch.setattr(tools, '_browse', lambda *_, **__: pytest.fail('stale seat reached browser'))
    with closing(sqlite3.connect(tools.db_path)) as conn, conn:
        conn.execute('UPDATE office_v2_roster SET incarnation=incarnation+1')
    error, denied = call(tools, 'browse', url=SITE + '/product')
    assert error and denied['receipt_id'] is None


def test_research_needs_no_ticket_and_binds_fomo_board_to_returned_coin(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg.update(fomo_env=str(tmp_path / 'unused-path'), desk_db=str(tmp_path / 'missing-desk.sqlite'))
    seen = []

    def get_board(mint, now, *, network, fresh=None):
        seen.append((mint, now, network, fresh))
        return dict(state='known', network='bsc', mint=MINT_B, fetched_at=NOW - 7,
                    theses=[dict(author='example', text='The demo went live.', time='2026-11-27T05:01:00+00:00')])

    monkeypatch.setattr(research.FR, '_reader', lambda secret, seals: SimpleNamespace(theses_for_evidence=get_board))
    _, result = call(tools, 'invest_fomo_theses', network='bsc', mint=MINT_B)
    receipt = load_receipt(tools, result)
    assert seen == [(MINT_B, NOW, 'bsc', None)]
    assert receipt['kind'] == 'fomo_thesis' and receipt['mint'] == MINT_B
    assert receipt['observed_at'] is None


def test_fomo_activity_receipt_keeps_scope_and_provider_time_without_credentials(tmp_path, monkeypatch, caplog):
    from test_fomo_reader import USER, fomo_fixture
    tools, _ = configured(tmp_path, monkeypatch)
    reader, _, _ = fomo_fixture(tmp_path, {'/feed/tradingActivity': (200, dict(items=[
        dict(id='p1', type='thesis', userId=USER, userHandle='alice', networkId=research.FR.NETWORKS['solana'],
             tokenAddress=SOL, createdAt='1970-01-01T00:16:39.000Z',
             comment=dict(comment='Contains test-access / next-refresh / test-refresh')),
        dict(id='p2', type='thesis', userId=USER, userHandle='test-access', networkId=research.FR.NETWORKS['bsc'],
             tokenAddress=SOL, createdAt='2026-11-29T10:20:00Z'),
    ]))})
    tools.cfg['fomo_env'] = str(reader.secret_path)
    monkeypatch.setattr(research.FR, '_reader', lambda *_: reader)
    error, output = call(tools, 'invest_fomo_activity', limit=10)
    assert not error
    receipt = load_receipt(tools, output)
    assert (receipt['kind'], receipt['observed_at']) == ('fomo_activity', None)
    assert receipt['entities'] == [dict(network='solana', mint=SOL)]
    assert receipt['independent'] == 0 and R.source_type(receipt, dict(network='solana', mint=SOL)) == 'trader'
    assert [item['observed_at'] for item in output['result']['activity']] == [999]
    for token in ('test-access', 'next-refresh', 'test-refresh'):
        assert token not in json.dumps(output) + json.dumps(receipt) + caplog.text


def test_fomo_following_uses_exact_j7_membership_and_keeps_unknown_handles(tmp_path, monkeypatch):
    from sniper_office.desk import j7
    from test_fomo_reader import USER, OTHER_USER, fomo_fixture
    tools, _ = configured(tmp_path, monkeypatch)
    reader, _, calls = fomo_fixture(tmp_path, {'/v2/users/current/followingIds': (200, dict(followingIds=[USER, OTHER_USER])),
                                              '/v2/users': (200, dict(users=[dict(id=USER, userHandle='Wrong_for_id')]))})
    path = tmp_path/'j7.db'
    with sqlite3.connect(path) as conn:
        conn.executescript(j7.SCHEMA)
        conn.execute("INSERT INTO j7_roster_snapshot VALUES(1,'fomo',?,'complete',1,1,?)",
                     (NOW-1, json.dumps({USER: 'Trader_A'})))
        conn.execute("INSERT INTO j7_roster_snapshot VALUES(2,'pump',?,'complete',1,1,?)",
                     (NOW-1, json.dumps({OTHER_USER: 'Wrong_source'})))
    tools.cfg.update(fomo_env=str(reader.secret_path), j7_db=str(path))
    monkeypatch.setattr(research.FR, '_reader', lambda *_: reader)
    error, output = call(tools, 'invest_fomo_following')
    assert not error
    assert output['result']['follows'] == [
        dict(user_id=USER, handle='trader_a', j7_trader_id=USER),
        dict(user_id=OTHER_USER, handle=None, j7_trader_id=None)]
    receipt = load_receipt(tools, output)
    assert receipt['kind'] == 'fomo_following' and receipt['entities'] == []
    assert [path for path, _ in calls] == ['/v2/users/current/followingIds', '/v2/users']


def test_fomo_following_reuses_exact_api_handle_from_journal_cache(tmp_path, monkeypatch):
    from test_fomo_reader import USER, fomo_fixture
    tools, _ = configured(tmp_path, monkeypatch)
    reader, now, calls = fomo_fixture(tmp_path, {'/v2/users/current/followingIds': (200, dict(followingIds=[USER])),
                                                '/v2/users': (200, dict(users=[dict(id=USER, userHandle='alice')]))})
    tools.cfg['fomo_env'] = str(reader.secret_path)
    monkeypatch.setattr(research.FR, '_reader', lambda *_: reader)
    for _ in range(2):
        error, output = call(tools, 'invest_fomo_following')
        assert not error
        assert output['result']['follows'] == [dict(user_id=USER, handle='alice', j7_trader_id=None)]
        now[0] += 10
    assert [path for path, _ in calls] == ['/v2/users/current/followingIds', '/v2/users', '/v2/users/current/followingIds']


def test_fomo_transport_fault_never_logs_provider_error_text(tmp_path, monkeypatch, caplog):
    from test_fomo_reader import fomo_fixture
    tools, _ = configured(tmp_path, monkeypatch)
    reader, _, _ = fomo_fixture(tmp_path, {})
    provider = reader.request

    def fail(url, headers, body=None):
        if url == research.FR.SESSIONS:
            return provider(url, headers, body)
        raise RuntimeError('provider fault contains test-access and next-refresh')

    reader.request = fail
    tools.cfg['fomo_env'] = str(reader.secret_path)
    monkeypatch.setattr(research.FR, '_reader', lambda *_: reader)
    error, output = call(tools, 'invest_fomo_activity', limit=10)
    assert error and output['result']['reason'] == 'fomo_read_unavailable'
    assert 'test-access' not in caplog.text and 'next-refresh' not in caplog.text
    assert not tmp_path.joinpath('journal.sqlite').exists()


def test_archive_rows_stay_historical_after_fast_omo_retirement(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    archive = tmp_path / 'retired.sqlite'
    with closing(sqlite3.connect(archive)) as conn, conn:
        conn.execute('CREATE TABLE omo_dossiers(network,mint,cycle_id,at,payload)')
        conn.executemany('INSERT INTO omo_dossiers VALUES (?,?,?,?,?)', [
            ('bsc', MINT_B, 7, NOW - 200 * 86400, '{"reason":"archived"}'),
            ('bsc', MINT_B, 8, NOW + 1, '{"reason":"future"}'),
        ])
    tools.cfg['omo_archive_db'] = str(archive)
    _, result = call(tools, 'invest_omo_read', network='bsc', mint=MINT_B)
    receipt = load_receipt(tools, result)
    assert receipt['kind'] == 'fast_omo' and not receipt['independent']
    assert [row['reason'] for row in receipt['structured']['calls']] == ['archived']


def test_fomo_holders_receipt_binds_returned_coin(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg.update(fomo_env=str(tmp_path / 'unused-path'), desk_db=str(tmp_path / 'missing-desk.sqlite'))

    def holders(mint, network, now, **_):
        return dict(state='known', network='bsc', network_id=56, mint=MINT_B, fetched_at=NOW - 7, total_holders=3,
                    holders=[dict(user_id=None, handle='example', is_dev=False, value_usd=12.5, observed_at=NOW)])

    monkeypatch.setattr(research.FR, '_reader', lambda secret, seals: SimpleNamespace(holders_for_investor=holders))
    error, result = call(tools, 'invest_fomo_holders', network='bsc', mint=MINT_B)
    assert not error
    receipt = load_receipt(tools, result)
    assert receipt['kind'] == 'fomo_holders' and receipt['mint'] == MINT_B
    assert receipt['observed_at'] == NOW


def test_fomo_trades_receipt_binds_trader_and_coin(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg.update(fomo_env=str(tmp_path / 'unused-path'), desk_db=str(tmp_path / 'missing-desk.sqlite'))
    uid = '290f3fcc-5b4c-55b3-aa1d-c8fc320a9138'

    def trades(user_id, mint, now, **_):
        return dict(state='known', user_id=user_id, mint=mint, closed_count=0, active=[], closed=[], has_more=False)

    monkeypatch.setattr(research.FR, '_reader', lambda secret, seals: SimpleNamespace(trades_for_investor=trades))
    error, result = call(tools, 'invest_fomo_trades', user_id=uid, network='bsc', mint=MINT_B)
    assert not error
    receipt = load_receipt(tools, result)
    assert receipt['kind'] == 'fomo_trades' and receipt['mint'] == MINT_B
    assert receipt['observed_at'] == NOW


def test_fomo_holders_writes_brain_observation_citing_receipt(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg.update(fomo_env=str(tmp_path / 'unused-path'), desk_db=str(tmp_path / 'missing-desk.sqlite'))
    notes = []
    monkeypatch.setattr(research.market, '_note', lambda t, text, kind, topics: notes.append((text, kind, topics)) or {})

    def holders(mint, network, now, **_):
        return dict(state='known', network='bsc', network_id=56, mint=MINT_B, fetched_at=NOW - 7, total_holders=3,
                    holders=[dict(user_id=None, handle='example', is_dev=True, value_usd=12.5, observed_at=NOW)])

    monkeypatch.setattr(research.FR, '_reader', lambda secret, seals: SimpleNamespace(holders_for_investor=holders))
    error, result = call(tools, 'invest_fomo_holders', network='bsc', mint=MINT_B)
    receipt = load_receipt(tools, result)
    assert len(notes) == 1
    text, kind, topics = notes[0]
    assert kind == 'observation' and topics == [f'mint:{MINT_B}']
    assert receipt['id'] in text and 'holders' in text


def test_fomo_relationships_derive_from_stored_receipts(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    now = NOW
    with closing(sqlite3.connect(P.path_of(tools, 'omo_pipeline_db'))) as conn:
        for uid in ('u1', 'u2'):
            R.record(conn, actor_id=tools.actor, kind='fomo_trades', source_url=None, text='', now=now,
                     query=dict(user_id=uid), scope=dict(network='bsc', mint=MINT_B), observed_at=now, observed_basis='measured',
                     structured=dict(state='known', user_id=uid, mint=MINT_B,
                                     active=[dict(opened_at=now - 500)], closed=[]))
    error, output = call(tools, 'invest_fomo_relationships')
    assert not error
    body = output['result']
    assert body['state'] == 'known' and body['traders'] == 2
    assert body['pairs'][0]['shared'] == [MINT_B]


def test_fomo_discover_lists_unknown_winner_from_stored_holders(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    winner, other = '290f3fcc-5b4c-55b3-aa1d-c8fc320a9138', '11111111-2222-4333-8444-555555555555'
    with closing(sqlite3.connect(P.path_of(tools, 'omo_pipeline_db'))) as conn:
        for mint, uid, pnl in ((MINT_A, winner, 40.0), (MINT_B, winner, 15.0), (MINT_A, other, -9.0)):
            R.record(conn, actor_id=tools.actor, kind='fomo_holders', source_url=None, text='', now=NOW, query=dict(mint=mint),
                     scope=dict(network='bsc', mint=mint), observed_at=NOW, observed_basis='measured',
                     structured=dict(state='known', network='bsc', mint=mint,
                                     holders=[dict(user_id=uid, handle='w', realized_pnl_usd=pnl, value_usd=1.0)]))
    error, output = call(tools, 'invest_fomo_discover', exclude=[])
    assert not error
    body = output['result']
    assert body['state'] == 'known' and [c['user_id'] for c in body['candidates']] == [winner]
    assert body['candidates'][0]['realized_pnl_usd'] == 55.0


def test_fomo_watch_reports_changes_against_last_stored_sample(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg.update(fomo_env=str(tmp_path / 'unused-path'), desk_db=str(tmp_path / 'missing-desk.sqlite'))
    samples = [[dict(user_id='a', handle='a', is_dev=False, value_usd=10.0)],
               [dict(user_id='a', handle='a', is_dev=False, value_usd=30.0), dict(user_id='c', handle='c', is_dev=True, value_usd=1.0)]]

    def holders(mint, network, now, **_):
        return dict(state='known', network='bsc', network_id=56, mint=MINT_B, fetched_at=NOW, total_holders=2,
                    holders=samples.pop(0))

    monkeypatch.setattr(research.FR, '_reader', lambda secret, seals: SimpleNamespace(holders_for_investor=holders))
    _, first = call(tools, 'invest_fomo_watch', network='bsc', mint=MINT_B)
    assert first['result']['state'] == 'baseline'
    _, second = call(tools, 'invest_fomo_watch', network='bsc', mint=MINT_B)
    body = second['result']
    assert body['state'] == 'changed' and body['new_dev_holders'] == ['c'] and second['receipt_id']


def test_fomo_thesis_board_carries_claim_summary_into_receipt(tmp_path, monkeypatch):
    tools, _ = configured(tmp_path, monkeypatch)
    tools.cfg.update(fomo_env=str(tmp_path / 'unused-path'), desk_db=str(tmp_path / 'missing-desk.sqlite'))
    same = 'Accumulating before the listing goes live with locked liquidity and building volume now'
    board = [dict(author='a', text=same, time='2026-11-27T05:01:00+00:00'),
             dict(author='b', text=same, time='2026-11-27T05:02:00+00:00')]

    def get_board(mint, now, *, network, fresh=None):
        return dict(state='known', network='bsc', mint=MINT_B, fetched_at=NOW - 7, theses=board)

    monkeypatch.setattr(research.FR, '_reader', lambda secret, seals: SimpleNamespace(theses_for_evidence=get_board))
    error, result = call(tools, 'invest_fomo_theses', network='bsc', mint=MINT_B)
    assert not error
    receipt = load_receipt(tools, result)
    assert receipt['kind'] == 'fomo_thesis'
    assert receipt['structured']['claim_summary']['copied_claims'] == 1
    assert receipt['structured']['theses'] == board
