"""Bounded, host-private Investor audit capture. Never store a raw RPC envelope."""

from contextlib import closing, contextmanager
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
from threading import Lock
import time
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

from ..launcher_diagnostics import _SECRET, redact_text
from ..desk import invest_runs as R
from .invest_thesis import DIMENSIONS, MODULES

LOG = logging.getLogger(__name__)
RUN_BYTES = 8 * 1024 * 1024
END_RESERVE = 1024 * 1024
RECORD_BYTES = 256 * 1024
TOTAL_BYTES = 500 * 1024 * 1024
RETENTION_S = 30 * 86400
_SECRET_KEY = re.compile(r'auth|cookie|header|(?:^|[_-])env(?:$|[_-])|environment|secret|password|privy|^lease$|'
                         r'(?:api|access|private)[_-]?key(?:_id)?$|^(?:' + _SECRET + r')$', re.I)
_QUERY_SECRET = re.compile(r'token|key|auth|sig|secret|session|code|pass|sid|jwt|cred', re.I)
_ENV = re.compile(r'''\b[A-Z][A-Z0-9_]*[ \t]*=[ \t]*(?:"[^"\n]*"|'[^'\n]*'|[^\s;&]+)''')
_ENV_LINE = re.compile(r'''(?m)^[ \t]*(?:export[ \t]+)?[a-zA-Z_][a-zA-Z0-9_]*[ \t]*=[ \t]*(?:"[^"\n]*"|'[^'\n]*'|[^\s;&]+)''')
_AUTH_ASSIGNMENT = re.compile(r'''(?i)\b(?:auth|session|sig|secret|password|privy)[a-z0-9_-]*\s*[:=]\s*[^\s,;"']+''')
_INLINE_URL = re.compile(r'''https?://[^\s<>"']+''', re.I)
_OPAQUE = re.compile(r'[A-Za-z0-9_+/-]{32,}')
_LONG_ASSIGNMENT = re.compile(r'''(?<![A-Za-z0-9_+/-])[A-Za-z0-9_+/-]{128,}[ \t]*[:=][ \t]*(?:"[^"\n]*"|'[^'\n]*'|[^\s;&]+)''')
_FIELD = re.compile(r'[A-Za-z0-9_.:-]{1,80}', re.ASCII)
_PUBLIC_CHAIN_QUERY = {'token', 'address', 'mint', 'pool', 'tx'}
_PUBLIC_TRANSACTION_QUERY = {'tx', 'hash'}
_ADDRESS_FIELDS = {'mint', 'pool', 'address', 'contract', 'token_address', 'wallet'}
_RECEIPT_ID = re.compile(r'[0-9a-f]{32}')
_SOURCE_DIGEST = re.compile(r'[0-9a-f]{64}')
_CITATION = ('revision', 'claims', None, 'citations', None)
_STRUCTURED_ARGS = ('chain_', 'market_', 'signal_', 'invest_thesis_', 'invest_queue_', 'invest_candidate_')
_FOMO_REASONS = {'rate_limited', 'bad_arguments', 'clock_unavailable', 'fomo_config_unknown',
                 'fomo_redaction_required', 'investor_role_or_book_required', 'investor_roster_unavailable',
                 'provider_unavailable', 'provider_limit', 'fomo_unavailable', 'output_truncated',
                 'fomo_read_unavailable', 'fomo_read_interrupted', 'session_unavailable', 'rate_budget_unavailable'}
_STATES = {'known', 'unknown', 'partial', 'refused', 'valid', 'appended', 'completed', 'recorded', 'duplicate', 'queued',
           'renewed', 'timeout', 'failed', 'ok', 'unavailable', 'success', 'status_error', 'transport_error',
           'no_text', 'http_error', 'blocked', 'invalid', 'network_error'}
