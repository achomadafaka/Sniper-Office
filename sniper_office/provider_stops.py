"""Host-only fallback for provider pauses and clock-corrected stop ages."""

import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import time

from .atomic_json import write_atomic

_LOCK_TIMEOUT_S = .25


def _path(database, account_alias):
    database = Path(database).resolve()
    account = hashlib.sha256(account_alias.encode()).hexdigest()
    return database.parent / f'.{database.name}.provider-stops' / f'{account}.json'


def _time(value):
    return type(value) in (int, float) and 0 <= value < 2**53 and math.isfinite(value)


def _directory(path):
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError('provider_stop_directory_permissions')
        return directory
    except BaseException:
        os.close(directory)
        raise


def _read(path, directory):
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return dict(fallback_at=None, bounds={})
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('provider_stop_permissions')
        raw = handle.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('provider_stop_too_large')
    doc = json.loads(raw)
    if (not isinstance(doc, dict) or doc.keys() != {'fallback_at', 'bounds'}
            or doc['fallback_at'] is not None and not _time(doc['fallback_at'])
            or not isinstance(doc['bounds'], dict) or not all(_time(at) for at in doc['bounds'].values())):
        raise ValueError('provider_stop_invalid')
    return doc


def _update(path, change):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    directory = _directory(path)
    try:
        lock = os.open(path.with_suffix('.lock').name, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=directory)
        try:
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError('provider_stop_lock_invalid')
            deadline = time.monotonic() + _LOCK_TIMEOUT_S
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('provider_stop_lock_timeout') from None
                    time.sleep(min(.01, remaining))
            doc = _read(path, directory)
            change(doc)
            # Keep replacement in the same checked directory even if its path changes.
            write_atomic(Path(f'/proc/self/fd/{directory}') / path.name, doc)
            os.fsync(directory)
            return doc
        finally:
            os.close(lock)
    finally:
        os.close(directory)


def record_fallback(database, account_alias, at):
    def store(doc):
        doc['fallback_at'] = max(doc['fallback_at'] or 0, at)

    _update(_path(database, account_alias), store)


def active(database, account_alias, rows, *, now, duration):
    path = _path(database, account_alias)
    try:
        directory = _directory(path)
    except FileNotFoundError:
        doc = dict(fallback_at=None, bounds={})
    else:
        try:
            doc = _read(path, directory)
        finally:
            os.close(directory)

    def effective_times(data):
        times = [data['bounds'].get(key, at) for key, at in rows]
        if data['fallback_at'] is not None:
            times.append(data['fallback_at'])
        return times

    if any(at > now for at in effective_times(doc)):
        def clamp(data):
            bounds = data['bounds']
            bounds.update({key: now for key, at in rows if bounds.get(key, at) > now})
            if data['fallback_at'] is not None and data['fallback_at'] > now:
                data['fallback_at'] = now

        doc = _update(path, clamp)
    return any(now < min(at, now) + duration for at in effective_times(doc))
