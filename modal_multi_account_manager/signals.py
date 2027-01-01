from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from typing import Any

FORWARDED_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# Lives in the same process group as `exec` and its command and reports every signal it gets, which
# tells a signal sent to the whole group (the command already has it) from one sent to modal-multi-account-manager alone.
SIGNAL_CANARY = """import os, signal
def report(signum, frame):
    os.write(1, bytes([signum]))
for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, report)
os.write(1, b"R")
while os.read(0, 1):
    pass
"""


def run_forwarding_signals(command: Sequence[str], env: dict[str, str]) -> int:
    """Start and wait for the command, delivering every stop request to it exactly once.

    Ctrl-C and other signals aimed at the whole process group reach the command directly, and a
    second copy would turn Modal's graceful shutdown into a forced one that leaves the app running.
    A signal sent to modal-multi-account-manager alone (a supervisor, ``kill PID``) never reaches the command, so
    it has to be forwarded. A canary process in the same group tells the two cases apart.
    """

    try:
        canary: subprocess.Popen[bytes] | None = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", SIGNAL_CANARY],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        canary = None
    reported = bytearray()
    ready = False
    process: subprocess.Popen[bytes] | None = None
    pending: list[int] = []

    def terminal_delivers(signum: int) -> bool:
        if signum != signal.SIGINT:
            return False
        try:
            tty = os.open(os.ctermid(), os.O_RDONLY | os.O_NOCTTY)
        except OSError:
            return False
        try:
            return os.tcgetpgrp(tty) == os.getpgrp()
        except OSError:
            return False
        finally:
            os.close(tty)

    def group_received(signum: int) -> bool:
        if not ready or canary is None or canary.stdout is None:
            return terminal_delivers(signum)
        deadline = time.monotonic() + 0.3
        while signum not in reported:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([canary.stdout], [], [], remaining)[0]:
                return False
            data = os.read(canary.stdout.fileno(), 64)
            if not data:
                return canary.wait() == -signum or terminal_delivers(signum)
            reported.extend(data)
        reported.remove(signum)
        return True

    def forward(signum: int, _frame: Any) -> None:
        if process is None:
            pending.append(signum)
        elif process.poll() is None and not group_received(signum):
            process.send_signal(signum)

    previous: dict[int, Any] = {}
    try:
        if canary is not None and canary.stdout is not None:
            readable, _, _ = select.select([canary.stdout], [], [], 5)
            ready = bool(readable) and os.read(canary.stdout.fileno(), 1) == b"R"
        # The child can become ready before Popen returns, especially under load.
        try:
            for signum in FORWARDED_SIGNALS:
                previous[signum] = signal.signal(signum, forward)
        except ValueError:
            pass  # Embedded callers may be outside Python's main thread.
        process = subprocess.Popen(list(command), env=env)
        for signum in pending:
            forward(signum, None)
        return process.wait()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if canary is not None:
            for stream in (canary.stdin, canary.stdout):
                if stream is not None:
                    stream.close()
            try:
                canary.wait(timeout=5)
            except subprocess.TimeoutExpired:
                canary.kill()
                canary.wait()