_REASONS = (R._PLAIN_REASONS | _FOMO_REASONS | R._TUNNEL_CODES | {
    'candidate_invalid', 'invest_candidates_cap', 'revision_attempts_exhausted', 'revision_append_limit',
    'stale_seq', 'contradicting_search_required', 'valuation.cases', 'reason', 'open_questions_required',
    'product_test_identity_site_required', 'product_page_required', 'product_final_page_required', 'pump_mint_invalid',
    'x_reader_unavailable', 'pump_reader_unavailable', 'search_paced', 'search_stopped', 'budget_exhausted',
    'search_fetch_unknown', 'search_response_too_large', 'all_engines_failed', 'search_inflight',
    'search_config_unknown', 'search_clock_unknown', 'search_store_unknown', 'search_response_unknown',
    'research_response_unavailable', 'readiness_mismatch', 'identity_unverified', 'identity_anchor_stale',
    'readiness_claim_expired', 'no_value_capture', 'trader_not_listed', 'pair_not_found', 'paced',
    'top_20_only', 'ticket_unknown', 'desk_stale', 'brain_refused', 'unclassified_error',
} | {f'valuation.cases.{case}' for case in ('bear', 'base', 'bull')}
   | {f'module_invalid:{module}' for module in MODULES}
   | {f'research_receipt_other_subject:{group}.{name}.receipts'
      for group, names in (('modules', MODULES), ('assessment', DIMENSIONS)) for name in names})


def _omitted(reason):
    return {'omitted': reason}


def _fomo(tool):
    return tool.startswith(('invest_fomo_', 'fomo_'))


def _redact(value):
    value = R._JWT_TEXT.sub('[REDACTED]', value)
    value = _LONG_ASSIGNMENT.sub('[REDACTED]', value)
    def mask(match):
        if value[match.end():].lstrip().startswith((':', '=')):
            return match[0]  # Keep a possible credential key for the shared redactor.
        return '[REDACTED]'

    return redact_text(_OPAQUE.sub(mask, value))


def _redact_path(path):
    parts = path.split('/')
    clean, pending = [], []
    for index, raw_segment in enumerate(parts):
        segment = unquote(raw_segment)
        transaction = index > 0 and parts[index - 1] == 'tx' and R._EVM_TX_HASH.fullmatch(segment)
        if transaction or R.is_public_address(segment):
            if pending:
                clean.append(_redact('/'.join(pending)))
                pending.clear()
            clean.append(segment)
        else:
            pending.append(segment)
    if pending:
        clean.append(_redact('/'.join(pending)))
    out = '/'.join(clean)
    return '/' + out if path.startswith('/') and not out.startswith('/') else out


def _url(value):
    if not isinstance(value, str) or len(value) > 4096 or not value.isprintable():
        return _omitted('invalid_url')
    try:
        parts = urlsplit(value)
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            return _omitted('invalid_url')
        host = parts.hostname
        if not re.fullmatch(r'[a-z0-9.:-]{1,253}', host):
            return _omitted('invalid_url')
        if ':' in host:
            host = '[' + host + ']'
        if parts.port:
            host += f':{parts.port}'
        decoded_path = unquote(parts.path)
        clean_path = _redact_path(parts.path)
        path = quote(clean_path, safe='/:@[]-._~')
        query = []
        for key, item in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=32):
            if not _FIELD.fullmatch(key) or redact_text(key) != key:
                query.append(_omitted('unsafe_query_key'))
            elif ((key in _PUBLIC_CHAIN_QUERY and R.is_public_address(item))
                  or (key in _PUBLIC_TRANSACTION_QUERY and R._EVM_TX_HASH.fullmatch(item))):
                query.append(dict(key=key, value=item))
            else:
                query.append(dict(key=key, value=_omitted('secret_query_value') if _QUERY_SECRET.search(key)
                                  else _text(item, 256, inline_urls=False)))
        doc = dict(base=parts.scheme + '://' + redact_text(host) + path, query=query)
        if parts.username is not None or parts.fragment:
            doc['omitted'] = 'userinfo_or_fragment'
        if clean_path != decoded_path:
            doc['path_redacted'] = _omitted('credential_pattern')
        return doc
    except (ValueError, UnicodeError):
        return _omitted('invalid_url')


def _inline_url(match):
    doc = _url(match[0])
    if 'base' not in doc:
        return '[url omitted]'
    query = urlencode([(pair['key'], pair['value'] if isinstance(pair['value'], str) else '[omitted]')
                       for pair in doc['query'] if 'key' in pair])
    return doc['base'] + ('?' + query if query else '')


