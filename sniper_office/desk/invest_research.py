"""Host-recorded research receipts for Investor Omo's paper book."""

from contextlib import closing
from datetime import datetime
from functools import wraps
import json
import re
import sqlite3
from urllib.parse import urldefrag, urlsplit

from .. import desk as market
from ..seat_tools import MAX_OUTPUT, result
from ..services import invest_receipts as R, invest_thesis as T, omo_dossiers
from ..store import canonical_json
from . import chain_data as C, chains as CH, copydesk as CD, fomo_reader as FR, paper as P, seals
from .feed import finite


_FX_ORIGIN = 'https://api.fxtwitter.com'
_PUMP_COIN_API = 'https://frontend-api-v3.pump.fun/coins-v2/'
_PUMP_UNAVAILABLE = 'pump_reader_unavailable'
_X_HOSTS = frozenset(('x.com', 'twitter.com', 'fxtwitter.com', 'fixupx.com', 'vxtwitter.com', 'fixvx.com'))
_X_PROFILE_RESERVED = frozenset(('home', 'explore', 'search', 'settings', 'notifications', 'messages',
                                 'compose', 'i', 'intent', 'share', 'hashtag', 'login', 'signup', 'logout'))
_X_HANDLE = r'[a-zA-Z0-9_]{1,15}'
_X_PATH = re.compile(rf'/({_X_HANDLE})(?:/status/([0-9]{{1,20}}))?/?')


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


def _read_page(tools, url, offset):
    if _https_url(url) is None or type(offset) is not int or offset < 0:
        return dict(state='refused', reason='https_url_and_offset_required'), 'status_unknown'
    doc, error = _response(tools._browse(url, offset=offset))
    classification = _http_class(doc)
    if classification == 'success' and (error or not isinstance(doc.get('text'), str)):
        classification = 'status_unknown'
    return doc, classification


def _x_parts(url):
    parts = _https_url(url)
    if parts and parts.port in (None, 443):
        host = parts.hostname.removeprefix('www.').removeprefix('mobile.')
        if host in _X_HOSTS:
            return parts
    return None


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
    tweet = _fields(payload.get('tweet')) if status_id else {}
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
    target = f'{_FX_ORIGIN}/{handle}' + (f'/status/{status_id}' if status_id else '')
    page, error = _response(tools._browse_json(target))
    payload = _captured_json(page, error, target)
    fields = _x_fields(payload, handle, status_id)
    if fields is None:
        return None
    fields['original_url'] = url
    capture = dict(url=target, response_url=target, status=page['status'], **fields)
    timestamp = _fields(payload.get('tweet')).get('created_timestamp') if status_id else None
    if type(timestamp) is int:
        capture['created_timestamp'] = timestamp
    observation = _x_observed_at(timestamp, fields.get('created_at'), P._now(tools))
    return _record(tools, dict(state='known', url=target, status=page['status'], **fields),
                   kind='web', source_url=target, text=page['text'], structured=capture,
                   query=dict(url=url, offset=offset), scope=dict(entities=_web_entities(R.api_evidence_text('fx', capture))),
                   requested_url=url, http_status=page['status'], caller_subject=subject,
                   observed_at=observation, observed_basis='published' if observation is not None else 'unknown',
                   evidence_cutoff=observation, api_capture=True)


def _pump_fields(payload, mint):
    if not isinstance(payload, dict) or payload.get('mint') != mint:
        return None
    fields = {key: _string(payload.get(key)) for key in ('name', 'symbol', 'description', 'website', 'twitter', 'telegram')}
    if not (fields['name'] and fields['symbol']):
        return None
    fields['mint'] = mint
    for key in ('creator', 'raydium_pool', 'pump_swap_pool'):
        value = payload.get(key)
        fields[key] = value if isinstance(value, str) and C.ADDRESS.fullmatch(value) else None
    for key in ('created_timestamp', 'reply_count', 'king_of_the_hill_timestamp'):
        value = payload.get(key)
        fields[key] = value if type(value) is int and value >= 0 else None
    for key in ('market_cap', 'usd_market_cap'):
        value = payload.get(key)
        fields[key] = value if type(value) in (int, float) and 0 <= value < float('inf') else None
    fields['complete'] = payload.get('complete') if type(payload.get('complete')) is bool else None
    return fields


