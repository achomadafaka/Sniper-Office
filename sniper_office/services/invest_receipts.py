"""Append-only evidence recorded by the Investor Omo host tools."""

import json
import logging
import math
import re
import uuid
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlsplit

from ..desk import chains
from ..store import canonical_json, write_transaction


FOMO_KINDS = ('fomo_thesis', 'fomo_profile', 'fomo_following', 'fomo_activity', 'fomo_holders', 'fomo_trades')
TRADER_KINDS = (*FOMO_KINDS, 'trader_signal')
KINDS = ('web', 'search', 'repo', 'chain', 'market', 'product_test', 'provider_metrics', 'third_party_render',
         *TRADER_KINDS, 'fast_omo')
SOURCE_TYPES = ('primary', 'secondary', 'aggregator', 'trader', 'chain')
OBSERVED_BASIS = ('measured', 'published', 'dated_passage', 'unknown')
EXTRACT_MAX = 4000
STRUCTURED_MAX = 16384
WINDOWS_MAX = 20
WINDOW_CHARS = 200
MARKET_ANCHOR_MAX_AGE_S = 24 * 3600
GITHUB_BRANCH_MAX_AGE_S = 30 * 86400
WAKE_CONTEXT = '_invest_wake'
_PAGE_CAPTURE_KINDS = ('web', 'repo', 'product_test')
LOG = logging.getLogger(__name__)


class ExitHistoryUnverifiable(ValueError):
    pass

_DDL = (
    '''CREATE TABLE IF NOT EXISTS invest_receipts(
        id TEXT PRIMARY KEY NOT NULL, actor_id TEXT NOT NULL, kind TEXT NOT NULL,
        source_url TEXT, requested_url TEXT, publisher TEXT NOT NULL, content_root TEXT NOT NULL,
        discovery TEXT, caller_subject TEXT, network TEXT, mint TEXT, entities TEXT NOT NULL,
        query TEXT NOT NULL, http_status INTEGER, retrieved_at REAL NOT NULL, observed_at REAL,
        observed_basis TEXT NOT NULL, sha256 TEXT, extract TEXT, structured TEXT, windows TEXT,
        independent INTEGER NOT NULL CHECK(independent IN (0,1)))''',
    'CREATE INDEX IF NOT EXISTS invest_receipts_actor_at ON invest_receipts(actor_id,retrieved_at)',
    'CREATE INDEX IF NOT EXISTS invest_receipts_identity ON invest_receipts(network,mint)',
    'CREATE INDEX IF NOT EXISTS invest_receipts_root ON invest_receipts(content_root)',
    'CREATE INDEX IF NOT EXISTS invest_receipts_hash ON invest_receipts(sha256,retrieved_at)',
    'CREATE INDEX IF NOT EXISTS invest_receipts_publisher ON invest_receipts(publisher)',
    '''CREATE TRIGGER IF NOT EXISTS invest_receipts_immutable_update BEFORE UPDATE ON invest_receipts
        BEGIN SELECT RAISE(ABORT, 'append_only'); END''',
    '''CREATE TRIGGER IF NOT EXISTS invest_receipts_immutable_delete BEFORE DELETE ON invest_receipts
        BEGIN SELECT RAISE(ABORT, 'append_only'); END''',
    '''CREATE TRIGGER IF NOT EXISTS invest_receipts_immutable_insert BEFORE INSERT ON invest_receipts
        WHEN EXISTS (SELECT 1 FROM invest_receipts WHERE id=NEW.id)
        BEGIN SELECT RAISE(ABORT, 'append_only'); END''',
)
SCHEMA = ';\n'.join(_DDL) + ';'
_JSON_COLUMNS = ('caller_subject', 'entities', 'query', 'structured', 'windows')
_ADDRESS = re.compile(r'(?<!\w)(?:0x[0-9a-fA-F]{1,64}(?:::[A-Za-z_]\w{0,63}){2}|[a-zA-Z0-9]{20,70})(?!\w|::)')
_WORD_CHAR = re.compile(r'\w')
_PERCENT = re.compile(r'%([0-9a-fA-F]{2})')
_UNRESERVED = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~')
_GITHUB_OWNER = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9-]{0,38}\Z')
_GITHUB_REPO = re.compile(r'[a-zA-Z0-9._-]{1,100}\Z')
_GITHUB_REPO_ID_PATH = re.compile(r'/repositories/[1-9][0-9]*\Z')
_BRANCH_PART = re.compile(r'[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,127}\Z')
_SHA_LIKE = re.compile(r'[a-fA-F0-9]{4,64}\Z')
_HOMEPAGES = frozenset(('/', '/index.html', '/index.htm', '/index.php', '/index.asp', '/index.aspx'))
_SHARED_PLATFORMS = frozenset((
    't.me', 'telegram.me', 'telegram.dog', 'x.com', 'twitter.com', 't.co', 'twimg.com',
    'github.com', 'github.io', 'githubusercontent.com', 'gitlab.com', 'gitlab.io', 'bitbucket.org',
    'discord.com', 'discord.gg', 'discordapp.com', 'discordapp.net', 'medium.com', 'linktr.ee', 'beacons.ai',
    'youtube.com', 'youtu.be', 'youtube-nocookie.com', 'instagram.com', 'instagr.am', 'facebook.com',
    'fb.com', 'fb.me', 'fb.watch', 'reddit.com', 'redd.it', 'google.com', 'googleusercontent.com',
    'notion.so', 'notion.site', 'substack.com', 'wordpress.com', 'blogspot.com', 'wixsite.com', 'webflow.io',
    'vercel.app', 'netlify.app', 'pages.dev', 'gitbook.io', 'mirror.xyz', 'paragraph.xyz', 'tiktok.com',
    'bsky.app', 'threads.net', 'linkedin.com', 'patreon.com', 'tinyurl.com', 'bit.ly', 'pump.fun',
    'dev.to', 'hashnode.com', 'warpcast.com', 'four.meme', 'telegra.ph', 'bio.link', 'pastebin.com',
))
_CHAINS = {'bsc': ('bsc', 'bnb chain', 'bnb smart chain', 'binance smart chain'),
           'base': ('on base', 'base chain', 'base network', 'base mainnet')}
