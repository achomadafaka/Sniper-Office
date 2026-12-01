"""Host-recorded research receipts for Investor Omo's paper book."""

from contextlib import closing
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, localcontext
from functools import wraps
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock
import time
from urllib.parse import urldefrag, urlsplit
from urllib.parse import urlencode

from .. import desk as market
from ..seat_tools import MAX_OUTPUT, RELEASE, SANDBOX_PYTHON, result
from ..services import invest_receipts as R, invest_thesis as T, omo_dossiers
from ..services import invest_network_reads as NR
from ..store import canonical_json, write_transaction
from . import chain_data as C, chains as CH, cluster_watch as CW, copydesk as CD, fomo_claims as FC, fomo_discovery as FD, fomo_graph as FG, fomo_reader as FR, invest_holders as IH
from . import invest_blockscout as BS
from . import invest_providers as providers, invest_sell_quotes as SQ, j7_roster_audit, paper as P, pump_page, seals
from .feed import finite


_FX_ORIGIN = 'https://api.fxtwitter.com'
_PUMP_UNAVAILABLE = 'pump_reader_unavailable'
_X_HOSTS = frozenset(('x.com', 'twitter.com', 'fxtwitter.com', 'fixupx.com', 'vxtwitter.com', 'fixvx.com'))
_X_PROFILE_RESERVED = frozenset(('home', 'explore', 'search', 'settings', 'notifications', 'messages',
                                 'compose', 'i', 'intent', 'share', 'hashtag', 'login', 'signup', 'logout'))
_X_HANDLE = r'[a-zA-Z0-9_]{1,15}'
_X_PATH = re.compile(rf'/({_X_HANDLE})(?:/status/([0-9]{{1,20}}))?/?')
_X_ID_PATH = re.compile(r'/i/(?:web/)?status/([0-9]{1,20})/?')
_JS_SHELL = re.compile(r'(?:please\s+)?(?:enable|turn on) javascript(?: (?:to|and) (?:continue|run this app|view this page))?[.!]?', re.I)


def _answer(doc, *, receipt_id=None, error=False, **fields):
    envelope = dict(receipt_id=receipt_id, result=doc, **fields)
    text = json.dumps(envelope, ensure_ascii=False, separators=(',', ':'))
    if len(text.encode('utf-8')) > MAX_OUTPUT:
        preview = doc.get('text') or doc.get('trader_text_untrusted')
        envelope['result'] = dict(state='partial', reason='output_truncated', source_state=doc.get('state'))
        if isinstance(preview, str):
            envelope['result']['preview'] = preview[:1200]
        text = json.dumps(envelope, ensure_ascii=False, separators=(',', ':'))
    return result(text, error)


def _failure(state, reason, **fields):
    return _answer(dict(state=state, reason=reason), error=True, **fields)


def _access(tools):
    try:
        if P.book_id(tools) != P.INVEST_BOOK or P.role_of(tools) != P.INVEST_ROLE:
            return _failure('refused', 'investor_role_or_book_required')
    except (OSError, sqlite3.Error):
        return _failure('unknown', 'investor_roster_unavailable')
    if P.path_of(tools, 'omo_pipeline_db') is None:
        return _failure('unknown', 'invest_receipts_unavailable')
    if P._now(tools) is None:
        return _failure('unknown', 'clock_unavailable')
    return None


def _research_tool(handler):
    @wraps(handler)
    def checked(tools, *args, **kwargs):
        denied = _access(tools)
        if denied is not None:
            return denied
        subject = kwargs.get('subject')
        if subject is not None and not (isinstance(subject, str) and len(subject) <= 600):
            return _failure('refused', 'subject_invalid')
        return handler(tools, *args, **kwargs)
    return checked


def _response(reply):
    try:
        raw = json.loads(reply['content'][0]['text'])
        if isinstance(raw, dict):
            return raw, reply['isError'] or raw.get('state') in ('unknown', 'refused')
    except (KeyError, IndexError, TypeError, ValueError, RecursionError):
        pass
    return dict(state='unknown', reason='research_response_unavailable'), True


def _record(tools, doc, *, kind, query, scope=None, source_url=None, text=None, structured=None,
            observed_at=None, observed_basis='unknown', measured_at_retrieval=False, evidence_cutoff=None,
            answer_reason=None, **audit):
    denied = _access(tools)
    if denied is not None:
        return denied
    now = P._now(tools)
    if now is None:
        return _failure('unknown', 'clock_unavailable')
    if evidence_cutoff is not None and now < evidence_cutoff:
        return _failure('unknown', 'clock_regressed')
    structured = doc if structured is None else structured
    if measured_at_retrieval:
        observed_at, observed_basis = now, 'measured'
    elif not finite(observed_at):
        observed_at, observed_basis = None, 'unknown'
    reply_fields = {'reason': answer_reason} if answer_reason else {}
    try:
        if text is None:
            text = json.dumps(structured, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        with closing(sqlite3.connect(P.path_of(tools, 'omo_pipeline_db'), timeout=2.)) as conn:
            receipt_id = R.record(conn, actor_id=tools.actor, kind=kind, source_url=source_url,
                                  text=text, now=now, query=query, scope=scope or {}, structured=structured,
                                  observed_at=observed_at, observed_basis=observed_basis,
                                  wake_context=tools.plugin_state.get('receipt_wake'), **audit)
    except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError, RecursionError):
        return _answer(doc, error=True, receipt_reason='invest_receipts_unavailable', **reply_fields)
    return _answer(doc, receipt_id=receipt_id, **reply_fields)


