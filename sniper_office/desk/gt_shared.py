"""GeckoTerminal's IP-wide request pace, response cache, and priority admission."""
from contextlib import closing, suppress
import fcntl
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit

PATH = Path(os.environ.get('OFFICE_GT_CACHE_DB') or Path.home() / '.local/share/sniper-office/gt_shared.db')
HOST = 'api.geckoterminal.com'
FRESH_S = 60
STALE_S = 900
MIN_INTERVAL_S = 3.0
BACKOFF_S = 30.0
MAX_BODY = 2_000_000
ORDER_INFO, REQUIRED_TAPE, OMO_CHART, FLOOR_CHART, DISCOVERY, OPTIONAL = range(6)
DISCOVERY_WAIT_S = 5.
_CANCELLED = (None, 'shared_wait_cancelled', None, False)
_FAILED = (None, 'shared_cache_unavailable', None, False)


def _conn(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=.5, isolation_level=None)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.executescript('''CREATE TABLE IF NOT EXISTS bodies(url TEXT PRIMARY KEY, body TEXT NOT NULL, fetched_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS pace(host TEXT PRIMARY KEY, next_ok REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS waiters(id INTEGER PRIMARY KEY AUTOINCREMENT, priority INTEGER NOT NULL, expires_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS minute_counts(minute INTEGER PRIMARY KEY, sent INTEGER NOT NULL,
                                                    http_429 INTEGER NOT NULL, local_denials INTEGER NOT NULL);''')
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def request_counts(*, path=None, since=0):
    """UTC epoch-minute buckets for actual outbound requests, responses, and admission denials."""
    uri = Path(path or PATH).resolve().as_uri() + '?mode=ro'
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=.5)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute('SELECT * FROM minute_counts WHERE minute>=? ORDER BY minute', (since,))]
    except (OSError, sqlite3.Error):
        return []