def _text(value, limit=4096, *, inline_urls=True):
    if not isinstance(value, str):
        return _omitted('not_text')
    if len(value) > 65536:
        return _omitted('field_limit')
    raw = value.encode('utf-8', 'replace')
    limited = len(raw) > limit
    if limited:
        head = raw[:limit].decode('utf-8', 'ignore')
        # Drop the final partial word so a split credential never becomes a short visible fragment.
        boundary = max(head.rfind(' '), head.rfind('\n'), head.rfind('\t'))
        value = head[:max(0, boundary)]
    if re.search(r'(?i)\bfomo\.env\b', value):
        return _omitted('host_session_reference')
    original = value
    value = ''.join(char for char in value if char.isprintable() or char in '\n\t')
    if inline_urls:
        value = _INLINE_URL.sub(_inline_url, value)
    value = _ENV.sub('[REDACTED]', _ENV_LINE.sub('[REDACTED]', value))
    value = _AUTH_ASSIGNMENT.sub('[REDACTED]', _redact(value))
    raw = value.encode('utf-8', 'replace')
    if limited or len(raw) > limit:
        return dict(head=raw[:limit].decode('utf-8', 'ignore'), omitted='field_limit')
    return dict(text=value, omitted='credential_or_control_text') if value != original else value


@contextmanager
def _receipt_lookup(path, tool, actor, at):
    if path is None or tool not in R._THESIS_TOOLS:
        yield None
        return
    try:
        conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=.1)
    except (OSError, sqlite3.Error, ValueError):
        yield None
        return
    with closing(conn):
        seen = {}
        unavailable = False

        def lookup(receipt):
            nonlocal unavailable
            if not isinstance(receipt, str) or not _RECEIPT_ID.fullmatch(receipt):
                return None
            if not unavailable and receipt not in seen and len(seen) < 512:
                try:
                    seen[receipt] = conn.execute('SELECT sha256 FROM invest_receipts WHERE id=? AND actor_id=? '
                                                 'AND retrieved_at<=?', (receipt, actor, at)).fetchone()
                except sqlite3.Error:
                    unavailable = True
            return seen.get(receipt)

        yield lookup


def _receipt_ref(value, lookup):
    return value if lookup is not None and lookup(value) is not None else _omitted('unverified_receipt_id')


def _value(value, key='', *, depth=0, path=(), receipt_lookup=None):
    if depth > 20:
        return _omitted('depth_limit')
    if key in _ADDRESS_FIELDS:
        return value if value is None or R.is_public_address(value) else _omitted('invalid_public_address')
    if isinstance(value, dict):
        out = {}
        omitted = 0
        for name, item in list(value.items())[:256]:
            if not isinstance(name, str) or not _FIELD.fullmatch(name) or redact_text(name) != name or _SECRET_KEY.search(name):
                omitted += 1
                continue
            if path == _CITATION and name == 'receipt':
                out[name] = _receipt_ref(item, receipt_lookup)
            elif path == _CITATION and name == 'source_sha256':
                row = receipt_lookup(value.get('receipt')) if receipt_lookup is not None else None
                out[name] = (item if row is not None and isinstance(item, str) and _SOURCE_DIGEST.fullmatch(item)
                             and item == row[0] else _omitted('unverified_source_digest'))
            else:
                out[name] = _value(item, name, depth=depth+1, path=(*path, name), receipt_lookup=receipt_lookup)
        if omitted or len(value) > 256:
            out['__omitted_fields'] = dict(omitted='secret_key_or_field_limit', count=omitted + max(0, len(value)-256))
        return out
    if isinstance(value, list):
        receipt_list = (path == ('revision', 'identity', 'receipts') or
                        len(path) == 4 and path[:2] == ('revision', 'modules') and path[2] in MODULES and key == 'receipts')
        items = [(_receipt_ref(item, receipt_lookup) if receipt_list else
                  _value(item, key, depth=depth+1, path=(*path, None), receipt_lookup=receipt_lookup))
                 for item in value[:256]]
        return items + ([_omitted('item_limit')] if len(value) > 256 else [])
    if isinstance(value, str):
        if key in ('url', 'final_url', 'source_url', 'original_url'):
            return _url(value)
        return _text(value, 1024 if key in ('query', 'command') else 4096)
    if value is None or type(value) in (bool, int, float):
        return value
    return _omitted('unsupported_value')


