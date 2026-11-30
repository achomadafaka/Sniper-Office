"""Exact public research routes admitted by the host proxy."""

import re

from ..public_quote_pace import Gate, ReadGate


RUGCHECK_HOST = 'api.rugcheck.xyz'
_RUG_REPORT = re.compile(rb'/v1/tokens/[1-9A-HJ-NP-Za-km-z]{32,44}/report')


def gates(directory):
    return {RUGCHECK_HOST: ReadGate(Gate(directory / 'read_rugcheck.db', pace_s=2, bounded=True), _RUG_REPORT.fullmatch)}
