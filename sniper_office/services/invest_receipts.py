"""Append-only evidence recorded by the Investor Omo host tools."""

import json
import math
import re
import uuid
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlsplit

from ..desk import chains
from ..store import canonical_json, write_transaction


KINDS = ('web', 'search', 'repo', 'chain', 'market', 'product_test', 'fomo_thesis', 'trader_signal', 'fast_omo')
SOURCE_TYPES = ('primary', 'secondary', 'aggregator', 'trader', 'chain')
OBSERVED_BASIS = ('measured', 'published', 'dated_passage', 'unknown')
EXTRACT_MAX = 4000
STRUCTURED_MAX = 16384
WINDOWS_MAX = 20
WINDOW_CHARS = 200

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


def record(conn, *, actor_id, kind, source_url, text, now, query, scope, structured=None,
           observed_at=None, observed_basis='unknown', requested_url=None, http_status=None,
           discovery=None, caller_subject=None):
    """Persist host scope and timestamps. Caller subject is an audit label."""
    if kind not in KINDS or observed_basis not in OBSERVED_BASIS or not _finite(now):
        raise ValueError('receipt_metadata_invalid')
    if (observed_basis == 'unknown') != (observed_at is None) or (observed_at is not None and not _finite(observed_at)):
        raise ValueError('observed_time_invalid')
    if (scope.get('network') is not None or scope.get('mint') is not None) and _scope(scope) is None:
        raise ValueError('receipt_scope_invalid')
    network, mint = _scope(scope) or (None, None)
    source = _url(source_url)
    normalized = _evidence_path(source)
    provider = structured.get('provider') if isinstance(structured, dict) else None
    publisher = _publisher((source[0], *normalized) if normalized else source)
    if kind in ('chain', 'market') and isinstance(provider, str) and provider:
        publisher = provider
    packed = canonical_json(structured) if structured is not None else None
    text = text or ''
    digest = sha256(text.encode('utf-8')).hexdigest() if text else None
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
                      _encode(_windows(text)), int(kind not in ('fast_omo', 'search'))))
    return key


def _encode(value):
    return canonical_json(value).decode('utf-8')


def _read(conn, column, keys):
    keys = tuple(dict.fromkeys(keys))
    if not keys or not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='invest_receipts'").fetchone():
        return {}
    cursor = conn.execute(f'SELECT * FROM invest_receipts WHERE {column} IN (SELECT value FROM json_each(?))',
                          (_encode(keys),))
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


def _paths(identity):
    site = identity.get('site')
    if isinstance(site, str) and site and '://' not in site:
        site = 'https://' + site
    sources = [('project_site', _url(site)), ('repo', _url(identity.get('repo')))]
    accounts = identity.get('accounts')
    if isinstance(accounts, (tuple, list)):
        sources.extend(('dev_account', _url(account)) for account in accounts)
    for kind, url in sources:
        if path := _official_path(url):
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


def _official_path(url):
    path = _evidence_path(url)
    if path and path[0] == 'github.com':
        section = path[1].split('/')[3:4]
        if section and section[0].lower() in ('issues', 'discussions', 'pull', 'pulls'):
            return None
    return path


def market_link_paths(receipt, identity):
    """Return HTTPS link paths from an exact base-mint provider receipt."""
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
        url = _url(link.get('url')) if isinstance(link, dict) else None
        if url and url[0] == 'https' and (path := _official_path(url)):
            paths.add(path)
    return paths


def identity_paths(receipts, identity):
    """Find official paths with a passage tying the project name to its exact mint and chain."""
    found = {}
    paths = tuple(_paths(identity))
    for receipt in receipts:
        final = _official_path(_url(receipt.get('source_url')))
        if not final or not receipt.get('independent') or receipt.get('kind') not in ('web', 'repo', 'product_test'):
            continue
        if binding_of(receipt, identity) != 'associates' or about(receipt, identity) != 'coin':
            continue
        for path, official in paths:
            if _matches_path(official, final):
                found.setdefault(path, official)
    return found


def primary_paths(conn, identity):
    """Read the exact host and path prefixes confirmed by stored association receipts."""
    publishers = {_publisher((None, *path)) for _, path in _paths(identity)}
    receipts = _read(conn, 'publisher', sorted(publishers))
    return {path for receipt in receipts.values() for path in identity_paths((receipt,), identity).values()}


def source_type(receipt, identity, *, verified_paths=None):
    """Classify the receipt's final URL against verified host and path prefixes."""
    kind = receipt.get('kind')
    if kind == 'chain':
        return 'chain'
    if kind in ('fomo_thesis', 'trader_signal'):
        return 'trader'
    if kind in ('search', 'market'):
        return 'aggregator'
    if kind in ('web', 'repo', 'product_test'):
        final = _official_path(_url(receipt.get('source_url')))
        if verified_paths is None:
            verified_paths = identity_paths((receipt,), identity).values()
        if final and any(_matches_path(path, final) for path in verified_paths):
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
