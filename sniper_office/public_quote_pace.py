"""One host-side pace and provider stop for the public Jupiter gateways."""

from contextlib import closing
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import logging
import math
import os
from pathlib import Path
import sqlite3
import stat
import time


HOSTS = frozenset({'api.jup.ag', 'lite-api.jup.ag'})
PACE_S = 2
STOP_S = 60
MAX_STOP_S = 86400
PENDING_S = 200  # A failed relay leaves its reservation in place through the network timeout and minimum stop.
LOG = logging.getLogger(__name__)


def applies(host):
    return host.lower().rstrip('.') in HOSTS


def retry_delay(headers, now):
    delay = None
    for header in headers:
        name, _, value = header.partition(b':')
        if name.strip().lower() != b'retry-after':
            continue
        try:
            value = value.strip().decode('ascii')
            if value.isdecimal():
                digits = value.lstrip('0') or '0'
                seconds = int(digits) if len(digits) <= len(str(MAX_STOP_S)) else MAX_STOP_S + 1
            else:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    continue
                seconds = date.timestamp() - now
            delay = seconds if delay is None else max(delay, seconds)
        except (ValueError, TypeError, OverflowError, OSError):
            continue
    if delay is None:
        return STOP_S
    bounded = min(MAX_STOP_S, max(STOP_S, delay))
    if bounded != delay:
        LOG.warning('quote_retry_after_clamped stop_s=%d', bounded)
    return bounded


class Gate:
    def __init__(self, path, *, clock=time.time, pace_s=PACE_S, bounded=False):
        self.path, self.clock = Path(path).absolute(), clock
        self.pace_s = pace_s
        self.bounded = bounded

    def _connect(self):
        fd = os.open(self.path, os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise OSError('quote_pace_store')
        finally:
            os.close(fd)
        conn = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=.2)
        if self.bounded:
            try:
                if conn.execute('PRAGMA max_page_count=16').fetchone()[0] != 16:
                    raise OSError('quote_pace_store')
            except (OSError, sqlite3.Error):
                conn.close()
                raise
        return conn

    def reserve(self):
        now = float(self.clock())
        if not math.isfinite(now) or now < 0:
            return 'quote_pace_unavailable'
        try:
            with closing(self._connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS gate(id INTEGER PRIMARY KEY, last_at REAL, '
                           'next_at REAL, pending_until REAL, stop_until REAL)')
                row = db.execute('SELECT next_at,pending_until,stop_until FROM gate WHERE id=1').fetchone()
                if row:
                    if not all(type(value) in (int, float) and math.isfinite(value) and value >= 0 for value in row):
                        return 'quote_pace_unavailable'
                    if now < row[2]:
                        return 'quote_provider_stop'
                    if now < max(row[:2]):
                        return 'quote_paced'
                db.execute('REPLACE INTO gate VALUES(1,?,?,?,0)', (now, now + self.pace_s, now + PENDING_S))
                return now
        except (OSError, sqlite3.Error, ValueError):
            return 'quote_pace_unavailable'

    def settle(self, slot, status, headers):
        current = self.clock()
        if not math.isfinite(current):
            return False
        now = max(slot, current)
        stop = now + retry_delay(headers, now) if status == 429 else 0
        try:
            with closing(self._connect()) as db, db:
                return db.execute('UPDATE gate SET next_at=?,pending_until=0,stop_until=? WHERE id=1 AND last_at=?',
                                  (now + self.pace_s, stop, slot)).rowcount == 1
        except (OSError, sqlite3.Error, ValueError):
            return False


    def release_unsent(self, slot):
        """Release only the matching pending reservation, with no provider pace consumed."""
        try:
            with closing(self._connect()) as db, db:
                return db.execute('UPDATE gate SET next_at=last_at,pending_until=0 '
                                  'WHERE id=1 AND last_at=? AND pending_until>0', (slot,)).rowcount == 1
        except (OSError, sqlite3.Error, ValueError):
            return False


@dataclass(frozen=True)
class ReadGate:
    store: Gate
    allow: Callable[[bytes], object]
    expected_code: int | None = None
    destination: Callable[[bytes], str | None] | None = None
