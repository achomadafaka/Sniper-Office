"""Run a workspace strategy inside the replay-only namespace."""

import ctypes
from dataclasses import dataclass, field
import errno
import json
import os
from pathlib import Path
import resource
import runpy
import sys

sys.path.insert(0, "/opt/library")
from sniper_office.backtest import Bar


@dataclass(frozen=True, slots=True)
class Context:
    at: int
    bars: tuple[Bar, ...]
    positions: dict = field(default_factory=dict)   # symbol -> list of open positions, oldest first (side, qty, entry_price, entry_at, notional, sl_price, tp_price); absent = flat
    orderflow: dict = field(default_factory=dict)   # symbol -> features for the bar completing at this cut


def restrict():
    resource.setrlimit(resource.RLIMIT_AS, (192 * 1024 ** 2,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    allow = 0x7FFF0000
    deny = 0x00050000 | errno.EPERM
    ctx = lib.seccomp_init(allow)
    if not ctx:
        raise RuntimeError("seccomp not available")
    try:
        for name in (b"fork", b"vfork", b"clone", b"clone3", b"socket", b"socketpair",
                     b"unshare", b"setns", b"mount", b"ptrace", b"bpf", b"io_uring_setup"):
            syscall = lib.seccomp_syscall_resolve_name(name)
            if syscall >= 0 and lib.seccomp_rule_add(ctx, deny, syscall, 0) != 0:
                raise RuntimeError("seccomp rule failed")
        if lib.seccomp_load(ctx) != 0:
            raise RuntimeError("seccomp load failed")
    finally:
        lib.seccomp_release(ctx)


def main():
    restrict()
    output = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    params = json.loads(sys.stdin.readline())
    strategy_type = runpy.run_path(str(Path("/opt/workspace/strategy.py")))["Strategy"]
    strategy = strategy_type(params)
    output.write("{}\n")
    for line in sys.stdin:
        message = json.loads(line)
        context = Context(message["at"], tuple(Bar(**raw) for raw in message["bars"]), message.get("positions") or {},
                          message.get('orderflow') or {})
        orders = strategy.on_bar(context)
        output.write(json.dumps(orders or {}, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