def _read_pump(tools, url, offset, subject, mint):
    target = _PUMP_COIN_API + mint
    page, error = _response(tools._browse_json(target))
    # The tool may report a denied CONNECT as an unknown transport error with no HTTP status.
    if (page.get('status') in (403, 429) or page.get('proxy_refusal') or page.get('state') == 'refused'
            or page.get('state') == 'unknown' and page.get('reason') != 'response_too_large'):
        return _answer(page, error=True, http_class=_http_class(page), reason=_PUMP_UNAVAILABLE)
    fields = _pump_fields(_captured_json(page, error, target), mint)
    if fields is None:
        return None
    fields['original_url'] = url
    capture = dict(url=target, response_url=target, status=page['status'], **fields)
    try:
        if len(canonical_json(dict(capture, pump_capture_sha256='0'*64))) > R.STRUCTURED_MAX:
            return None
    except ValueError:
        return None
    observation = R.api_created_at('pump', fields['created_timestamp'])
    now = P._now(tools)
    if now is None or observation is not None and observation > now:
        observation = None
    return _record(tools, dict(state='known', url=target, status=page['status'], **fields),
                   kind='web', source_url=target, text=page['text'], structured=capture,
                   query=dict(url=url, offset=offset), scope=dict(network='solana', mint=mint),
                   requested_url=url, http_status=page['status'], caller_subject=subject,
                   observed_at=observation, observed_basis='published' if observation is not None else 'unknown',
                   evidence_cutoff=observation, api_capture=True)


@_research_tool
def browse(tools, url, offset=0, subject=None):
    answer_reason = None
    parsed = _https_url(url)
    if (parsed and parsed.hostname in R.PUMP_PAGE_HOSTS and parsed.port in (None, 443)
            and parsed.path.startswith('/coin/')):
        if type(offset) is not int or offset < 0:
            return _failure('refused', 'https_url_and_offset_required', http_class='status_unknown')
        mint = parsed.path.removeprefix('/coin/').removesuffix('/')
        if not C.ADDRESS.fullmatch(mint):
            return _failure('refused', 'pump_mint_invalid', http_class='status_unknown')
        reply = _read_pump(tools, url, offset, subject, mint)
        if reply is not None:
            return reply
        answer_reason = _PUMP_UNAVAILABLE
    doc, classification = _read_page(tools, url, offset)
    parts = _x_parts(url)
    match = _X_PATH.fullmatch(parts.path) if parts else None
    if (match and classification in ('success', 'client_error') and doc.get('status') != 429
            and not doc.get('proxy_refusal') and _x_parts(doc.get('url'))):
        handle, status_id = match.groups()
        if status_id is not None or handle.lower() not in _X_PROFILE_RESERVED:
            reply = _read_x(tools, url, offset, subject, handle, status_id)
            if reply is not None:
                return reply
            return _answer(doc, error=True, http_class=classification, reason='x_reader_unavailable')
    if classification != 'success':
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
    doc, error = _response(market.market_data(tools, mint=mint, pool=pool, chain=chain))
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
                   observed_at=doc['fetched_at'], observed_basis='measured', caller_subject=subject)


@_research_tool
def chain_token_holders(tools, mint, subject=None):
    doc, error = _response(market.chain_token_holders(tools, mint=mint))
    asof = doc.get('asof')
    at = asof.get('at') if isinstance(asof, dict) else None
    if (error or doc.get('state') not in ('known', 'partial') or not isinstance(doc.get('items'), list)
            or not isinstance(mint, str) or not C.ADDRESS.fullmatch(mint) or not finite(at)):
        return _answer(doc, error=True)
    return _record(tools, doc, kind='chain', query=dict(mint=mint), scope=dict(network='solana', mint=mint),
                   structured=dict(doc, provider='solana_rpc', note='top_20_sample_two_reads'),
                   observed_at=at, observed_basis='measured', caller_subject=subject)


