"""Fixed-endpoint public data and the bounded capture used in the tool sandbox."""

from http.client import HTTPException, HTTPSConnection
from datetime import datetime
from decimal import Decimal, localcontext
import json
import math
import re
import ssl
import sys
from urllib.parse import urlsplit


RUGCHECK = 'https://api.rugcheck.xyz'
GOPLUS = 'https://api.gopluslabs.io/api/v1/token_security'
GOPLUS_CHAINS = {'ethereum': 1, 'bsc': 56, 'base': 8453}
BODY_LIMIT = 64 * 1024
WIRE_LIMIT = 6 * BODY_LIMIT + 4096  # JSON escaping can expand a captured UTF-8 body.
_BASE58 = re.compile(r'[1-9A-HJ-NP-Za-km-z]{32,44}')
_EVM = re.compile(r'0x[0-9a-fA-F]{40}')
_DATE = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})', re.ASCII)
_CONTROLS = re.compile(r'[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069]')


def _object(value):
    return value if isinstance(value, dict) else {}


def _int(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _percent(value):
    return value if type(value) in (int, float) and 0 <= value <= 100 else None


def _flag(value):
    return value if isinstance(value, bool) else None


def _timestamp(value):
    if isinstance(value, str) and len(value) <= 40 and _DATE.fullmatch(value):
        try:
            return datetime.fromisoformat(value).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def jupiter_fields(row):
    audit = _object(row.get('audit'))
    return dict(state='known', provider='jupiter_tokens_v2', observed_basis='provider_reported', scope_basis='exact_echo',
                provider_as_of=_timestamp(row.get('updatedAt')),
                holder_count=_int(row.get('holderCount')), top_holders_pct=_percent(audit.get('topHoldersPercentage')),
                mint_authority_disabled=_flag(audit.get('mintAuthorityDisabled')),
                freeze_authority_disabled=_flag(audit.get('freezeAuthorityDisabled')),
                dev_balance_pct=_percent(row.get('devBalancePercentage', audit.get('devBalancePercentage'))),
                dev_mints=_int(audit.get('devMints', row.get('devMints'))),
                dev_migrations=_int(audit.get('devMigrations', row.get('devMigrations'))))


def rugcheck_fields(row, mint):
    if not isinstance(row, dict) or row.get('mint') != mint:
        return None
    raw_pools, raw_risks = row.get('markets'), row.get('risks')
    pools, risks = [], []
    pool_count = len(raw_pools) if isinstance(raw_pools, list) else None
    missing = 0 if pool_count is not None else None
    for index, market in enumerate(raw_pools if pool_count is not None else []):
        lp = _object(_object(market).get('lp'))
        pool = _object(market).get('pubkey')
        pct = _percent(lp.get('lpLockedPct'))
        if not isinstance(pool, str) or not _BASE58.fullmatch(pool) or pct is None:
            missing += 1
        elif index < 8:
            pools.append(dict(pool=pool, lp_locked_pct=pct))
    truncated = pool_count is not None and pool_count > 8
    for risk in (raw_risks[:8] if isinstance(raw_risks, list) else []):
        if isinstance(risk, dict):
            risks.append({key: _CONTROLS.sub('', value[:200]) for key in ('name', 'level', 'description')
                          if isinstance(value := risk.get(key), str)})
    return dict(state='known', provider='rugcheck', observed_basis='provider_reported', scope_basis='exact_echo',
                cached=True, provider_as_of=_timestamp(row.get('updatedAt')),
                pool_count=pool_count, pools_without_lock_data=missing, pools_truncated=truncated,
                overall_lp_lock_state='reported' if pool_count and missing == 0 and not truncated else 'unknown',
                lp_locked_pct_by_pool=pools or None, risks=risks if isinstance(raw_risks, list) else None,
                risk_count=len(raw_risks) if isinstance(raw_risks, list) else None, rugged=_flag(row.get('rugged')),
                score=_int(row.get('score')), score_normalised=_int(row.get('score_normalised')))


def _evm(value):
    return value.lower() if isinstance(value, str) and _EVM.fullmatch(value) else None


def _reported_int(value):
    if isinstance(value, str) and 0 < len(value) <= 19 and value.isascii() and value.isdecimal():
        value = int(value)
    return _int(value)


def _binary(value):
    return {'0': False, '1': True}.get(str(value)) if type(value) in (str, int) else None


def _fraction(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9](?:\.[0-9]{1,24})?', value):
        return None
    return value if 0 <= float(value) <= 1 else None


def _holder_rows(rows):
    if not isinstance(rows, list):
        return None, None, False
    valid, dropped = [], 0
    for index, holder in enumerate(rows):
        if not isinstance(holder, dict) or (address := _evm(holder.get('address'))) is None:
            dropped += 1
        elif index < 10:
            valid.append(dict(address=address, share_fraction=_fraction(holder.get('percent')),
                              locked=_binary(holder.get('is_locked'))))
    return valid or None, dropped, len(rows) > 10


def goplus_fields(payload, address):
    payload = _object(payload)
    if type(payload.get('code')) is not int or payload['code'] != 1:
        return None
    matches = [row for key, row in _object(payload.get('result')).items() if _evm(key) == address]
    if len(matches) != 1 or not isinstance(row := matches[0], dict):
        return None
    if not row:
        return dict(state='unknown', reason='provider_metrics_unavailable')
    decimals = _reported_int(row.get('decimals'))
    holders, dropped, truncated = _holder_rows(row.get('holders'))
    lp, lp_dropped, lp_truncated = _holder_rows(row.get('lp_holders'))
    shares = [item['share_fraction'] for item in holders or []]
    concentration = None
    if shares and not dropped and not truncated and None not in shares:
        total = sum(map(float, shares))
        concentration = total if total <= 1 else None
    return dict(state='known', provider='goplus', observed_basis='provider_reported', scope_basis='exact_echo',
                holder_count=_reported_int(row.get('holder_count')), top_holders=holders,
                holders_dropped=dropped, holders_truncated=truncated, top_holder_concentration=concentration,
                lp_holders=lp, lp_holders_dropped=lp_dropped, lp_holders_truncated=lp_truncated,
                is_honeypot=_binary(row.get('is_honeypot')),
                is_proxy=_binary(row.get('is_proxy')), is_open_source=_binary(row.get('is_open_source')),
                buy_tax_fraction=_fraction(row.get('buy_tax')), sell_tax_fraction=_fraction(row.get('sell_tax')),
                owner_address=_evm(row.get('owner_address')), decimals=decimals if decimals is not None and decimals <= 255 else None)


def _uint256(value):
    if isinstance(value, str) and 0 < len(value) <= 78 and value.isascii() and value.isdecimal():
        number = int(value)
        if 0 < number < 2**256:
            return number
    return None


def openocean_fields(payload, address, stable, stable_decimals, requested):
    payload = _object(payload)
    if type(payload.get('code')) is not int or payload['code'] != 200:
        return None
    data = _object(payload.get('data'))
    token_in, token_out = _object(data.get('inToken')), _object(data.get('outToken'))
    if (_evm(token_in.get('address')) != address or _evm(token_out.get('address')) != stable
            or _reported_int(token_out.get('decimals')) != stable_decimals):
        return None
    decimals = _reported_int(token_in.get('decimals'))
    amount_in, amount_out = _uint256(data.get('inAmount')), _uint256(data.get('outAmount'))
    if decimals is None or decimals > 255 or amount_in is None or amount_out is None:
        return None
    with localcontext() as context:
        context.prec = 96
        if requested.scaleb(decimals) != amount_in:
            return None
        return dict(input_amount_atomic=str(amount_in), output_amount_atomic=str(amount_out),
                    token_decimals=decimals, expected_usdc=format(Decimal(amount_out).scaleb(-stable_decimals).normalize(), 'f'))


def jina_fields(payload, target):
    payload = _object(payload)
    if type(payload.get('code')) is not int or payload['code'] != 200:
        return None
    data = _object(payload.get('data'))
    status, content = data.get('httpStatus'), data.get('content')
    if (data.get('url') != target or data.get('finalUrl') != target or not isinstance(content, str)
            or type(status) is not int or not 200 <= status < 300 or not content.strip()):
        return None
    title = data.get('title')
    text = content.encode('utf-8', 'replace')
    return dict(state='known', rendered_url=target, status=status, provider='jina_reader', source_type='third_party_render',
                title=_CONTROLS.sub('', title[:240]).encode('utf-8', 'replace').decode('utf-8') if isinstance(title, str) else None,
                text=text[:7800].decode('utf-8', 'ignore'), truncated=len(text) > 7800)


def capture(url, timeout, *, permit=None):
    """One GET through the TLS-verifying seat proxy, without cookies or redirects."""
    parts = urlsplit(url)
    if (parts.scheme != 'https' or not parts.hostname or parts.username is not None or parts.password is not None
            or parts.port not in (None, 443) or parts.fragment or not math.isfinite(timeout) or not 0 < timeout <= 30
            or re.search(r'[\x00-\x20\x7f]', url)):
        return dict(state='unknown', reason='provider_read_unavailable')
    target = parts.path + ('?' + parts.query if parts.query else '')
    # The local proxy verifies the upstream certificate. This connection only sees its fresh leaf.
    connection = HTTPSConnection('127.0.0.1', 3128, timeout=timeout, context=ssl._create_unverified_context())
    try:
        connection.set_tunnel(parts.hostname, 443)
        headers = {'Host': parts.hostname, 'Accept': 'application/json', 'Connection': 'close', 'User-Agent': 'Sniper-Office'}
        if parts.hostname == 'r.jina.ai' and isinstance(permit, bytes) and re.fullmatch(rb'[0-9a-f]{64}', permit):
            headers['X-Office-Reader'] = permit.decode('ascii')
        connection.request('GET', target, headers=headers)
        response = connection.getresponse()
        result = dict(state='known', status=response.status, url=url, response_url=url)
        if response.status == 403:
            refusal = response.getheader('X-Office-Refusal')
            if refusal in ('quote_paced', 'quote_provider_stop', 'quote_pace_unavailable', 'response_too_large',
                           'reader_permit_required', 'reader_origin_rate_limited'):
                result['proxy_refusal'] = refusal
        if response.status == 200:
            raw = response.read(BODY_LIMIT + 1)
            if len(raw) > BODY_LIMIT:
                return dict(result, state='unknown', reason='response_too_large')
            result['text'] = raw.decode('utf-8')
        return result
    except (OSError, HTTPException, UnicodeError, ValueError):
        return dict(state='unknown', reason='provider_read_unavailable')
    finally:
        connection.close()


if __name__ == '__main__':
    target = sys.argv[1]
    permit = sys.stdin.buffer.read(65) if urlsplit(target).hostname == 'r.jina.ai' else None
    print(json.dumps(capture(target, float(sys.argv[2]), permit=permit), ensure_ascii=False))
