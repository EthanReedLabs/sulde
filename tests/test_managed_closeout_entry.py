"""Bounded closeout observations, real CLI wiring with no model invocation."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

from tests.test_r3_real_entry_chain import _Chain, REPORT

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
from managed_advisory import monitor


def runtime_module():
    spec = importlib.util.spec_from_file_location("closeout_runtime", ROOT / "scripts/kb/agent-runtime.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class CloseoutObservationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = runtime_module()

    def usage(self, rows, capture):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stream = root / "events"
            stream.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            report = self.runtime._record_usage_report(root, stream, provider="codex",
                run_id="run-fixture", slug="fixture", intent_id=None, session_id=None, capture=capture)
            self.assertIsNotNone(report)
            persisted = json.loads((root / "fixture.usage.json").read_text(encoding="utf-8"))
            self.assertEqual(report, persisted)
            return report, json.loads((root / "fixture.usage-cursor.json").read_text(encoding="utf-8"))

    def test_missing_usage_stays_unknown_not_zero(self):
        report, _ = self.usage([{"type": "thread.started"}], {"state": "complete"})
        self.assertEqual(report["coverage_reason"], "no_recognized_usage")
        self.assertEqual(report["state"], "unknown")
        self.assertTrue(all(value["value"] is None for value in report["metrics"].values()))

    def test_incomplete_capture_cannot_claim_complete_cost_or_mutate_cursor_fact(self):
        row = {"type": "turn.completed", "usage": {"input_tokens": 17, "output_tokens": 3}}
        full, _ = self.usage([row], {"state": "complete"})
        partial, cursor = self.usage([row], {"state": "incomplete", "reason": "shutdown_tail_incomplete"})
        self.assertEqual(full["state"], "complete")
        self.assertEqual(partial["state"], "lower_bound")
        self.assertEqual(partial["coverage_reason"], "capture_incomplete")
        self.assertEqual(partial["metrics"]["input_tokens"], {"value": 17, "state": "lower_bound"})
        self.assertEqual(cursor["report"]["metrics"]["input_tokens"]["state"], "complete")

    def test_partial_usage_remains_a_floor(self):
        report, _ = self.usage([{"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 7, "output_tokens": 2}}}], {"state": "complete"})
        self.assertEqual(report["state"], "lower_bound")
        self.assertEqual(report["coverage_reason"], "partial_usage")

    def test_stopped_cumulative_is_conservatively_a_floor_even_with_eof(self):
        report, cursor = self.usage([{"type": "turn.completed", "usage": {
            "input_tokens": 17, "output_tokens": 3, "cached_input_tokens": 5}}],
            {"state": "complete", "local_stop": "timeout"})
        self.assertEqual(report["coverage_reason"], "interrupted_usage_floor")
        self.assertEqual(report["state"], "lower_bound")
        self.assertEqual(report["metrics"]["cached_input_tokens"]["state"], "lower_bound")
        self.assertEqual(cursor["report"]["state"], "complete")

    def test_partial_capture_downgrades_each_metric_even_when_overall_is_already_partial(self):
        report, _ = self.usage([
            {"type": "token_count", "info": {"total_token_usage": {
                "input_tokens": 17, "output_tokens": 3, "cached_input_tokens": 5}}},
            {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 2}}}],
            {"state": "incomplete"})
        self.assertEqual(report["metrics"]["input_tokens"]["value"], 19)
        self.assertEqual(report["metrics"]["cached_input_tokens"]["state"], "lower_bound")

    def test_interruption_is_not_a_report_format_diagnosis(self):
        contract = self.runtime.report_contract_for_brief("# task")
        good = self.runtime.task_report_verdict(REPORT, contract)
        bad = self.runtime.task_report_verdict("not a compliant report", contract)
        self.assertTrue(good["passed"])
        self.assertFalse(bad["passed"])
        for state in ("timeout", "paused", "awaiting_human"):
            for text in ("", REPORT):
                with self.subTest(state=state, report_present=bool(text)):
                    verdict = self.runtime.task_report_verdict(text, contract, interrupted=state)
                    self.assertFalse(verdict["passed"])
                    self.assertEqual(verdict["state"], "interrupted_unassessed")
                    self.assertEqual(len(verdict["failures"]), 1)
                    self.assertNotIn("heading", verdict["failures"][0])

    def test_recovery_never_borrows_another_run_capture_or_guesses_missing_capture(self):
        for previous in ("{bad", json.dumps({"schema": "sulde-usage-report-v1", "run_id": "other",
                "provider": "codex", "capture": {"state": "complete"}})):
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                stream = root / "events"
                stream.write_text(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 17}}) + "\n",
                                  encoding="utf-8")
                (root / "fixture.usage.json").write_text(previous, encoding="utf-8")
                report = self.runtime._record_usage_report(root, stream, provider="codex",
                    run_id="run-current", slug="fixture", intent_id=None, session_id=None,
                    recovered_stop="timeout")
                self.assertIsNotNone(report)
                self.assertEqual(report["state"], "lower_bound")
                self.assertEqual(report["capture"]["reason"], "recovered_capture_unavailable")
                self.assertEqual(report["capture"]["local_stop"], "timeout")


@unittest.skipIf(os.name == "nt", "SIGTERM injection needs POSIX")
class CaptureBoundaryTests(unittest.TestCase):
    def exercise(self, *, flood=False, bad_journal=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            events = root / "events"
            if bad_journal:
                events.mkdir()
            source = """
