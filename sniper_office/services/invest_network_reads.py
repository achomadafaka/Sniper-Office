"""Exact public research routes admitted by the host proxy."""

import re

from ..public_quote_pace import Gate, ReadGate


RUGCHECK_HOST = 'api.rugcheck.xyz'
GOPLUS_HOST = 'api.gopluslabs.io'
_RUG_REPORT = re.compile(rb'/v1/tokens/[1-9A-HJ-NP-Za-km-z]{32,44}/report')
_GOPLUS_REPORT = re.compile(rb'/api/v1/token_security/(?:1|56|8453)\?contract_addresses=0x[0-9a-f]{40}')


def gates(directory):
    providers = ((RUGCHECK_HOST, 'rugcheck', 2, _RUG_REPORT, None), (GOPLUS_HOST, 'goplus', 3, _GOPLUS_REPORT, 1))
    if directory is None:
        return dict.fromkeys(host for host, *_ in providers)
    return {host: ReadGate(Gate(directory / f'read_{name}.db', pace_s=pace, bounded=True), path.fullmatch, code)
            for host, name, pace, path, code in providers}
