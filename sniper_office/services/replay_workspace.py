"""Bounded strategy and artifact file I/O as the sandbox user."""

import json
import os
from pathlib import PurePosixPath
import stat
import sys

MAX_BYTES = 65536
REPORT_LIMIT = 16 * 1024 ** 2


def source(workspace, path):
    parts = PurePosixPath(path).parts
    if parts[:3] == ("/", "opt", "workspace"):
        parts = parts[3:]
    if not parts or len(parts) > 8 or any(part in ("/", "..") for part in parts):
        raise ValueError("strategy must be under /opt/workspace")
    folder = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
                raise ValueError("expected one regular workspace file up to 64 KiB")
            return stream.read(MAX_BYTES + 1)
    finally:
        os.close(folder)


def artifact_names(names):
    import re

    if len(names) != 2 or any(not re.fullmatch(r"bt_[a-f0-9]{32}\.(?:json|svg)", name) for name in names):
        raise ValueError("invalid report artifact names")


class LocalWorkspace:
    def __init__(self, path):
        self.path = path

    def read(self, name):
        return source(self.path, name)

    def write(self, files):
        names = [name for name, _ in files]
        artifact_names(names)
        folder = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        created = []
        try:
            for name, content in files:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o644, dir_fd=folder)
                created.append(name)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(content)
        except BaseException:
            for name in created:
                os.unlink(name, dir_fd=folder)
            raise
        finally:
            os.close(folder)
        return names

    def remove(self, names):
        artifact_names(names)
        folder = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in names:
                try:
                    os.unlink(name, dir_fd=folder)
                except FileNotFoundError:
                    pass
        finally:
            os.close(folder)


class SandboxWorkspace:
    def __init__(self, tools):
        self.tools = tools

    def _run(self, operation, payload, limit):
        from pathlib import Path
        import subprocess
        from sniper_office import seat_sandbox as B

        argv = ['sudo', '-n', '-u', B.USER] + B.tool_args(
            self.tools.actor, self.tools.workspace, bridge=self.tools.bridge,
        )
        argv += ['/opt/runtime/bin/python3', '-I', '-c', Path(__file__).read_text(), operation]
        try:
            done = subprocess.run(argv, input=payload, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, cwd='/', timeout=15, check=True)
        except subprocess.SubprocessError as exc:
            raise OSError('workspace sandbox I/O failed') from exc
        if len(done.stdout) > limit:
            raise OSError('workspace output limit')
        return done.stdout

    def read(self, name):
        return self._run('read', json.dumps(name).encode(), MAX_BYTES)

    def write(self, files):
        payload = json.dumps(files, ensure_ascii=False).encode()
        if len(payload) > 2 * REPORT_LIMIT:
            raise ValueError('workspace artifact input limit')
        self._run('write', payload, 0)
        return [name for name, _ in files]

    def remove(self, names):
        self._run('remove', json.dumps(names).encode(), 0)


def main():
    operation, = sys.argv[1:]
    workspace = LocalWorkspace('/opt/workspace')
    limit = 2 * REPORT_LIMIT if operation == 'write' else 4096
    data = sys.stdin.buffer.read(limit + 1)
    if len(data) > limit:
        raise ValueError('workspace input limit')
    value = json.loads(data)
    if operation == 'read':
        code = workspace.read(value)
        if not 0 < len(code) <= MAX_BYTES:
            raise ValueError('strategy size limit')
        sys.stdout.buffer.write(code)
    elif operation == 'write':
        workspace.write(value)
    elif operation == 'remove':
        workspace.remove(value)
    else:
        raise ValueError('unknown workspace operation')


if __name__ == '__main__':
    main()
