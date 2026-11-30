"""The cloud host updates Latch without sacrificing its running server."""

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch


SUPERVISOR = Path(__file__).resolve().parents[1] / "cloud/supervise-latch.py"


class SupervisorTest(TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.events = self.root / "events"
        self.live = self.root / "bin/latch"
        self.next = self.root / "next-latch"
        self.stage = self.root / "stage"
        self.state = self.root / "state"
        self.stage_state = self.stage / "state"
        self.live.parent.mkdir()
        self.state.mkdir()
        self._write_latch(self.live, "v1")
        self._write_latch(self.next, "v2")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _write_latch(self, path: Path, version: str) -> None:
        path.write_text(
            f"""#!/bin/sh
set -eu
state=""
action=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --state-dir) state=$2; shift 2 ;;
        *) action=$1; shift; break ;;
    esac
done
case "$action" in
    serve)
        printf 'serve {version} %s\\n' "$$" >> "$EVENTS"
        if [ "$SCENARIO" = stubborn ] && [ "{version}" = v1 ]; then
            trap 'printf "ignored TERM\\n" >> "$EVENTS"; trap "exit 0" TERM' TERM
        else
            trap 'exit 0' TERM INT
        fi
        while :; do sleep 0.05; done
        ;;
    update)
        if [ "$state" = "$STAGE_STATE" ]; then
            if [ "{version}" = v2 ]; then
                printf 'stage unchanged\\n' >> "$EVENTS"
                printf '{{"updated":false}}\\n'
                exit 0
            fi
            printf 'stage %s\\n' "$SCENARIO" >> "$EVENTS"
            case "$SCENARIO" in
                unchanged) printf '{{"updated":false}}\\n' ;;
                failed) exit 7 ;;
                slow)
                    sleep 1
                    printf '{{"updated":false}}\\n'
                    ;;
                stuck_update)
                    trap '' TERM
                    sleep 1
                    printf '{{"updated":false}}\\n'
                    ;;
                successful|promotion_failed|stubborn)
                    cp "$NEXT_LATCH" "$0.next"
                    chmod 755 "$0.next"
                    mv "$0.next" "$0"
                    printf '{{"updated":true,"to":{{"tag":"v2"}}}}\\n'
                    ;;
            esac
        else
            printf 'promote {version}\\n' >> "$EVENTS"
            [ "$SCENARIO" != promotion_failed ] || exit 8
            printf '{{"updated":true,"to":{{"tag":"{version}"}}}}\\n'
        fi
        ;;
esac
"""
        )
        path.chmod(0o755)

    def _start(self, scenario: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, str(SUPERVISOR)],
            env={
                **os.environ,
                "EVENTS": str(self.events),
                "NEXT_LATCH": str(self.next),
                "SCENARIO": scenario,
                "STAGE_STATE": str(self.stage_state),
                "LATCH_PROGRAM": str(self.live),
                "LATCH_STATE_DIR": str(self.state),
                "LATCH_UPDATE_STAGE": str(self.stage),
                "LATCH_UPDATE_INTERVAL_SECONDS": "0.05",
                "LATCH_STOP_TIMEOUT_SECONDS": "0.1",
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

    def _stop(self, process: subprocess.Popen[str]) -> None:
        process.terminate()
        process.wait(timeout=5)
        process.stderr.close()

    def test_unchanged_update_keeps_the_running_server(self) -> None:
        process = self._start("unchanged")
        try:
            before = self._wait_for("stage unchanged")
            time.sleep(0.1)
            after = self.events.read_text().splitlines()
            self.assertEqual(
                [line for line in after if line.startswith("serve")],
                [line for line in before if line.startswith("serve")],
            )
            self.assertNotIn("promote", "\n".join(after))
        finally:
            self._stop(process)

    def test_successful_update_restarts_on_the_promoted_binary(self) -> None:
        process = self._start("successful")
        try:
            lines = self._wait_for("serve v2")
            serves = [line.split() for line in lines if line.startswith("serve")]
            self.assertEqual([serve[1] for serve in serves], ["v1", "v2"])
            self.assertNotEqual(serves[0][2], serves[1][2])
            self.assertIn("promote v2", lines)
        finally:
            self._stop(process)

    def test_failed_update_keeps_the_running_server(self) -> None:
        process = self._start("failed")
        try:
            before = self._wait_for("stage failed")
            time.sleep(0.1)
            after = self.events.read_text().splitlines()
            self.assertEqual(
                [line for line in after if line.startswith("serve")],
                [line for line in before if line.startswith("serve")],
            )
            self.assertNotIn("promote", "\n".join(after))
        finally:
            self._stop(process)

    def test_failed_promotion_restores_the_binary_and_keeps_the_server(self) -> None:
        process = self._start("promotion_failed")
        try:
            before = self._wait_for("promote v2")
            time.sleep(0.1)
            after = self.events.read_text().splitlines()
            self.assertEqual(
                [line for line in after if line.startswith("serve")],
                [line for line in before if line.startswith("serve")],
            )
            self.assertIn("serve v1", self.live.read_text())
        finally:
            self._stop(process)

    def test_unresponsive_server_keeps_serving_after_a_promotion(self) -> None:
        process = self._start("stubborn")
        try:
            lines = self._wait_for("ignored TERM")
            errors = [process.stderr.readline(), process.stderr.readline()]
            self.assertIn("restored the prior binary", "".join(errors))
            self.assertIsNone(process.poll())
            self.assertEqual(
                [line.split()[1] for line in lines if line.startswith("serve")],
                ["v1"],
            )
            self.assertIn("serve v1", self.live.read_text())
        finally:
            self._stop(process)

    def test_shutdown_interrupts_an_update(self) -> None:
        process = self._start("slow")
        self._wait_for("stage slow")
        started = time.monotonic()
        self._stop(process)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_shutdown_reaps_an_update_that_ignores_term(self) -> None:
        process = self._start("stuck_update")
        self._wait_for("stage stuck_update")
        started = time.monotonic()
        self._stop(process)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_updater_exiting_during_escalation_does_not_crash(self) -> None:
        spec = importlib.util.spec_from_file_location("supervisor", SUPERVISOR)
        supervisor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(supervisor)

        class ExitingUpdate:
            pid = 123
            returncode = -15

            def __init__(self) -> None:
                self.calls = 0

            def communicate(self, timeout: float | None = None) -> tuple[str, str]:
                self.calls += 1
                if self.calls < 3:
                    raise subprocess.TimeoutExpired("latch update", timeout)
                return "", ""

        supervisor.stopping = True
        with (
            patch.object(supervisor.subprocess, "Popen", return_value=ExitingUpdate()),
            patch.object(
                supervisor.os,
                "killpg",
                side_effect=(None, ProcessLookupError),
            ),
        ):
            self.assertIsNone(supervisor.update(Path("latch"), Path("state")))
