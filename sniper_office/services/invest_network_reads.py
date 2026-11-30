"""Exact public research routes admitted by the host proxy."""

import re

from ..public_quote_pace import Gate, ReadGate


RUGCHECK_HOST = 'api.rugcheck.xyz'
GOPLUS_HOST = 'api.gopluslabs.io'
OPENOCEAN_HOST = 'open-api.openocean.finance'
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


def _openocean_path(path):
    match = _OPENOCEAN_QUOTE.fullmatch(path)
    return bool(match and match[2] != match[3] == _STABLES[match[1]] and match[4].strip(b'0.'))


def gates(directory):
    providers = ((RUGCHECK_HOST, 'rugcheck', 2, _RUG_REPORT.fullmatch, None),
                 (GOPLUS_HOST, 'goplus', 3, _GOPLUS_REPORT.fullmatch, 1),
                 (OPENOCEAN_HOST, 'openocean', 3, _openocean_path, None))
    if directory is None:
        return dict.fromkeys(host for host, *_ in providers)
    return {host: ReadGate(Gate(directory / f'read_{name}.db', pace_s=pace, bounded=True), path, code)
            for host, name, pace, path, code in providers}