import signal, sys, time
from pathlib import Path
def finish(*args):
    for index in range(1100 if sys.argv[1] == 'flood' else 1):
        print('{"type":"status"}', flush=True)
    Path('sent').write_text('sent', encoding='utf-8')
    sys.exit(0)
signal.signal(signal.SIGTERM, finish)
sys.stdin.read()
Path('ready').write_text('ready', encoding='utf-8')
if sys.argv[1] == 'normal':
    finish()
time.sleep(30)
"""
            process = subprocess.Popen([sys.executable, "-B", "-c", source, "flood" if flood else "normal"],
                cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
            interruptions, warnings = [], []
            def interrupt(reason):
                interruptions.append(reason)
                process.terminate()
                process.wait(timeout=2)
            handle = SimpleNamespace(process=process, interrupt=interrupt)
            started = time.monotonic()
            try:
                result = monitor(handle, prompt="input", events_path=events, timeout=.5,
                    guardian=SimpleNamespace(warn=warnings.append, observe_provider_line=lambda line: None),
                    heartbeat=SimpleNamespace(publish=lambda *a, **kw: None))
                self.assertTrue((root / "ready").exists())
                self.assertTrue((root / "sent").exists())
                self.assertLess(time.monotonic() - started, 2)
                return result, handle.event_capture, warnings, interruptions
            finally:
                if process.poll() is None:
                    interrupt("cleanup")
                process.stdout.close()

    def test_shutdown_flood_is_bounded_and_disclosed(self):
        result, capture, warnings, interruptions = self.exercise(flood=True)
        self.assertEqual(result[1], "timeout")
        self.assertEqual(interruptions, ["timeout"])
        self.assertEqual(capture["state"], "incomplete")
        self.assertEqual(capture["reason"], "shutdown_tail_incomplete")
        self.assertLessEqual(capture["post_interrupt_lines"], 1024)
        self.assertTrue(warnings)

    def test_journal_failure_is_observation_only(self):
        result, capture, warnings, interruptions = self.exercise(bad_journal=True)
        self.assertEqual(result[:2], (0, "running"))
        self.assertEqual(interruptions, [])
        self.assertEqual(capture["state"], "incomplete")
        self.assertEqual(capture["reason"], "journal_unavailable")
        self.assertTrue(warnings)


@unittest.skipIf(os.name == "nt", "SIGTERM injection needs POSIX")
class CloseoutEntryTests(unittest.TestCase):
    def exercise(self, interrupted, *, closeout_fault=False):
        with tempfile.TemporaryDirectory() as directory:
            chain = _Chain(Path(directory), mode="wellbehaved")
            chain.executable.write_text(
                f"#!{sys.executable}\nimport json, signal, sys, time\nfrom pathlib import Path\n"
                "def finish(*args):\n"
                "    print(json.dumps({'type':'turn.completed','usage':{'input_tokens':17,'output_tokens':3}}), flush=True)\n"
                "    Path('tail-sent').write_text('yes', encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, finish)\nsys.stdin.read()\n"
                "Path('value.py').write_text('VALUE = 2\\n', encoding='utf-8')\n"
                + ("Path('.codex-agent/embed.guardian.json').mkdir()\n" if closeout_fault else "")
                + ("print('{\"type\":\"thread.started\"}', flush=True)\ntime.sleep(30)\n" if interrupted else
                   f"Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text({REPORT!r}, encoding='utf-8')\nfinish()\n"),
                encoding="utf-8")
            command = [sys.executable, "-B", str(ROOT / "scripts/kb/agent-runtime.py"),
                       "run", str(chain.worktree), "embed", str(chain.brief),
                       "--timeout", "5" if interrupted else "15", "--task-id", "embed"]
            run = subprocess.run(command, env=chain.environment(), capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=30)
            details = run.stdout + run.stderr
            for name in ("embed.stderr.log", "embed.events.jsonl"):
                if (chain.state / name).is_file():
                    details += (chain.state / name).read_text(encoding="utf-8")
            self.assertEqual(run.returncode, 1 if interrupted else 0, details)
            self.assertTrue((chain.worktree / "tail-sent").exists(), "provider did not emit tail\n" + details)
            if closeout_fault:
                status = (chain.state / "embed.status").read_text(encoding="utf-8")
                self.assertIn("status=timeout", status)
                self.assertIn("reason=post_terminal_IsADirectoryError", status)
                usage = json.loads((chain.state / "embed.usage.json").read_text(encoding="utf-8"))
                self.assertEqual(usage["state"], "lower_bound")
                self.assertEqual(usage["capture"]["local_stop"], "timeout")
                return
            summary = json.loads((chain.state / "embed.guardian.json").read_text(encoding="utf-8"))
            usage = json.loads((chain.state / "embed.usage.json").read_text(encoding="utf-8"))
            self.assertEqual(usage["metrics"]["input_tokens"]["value"], 17)
            self.assertEqual(usage["run_id"], summary["execution"]["run_id"])
            self.assertEqual(usage["capture"]["state"], "complete")
            self.assertTrue(summary["execution"]["cleanup_quiescent"])
            self.assertEqual((chain.worktree / "value.py").read_text(encoding="utf-8"), "VALUE = 2\n")
            if interrupted:
                self.assertEqual(usage["state"], "lower_bound")
                self.assertIn("status=timeout", (chain.state / "embed.status").read_text(encoding="utf-8"))
                checkpoint = summary["interrupted_closeout"]
                self.assertEqual(checkpoint["completion"], "incomplete")
                self.assertFalse(checkpoint["automatic_retry"])
                self.assertFalse(checkpoint["authority_transferred"])
                self.assertEqual(checkpoint["report_state"], "interrupted_unassessed")
                for name in checkpoint["evidence_refs"]:
                    self.assertTrue((chain.state / name).is_file())
                self.assertNotIn("report heading", run.stdout)
            else:
                self.assertNotIn("interrupted_closeout", summary)
            original = (chain.state / "embed.run.jsonl").read_bytes()
            repeated = subprocess.run(command, env=chain.environment(), capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=30)
            self.assertEqual(repeated.returncode, run.returncode, repeated.stdout + repeated.stderr)
            self.assertEqual((chain.state / "embed.run.jsonl").read_bytes(), original)
            if interrupted:
                before = (chain.state / "embed.usage.json").read_bytes()
                retry = subprocess.run(command + ["--retry", "--retry-op", "capture-retry"],
                    env=chain.environment(), capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=30)
                self.assertEqual(retry.returncode, 1, retry.stdout + retry.stderr)
                archived = json.loads((chain.state / "embed.round1.usage.json").read_text(encoding="utf-8"))
                previous = json.loads(before)
                self.assertEqual(archived["run_id"], previous["run_id"])
                self.assertEqual(archived["capture"], previous["capture"])
                self.assertEqual(archived["state"], "lower_bound")
                self.assertEqual(archived["metrics"], previous["metrics"])
                current = json.loads((chain.state / "embed.usage.json").read_text(encoding="utf-8"))
                self.assertNotEqual(current["run_id"], archived["run_id"])

    def test_normal_cli_control(self):
        self.exercise(False)

    def test_timeout_cli_keeps_evidence_and_does_not_relaunch(self):
        self.exercise(True)

    def test_late_summary_write_failure_keeps_original_timeout(self):
        self.exercise(True, closeout_fault=True)


if __name__ == "__main__":
    unittest.main()
