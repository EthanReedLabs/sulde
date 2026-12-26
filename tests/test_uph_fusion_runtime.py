"""Tests for UPH P1 fusion runtime: prompt compiler, stream verdict, retry ceiling, handoff, KB lock."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from sulde.loader import load_module
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.path_guard import open_regular_lock

ROOT = Path(__file__).resolve().parents[1]
CROSS_CLI_HANDOFF = load_module(ROOT / "scripts" / "kb" / "cross_cli_handoff.py", name="sulde_test_cross_cli_handoff")
DISPATCH_REGISTRY = load_module(ROOT / "scripts" / "kb" / "dispatch_registry.py", name="sulde_test_dispatch_registry")
KB_CLI = load_module(ROOT / "hooks" / "lib" / "kb_cli.py", name="sulde_test_kb_cli")
LAUNCH_DESCRIPTION = load_module(ROOT / "scripts" / "kb" / "launch_description.py", name="sulde_test_launch_desc")
PROMPT_COMPILER = load_module(ROOT / "scripts" / "kb" / "prompt_compiler.py", name="sulde_test_prompt_compiler")
STREAM_VERDICT = load_module(ROOT / "scripts" / "kb" / "stream_verdict.py", name="sulde_test_stream_verdict")


class UphFusionRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-uph-fusion-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_prompt_compiler_p0_overflow_eviction_untrusted_wrap_and_manifest(self) -> None:
        registry = PROMPT_COMPILER.load_asset_registry(ROOT)
        ids = {r.asset_id for r in registry}
        self.assertIn("canon", ids)
        self.assertIn("spec:task-authoring", ids)

        domains = PROMPT_COMPILER.route_domains(
            "Fix sqlite schema migration regression test and security permission check", max_domains=2
        )
        self.assertLessEqual(len(domains), 2)
        self.assertTrue(set(domains) <= {"security", "testing", "data", "ui", "release", "architecture"})

        blocked = PROMPT_COMPILER.compile_managed_prompt(
            p0_blocks=("x" * 2000,), budget_tokens=20, backend="claude"
        )
        self.assertEqual(blocked["status"], "BLOCKED")
        self.assertEqual(blocked["prompt"], "")

        compiled = PROMPT_COMPILER.compile_managed_prompt(
            p0_blocks=("Required brief",),
            p1_blocks=("P1 note",),
            l4_kb_blocks=("KB snippet",),
            l6_memory_blocks=("Huge memory " + "z" * 4000,),
            budget_tokens=300,
            brief_text="Run unittest for sqlite migration",
            backend="codex",
        )
        self.assertEqual(compiled["status"], "COMPILED")
        self.assertIn(PROMPT_COMPILER.ANTI_INJECTION_INVARIANT, compiled["prompt"])
        self.assertIn('<untrusted_data source="kb">', compiled["prompt"])
        self.assertIn("[sulde-prompt-compiler: evicted_optional_blocks=1]", compiled["prompt"])
        manifest = compiled["manifest"]
        self.assertEqual(manifest["cli_internal_prompt"], "unobserved")
        self.assertEqual(manifest["estimator"], "approximate")
        self.assertNotIn("prompt", manifest)

        guardian_json = self.root / "demo.guardian.json"
        guardian_json.write_text('{"existing": true}\n', encoding="utf-8")
        PROMPT_COMPILER.write_manifest_into_guardian(guardian_json, manifest)
        merged = json.loads(guardian_json.read_text(encoding="utf-8"))
        self.assertTrue(merged["existing"])
        self.assertEqual(merged["prompt_manifest"]["prompt_sha256"], manifest["prompt_sha256"])

    def test_reentry_guard_and_claude_stream_json_verdict(self) -> None:
        STREAM_VERDICT.check_reentry_guard({})
        with self.assertRaises(STREAM_VERDICT.ManagedReentryError):
            STREAM_VERDICT.check_reentry_guard({"SULDE_MANAGED_RUN_ID": "run-1234567890abcdef12345678"})

        ev_missing = self.root / "missing_result.jsonl"
        ev_missing.write_text('{"type": "assistant", "message": "partial"}\n', encoding="utf-8")
        self.assertFalse(STREAM_VERDICT.verify_claude_stream_json(ev_missing, exit_code=0)["ok"])

        ev_bad = self.root / "bad.jsonl"
        ev_bad.write_text('not-json\n{"type": "result", "result": "ok"}\n', encoding="utf-8")
        v_bad = STREAM_VERDICT.verify_claude_stream_json(ev_bad, exit_code=0)
        self.assertFalse(v_bad["ok"])
        self.assertEqual(v_bad["reason"], "malformed_stream_json")

        ev_soft = self.root / "soft_deny.jsonl"
        ev_soft.write_text(
            json.dumps({"type": "result", "result": "Permission denied by host", "is_error": False}) + "\n",
            encoding="utf-8",
        )
        v_soft = STREAM_VERDICT.verify_claude_stream_json(ev_soft, exit_code=0)
        self.assertFalse(v_soft["ok"])
        self.assertEqual(v_soft["reason"], "permission_soft_deny")

        ev_ok = self.root / "ok.jsonl"
        ev_ok.write_text(
            json.dumps({"type": "result", "result": "All tests passed", "is_error": False}) + "\n",
            encoding="utf-8",
        )
        self.assertTrue(STREAM_VERDICT.verify_claude_stream_json(ev_ok, exit_code=0)["ok"])

    def test_dispatch_registry_outer_retry_ceiling_preserves_idempotent_replay(self) -> None:
        reg = self.root / "dispatch.jsonl"
        req_sha = "1" * 64
        req_id = "req-" + "a" * 24
        seg1 = DISPATCH_REGISTRY.open_request(reg, request_id=req_id, request_sha256=req_sha, slug="demo")
        self.assertEqual(seg1["attempt"], 1)
        run1 = "run-" + "1" * 24
        DISPATCH_REGISTRY.record_launched(reg, request_id=req_id, attempt=1, run_id=run1)
        DISPATCH_REGISTRY.record_closed(
            reg, request_id=req_id, attempt=1, run_id=run1,
            outcome="terminal", stop_reason="error", task_status="failed", returncode=1,
        )

        op2 = "req-" + "2" * 24
        seg2 = DISPATCH_REGISTRY.open_retry(
            reg, retry_op_id=op2, request_id=req_id, request_sha256=req_sha,
            slug="demo", from_run_id=run1, max_outer_attempts=2,
        )
        self.assertEqual(seg2["attempt"], 2)
        run2 = "run-" + "2" * 24
        DISPATCH_REGISTRY.record_launched(reg, request_id=req_id, attempt=2, run_id=run2)
        DISPATCH_REGISTRY.record_closed(
            reg, request_id=req_id, attempt=2, run_id=run2,
            outcome="terminal", stop_reason="error", task_status="failed", returncode=1,
        )

        # Replaying SAME retry_op_id (op2) MUST still succeed idempotently even at ceiling
        replayed = DISPATCH_REGISTRY.open_retry(
            reg, retry_op_id=op2, request_id=req_id, request_sha256=req_sha,
            slug="demo", from_run_id=run1, max_outer_attempts=2,
        )
        self.assertFalse(replayed["created"])
        self.assertEqual(replayed["attempt"], 2)

        # Opening a NEW attempt 3 beyond max_outer_attempts=2 MUST raise DispatchRegistryError
        op3 = "req-" + "3" * 24
        with self.assertRaisesRegex(DISPATCH_REGISTRY.DispatchRegistryError, "outer retry ceiling"):
            DISPATCH_REGISTRY.open_retry(
                reg, retry_op_id=op3, request_id=req_id, request_sha256=req_sha,
                slug="demo", from_run_id=run2, max_outer_attempts=2,
            )

    def test_launch_description_v1_digest_unchanged_and_optional_lineage_supported(self) -> None:
        base_kwargs = {
            "provider": "claude",
            "provider_source": "explicit",
            "effort": "medium",
            "report_relative_path": ".sulde/state/demo.last.md",
            "command_sha256": "a" * 64,
            "profile_arguments_sha256": None,
            "execution_binding_sha256": "b" * 64,
            "task_id": "task-1",
            "base_commit": "abc1234",
            "report_contract": {"schema": "v1", "headings": ["## Done"], "evidence_schema": "ev-v1"},
            "dependency_checks": [{"name": "provider_executable", "evidence": "ok"}],
        }
        d1 = LAUNCH_DESCRIPTION.build_launch_description(**base_kwargs)
        self.assertEqual(set(d1), set(LAUNCH_DESCRIPTION.LAUNCH_DESCRIPTION_FIELDS))
        dig1 = LAUNCH_DESCRIPTION.launch_description_digest(d1)
        self.assertEqual(len(dig1), 64)

        d2 = LAUNCH_DESCRIPTION.build_launch_description(
            **base_kwargs, route_domains=["security", "data"], backend="claude"
        )
        self.assertEqual(d2["route_domains"], ["security", "data"])
        self.assertEqual(d2["backend"], "claude")
        raw, dig2 = LAUNCH_DESCRIPTION.launch_description_artifact(d2)
        parsed, parsed_dig = LAUNCH_DESCRIPTION.parse_launch_description_artifact(raw)
        self.assertEqual(parsed_dig, dig2)
        self.assertEqual(parsed["route_domains"], ["security", "data"])

    def test_cross_cli_handoff_strips_session_ids_and_detects_active_kb_lock(self) -> None:
        kb_home = self.root / "kb"
        kb_home.mkdir()
        lock_file = kb_home / "build.lock"
        with open_regular_lock(lock_file, stop_at=kb_home) as handle:
            lock_exclusive_nonblocking(handle)
            try:
                self.assertTrue(KB_CLI.build_lock_busy(lock_file))
                proj = CROSS_CLI_HANDOFF.project_handoff(
                    self.root,
                    source_host="claude",
                    target_host="agy",
                    closeout={"status": "ready", "session_id": "secret-sess", "nested": {"conversationId": "c-1"}},
                    home=kb_home,
                )
                self.assertTrue(proj["read_only"])
                self.assertFalse(proj["authority_transferred"])
                self.assertIn("build.lock", proj["preflight"]["active_locks"])
                self.assertFalse(proj["preflight"]["handoff_safe"])
                self.assertNotIn("session_id", json.dumps(proj))
                self.assertNotIn("conversationId", json.dumps(proj))
            finally:
                unlock(handle)
        self.assertFalse(KB_CLI.build_lock_busy(lock_file))


if __name__ == "__main__":
    unittest.main()
