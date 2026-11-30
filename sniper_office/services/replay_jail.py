"""Isolate strategy callbacks and bound every byte crossing their pipe."""

import json
import os
from pathlib import Path
import selectors
import subprocess
import tempfile
import time

PACKAGE = Path(__file__).resolve().parents[1]
MAX_BYTES = 65536


class ReplayFailed(Exception):
    pass


class Jail:
    def __init__(self, code, params, *, timeout=30):
        if not isinstance(code, bytes) or not 0 < len(code) <= MAX_BYTES:
            raise ValueError("strategy must be 1 to 65536 bytes")
        self.code, self.params, self.timeout = code, params, timeout
        self.scratch = None
        self.child = None

    def __enter__(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="office-replay-")
        try:
            Path(self.scratch.name, "strategy.py").write_bytes(self.code)
            args = [
                "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
                "--ro-bind", self.scratch.name, "/opt/workspace",
                "--ro-bind", str(PACKAGE / "backtest"), "/opt/library/sniper_office/backtest",
                "--ro-bind", str(Path(__file__).with_name("replay_worker.py")), "/opt/worker.py",
                "--chdir", "/opt/workspace", "--cap-drop", "ALL", "--clearenv",
                "--", "/usr/bin/python3", "-I", "/opt/worker.py",
            ]
            self.deadline = time.monotonic() + self.timeout
            self.child = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, close_fds=True)
            for pipe in (self.child.stdin, self.child.stdout):
                os.set_blocking(pipe.fileno(), False)
            self.pending = bytearray()
            self._exchange(self.params)
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_exc):
        if self.child is not None:
            self.child.kill()
            self.child.wait()
            self.child.stdin.close()
            self.child.stdout.close()
        if self.scratch is not None:
            self.scratch.cleanup()

    def _exchange(self, value):
        data = memoryview((json.dumps(value, allow_nan=False) + "\n").encode())
        if len(data) > MAX_BYTES:
            raise ReplayFailed("strategy input limit")
        # A poll selector has no per-exchange kernel descriptor to create and close.
        with selectors.PollSelector() as selector:
            selector.register(self.child.stdin, selectors.EVENT_WRITE)
            selector.register(self.child.stdout, selectors.EVENT_READ)
            while time.monotonic() < self.deadline:
                if not data and b"\n" in self.pending:
                    line, _, rest = self.pending.partition(b"\n")
                    self.pending = bytearray(rest)
                    try:
                        return json.loads(line)
                    except (ValueError, RecursionError) as exc:
                        raise ReplayFailed("invalid strategy reply") from exc
                for key, event in selector.select(max(0, self.deadline - time.monotonic())):
                    try:
                        if event == selectors.EVENT_WRITE:
                            data = data[os.write(key.fd, data):]
                            if not data:
                                selector.unregister(key.fd)
                        else:
                            chunk = os.read(key.fd, 4096)
                            if not chunk:
                                raise ReplayFailed("strategy exited or exceeded a resource limit")
                            self.pending.extend(chunk)
                            if len(self.pending) > MAX_BYTES:
                                raise ReplayFailed("strategy output limit")
                    except BlockingIOError:
                        continue
                    except BrokenPipeError as exc:
                        raise ReplayFailed("strategy exited") from exc
        raise ReplayFailed("strategy time limit")

    def on_bar(self, at, bars, positions=None, *, orderflow=None):
        message = {"at": at, "bars": [
            dict(symbol=bar.symbol, start=bar.start, end=bar.end, open=bar.open, high=bar.high,
                 low=bar.low, close=bar.close, volume=bar.volume) for bar in bars
        ], "positions": positions or {}}
        if orderflow is not None:
            message['orderflow'] = orderflow
        result = self._exchange(message)
        if not isinstance(result, dict) or len(result) > 32:
            raise ReplayFailed("expected a symbol-to-order mapping")
        return result