def _count(conn, now, *, sent=0, http_429=0, local_denials=0):
    minute = int(now // 60) * 60
    conn.execute('''INSERT INTO minute_counts VALUES(?,?,?,?) ON CONFLICT(minute) DO UPDATE SET
                  sent=sent+excluded.sent,http_429=http_429+excluded.http_429,local_denials=local_denials+excluded.local_denials''',
                 (minute, sent, http_429, local_denials))
    conn.execute('DELETE FROM minute_counts WHERE minute<?', (minute - 7 * 86400,))


def _saved(conn, url, now, max_age, reason=None):
    row = conn.execute('SELECT body, fetched_at FROM bodies WHERE url=?', (url,)).fetchone()
    if row and (type(row[1]) not in (int, float) or not math.isfinite(row[1])):
        raise ValueError('invalid cached observation time')
    if row and 0 <= now - row[1] < max_age:
        return json.loads(row[0]), reason, row[1], True
    return None


def _take(inflight):
    try:
        fcntl.flock(inflight, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def get(url, fetch, **options):
    """(body, unavailable reason), compatible with the other desk transports."""
    doc, why, _, cached = read(url, fetch, **options)
    return doc, None if cached else why


def read(url, fetch, *, now=None, path=None, fresh_s=FRESH_S, stale_s=STALE_S, interval_s=MIN_INTERVAL_S,
         priority=DISCOVERY, wait_s=0., sleep=time.sleep, clock=None, stop=None):
    """(body, reason, fetched_at, cached). Highest-priority live waiter claims the next turn."""
    if stop is not None and stop.is_set():
        return _CANCELLED
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.netloc != HOST or parts.fragment:
        return None, 'host_not_allowed', None, False
    if parts.query == 'page=1' and parts.path.endswith(('/new_pools', '/trending_pools')):
        url = parts._replace(query='').geturl()
    if now is None:
        clock = clock or time.time
        now = clock()
    deadline = now + wait_s
    path = Path(path or PATH).resolve()
    ticket = None
    waited = False
    try:
        with closing(_conn(path)) as conn, path.with_suffix('.active').open('a') as inflight:
            try:
                if cached := _saved(conn, url, now, fresh_s):
                    return cached
                while True:
                    conn.execute('BEGIN IMMEDIATE')
                    now = clock() if clock is not None else now
                    if stop is not None and stop.is_set():
                        return _CANCELLED
                    if cached := _saved(conn, url, now, fresh_s):
                        return cached
                    conn.execute('DELETE FROM waiters WHERE expires_at<?', (now,))
                    nxt = conn.execute('SELECT next_ok FROM pace WHERE host=?', (HOST,)).fetchone()
                    if nxt and (type(nxt[0]) not in (int, float) or not math.isfinite(nxt[0])):
                        return _FAILED
                    turn = max(now, nxt[0]) if nxt else now
                    if ticket is None and now <= deadline:
                        ticket = conn.execute('INSERT INTO waiters(priority,expires_at) VALUES(?,?)', (priority, deadline)).lastrowid
                    first = conn.execute('SELECT id,priority FROM waiters ORDER BY priority,id LIMIT 1').fetchone()
                    # A zero-wait reader may take an immediately free slot without joining the queue.
                    first_in_line = first is None or first[0] == ticket or ticket is None and priority < first[1]
                    if turn == now and first_in_line and (not waited or now <= deadline) and _take(inflight):
                        sent_at = clock() if clock is not None else now
                        conn.execute('INSERT INTO pace VALUES(?,?) ON CONFLICT(host) DO UPDATE SET next_ok=excluded.next_ok',
                                     (HOST, sent_at + interval_s))
                        conn.execute('DELETE FROM waiters WHERE id=?', (ticket,))
                        ticket = None
                        _count(conn, sent_at, sent=1)
                        conn.execute('COMMIT')
                        break
                    if turn > deadline or now >= deadline:
                        _count(conn, now, local_denials=1)
                        conn.execute('COMMIT')
                        return _saved(conn, url, now, stale_s, 'rate_limited') or (None, 'rate_limited', None, False)
                    conn.execute('COMMIT')
                    pause = min(deadline - now, turn - now if turn > now else .05)
                    if stop is None:
                        sleep(pause)
                    elif stop.wait(pause):
                        return _CANCELLED
                    woke_at = clock() if clock is not None else now + pause
                    if woke_at <= now:
                        _count(conn, now, local_denials=1)
                        return None, 'rate_limited', None, False
                    now, waited = woke_at, True
                if stop is not None and stop.is_set():
                    _count(conn, sent_at, sent=-1)
                    return _CANCELLED
                doc, why = fetch(url)
                now = clock() if clock is not None else now
                if why == 'rate_limited':
                    conn.execute('BEGIN IMMEDIATE')
                    conn.execute('UPDATE pace SET next_ok=MAX(next_ok,?) WHERE host=?', (now + BACKOFF_S, HOST))
                    _count(conn, sent_at, http_429=1)
                    conn.execute('COMMIT')
                if isinstance(doc, dict):
                    body = json.dumps(doc, separators=(',', ':'), allow_nan=False)
                    if len(body.encode()) <= MAX_BODY:
                        conn.execute('INSERT INTO bodies VALUES(?,?,?) ON CONFLICT(url) DO UPDATE SET body=excluded.body,fetched_at=excluded.fetched_at',
                                     (url, body, now))
                        conn.execute('DELETE FROM bodies WHERE fetched_at < ?', (now - 6 * 3600,))
                    return doc, why, now, False
                return _saved(conn, url, now, stale_s, why) or (None, why, None, False)
            finally:
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
                if ticket is not None:
                    with suppress(sqlite3.Error):
                        conn.execute('DELETE FROM waiters WHERE id=?', (ticket,))
    except (OSError, sqlite3.Error, ValueError):
        return _CANCELLED if stop is not None and stop.is_set() else _FAILED
