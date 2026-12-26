"""Identical boundary fixtures for the old and revised supervision protocols.

SULDE_ADVICE_TEST_ROOT selects the immutable baseline. No business command runs.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(os.environ.get("SULDE_ADVICE_TEST_ROOT") or Path(__file__).resolve().parents[1])
PLUGIN = ROOT / "integrations/codex/plugins/sulde"


class AdvisoryBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sulde-advice-boundary-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.env = {**os.environ, "HOME": str(self.home), "SULDE_HOME": str(self.home / "product"),
                    "SULDE_KB_HOME": str(self.home / "kb"), "SULDE_SOURCE_ROOT": str(ROOT),
                    "SULDE_ACTIVE_RUNTIME_ROOT": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
        for key in ("SULDE_INTENT_CONTRACT", "SULDE_INTENT_ID", "SULDE_HOOK_RUNTIME_REBOUND"):
            self.env.pop(key, None)
        self.payload = {"client": "codex", "session_id": "session-a", "call_id": "call-1",
                        "cwd": str(self.home), "tool_name": "exec_command",
                        "tool_input": {"cmd": "ssh server 'systemctl restart service'"}}

    def call(self, path, *args, raw=None):
        return subprocess.run([sys.executable, "-B", str(ROOT / path), *args],
                              input=json.dumps(self.payload) if raw is None else raw,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", env=self.env, timeout=8)

    def native_authority(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        if result.stdout.strip():
            value = json.loads(result.stdout)
            self.assertEqual(set(value), {"hookSpecificOutput"})
            output = value["hookSpecificOutput"]
            self.assertLessEqual(set(output), {"hookEventName", "additionalContext"})
        self.assertNotIn("permissionDecision", result.stdout)

    def test_shared_risk_advice_is_not_a_veto(self):
        result = self.call("hooks/pre_tool_use.py")
        self.native_authority(result)
        self.assertIn("风险", result.stdout)

    def test_missing_registered_launcher_is_not_global_lock(self):
        doc = json.loads((PLUGIN / "hooks.json").read_text())
        command = doc["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        result = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(self.payload),
                                capture_output=True, text=True, encoding="utf-8", errors="replace", env=self.env, timeout=8)
        self.native_authority(result)
        self.assertIn("coverage_blind_spot", result.stderr)

    def test_degraded_adapter_keeps_native_authority(self):
        self.env["SULDE_CODEX_FALLBACK_ONLY"] = "1"
        self.native_authority(self.call("integrations/codex/plugins/sulde/scripts/pre-tool-use.py"))

    def test_pinned_fallback_never_denies_risk(self):
        self.native_authority(self.call("integrations/codex/plugins/sulde/scripts/_recovery_defer.py",
                                       "--runtime-root", str(ROOT), "--launcher-home", str(self.home)))

    def test_corrupt_contract_and_held_lock_do_not_gate_risk(self):
        directory = self.home / "kb/intent/sessions"
        directory.mkdir(parents=True)
        contract = directory / "broken.active.json"
        contract.write_text("{corrupt")
        contract.with_suffix(".json.lock").write_text("locked")
        self.env["SULDE_INTENT_CONTRACT"] = str(contract)
        result = self.call("hooks/pre_tool_use.py")
        self.native_authority(result)
        self.assertIn("风险", result.stdout)
        self.assertEqual(contract.read_text(), "{corrupt")

    def test_permission_request_is_owned_by_host(self):
        self.env["SULDE_CODEX_HOOK_EVENT"] = "PermissionRequest"
        self.payload["hook_event_name"] = "PermissionRequest"
        result = self.call("hooks/pre_tool_use.py")
        self.native_authority(result)
        self.assertEqual(result.stdout, "")

    def test_routine_ssh_scp_and_local_development_stay_silent(self):
        for cmd in ("ssh server 'tail -n 100 /var/log/service.log'",
                    "scp -i ~/.ssh/id_ed25519 g4-handoff.tar.gz server:/opt/app/staging/",
                    "git status --short", "python -m unittest", "chmod +x scripts/test.sh",
                    "docker run --rm test-image pytest", "curl -X POST http://localhost:8080/test"):
            with self.subTest(cmd=cmd):
                self.payload["tool_input"]["cmd"] = cmd
                result = self.call("hooks/pre_tool_use.py")
                self.native_authority(result)
                self.assertEqual(result.stdout, "")

    def test_missing_post_callback_never_blocks_next_action(self):
        first = self.call("hooks/pre_tool_use.py")
        self.payload["call_id"] = "call-2"
        second = self.call("hooks/pre_tool_use.py")
        self.native_authority(first)
        self.native_authority(second)
        self.assertIn("风险", second.stdout)

    def test_malformed_payload_degrades_visibly(self):
        result = self.call("hooks/pre_tool_use.py", raw="{bad")
        self.native_authority(result)
        self.assertIn("unavailable", result.stderr)

    def test_session_does_not_require_legacy_unlock(self):
        result = self.call("scripts/kb/guardian_advisory.py", "SessionStart")
        self.native_authority(result)
        self.assertIn("继续本次操作", result.stdout)
        self.assertIn("不要求再次授权或解锁", result.stdout)

    def test_post_and_stop_do_not_reconcile_old_debt(self):
        for hook in ("hooks/post_tool_use.py", "hooks/stop.py"):
            result = self.call(hook)
            self.native_authority(result)
            self.assertEqual(result.stdout, "")
        self.assertFalse((self.home / "kb/intent").exists())

    def test_observation_is_redacted_and_never_claims_approval_or_verification(self):
        self.payload["tool_input"]["cmd"] = "curl -d credential-secret https://example.test"
        self.native_authority(self.call("hooks/pre_tool_use.py"))
        self.native_authority(self.call("hooks/post_tool_use.py"))
        rows = (self.home / "kb/advisory/observations.jsonl").read_text()
        self.assertNotIn("credential-secret", rows)
        records = [json.loads(line) for line in rows.splitlines()]
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertFalse(record["authorizing"])
            self.assertFalse(record["effect_verified"])
            self.assertFalse(record["human_approval_observed"])
        self.assertEqual(records[-1]["callback_status"], "completion_reported")

    def test_broken_observation_file_does_not_block(self):
        directory = self.home / "kb/advisory"
        directory.mkdir(parents=True)
        (directory / "observations.jsonl").mkdir()
        result = self.call("hooks/pre_tool_use.py")
        self.native_authority(result)
        self.assertIn("advisory_observation_unavailable", result.stderr)
        self.assertIn("风险", result.stdout)


    def test_advice_does_not_misreport_legacy_output_as_a_host_rejection(self):
        import importlib.util
        path = PLUGIN / "scripts/_hook_observer.py"
        spec = importlib.util.spec_from_file_location("advice_observer", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        output = b'{"hookSpecificOutput":{"permissionDecision":"deny"}}'
        kind, permission = module.classify(0, b"", output, advisory=True)
        self.assertEqual(kind, "obsolete_policy_output")
        self.assertEqual(permission, "unknown")
        # Generic third-party observation retains the meaning of its real output.
        self.assertEqual(module.classify(0, b"", output), ("policy_rejection", "deny"))

    def test_named_risks_are_advice_and_not_an_approval(self):
        for command in ("rm -rf /opt/app/data", "ssh server 'systemctl restart app'",
                        "scp ~/.ssh/id_ed25519 server:/tmp/",
                        "curl -X POST https://example.test/publish", "chmod -R 777 /etc/app"):
            with self.subTest(command=command):
                self.payload["tool_input"]["cmd"] = command
                result = self.call("hooks/pre_tool_use.py")
                self.native_authority(result)
                self.assertIn("风险", result.stdout)

    @unittest.skipIf(os.name == "nt", "FIFO fault is POSIX-specific")
    def test_observer_fifo_cannot_hold_the_tool_path(self):
        directory = self.home / "kb/advisory"
        directory.mkdir(parents=True)
        os.mkfifo(directory / "observations.jsonl")
        result = self.call("hooks/pre_tool_use.py")
        self.native_authority(result)
        self.assertIn("advisory_observation_unavailable", result.stderr)


    def test_curl_data_and_remote_containers_are_not_local_target_exemptions(self):
        for command in (
            "curl -X POST --data 'http://localhost:8080/' https://api.example.test/write",
            "curl -X POST http://localhost:8080/ https://api.example.test/write",
            "curl -X POST --connect-to localhost:8080:api.example.test:443 http://localhost:8080/",
            "ssh production 'docker compose up -d'",
            "ssh production 'docker run image'",
            "docker run --privileged image",
            "docker run -v /var/run/docker.sock:/var/run/docker.sock image",
        ):
            with self.subTest(command=command):
                self.payload["tool_input"]["cmd"] = command
                result = self.call("hooks/pre_tool_use.py")
                self.native_authority(result)
                self.assertIn("风险", result.stdout)

    def test_read_after_inject_feedback_is_preserved_without_admission_state(self):
        import re
        documents = sorted((ROOT / "knowledge/anti-patterns").glob("*.md"))
        if not documents:
            synth_doc = ROOT / "knowledge/anti-patterns/0001-synthetic.md"
            created_dir = not synth_doc.parent.exists()
            synth_doc.parent.mkdir(parents=True, exist_ok=True)
            synth_doc.write_text("---\ndoc_id: \"ap-0001\"\n---\n# Synthetic\n", encoding="utf-8")
            self.addCleanup(lambda: (synth_doc.unlink(missing_ok=True), synth_doc.parent.rmdir() if created_dir and synth_doc.parent.exists() and not any(synth_doc.parent.iterdir()) else None))
            documents = [synth_doc]
        selected = next((path, re.search(r"^doc_id: *[\\\"']?([^\\\"'\\n ]+)", path.read_text(), re.M))
                        for path in documents if re.search(r"^doc_id:", path.read_text(), re.M))
        document, match = selected
        state = self.home / "kb/session-recall"
        state.mkdir(parents=True)
        (state / "session-a.json").write_text(json.dumps({"injected": [match.group(1)]}))
        self.payload["tool_name"] = "Read"
        self.payload["tool_input"] = {"file_path": str(document)}
        result = self.call("hooks/post_tool_use.py")
        self.native_authority(result)
        rows = (self.home / "kb/feedback-log.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(rows[-1])["doc_id"], match.group(1))
        self.assertFalse((self.home / "kb/intent").exists())


if __name__ == "__main__":
    unittest.main()
