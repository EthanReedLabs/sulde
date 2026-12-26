from __future__ import annotations

from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from sulde.advisory.checkpoint_hint import continuation_hint, record_write_checkpoint
from sulde.loader import load_runtime_module

ROOT = Path(__file__).resolve().parents[1]
for _m in ("engineering_contract", "platform_runtime", "requirement_projection", "goal_feedback", "verification_plan", "requirement_evidence", "task_closeout"):
    load_runtime_module(f"scripts/kb/{_m}.py", name=_m)
if os.name == "nt":
    load_runtime_module("scripts/kb/windows_source_io.py", name="windows_source_io")

from engineering_contract import DEFAULT_LIMITS, EvaluationBudget
import goal_feedback
import requirement_evidence
from requirement_evidence import FrozenReadSet, _validate_deliverable_spec, project, workspace_key
import task_closeout

_AUDIT_EVENTS: ContextVar[list[str] | None] = ContextVar("deliverable_audit_events", default=None)
_AUDIT_HOOK_INSTALLED = False


def _install_audit_hook() -> None:
    global _AUDIT_HOOK_INSTALLED
    if _AUDIT_HOOK_INSTALLED:
        return

    def _audit(event: str, _args) -> None:
        bucket = _AUDIT_EVENTS.get()
        if bucket is not None and event in {"open", "os.scandir", "os.stat"}:
            bucket.append(event)

    sys.addaudithook(_audit)
    _AUDIT_HOOK_INSTALLED = True


class DeliverableVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="deliverable-verify-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.kb = self.root / "_kb"
        self.spec_path = self.root / "docs/spec.md"
        self.spec_path.parent.mkdir(parents=True)
        self.spec_path.write_text("# Deliverable Spec\n", encoding="utf-8")

    def _definition(self) -> dict:
        spec_sha = hashlib.sha256(self.spec_path.read_bytes()).hexdigest()
        return {
            "binding": {
                "kind": "task", "project_key": "proj-deliv",
                "workspace_key": workspace_key(self.root), "task_id": "t-deliv",
                "task_version": "v1", "definition_sha256": spec_sha,
                "caller_instance": "test", "adapter": "unittest",
            },
            "requirements": [
                {
                    "id": "req-html",
                    "version": "v1",
                    "required": True,
                    "description": "Write complete standalone HTML deliverable.",
                    "scope": "out/report.html",
                    "source": {"path": "docs/spec.md", "sha256": spec_sha},
                    "result_checks": [
                        {
                            "kind": "deliverable_file",
                            "path": "out/report.html",
                            "min_bytes": 40,
                            "must_start_with": "<!doctype html>",
                            "must_end_with": "</html>",
                            "must_contain": ["<title>Report</title>"],
                        }
                    ],
                }
            ],
            "associations": [],
        }

    def _assess_with_zero_disk_io(self, view: dict) -> dict:
        _install_audit_hook()
        io_events: list[str] = []
        token = _AUDIT_EVENTS.set(io_events)
        try:
            # Check using a clean pure call: assess(view) must not trigger open/scandir/stat
            result = task_closeout.assess(view)
        finally:
            _AUDIT_EVENTS.reset(token)
        self.assertEqual(io_events, [], f"task_closeout.assess performed I/O: {io_events}")
        return result

    def test_missing_truncated_and_complete_deliverable_in_frozen_read_set(self) -> None:
        definition = self._definition()

        # 1. Missing deliverable -> contradicted + closeout incomplete
        budget1 = EvaluationBudget(time.monotonic() + 5)
        with FrozenReadSet(budget1):
            view_missing = project(self.root, definition, budget1, history=[])
        clause1 = view_missing["requirements"][0]
        self.assertEqual(clause1["assessment"], "contradicted")
        self.assertEqual(clause1["result_assessment"][0]["reason"], "deliverable_missing_or_truncated")
        self.assertEqual(self._assess_with_zero_disk_io(view_missing)["status"], "incomplete")

        # 2. Truncated deliverable (missing closing </html>) -> contradicted + incomplete
        out_html = self.root / "out/report.html"
        out_html.parent.mkdir(parents=True)
        out_html.write_text("<!doctype html><html><head><title>Report</title></head><body>half", encoding="utf-8")
        budget2 = EvaluationBudget(time.monotonic() + 5)
        with FrozenReadSet(budget2):
            view_trunc = project(self.root, definition, budget2, history=[])
        self.assertEqual(view_trunc["requirements"][0]["assessment"], "contradicted")
        self.assertEqual(view_trunc["requirements"][0]["result_assessment"][0]["reason"], "deliverable_missing_or_truncated")
        self.assertEqual(self._assess_with_zero_disk_io(view_trunc)["status"], "incomplete")

        # 3. Complete valid deliverable -> supported + complete
        out_html.write_text("<!doctype html><html><head><title>Report</title></head><body>done</body></html>\n", encoding="utf-8")
        budget3 = EvaluationBudget(time.monotonic() + 5)
        with FrozenReadSet(budget3):
            view_ok = project(self.root, definition, budget3, history=[])
        self.assertEqual(view_ok["requirements"][0]["assessment"], "supported")
        self.assertEqual(self._assess_with_zero_disk_io(view_ok)["status"], "complete")

    def test_write_failure_checkpoint_emits_bounded_continuation_hint_and_clears(self) -> None:
        target = self.root / "out/big.html"
        record_write_checkpoint(
            "PostToolUseFailure",
            {"session_id": "s-ckpt", "tool_name": "Write", "cwd": str(self.root), "tool_input": {"file_path": "out/big.html"}, "error": "stream interrupted"},
            home=self.kb,
        )
        hint = continuation_hint({"session_id": "s-ckpt", "cwd": str(self.root), "prompt": "继续"}, home=self.kb)
        self.assertIn("out/big.html", hint)
        self.assertLessEqual(len(hint), 180)
        self.assertEqual(continuation_hint({"session_id": "s-ckpt", "cwd": str(self.root), "prompt": "请帮我分析一下其他模块的架构设计"}, home=self.kb), "")

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("<html>ok</html>", encoding="utf-8")
        self.assertEqual(continuation_hint({"session_id": "s-ckpt", "cwd": str(self.root), "prompt": "继续"}, home=self.kb), "")

    def test_codex_posttooluse_error_and_live_user_prompt_hooks_emit_continuation_hint(self) -> None:
        # Codex PostToolUse with tool_response.isError=True must record checkpoint instead of erasing it
        record_write_checkpoint(
            "PostToolUse",
            {
                "session_id": "s-codex-err",
                "tool_name": "Write",
                "cwd": str(self.root),
                "tool_input": {"file_path": "out/codex_part.html"},
                "tool_response": {"isError": True, "message": "truncated"},
            },
            home=self.kb,
        )
        self.assertIn("out/codex_part.html", continuation_hint({"session_id": "s-codex-err", "cwd": str(self.root), "prompt": "继续"}, home=self.kb))

        # Live hooks/user_prompt_submit.py and Codex user-prompt-submit.py must both emit continuation_hint
        env = {
            **os.environ,
            "HOME": str(self.root),
            "SULDE_HOME": str(self.root / "_sulde"),
            "SULDE_KB_HOME": str(self.kb),
            "CODEX_HOME": str(self.root / "_codex"),
            "SULDE_SOURCE_ROOT": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }
        claude_proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks/user_prompt_submit.py")],
            input=json.dumps({"prompt": "继续", "cwd": str(self.root), "session_id": "s-codex-err"}),
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(claude_proc.returncode, 0, claude_proc.stderr)
        self.assertIn("[Sulde 续接提示]", claude_proc.stdout)
        self.assertIn("out/codex_part.html", claude_proc.stdout)

        codex_proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "integrations/codex/plugins/sulde/scripts/user-prompt-submit.py")],
            input=json.dumps({"prompt": "继续", "cwd": str(self.root), "session_id": "s-codex-err"}),
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(codex_proc.returncode, 0, codex_proc.stderr)
        codex_ctx = json.loads(codex_proc.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[Sulde 续接提示]", codex_ctx)
        self.assertIn("out/codex_part.html", codex_ctx)

    def test_standalone_project_revalidates_missing_deliverable_creation_and_spec_validation(self) -> None:
        # Missing 'path' raises ValueError (not raw KeyError); empty must_contain list rejected
        with self.assertRaises(ValueError):
            _validate_deliverable_spec({"kind": "deliverable_file"})
        with self.assertRaises(ValueError):
            _validate_deliverable_spec({"kind": "deliverable_file", "path": "out/a.html", "must_contain": []})

        # Standalone project() (no FrozenReadSet) must detect missing deliverable created mid-query
        definition = self._definition()
        out_html = self.root / "out/report.html"
        real_project_goals = goal_feedback.project

        def _create_mid_query(*args, **kwargs):
            out_html.parent.mkdir(parents=True, exist_ok=True)
            out_html.write_text("<!doctype html><html><head><title>Report</title></head><body>late</body></html>\n", encoding="utf-8")
            return real_project_goals(*args, **kwargs)

        budget = EvaluationBudget(time.monotonic() + 5)
        with mock.patch.object(goal_feedback, "project", side_effect=_create_mid_query):
            view = project(self.root, definition, budget, history=[])
        self.assertEqual(view["source_consistency"], "changed")
        self.assertEqual(view["requirements"][0]["observations"][0]["validity"], "stale")
        self.assertEqual(view["requirements"][0]["observations"][0]["reason"], "source_changed_during_query")

    def test_clause_sha256_includes_accept_case_outcome_only(self) -> None:
        base_clause = {
            "id": "req-1", "version": "v1", "required": True,
            "scope": "src/a.py", "claim": "check",
            "source": {"path": "docs/spec.md", "sha256": "a" * 64},
        }
        sha_default = task_closeout._clause_sha256(base_clause)
        sha_true = task_closeout._clause_sha256({**base_clause, "accept_case_outcome_only": True})
        sha_false = task_closeout._clause_sha256({**base_clause, "accept_case_outcome_only": False})
        self.assertNotEqual(sha_default, sha_true)
        self.assertNotEqual(sha_true, sha_false)

    def test_mutated_or_deleted_spec_invalidates_deliverable_to_stale_never_complete(self) -> None:
        definition = self._definition()
        out_html = self.root / "out/report.html"
        out_html.parent.mkdir(parents=True)
        out_html.write_text("<!doctype html><html><head><title>Report</title></head><body>done</body></html>\n", encoding="utf-8")

        # 1. Mutated requirement spec -> deliverable observation is stale/unverified, closeout unverified
        self.spec_path.write_text("# Mutated Spec\n", encoding="utf-8")
        for use_frozen in (False, True):
            b = EvaluationBudget(time.monotonic() + 5)
            if use_frozen:
                with FrozenReadSet(b):
                    view = project(self.root, definition, b, history=[])
            else:
                view = project(self.root, definition, b, history=[])
            clause = view["requirements"][0]
            self.assertEqual(clause["observations"][0]["validity"], "stale")
            self.assertEqual(clause["observations"][0]["reason"], "requirement_source_or_version_changed")
            self.assertEqual(clause["assessment"], "unverified")
            self.assertEqual(self._assess_with_zero_disk_io(view)["status"], "unverified")

        # 2. Deleted requirement spec -> deliverable observation is stale/unverified, closeout unverified
        self.spec_path.unlink()
        b_del = EvaluationBudget(time.monotonic() + 5)
        with FrozenReadSet(b_del):
            view_del = project(self.root, definition, b_del, history=[])
        self.assertEqual(view_del["requirements"][0]["observations"][0]["validity"], "stale")
        self.assertEqual(view_del["requirements"][0]["assessment"], "unverified")
        self.assertEqual(self._assess_with_zero_disk_io(view_del)["status"], "unverified")

    def test_deliverable_budget_and_deadline_exhaustion_not_reported_as_missing_deliverable(self) -> None:
        definition = self._definition()
        out_html = self.root / "out/report.html"
        out_html.parent.mkdir(parents=True)
        # Valid deliverable > 8 MiB exceeds default read_bytes budget
        padding = "x" * (8 * 1024 * 1024 + 128)
        out_html.write_text(
            f"<!doctype html><html><head><title>Report</title></head><body>{padding}</body></html>\n",
            encoding="utf-8",
        )
        b_cap = EvaluationBudget(time.monotonic() + 5)
        with self.assertRaisesRegex(ValueError, "budget|deadline"):
            with FrozenReadSet(b_cap):
                project(self.root, definition, b_cap, history=[])
        self.assertEqual(b_cap.reason, "capacity_exhausted")

        # Expired deadline during deliverable read must propagate rather than emit deliverable_missing_or_truncated
        out_html.write_text("<!doctype html><html><head><title>Report</title></head><body>small</body></html>\n", encoding="utf-8")
        b_exp = EvaluationBudget(0, clock=lambda: 1)
        with self.assertRaisesRegex(ValueError, "budget|deadline"):
            project(self.root, definition, b_exp, history=[])
        self.assertEqual(b_exp.reason, "deadline_exhausted")

        # Direct _verify_deliverable_file propagates _BudgetExhausted instead of faking failed deliverable
        spec_check = definition["requirements"][0]["result_checks"][0]
        b_small = EvaluationBudget(time.monotonic() + 5, limits={**DEFAULT_LIMITS, "read_bytes": 10})
        with self.assertRaises(requirement_evidence._BudgetExhausted):
            requirement_evidence._verify_deliverable_file(
                self.root, spec_check, "v1", lambda r, p, **kw: requirement_evidence.read_bytes(r, p, b_small, **kw)
            )


if __name__ == "__main__":
    unittest.main()
