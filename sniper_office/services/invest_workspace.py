"""Capture a bounded, plain-text workspace view inside the seat sandbox."""

from contextlib import contextmanager
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys


FILE_BYTES = 64 * 1024
TOTAL_BYTES = 512 * 1024
WIRE_BYTES = 2 * 1024 * 1024
MAX_FILES = 100
MAX_ENTRIES = 1000
FILENAME = 'snapshot.json'
TEXT_TYPES = {'.md', '.txt', '.adoc'}
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
PRIVATE_NAME = re.compile(r'(^|[._ -])(?:env|secrets?|credentials?|auth|tokens?|cookies?|private[-_ ]?key|passwords?)(?=$|[._ -])', re.I)
PRIVATE_TEXT = re.compile(
    r'''(?im)\b(?:api[_ -]?key|password|client[_ -]?secret|private[_ -]?key|authorization|cookie|'''
    r'''(?:access[_ -]?|refresh[_ -]?)?token|session[_ -]?id)["']?[ \t]{0,8}[:=][^\r\n]*'''
    r'''|\b(?:sk|ghp|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{16,}\b'''
    r'''|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b'''
    r'''|\b(?:0x)?[0-9a-f]{64}\b''')


def _visible_name(name):
    return bool(name and len(name) <= 160 and not name.startswith('.') and '/' not in name and '\\' not in name
                and not any(ord(ch) < 32 or 127 <= ord(ch) <= 159 or 0xd800 <= ord(ch) <= 0xdfff for ch in name)
                and not PRIVATE_NAME.search(name) and not PRIVATE_TEXT.search(name))


def parts(path):
    if not isinstance(path, str) or len(path) > 700:
        raise ValueError('invalid workspace path')
    names = path.split('/') if path else []
    if len(names) > 8 or not all(map(_visible_name, names)):
        raise ValueError('invalid workspace path')
    return names


def _clean(raw):
    if len(raw) > FILE_BYTES or any(ch < 32 and ch not in (9, 10, 13) for ch in raw) or b'PRIVATE KEY-----' in raw.upper():
        raise ValueError('workspace file refused')
    return PRIVATE_TEXT.sub('[redacted]', raw.decode('utf-8'))


@contextmanager
def _directory(root):
    folder = os.open(root, DIR_FLAGS)
    try:
        yield folder
    finally:
        os.close(folder)


def _file(folder, name):
    with os.fdopen(os.open(name, READ_FLAGS, dir_fd=folder), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('workspace file refused')
        raw = stream.read(FILE_BYTES + 1)
    cut = len(raw) > FILE_BYTES
    if cut:
        end = raw.rfind(b'\n', 0, FILE_BYTES)
        if end < 0:
            raise ValueError('workspace file has no complete line within the limit')
        raw = raw[:end+1]
    return _clean(raw), cut


def capture(root):
    files, remaining, visited, truncated = {}, TOTAL_BYTES, 0, False
    truncated_files = []

    def visit(folder, prefix, depth):
        nonlocal remaining, visited, truncated
        with os.scandir(folder) as entries:
            names = [entry.name for entry in islice(entries, MAX_ENTRIES - visited + 1)]
        if visited + len(names) > MAX_ENTRIES:
            truncated = True
        names = names[:MAX_ENTRIES - visited]
        visited += len(names)
        # Dossiers get first use of the byte budget.
        for name in sorted(names, key=lambda n: (n != 'research', n)):
            if not _visible_name(name):
                continue
            path = prefix + name
            if len(path) > 700:
                continue
            try:
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode) and depth < 8 and visited < MAX_ENTRIES:
                    child = os.open(name, DIR_FLAGS, dir_fd=folder)
                    try:
                        visit(child, path + '/', depth + 1)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode) and Path(name).suffix.lower() in TEXT_TYPES:
                    if len(files) == MAX_FILES or not remaining:
                        truncated = True
                        continue
                    truncated |= info.st_size > FILE_BYTES
                    value, cut = _file(folder, name)
                    size = len(value.encode())
                    if size <= min(FILE_BYTES, remaining):
                        files[path] = value
                        remaining -= size
                        if cut:
                            truncated = True
                            truncated_files.append(path)
                    else:
                        truncated = True
            except (OSError, ValueError):
                continue

    with _directory(root) as folder:
        visit(folder, '', 1)
    return dict(files=files, truncated=truncated, truncated_files=truncated_files)


def snapshot_root(office):
    return Path(office).resolve().with_name('investor-workspace')


def _private(info, mode):
    return info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode


def _payload(raw):
    if len(raw) > WIRE_BYTES:
        raise ValueError('workspace snapshot too large')
    doc = json.loads(raw)
    if not isinstance(doc, dict) or not isinstance(doc.get('files'), dict) or type(doc.get('truncated')) is not bool:
        raise ValueError('invalid workspace snapshot')
    files = doc['files']
    if len(files) > MAX_FILES:
        raise ValueError('too many workspace files')
    clipped = doc.get('truncated_files', [])
    if (not isinstance(clipped,list) or len(clipped)>len(files)
            or any(not isinstance(path,str) or path not in files for path in clipped)):
        raise ValueError('invalid workspace preview list')
    checked, total = {}, 0
    for path, content in files.items():
        if not parts(path) or Path(path).suffix.lower() not in TEXT_TYPES or not isinstance(content, str):
            raise ValueError('invalid workspace file')
        value = _clean(content.encode())
        total += len(value.encode())
        if total > TOTAL_BYTES:
            raise ValueError('workspace snapshot too large')
        checked[path] = value
    return dict(files=checked, truncated=doc['truncated'] or bool(clipped), truncated_files=clipped)


def publish(office, actor, at, raw):
    snapshot = dict(_payload(raw), actor=actor, at=at)
    wire = json.dumps(snapshot, ensure_ascii=False, separators=(',', ':')).encode()
    if len(wire) > WIRE_BYTES:
        raise ValueError('workspace snapshot too large')
    root = snapshot_root(office)
    root.mkdir(mode=0o700, exist_ok=True)
    with _directory(root) as folder:
        if not _private(os.fstat(folder), 0o700):
            raise ValueError('workspace snapshot directory is not private')
        temp = f'.snapshot-{secrets.token_hex(16)}'
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder), 'wb') as stream:
            try:
                stream.write(wire)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temp, FILENAME, src_dir_fd=folder, dst_dir_fd=folder)
            finally:
                try:
                    os.unlink(temp, dir_fd=folder)
                except FileNotFoundError:
                    pass


def load(office, actor):
    try:
        with _directory(snapshot_root(office)) as folder:
            if not _private(os.fstat(folder), 0o700):
                return None
            with os.fdopen(os.open(FILENAME, READ_FLAGS, dir_fd=folder), 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _private(info, 0o600):
                    return None
                raw = stream.read(WIRE_BYTES + 1)
        if len(raw) > WIRE_BYTES:
            return None
        doc = json.loads(raw)
        if doc.get('actor') == actor and type(doc.get('at')) in (int, float) and math.isfinite(doc['at']):
            return doc
    except (OSError, ValueError, AttributeError, TypeError, RecursionError, OverflowError):
        pass
    return None


if __name__ == '__main__':
    wire = json.dumps(capture('/opt/workspace'), ensure_ascii=False, separators=(',', ':')).encode()
    if len(wire) <= WIRE_BYTES:
        sys.stdout.buffer.write(wire)
    else:
        sys.exit(1)