def _args(tool, args, *, receipt_lookup=None):
    if _fomo(tool):
        return _omitted('host_fomo_session')
    if not isinstance(args, dict):
        return _omitted('invalid_arguments')
    if tool in R._THESIS_TOOLS:
        return _value(args, receipt_lookup=receipt_lookup)
    if tool.startswith(_STRUCTURED_ARGS) or tool in ('invest_product_test', 'invest_sell_quote'):
        return _value(args)
    allowed = {'browse': {'url', 'offset'}, 'web_search': {'query'}, 'shell': {'command', 'timeout_s'},
               'invest_token_security': {'network'}}.get(tool, set())
    projected = {key: item if key in allowed else _omitted('tool_field_policy') for key, item in args.items()}
    return _value(projected)


def _outcome(tool, out, *, receipt_lookup=None):
    try:
        text, is_error = out['content'][0]['text'], out['isError'] is True
    except (TypeError, KeyError, IndexError):
        return dict(outcome='unknown', reason='invalid_response'), {}
    outcome, reason, doc = R.result_summary(tool, text, is_error)
    status = doc.get('status', doc.get('http_status'))
    http_reason = f'http_{status}' if type(status) is int and 400 <= status <= 599 else None
    derived_http = (tool in R._HTTP_TOOLS and http_reason is not None
                    and reason in {http_reason, *(host + ':' + http_reason for host in R._PUBLIC_HOSTS)})
    typed = reason in _REASONS or R.allowed_tool_reason(tool, reason)
    summary = dict(outcome=outcome, reason=reason if typed or derived_http else
                   'unclassified_error' if outcome != 'ok' else None)
    if _fomo(tool):
        summary['reason'] = reason if reason in _FOMO_REASONS or reason is None else 'fomo_result_omitted'
        summary['omitted'] = 'host_fomo_session'
        return summary, {}
    for key in ('state', 'status', 'http_status', 'http_class', 'count', 'n', 'id', 'seq', 'next_offset', 'retry_after_s'):
        value = doc.get(key)
        if type(value) is int or isinstance(value, str) and value in _STATES:
            summary[key] = value
    if tool == 'invest_candidate_add' and doc.get('field') in ('network', 'mint', 'pool', 'why', 'scope'):
        summary['field'] = doc['field']
    if tool == 'invest_sell_quote' and reason == 'sell_quote_decimals_conflict':
        for key in ('observed_decimals', 'cached_decimals'):
            value = doc.get(key)
            if type(value) is int and 0 <= value <= 255:
                summary[key] = value
    if tool == 'invest_sell_quote' and reason == 'sell_quote_reference_unavailable':
        reference = doc.get('reference_reason')
        if isinstance(reference, str) and (reference in (
                'pair_not_found', 'rate_limited', 'unreachable', 'reference_unavailable', 'reference_mint_mismatch',
                'reference_price_invalid', 'reference_clock_unavailable', 'reference_stale')
                or re.fullmatch(r'http_[1-5][0-9]{2}', reference)):
            summary['reference_reason'] = reference
    if tool in R._HOLDER_TOOLS:
        measured = doc.get('measured')
        details = measured if isinstance(measured, dict) else doc
        if details.get('fallback_from') in ('provider_auth_refused', 'provider_unavailable'):
            summary['fallback_from'] = details['fallback_from']
        until = details.get('primary_auth_pause_until')
        if type(until) in (int, float) and math.isfinite(until) and until > 0:
            summary['primary_auth_pause_until'] = until
    for key in ('items', 'rows', 'results'):
        if isinstance(doc.get(key), list):
            summary[key + '_count'] = len(doc[key])
    if tool in ('browse', 'invest_product_test'):
        for key in ('title', 'url', 'final_url', 'original_url'):
            if key in doc:
                summary[key] = _value(doc[key], key)
    if tool == 'shell' and isinstance(text, str) and text not in R._PLAIN_REASONS:
        summary['stdout'] = _text(text, 512) if len(text.encode('utf-8', 'replace')) < 65536 else _omitted('cut_output')
    if tool == 'invest_thesis_write' and isinstance(doc.get('doc'), dict):
        summary['doc'] = _value(doc['doc'], path=('revision',), receipt_lookup=receipt_lookup)
    if tool == 'invest_queue_claimed':
        summary['items'] = _claim_rows(doc.get('items', ()), from_host=False)
    for subject in (doc, doc.get('scope'), doc.get('signal')):
        if (scope := R.scope(subject)) is not None:
            summary['scope'] = dict(network=scope[0], mint=scope[1])
            break
    summary['omitted'] = 'non_audit_result_fields'
    return summary, doc


