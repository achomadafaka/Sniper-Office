"""Exact public research routes admitted by the host proxy."""

import re
from urllib.parse import urlsplit

from ..desk.invest_runs import is_public_address
from ..public_quote_pace import Gate, ReadGate


RUGCHECK_HOST = 'api.rugcheck.xyz'
GOPLUS_HOST = 'api.gopluslabs.io'
OPENOCEAN_HOST = 'open-api.openocean.finance'
JINA_HOST = 'r.jina.ai'
OPENOCEAN_CHAINS = {
    'bsc': ('bsc', '0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d', 18),
    'ethereum': ('eth', '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', 6),
    'base': ('base', '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913', 6),
}
_RUG_REPORT = re.compile(rb'/v1/tokens/[1-9A-HJ-NP-Za-km-z]{32,44}/report')
_GOPLUS_REPORT = re.compile(rb'/api/v1/token_security/(?:1|56|8453)\?contract_addresses=0x[0-9a-f]{40}')
_OPENOCEAN_QUOTE = re.compile(
    rb'/v4/(bsc|eth|base)/quote\?inTokenAddress=(0x[0-9a-f]{40})&outTokenAddress=(0x[0-9a-f]{40})'
    rb'&amount=([0-9]{1,36}(?:\.[0-9]{1,18})?)&gasPrice=3')
_STABLES = {slug.encode(): address.encode() for slug, address, _ in OPENOCEAN_CHAINS.values()}
_READER_HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')
_READER_PATH = re.compile(r'/[A-Za-z0-9._~/-]*')
_SOCIAL = ('x.com', 'twitter.com', 't.co', 'twimg.com', 'fxtwitter.com', 'vxtwitter.com', 'fixupx.com', 'fixvx.com',
           't.me', 'telegram.org', 'telegram.me', 'telegram.dog', 'discord.com', 'discord.gg', 'reddit.com',
           'redd.it', 'facebook.com', 'fb.com', 'instagram.com', 'threads.net', 'tiktok.com', 'youtube.com',
           'youtu.be', 'linkedin.com', 'bsky.app', 'warpcast.com', 'truthsocial.com', 'pump.fun', 'nitter.net', 'xcancel.com',
           'jina.ai', 'web.archive.org', 'archive.ph', 'webcache.googleusercontent.com')
_CAPABILITY_PATH = {'share', 'invite', 's'}
_CAPABILITY_HEX = re.compile(r'(?:0[xX])?[A-Fa-f0-9]{20,}')
_CAPABILITY_URL_SAFE = re.compile(r'[A-Za-z0-9_-]{12,}')
_CAPABILITY_JWT = re.compile(r'(?:^|\.)eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{10,}(?:$|\.)')
_DOCUMENT_SLUG = re.compile(r'[A-Za-z]{3,}(?:-[A-Za-z]{3,})+(?:-(?:19|20)[0-9]{2})?')
_TX_HASH = re.compile(r'(?:0x)?[0-9a-fA-F]{64}')


def jina_host(host):
    host = host.rstrip('.')
    return host == 'jina.ai' or host.endswith('.jina.ai')


def _openocean_path(path):
    match = _OPENOCEAN_QUOTE.fullmatch(path)
    return bool(match and match[2] != match[3] == _STABLES[match[1]] and match[4].strip(b'0.'))


def _capability_fragment(part, *, exact_segment):
    hex_segment = _CAPABILITY_HEX.fullmatch(part)
    if hex_segment and not part.startswith('0x'):
        return True
    if exact_segment and is_public_address(part):
        return False
    if hex_segment:
        return True
    if not _CAPABILITY_URL_SAFE.fullmatch(part) or _DOCUMENT_SLUG.fullmatch(part):
        return False
    return ('_' in part or len(part)>=43 and part==part.lower() and part.count('-')<=1
            or all(any(check(ch) for ch in part) for check in (str.isupper,str.islower,str.isdigit)))


def _capability_segment(part, parent):
    if parent=='tx' and _TX_HASH.fullmatch(part):
        return False
    fragments=part.split('.')
    return bool(_CAPABILITY_JWT.search(part) or any(_capability_fragment(fragment,exact_segment=len(fragments)==1)
                                                   for fragment in fragments))


def reader_url(url):
    """Return the public document URL without any query strings or fragments."""
    if not isinstance(url, str) or not 0 < len(url) <= 1800 or any(not 32 < ord(ch) < 127 for ch in url):
        return None
    try:
        parsed = urlsplit(url)
        host, path = parsed.hostname, parsed.path or '/'
    except ValueError:
        return None
    segments = path.split('/')
    if (parsed.scheme != 'https' or host is None or parsed.netloc.lower() != host or not _READER_HOST.fullmatch(host)
            or any(host == domain or host.endswith('.'+domain) for domain in _SOCIAL)
            or not _READER_PATH.fullmatch(path) or '//' in path
            or any(part in ('.','..') or part.casefold() in _CAPABILITY_PATH or _capability_segment(part,parent)
                   for parent,part in zip(segments,segments[1:]))):
        return None
    return 'https://' + host + path


def _reader_destination(path):
    try:
        url = path.decode('ascii').removeprefix('/')
    except UnicodeError:
        return None
    return url if reader_url(url) == url else None


def gates(directory):
    providers = ((RUGCHECK_HOST, 'rugcheck', 2, _RUG_REPORT.fullmatch, None, None),
                 (GOPLUS_HOST, 'goplus', 3, _GOPLUS_REPORT.fullmatch, 1, None),
                 (OPENOCEAN_HOST, 'openocean', 3, _openocean_path, 200, None),
                 (JINA_HOST, 'jina', 4, _reader_destination, None, _reader_destination))
    if directory is None:
        return dict.fromkeys(host for host, *_ in providers)
    return {host: ReadGate(Gate(directory / f'read_{name}.db', pace_s=pace, bounded=True), path, code, dest)
            for host, name, pace, path, code, dest in providers}
