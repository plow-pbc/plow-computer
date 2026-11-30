#!/usr/bin/env python3
"""Keep Latch serving while periodically promoting verified releases."""

import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path


PROGRAM = Path(os.environ.get("LATCH_PROGRAM", "/opt/latch/bin/latch"))
STATE = Path(os.environ.get("LATCH_STATE_DIR", "/home/latch/.latch"))
STAGE = Path(os.environ.get("LATCH_UPDATE_STAGE", "/opt/latch/update"))
INTERVAL = float(os.environ.get("LATCH_UPDATE_INTERVAL_SECONDS", "3600"))
UPDATE_TIMEOUT = "900"
server: subprocess.Popen[bytes] | None = None
stopping = False


def say(message: str) -> None:
    print(f"latch supervisor: {message}", file=sys.stderr, flush=True)


def atomic_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.next")
    shutil.copy2(source, temporary)
    os.replace(temporary, destination)


def update(program: Path, state: Path, tag: str | None = None) -> dict | None:
    command = ["timeout", UPDATE_TIMEOUT, str(program), "--state-dir", str(state), "update"]
    if tag:
        command.append(tag)
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        say(f"update failed with exit {completed.returncode}; keeping the installed server")
        return None
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError:
        say("update returned invalid JSON; keeping the installed server")
        return None


def periodic_update() -> str:
    stage_program = STAGE / "bin/latch"
    stage_state = STAGE / "state"
    marker = stage_state / "plugins/client-only"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch(mode=0o600, exist_ok=True)
    atomic_copy(PROGRAM, stage_program)

    staged = update(stage_program, stage_state)
    if not staged or staged.get("updated") is not True:
        return "unchanged"
    tag = staged.get("to", {}).get("tag")
    if not isinstance(tag, str) or not tag:
        say("staged update named no release; keeping the installed server")
        return "unchanged"

    previous = STAGE / "previous-latch"
    atomic_copy(PROGRAM, previous)
    atomic_copy(stage_program, PROGRAM)
    promoted = update(PROGRAM, STATE, tag)
    if promoted and promoted.get("updated") is True:
        previous.unlink(missing_ok=True)
        say(f"promoted {tag}; restarting the server")
        return "promoted"

    atomic_copy(previous, PROGRAM)
    previous.unlink(missing_ok=True)
    say(f"could not promote {tag}; restored the prior binary")
    return "restored"


def forward_signal(signum: int, _frame: object) -> None:
    global stopping
    stopping = True
    if server is not None and server.poll() is None:
        server.send_signal(signum)


def run() -> int:
    global server
    while not stopping:
        server = subprocess.Popen(
            [str(PROGRAM), "--state-dir", str(STATE), "serve", "--foreground", "--headless-browsers"]
        )
        while not stopping:
            try:
                return server.wait(timeout=INTERVAL)
            except subprocess.TimeoutExpired:
                result = periodic_update()
                if result == "promoted":
                    if server.poll() is None:
                        server.terminate()
                        server.wait(timeout=10)
                    break
                if result == "restored" and server.poll() is not None:
                    break
        if stopping:
            return server.wait() if server.poll() is None else server.returncode
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, forward_signal)
    signal.signal(signal.SIGINT, forward_signal)
    raise SystemExit(run())