_MONTHS = ('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
           'September', 'October', 'November', 'December')
_DATE = re.compile(r'(?<!\w)(?:([0-9]{4})-([0-9]{2})-([0-9]{2})(?![0-9])|('
                   + '|'.join(_MONTHS) + r') ([0-9]{1,2}), ([0-9]{4})(?![0-9]))')


def _url(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme in ('http', 'https') and parts.hostname and parts.username is None and parts.password is None:
            host = parts.hostname.rstrip('.')
            port = parts.port
            if ':' in host:
                host = '[' + host + ']'
            if port is not None and port != (443 if parts.scheme == 'https' else 80):
                host += ':' + str(port)
            return parts.scheme, host, parts.path or '/'
    except ValueError:
        pass
    return None


def _publisher(url):
    if not url:
        return 'unknown'
    _, host, path = url
    host = host[1:host.index(']')] if host.startswith('[') else host.split(':', 1)[0]
    if host == 'github.com' and path.strip('/'):
        return 'github.com/' + path.split('/')[1].lower()
    # ponytail: no public-suffix list; add one if a co.uk-style host matters.
    return '.'.join(host.split('.')[-2:])


def _evidence_path(url):
    if not url:
        return None
    _, host, path = url
    if '\\' in path or re.search(r'%(?:2f|5c|25)', path, re.IGNORECASE) or re.search(r'%(?![0-9a-fA-F]{2})', path):
        return None

    def unreserved(match):
        char = chr(int(match[1], 16))
        return char if char in _UNRESERVED else match[0].upper()

    segments = _PERCENT.sub(unreserved, path).split('/')
    # Reject dot segments before a fetcher or an origin can resolve a different path.
    if any(segment in ('.', '..') for segment in segments):
        return None
    if host == 'github.com':
        segments[1:3] = [segment.lower() for segment in segments[1:3]]
    return host, '/'.join(segments).rstrip('/') or '/'


def _scope(row):
    network, mint = row.get('network'), row.get('mint')
    if not (chains.valid_chain(network) and chains.valid_address(mint)):
        return None
    return network, mint.lower() if chains.EVM_ADDRESS.fullmatch(mint) else mint


def _same_scope(left, right):
    return bool(left and right and left[0] == right[0] and chains.same_address(left[1], right[1]))


def _windows(text):
    windows = []
    for hit in _ADDRESS.finditer(text):
        left = max(0, hit.start() - (WINDOW_CHARS - len(hit[0])) // 2)
        right = left + WINDOW_CHARS
        window = text[left:right]
        # A clipped word cannot become an apparent project name or mint at the edge.
        if left and _WORD_CHAR.fullmatch(text[left - 1]):
            window = re.sub(r'^\w+', '', window)
        if right < len(text) and (_WORD_CHAR.fullmatch(text[right]) or text.startswith('::', right)):
            window = re.sub(r'\w+$', '', window)
        windows.append(window)
        if len(windows) == WINDOWS_MAX:
            break
    return windows


def _finite(value):
    return type(value) in (float, int) and math.isfinite(value)


_API_READERS = {'api.fxtwitter.com': 'fx', 'frontend-api-v3.pump.fun': 'pump'}
PUMP_PAGE_HOSTS = frozenset(('pump.fun', 'www.pump.fun'))


def api_reader(source_url):
    source = _url(source_url)
    if source is None:
        return None
    host = source[1].split(':', 1)[0]
    if host in PUMP_PAGE_HOSTS and source[2].startswith('/coin/'):
        return 'pump'
    return _API_READERS.get(host)


def api_created_at(reader, timestamp):
    if type(timestamp) is not int or not 0 < timestamp < 10**15:
        return None
    return timestamp / 1000 if reader == 'pump' and timestamp >= 10**12 else timestamp


def api_evidence_text(reader, fields):
    if reader == 'pump':
        return '\n'.join(fields[key] for key in ('name', 'symbol', 'mint', 'description')
                         if isinstance(fields.get(key), str) and fields[key])
    values = [fields.get(key) for key in ('post_text', 'bio', 'quoted_text', 'replied_text')]
    media = fields.get('media_alt_text')
    if isinstance(media, list):
        values.extend(media)
    return '\n'.join(value for value in values if isinstance(value, str) and value)


def _api_capture_digest(raw_digest, fields):
    return sha256(canonical_json([raw_digest, fields])).hexdigest()


def record(conn, *, actor_id, kind, source_url, text, now, query, scope, structured=None,
           observed_at=None, observed_basis='unknown', requested_url=None, http_status=None,
           discovery=None, caller_subject=None, wake_context=None, api_capture=False, raw_sha256=None):
    """Persist host scope and timestamps. Caller subject is an audit label."""
    if kind not in KINDS or observed_basis not in OBSERVED_BASIS or not _finite(now):
        raise ValueError('receipt_metadata_invalid')
    if (observed_basis == 'unknown') != (observed_at is None) or (observed_at is not None and not _finite(observed_at)):
        raise ValueError('observed_time_invalid')
    if (scope.get('network') is not None or scope.get('mint') is not None) and _scope(scope) is None:
        raise ValueError('receipt_scope_invalid')
    if WAKE_CONTEXT in query:
        raise ValueError('receipt_query_reserved')
    if wake_context is not None:
        query = dict(query, **{WAKE_CONTEXT: wake_context})
    network, mint = _scope(scope) or (None, None)
    source = _url(source_url)
    if kind == 'third_party_render' and (source is None or source[:2] != ('https', 'r.jina.ai')
            or type(http_status) is not int or not 200 <= http_status < 300 or observed_basis != 'unknown'):
        raise ValueError('render_receipt_invalid')
    normalized = _evidence_path(source)
    provider = structured.get('provider') if isinstance(structured, dict) else None
    publisher = _publisher((source[0], *normalized) if normalized else source)
    if kind in ('chain', 'market') and isinstance(provider, str) and provider:
        publisher = provider
    text = text or ''
    digest = sha256(text.encode('utf-8')).hexdigest() if text else None
    if raw_sha256 is not None:
        if (not api_capture or text or network != 'solana' or source != ('https', 'pump.fun', f'/coin/{mint}')
                or not isinstance(raw_sha256, str)
                or not re.fullmatch(r'[0-9a-f]{64}', raw_sha256)):
            raise ValueError('prehashed_capture_invalid')
        digest = raw_sha256  # The isolated helper hashed the full HTML before discarding it.
    if api_capture:
        reader = api_reader(source_url)
        if kind != 'web' or not reader or not digest or not isinstance(structured, dict):
            raise ValueError('api_capture_invalid')
        text = api_evidence_text(reader, structured)
        structured = {**structured, f'{reader}_capture_sha256': _api_capture_digest(digest, structured)}
    packed = canonical_json(structured) if structured is not None else None
    if api_capture and len(packed) > STRUCTURED_MAX:
        raise ValueError('api_capture_too_large')
    key = uuid.uuid4().hex
    with write_transaction(conn):
        for statement in _DDL:
            conn.execute(statement)
        earlier = conn.execute('SELECT content_root FROM invest_receipts WHERE sha256=? ORDER BY retrieved_at,rowid LIMIT 1',
                               (digest,)).fetchone() if digest else None
        root = source[0] + '://' + source[1] + source[2] if source else key
        conn.execute('INSERT INTO invest_receipts VALUES(' + ','.join('?' for _ in range(22)) + ')',
                     (key, actor_id, kind, source_url, requested_url, publisher, earlier[0] if earlier else root,
                      discovery, _encode(caller_subject) if caller_subject is not None else None, network, mint,
                      _encode(scope.get('entities') or []), _encode(query), http_status,
                      now, observed_at, observed_basis, digest, text[:EXTRACT_MAX],
                      packed.decode('utf-8') if packed is not None and len(packed) <= STRUCTURED_MAX else None,
                      _encode(_windows(text)), int(kind not in (*TRADER_KINDS, 'fast_omo', 'search'))))
    return key


def _encode(value):
    return canonical_json(value).decode('utf-8')


def _read(conn, column, keys, *, now=None, since=None, scope=None, require_http=False):
    keys = tuple(dict.fromkeys(keys))
    if not keys or not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='invest_receipts'").fetchone():
        return {}
    where = [f'{column} IN (SELECT value FROM json_each(?))']
    args = [_encode(keys)]
    if now is not None:
        where.append('retrieved_at<=?')
        args.append(now)
    if since is not None:
        where.append('retrieved_at>=?')
        args.append(since)
    if scope is not None:
        where.append('network=? AND mint=?')
        args.extend(scope)
    if require_http:
        where.append('http_status BETWEEN 200 AND 299')
    cursor = conn.execute('SELECT * FROM invest_receipts WHERE ' + ' AND '.join(where), args)
    names = [item[0] for item in cursor.description]
    result = {}
    for row in cursor:
        fields = dict(zip(names, row))
        for key in _JSON_COLUMNS:
            if fields[key] is not None:
                fields[key] = json.loads(fields[key])
        result[fields['id']] = fields
    return result


def get(conn, ids):
    """Map receipt IDs to their decoded rows, omitting IDs that do not exist."""
    return _read(conn, 'id', (ids,) if isinstance(ids, str) else ids)


def prior_coin_receipts(conn, *, actor_id, identity, through, replay_run_id=None):
    """Read captures in retrieval order from the actor or the host-attested replay case."""
    scope = _scope(identity)
    if scope is None:
        return
    owner = ('actor_id=?' if replay_run_id is None else
             'id IN (SELECT receipt_id FROM invest_replay_receipt_sources WHERE run_id=?)')
    rows = conn.execute(f'''SELECT id, kind, network, mint, retrieved_at, sha256, extract, entities, windows,
        json_extract(query,'$._invest_wake'),
        CASE WHEN kind IN (?,?,?) THEN json_extract(structured,'$.text') END, source_url,
        CASE WHEN COALESCE(json_type(structured,'$.fx_capture_sha256'),
                           json_type(structured,'$.pump_capture_sha256')) IS NOT NULL THEN structured END
        FROM invest_receipts WHERE {owner} AND retrieved_at<=?
        ORDER BY retrieved_at,rowid''', (*_PAGE_CAPTURE_KINDS, actor_id if replay_run_id is None else replay_run_id, through))
    for key, kind, network, mint, at, digest, extract, entities, windows, wake, captured, source_url, api_capture in rows:
        context = json.loads(wake) if wake is not None else {}
        leased = any(_same_scope(_scope(item), scope) for item in context.get('leases', ()))
        row = dict(network=network, mint=mint, extract=extract, entities=json.loads(entities),
                   windows=json.loads(windows) if windows is not None else [])
        if not (replay_run_id is not None or leased or about(row, identity) in ('coin', 'mentions')
                or (network is None and binding_of(row, identity) == 'mentions_contract')):
            continue
        reader = api_reader(source_url)
        if reader and api_capture is not None:
            fields = json.loads(api_capture)
            saved = fields.pop(f'{reader}_capture_sha256', None)
            history_text = api_evidence_text(reader, fields)
            unverifiable = (saved != _api_capture_digest(digest, fields) or history_text[:EXTRACT_MAX] != extract)
        else:
            prefix_len = len(extract or '')
            full = isinstance(captured, str) and len(captured) > prefix_len
            verified_capture = full or (wake is not None and captured is not None)
            complete = captured if verified_capture else extract if prefix_len < EXTRACT_MAX else None
            # A clipped page receipt from a wake needs the original captured slice.
            missing_capture = (kind in _PAGE_CAPTURE_KINDS and (wake is not None or reader)
                               and prefix_len >= EXTRACT_MAX and captured is None)
            unverifiable = (missing_capture or (complete is not None and (not isinstance(complete, str)
                            or (sha256(complete.encode()).hexdigest() if complete else None) != digest))
                            or (verified_capture and captured[:EXTRACT_MAX] != extract))
            history_text = captured if full else extract
        if unverifiable:
            LOG.warning('invest_exit_history_unverifiable actor=%s receipt=%s', actor_id, key)
            raise ExitHistoryUnverifiable(key)
        yield key, at, digest, history_text


def _term(value, *, flags=re.IGNORECASE):
    return re.compile(r'(?<!\w)' + re.escape(value) + r'(?!\w)', flags)


def binding_of(receipt, identity):
    scope = _scope(identity)
    if scope is None:
        return 'none'
    network, mint = scope
    address = re.compile(r'(?<!\w)' + re.escape(mint) + r'(?!\w|::)',
                         re.IGNORECASE if chains.EVM_ADDRESS.fullmatch(mint) else 0)
    name = identity.get('name')
    project = _term(name.strip()) if isinstance(name, str) and name.strip() else None
    chain_terms = [_term(term) for term in _CHAINS.get(network, (network,))]
    had_mint = had_name_and_chain = False
    for window in receipt.get('windows') or ():
        saw_mint = bool(address.search(window))
        had_mint |= saw_mint
        if project and project.search(window):
            remainder = project.sub(' ', address.sub(' ', window))
            if any(term.search(remainder) for term in chain_terms):
                if saw_mint:
                    return 'associates'
                had_name_and_chain = True
    extract = receipt.get('extract') or ''
    if had_mint or address.search(extract):
        return 'mentions_contract'
    if had_name_and_chain or (project and project.search(extract)
                              and any(term.search(project.sub(' ', extract)) for term in chain_terms)):
        return 'name_and_chain'
    ticker = identity.get('ticker')
    return 'ticker' if isinstance(ticker, str) and ticker.strip() and _term(ticker.strip()).search(extract) else 'none'


def about(receipt, identity):
    target = _scope(identity)
    claimed = _scope(receipt)
    if target is None:
        return 'unbound'
    if claimed:
        return 'coin' if _same_scope(claimed, target) else 'other'
    if binding_of(receipt, identity) == 'associates':
        return 'coin'
    entities = [item for item in receipt.get('entities') or ()
                if (isinstance(item, dict) and _scope(item)) or chains.valid_address(item)]
    for item in entities:
        if (_same_scope(_scope(item), target) if isinstance(item, dict) else chains.same_address(item, target[1])):
            return 'mentions'
    return 'other' if entities else 'unbound'


def _site_url(identity):
    site = identity.get('site')
    if isinstance(site, str) and site and '://' not in site:
        site = 'https://' + site
    return _url(site)


def _declared_urls(identity):
    sources = [('project_site', _site_url(identity)), ('repo', _url(identity.get('repo')))]
    accounts = identity.get('accounts')
    if isinstance(accounts, (tuple, list)):
        sources.extend(('dev_account', _url(account)) for account in accounts)
    return sources


def _paths(identity, *, default_branches=None):
    for kind, url in _declared_urls(identity):
        if path := _official_path(url, default_branches=default_branches):
            host, prefix = path
            if kind == 'repo' and host != 'github.com':
                continue
            if host == 'github.com' and kind in ('project_site', 'repo') and prefix.count('/') < 2:
                continue
            if kind == 'dev_account' and prefix == '/':
                continue
            yield kind, path


def _matches_path(official, requested):
    official_host, prefix = official
    host, path = requested
    return host == official_host and (prefix == '/' or path == prefix or path.startswith(prefix + '/'))


def _homepage_matches_url(url, path):
    if _evidence_path(_url(url)) != path:
        return False
    parsed = urlsplit(url)
    return not parsed.query and not parsed.fragment and parsed.path.count('/') <= 1


def market_anchor_matches(anchor, witness, *, source_url):
    """A listed homepage can corroborate only a final homepage on the same exact host."""
    if witness is None or not _matches_path(anchor, witness):
        return False
    return anchor[1] not in _HOMEPAGES or (witness[1] in _HOMEPAGES and _homepage_matches_url(source_url, witness))


def _repo_key(owner, repo):
    if _GITHUB_OWNER.fullmatch(owner) and _GITHUB_REPO.fullmatch(repo) and repo not in ('.', '..'):
        return f'{owner.lower()}/{repo.lower()}'
    return None


def _branch_parts(branch):
    if (not isinstance(branch, str) or not branch or len(branch) > 255 or branch.lower() == 'head'
            or branch.startswith('-') or '..' in branch or _SHA_LIKE.fullmatch(branch)):
        return ()
    parts = tuple(branch.split('/'))
    if all(_BRANCH_PART.fullmatch(part) and not part.endswith(('.', '.lock')) for part in parts):
        return parts
    return ()


def _github_api_path(url):
    source = _url(url)
    path = _evidence_path(source)
    if source is None or source[0] != 'https' or path is None or path[0] != 'api.github.com':
        return None
    parsed = urlsplit(url)
    return None if parsed.query or parsed.fragment else path[1]


def _github_api_repo(path):
    segments = path.split('/')[1:] if path else ()
    return _repo_key(*segments[1:]) if len(segments) == 3 and segments[0] == 'repos' else None


def _github_captured_page(receipt):
    status = receipt.get('http_status')
    if type(status) is not int or not 200 <= status < 300:
        return None
    url = receipt.get('source_url')
    page = receipt.get('structured')
    if url and isinstance(page, dict) and page.get('url') == page.get('response_url') == url and page.get('status') == status:
        return page
    return None


def _github_api_location(receipt):
    at, receipt_id = (receipt.get(key) for key in ('retrieved_at', 'id'))
    if (receipt.get('kind') != 'repo' or not receipt.get('independent') or not _finite(at)
            or not isinstance(receipt_id, str) or not receipt_id):
        return None
    path = _github_api_path(receipt.get('source_url'))
    if repo := _github_api_repo(path):
        return repo, at, receipt_id, False
    if path and _GITHUB_REPO_ID_PATH.fullmatch(path) and _github_captured_page(receipt) is not None:
        if repo := _github_api_repo(_github_api_path(receipt.get('requested_url'))):
            return repo, at, receipt_id, True
    return None


def _github_branch_receipt(receipt):
    location = _github_api_location(receipt)
    if location is None or location[3]:
        return None
    page = _github_captured_page(receipt)
    if page is None:
        return None
    repo, at, receipt_id, _ = location
    text = page.get('text')
    if (type(page.get('offset')) is not int or page['offset'] != 0 or page.get('truncated') is not False
            or page.get('next_offset') is not None or not isinstance(text, str) or page.get('text_length') != len(text)):
        return None
    try:
        if sha256(text.encode('utf-8')).hexdigest() != receipt.get('sha256'):
            return None
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return None
    name = payload.get('full_name') if isinstance(payload, dict) else None
    branch = payload.get('default_branch') if isinstance(payload, dict) else None
    if not isinstance(name, str) or name.lower() != repo or not _branch_parts(branch):
        return None
    return repo, branch, at, receipt_id


def github_default_branches(receipts, *, repositories=None, now=None):
    """Resolve each repository from its newest exact API receipt or matching tie."""
    if now is not None and not _finite(now):
        return {}
    latest = {}
    for receipt in receipts:
        location = _github_api_location(receipt)
        if location is None or (repositories is not None and location[0] not in repositories):
            continue
        repo, at, _, _ = location
        if now is not None and not now - GITHUB_BRANCH_MAX_AGE_S <= at <= now:
            continue
        newest, rows = latest.get(repo, (None, []))
        if newest is None or at > newest:
            latest[repo] = at, [receipt]
        elif at == newest:
            rows.append(receipt)
    branches = {}
    for repo, (at, rows) in sorted(latest.items()):
        proofs = [_github_branch_receipt(row) for row in rows]
        if any(proof is None for proof in proofs) or len({proof[1] for proof in proofs}) != 1:
            continue
        branches[repo] = dict(default_branch=proofs[0][1], receipt_id=min(proof[3] for proof in proofs), retrieved_at=at)
    return branches


def journal_github_default_branches(conn, identities, *, now):
    """Read current branch metadata for the declared repositories, including uncited receipts."""
    if not _finite(now):
        return {}
    repositories = set()
    for identity in identities:
        if not isinstance(identity, dict):
            continue
        for _, url in _declared_urls(identity):
            path = _evidence_path(url)
            if path is None or url[0] != 'https' or path[0] != 'github.com':
                continue
            segments = path[1].split('/')[1:]
            if len(segments) >= 2 and (repo := _repo_key(*segments[:2])):
                repositories.add(repo)
    if not repositories:
        return {}
    rows = _read(conn, 'publisher', ('github.com',), now=now, since=now - GITHUB_BRANCH_MAX_AGE_S)
    return github_default_branches(rows.values(), repositories=repositories, now=now)


def _official_path(url, *, default_branches=None):
    path = _evidence_path(url)
    if path is None or url[0] != 'https':
        return None
    host, prefix = path
    hostname = host.split(':', 1)[0]
    if hostname in _API_READERS or (hostname in PUMP_PAGE_HOSTS and prefix.startswith('/coin/')):
        return None  # Aggregated listings cannot witness the publisher's identity.
    if hostname != 'github.com':
        if hostname.endswith(('.github.com', '.githubusercontent.com')) or hostname == 'githubusercontent.com':
            return None
        return path
    segments = prefix.split('/')[1:]
    if host != 'github.com' or len(segments) < 2 or not all(segments):
        return None
    repo = _repo_key(*segments[:2])
    if repo is None:
        return None
    if len(segments) == 2:
        return path
    proof = (default_branches or {}).get(repo)
    branch = _branch_parts(proof.get('default_branch')) if isinstance(proof, dict) else ()
    if not branch:
        return None
    section, tail = segments[2], tuple(segments[3:])
    if (section == 'tree' and tail == branch) or (section == 'blob' and tail[:len(branch)] == branch and len(tail) > len(branch)):
        return path
    return None


def _allows_anchor(path, identity):
    host, prefix = path
    hostname = host.split(':', 1)[0]
    if any(hostname == domain or hostname.endswith('.' + domain) for domain in _SHARED_PLATFORMS):
        segments = prefix.split('/')[1:]
        return len(segments) >= 2 and all(segments)
    if prefix != '/':
        return True
    site = _site_url(identity)
    return site is not None and site[0] == 'https' and site[1] == host and _evidence_path(site) is not None


def market_link_paths(receipt, identity, *, default_branches=None):
    """Return eligible HTTPS link prefixes from an exact base-mint provider receipt."""
    if receipt.get('kind') != 'market' or not _same_scope(_scope(receipt), _scope(identity)):
        return set()
    structured = receipt.get('structured')
    if not isinstance(structured, dict) or structured.get('provider') != 'dexscreener':
        return set()
    claim = structured.get('provider_claim')
    reserves = claim.get('reserves') if isinstance(claim, dict) else None
    if not isinstance(reserves, dict) or not chains.same_address(reserves.get('base_token'), receipt['mint']):
        return set()
    links = claim.get('listed_links')
    paths = set()
    for link in links if isinstance(links, list) else ():
        url = link.get('url') if isinstance(link, dict) else None
        path = _official_path(_url(url), default_branches=default_branches)
        if path is None or not _allows_anchor(path, identity):
            continue
        if path[1] not in _HOMEPAGES or _homepage_matches_url(url, path):
            paths.add(path)
    return paths


def identity_paths(receipts, identity, *, default_branches=None):
    """Find official paths with a passage tying the project name to its exact mint and chain."""
    found = {}
    receipts = tuple(receipts)
    if default_branches is None:
        default_branches = github_default_branches(receipts)
    paths = tuple(_paths(identity, default_branches=default_branches))
    for receipt in receipts:
        final = _official_path(_url(receipt.get('source_url')), default_branches=default_branches)
        if not final or not receipt.get('independent') or receipt.get('kind') not in ('web', 'repo', 'product_test'):
            continue
        if binding_of(receipt, identity) != 'associates' or about(receipt, identity) != 'coin':
            continue
        for path, official in paths:
            if _matches_path(official, final):
                found.setdefault(path, official)
    return found


def _current_market_anchor(receipt, now):
    observed, retrieved = receipt.get('observed_at'), receipt.get('retrieved_at')
    return _finite(observed) and _finite(retrieved) and now - MARKET_ANCHOR_MAX_AGE_S <= observed <= retrieved <= now


def anchored_source_paths(receipts, identity, *, now=None, default_branches=None):
    """Return fresh listed prefixes that have an association witness on the exact host."""
    if not _finite(now):
        return set()
    receipts = tuple(receipt for receipt in receipts if _finite(receipt.get('retrieved_at')) and receipt['retrieved_at'] <= now)
    if default_branches is None:
        default_branches = github_default_branches(receipts, now=now)
    anchors = {path for receipt in receipts if _current_market_anchor(receipt, now)
               for path in market_link_paths(receipt, identity, default_branches=default_branches)}
    found = set()
    for receipt in receipts:
        source_url = receipt.get('source_url')
        witness = _official_path(_url(source_url), default_branches=default_branches)
        if witness is None:
            continue
        for official in identity_paths((receipt,), identity, default_branches=default_branches).values():
            # Both paths prefix the witness. Keep whichever places the narrower limit.
            for anchor in anchors:
                if market_anchor_matches(anchor, witness, source_url=source_url):
                    found.add(anchor if _matches_path(official, anchor) else official)
    return found


def primary_paths(conn, identity, *, now=None):
    """Read anchored locations from exact-token and candidate publisher receipts as of the cutoff."""
    scope = _scope(identity)
    if scope is None or not _finite(now):
        return set()
    branches = journal_github_default_branches(conn, (identity,), now=now)
    publishers = {_publisher((None, *path)) for _, path in _paths(identity, default_branches=branches)}
    witnesses = _read(conn, 'publisher', sorted(publishers), now=now, require_http=True)
    anchors = _read(conn, 'publisher', ('dexscreener',), now=now, scope=scope)
    return anchored_source_paths((witnesses | anchors).values(), identity, now=now, default_branches=branches)


def source_type(receipt, identity, *, verified_paths=None, default_branches=None):
    """Classify final URLs against host-verified, market-anchored prefixes."""
    kind = receipt.get('kind')
    if kind == 'chain':
        return 'chain'
    if kind in TRADER_KINDS:
        return 'trader'
    if kind in ('search', 'market', 'provider_metrics'):
        return 'aggregator'
    if kind in ('web', 'repo', 'product_test'):
        source_url = receipt.get('source_url')
        final = _official_path(_url(source_url), default_branches=default_branches)
        if final and any(_allows_anchor(path, identity) and market_anchor_matches(path, final, source_url=source_url)
                         for path in verified_paths or ()):
            return 'primary'
    return 'secondary'


def dated_observed_at(text, passage):
    if not isinstance(text, str) or not isinstance(passage, str) or passage not in text:
        return None
    matches = list(_DATE.finditer(passage))
    if len(matches) != 1:
        return None
    year, month, day, month_name, named_day, named_year = matches[0].groups()
    if month_name:
        year, month, day = named_year, _MONTHS.index(month_name) + 1, named_day
    try:
        return datetime(int(year), int(month), int(day), tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
