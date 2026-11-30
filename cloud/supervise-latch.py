#!/usr/bin/env python3
"""Keep Latch serving while periodically installing promoted releases."""

import os
import signal
import subprocess
import sys
INTERVAL = float(os.environ.get("LATCH_UPDATE_INTERVAL_SECONDS", "3600"))
server: subprocess.Popen[bytes] | None = None
stopping = False

def forward_signal(signum: int, _frame: object) -> None:
    global stopping
    stopping = True
    if server is not None and server.poll() is None:
        try:
            server.send_signal(signum)
        except ProcessLookupError:
            pass

def run() -> int:
    global server
    while not stopping:
        server = subprocess.Popen(["latch", "serve", "--foreground", "--headless-browsers"])
        while not stopping:
            try:
                server.wait(timeout=INTERVAL)
            except subprocess.TimeoutExpired:
                if os.environ.get("LATCH_VERSION"):
                    continue
                update = subprocess.run(["timeout", "900", "latch", "update"], check=False)
                if update.returncode != 0:
                    message = f"latch supervisor: update failed with exit {update.returncode}"
                    print(message, file=sys.stderr, flush=True)
                continue
            break
    return server.wait() if server is not None and server.poll() is None else 0

if __name__ == "__main__":
    signal.signal(signal.SIGTERM, forward_signal)
    signal.signal(signal.SIGINT, forward_signal)
    raise SystemExit(run())
