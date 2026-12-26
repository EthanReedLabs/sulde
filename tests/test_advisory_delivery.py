"""Actual Hook processes feed the existing delivery projection, not test rows."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

ROOT = Path(os.environ.get("SULDE_DELIVERY_TEST_ROOT") or Path(__file__).resolve().parents[1])
spec = importlib.util.spec_from_file_location("delivery_fixture", ROOT / "tests/test_operational_readiness.py")
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
from host_capabilities import observation_path, provenance_key_path, runtime_identity
from host_observation_index import index_path

EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")
CODEX = dict(zip(EVENTS, ("session-start", "user-prompt-submit", "pre-tool-use", "post-tool-use", "stop")))
CLAUDE = dict(zip(EVENTS, ("session_start", "user_prompt_submit", "pre_tool_use", "post_tool_use", "stop")))


class AdvisoryDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OperationalReadinessTests(methodName="runTest")
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.turn = 0
        self.env = {**os.environ, "SULDE_SOURCE_ROOT": str(ROOT),
                    "SULDE_HOME": str(self.f.home.parent / "sulde"),
                    "PYTHONDONTWRITEBYTECODE": "1"}
        for name in ("SULDE_HOOK_OBSERVATION_SOURCE", "SULDE_CODEX_FALLBACK_ONLY",
                     "SULDE_HOST_PROVIDER", "SULDE_CODEX_HOOK_EVENT", "CODEX_THREAD_ID"):
            self.env.pop(name, None)

    def hook(self, event, *, provider="codex", session="session-one", workspace=None, env=None,
             call="delivery-call", extra=None):
        payload = {"session_id": session, "sessionId": session, "cwd": str(workspace or self.f.workspace),
                   "hook_event_name": event, "call_id": call, "tool_use_id": call,
                   "tool_name": "Bash", "tool_input": {"command": "rm -rf /opt/example/data"},
                   "tool_response": "fixture only; no business command executed", "prompt": "hello"}
        payload.update(extra or {})
        command = ([sys.executable, "-B", str(ROOT / "integrations/codex/plugins/sulde/scripts" / (CODEX[event] + ".py"))]
                   if provider == "codex" else
                   [sys.executable, "-B", str(ROOT / "hooks/run_hook.py"), CLAUDE[event] + ".py"])
        result = subprocess.run(command, input=json.dumps(payload), cwd=self.f.workspace,
                                env=env or self.env, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=5, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("permissionDecision", result.stdout)
        self.assertNotIn('"continue": false', result.stdout)
        if event == "PreToolUse":
            self.assertIn("风险", result.stdout, result.stderr)
        return result

    def cycle(self, *, provider="codex", session="session-one", workspace=None, env=None,
              session_start=True):
        self.turn += 1
        # Readiness is observed during the active turn, before Stop ends it.
        for event in EVENTS[0 if session_start else 1:-1]:
            self.hook(event, provider=provider, session=session, workspace=workspace, env=env,
                      call=f"delivery-{self.turn}")

    def project(self, *, provider="codex", session="session-one", workspace=None, **kwargs):
        return self.f.projected(provider=provider, session_id=session,
                                workspace=workspace or self.f.workspace, **kwargs)

    def assert_current(self, provider="codex"):
        result = self.project(provider=provider)
        self.assertEqual(result["status"], "ready", result["reasons"])
        self.assertFalse(result["interactive_readiness"]["execution_authority"])
        self.assertFalse(result["approval_required"])
        return result

    def test_existing_projection_normal_control(self):
        self.f.observe_operational_cycle()
        self.assert_current()

    def test_observer_keeps_next_turn_inside_refresh_window(self):
        start = datetime.now(timezone.utc) - timedelta(seconds=10)
        events = (*EVENTS, "UserPromptSubmit", "PreToolUse", "PostToolUse")
        for index, event in enumerate(events):
            self.f.observe(event, now=start + timedelta(seconds=index),
                           call_id="first" if index < 5 else "second")
            if index == 3:
                self.assert_current()  # valid first-turn control on both versions
            elif index == 4:
                self.assertNotEqual(self.project()["status"], "ready")
        self.assert_current()

    def test_codex_real_entries_close_delivery_without_a_contract(self):
        self.cycle()
        advice = (self.f.home / "advisory/observations.jsonl").read_text(encoding="utf-8")
        self.assertIn("PostToolUse", advice)
        self.assert_current()
        self.assertFalse(self.f.contract_path.exists())
        raw = observation_path(self.f.home).read_text(encoding="utf-8")
        self.assertNotIn("/opt/example", raw)
        self.assertNotIn(str(self.f.workspace), raw)
        rows = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual({row["hook_event"] for row in rows}, set(EVENTS[:-1]))
        self.assertTrue(all(row["source"] == "live_host_hook" and row.get("provenance") for row in rows))
        self.assertTrue(all(row["runtime_sha256"] == runtime_identity("codex") for row in rows))

    def test_claude_real_entries_close_delivery(self):
        self.cycle(provider="claude")
        self.assert_current("claude")
        self.assertNotEqual(self.project(provider="codex")["status"], "ready")

    def test_stop_ends_current_turn_and_next_prompt_recovers(self):
        self.cycle()
        self.assert_current()
        self.hook("Stop")
        ended = self.project()
        self.assertNotEqual(ended["status"], "ready")
        self.assertEqual(ended["host_readiness"]["capabilities"]["prompt_control"]["status"], "unobserved")
        self.cycle(session_start=False)
        self.assert_current()

    def test_unknown_provider_is_not_claimed_as_claude(self):
        result = self.hook("PreToolUse", provider="claude", extra={"client": "unsupported"})
        self.assertIn("delivery_observation_unavailable", result.stderr)
        self.assertFalse(observation_path(self.f.home).exists())

    def test_missing_session_does_not_create_delivery(self):
        result = self.hook("PreToolUse", session="")
        self.assertIn("delivery_observation_unavailable", result.stderr)
        self.assertFalse(observation_path(self.f.home).exists())

    def test_first_hook_can_initialize_telemetry_without_installation_authority(self):
        provenance_key_path(self.f.home).unlink()
        self.cycle()
        self.assert_current()
        key = provenance_key_path(self.f.home)
        self.assertEqual(len(key.read_bytes()), 32)
        if os.name == "nt":
            from windows_secure_store import Directory, private_file_stamp
            directory = Directory(key.parent)
            try:
                descriptor = directory.open(key.name, os.O_RDONLY)
                try:
                    private_file_stamp(descriptor)
                finally:
                    os.close(descriptor)
            finally:
                directory.close()
        else:
            self.assertEqual(key.stat().st_mode & 0o077, 0)
        self.assertFalse(self.f.contract_path.exists())

    def test_doctor_consumes_real_entries_without_touching_legacy_files(self):
        self.f.contract_path.write_text(
            json.dumps({"intent_id": "legacy-fixture", "status": "active"}) + "\n",
            encoding="utf-8",
        )
        before = self.f.contract_path.read_bytes()
        self.cycle()
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/intent-guardian.py"),
                                 "doctor", "--home", str(self.f.home), "--workspace", str(self.f.workspace),
                                 "--provider", "codex", "--session-id", "session-one"],
                                env=self.env, cwd=self.f.workspace, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "ready", report["operational_readiness"]["reasons"])
        self.assertEqual(report["host_readiness"]["status"], "interactive_ready")
        self.assertEqual(before, self.f.contract_path.read_bytes())

    def test_missing_or_other_identity_cannot_borrow_delivery(self):
        self.hook("SessionStart")
        self.assertNotEqual(self.project()["status"], "ready")
        self.cycle(session="other-session")
        self.assertNotEqual(self.project()["status"], "ready")
        self.cycle()
        self.assert_current()
        elsewhere = self.f.workspace.parent / "other-project"
        elsewhere.mkdir()
        self.assertNotEqual(self.project(workspace=elsewhere)["status"], "ready")
        self.assertNotEqual(self.project(expected_runtime_sha256="f" * 64)["status"], "ready")
        (self.f.runtime_root / "runtime.txt").write_text("drift", encoding="utf-8")
        self.assertNotEqual(self.project()["status"], "ready")

    def test_synthetic_smoke_does_not_become_live(self):
        self.cycle(env={**self.env, "SULDE_HOOK_OBSERVATION_SOURCE": "synthetic_smoke"})
        result = self.project()
        self.assertNotEqual(result["status"], "ready")
        self.assertEqual(result["host_readiness"]["status"], "synthetic_only")

    def test_invalid_key_is_not_replaced_or_treated_as_delivery(self):
        key = provenance_key_path(self.f.home)
        key.write_bytes(b"invalid-key")
        result = self.hook("PreToolUse")
        self.assertIn("delivery_observation_unavailable", result.stderr)
        self.assertEqual(key.read_bytes(), b"invalid-key")
        self.assertFalse(observation_path(self.f.home).exists())

    def test_advice_log_failure_does_not_drop_independent_delivery(self):
        target = self.f.home / "advisory/observations.jsonl"
        target.mkdir(parents=True)
        self.cycle()
        self.assert_current()
        self.assertTrue(target.is_dir())

    def test_write_failure_preserves_advice_and_recovers_on_next_callback(self):
        target = observation_path(self.f.home)
        target.mkdir()
        result = self.hook("PreToolUse")
        self.assertIn("delivery_observation_unavailable", result.stderr)
        self.assertNotEqual(self.project()["status"], "ready")
        target.rmdir()  # disposable injected fault only
        self.cycle()
        self.assert_current()

    def test_corrupt_proof_does_not_become_current(self):
        self.cycle()
        self.assert_current()
        path = observation_path(self.f.home)
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            row["provenance"]["signature"] = "0" * 64
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        # Discard the separately signed valid snapshot: exercise a cold reader
        # of corrupt source proofs, not a rewrite of already observed history.
        index_path(self.f.home, "codex", "session-one").unlink()
        result = self.project()
        self.assertNotEqual(result["status"], "ready")
        self.assertGreater(result["host_readiness"]["invalid_rows"], 0)

    @unittest.skipIf(os.name == "nt", "POSIX FIFO fault")
    def test_fifo_observation_log_cannot_hold_hook(self):
        os.mkfifo(observation_path(self.f.home))
        start = time.monotonic()
        result = self.hook("PreToolUse")
        self.assertIn("delivery_observation_unavailable", result.stderr)
        self.assertLess(time.monotonic() - start, 2)

    @unittest.skipIf(os.name == "nt", "POSIX FIFO fault")
    def test_fifo_key_cannot_hold_hook(self):
        key = provenance_key_path(self.f.home)
        key.unlink()
        os.mkfifo(key)
        start = time.monotonic()
        result = self.hook("PreToolUse")
        self.assertIn("delivery_observation_unavailable", result.stderr)
        self.assertLess(time.monotonic() - start, 2)

    @unittest.skipIf(os.name == "nt", "POSIX FIFO fault")
    def test_fifo_index_cannot_hold_hook(self):
        path = index_path(self.f.home, "codex", "session-one")
        path.parent.mkdir()
        os.mkfifo(path)
        start = time.monotonic()
        self.hook("PreToolUse")
        self.assertLess(time.monotonic() - start, 2)
        self.assertTrue(observation_path(self.f.home).is_file())

    @unittest.skipIf(os.name == "nt", "POSIX lock fixture")
    def test_busy_index_lock_uses_log_and_does_not_block_hook(self):
        from file_lock import lock_exclusive_nonblocking, unlock
        path = index_path(self.f.home, "codex", "session-one")
        path.parent.mkdir()
        with path.with_suffix(".lock").open("w") as lock:
            lock_exclusive_nonblocking(lock)
            try:
                self.cycle()
                self.assert_current()
            finally:
                unlock(lock)


if __name__ == "__main__":
    unittest.main()
