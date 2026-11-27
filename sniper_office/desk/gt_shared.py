"""One GeckoTerminal OHLCV cache and request pace shared by every Office process on this host.

GeckoTerminal's free limit is per IP, and omo's chart reader and the floor's position charts each used to fetch
and pace on their own, so most chart reads came back rate_limited. Here a small SQLite file (same user, local
disk) holds the last good body per URL and one "next request allowed" time per host. A fresh body is reused by
any process; a new request waits its turn across processes; a 429 pushes the shared turn back; and while a
read is refused the last good body is served for up to STALE_S. Read-only data only; no credentials pass through.
"""
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit

PATH = Path(os.environ.get('OFFICE_GT_CACHE_DB') or Path.home() / '.cache' / 'sniper-office' / 'gt_shared.db')
FRESH_S = 60
STALE_S = 900
MIN_INTERVAL_S = 3.0      # ~20 requests a minute across all Office chart readers, under the free limit with room for the scanner
BACKOFF_S = 30.0
MAX_BODY = 2_000_000


def _conn(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('CREATE TABLE IF NOT EXISTS bodies(url TEXT PRIMARY KEY, body TEXT NOT NULL, fetched_at REAL NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS pace(host TEXT PRIMARY KEY, next_ok REAL NOT NULL)')
    return conn


def get(url, fetch, *, now=None, path=None, fresh_s=FRESH_S, stale_s=STALE_S, interval_s=MIN_INTERVAL_S):
    """(doc or None, why or None), the same contract as desk.market.net().get."""
    doc, why, _, cached = read(url, fetch, now=now, path=path, fresh_s=fresh_s, stale_s=stale_s,
                               interval_s=interval_s, allow_unshared=True)
    return doc, None if cached else why


def read(url, fetch, *, now=None, path=None, fresh_s=FRESH_S, stale_s=STALE_S, interval_s=MIN_INTERVAL_S,
         allow_unshared=False):
    """Return (body, provider reason, fetched_at, cached), using the shared host allowance."""
    now = time.time() if now is None else now
    host = urlsplit(url).hostname or ''
    try:
        with closing(_conn(Path(path or PATH))) as conn:
            row = conn.execute('SELECT body, fetched_at FROM bodies WHERE url=?', (url,)).fetchone()
            if row and (type(row[1]) not in (int, float) or not math.isfinite(row[1])):
                raise ValueError('invalid cached observation time')
            cached = json.loads(row[0]) if row else None
            age = now - row[1] if row else None
            if cached is not None and 0 <= age < fresh_s:
                return cached, None, row[1], True
            conn.execute('BEGIN IMMEDIATE')
            nxt = conn.execute('SELECT next_ok FROM pace WHERE host=?', (host,)).fetchone()
            if nxt and (type(nxt[0]) not in (int, float) or not math.isfinite(nxt[0])):
                raise ValueError('invalid shared pacing deadline')
            if nxt and now < nxt[0]:
                conn.execute('COMMIT')
                if cached is not None and age < stale_s:
                    return cached, 'rate_limited', row[1], True
                return None, 'rate_limited', None, False
            conn.execute('INSERT INTO pace VALUES(?,?) ON CONFLICT(host) DO UPDATE SET next_ok=excluded.next_ok', (host, now + interval_s))
            conn.execute('COMMIT')
            doc, why = fetch(url)
            if isinstance(doc, dict):
                body = json.dumps(doc, separators=(',', ':'))
                if len(body) <= MAX_BODY:
                    conn.execute('INSERT INTO bodies VALUES(?,?,?) ON CONFLICT(url) DO UPDATE SET body=excluded.body,fetched_at=excluded.fetched_at',
                                 (url, body, now))
                    conn.execute('DELETE FROM bodies WHERE fetched_at < ?', (now - 6 * 3600,))
                return doc, why, now, False
            if why == 'rate_limited':
                conn.execute('UPDATE pace SET next_ok=? WHERE host=?', (now + BACKOFF_S, host))
            if cached is not None and age < stale_s:
                return cached, why, row[1], True
            return None, why, None, False
    except (OSError, sqlite3.Error, ValueError):
        if allow_unshared:   # preserve the chart reader's process-paced fallback
            doc, why = fetch(url)
            return doc, why, now, False
        return None, 'shared_cache_unavailable', None, False