@_research_tool
def chain_transaction(tools, signature, subject=None):
    doc, error = _response(market.chain_transaction(tools, signature=signature))
    deltas = doc.get('token_deltas_atomic')
    if error or doc.get('state') != 'known' or not isinstance(deltas, list):
        return _answer(doc, error=True)
    mints = dict.fromkeys(item['mint'] for item in deltas if isinstance(item, dict) and isinstance(item.get('mint'), str)
                         and C.ADDRESS.fullmatch(item['mint']))
    return _record(tools, doc, kind='chain', query=dict(signature=signature),
                   scope=dict(entities=[dict(network='solana', mint=mint) for mint in mints]),
                   structured=dict(doc, provider='solana_rpc'), observed_at=doc.get('block_time_s'),
                   observed_basis='measured', caller_subject=subject)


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
    if parts is None or canonical is None:
        return False
    host, expected = parts.hostname.rstrip('.'), site.hostname.rstrip('.')
    return ((host == expected or host.endswith('.' + expected)) and (parts.port or 443) == (site.port or 443)
            and canonical[1].lower() not in ('/', '/index.html'))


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
        return _failure('refused', 'product_test_identity_site_required')
    if not _product_url(url, site):
        return _failure('refused', 'product_page_required')
    doc, classification = _read_page(tools, url, 0)
    if classification != 'success':
        return _answer(doc, error=True, http_class=classification)
    final = doc['url']
    if not _product_url(final, site):
        return _failure('refused', 'product_final_page_required')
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
def invest_fomo_theses(tools, network, mint):
    if not CH.valid_chain(network) or not CH.valid_address(mint):
        return _failure('refused', 'invest_identity_invalid')
    secret, desk_path = P.path_of(tools, 'fomo_env'), P.path_of(tools, 'desk_db')
    if secret is None or desk_path is None:
        return _failure('unknown', 'fomo_config_unknown')
    reader = FR._reader(secret.absolute(), seals.config_path(tools.cfg, desk_path).absolute())
    doc = reader.theses_for_evidence(mint, P._now(tools), network=network)
    if doc.get('state') != 'known' or not isinstance(doc.get('theses'), list):
        return _answer(doc, error=True)
    chain, token = doc.get('network'), doc.get('mint')
    if not CH.valid_chain(chain) or not CH.valid_address(token) or chain != FR.network_slug(network) or not CH.same_address(token, mint):
        return _answer(doc, error=True, receipt_reason='fomo_scope_unverified')
    # Each post carries its own date; the board's fetch cannot date all of its posts.
    return _record(tools, doc, kind='fomo_thesis', query=dict(network=network, mint=mint),
                   scope=dict(network=chain, mint=token), source_url=CH.fomo_url(chain, token))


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
    specs = (
        ('browse', 'Read an HTTPS page and record the final document receipt on a verified 2xx response. '
                   'For FxTwitter and Pump.fun coin receipts, use the API publication time and omit date_passage.',
         dict(url=string, offset={'type': 'integer'}, subject=string), ['url'], browse),
        ('web_search', 'Search by project name, site and exact contract. Results have unknown observation time.',
         dict(query=string, subject=string), ['query'], web_search),
        ('market_data', 'Record public provider claims for the returned pair. Give an exact pool or a token mint.',
         dict(chain=string, mint=string, pool=string, subject=string), [], market_data),
        ('chain_token_holders', 'Record the top-20 Solana account sample for this exact mint.',
         dict(mint=string, subject=string), ['mint'], chain_token_holders),
        ('chain_transaction', 'Record a finalized Solana transaction and the mints in its returned balance changes.',
         dict(signature=string, subject=string), ['signature'], chain_transaction),
        ('signal_read', 'Read the stored J7 signal and record the relay-supplied coin and timestamp.',
         dict(signal_id=string, ticket_id=string, subject=string), [], signal_read),
        ('invest_product_test', 'Record a read-only visit to the product page on the thesis site. Your test notes are audit context.',
         dict(network=string, mint=string, url=string, objective=string, observed=string, result=string,
              limitations=string, steps={'anyOf': [string, {'type': 'array', 'items': string}]}),
         ['network', 'mint', 'url', 'objective', 'steps', 'observed', 'result', 'limitations'], invest_product_test),
        ('invest_fomo_theses', 'Read the budgeted FOMO thesis board for this exact coin. Each available post keeps its own date.',
         dict(network=string, mint=string), ['network', 'mint'], invest_fomo_theses),
        ('invest_omo_read', 'Read the retired Fast Omo dossier for this exact coin as historical evidence.',
         dict(network=string, mint=string), ['network', 'mint'], invest_omo_read),
    )
    for name, description, properties, required, handler in specs:
        host.add_tool(name, description, properties, required, handler, group='invest')