def _claim_rows(rows, *, from_host=True):
    clean = []
    for row in rows if isinstance(rows, (list, tuple)) else ():
        if (scope := R.scope(row)) is None:
            continue
        item_id = row.get('item_id' if from_host else 'id')
        if type(item_id) is not int:
            continue
        clean.append(dict(item_id=item_id, network=scope[0], mint=scope[1],
                          lease_epoch=row.get('lease_epoch') if type(row.get('lease_epoch')) is int else None))
    return clean


def audit_root(office_path):
    return Path(office_path).resolve().with_name('invest_runs')


def _private_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600)


def _checked_directory(root):
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(directory)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(directory)
        raise OSError('unsafe audit directory')
    return directory


def _remove_inactive(directory, name, expected):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if _private_file(info) and (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
            os.unlink(name, dir_fd=directory)
            return info.st_size
    finally:
        os.close(fd)
    return 0


def _prune(directory):
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    try:
        cutoff = time.time() - RETENTION_S
        entries = []
        for name in os.listdir(directory):
            if not name.endswith('.jsonl') or not R._WAKE.fullmatch(name[:-6]):
                continue
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if _private_file(info):
                entries.append((info.st_mtime, name, info))
        total = sum(info.st_size for _, _, info in entries)
        for mtime, name, info in sorted(entries):
            if mtime >= cutoff and total <= TOTAL_BYTES:
                break
            try:
                total -= _remove_inactive(directory, name, info)
            except (FileNotFoundError, BlockingIOError):
                continue
    finally:
        fcntl.flock(directory, fcntl.LOCK_UN)


def _prune_root(root):
    try:
        directory = _checked_directory(root)
        try:
            _prune(directory)
        finally:
            os.close(directory)
    except OSError:
        LOG.warning('invest_run_audit_retention_unavailable')


def start(office_path, *, actor, wake_id, at, trigger, leases=(), journal_path=None, seat_paths=()):
    if not isinstance(wake_id, str) or not R._WAKE.fullmatch(wake_id):
        return None
    try:
        root = audit_root(office_path)
        if any(root.is_relative_to(Path(path).resolve()) for path in seat_paths if path is not None):
            raise OSError('audit directory is in a seat mount')
        root.mkdir(mode=0o700, exist_ok=True)
        directory = _checked_directory(root)
        try:
            fd = os.open(wake_id + '.jsonl', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                raise
        finally:
            os.close(directory)
    except (OSError, TypeError, ValueError):
        LOG.warning('invest_run_audit_unavailable')
        return None
    _prune_root(root)
    runs = Run(os.fdopen(fd, 'wb', buffering=0), actor, journal_path, at, _claim_rows(leases), root)
    runs._emit(dict(kind='start', version=1, actor=actor, run_id=wake_id, at=at,
                    trigger=R.trigger_type(trigger), claimed=runs.claimed))
    return runs


def read_runs(office_path, *, actor, since, run_id=None, until=None):
    """Read only private regular artifacts, with bounded sizes and no symlink traversal."""
    root = audit_root(office_path)
    try:
        directory = _checked_directory(root)
    except OSError:
        return
    try:
        for name in os.listdir(directory) if run_id is None else [run_id + '.jsonl']:
            if not name.endswith('.jsonl') or not R._WAKE.fullmatch(name[:-6]):
                continue
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, 'rb') as stream:
                    info = os.fstat(stream.fileno())
                    if not _private_file(info) or info.st_size > RUN_BYTES:
                        continue
                    first = json.loads(stream.readline(RECORD_BYTES+1))
                    if (not isinstance(first, dict) or first.get('version') != 1 or first.get('kind') != 'start'
                            or first.get('actor') != actor or first.get('run_id') != name[:-6]
                            or type(first.get('at')) not in (int, float) or first['at'] < since
                            or until is not None and first['at'] >= until):
                        continue
                    records = []
                    damaged = 0
                    for raw in stream.read(RUN_BYTES+1).splitlines(keepends=True):
                        if not raw.endswith(b'\n'):
                            damaged += 1
                            break
                        try:
                            record = json.loads(raw)
                        except (ValueError, RecursionError):
                            damaged += 1
                            continue
                        if isinstance(record, dict):
                            records.append(record)
                        else:
                            damaged += 1
                    if damaged:
                        records.append(dict(kind='damaged', count=damaged))
                    yield root / name, first, records
            except (OSError, ValueError, RecursionError):
                continue
    finally:
        os.close(directory)


class Run:
    def __init__(self, stream, actor, journal_path, at, claimed, root):
        self.stream, self.actor, self.journal_path, self.at = stream, actor, journal_path, at
        self.root = root
        self.claimed = claimed
        self.touched = {(row['network'], row['mint']) for row in claimed}
        self.done = set()
        self.written = self.omitted = self.calls = self.results = 0
        self.lock = Lock()

    def close(self):
        with self.lock:
            try:
                self.stream.close()
            except OSError:
                LOG.warning('invest_run_audit_close_unavailable')

    def _emit(self, row, *, terminal=False):
        if self.stream.closed:
            return False
        try:
            raw = (json.dumps(row, allow_nan=False, separators=(',', ':')) + '\n').encode()
            max_bytes = min(RUN_BYTES - self.written - (0 if terminal else END_RESERVE),
                            END_RESERVE if terminal else RECORD_BYTES)
            if len(raw) > max_bytes:
                self.omitted += 1
                return False
        except (TypeError, ValueError, RecursionError):
            self.omitted += 1
            return False
        try:
            written = self.stream.write(raw)
            self.written += written
            if written == len(raw):
                return True
        except OSError:
            pass
        self.omitted += 1
        # A partial JSON line must remain terminal even if disk space returns later.
        try:
            self.stream.close()
        except OSError:
            pass
        return False

    def call(self, tool, args, at):
        with self.lock:
            if self.stream.closed:
                return None
            self.calls += 1
            if (scope := R.scope(args)) is not None:
                self.touched.add(scope)
            try:
                with _receipt_lookup(self.journal_path, tool, self.actor, at) as lookup:
                    arguments = _args(tool, args, receipt_lookup=lookup)
            except (ValueError, TypeError, RecursionError):
                self.omitted += 1
                arguments = _omitted('argument_redaction_unavailable')
            self._emit(dict(kind='call', id=self.calls, tool=tool, at=at, args=arguments))
            return self.calls

    def result(self, call, tool, out, at):
        if call is None:
            return
        with self.lock:
            if self.stream.closed:
                return
            self.results += 1
            try:
                with _receipt_lookup(self.journal_path, tool, self.actor, at) as lookup:
                    summary, doc = (_outcome(tool, out) if lookup is None else
                                    _outcome(tool, out, receipt_lookup=lookup))
            except (ValueError, TypeError, RecursionError):
                self.omitted += 1
                summary, doc = dict(outcome='unknown', reason='result_redaction_unavailable'), {}
            if (key := R.scope(summary.get('scope'))) is not None:
                self.touched.add(key)
            if tool == 'invest_queue_done' and doc.get('state') == 'completed' and type(doc.get('id')) is int:
                self.done.add(doc['id'])
            self._emit(dict(kind='result', id=call, tool=tool, at=at, result=summary))

    def finish(self, at, *, outcome, reason=None):
        with self.lock:
            if self.stream.closed:
                return
            doc = dict(kind='end', at=at, outcome=R.code(outcome, 'unknown'), reason=R.code(reason),
                       done=sorted(self.done), calls=self.calls, unresolved_calls=self.calls-self.results,
                       omitted_records=self.omitted)
            if self.journal_path is not None:
                try:
                    with closing(R.readonly(self.journal_path)) as journal:
                        doc['theses'], doc['coins'] = R.journal_summary(journal, self.actor, self.at, at, self.touched)
                except (OSError, sqlite3.Error, ValueError):
                    doc['journal'] = _omitted('journal_unavailable')
            try:
                if not self._emit(doc, terminal=True):
                    self._emit(dict(kind='end', at=at, outcome=R.code(outcome, 'unknown'), calls=self.calls,
                                    unresolved_calls=self.calls-self.results, omitted_records=self.omitted,
                                    journal=_omitted('terminal_size_limit')), terminal=True)
            finally:
                try:
                    self.stream.close()
                except OSError:
                    LOG.warning('invest_run_audit_close_unavailable')
        _prune_root(self.root)