def _https_url(value):
    if not isinstance(value, str) or re.search(r'[\x00-\x1f\x7f]', value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme == 'https' and parts.hostname and parts.username is None and parts.password is None:
            _ = parts.port
            return parts
    except ValueError:
        pass
    return None


def _http_class(doc):
    final, response = doc.get('url'), doc.get('response_url')
    status = doc.get('status')
    if (doc.get('state') != 'known' or _https_url(final) is None or _https_url(response) is None
            or urldefrag(final).url != urldefrag(response).url or type(status) is not int):
        return 'status_unknown'
    if 200 <= status <= 299:
        return 'success'
    if 300 <= status <= 399:
        return 'redirect'
    if 400 <= status <= 499:
        return 'client_error'
    if 500 <= status <= 599:
        return 'server_error'
    return 'status_unknown'


def _page_observations(doc):
    return {key: doc[key] for key in ('url', 'response_url', 'status', 'title', 'offset', 'text_length',
                                       'next_offset', 'truncated', 'text') if key in doc}


def _web_entities(text):
    addresses = (match.group() for match in R._ADDRESS.finditer(text))
    return list(dict.fromkeys(address.lower() if CH.EVM_ADDRESS.fullmatch(address) else address
                              for address in addresses if CH.EVM_ADDRESS.fullmatch(address) or C.ADDRESS.fullmatch(address)
                              or CH.MOVE_TYPE.fullmatch(address)))[:100]


def _browse_target(url):
    parts = _https_url(url)
    origin = (parts.hostname.rstrip('.'), parts.port or 443)
    return origin, (origin, parts.path or '/', parts.query)


def _browse_block(tools, url):
    origin, key = _browse_target(url)
    if origin in tools.plugin_state.get('browse_rate_stops', ()):
        return dict(state='unknown', reason='browser_origin_rate_limited',
                    hint='This origin returned 429. Use existing evidence for the rest of this wake.')
    if key in tools.plugin_state.get('browse_refused_urls', ()):
        return dict(state='unknown', reason='browser_url_refused_this_wake',
                    hint='This URL already failed. Use a verified alternative or record the evidence gap.')
    return None


def _remember_browse_status(tools, requested, final, status):
    if status in (403, 404, 429):
        origin, final_key = _browse_target(final)
        _, request_key = _browse_target(requested)
        tools.plugin_state.setdefault('browse_refused_urls', set()).update((request_key, final_key))
        if status == 429:
            tools.plugin_state.setdefault('browse_rate_stops', set()).add(origin)


def _read_page(tools, url, offset):
    if _https_url(url) is None or type(offset) is not int or offset < 0:
        return dict(state='refused', reason='https_url_and_offset_required'), 'status_unknown'
    blocked = _browse_block(tools, url)
    if blocked is not None:
        return blocked, 'status_unknown'
    doc, error = _response(tools._browse(url, offset=offset))
    classification = _http_class(doc)
    if classification == 'client_error' and doc['status'] == 429:
        _remember_browse_status(tools, url, doc['url'], 429)
    if (error and doc.get('reason') == 'Error' and isinstance(detail := doc.get('detail'), str)
            and 'net::ERR_TUNNEL_CONNECTION_FAILED' in detail):
        _, key = _browse_target(url)
        tools.plugin_state.setdefault('browse_refused_urls', set()).add(key)
        return dict(state='unknown', reason='browser_tunnel_unavailable',
                    hint='Check the current official hostname or use other evidence.'), 'status_unknown'
    if classification == 'success' and (error or not isinstance(doc.get('text'), str)):
        classification = 'status_unknown'
    return doc, classification


def _x_parts(url):
    parts = _https_url(url)
    if parts and parts.port in (None, 443) and _x_host(parts.hostname):
        return parts
    return None


def _x_host(host):
    return host.rstrip('.').removeprefix('www.').removeprefix('mobile.') in _X_HOSTS


def _fields(value):
    return value if isinstance(value, dict) else {}


def _string(value):
    return value if isinstance(value, str) else None


def _media_alt_text(media):
    descriptions = []
    for kind in ('all', 'photos', 'videos'):
        items = _fields(media).get(kind)
        if isinstance(items, list):
            for item in items:
                item = _fields(item)
                alt = item.get('alt_text') or item.get('altText') or item.get('alt')
                if isinstance(alt, str) and alt:
                    descriptions.append(alt)
    return list(dict.fromkeys(descriptions))


def _x_fields(payload, handle, status_id):
    if not isinstance(payload, dict) or payload.get('code') != 200:
        return None
    tweet = _fields(payload.get('tweet') or payload.get('status')) if status_id else {}
    author = _fields(tweet.get('author') if status_id else payload.get('user'))
    screen_name, name = author.get('screen_name'), author.get('name')
    if not isinstance(screen_name, str) or not re.fullmatch(_X_HANDLE, screen_name) or not isinstance(name, str):
        return None
    fields = dict(author_handle=screen_name, author_name=name)
    if status_id is None:
        if screen_name.lower() != handle.lower():
            return None
        return dict(fields, bio=_string(author.get('description')))
    text = _string(tweet.get('text'))
    if tweet.get('id') != status_id or text is None:
        return None
    reply = next((_fields(tweet.get(key))['text'] for key in ('reply', 'replied_to', 'replying_to')
                  if isinstance(_fields(tweet.get(key)).get('text'), str)), None)
    counts = {}
    for output, field in (('likes', 'likes'), ('reposts', 'retweets'), ('views', 'views')):
        count = tweet.get(field)
        counts[output] = count if type(count) is int and count >= 0 else None
    return dict(fields, post_text=text, created_at=_string(tweet.get('created_at')),
                quoted_text=_string(_fields(tweet.get('quote')).get('text')), replied_text=reply,
                media_alt_text=_media_alt_text(tweet.get('media')), **counts)


def _x_observed_at(timestamp, created_at, now):
    if type(timestamp) is not int or now is None or not 0 < timestamp <= now:
        return None
    if created_at:
        try:
            corroborated = datetime.strptime(created_at, '%a %b %d %H:%M:%S %z %Y')
        except ValueError:
            pass  # Unrecognized display dates cannot set the observation time.
        else:
            if corroborated.timestamp() != timestamp:
                return None
    return timestamp


def _captured_json(page, error, target):
    raw = page.get('text')
    if (error or _http_class(page) != 'success' or page.get('url') != target or page.get('response_url') != target
            or not isinstance(raw, str)):
        return None
    try:
        if len(raw.encode('utf-8')) <= MAX_OUTPUT:
            return json.loads(raw)
    except (ValueError, RecursionError):
        pass
    return None


def _read_x(tools, url, offset, subject, handle, status_id):
    if status_id is None:
        target = f'{_FX_ORIGIN}/2/profile/{handle}'
    elif handle is None:
        target = f'{_FX_ORIGIN}/2/status/{status_id}'
    else:
        target = f'{_FX_ORIGIN}/{handle}/status/{status_id}'
    # X handles are case-insensitive; failure suppression uses the actual API route.
    failure_key = target.lower()
    blocked = _browse_block(tools, failure_key)
    if blocked is not None:
        return _answer(blocked, error=True, http_class='status_unknown')
    page, error = _response(tools._browse_json(target))
    payload = _captured_json(page, error, target)
    fields = _x_fields(payload, handle, status_id)
    if fields is None:
        exact = page.get('url') == target and page.get('response_url') == target
        status = page.get('status') if exact else None
        if isinstance(payload, dict) and type(payload.get('code')) is int and 400 <= payload['code'] <= 599:
            status = payload['code']
        if exact:
            _remember_browse_status(tools, failure_key, failure_key, status)
        failure = dict(state='unknown', reason='x_reader_unavailable', status=status, url=target, original_url=url)
        if exact and page.get('proxy_refusal'):
            failure['proxy_refusal'] = page['proxy_refusal']
        return _answer(failure, error=True, http_class=_http_class(page) if exact else 'status_unknown')
    fields['original_url'] = url
    capture = dict(url=target, response_url=target, status=page['status'], **fields)
    post = _fields(payload.get('tweet') or payload.get('status'))
    timestamp = post.get('created_timestamp') if status_id else None
    if type(timestamp) is int:
        capture['created_timestamp'] = timestamp
    observation = _x_observed_at(timestamp, fields.get('created_at'), P._now(tools))
    return _record(tools, dict(state='known', url=target, status=page['status'], **fields),
                   kind='web', source_url=target, text=page['text'], structured=capture,
                   query=dict(url=url, offset=offset), scope=dict(entities=_web_entities(R.api_evidence_text('fx', capture))),
                   requested_url=url, http_status=page['status'], caller_subject=subject,
                   observed_at=observation, observed_basis='published' if observation is not None else 'unknown',
                   evidence_cutoff=observation, api_capture=True)


def _read_pump(tools, url, offset, subject, mint):
    target = pump_page.coin_url(mint)
    blocked = _browse_block(tools, target)
    if blocked is not None:
        return _answer(blocked, error=True, http_class='status_unknown')
    tools._browser_visit(target)
    page, error = _response(tools._run_tool([SANDBOX_PYTHON, '-I', RELEASE+'desk/pump_page.py', mint], timeout_s=35))
    classification = _http_class(page)
    if page.get('reason') == 'pump_http_status' and page.get('url') == page.get('response_url') == target:
        _remember_browse_status(tools, target, target, page.get('status'))
    if (page.get('state') == 'unknown' and page.get('reason') == 'pump_parse_failed'
            and page.get('status') == 200 and page.get('url') == target):
        return None
    coin, digest = page.get('coin'), page.get('sha256')
    if (error or classification != 'success' or page.get('url') != target or page.get('response_url') != target
            or not isinstance(coin, dict) or coin.get('mint') != mint
            or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
        return _answer(page, error=True, http_class=classification, reason=_PUMP_UNAVAILABLE)
    fields = dict(coin, original_url=url)
    capture = dict(url=target, response_url=target, status=page['status'], **fields)
    try:
        capture_size = len(canonical_json(dict(capture, pump_capture_sha256='0'*64)))
    except ValueError:
        return _answer(dict(state='unknown', reason='pump_capture_invalid'), error=True, reason=_PUMP_UNAVAILABLE)
    if capture_size > R.STRUCTURED_MAX:
        return _answer(dict(state='unknown', reason='response_too_large'), error=True, reason=_PUMP_UNAVAILABLE)
    observation = R.api_created_at('pump', fields.get('created_timestamp'))
    now = P._now(tools)
    if now is None or observation is not None and observation > now:
        observation = None
    return _record(tools, dict(state='known', url=target, status=page['status'], **fields),
                   kind='web', source_url=target, text='', structured=capture, raw_sha256=digest,
                   query=dict(url=url, offset=offset), scope=dict(network='solana', mint=mint),
                   requested_url=url, http_status=page['status'], caller_subject=subject,
                   observed_at=observation, observed_basis='published' if observation is not None else 'unknown',
                   evidence_cutoff=observation, api_capture=True)


def _reader_needed(doc, classification):
    if doc.get('proxy_refusal'):
        return False
    if classification == 'client_error' and doc.get('status') == 403:
        return True
    text = doc.get('text')
    return classification == 'success' and isinstance(text, str) and (not text.strip() or _JS_SHELL.fullmatch(text.strip()))


def _read_jina(tools, target, subject):
    url = f'https://{NR.JINA_HOST}/' + target
    payload, reason = _read_invest_provider(tools, url, _invest_deadline(tools, 18), 4)
    fields = providers.jina_fields(payload, target)
    if fields is None:
        return None, reason or 'jina_reader_unavailable'
    return _record(tools, fields, kind='third_party_render', source_url=url, text=fields['text'], requested_url=target,
                   scope=dict(entities=_web_entities(fields['text'])), query=dict(url=target), http_status=200,
                   caller_subject=subject), None


@_research_tool
def browse(tools, url, offset=0, subject=None):
    answer_reason = None
    parsed = _https_url(url)
    if parsed is None or type(offset) is not int or offset < 0:
        return _failure('refused', 'https_url_and_offset_required', http_class='status_unknown')
    if NR.jina_host(parsed.hostname):
        return _failure('refused', 'direct_reader_refused', http_class='status_unknown')
    parts = _x_parts(url)
    if parts:
        if match := _X_ID_PATH.fullmatch(parts.path):
            return _read_x(tools, url, offset, subject, None, match[1])
        if match := _X_PATH.fullmatch(parts.path):
            handle, status_id = match.groups()
            if status_id is not None or handle.lower() not in _X_PROFILE_RESERVED:
                return _read_x(tools, url, offset, subject, handle, status_id)
    if (parsed and parsed.hostname in R.PUMP_PAGE_HOSTS and parsed.port in (None, 443)
            and parsed.path.startswith('/coin/')):
        mint = parsed.path.removeprefix('/coin/').removesuffix('/')
        if not C.ADDRESS.fullmatch(mint):
            return _failure('refused', 'pump_mint_invalid', http_class='status_unknown')
        reply = _read_pump(tools, url, offset, subject, mint)
        if reply is not None:
            return reply
        answer_reason = _PUMP_UNAVAILABLE
    doc, classification = _read_page(tools, url, offset)
    final_parts = _https_url(doc.get('url'))
    if final_parts and NR.jina_host(final_parts.hostname):
        return _failure('refused', 'direct_reader_refused', http_class='status_unknown')
    if offset == 0 and _reader_needed(doc, classification):
        target = NR.reader_url(url)
        if target is not None and target == NR.reader_url(doc.get('url')):
            rendered, reason = _read_jina(tools, target, subject)
            if rendered is not None:
                return rendered
            if reason == 'reader_origin_rate_limited':
                _remember_browse_status(tools, url, target, 429)
            if classification != 'success' or reason != 'provider_read_unavailable':
                answer_reason = reason
    if classification != 'success':
        if classification == 'client_error' and doc['status'] in (403, 404):
            _remember_browse_status(tools, url, doc['url'], doc['status'])
        reply_fields = {'reason': answer_reason} if answer_reason else {}
        return _answer(doc, error=True, http_class=classification, **reply_fields)
    final = doc['url']
    host = _https_url(final).hostname.rstrip('.')
    kind = 'repo' if host in ('github.com', 'api.github.com') else 'web'
    return _record(tools, doc, kind=kind, source_url=final, text=doc['text'], query=dict(url=url, offset=offset),
                   scope=dict(entities=_web_entities(doc['text'])), structured=_page_observations(doc),
                   requested_url=url if url != final else None, http_status=doc['status'], caller_subject=subject,
                   answer_reason=answer_reason)


@_research_tool
def web_search(tools, query, subject=None):
    if not isinstance(query, str) or not query.strip() or len(query) > 400:
        return _failure('refused', 'query_invalid')
    doc, error = _response(tools._web_search(query))
    if error or doc.get('state') != 'known' or not isinstance(doc.get('results'), list):
        return _answer(doc, error=True)
    return _record(tools, doc, kind='search', query=dict(query=query), caller_subject=subject)


@_research_tool
def market_data(tools, mint=None, pool=None, chain='solana', subject=None):
    doc, error = _response(market._market_data(tools, mint, pool, chain, clock=lambda: P._now(tools)))
    claim = doc.get('provider_claim')
    if error or doc.get('state') != 'known' or not isinstance(claim, dict):
        return _answer(doc, error=True)
    reserves = claim.get('reserves')
    base = reserves.get('base_token') if isinstance(reserves, dict) else None
    pair = claim.get('pair')
    if not CH.valid_chain(chain) or not CH.valid_address(base) or not CH.valid_address(pair) or not finite(doc.get('fetched_at')):
        return _answer(doc, error=True, receipt_reason='market_scope_unverified')
    return _record(tools, doc, kind='market', scope=dict(network=chain, mint=base),
                   query=dict(mint=mint, pool=pool, chain=chain), structured=dict(doc, provider='dexscreener', pool=pair),
                   observed_at=doc['fetched_at'], observed_basis='measured', evidence_cutoff=doc['fetched_at'],
                   caller_subject=subject)


def _invest_deadline(tools, seconds):
    deadline = time.monotonic() + seconds
    wake_deadline = getattr(tools, 'pace_deadline', None)
    return min(deadline, wake_deadline) if finite(wake_deadline) else deadline


def _read_invest_provider(tools, url, deadline, pace):
    while (remaining := deadline - time.monotonic()) >= .1:
        parts = urlsplit(url)
        child_input = {}
        if parts.hostname == NR.JINA_HOST:
            directory = Path(tools.db_path).resolve().parent
            token = NR.gates(directory)[NR.JINA_HOST].store.issue_reader(parts.path.encode('ascii'))
            if token is None:
                return None, 'quote_pace_unavailable'
            child_input['input_bytes'] = token
        tools._browser_visit(url)
        timeout = min(remaining, 30.)
        page, error = _response(tools._run_tool([SANDBOX_PYTHON, '-I', RELEASE+'desk/invest_providers.py',
                                                url, str(timeout)], timeout_s=max(1, int(timeout)+1),
                                               output_limit=providers.WIRE_LIMIT, **child_input))
        refusal, status = page.get('proxy_refusal'), page.get('status')
        if status == 429 or refusal == 'quote_provider_stop':
            return None, 'quote_provider_stop'
        if status == 403 and refusal == 'quote_paced' and page.get('url') == page.get('response_url') == url:
            if time.monotonic() + pace >= deadline:
                break
            time.sleep(pace)
            continue
        if (not error and status == 200 and isinstance(raw := page.get('text'), str)
                and page.get('url') == page.get('response_url') == url and len(raw.encode('utf-8')) <= providers.BODY_LIMIT):
            try:
                return json.loads(raw), None
            except (ValueError, RecursionError):
                pass
        if 'response_too_large' in (refusal, page.get('reason')):
            return None, 'response_too_large'
        if refusal == 'reader_origin_rate_limited':
            return None, refusal
        return None, 'provider_read_unavailable'
    return None, 'quote_local_deadline'


def _measured_holders(tools, mint, subject):
    lock, sample = tools.plugin_state.setdefault('holder_samples', {}).setdefault(mint, (Lock(), {}))
    with lock:
        now = P._now(tools)
        if now is not None and 'at' in sample and 0 <= now - sample['at'] < C.TTL:
            return sample['reply']
        reply, at = _fetch_measured_holders(tools, mint, subject)
        if at is not None and not reply['isError']:
            sample.update(at=at, reply=reply)
        return reply


def _fetch_measured_holders(tools, mint, subject):
    desk = P.path_of(tools, 'desk_db')
    cluster_db = CW.config_path(tools.cfg, desk) if desk is not None else None
    deadline = _invest_deadline(tools, IH.WAIT_S)

    def public():
        return (CW.PublicChain(cluster_db.with_name('cluster_public_rpc.db'), deadline)
                if cluster_db is not None and time.monotonic() < deadline else None)

    doc = IH.read(None, public, mint, deadline=deadline)
    asof = doc.get('asof')
    at = asof.get('at') if isinstance(asof, dict) else None
    if doc.get('state') != 'partial' or not isinstance(doc.get('items'), list) or not finite(at):
        return _answer(doc, error=True), None
    count_at = P._now(tools)
    count = IH.cached_count(cluster_db, mint, doc.get('token_program'), count_at) if count_at is not None else None
    if count is not None:
        doc.update(total_holder_count=count['count'], total_holder_count_observation=count)
    reply = _record(tools, doc, kind='chain', query=dict(mint=mint), scope=dict(network='solana', mint=mint),
                    structured=doc, observed_at=at, observed_basis='measured', caller_subject=subject)
    return reply, at if doc.get('owners') == 'known' else None


def _provider_report(tools, fields, reason, url, network, mint, subject=None):
    if fields is None:
        return dict(state='unknown', reason=reason or 'provider_identity_unverified')
    if fields['state'] != 'known':
        return fields
    if fields.get('provider_as_of') is not None and not 0 < fields['provider_as_of'] <= (P._now(tools) or 0):
        fields = dict(fields, provider_as_of=None)
    reply, error = _response(_record(tools, fields, kind='provider_metrics', source_url=url,
                                    query=dict(network=network, mint=mint), scope=dict(network=network, mint=mint),
                                    caller_subject=subject, http_status=200))
    return (dict(fields, receipt_id=reply['receipt_id']) if not error else
            dict(state='unknown', reason=reply.get('receipt_reason', 'invest_receipts_unavailable')))


def _solana_provider_reports(tools, mint, subject):
    jupiter, reason = SQ.token_info(lambda url: _response(tools._browse_json(url)), mint,
                                   deadline=_invest_deadline(tools, SQ.WAIT_S))
    metadata = _provider_report(tools, providers.jupiter_fields(jupiter) if jupiter is not None else None,
                                reason, SQ.TOKEN_INFO + '?query=' + mint, 'solana', mint, subject)
    url = f'{providers.RUGCHECK}/v1/tokens/{mint}/report'
    row, reason = _read_invest_provider(tools, url, _invest_deadline(tools, 12), 2)
    risk = _provider_report(tools, providers.rugcheck_fields(row, mint), reason, url, 'solana', mint, subject)
    return dict(jupiter=metadata, rugcheck=risk)


def _blockscout_client(tools, wait_s):
    key = BS.research_key(tools.cfg.get('research_env_file'))
    return BS.Client(Path(tools.db_path).resolve().parent, key, deadline=_invest_deadline(tools, wait_s)) if key else None


def _blockscout_report(tools, address, *, holders, subject=None):
    address = providers._evm(address)
    if address is None:
        return _failure('refused', 'bad_arguments')
    client = _blockscout_client(tools, 12)
    if client is None:
        return _failure('unknown', 'provider_key_missing')
    read, project = (client.holders, BS.holder_fields) if holders else (client.token, BS.token_fields)
    raw, reason = read(address)
    if raw is None:
        return _failure('unknown', reason)
    fields = project(raw, address)
    if fields is None:
        return _failure('unknown', 'provider_data_unverified')
    url = BS.holder_url(address) if holders else BS.TOKEN_ROOT + address
    identity = dict(network=BS.NETWORK, mint=address)
    return _record(tools, fields, kind='provider_metrics', source_url=url, query=identity, scope=identity,
                   caller_subject=subject, http_status=200)


@_research_tool
def chain_token_holders(tools, mint, subject=None, network='solana', coverage='measured'):
    if network == BS.NETWORK:
        return _blockscout_report(tools, mint, holders=True, subject=subject)
    if network != 'solana':
        return _failure('unknown', 'unsupported_network', supported_networks=['solana', BS.NETWORK])
    if CW.RC._decode(mint) is None or coverage not in ('measured', 'provider_only'):
        return _failure('refused', 'bad_arguments')
    reports = _solana_provider_reports(tools, mint, subject)
    has_report = any(report['state'] == 'known' for report in reports.values())
    if coverage == 'provider_only':
        state, reason = ('partial', 'measured_sample_not_requested') if has_report else ('unknown', 'provider_metrics_unavailable')
        return _answer(dict(state=state, reason=reason, measured=None, provider_reports=reports), error=not has_report)
    envelope, error = _response(_measured_holders(tools, mint, subject))
    measured = C._dict(envelope.get('result'))
    if not error:
        return _answer(dict(measured, provider_reports=reports), receipt_id=envelope.get('receipt_id'))
    if not has_report:
        return _answer(dict(measured, provider_reports=reports), error=True)
    return _answer(dict(state='partial', reason=measured.get('reason'), measured=measured, provider_reports=reports))


@_research_tool
def invest_token_security(tools, network, address, coverage='measured'):
    if network == 'solana':
        return chain_token_holders(tools, mint=address, coverage=coverage)
    if network == BS.NETWORK:
        return _blockscout_report(tools, address, holders=False)
    chain = providers.GOPLUS_CHAINS.get(network) if isinstance(network, str) else None
    if chain is None:
        return _failure('unknown', 'unsupported_network', supported_networks=['solana', *providers.GOPLUS_CHAINS, BS.NETWORK])
    mint = providers._evm(address)
    if mint is None or coverage != 'measured':
        return _failure('refused', 'bad_arguments')
    url = f'{providers.GOPLUS}/{chain}?contract_addresses={mint}'
    row, reason = _read_invest_provider(tools, url, _invest_deadline(tools, 12), 3)
    report = _provider_report(tools, providers.goplus_fields(row, mint), reason, url, network, mint)
    return _answer(report, receipt_id=report.get('receipt_id'), error=report['state'] != 'known')


def _chain_quote_decimals(tools, journal, mint, now, deadline):
    if mint == CW.RC.WSOL:
        return 9, 'wrapped_sol'
    try:
        with closing(P.ro(journal)) as db:
            rows = db.execute('''SELECT structured FROM invest_receipts WHERE actor_id=? AND network='solana' AND mint=?
                                 AND kind='chain' AND observed_basis='measured' AND observed_at BETWEEN 0 AND ? AND retrieved_at<=?
                                 ORDER BY observed_at DESC LIMIT 12''', (tools.actor, mint, now, now))
            for (raw,) in rows:
                if raw is None:
                    continue
                doc = json.loads(raw)
                if (isinstance(doc, dict) and doc.get('tool') == 'chain_token_holders'
                        and doc.get('token_program') in (CW.TOKEN, CW.TOKEN_2022)
                        and type(value := doc.get('decimals')) is int and 0 <= value <= 255):
                    return value, 'holder_receipt'
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        pass
    desk = P.path_of(tools, 'desk_db')
    started = time.monotonic()
    if desk is None or started >= deadline:
        return None, None
    deadline = min(deadline, started + SQ.CHAIN_LOOKUP_S)
    path = CW.config_path(tools.cfg, desk).with_name('cluster_public_rpc.db')
    try:
        client = CW.PublicChain(path, deadline)
        params = [[mint], dict(encoding='jsonParsed', commitment='finalized')]
        result, _, _ = client._paced_call('getMultipleAccounts', params, deadline, [])
        rows = C._dict(result).get('value')
        if isinstance(rows, list) and len(rows) == 1:
            value = IH._snapshot(rows, mint, [])
            if value is not None:
                return value[2], 'solana_public_rpc'
    except (OSError, sqlite3.Error, C._Refused):
        pass
    return None, None


def _decimal_result(mint, value, source, cached):
    if cached is not None and value != cached:
        return dict(state='refused', reason='sell_quote_decimals_conflict', network='solana', mint=mint,
                    observed_decimals=value, cached_decimals=cached, token_decimals_source=source)
    return dict(state='known', token_decimals=value, token_decimals_source=source)


def _quote_decimals(tools, mint, now, deadline, fetch):
    journal = P.path_of(tools, 'omo_pipeline_db')
    value, source = _chain_quote_decimals(tools, journal, mint, now, deadline)
    verified = SQ.cached_decimals(journal, mint)
    legacy = SQ.cached_decimals(journal, mint, legacy=True)
    if value is not None:
        conflict = next((cached for cached in (verified, legacy) if cached is not None and cached != value), None)
        if conflict is None and source != 'wrapped_sol':
            conflict = SQ.remember_decimals(journal, mint, value)
        return _decimal_result(mint, value, source, conflict)
    if verified is not None:
        return _decimal_result(mint, verified, 'verified_cache', legacy)
    value, reason = SQ.token_decimals(fetch, mint, deadline=deadline)
    if value is not None:
        # A concurrent quote can record chain proof while this request is in flight.
        verified = SQ.cached_decimals(journal, mint)
        if verified == value:
            return _decimal_result(mint, verified, 'verified_cache', legacy)
        return _decimal_result(mint, value, 'jupiter_token_info_unconfirmed', verified if verified is not None else legacy)
    if reason not in ('quote_provider_stop', 'quote_local_deadline'):
        reason = 'sell_quote_decimals_unavailable'
    return dict(state='unknown', reason=reason)


def _recorded_evm_decimals(tools, network, mint, now):
    """Read exact recent GoPlus reports and accept a host chain proof if supplied by a future EVM producer."""
    chain = reported = None
    try:
        with closing(P.ro(P.path_of(tools, 'omo_pipeline_db'))) as conn:
            rows = conn.execute('''SELECT kind,observed_basis,observed_at,retrieved_at,structured FROM invest_receipts
                WHERE actor_id=? AND network=? AND mint=? AND kind IN ('chain','provider_metrics') AND retrieved_at<=?
                AND structured IS NOT NULL ORDER BY retrieved_at DESC,rowid DESC LIMIT 50''', (tools.actor, network, mint, now))
            for kind, basis, observed, retrieved, raw in rows:
                doc = C._dict(json.loads(raw))
                value = doc.get('decimals')
                if type(value) is not int or not 0 <= value <= 255:
                    continue
                if (chain is None and kind == 'chain' and basis == 'measured' and finite(observed) and 0 < observed <= retrieved
                        and doc.get('tool') == 'chain_token_decimals'):
                    chain = value
                if (reported is None and kind == 'provider_metrics' and now - retrieved <= 86400
                        and doc.get('provider') == 'goplus' and doc.get('scope_basis') == 'exact_echo'):
                    reported = value
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        pass
    return chain, reported


def _evm_sell_quote(tools, network, address, values, reference_at, deadline):
    slug, stable, stable_decimals = NR.OPENOCEAN_CHAINS[network]
    chain, reported = _recorded_evm_decimals(tools, network, address, reference_at)
    if chain is not None and reported is not None and chain != reported:
        return _answer(dict(state='refused', reason='sell_quote_decimals_conflict', network=network, mint=address,
                            observed_decimals=chain, provider_decimals=reported), error=True)
    verified = chain if chain is not None else reported
    snap, fetched_at, _ = market.M.read_pair(mint=address, chain=network)
    snap = C._dict(snap)
    price = snap.get('price_usd')
    now = P._now(tools)
    if (not CH.same_address(C._dict(snap.get('reserves')).get('base_token'), address)
            or not finite(price) or price <= 0 or now is None or not finite(fetched_at) or not -1 <= now-fetched_at <= 60):
        return _failure('unknown', 'sell_quote_reference_unavailable')
    quotes, failures = [], []
    reason = None
    for size in values:
        with localcontext() as context:
            context.prec = 96
            amount = size / Decimal(str(price))
            if amount >= 10**36:
                failures.append(dict(requested_usd=float(size), reason='quote_amount_unavailable'))
                continue
            # Six fractional digits cover common ERC-20 precisions before the first exact echo arrives.
            precision = min(18, verified) if verified is not None else 6
            amount = amount.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_DOWN)
        if not amount:
            failures.append(dict(requested_usd=float(size), reason='quote_amount_unavailable'))
            continue
        amount_text = format(amount, 'f')
        if '.' in amount_text:
            amount_text = amount_text.rstrip('0').rstrip('.')
        params = dict(inTokenAddress=address, outTokenAddress=stable, amount=amount_text, gasPrice=3)
        url = f'https://{NR.OPENOCEAN_HOST}/v4/{slug}/quote?' + urlencode(params)
        data, reason = _read_invest_provider(tools, url, deadline, 3)
        if reason:
            break
        quote = providers.openocean_fields(data, address, stable, stable_decimals, amount)
        if quote is None:
            failures.append(dict(requested_usd=float(size), reason='quote_unavailable'))
            continue
        decimals = quote['token_decimals']
        if verified is not None and decimals != verified:
            return _answer(dict(state='refused', reason='sell_quote_decimals_conflict', network=network, mint=address,
                                observed_decimals=verified, provider_decimals=decimals), error=True)
        verified = decimals
        at = P._now(tools)
        if at is None:
            return _failure('unknown', 'clock_unavailable')
        reference_value = amount * Decimal(str(price))
        outside = abs(Decimal(quote['expected_usdc']) - reference_value) > reference_value / 2
        quotes.append(dict(quote, requested_usd=float(size), fetched_at=at, source_url=url,
                           reference_input_value_usd=float(reference_value), price_deviation_over_50pct=outside))
    doc = dict(state='known' if len(quotes) == len(values) else 'partial' if quotes else 'unknown',
               reason=reason or ('quote_unavailable' if failures else None), quotes=quotes, failed_sizes=failures,
               reference_source='dexscreener', reference_at=fetched_at, unit_price_reference_usd=price,
               provider='openocean', observed_basis='provider_reported', token_decimals=verified,
               token_decimals_source='chain_receipt' if chain is not None else 'goplus_unconfirmed' if reported is not None
               else 'openocean_unconfirmed', output_token=stable, gas_price_input_gwei=3)
    if not quotes:
        return _answer(doc, error=True)
    return _record(tools, doc, kind='provider_metrics', source_url=quotes[0]['source_url'],
                   query=dict(network=network, mint=address, usd_sizes=[float(value) for value in values]),
                   scope=dict(network=network, mint=address), evidence_cutoff=max(row['fetched_at'] for row in quotes))


def _robinhood_sell_quote(tools, mint, values):
    address = providers._evm(mint)
    if address is None or address == BS.USDC or values is None:
        return _failure('refused', 'sell_quote_arguments_invalid')
    client = _blockscout_client(tools, 30)
    if client is None:
        return _failure('unknown', 'provider_key_missing')
    snap, reference_at, _ = market.M.read_pair(mint=address, chain=BS.NETWORK)
    snap = C._dict(snap)
    price = snap.get('price_usd')
    now = P._now(tools)
    if (not CH.same_address(C._dict(snap.get('reserves')).get('base_token'), address)
            or not finite(price) or price <= 0 or now is None or not finite(reference_at) or not -1 <= now-reference_at <= 60):
        return _failure('unknown', 'sell_quote_reference_unavailable')
    block, reason = client.latest_block()
    if block is None:
        return _failure('unknown', reason)
    height, block_at = block
    now = P._now(tools)
    if now is None or not 0 < block_at <= now or now - block_at > 60:
        return _failure('unknown', 'quote_block_stale')
    output, reason = client.bridge_output(height)
    if output is None:
        return _failure('unknown', reason)
    output_decimals, reason = client.decimals(output, height)
    if output_decimals != BS.USDC_DECIMALS:
        return _failure('unknown', reason or 'quote_output_unverified')
    decimals, reason = client.decimals(address, height)
    if decimals is None:
        return _failure('unknown', reason)

    quotes, failures = [], []
    for size in values:
        with localcontext() as context:
            context.prec = 400
            atomic = (size / Decimal(str(price))).scaleb(decimals).to_integral_value(rounding=ROUND_DOWN)
        if not 0 < atomic < 1 << 256:
            failures.append(dict(requested_usd=float(size), reason='quote_amount_unavailable'))
            continue
        out, reason = client.quote(address, int(atomic), height)
        if out is None:
            failures.append(dict(requested_usd=float(size), reason=reason))
            break
        amount = out / 10**output_decimals
        quotes.append(dict(requested_usd=float(size), input_amount_atomic=str(int(atomic)),
                           output_amount_atomic=str(out), expected_usdc=amount,
                           price_deviation_over_50pct=abs(amount / float(size) - 1) > .5))
    if not quotes:
        return _failure('unknown', failures[-1]['reason'])
    now = P._now(tools)
    if now is None or not 0 <= now - block_at <= 60 or not -1 <= now - reference_at <= 60:
        return _failure('unknown', 'quote_block_stale')
    doc = dict(state='partial', reason=failures[-1]['reason'] if failures else 'quote_indicative',
               provider='blockscout', network=BS.NETWORK, chain_id=BS.CHAIN_ID, mint=address, router=BS.ROUTER,
               route=[address, output], quote_kind='v2_reserve_quote', sellability='unknown',
               output_token=output, output_symbol='USDC', output_basis='canonical_bridge_echo',
               token_decimals=decimals, block_height=height, block_at=block_at,
               reference_source='dexscreener', reference_usd=price, reference_at=reference_at,
               quotes=quotes, failures=failures)
    return _record(tools, doc, kind='provider_metrics', source_url=BS.RPC_URL,
                   query=dict(network=BS.NETWORK, mint=address, usd_sizes=[float(value) for value in values]),
                   scope=dict(network=BS.NETWORK, mint=address), observed_at=block_at,
                   observed_basis='measured', evidence_cutoff=block_at)


@_research_tool
def invest_sell_quote(tools, network, mint, usd_sizes):
    supported = ['solana', *NR.OPENOCEAN_CHAINS, BS.NETWORK]
    if network not in supported:
        return _failure('unknown', 'unsupported_network', supported_networks=supported)
    values = SQ.sizes(usd_sizes)
    if network == BS.NETWORK:
        return _robinhood_sell_quote(tools, mint, values)
    if network != 'solana':
        address = providers._evm(mint)
        if address is None or address == NR.OPENOCEAN_CHAINS[network][1] or values is None:
            return _failure('refused', 'sell_quote_arguments_invalid')
        now = P._now(tools)
        if now is None:
            return _failure('unknown', 'clock_unavailable')
        return _evm_sell_quote(tools, network, address, values, now, _invest_deadline(tools, SQ.WAIT_S))
    if CW.RC._decode(mint) is None or mint == SQ.USDC or values is None:
        return _failure('refused', 'sell_quote_arguments_invalid',
                        hint='Use a Solana token and one to four distinct USD sizes from 50 to 5000.')
    deadline = time.monotonic() + SQ.WAIT_S
    wake_deadline = getattr(tools, 'pace_deadline', None)
    if finite(wake_deadline):
        deadline = min(deadline, wake_deadline)
    reference_at = P._now(tools)
    if reference_at is None:
        return _failure('unknown', 'clock_unavailable')

    def fetch(url):
        return _response(tools._browse_json(url))

    metadata = _quote_decimals(tools, mint, reference_at, deadline, fetch)
    if metadata['state'] != 'known':
        return _answer(metadata, error=True)
    snap, fetched_at, provider_reason = market.M.read_pair(mint=mint, chain='solana')
    source = C._dict(snap)
    price = source.get('price_usd')
    now = P._now(tools)
    reference_reason = None
    if snap is None:
        reference_reason = provider_reason or 'reference_unavailable'
    elif C._dict(source.get('reserves')).get('base_token') != mint:
        reference_reason = 'reference_mint_mismatch'
    elif not finite(price) or price <= 0:
        reference_reason = 'reference_price_invalid'
    elif now is None or not finite(fetched_at):
        reference_reason = 'reference_clock_unavailable'
    elif not -1 <= now-fetched_at <= 60:
        reference_reason = 'reference_stale'
    if reference_reason:
        return _answer(dict(state='unknown', reason='sell_quote_reference_unavailable',
                            reference_reason=reference_reason, network='solana', mint=mint,
                            hint='Skip this quote until a fresh positive exact-mint DexScreener reference is available.'),
                       error=True)
    doc = SQ.read(fetch, mint, values, price=price, decimals=metadata['token_decimals'],
                  deadline=deadline, observed_clock=lambda: P._now(tools))
    if not doc['quotes']:
        return _answer(doc, error=True)
    doc.update(reference_source='dexscreener', reference_at=fetched_at, token_decimals=metadata['token_decimals'],
               token_decimals_source=metadata['token_decimals_source'])
    stamps = [row['fetched_at'] for row in doc['quotes'] if finite(row['fetched_at'])]
    if len(stamps) != len(doc['quotes']):
        return _failure('unknown', 'clock_unavailable')
    return _record(tools, doc, kind='market', source_url=SQ.ENDPOINT, scope=dict(network='solana', mint=mint),
                   query=dict(network='solana', mint=mint, usd_sizes=[float(value) for value in values]),
                   observed_at=max(stamps), observed_basis='measured', evidence_cutoff=max(stamps))


@_research_tool
def chain_transaction(tools, signature, subject=None):
    return _answer(dict(state='unknown', reason='provider_off', provider='helius',
                        hint='The operator disabled the live Solana transaction provider. Skip this lookup.'), error=True)


@_research_tool
def signal_read(tools, signal_id=None, ticket_id=None, subject=None):
    doc, error = _response(CD.signal_read(tools, signal_id=signal_id, ticket_id=ticket_id))
    chain, mint = doc.get('chain'), doc.get('token')
    if (error or doc.get('state') != 'known' or not isinstance(doc.get('signal_id'), str)
            or not doc['signal_id'] or not CH.valid_chain(chain) or not CH.valid_address(mint)):
        return _answer(doc, error=True)
    at = next((doc[key] for key in ('trade_at', 'j7_at', 'recv_at') if finite(doc.get(key))), None)
    primary = ('signal_id', 'ticket_id', 'kind', 'trader_id', 'handle', 'chain', 'token', 'symbol', 'side',
               'usd', 'price_usd', 'mcap_usd', 'holding_usd', 'pnl_pct', 'tx_ref', 'trade_at', 'j7_at', 'recv_at')
    structured = {key: doc[key] for key in primary if key in doc}
    trader_text = doc.get('trader_text_untrusted')
    if isinstance(trader_text, str):
        structured['trader_text_untrusted'] = trader_text[:2000]
    return _record(tools, doc, kind='trader_signal', scope=dict(network=chain, mint=mint),
                   query=dict(signal_id=signal_id, ticket_id=ticket_id), structured=structured,
                   text=trader_text if isinstance(trader_text, str) else None, observed_at=at,
                   observed_basis='published', caller_subject=subject)


def _product_url(url, site):
    parts = _https_url(url)
    canonical = R._official_path(R._url(url))
    if parts is None or canonical is None or _listing_or_social(parts):
        return False
    host, expected = parts.hostname.rstrip('.'), site.hostname.rstrip('.')
    return ((host == expected or host.endswith('.' + expected)) and (parts.port or 443) == (site.port or 443)
            and canonical[1].lower() not in ('/', '/index.html'))


def _listing_or_social(parts):
    return parts.hostname.rstrip('.') in R.PUMP_PAGE_HOSTS or _x_host(parts.hostname)


def _product_refusal(reason, hint):
    return _answer(dict(state='refused', reason=reason, hint=hint), error=True)


def _verified_product_path(journal, identity, url, now):
    try:
        with closing(P.ro(journal)) as conn:
            final = R._official_path(R._url(url))
            return final is not None and any(R.market_anchor_matches(path, final, source_url=url)
                                             for path in R.primary_paths(conn, identity, now=now))
    except (OSError, sqlite3.Error, ValueError):
        return False


@_research_tool
def invest_product_test(tools, network, mint, url, objective, steps, observed, result, limitations):
    notes = dict(objective=objective, steps=steps, observed=observed, result=result, limitations=limitations)
    words = lambda value: isinstance(value, str) and bool(value.strip()) and len(value) <= 600
    if not CH.valid_chain(network) or not CH.valid_address(mint):
        return _failure('refused', 'invest_identity_invalid')
    if (not all(words(notes[key]) for key in ('objective', 'observed', 'result', 'limitations'))
            or not (words(steps) or isinstance(steps, list) and 0 < len(steps) <= 20 and all(map(words, steps)))):
        return _failure('refused', 'product_test_notes_invalid')
    if (requested := _https_url(url)) is not None and _listing_or_social(requested):
        return _product_refusal('product_page_required',
                                'Use browse for this listing or social page. Test a specific feature on the project site.')
    path = P.path_of(tools, 'omo_pipeline_db')
    try:
        if path.is_file():
            with closing(P.ro(path)) as conn:
                thesis = T.latest(conn, network, mint)
        else:
            thesis = None
    except (OSError, sqlite3.Error, ValueError):
        return _failure('unknown', 'invest_thesis_unavailable')
    identity = dict((thesis or {}).get('doc', {}).get('identity', {}), network=network, mint=mint)
    url_site = identity.get('site')
    site = _https_url('https://' + url_site if isinstance(url_site, str) and '://' not in url_site else url_site)
    if site is None:
        return _product_refusal('product_test_identity_site_required',
                                'Use market_data for the exact mint and browse the project site to verify it. Save '
                                'identity.site via invest_thesis_write, then test the product path. If no official '
                                'site can be confirmed, mark the product test unavailable.')
    if not _product_url(url, site):
        return _product_refusal('product_page_required',
                                'Use an HTTPS feature or demo path on the saved project site. Use browse for its homepage or listings.')
    doc, classification = _read_page(tools, url, 0)
    if classification != 'success':
        return _answer(doc, error=True, http_class=classification)
    final = doc['url']
    if not _product_url(final, site):
        return _product_refusal('product_final_page_required',
                                'The browser ended outside an eligible project product path. Confirm and open the direct feature URL.')
    cutoff = P._now(tools)
    if cutoff is None:
        return _failure('unknown', 'clock_unavailable')
    text = doc['text']
    scope = dict(entities=_web_entities(text))
    page = dict(extract=text[:R.EXTRACT_MAX], windows=R._windows(text))
    if (R.binding_of(page, identity) == 'associates'
            or _verified_product_path(path, identity, final, cutoff)):
        scope.update(network=network, mint=mint)
    return _record(tools, doc, kind='product_test', source_url=final, text=doc['text'],
                   query=dict(url=url, caller_test_notes=notes), scope=scope,
                   structured=_page_observations(doc), measured_at_retrieval=True, evidence_cutoff=cutoff,
                   requested_url=url if url != final else None, http_status=doc['status'])


@_research_tool
def invest_product_interact(tools, network, mint, url, objective, actions, limitations):
    """Run bounded, read-only actions against an official product page.

    ``browse`` establishes page evidence; this tool is the separate proof that
    Omo actually exercised a public interface.  It deliberately excludes typing,
    uploads, downloads and authenticated contexts.
    """
    if not CH.valid_chain(network) or not CH.valid_address(mint):
        return _failure('refused', 'invest_identity_invalid')
    if not isinstance(objective, str) or not 1 <= len(objective.strip()) <= 600:
        return _failure('refused', 'product_test_notes_invalid')
    if not isinstance(limitations, str) or not 1 <= len(limitations.strip()) <= 600:
        return _failure('refused', 'product_test_notes_invalid')
    if (not isinstance(actions, list) or not 1 <= len(actions) <= 12
            or any(not isinstance(item, dict) for item in actions)):
        return _failure('refused', 'product_actions_invalid')
    allowed = {'click', 'hover', 'scroll', 'press', 'reload', 'text', 'screenshot'}
    if any(item.get('op') not in allowed for item in actions):
        return _failure('refused', 'product_action_not_read_only')
    path = P.path_of(tools, 'omo_pipeline_db')
    try:
        with closing(P.ro(path)) as conn:
            thesis = T.latest(conn, network, mint) if path.is_file() else None
    except (OSError, sqlite3.Error, ValueError):
        return _failure('unknown', 'invest_thesis_unavailable')
    identity = dict((thesis or {}).get('doc', {}).get('identity', {}), network=network, mint=mint)
    site = _https_url(identity.get('site'))
    target = _https_url(url)
    if site is None:
        return _product_refusal('product_test_identity_site_required', 'Save and verify identity.site first.')
    if target is None or not _product_url(url, site):
        return _product_refusal('product_page_required', 'Use an HTTPS feature or demo path on the saved project site.')
    tab = 'product-' + mint[-8:].lower()
    try:
        observations = [tools._browser('open', tab=tab, purpose='omo-product-test')]
        observations.append(tools._browser('navigate', tab=tab, url=url))
        for item in actions:
            args = {key: item[key] for key in ('selector', 'text', 'key', 'x', 'y', 'dy') if key in item}
            observations.append(tools._browser(item['op'], tab=tab, **args))
        observations.append(tools._browser('text', tab=tab))
        observations.append(tools._browser('screenshot', tab=tab))
    except (OSError, ValueError, TypeError):
        return _failure('unknown', 'browser_observation_unavailable')
    cutoff = P._now(tools)
    if cutoff is None:
        return _failure('unknown', 'clock_unavailable')
    text = next((row.get('text', '') for row in reversed(observations) if isinstance(row, dict) and isinstance(row.get('text'), str)), '')
    final = next((row.get('url') for row in reversed(observations) if isinstance(row, dict) and isinstance(row.get('url'), str)), url)
    if not _product_url(final, site):
        return _product_refusal('product_final_page_required', 'The browser ended outside the official product path.')
    structured = dict(state='known', interaction=True, objective=objective, actions=actions,
                      observations=observations, limitations=limitations, url=final)
    return _record(tools, dict(state='known', url=final, status=200, text=text), kind='product_test',
                   source_url=final, text=text, query=dict(url=url, interaction=True, objective=objective),
                   scope=dict(network=network, mint=mint), structured=structured,
                   measured_at_retrieval=True, evidence_cutoff=cutoff,
                   requested_url=url if url != final else None, http_status=200)


def _fomo_reader(tools):
    secret, desk_path = P.path_of(tools, 'fomo_env'), P.path_of(tools, 'desk_db')
    if secret is None:
        return None
    seal_path = seals.config_path(tools.cfg, desk_path).absolute() if desk_path is not None else None
    return FR._reader(secret.absolute(), seal_path)


def _fomo_pace(tools):
    deadline = getattr(tools, 'pace_deadline', None)
    return {'pace_deadline': deadline} if deadline is not None else {}


@_research_tool
def invest_fomo_theses(tools, network, mint):
    if not CH.valid_chain(network) or not CH.valid_address(mint):
        return _failure('refused', 'invest_identity_invalid')
    reader = _fomo_reader(tools)
    if reader is None:
        return _failure('unknown', 'fomo_config_unknown')
    doc = reader.theses_for_evidence(mint, P._now(tools), network=network, **_fomo_pace(tools))
    if doc.get('state') != 'known' or not isinstance(doc.get('theses'), list):
        return _answer(doc, error=True)
    chain, token = doc.get('network'), doc.get('mint')
    if not CH.valid_chain(chain) or not CH.valid_address(token) or chain != FR.network_slug(network) or not CH.same_address(token, mint):
        return _answer(doc, error=True, receipt_reason='fomo_scope_unverified')
    # Each post carries its own date; the board's fetch cannot date all of its posts.
    # Repeated wording counts once; the summary is stored with the receipt, and the post text is unchanged.
    doc = dict(doc, claim_summary=FC.summarize(doc['theses']))
    return _record(tools, doc, kind='fomo_thesis', query=dict(network=network, mint=mint),
                   scope=dict(network=chain, mint=token), source_url=CH.fomo_url(chain, token))


def _dossier_note(tools, reply, text_for, topics):
    """Save a FOMO aggregate to the Office brain as an observation that cites its receipt. Raw thesis text stays out.
    Best effort: a brain outage or refusal never changes the read's answer."""
    try:
        envelope = json.loads(reply['content'][0]['text'])
    except (KeyError, IndexError, TypeError, ValueError):
        return
    receipt = envelope.get('receipt_id') if isinstance(envelope, dict) else None
    if reply.get('isError') or not receipt:
        return
    try:
        market._note(tools, text_for(receipt), 'observation', topics)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return


@_research_tool
def invest_fomo_holders(tools, network, mint):
    if not CH.valid_chain(network) or not CH.valid_address(mint):
        return _failure('refused', 'invest_identity_invalid')
    reader = _fomo_reader(tools)
    if reader is None:
        return _failure('unknown', 'fomo_config_unknown')
    doc = reader.holders_for_investor(mint, network, P._now(tools), **_fomo_pace(tools))
    if doc.get('state') != 'known':
        return _answer(doc, error=True)
    chain, token = doc.get('network'), doc.get('mint')
    if not CH.valid_chain(chain) or not CH.valid_address(token) or not CH.same_address(token, mint):
        return _answer(doc, error=True, receipt_reason='fomo_scope_unverified')
    reply = _record(tools, doc, kind='fomo_holders', query=dict(network=network, mint=mint),
                    scope=dict(network=chain, mint=token), source_url=CH.fomo_url(chain, token),
                    measured_at_retrieval=True)
    holders = doc.get('holders') or []
    _dossier_note(tools, reply, lambda rid: (f'FOMO holder sample for {chain} mint {token}: {doc.get("total_holders")} holders, '
                                            f'{len(holders)} listed; {sum(1 for h in holders if h.get("is_dev"))} flagged dev. Receipt {rid}.'),
                  [f'mint:{token}'])
    return reply


@_research_tool
def invest_fomo_trades(tools, user_id, network, mint):
    if not CH.valid_chain(network) or not CH.valid_address(mint):
        return _failure('refused', 'invest_identity_invalid')
    reader = _fomo_reader(tools)
    if reader is None:
        return _failure('unknown', 'fomo_config_unknown')
    doc = reader.trades_for_investor(user_id, mint, P._now(tools), **_fomo_pace(tools))
    if doc.get('state') != 'known':
        return _answer(doc, error=True)
    chain = FR.network_slug(network)
    if not CH.same_address(doc.get('mint'), mint):
        return _answer(doc, error=True, receipt_reason='fomo_scope_unverified')
    reply = _record(tools, doc, kind='fomo_trades', query=dict(user_id=user_id, network=network, mint=mint),
                    scope=dict(network=chain, mint=mint), source_url=CH.fomo_url(chain, mint),
                    measured_at_retrieval=True)
    _dossier_note(tools, reply, lambda rid: (f'FOMO trader {user_id} in {chain} mint {mint}: {doc.get("closed_count")} closed, '
                                            f'{len(doc.get("active") or [])} open trades in sample. Receipt {rid}.'),
                  [f'mint:{mint}', f'concept:fomo-trader-{user_id}'])
    return reply


@_research_tool
def invest_fomo_relationships(tools, limit=200):
    """Trader-coin links and entry-timing patterns from this host's own stored FOMO receipts. No provider call."""
    if type(limit) is not int or not 1 <= limit <= 500:
        return _failure('refused', 'fomo_limit_invalid')
    try:
        with closing(sqlite3.connect(f'file:{P.path_of(tools, "omo_pipeline_db")}?mode=ro', uri=True, timeout=2.)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT id, kind, structured FROM invest_receipts WHERE actor_id=? "
                                "AND kind IN ('fomo_holders','fomo_trades') ORDER BY retrieved_at DESC LIMIT ?",
                                (tools.actor, limit)).fetchall()
    except (OSError, sqlite3.Error):
        return _failure('unknown', 'invest_receipts_unavailable')
    observations, used, skipped = [], [], 0
    for row in rows:
        try:
            doc = json.loads(row['structured']) if row['structured'] else None
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            skipped += 1
            continue
        found = FG.observations_from_holders(doc) if row['kind'] == 'fomo_holders' else FG.observations_from_trades(doc)
        if found:
            observations.extend(found)
            used.append(row['id'])
    if not used:
        return _answer(dict(state='unknown', reason='no_fomo_receipts', skipped=skipped))
    return _answer(dict(state='known', receipts=used, skipped=skipped, **FG.relationships(observations)))


@_research_tool
def invest_fomo_discover(tools, limit=200, exclude=()):
    """Unknown traders with realized gains in at least two stored holder samples. Leads only; verify before any use."""
    if type(limit) is not int or not 1 <= limit <= 500:
        return _failure('refused', 'fomo_limit_invalid')
    if not isinstance(exclude, list) or len(exclude) > 50 or not all(isinstance(x, str) and FR._USER_ID.fullmatch(x) for x in exclude):
        return _failure('refused', 'fomo_exclude_invalid')
    try:
        with closing(sqlite3.connect(f'file:{P.path_of(tools, "omo_pipeline_db")}?mode=ro', uri=True, timeout=2.)) as conn:
            rows = conn.execute("SELECT id, structured FROM invest_receipts WHERE actor_id=? AND kind='fomo_holders' "
                                "ORDER BY retrieved_at DESC LIMIT ?", (tools.actor, limit)).fetchall()
    except (OSError, sqlite3.Error):
        return _failure('unknown', 'invest_receipts_unavailable')
    docs, used = [], []
    for rid, structured in rows:
        try:
            doc = json.loads(structured) if structured else None
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            docs.append(doc)
            used.append(rid)
    if not used:
        return _answer(dict(state='unknown', reason='no_fomo_receipts'))
    return _answer(dict(state='known', receipts=used, **FD.candidates(docs, exclude=exclude)))


@_research_tool
def invest_fomo_watch(tools, network, mint):
    """One holder read for this coin, compared with this desk's last stored holder sample for it."""
    if not CH.valid_chain(network) or not CH.valid_address(mint):
        return _failure('refused', 'invest_identity_invalid')
    prev = None
    try:
        with closing(sqlite3.connect(f'file:{P.path_of(tools, "omo_pipeline_db")}?mode=ro', uri=True, timeout=2.)) as conn:
            row = conn.execute("SELECT structured FROM invest_receipts WHERE actor_id=? AND kind='fomo_holders' "
                               "AND lower(mint)=lower(?) ORDER BY retrieved_at DESC LIMIT 1", (tools.actor, mint)).fetchone()
        prev = json.loads(row[0]) if row and row[0] else None
    except (OSError, sqlite3.Error, ValueError):
        prev = None
    reply = invest_fomo_holders(tools, network, mint)
    if reply.get('isError'):
        return reply
    envelope = json.loads(reply['content'][0]['text'])
    current = envelope.get('result')
    changes = FD.holder_changes(prev, current)
    return _answer(dict(changes, state=changes['state']), receipt_id=envelope.get('receipt_id'))


def _record_fomo(tools, doc, kind, query, source_url, sections=()):
    if doc.get('state') not in ('known', 'partial'):
        return _answer(doc, error=True)
    keys = {(row['network'], row['mint']) for section in sections for row in doc.get(section) or ()
            if CH.valid_chain(row.get('network')) and CH.valid_address(row.get('mint'))}
    entities = [dict(network=network, mint=mint) for network, mint in sorted(keys)]
    return _record(tools, doc, kind=kind, query=query, source_url=source_url, scope=dict(entities=entities))


def _j7_known_following(tools, now):
    path = CD.j7_path(tools)
    if path is None or now is None:
        return {}
    try:
        with closing(P.ro(path)) as conn:
            conn.row_factory = sqlite3.Row
            snapshots = j7_roster_audit._snapshots(conn, now, j7_roster_audit.DEFAULT_MAX_AGE_S)
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        return {}
    labels = {}
    for snap in snapshots:
        if snap['kind'] != 'fomo' or snap['state'] != 'complete':
            continue
        for uid, name in snap['identities'].items():
            names = labels.setdefault(uid, set())
            if handle := FR.handle_key(name):
                names.add(handle)
    return {uid: next(iter(names)) if len(names) == 1 else None for uid, names in labels.items()}


def _cached_fomo_handles(tools, now):
    if now is None:
        return {}
    try:
        with closing(P.ro(P.path_of(tools, 'omo_pipeline_db'))) as conn:
            return dict(conn.execute('''SELECT user_id, handle FROM invest_fomo_handles
                WHERE actor_id=? AND retrieved_at BETWEEN ? AND ? ORDER BY retrieved_at DESC LIMIT 500''',
                                     (tools.actor, now-86400, now)))
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {}


def _cache_fomo_handles(tools, handles, now):
    if not handles or now is None:
        return
    try:
        with closing(sqlite3.connect(P.path_of(tools, 'omo_pipeline_db'), timeout=1.)) as conn, write_transaction(conn):
            conn.execute('''CREATE TABLE IF NOT EXISTS invest_fomo_handles(
                actor_id TEXT NOT NULL, user_id TEXT NOT NULL, handle TEXT NOT NULL, retrieved_at REAL NOT NULL,
                PRIMARY KEY(actor_id,user_id))''')
            conn.executemany('''INSERT INTO invest_fomo_handles VALUES(?,?,?,?)
                ON CONFLICT(actor_id,user_id) DO UPDATE SET handle=excluded.handle,retrieved_at=excluded.retrieved_at
                WHERE excluded.retrieved_at>=invest_fomo_handles.retrieved_at''',
                             ((tools.actor, uid, handle, now) for uid, handle in handles.items()))
    except (OSError, sqlite3.Error, ValueError, TypeError):
        pass


@_research_tool
def invest_fomo_profile(tools, handle):
    key = FR.handle_key(handle)
    if key is None:
        return _failure('refused', 'fomo_handle_invalid')
    reader = _fomo_reader(tools)
    if reader is None:
        return _failure('unknown', 'fomo_config_unknown')
    tools._taint()
    doc = reader.profile_for_investor(key, P._now(tools), **_fomo_pace(tools))
    return _record_fomo(tools, doc, 'fomo_profile', dict(handle=key), FR.API+'/v2/users/userHandle/'+key,
                        ('holdings', 'top_trades', 'top_theses', 'activity'))


@_research_tool
def invest_fomo_following(tools):
    reader = _fomo_reader(tools)
    if reader is None:
        return _failure('unknown', 'fomo_config_unknown')
    tools._taint()
    now = P._now(tools)
    local, cached = _j7_known_following(tools, now), _cached_fomo_handles(tools, now)
    known = {uid for uid, handle in local.items() if handle} | cached.keys()
    doc = reader.following_for_investor(now, known=known, **_fomo_pace(tools))
    if doc.get('state') == 'known':
        resolved = {row['user_id']: row['handle'] for row in doc['follows'] if row['handle']}
        _cache_fomo_handles(tools, resolved, P._now(tools))
        doc['follows'] = [dict(row, handle=row['handle'] or cached.get(uid) or local.get(uid),
                              j7_trader_id=uid if uid in local else None)
                          for row in doc['follows'] if (uid := row['user_id'])]
    return _record_fomo(tools, doc, 'fomo_following', {}, FR.API+FR.FOLLOWING)


@_research_tool
def invest_fomo_activity(tools, limit=10):
    if type(limit) is not int or not 1 <= limit <= FR.ACTIVITY_MAX:
        return _failure('refused', 'fomo_limit_invalid')
    reader = _fomo_reader(tools)
    if reader is None:
        return _failure('unknown', 'fomo_config_unknown')
    tools._taint()
    doc = reader.activity_for_investor(limit, P._now(tools), **_fomo_pace(tools))
    return _record_fomo(tools, doc, 'fomo_activity', dict(limit=limit), f'{FR.API}{FR.ACTIVITY}?limit={limit}', ('activity',))


@_research_tool
def invest_omo_read(tools, network, mint):
    identity = omo_dossiers._identity(dict(network=network, mint=mint))
    if identity is None:
        return _failure('refused', 'invest_identity_invalid')
    archive, journal = P.path_of(tools, 'omo_archive_db'), P.path_of(tools, 'omo_pipeline_db')
    try:
        if archive is None or archive.resolve() == journal.resolve():
            return _failure('unknown', 'omo_archive_unavailable')
        with closing(P.ro(archive)) as conn:
            rows = conn.execute('''SELECT cycle_id,at,payload FROM omo_dossiers WHERE network=? AND mint=? AND at<=?
                                   ORDER BY at DESC,cycle_id DESC LIMIT ?''', (*identity, P._now(tools), omo_dossiers.KEEP)).fetchall()
        calls = [dict(json.loads(payload), cycle_id=cycle_id, at=at) for cycle_id, at, payload in rows]
    except (OSError, sqlite3.Error, TypeError, ValueError, RecursionError):
        return _failure('unknown', 'omo_archive_unavailable')
    doc = dict(state='known', network=identity[0], mint=identity[1], calls=calls, historical_only=True)
    if not calls:
        return _answer(doc)
    return _record(tools, doc, kind='fast_omo', query=dict(network=network, mint=mint),
                   scope=dict(network=identity[0], mint=identity[1]))


def register(host):
    if host.cfg.get('role') != P.INVEST_ROLE or host.cfg.get('ledger_epoch') != P.INVEST_BOOK:
        return
    string = {'type': 'string'}
    # Frozen cases only have measured holder receipts.
    coverage = {} if 'invest_replay_case' in host.cfg else {
        'coverage': dict(type='string', enum=['measured', 'provider_only'],
                         description='On Solana, use provider_only for Jupiter and RugCheck reports without measuring wallet concentration.')
    }
    specs = (
        ('browse', 'Read an HTTPS page and record the final document receipt on a verified 2xx response. '
                   'Supported X profiles and posts go directly to the public FxTwitter reader. '
                   'An eligible public page that returns 403 or an empty JavaScript shell may use a third-party Jina render. '
                   'A 429 stops that origin for the wake. Use another source after a terminal URL failure. '
                   'For FxTwitter and Pump.fun coin receipts, use the recorded creation time and omit date_passage.',
         dict(url=string, offset={'type': 'integer'}, subject=string), ['url'], browse),
        ('web_search', 'Search by project name, site and exact contract. Results have unknown observation time.',
         dict(query=string, subject=string), ['query'], web_search),
        ('market_data', 'Record public provider claims for the returned pair. Give an exact pool or a token mint.',
         dict(chain=string, mint=string, pool=string, subject=string), [], market_data),
        ('chain_token_holders', 'Read Solana holder reports and optional RPC samples, or an indexed Robinhood first-page holder sample.',
         dict(mint=string, subject=string, network=string, **coverage), ['mint'], chain_token_holders),
        ('invest_token_security', 'Read exact-token reports for Solana, BSC, Ethereum, Base or Robinhood. '
                                  'Robinhood explorer metadata leaves honeypot behavior and taxes unknown.',
         dict(network=string, address=string, **coverage), ['network', 'address'], invest_token_security),
        ('invest_sell_quote', 'Read exact-input quotes into USDC for up to four sizes, $50 to $5,000. '
                              'Uses Jupiter on Solana, OpenOcean on BSC, Ethereum and Base, and direct Uniswap v2 reserve quotes on Robinhood. '
                              'Reserve quotes leave sellability unknown. No transaction is built.',
         dict(network=string, mint=string, usd_sizes={'type': 'array', 'minItems': 1, 'maxItems': 4,
                                                     'items': {'type': 'number', 'minimum': 50, 'maximum': 5000}}),
         ['network', 'mint', 'usd_sizes'], invest_sell_quote),
        ('chain_transaction', 'Live Solana transaction lookups return provider_off. Offline replay can read a case receipt.',
         dict(signature=string, subject=string), ['signature'], chain_transaction),
        ('signal_read', 'Read the stored J7 signal and record the relay-supplied coin and timestamp.',
         dict(signal_id=string, ticket_id=string, subject=string), [], signal_read),
        ('invest_product_test', 'Record a read-only visit to an actual feature or demo on the saved thesis identity.site. '
                               'Discover the exact-mint site with market_data and verify it with browse before saving it. '
                               'Use browse for social pages and listings. Your test notes are audit context.',
         dict(network=string, mint=string, url=string, objective=string, observed=string, result=string,
              limitations=string, steps={'anyOf': [string, {'type': 'array', 'items': string}]}),
         ['network', 'mint', 'url', 'objective', 'steps', 'observed', 'result', 'limitations'], invest_product_test),
        ('invest_product_interact', 'Exercise a public official product interface with bounded read-only browser actions. '
                                   'Actions are click, hover, scroll, press, reload, text or screenshot; no typing, uploads, downloads, '
                                   'signing or authenticated contexts. The host observation and action trace are stored as a product-test receipt.',
         dict(network=string, mint=string, url=string, objective=string,
              actions={'type': 'array', 'minItems': 1, 'maxItems': 12, 'items': {'type': 'object'}}, limitations=string),
         ['network', 'mint', 'url', 'objective', 'actions', 'limitations'], invest_product_interact),
        ('invest_fomo_theses', 'Read the budgeted FOMO thesis board for this exact coin. Each available post keeps its own date.',
         dict(network=string, mint=string), ['network', 'mint'], invest_fomo_theses),
        ('invest_fomo_holders', 'Read the FOMO top-holder sample for this exact coin, with each holder linked to a FOMO account when verifiable.',
         dict(network=string, mint=string), ['network', 'mint'], invest_fomo_holders),
        ('invest_fomo_trades', 'Read one FOMO trader\'s open and closed trades in this exact coin, with P&L and thesis text kept as untrusted provider text.',
         dict(user_id=string, network=string, mint=string), ['user_id', 'network', 'mint'], invest_fomo_trades),
        ('invest_fomo_relationships', 'Trader-coin links and entry-timing patterns from this desk\'s stored FOMO holder and trader receipts. Derived from receipts, no provider call; each lead still needs checking.',
         dict(limit={'type': 'integer', 'minimum': 1, 'maximum': 500}), [], invest_fomo_relationships),
        ('invest_fomo_discover', 'Unknown FOMO traders with realized gains in at least two stored holder samples. Leads only: verify each with a profile and trade reads before use.',
         dict(limit={'type': 'integer', 'minimum': 1, 'maximum': 500}, exclude={'type': 'array', 'items': string}), [], invest_fomo_discover),
        ('invest_fomo_watch', 'Re-read the FOMO holder sample for this exact coin and report new, dropped and moved holders since the last stored sample. Run it on wakes, not in a loop.',
         dict(network=string, mint=string), ['network', 'mint'], invest_fomo_watch),
        ('invest_fomo_profile', 'Read a FOMO profile, sampled holdings, spotlight and recent trades and theses by handle.',
         dict(handle=string), ['handle'], invest_fomo_profile),
        ('invest_fomo_following', 'Read who the FOMO account follows and link exact IDs to available J7 records.',
         {}, [], invest_fomo_following),
        ('invest_fomo_activity', 'Read a bounded page of recent FOMO activity.',
         dict(limit={'type': 'integer', 'minimum': 1, 'maximum': FR.ACTIVITY_MAX}), [], invest_fomo_activity),
        ('invest_omo_read', 'Read the retired Fast Omo dossier for this exact coin as historical evidence.',
         dict(network=string, mint=string), ['network', 'mint'], invest_omo_read),
    )
    for name, description, properties, required, handler in specs:
        host.add_tool(name, description, properties, required, handler, group='invest')
