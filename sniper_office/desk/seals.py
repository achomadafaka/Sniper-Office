"""Local paper decision sealing adapted from omo precommit.server.ts and verify.server.ts.

MIT License

Copyright (c) 2026 omo

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

"""
from contextlib import closing
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
import secrets
import sqlite3

VERSION = 'omo-office-seal-v1'
MAX_PREIMAGE = 128 * 1024
SCHEMA = """
CREATE TABLE IF NOT EXISTS seals(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL UNIQUE,
    version TEXT NOT NULL, sha256 TEXT NOT NULL, nonce TEXT NOT NULL, preimage TEXT NOT NULL
)
"""
BOUND = ('request_id', 'kind', 'epoch_id', 'actor_id', 'ticket_id', 'network_id',
         'mint', 'pool', 'order_id', 'reason')
HASH = re.compile(r'[0-9a-f]{64}\Z')
NONCE = re.compile(r'[0-9a-f]{32}\Z')


def config_path(cfg, sibling):
    return Path(cfg.get('seal_db') or Path(sibling).with_name('seals.db'))


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)


def canonical(doc):
    return json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _digest(version, nonce, preimage):
    return hashlib.sha256(f'{version}|{nonce}|{preimage}'.encode('utf-8')).hexdigest()


def _normalize(request):
    at = request['at']
    if type(at) not in (int, float) or at < 0 or not math.isfinite(at):
        raise ValueError('invalid_decision_time')
    detail = request.get('detail_json') or '{}'
    detail = json.loads(detail) if isinstance(detail, str) else detail
    if not isinstance(detail, dict):
        raise ValueError('invalid_request_detail')
    row = {key: request.get(key) for key in BOUND}
    if not isinstance(row['request_id'], str) or not row['request_id'] or len(row['request_id']) > 256:
        raise ValueError('invalid_request_id')
    if row['kind'] != 'order':
        raise ValueError('seal_requires_order')
    row.update(at=float(at), detail={key: val for key, val in detail.items() if key != 'seal'})
    return row, detail.get('seal')


def persist(path, request, gate_results, inputs, *, verdict='queued', outcome_reason=None, connection=None):
    """Store the seal before publishing the request, optionally in the caller's transaction."""
    row, link = _normalize(request)
    if link is not None or verdict not in ('queued', 'refused') or verdict == 'refused' and not outcome_reason:
        raise ValueError('invalid_seal_decision')
    doc = dict(request=row, gate_results=gate_results, inputs=inputs, verdict=verdict, outcome_reason=outcome_reason)
    preimage = canonical(doc)
    if len(preimage.encode('utf-8')) > MAX_PREIMAGE:
        raise ValueError('seal_preimage_too_large')
    nonce = secrets.token_hex(16)
    digest = _digest(VERSION, nonce, preimage)
    if connection is not None:
        return _store(connection, row['request_id'], digest, nonce, preimage)
    with closing(sqlite3.connect(path, timeout=2)) as conn, conn:
        return _store(conn, row['request_id'], digest, nonce, preimage)


def _store(conn, request_id, digest, nonce, preimage):
    conn.execute(SCHEMA)
    conn.execute('INSERT OR IGNORE INTO seals(request_id,version,sha256,nonce,preimage) VALUES(?,?,?,?,?)',
                 (request_id, VERSION, digest, nonce, preimage))
    stored = conn.execute('SELECT version,sha256,nonce,preimage FROM seals WHERE request_id=?',
                          (request_id,)).fetchone()
    status, _ = inspect_record(request_id, *stored)
    if status['state'] != 'verified' or stored[3] != preimage:
        raise ValueError('seal_request_id_conflict')
    return dict(version=stored[0], sha256=stored[1])


def inspect_record(request_id, version, sha256, nonce, preimage):
    """Return local digest verification and a parsed preimage only when the digest is valid."""
    if (version != VERSION or not isinstance(sha256, str) or not HASH.fullmatch(sha256)
            or not isinstance(nonce, str) or not NONCE.fullmatch(nonce)
            or not isinstance(preimage, str) or len(preimage) > MAX_PREIMAGE):
        return dict(state='tampered', reason='seal_mismatch:envelope'), None
    try:
        if not hmac.compare_digest(_digest(version, nonce, preimage), sha256):
            return dict(state='tampered', reason='seal_mismatch:sha256'), None
        doc = json.loads(preimage)
        if canonical(doc) != preimage or doc['request']['request_id'] != request_id or doc['verdict'] not in ('queued', 'refused'):
            raise ValueError('seal_shape')
    except (KeyError, TypeError, ValueError, RecursionError):
        return dict(state='tampered', reason='seal_mismatch:preimage'), None
    return dict(state='verified', reason=None), doc


def verify_request(conn, request, required=True):
    try:
        normalized, link = _normalize(request)
    except (KeyError, TypeError, ValueError, RecursionError):
        return dict(state='tampered', reason='seal_mismatch:request')
    if link is not None and (not isinstance(link, dict) or set(link) != {'version', 'sha256'}):
        return dict(state='tampered', reason='seal_mismatch:link')
    try:
        found = conn.execute('SELECT version,sha256,nonce,preimage FROM seals WHERE request_id=?',
                             (normalized['request_id'],)).fetchone()
    except sqlite3.OperationalError as exc:
        if 'no such table' in str(exc):
            found = None
        else:
            return dict(state='unavailable', reason='seal_store_unavailable')
    except sqlite3.Error:
        return dict(state='unavailable', reason='seal_store_unavailable')
    if found is None:
        if not required and link is None:
            return dict(state='not_required', reason=None)
        return dict(state='missing', reason='seal_missing')
    if link is None:
        return dict(state='missing', reason='seal_missing')
    status, doc = inspect_record(normalized['request_id'], *found)
    if doc is None:
        return status
    if link != dict(version=found[0], sha256=found[1]):
        return dict(state='tampered', reason='seal_mismatch:link')
    if doc['verdict'] != 'queued':
        return dict(state='tampered', reason='seal_mismatch:verdict')
    if canonical(doc['request']) != canonical(normalized):
        return dict(state='tampered', reason='seal_mismatch:request')
    return status
