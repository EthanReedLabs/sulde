"""Real process boundaries; simulated providers are not real Agent evidence."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

ROOT = Path(os.environ.get("INTERRUPTION_TEST_SOURCE_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / "scripts/kb"))
from execution_backend import ExecutionBackend, replay_run_ledger
from managed_advisory import monitor
from usage_ledger import scan_usage
import managed_advisory


@unittest.skipIf(os.name == "nt", "SIGTERM injection needs POSIX; not a Windows acceptance")
class InterruptionBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if Path(managed_advisory.__file__).resolve() != (ROOT / "scripts/kb/managed_advisory.py").resolve():
            raise AssertionError("invalid fixture: monitor source identity mismatch")

    def run_child(self, mode, *, pause=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            events, ledger = root / "events.jsonl", root / "run.jsonl"
            source = """
import json, signal, sys, time
from pathlib import Path
def finish(*args):
    print(json.dumps({'type': 'turn.completed', 'usage': {
        'input_tokens': 17, 'output_tokens': 3, 'cached_input_tokens': 0}}), flush=True)
    Path('sent').write_text('tail emitted', encoding='utf-8')
    sys.exit(0)
signal.signal(signal.SIGTERM, finish)
Path('ready').write_text('ready', encoding='utf-8')
print('fixture-ready', flush=True)
sys.stdin.read()
print('{"type":"thread.started","thread_id":"fixture"}', flush=True)
if sys.argv[1] == 'normal':
    finish()
time.sleep(30)
"""
            handle = ExecutionBackend(cleanup_grace=.2).start(
                [sys.executable, "-B", "-c", source, mode], cwd=root,
                ledger_path=ledger, provider="codex", stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            warnings = []
            guardian = SimpleNamespace(warn=warnings.append, observe_provider_line=lambda line: None)
            heartbeat = SimpleNamespace(publish=lambda *args, **kwargs: None)
            pause_samples = []

            def pause_requested():
                ready = (root / "ready").exists()
                pause_samples.append(ready)
                return ready

            try:
                # This case tests pause shutdown, not a race between child
                # startup and the monitor's one-second pause polling interval.
                self.assertTrue(select.select([handle.process.stdout], [], [], 3)[0],
                                "invalid fixture: child readiness handshake missing")
                self.assertEqual(handle.process.stdout.readline(), "fixture-ready\n")
                start = time.monotonic()
                observed = monitor(handle, prompt="bounded input", events_path=events,
                    guardian=guardian, timeout=1, heartbeat=heartbeat,
                    poll_human_pause=pause_requested if pause else None)
                if pause:
                    self.assertTrue(pause_samples, "invalid fixture: pause was never observed")
                    self.assertTrue(pause_samples[0], "invalid fixture: first pause was not armed")
                result = handle.settle(stop_reason="policy_paused" if pause else
                                      "timeout" if observed[1] == "timeout" else "completed")
                handle.dispose()
                self.assertTrue((root / "ready").exists(), "invalid fixture: child never ready")
                self.assertTrue((root / "sent").exists(), "invalid fixture: tail not emitted")
                self.assertLess(time.monotonic() - start, 3)
                usage = scan_usage(events, provider="codex", run_id=handle.id, slug="fixture")
                self.assertEqual(usage["metrics"]["input_tokens"]["value"], 17,
                                 "tail written by the real child was discarded")
                self.assertEqual(usage["metrics"]["output_tokens"]["value"], 3)
                self.assertTrue(replay_run_ledger(ledger).terminal)
                return observed, result
            finally:
                if handle.process.poll() is None:
                    handle.interrupt("test_cleanup")
                if handle.result is None:
                    handle.settle(stop_reason="error")
                handle.dispose()
                handle.process.stdout.close()

    def test_normal_output_control(self):
        observed, result = self.run_child("normal")
        self.assertEqual(observed[:2], (0, "running"))
        self.assertTrue(result.succeeded)

    def test_timeout_captures_shutdown_tail_without_becoming_success(self):
        observed, result = self.run_child("interrupt")
        self.assertEqual(observed[1], "timeout")
        self.assertEqual(observed[0], result.returncode)
        self.assertFalse(result.succeeded)

    def test_human_pause_captures_shutdown_tail_without_becoming_success(self):
        observed, result = self.run_child("interrupt", pause=True)
        self.assertEqual(observed[1], "paused")
        self.assertEqual(observed[0], result.returncode)
        self.assertFalse(result.succeeded)


if __name__ == "__main__":
    unittest.main()
