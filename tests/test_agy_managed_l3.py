"""Phase 3 AGY Managed L3 unit, contract, verdict, retry, and process-tree tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from sulde.advisory import provider_events
from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
KB_DIR = ROOT / "scripts" / "kb"

AGENT_RUNTIME = load_module(KB_DIR / "agent-runtime.py", name="sulde_test_agy_l3_agent_runtime")
DISPATCH_REGISTRY = load_module(KB_DIR / "dispatch_registry.py", name="sulde_test_agy_l3_dispatch")
ENGINEERING_ENTRY = load_module(KB_DIR / "engineering_entry.py", name="sulde_test_agy_l3_eng")
EXECUTION_BACKEND = load_module(KB_DIR / "execution_backend.py", name="sulde_test_agy_l3_backend")
LAUNCH_DESCRIPTION = load_module(KB_DIR / "launch_description.py", name="sulde_test_agy_l3_launch")
MANAGED_ADVISORY = load_module(KB_DIR / "managed_advisory.py", name="sulde_test_agy_l3_advisory")
RUNTIME_PROVIDER = load_module(KB_DIR / "runtime_provider.py", name="sulde_test_agy_l3_provider")
STREAM_VERDICT = load_module(KB_DIR / "stream_verdict.py", name="sulde_test_agy_l3_verdict")
TERMINAL_INVARIANTS = load_module(KB_DIR / "terminal_invariants.py", name="sulde_test_agy_l3_invariants")
USAGE_LEDGER = load_module(KB_DIR / "usage_ledger.py", name="sulde_test_agy_l3_usage")


SAMPLE_REPORT = (
    "## 结果\n"
    "AGY 受管执行完成。\n"
    "✅ 验证通过：`python -B -m unittest tests.test_agy_managed_l3`，exit 0；输出 OK；"
    "candidate_sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa；"
    "execution_binding_sha256=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb；"
    "environment_sha256=cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc；"
    "command_sha256=88d1e4ef3a5e210c702e32c1f294a637fcac036aae538cf3e0500c2c054b49c7；count=1\n"
    "## 过程\n完成隔离修改。\n"
    "## 遇到的问题\n无。\n"
    "## 解决方式\n按边界执行。\n"
    "## 遗留风险与建议\n无。\n"
)


class _DummyHeartbeat:
    def publish(self, *_args, **_kwargs) -> None:
        pass


def _pid_is_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_pid_dead(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while _pid_is_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not _pid_is_alive(pid)


class AgyManagedL3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-agy-l3-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / ".codex-agent"
        self.state.mkdir()

    def _guardian(self, provider: str = "agy"):
        intent_path = self.state / "demo.advisory.intent.json"
        contract = {
            "intent_id": "l3:demo",
            "revision": 1,
            "workspace_root": str(self.root),
            "constraints": {"allowed_paths": ["src/**"]},
        }
        return MANAGED_ADVISORY.AdvisorySession(
            intent_path,
            contract,
            provider=provider,
            normalizer=provider_events.normalize_provider_events,
            issue_home=self.state / "test-kb-home",
        )

    def test_closure1_task_command_sandbox_settings_and_forbidden_flags(self) -> None:
        report = self.state / "demo.last.md"
        forbidden = (
            "--dangerously-skip-permissions", "--remote-agent", "--remote-control",
            "--continue", "-c", "--resume", "-r", "--conversation", "--add-dir",
        )
        for effort in ("low", "medium", "high"):
            cmd = RUNTIME_PROVIDER.task_command(
                "agy", "/usr/bin/agy", worktree=self.root, report=report, effort=effort
            )
            self.assertEqual(cmd[0], "/usr/bin/agy")
            self.assertEqual(cmd[cmd.index("--input-format") + 1], "stream-json")
            self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
            self.assertEqual(cmd[cmd.index("--mode") + 1], "accept-edits")
            self.assertIn("--sandbox", cmd)
            self.assertIn("--disable-slash-commands", cmd)
            self.assertEqual(cmd[cmd.index("--effort") + 1], effort)
            self.assertIn("--print=", cmd)
            for flag in forbidden:
                self.assertNotIn(flag, cmd)
            settings = json.loads(cmd[cmd.index("--settings") + 1])
            self.assertIs(settings["enableTerminalSandbox"], True)
            deny = settings["permissions"]["deny"]
            for pattern in (
                "command(git commit*)", "command(git push*)", "command(git reset --hard*)",
                "command(git clean -f*)", "command(git clean -fd*)", "command(git checkout --*)",
                "command(rm -rf*)", "command(curl*)", "command(wget*)",
                "command(ssh*)", "command(scp*)", "command(rsync*)", "read_url(*)",
            ):
                self.assertIn(pattern, deny)

        self.assertEqual(RUNTIME_PROVIDER.task_transport("agy"), "stream-json")
        self.assertEqual(RUNTIME_PROVIDER.task_transport("claude"), "text")
        self.assertEqual(RUNTIME_PROVIDER.task_transport("codex"), "text")
        with self.assertRaises(RUNTIME_PROVIDER.ProviderError):
            RUNTIME_PROVIDER.task_command(
                "agy", "/usr/bin/agy", worktree=self.root, report=report, effort="max"
            )
        with self.assertRaises(RUNTIME_PROVIDER.ProviderError):
            RUNTIME_PROVIDER.task_command(
                "agy", "/usr/bin/agy", worktree=self.root, report=self.root.parent / "outside.md", effort="medium"
            )

    def test_closure1_report_symlink_and_ancestor_escape_rejected(self) -> None:
        outside_dir = Path(tempfile.mkdtemp(prefix="sulde-agy-outside-"))
        self.addCleanup(lambda: shutil.rmtree(outside_dir, ignore_errors=True))
        outside_target = outside_dir / "escaped.md"
        outside_target.write_bytes(b"outside\n")
        file_link = self.state / "escape-link.md"
        dir_link = self.state / "escape-dir"
        os.symlink(outside_target, file_link)
        os.symlink(outside_dir, dir_link, target_is_directory=True)
        with self.assertRaisesRegex(RUNTIME_PROVIDER.ProviderError, "symlink"):
            RUNTIME_PROVIDER.task_command(
                "agy", "/usr/bin/agy", worktree=self.root, report=file_link, effort="medium"
            )
        with self.assertRaisesRegex(RUNTIME_PROVIDER.ProviderError, "symlink"):
            RUNTIME_PROVIDER.task_command(
                "agy", "/usr/bin/agy", worktree=self.root, report=dir_link / "escaped.md", effort="medium"
            )

    def test_closure1_no_silent_cross_provider_fallback_for_agy(self) -> None:
        which_no_agy = lambda name: f"/fake/{name}" if name in {"claude", "codex"} else None
        with self.assertRaisesRegex(RUNTIME_PROVIDER.ProviderError, "will not fall back"):
            RUNTIME_PROVIDER.select_provider("agy", environment={}, which=which_no_agy)
        with self.assertRaisesRegex(RUNTIME_PROVIDER.ProviderError, "will not fall back"):
            RUNTIME_PROVIDER.resolve_managed_run_provider(
                "agy", environment={"SULDE_AGENT_PROVIDER": "agy"}, which=which_no_agy
            )
        with self.assertRaisesRegex(RUNTIME_PROVIDER.ProviderError, "cross-provider fallback is disabled"):
            RUNTIME_PROVIDER.select_provider(
                environment={"ANTIGRAVITY_CONVERSATION_ID": "conv-xyz"},
                which=which_no_agy,
            )

    def test_closure1_large_prompt_over_32kb_uses_ndjson_stdin_framing(self) -> None:
        capture_path = self.root / "captured_stdin.txt"
        worker_script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "raw = sys.stdin.read()\n"
            f"Path({str(capture_path)!r}).write_text(raw, encoding='utf-8', newline='\\n')\n"
            "frame = json.loads(raw.strip())\n"
            "assert frame['event'] == 'user'\n"
            "assert frame['message']['role'] == 'user'\n"
            "content = frame['message']['content']\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'c-large', 'init': {'permission_mode': 'accept-edits'}}, ensure_ascii=False), flush=True)\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': f'OK:{len(content)}'}}, ensure_ascii=False), flush=True)\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c-large', 'status': 'SUCCESS', 'response': f'OK:{len(content)}'}}, ensure_ascii=False), flush=True)\n"
        )
        large_prompt = "# AGY 大体量任务\n" + ("隔离执行边界测试内容：\"quotes\" & 中文\n" * 1600)
        self.assertGreater(len(large_prompt.encode("utf-8")), 40_000)

        backend = EXECUTION_BACKEND.ExecutionBackend(cleanup_grace=0.5)
        ledger = self.state / "large.run.jsonl"
        events = self.state / "large.events.jsonl"
        handle = backend.start(
            [sys.executable, "-B", "-c", worker_script],
            cwd=self.root,
            ledger_path=ledger,
            provider="agy",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            rc, status, final_msg, err = MANAGED_ADVISORY.monitor(
                handle,
                prompt=large_prompt,
                events_path=events,
                guardian=self._guardian("agy"),
                timeout=15.0,
                heartbeat=_DummyHeartbeat(),
            )
            self.assertIsNone(err)
            self.assertEqual(rc, 0)
            self.assertEqual(status, "running")
            self.assertEqual(final_msg, f"OK:{len(large_prompt)}")
            run_result, settled_msg = AGENT_RUNTIME._settle_provider_result(
                handle,
                provider="agy",
                test_mode=True,
                root=self.root,
                report=self.state / "large.last.md",
                observed_status=status,
                returncode=rc,
                streamed_final_message=final_msg,
                events=events,
            )
            self.assertTrue(run_result.succeeded)
            self.assertEqual(settled_msg, f"OK:{len(large_prompt)}")
        finally:
            cleanup = handle.dispose()
        self.assertTrue(cleanup.quiescent)
        self.assertEqual(cleanup.errors, ())
        captured = capture_path.read_text(encoding="utf-8")
        decoded = json.loads(captured.strip())
        self.assertEqual(decoded["event"], "user")
        self.assertEqual(decoded["message"]["content"], large_prompt)
        # Ensure Claude/Codex stdin stays raw text (zero regression)
        self.assertEqual(STREAM_VERDICT.format_managed_stdin("claude", "raw text"), "raw text")
        self.assertEqual(STREAM_VERDICT.format_managed_stdin("codex", "raw text"), "raw text")

    def test_closure1_plumbing_seams_launch_events_usage_prompt_and_ops(self) -> None:
        desc = LAUNCH_DESCRIPTION.build_launch_description(
            provider="agy",
            provider_source="explicit",
            effort="high",
            report_relative_path=".codex-agent/demo.last.md",
            command_sha256="a" * 64,
            profile_arguments_sha256=None,
            execution_binding_sha256="b" * 64,
            task_id="agy-task-1",
            base_commit="075d43a5",
            report_contract={"schema": "v1", "headings": ["结果"], "evidence_schema": "ev"},
            dependency_checks=[{"name": "provider_executable", "evidence": "resolved"}],
        )
        raw, dig = LAUNCH_DESCRIPTION.launch_description_artifact(desc)
        parsed, parsed_dig = LAUNCH_DESCRIPTION.parse_launch_description_artifact(raw)
        self.assertEqual(parsed["provider"], "agy")
        self.assertEqual(parsed_dig, dig)

        norm_step_tool = provider_events.normalize_provider_events(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-1",
                    "step_index": 4,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "read_file",
                    "tool_info": {"name": "read_file", "parameters": {"Path": "src/a.py"}, "output": "1 lines"},
                },
            },
            provider="agy",
        )
        self.assertEqual(len(norm_step_tool), 1)
        self.assertEqual(norm_step_tool[0]["provider"], "agy")
        self.assertEqual(norm_step_tool[0]["phase"], "completed")
        self.assertEqual(norm_step_tool[0]["target"], "src/a.py")
        self.assertEqual(norm_step_tool[0]["effect"], "read")
        norm_cmd_tool = provider_events.normalize_provider_events(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 5,
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "git push origin main"}},
                },
            },
            provider="agy",
        )
        self.assertEqual(norm_cmd_tool[0]["effect"], "external_write")

        usage_events = self.state / "usage.events.jsonl"
        usage_events.write_bytes(
            (
                json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "agent_response", "usage": {"input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 25}}})
                + "\n"
                + json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": {"input_tokens": 20956, "output_tokens": 42, "cache_read_tokens": 128}}})
                + "\n"
            ).encode("utf-8")
        )
        report = USAGE_LEDGER.scan_usage(
            usage_events, provider="agy", run_id="run-" + "1" * 24, slug="demo"
        )
        self.assertEqual(report["state"], "complete")
        self.assertEqual(report["metrics"]["input_tokens"]["value"], 20956)
        self.assertEqual(report["metrics"]["output_tokens"]["value"], 42)
        self.assertEqual(report["metrics"]["cached_input_tokens"]["value"], 128)

        guide = ENGINEERING_ENTRY.safe_evaluate("query", "describe", {"guide": "operations"})["payload"]["guide"]
        self.assertIn("agy", guide["operations"])
        self.assertEqual(guide["operations"]["agy"]["operations"]["terminal"]["state"], "declared")

        prompt = AGENT_RUNTIME.execution_prompt(
            "# Task\nUpdate module.",
            self.root,
            provider="agy",
            intent_path=self.state / "demo.advisory.intent.json",
            intent_id="l3:demo",
        )
        self.assertIn("严禁 git commit/push", prompt)
        self.assertIn("rm -rf", prompt)
        self.assertIn("隔离 git worktree", prompt)

        resume_file = self.state / "resume.json"
        resume_file.write_bytes(
            json.dumps(
                {
                    "schema": "sulde-intervention-resume-context-v1",
                    "slug": "demo",
                    "interventions": [
                        {
                            "decision": "reprobe_authorized",
                            "intervention_id": "int-" + "a" * 24,
                            "attempt_id": "att-" + "b" * 24,
                            "capability": "tool:run_command",
                            "provider": "agy",
                            "target_sha256": "1" * 64,
                            "evidence_sha256": "2" * 64,
                        }
                    ],
                }
            ).encode("utf-8")
        )
        loaded_resume = AGENT_RUNTIME.load_resume_context(resume_file, self.state, "demo")
        self.assertEqual(loaded_resume["interventions"][0]["provider"], "agy")

        old_argv = sys.argv
        try:
            sys.argv = ["agent-runtime.py", "run", str(self.root), "demo", str(self.state / "brief.md"), "--provider", "agy"]
            parsed_args = AGENT_RUNTIME.parse_args()
            self.assertEqual(parsed_args.provider, "agy")
        finally:
            sys.argv = old_argv

    def test_closure2_verify_agy_stream_json_truthful_verdicts(self) -> None:
        self.assertEqual(
            STREAM_VERDICT.verify_agy_stream_json(self.state / "missing.jsonl", exit_code=0)["reason"],
            "missing_stream_json_events",
        )

        bad_utf8 = self.state / "bad_utf8.jsonl"
        bad_utf8.write_bytes(b"\xff\xfe\x00")
        self.assertTrue(
            STREAM_VERDICT.verify_agy_stream_json(bad_utf8, exit_code=0)["reason"].startswith("unreadable_stream_json:")
        )

        malformed = self.state / "malformed.jsonl"
        malformed.write_bytes(b'{"type":"assistant"}\nnot-json\n{"type":"result","result":"ok"}\n')
        v_mal = STREAM_VERDICT.verify_agy_stream_json(malformed, exit_code=0)
        self.assertFalse(v_mal["ok"])
        self.assertEqual(v_mal["reason"], "malformed_stream_json")
        self.assertEqual(v_mal["malformed_lines"], 1)

        non_obj = self.state / "non_obj.jsonl"
        non_obj.write_bytes(b'[1,2,3]\n{"type":"result","result":"ok"}\n')
        self.assertEqual(STREAM_VERDICT.verify_agy_stream_json(non_obj, exit_code=0)["reason"], "malformed_stream_json")

        no_term = self.state / "no_term.jsonl"
        no_term.write_bytes(b'{"type":"assistant","message":{"content":"partial"}}\n')
        self.assertEqual(STREAM_VERDICT.verify_agy_stream_json(no_term, exit_code=0)["reason"], "missing_terminal_result")

        for name, payload in (
            ("native_error_status", {"event": "result", "result": {"status": "ERROR", "response": "", "error": "boom", "finished_reason": "error"}}),
            ("native_unknown_status", {"event": "result", "result": {"status": "CANCELLED", "response": "partial"}}),
            ("is_error", {"type": "result", "is_error": True, "result": "boom"}),
            ("subtype_error", {"type": "result", "subtype": "error_during_execution", "result": "boom"}),
            ("status_failed", {"type": "result", "status": "failed", "result": "boom"}),
            ("error_field", {"type": "result", "error": "sandbox failure"}),
        ):
            ev = self.state / f"{name}.jsonl"
            ev.write_bytes((json.dumps(payload) + "\n").encode("utf-8"))
            verdict = STREAM_VERDICT.verify_agy_stream_json(ev, exit_code=0)
            self.assertFalse(verdict["ok"], name)
            self.assertEqual(verdict["reason"], "stream_result_is_error", name)

        for name, lines in (
            ("denials_list", [{"event": "result", "result": {"status": "SUCCESS", "response": "done", "permission_denials": [{"tool": "run_command"}]}}]),
            ("result_soft_deny", [{"event": "result", "result": {"status": "SUCCESS", "response": "Permission denied by sandbox"}}]),
            ("text_soft_deny", [{"type": "result", "text": "Cannot proceed without user approval"}]),
            ("delta_soft_deny", [
                {"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "宿主拒绝执行该命令"}},
                {"event": "result", "result": {"status": "SUCCESS", "response": ""}},
            ]),
        ):
            ev = self.state / f"{name}.jsonl"
            ev.write_bytes(("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in lines)).encode("utf-8"))
            verdict = STREAM_VERDICT.verify_agy_stream_json(ev, exit_code=0)
            self.assertFalse(verdict["ok"], name)
            self.assertEqual(verdict["reason"], "permission_soft_deny", name)

        # Standalone error event and earlier error result masked by later benign result MUST fail closed
        for name, lines in (
            ("standalone_error_event", [
                {"event": "error", "error": "tool runtime crash"},
                {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}},
            ]),
            ("earlier_error_result_masked", [
                {"event": "result", "result": {"status": "ERROR", "response": "", "error": "failed turn", "finished_reason": "error"}},
                {"event": "result", "result": {"status": "SUCCESS", "response": "later benign result"}},
            ]),
        ):
            ev = self.state / f"{name}.jsonl"
            ev.write_bytes(("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in lines)).encode("utf-8"))
            verdict = STREAM_VERDICT.verify_agy_stream_json(ev, exit_code=0)
            self.assertFalse(verdict["ok"], name)
            self.assertEqual(verdict["reason"], "stream_result_is_error", name)
            self.assertIsNone(
                STREAM_VERDICT.resolve_agy_report_to_write(ev, final_message="later benign result", observed_status="running"),
                name,
            )

        # Empty result.response: "" MUST NOT mask step_update text_delta fallback
        empty_result_ev = self.state / "empty_result_fallback.jsonl"
        empty_result_ev.write_bytes(
            (
                json.dumps({"event": "init", "conversation_id": "c-empty", "init": {}})
                + "\n"
                + json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "assistant "}})
                + "\n"
                + json.dumps({"event": "step_update", "step_update": {"step_index": 2, "state": "DONE", "step_type": "agent_response", "text_delta": "fallback body"}})
                + "\n"
                + json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}})
                + "\n"
            ).encode("utf-8")
        )
        v_empty = STREAM_VERDICT.verify_agy_stream_json(empty_result_ev, exit_code=0)
        self.assertTrue(v_empty["ok"])
        self.assertEqual(v_empty["final_text"], "assistant fallback body\n")
        self.assertIsNone(
            STREAM_VERDICT.extract_stream_result_text({"event": "result", "result": {"status": "SUCCESS", "response": ""}}, provider="agy")
        )
        self.assertEqual(
            STREAM_VERDICT.resolve_agy_report_to_write(empty_result_ev, final_message="", observed_status="running"),
            "assistant fallback body\n",
        )

        ok_assistant_only = self.state / "ok_assistant.jsonl"
        ok_assistant_only.write_bytes(
            (
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "line1\r\nline2\r\n"}]}})
                + "\n"
                + json.dumps({"type": "result", "status": "success", "is_error": False})
                + "\n"
            ).encode("utf-8")
        )
        v_ok = STREAM_VERDICT.verify_agy_stream_json(ok_assistant_only, exit_code=0)
        self.assertTrue(v_ok["ok"])
        self.assertEqual(v_ok["final_text"], "line1\nline2\n")
        # Interruption statuses MUST never fabricate a report even when events exist
        for interrupted in ("timeout", "paused", "awaiting_human"):
            self.assertIsNone(
                STREAM_VERDICT.resolve_agy_report_to_write(
                    ok_assistant_only, final_message="partial", observed_status=interrupted
                ),
                interrupted,
            )
        self.assertEqual(
            STREAM_VERDICT.resolve_agy_report_to_write(
                ok_assistant_only, final_message="", observed_status="running"
            ),
            "line1\nline2\n",
        )
        self.assertIsNone(
            STREAM_VERDICT.resolve_agy_report_to_write(
                malformed, final_message="should not fabricate", observed_status="running"
            )
        )

    def test_closure2_settle_provider_result_and_dispatch_retry_ceiling(self) -> None:
        backend = EXECUTION_BACKEND.ExecutionBackend(cleanup_grace=0.5)
        cases = [
            ("valid_native", [json.dumps({"event": "init", "conversation_id": "c-ok", "init": {}}), json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": SAMPLE_REPORT}})], True, "completed"),
            ("empty_response_delta_fallback", [json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": SAMPLE_REPORT}}), json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}})], True, "completed"),
            ("native_error", [json.dumps({"event": "result", "result": {"status": "ERROR", "response": "", "error": "failed", "finished_reason": "error"}})], False, "error"),
            ("soft_deny", [json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "approval required to write"}})], False, "error"),
            ("malformed", ['{"event":"init"}', "BROKEN-JSON", '{"event":"result","result":{"status":"SUCCESS","response":"ok"}}'], False, "error"),
            ("missing_terminal", ['{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"partial"}}'], False, "error"),
        ]
        for name, stdout_lines, expect_ok, expect_stop in cases:
            with self.subTest(case=name):
                ledger = self.state / f"{name}.run.jsonl"
                events = self.state / f"{name}.events.jsonl"
                report = self.state / f"{name}.last.md"
                script = (
                    "import sys\n"
                    "sys.stdin.read()\n"
                    f"for line in {stdout_lines!r}: print(line, flush=True)\n"
                )
                handle = backend.start(
                    [sys.executable, "-B", "-c", script],
                    cwd=self.root,
                    ledger_path=ledger,
                    provider="agy",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                try:
                    rc, status, streamed_msg, _ = MANAGED_ADVISORY.monitor(
                        handle,
                        prompt="run task",
                        events_path=events,
                        guardian=self._guardian("agy"),
                        timeout=10.0,
                        heartbeat=_DummyHeartbeat(),
                    )
                    self.assertEqual(rc, 0)
                    run_result, final_msg = AGENT_RUNTIME._settle_provider_result(
                        handle,
                        provider="agy",
                        test_mode=True,
                        root=self.root,
                        report=report,
                        observed_status=status,
                        returncode=rc,
                        streamed_final_message=streamed_msg,
                        events=events,
                    )
                finally:
                    cleanup = handle.dispose()
                self.assertTrue(cleanup.quiescent)
                self.assertEqual(run_result.succeeded, expect_ok)
                self.assertEqual(run_result.stop_reason, expect_stop)
                proj = EXECUTION_BACKEND.replay_run_ledger(ledger)
                self.assertEqual(proj.publishable, expect_ok)
                extracted = STREAM_VERDICT.extract_provider_report_text("agy", events, final_msg)
                if expect_ok:
                    self.assertIn("## 结果", extracted)
                    self.assertNotIn("\r", extracted)
                elif name in {"malformed", "missing_terminal"}:
                    self.assertEqual(extracted, "")

        # events=None MUST fail closed for AGY in _settle_provider_result (never silently bypass)
        ledger_none = self.state / "events_none.run.jsonl"
        handle_none = backend.start(
            [sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
            cwd=self.root,
            ledger_path=ledger_none,
            provider="agy",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            handle_none.process.stdin.close()
            self.assertEqual(handle_none.process.wait(timeout=5), 0)
            res_none, _ = AGENT_RUNTIME._settle_provider_result(
                handle_none,
                provider="agy",
                test_mode=True,
                root=self.root,
                report=self.state / "events_none.last.md",
                observed_status="running",
                returncode=0,
                streamed_final_message="forged",
                events=None,
            )
            self.assertFalse(res_none.succeeded)
            self.assertEqual(res_none.stop_reason, "error")
        finally:
            handle_none.dispose()
        self.assertFalse(EXECUTION_BACKEND.replay_run_ledger(ledger_none).publishable)

        # Verify dispatch_registry rejects false success & enforces max_outer_attempts ceiling on AGY soft-denies
        reg = self.state / "agy.dispatch.jsonl"
        req_id = "req-" + "a" * 24
        req_sha = "d" * 64
        seg1 = DISPATCH_REGISTRY.open_request(reg, request_id=req_id, request_sha256=req_sha, slug="agy-demo")
        run1 = "run-" + "1" * 24
        DISPATCH_REGISTRY.record_launched(reg, request_id=req_id, attempt=1, run_id=run1)
        DISPATCH_REGISTRY.record_closed(
            reg, request_id=req_id, attempt=1, run_id=run1,
            outcome="terminal", stop_reason="error", task_status="failed", returncode=0,
        )
        dup = DISPATCH_REGISTRY.open_request(reg, request_id=req_id, request_sha256=req_sha, slug="agy-demo")
        self.assertFalse(dup["created"])
        self.assertEqual(dup["task_status"], "failed")
        self.assertEqual(dup["stop_reason"], "error")

        op2 = "req-" + "2" * 24
        seg2 = DISPATCH_REGISTRY.open_retry(
            reg, retry_op_id=op2, request_id=req_id, request_sha256=req_sha,
            slug="agy-demo", from_run_id=run1, max_outer_attempts=2,
        )
        self.assertEqual(seg2["attempt"], 2)
        run2 = "run-" + "2" * 24
        DISPATCH_REGISTRY.record_launched(reg, request_id=req_id, attempt=2, run_id=run2)
        DISPATCH_REGISTRY.record_closed(
            reg, request_id=req_id, attempt=2, run_id=run2,
            outcome="terminal", stop_reason="error", task_status="failed", returncode=0,
        )
        with self.assertRaisesRegex(DISPATCH_REGISTRY.DispatchRegistryError, "outer retry ceiling"):
            DISPATCH_REGISTRY.open_retry(
                reg, retry_op_id="req-" + "3" * 24, request_id=req_id, request_sha256=req_sha,
                slug="agy-demo", from_run_id=run2, max_outer_attempts=2,
            )
        self.assertFalse(DISPATCH_REGISTRY.retryable("awaiting_human"))

    def test_closure3_process_tree_termination_and_quiescence_timeout_and_orphan(self) -> None:
        backend = EXECUTION_BACKEND.ExecutionBackend(cleanup_grace=0.5)
        expected_scope = "windows-job" if os.name == "nt" else "posix-process-group"

        # Case A: timeout kills BOTH child and grandchild sleeper with verified quiescence and zero orphans
        pid_file_a = self.root / "pids_timeout.json"
        child_script_a = (
            "import json, os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "sys.stdin.read()\n"
            "gc = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'])\n"
            f"Path({str(pid_file_a)!r}).write_text(json.dumps({{'child': os.getpid(), 'grandchild': gc.pid}}), encoding='utf-8')\n"
            "print(json.dumps({'type': 'system', 'child_pid': os.getpid(), 'grandchild_pid': gc.pid}), flush=True)\n"
            "time.sleep(60)\n"
        )
        ledger_a = self.state / "tree_timeout.run.jsonl"
        events_a = self.state / "tree_timeout.events.jsonl"
        handle_a = backend.start(
            [sys.executable, "-B", "-c", child_script_a],
            cwd=self.root,
            ledger_path=ledger_a,
            provider="agy",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            rc, status, _msg, _err = MANAGED_ADVISORY.monitor(
                handle_a,
                prompt="sleep forever",
                events_path=events_a,
                guardian=self._guardian("agy"),
                timeout=1.2,
                heartbeat=_DummyHeartbeat(),
            )
            self.assertEqual(status, "timeout")
            res_a = handle_a.settle(stop_reason="timeout", output="")
            self.assertFalse(res_a.succeeded)
            cleanup_a1 = handle_a.dispose()
            cleanup_a2 = handle_a.dispose()
        finally:
            handle_a.dispose()

        self.assertTrue(cleanup_a1.quiescent)
        self.assertEqual(cleanup_a1.errors, ())
        self.assertFalse(cleanup_a1.idempotent)
        self.assertEqual(cleanup_a1.tree_scope, expected_scope)
        self.assertTrue(cleanup_a2.idempotent)
        self.assertTrue(pid_file_a.is_file(), "child did not spawn grandchild before timeout")
        pids_a = json.loads(pid_file_a.read_text(encoding="utf-8"))
        self.assertTrue(_wait_pid_dead(pids_a["child"]), f"child PID {pids_a['child']} survived dispose")
        self.assertTrue(_wait_pid_dead(pids_a["grandchild"]), f"grandchild PID {pids_a['grandchild']} survived dispose")
        proj_a = EXECUTION_BACKEND.replay_run_ledger(ledger_a)
        self.assertTrue(proj_a.terminal)
        self.assertFalse(proj_a.publishable)
        self.assertTrue(proj_a.interrupted)

        # Case B: exit-0 leader leaves an orphan grandchild; dispose() MUST terminate the grandchild and prove quiescence
        pid_file_b = self.root / "pids_orphan.json"
        child_script_b = (
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            "sys.stdin.read()\n"
            "gc = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"Path({str(pid_file_b)!r}).write_text(json.dumps({{'child': os.getpid(), 'grandchild': gc.pid}}), encoding='utf-8')\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}), flush=True)\n"
        )
        ledger_b = self.state / "tree_orphan.run.jsonl"
        events_b = self.state / "tree_orphan.events.jsonl"
        handle_b = backend.start(
            [sys.executable, "-B", "-c", child_script_b],
            cwd=self.root,
            ledger_path=ledger_b,
            provider="agy",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            rc_b, status_b, msg_b, _ = MANAGED_ADVISORY.monitor(
                handle_b,
                prompt="spawn orphan and exit 0",
                events_path=events_b,
                guardian=self._guardian("agy"),
                timeout=10.0,
                heartbeat=_DummyHeartbeat(),
            )
            self.assertEqual(rc_b, 0)
            self.assertEqual(status_b, "running")
            res_b, _ = AGENT_RUNTIME._settle_provider_result(
                handle_b,
                provider="agy",
                test_mode=True,
                root=self.root,
                report=self.state / "orphan.last.md",
                observed_status=status_b,
                returncode=rc_b,
                streamed_final_message=msg_b,
                events=events_b,
            )
            self.assertTrue(res_b.succeeded)
            cleanup_b = handle_b.dispose()
        finally:
            handle_b.dispose()

        self.assertTrue(cleanup_b.quiescent)
        self.assertEqual(cleanup_b.errors, ())
        self.assertEqual(cleanup_b.tree_scope, expected_scope)
        pids_b = json.loads(pid_file_b.read_text(encoding="utf-8"))
        self.assertTrue(_wait_pid_dead(pids_b["grandchild"]), f"orphan grandchild PID {pids_b['grandchild']} survived dispose")

        guardian_ok = {
            "schema": "sulde-managed-advisory-summary-v1",
            "authorizing": False,
            "legacy_state_consulted": False,
            "integrity_breaches": 0,
            "execution": {
                "run_id": res_b.run_id,
                "returncode": 0,
                "stop_reason": "completed",
                "cleanup_quiescent": True,
                "cleanup_error_count": 0,
            },
        }
        self.assertEqual(TERMINAL_INVARIANTS.terminal_invariant_failures(guardian_ok, ledger_b), [])
        guardian_bad = {
            **guardian_ok,
            "execution": {**guardian_ok["execution"], "run_id": res_a.run_id, "stop_reason": "timeout"},
        }
        self.assertTrue(TERMINAL_INVARIANTS.terminal_invariant_failures(guardian_bad, ledger_a))


if __name__ == "__main__":
    unittest.main()
