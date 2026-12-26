"""Actual task issue core + advisory/pipe boundary tests; no model invocation."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import guardian_advisory as advisory
import task_issue_delivery as delivery
import task_issues
from managed_advisory import AdvisorySession, monitor


class TaskIssueDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sulde-issue-delivery-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "state"
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.env = {"HOME": str(self.root), "SULDE_HOME": str(self.root / "product"),
                    "SULDE_KB_HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1",
                    "SULDE_SOURCE_ROOT": str(ROOT), "SULDE_ACTIVE_RUNTIME_ROOT": str(ROOT)}
        self.patch_env = patch.dict(os.environ, self.env)
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)
        self.payload = {"client": "codex", "cwd": str(self.workspace), "session_id": "session-a",
                        "task_id": "task-a", "task_version": "revision-1", "call_id": "call-a",
                        "tool_name": "exec_command", "tool_response": {"exit_code": 1}}

    def prepare(self, event="PostToolUse", payload=None):
        return delivery.prepare(event, self.payload if payload is None else payload, home=self.home)

    def rows(self, payload=None):
        target = delivery.target_from_payload(self.payload if payload is None else payload)
        return task_issues.query_issues(self.home, target=target)["issues"]

    def test_normal_pair_is_silent_and_creates_no_store(self):
        normal = {**self.payload, "tool_response": {"exit_code": 0}}
        for event in ("PreToolUse", "PostToolUse", "Stop"):
            self.assertEqual(self.prepare(event, normal)["context"], "")
        self.assertFalse(self.home.exists())

    def test_structured_failure_is_durable_before_delivery_and_not_resolved_by_success(self):
        result = self.prepare()
        self.assertIn("退出码 1", result["context"])
        row = self.rows()[0]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["evidence_status"], "observed")
        self.assertEqual(row["delivery"]["state"], "pending")
        delivery.finish(result)
        row = self.rows()[0]
        self.assertEqual(row["delivery"]["state"], "accepted")
        self.assertEqual(row["status"], "open")
        normal = {**self.payload, "call_id": "call-normal", "tool_response": {"exit_code": 0}}
        self.prepare(payload=normal)
        self.assertEqual(self.rows()[0]["status"], "open")

    def test_nonzero_is_signal_not_a_proven_code_defect(self):
        self.prepare()
        row = self.rows()[0]
        self.assertEqual(row["kind"], "execution_failure")
        self.assertEqual(row["origin"], "unclassified")
        self.assertIn("预期失败尚未验证", row["summary"])
        self.assertEqual(row["source_version"], "module-sha256:" + hashlib.sha256(Path(delivery.__file__).read_bytes()).hexdigest())

    def test_only_structured_result_is_interpreted(self):
        for result in ("exit_code: 1", {"exit_code": True}, {"exit_code": "1"},
                       {"stdout": "error failed exit 1", "exit_code": 0}):
            with self.subTest(result=result):
                self.assertIsNone(delivery.failure_signal("PostToolUse", {"tool_response": result}))
        for result in ({"isError": True}, {"is_error": True}, {"success": False}, {"returncode": 2}):
            self.assertIsNotNone(delivery.failure_signal("PostToolUse", {"tool_response": result}))

    def test_raw_output_commands_and_secrets_are_not_recorded(self):
        self.payload["tool_input"] = {"cmd": "token=private-do-not-record"}
        self.payload["tool_response"]["stderr"] = 'password=private-do-not-record /Us' 'ers/private/config'
        self.prepare()
        raw = (self.home / "life/problems/ledger.sqlite3").read_bytes()
        self.assertNotIn(b"private-do-not-record", raw)
        self.assertNotIn(b'/Us' b'ers/private', raw)

    def test_wrong_session_task_version_and_adapter_receive_nothing(self):
        self.prepare()
        for key, value in (("session_id", "other-session"), ("task_id", "other-task"),
                           ("task_version", "revision-2"), ("client", "other-cli")):
            other = {**self.payload, key: value, "tool_response": {"exit_code": 0}}
            with self.subTest(key=key):
                self.assertEqual(self.prepare("PreToolUse", other)["context"], "")

    def test_missing_task_only_warns_current_callback_and_never_next_prompt(self):
        payload = {k: v for k, v in self.payload.items() if k not in {"task_id", "task_version"}}
        result = self.prepare(payload=payload)
        self.assertIn("未推断任务归属", result["context"])
        delivery.finish(result)
        for event in ("PreToolUse", "UserPromptSubmit", "SessionStart", "Stop"):
            self.assertEqual(self.prepare(event, payload)["context"], "")
        self.assertEqual(len(self.rows(payload)), 1)

    def test_missing_session_is_unbound_and_never_broadcast(self):
        payload = {**self.payload, "session_id": ""}
        result = self.prepare(payload=payload)
        self.assertIn("宿主报告工具调用失败", result["context"])
        self.assertIsNone(result["target"])
        self.assertEqual(result["items"], [])
        self.assertEqual(self.rows(), [])

    def test_duplicate_callback_does_not_recount_or_rewarn(self):
        first = self.prepare()
        delivery.finish(first)
        self.assertEqual(self.prepare()["context"], "")
        self.assertEqual(self.rows()[0]["occurrences"], 1)
        payload = {k: v for k, v in self.payload.items() if k not in {"task_id", "task_version"}}
        first = self.prepare(payload=payload)
        delivery.finish(first)
        self.assertEqual(self.prepare(payload=payload)["context"], "")
        self.assertEqual(self.rows(payload)[0]["occurrences"], 1)

    def test_interrupted_send_is_unknown_and_not_automatically_resent(self):
        first = self.prepare()
        delivery.finish(first, send_failed="broken_pipe")
        self.assertEqual(self.rows()[0]["delivery"]["state"], "unknown")
        self.assertEqual(self.prepare("PreToolUse")["context"], "")
        self.assertEqual(self.prepare("Stop")["context"], "")
        self.assertEqual(self.rows()[0]["status"], "open")

    def test_new_occurrence_is_not_hidden_by_old_delivery(self):
        old = self.prepare()
        delivery.finish(old)
        new = self.prepare(payload={**self.payload, "call_id": "second-failure"})
        self.assertTrue(new["context"])
        self.assertEqual(len(self.rows()), 2)
        self.assertNotEqual(old["items"][0]["issue_id"], new["items"][0]["issue_id"])
        # A stale pending callback cannot confirm the unrelated new occurrence.
        delivery.finish(old)
        latest = next(row for row in self.rows() if row["id"] == new["items"][0]["issue_id"])
        self.assertEqual(latest["delivery"]["state"], "pending")

    def test_received_ack_does_not_nag_each_boundary_or_resolve_issue(self):
        first = self.prepare()
        delivery.finish(first)
        item = first["items"][0]
        task_issues.record_delivery(self.home, target=first["target"], **{
            "issue_id": item["issue_id"], "occurrence_id": item["occurrence_id"]},
            request_id="receiver-own-ack", state="received", transport_scope="caller_reported")
        for event in ("PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit") * 2:
            self.assertEqual(self.prepare(event)["context"], "")
        self.assertEqual(self.rows()[0]["status"], "open")

    def test_current_failure_precedes_bounded_backlog_and_coverage_is_disclosed(self):
        target = delivery.target_from_payload(self.payload)
        old = set()
        for number in range(5):
            item = task_issues.record_issue(self.home, target=target, request_id="old-pending-" + str(number),
                kind="execution_failure", invariant="result_not_verified", summary="Older pending observation")
            old.add(item["issue"]["id"])
        latest = self.prepare(payload={**self.payload, "call_id": "new-current"})
        self.assertEqual(len(latest["items"]), delivery.MAX_ISSUES)
        self.assertNotIn(latest["items"][0]["issue_id"], old)
        self.assertIn(latest["items"][0]["issue_id"], latest["context"])
        self.assertIn("覆盖不完整", latest["context"])
        self.assertLessEqual(len(latest["context"]), delivery.MAX_CONTEXT)

    def test_store_failure_keeps_immediate_warning_without_claiming_recorded(self):
        with patch.object(task_issues, "record_tool_failure", side_effect=OSError("private error")), redirect_stderr(io.StringIO()) as err:
            result = self.prepare()
        self.assertIn("记录未确认", result["context"])
        self.assertEqual(result["items"], [])
        self.assertNotIn("private error", err.getvalue())

    def test_broken_diagnostic_stream_does_not_escape_observation_fallback(self):
        first = self.prepare()
        closed = io.StringIO()
        closed.close()
        class BrokenStderr:
            def write(self, _value):
                raise BrokenPipeError()
        for stream in (closed, BrokenStderr()):
            with self.subTest(stream=type(stream).__name__), patch.object(sys, "stderr", stream):
                with patch.object(task_issues, "record_tool_failure", side_effect=OSError("record failed")):
                    result = self.prepare()
                self.assertEqual(result["status"], "unavailable")
                self.assertFalse(result["business_authority"])
                self.assertIn("记录未确认", result["context"])
                with patch.object(task_issues, "record_delivery", side_effect=OSError("receipt failed")):
                    self.assertIsNone(delivery.finish(first))
        self.assertEqual(self.rows()[0]["delivery"]["state"], "pending")

    def test_hook_output_only_context_and_receipt_follows_actual_write(self):
        with patch.object(advisory, "observe"), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(advisory.run("PostToolUse", self.payload), 0)
        emitted = json.loads(out.getvalue())
        self.assertEqual(set(emitted), {"hookSpecificOutput"})
        self.assertEqual(set(emitted["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
        self.assertEqual(self.rows()[0]["delivery"]["state"], "accepted")
        self.assertEqual(self.rows()[0]["delivery"]["transport_scope"], "runtime_stdout")
        self.assertEqual(self.rows()[0]["status"], "open")

    def test_hook_broken_output_never_claims_delivery(self):
        with patch.object(advisory, "observe"), patch.object(advisory, "emit_context", side_effect=BrokenPipeError()), redirect_stderr(io.StringIO()):
            self.assertEqual(advisory.run("PostToolUse", self.payload), 0)
        self.assertEqual(self.rows()[0]["delivery"]["state"], "unknown")
        self.assertEqual(self.rows()[0]["status"], "open")

    def test_real_hook_process_records_then_restarts_without_cross_session_delivery(self):
        def run(event, payload):
            return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/guardian_advisory.py"), event],
                input=json.dumps(payload), text=True, encoding="utf-8", errors="replace", capture_output=True,
                env=os.environ.copy(), timeout=10)
        result = run("PostToolUse", self.payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("退出码 1", json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])
        other = run("PreToolUse", {**self.payload, "session_id": "other", "tool_input": {"cmd": "pwd"}})
        self.assertEqual(other.returncode, 0, other.stderr)
        self.assertEqual(other.stdout, "")
        stopped = run("Stop", self.payload)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        # Native Codex rejects hookSpecificOutput at Stop. Keep the issue
        # queryable, without claiming a new context delivery at this boundary.
        self.assertEqual(stopped.stdout, "")
        self.assertIn("context_delivery_not_supported", stopped.stderr)
        self.assertEqual(self.rows()[0]["status"], "open")

    def test_actual_native_hook_wrappers_preserve_context_and_transport_scope(self):
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider):
                payload = {**self.payload, "client": provider, "call_id": "native-" + provider,
                           "hook_event_name": "PostToolUse"}
                command = ([sys.executable, "-B", str(ROOT / "integrations/codex/plugins/sulde/scripts/post-tool-use.py")]
                    if provider == "codex" else
                    [sys.executable, "-B", str(ROOT / "hooks/run_hook.py"), "post_tool_use.py"])
                result = subprocess.run(command, input=json.dumps(payload), cwd=self.workspace,
                    env=os.environ.copy(), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("退出码 1", json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])
                row = self.rows(payload)[0]
                self.assertEqual(row["delivery"]["state"], "accepted")
                self.assertEqual(row["delivery"]["transport_scope"], "runtime_stdout")
                self.assertEqual(row["status"], "open")

    def test_outer_adapter_discard_does_not_upgrade_inner_receipt_to_host_delivery(self):
        # Run the real inner process, then inject corruption only at the outer
        # transport boundary. Its sanitizer must drop it without false receipt.
        result = subprocess.run([sys.executable, "-B", str(ROOT / "hooks/post_tool_use.py")],
            input=json.dumps(self.payload), env=os.environ.copy(), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        adapter_dir = ROOT / "integrations/codex/plugins/sulde/scripts"
        sys.path.insert(0, str(adapter_dir))
        self.addCleanup(lambda: sys.path.remove(str(adapter_dir)))
        spec = importlib.util.spec_from_file_location("issue_codex_post", adapter_dir / "post-tool-use.py")
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        broken = subprocess.CompletedProcess(result.args, 0, result.stdout + "invalid", "")
        with patch.object(adapter, "_payload", return_value=self.payload), patch.object(adapter, "run_runtime", return_value=broken), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(adapter.main(), 0)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("advisory_output_discarded", err.getvalue())
        row = self.rows()[0]
        self.assertEqual(row["delivery"]["state"], "accepted")
        self.assertEqual(row["delivery"]["transport_scope"], "runtime_stdout")
        self.assertEqual(row["status"], "open")

    def test_provider_failures_survive_real_stream_monitor_and_legacy_normalization(self):
        from provider_events import normalize_provider_events
        signals = {
            "codex": {"type": "item.completed", "item": {"type": "command_execution", "id": "codex-fail",
                "status": "completed", "exit_code": 7, "aggregated_output": "private-do-not-store"}},
            "claude": {"type": "user", "message": {"content": [{"type": "tool_result",
                "tool_use_id": "claude-fail", "is_error": True, "content": "private-do-not-store"}]}},
            "generic-cli": {"type": "result", "status": "failed", "report": "report.md", "report_sha256": "a" * 64},
        }
        for provider, record in signals.items():
            with self.subTest(provider=provider):
                contract = {"intent_id": "stream-" + provider, "workspace_root": str(self.workspace)}
                normalizer = normalize_provider_events if provider != "generic-cli" else lambda *_a, **_kw: []
                guard = AdvisorySession(self.root / "unused", contract, provider=provider, normalizer=normalizer)
                guard.prepare_issue_input(self.workspace, task_id="stream-task", task_version="v1")
                raw = json.dumps(record)
                actual_provider = provider
                if provider == "generic-cli":
                    raw = json.dumps({"type": "started"}) + "\n" + raw
                    actual_provider = "adapter:cli-jsonl-v1"
                process = subprocess.Popen([sys.executable, "-B", "-c", "import sys; sys.stdin.read(); print(sys.argv[1])", raw],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
                self.addCleanup(lambda proc=process: proc.poll() is None and proc.kill())
                self.addCleanup(process.stdout.close)
                self.addCleanup(process.stderr.close)
                handle = SimpleNamespace(process=process, provider=actual_provider, id="stream-run",
                                         interrupt=lambda _reason: process.terminate())
                with redirect_stderr(io.StringIO()):
                    result = monitor(handle, prompt="observe", events_path=self.root / (provider + ".jsonl"),
                        guardian=guard, timeout=5, heartbeat=SimpleNamespace(publish=lambda *_a, **_kw: None))
                self.assertEqual(result[0], 0)
                row = guard.issue_summary()["issues"][0]
                self.assertEqual(row["kind"], "execution_failure")
                self.assertEqual(row["delivery"]["state"], "pending")
                self.assertNotIn("private-do-not-store", json.dumps(row))
                if provider == "codex":
                    self.assertIn("退出码 7", row["summary"])

    def test_managed_failure_stays_pending_until_a_real_input_boundary(self):
        contract = {"intent_id": "known-managed-task", "workspace_root": str(self.workspace)}
        guard = AdvisorySession(self.root / "unused", contract, provider="other-cli", normalizer=lambda *_a, **_kw: [])
        self.assertEqual(guard.prepare_issue_input(self.workspace, task_id="task-a", task_version="v1"), "")
        with redirect_stderr(io.StringIO()):
            guard.observe({"phase": "completed", "effect": "read", "success": False, "call_id": "failed"})
        row = guard.issue_summary()["issues"][0]
        self.assertEqual(row["delivery"]["state"], "pending")
        message = guard.prepare_issue_input(self.workspace, task_id="task-a", task_version="v1")
        self.assertIn(row["id"], message)
        guard.confirm_issue_input(send_failed="EPIPE")
        self.assertEqual(guard.issue_summary()["issues"][0]["delivery"]["state"], "unknown")
        self.assertEqual(guard.issue_summary()["issues"][0]["status"], "open")

    def test_managed_real_pipe_delivery_is_only_transport_not_resolution(self):
        contract = {"intent_id": "known-managed-task", "workspace_root": str(self.workspace)}
        guard = AdvisorySession(self.root / "unused", contract, provider="generic", normalizer=lambda *_a, **_kw: [])
        guard.prepare_issue_input(self.workspace, task_id="task-a", task_version="v1")
        with redirect_stderr(io.StringIO()):
            guard.observe({"phase": "completed", "effect": "read", "success": False, "call_id": "failed"})
        message = guard.prepare_issue_input(self.workspace, task_id="task-a", task_version="v1")
        capture = self.root / "input.txt"
        process = subprocess.Popen([sys.executable, "-B", "-c",
            "import sys; from pathlib import Path; Path(sys.argv[1]).write_text(sys.stdin.read(), encoding='utf-8')", str(capture)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stderr.close)
        handle = SimpleNamespace(process=process, provider="local-fixture", id="real-pipe",
                                 interrupt=lambda _reason: process.terminate())
        heartbeat = SimpleNamespace(publish=lambda *_args, **_kw: None)
        result = monitor(handle, prompt=message, events_path=self.root / "events.jsonl", guardian=guard,
                         timeout=5, heartbeat=heartbeat, on_input_delivered=guard.confirm_issue_input)
        self.assertEqual(result[0], 0)
        self.assertIn("Sulde 问题提示", capture.read_text(encoding="utf-8"))
        row = guard.issue_summary()["issues"][0]
        self.assertEqual(row["delivery"]["state"], "accepted")
        self.assertEqual(row["delivery"]["transport_scope"], "managed_stdin")
        self.assertEqual(row["status"], "open")

    def test_actual_managed_run_includes_only_frozen_task_issue_in_input(self):
        from tests.test_r3_real_entry_chain import _Chain, load_runtime_module
        from requirement_evidence import workspace_key
        runtime = load_runtime_module()
        chain = _Chain((self.root / "chain").resolve(), mode="wellbehaved")
        args = SimpleNamespace(owned_path=None, task_definition=None, task_id="embed", brief=chain.brief)
        task_bytes, _, _, _, _ = runtime.read_task_authority(args, chain.worktree, self.root,
                                                             brief_origin="local_reuse", test_mode=True)
        contract = runtime.extract_brief_summary(chain.brief, chain.worktree, slug="embed")
        target = task_issues.make_target(adapter="managed:codex", workspace_key=workspace_key(chain.worktree),
            session_id="managed:" + contract["intent_id"], task_id="embed",
            task_version=hashlib.sha256(task_bytes).hexdigest())
        home = chain.state / "test-kb-home"
        issue = task_issues.record_issue(home, target=target, request_id="actual-entry",
            kind="outcome_violation", invariant="preserved_settings", summary="Known settings continuity concern")["issue"]
        other = task_issues.make_target(adapter="managed:codex", workspace_key=workspace_key(chain.worktree),
            session_id="managed:" + contract["intent_id"], task_id="embed", task_version="old-task")
        stale = task_issues.record_issue(home, target=other, request_id="stale-entry",
            kind="outcome_violation", invariant="preserved_settings", summary="Old task concern")["issue"]
        outside = Path(chain.environment()["SULDE_KB_HOME"])
        protected = task_issues.record_issue(outside, target=target, request_id="outside-test-state",
            kind="outcome_violation", invariant="preserved_settings", summary="Outside test scope")["issue"]
        protected_db = outside / "life/problems/ledger.sqlite3"
        before = protected_db.read_bytes()
        completed = chain.run()
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        prompt = chain.captured_prompt()
        self.assertIn(issue["id"], prompt)
        self.assertNotIn(stale["id"], prompt)
        self.assertNotIn(protected["id"], prompt)
        self.assertEqual(before, protected_db.read_bytes())
        summary = json.loads((chain.state / "embed.guardian.json").read_text(encoding="utf-8"))
        row = summary["task_issues"]["issues"][0]
        self.assertEqual(row["id"], issue["id"])
        self.assertEqual(row["delivery"]["state"], "accepted")
        self.assertEqual(row["status"], "open")
        self.assertFalse(summary["authorizing"])
        paths = list((chain.state / "test-kb-home/experience/inbox").glob("*.json"))
        self.assertEqual(len(paths), 1)
        retrospective = json.loads(paths[0].read_text(encoding="utf-8"))
        self.assertEqual(retrospective["record"]["problem_type"], "managed_run_observations")
        self.assertEqual(retrospective["record"]["outcome"], "inconclusive")
        self.assertEqual(retrospective["facts"]["status"], "success")
        self.assertGreater(retrospective["facts"]["findings_count"], 0)

    def test_actual_managed_run_failure_is_recorded_without_changing_result_or_retrying(self):
        from tests.test_r3_real_entry_chain import _Chain
        chain = _Chain((self.root / "failed-chain").resolve(), mode="markerdriven")
        completed = chain.run()
        self.assertNotEqual(completed.returncode, 0)
        summary = json.loads((chain.state / "embed.guardian.json").read_text(encoding="utf-8"))
        row = summary["task_issues"]["issues"][0]
        self.assertIn("退出码 1", row["summary"])
        self.assertEqual(row["delivery"]["state"], "pending")
        self.assertEqual(row["status"], "open")
        self.assertEqual(len(list(chain.state.glob("*.run.jsonl"))), 1)
        self.assertTrue((chain.state / "test-kb-home/life/problems/ledger.sqlite3").is_file())
        self.assertFalse((Path(chain.environment()["SULDE_KB_HOME"]) / "life/problems/ledger.sqlite3").exists())

    def test_actual_managed_success_with_unavailable_issue_view_does_not_claim_no_issue(self):
        from tests.test_r3_real_entry_chain import _Chain
        chain = _Chain((self.root / "unavailable-chain").resolve(), mode="wellbehaved")
        blocked_store = chain.state / "test-kb-home/life/problems/ledger.sqlite3"
        blocked_store.mkdir(parents=True)
        completed = chain.run()
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        summary = json.loads((chain.state / "embed.guardian.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["task_issues"]["status"], "unavailable")
        paths = list((chain.state / "test-kb-home/experience/inbox").glob("*.json"))
        self.assertEqual(len(paths), 1)
        retrospective = json.loads(paths[0].read_text(encoding="utf-8"))
        self.assertEqual(retrospective["record"]["problem_type"], "managed_run_observations")
        self.assertEqual(retrospective["facts"]["status"], "success")
        self.assertEqual(retrospective["record"]["outcome"], "inconclusive")
        self.assertTrue(blocked_store.is_dir())


if __name__ == "__main__":
    unittest.main()
