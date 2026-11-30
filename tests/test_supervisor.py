"""The cloud host keeps serving across periodic Latch updates."""

import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase


SUPERVISOR = Path(__file__).resolve().parents[1] / "cloud/supervise-latch.py"


class SupervisorTest(TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.events = self.root / "events"
        self.server_pid = self.root / "server-pid"
        self.latch = self.root / "latch"
        self.next_latch = self.root / "next-latch"
        self._write_latch(self.latch, "v1")
        self._write_latch(self.next_latch, "v2")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _write_latch(self, path: Path, version: str) -> None:
        path.write_text(
            f'''#!/bin/sh
set -eu
version={version}
case "$1" in
    serve)
        printf '%s\n' "$$" > "$SERVER_PID"
        printf 'serve %s %s\n' "$version" "$$" >> "$EVENTS"
        trap 'exit 0' TERM INT
        while :; do sleep 0.02; done
        ;;
    update)
        printf 'update %s\n' "$version" >> "$EVENTS"
        if [ "$SCENARIO" = failed ]; then
            exit 7
        fi
        if [ "$version" = v1 ]; then
            kill "$(cat "$SERVER_PID")"
            cp "$NEXT_LATCH" "$0.next"
            chmod 755 "$0.next"
            mv "$0.next" "$0"
        fi
        ;;
esac
'''
        )
        path.chmod(0o755)

    def _start(self, scenario: str, version: str = "") -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, str(SUPERVISOR)],
            env={
                **os.environ,
                "PATH": f"{self.root}:{os.environ['PATH']}",
                "EVENTS": str(self.events),
                "SERVER_PID": str(self.server_pid),
                "NEXT_LATCH": str(self.next_latch),
                "SCENARIO": scenario,
                "LATCH_VERSION": version,
                "LATCH_UPDATE_INTERVAL_SECONDS": "0.05",
            },
            stderr=subprocess.PIPE,
            text=True,
        )

    def _wait_for(self, text: str) -> list[str]:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            lines = self.events.read_text().splitlines() if self.events.exists() else []
            if any(text in line for line in lines):
                return lines
            time.sleep(0.02)
        self.fail(f"did not observe {text!r}: {lines}")

    def _stop(self, process: subprocess.Popen[str]) -> str:
        process.terminate()
        return process.communicate(timeout=5)[1]

    def test_update_that_replaces_latch_restarts_on_the_new_binary(self) -> None:
        process = self._start("replace")
        try:
            lines = self._wait_for("serve v2")
            serves = [line.split() for line in lines if line.startswith("serve")]
            self.assertEqual([serve[1] for serve in serves[:2]], ["v1", "v2"])
            self.assertNotEqual(serves[0][2], serves[1][2])
        finally:
            self._stop(process)

    def test_failed_update_keeps_the_same_server_process(self) -> None:
        process = self._start("failed")
        errors = ""
        try:
            before = self._wait_for("update v1")
            time.sleep(0.1)
            after = self.events.read_text().splitlines()
            serves = [line for line in after if line.startswith("serve")]
            self.assertEqual(serves, [line for line in before if line.startswith("serve")])
            os.kill(int(self.server_pid.read_text()), 0)
        finally:
            errors = self._stop(process)
        self.assertIn("update failed with exit 7", errors)

    def test_pinned_release_skips_periodic_updates(self) -> None:
        process = self._start("replace", "v0.1.0-148")
        try:
            before = self._wait_for("serve v1")
            time.sleep(0.1)
            after = self.events.read_text().splitlines()
            self.assertEqual(after, before)
            os.kill(int(self.server_pid.read_text()), 0)
        finally:
            self._stop(process)
