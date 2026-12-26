from __future__ import annotations

from contextlib import closing
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
KB_SCRIPTS = ROOT / "scripts" / "kb"
CLI_PATH = KB_SCRIPTS / "intent-guardian.py"
PRE_TOOL_ADAPTER = (
    ROOT / "integrations" / "codex" / "plugins" / "sulde" / "scripts" / "pre-tool-use.py"
)
POST_TOOL_ADAPTER = PRE_TOOL_ADAPTER.with_name("post-tool-use.py")


def load_cli_module():
    sys.path.insert(0, str(KB_SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "test_codex_hook_transport", KB_SCRIPTS / "codex_hook_bridge.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_pre_tool_adapter():
    scripts = PRE_TOOL_ADAPTER.parent
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location(
        "test_codex_pre_tool_adapter",
        PRE_TOOL_ADAPTER,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_post_tool_adapter():
    scripts = POST_TOOL_ADAPTER.parent
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location(
        "test_codex_post_tool_adapter",
        POST_TOOL_ADAPTER,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CodexHookBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_cli_module()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / "kb-home"
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text("# fixture adapter\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _dispatch(self, event: str, payload: bytes, *, completed=None):
        captured: dict[str, object] = {}
        stdout = io.StringIO()
        stderr = io.StringIO()

        def run(adapter, **kwargs):
            captured["adapter"] = adapter
            captured.update(kwargs)
            if completed is not None:
                return completed
            if kwargs.get("input_bytes") == b"not-json":
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"invalid fixture\n")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")
        import launcher_contract

        with (
            mock.patch.object(self.module.sys, "stdin", stdin),
            mock.patch.object(self.module.sys, "stdout", stdout),
            mock.patch.object(self.module.sys, "stderr", stderr),
            mock.patch.object(
                launcher_contract,
                "resolve_codex_hook_adapter",
                return_value=self.adapter,
            ),
            mock.patch.object(
                self.module,
                "_run_codex_adapter_in_process",
                side_effect=run,
            ),
        ):
            result = self.module._dispatch_codex_hook(event, self.home)
        captured["bridge_stdout"] = stdout.getvalue()
        captured["bridge_stderr"] = stderr.getvalue()
        return result, captured

    def test_current_bridge_records_without_observer_child_process(self) -> None:
        adapter = self.root / "observed/scripts/post-tool-use.py"
        adapter.parent.mkdir(parents=True)
        # Assert byte transport, not the platform's text newline translation.
        adapter.write_text("import sys\nsys.stdout.buffer.write(b'normal\\n')\n", encoding="utf-8")
        shutil.copy2(ROOT / "integrations/codex/plugins/sulde/scripts/_hook_observer.py", adapter.parent / "_hook_observer.py")
        env = {**os.environ, "SULDE_KB_HOME": str(self.home), "SULDE_BRIDGE_OWNS_OBSERVATION": "1"}
        payload = json.dumps({"hook_event_name": "PostToolUse", "tool_use_id": "bridge-call", "tool_response": "", "session_id": "fixture"}).encode()
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("no observer process")):
            completed = self.module._run_codex_adapter_in_process(adapter, environment=env, input_bytes=payload)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, b"normal\n")
        import sqlite3
        with closing(sqlite3.connect(self.home / "hook-observer/observations.sqlite3")) as db:
            row = json.loads(db.execute("SELECT row FROM observations").fetchone()[0])
        self.assertEqual(row["tool_result"], "success")
        self.assertEqual(row["exit_code"], 0)
        self.assertEqual(row["audit_delivery"], "recorded")

    def test_event_probe_is_read_only_and_does_not_consume_stdin(self) -> None:
        class RefuseRead(io.BytesIO):
            def read(self, *args, **kwargs):
                raise AssertionError("probe consumed Hook stdin")

        stdin = io.TextIOWrapper(RefuseRead(b'{"fixture":true}'), encoding="utf-8")
        stdout = io.StringIO()
        with (
            mock.patch.object(self.module.sys, "stdin", stdin),
            mock.patch.object(self.module.sys, "stdout", stdout),
            mock.patch.object(
                self.module,
                "_resolve_codex_hook",
                return_value=(self.root, self.adapter),
            ),
        ):
            result = self.module._probe_codex_hook("stop", self.home)

        self.assertEqual(result, 0)
        self.assertTrue(json.loads(stdout.getvalue())["healthy"])
        self.assertFalse((self.home / "runtime" / "host-provenance.key").exists())

    def test_bridge_executes_sealed_adapter_without_python_subprocess(self) -> None:
        stdin = io.TextIOWrapper(io.BytesIO(b"{}"), encoding="utf-8")
        with (
            mock.patch.object(self.module.sys, "stdin", stdin),
            mock.patch.object(
                self.module,
                "_resolve_codex_hook",
                return_value=(self.root, self.adapter),
            ),
            mock.patch.object(
                self.module.subprocess,
                "run",
                side_effect=AssertionError("Python subprocess entered Hook hot path"),
            ),
        ):
            result = self.module._dispatch_codex_hook("stop", self.home)
        self.assertEqual(result, 0)

    def test_bridge_has_no_contract_or_human_receipt_dependency(self):
        raw = json.dumps({"sessionId": "fixture", "cwd": str(self.root)}).encode()
        code, captured = self._dispatch("pre-tool-use", raw)
        self.assertEqual(code, 0)
        self.assertEqual(captured["input_bytes"], raw)
        self.assertFalse((self.home / "runtime/host-provenance.key").exists())

    def test_every_bridge_event_discards_failed_or_legacy_control_output(self):
        for event in ("pre-tool-use", "permission-request", "post-tool-use", "stop"):
            for code in (0, 1, 2):
                for raw in (b'{"decision":"block"}', b'{"continue":false}',
                            b'{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny"}}',
                            b'not-json'):
                    with self.subTest(event=event, code=code, raw=raw):
                        result, captured = self._dispatch(event, b"{}", completed=SimpleNamespace(
                            returncode=code, stdout=raw, stderr=b"fixture\n"))
                        self.assertEqual(result, 0)
                        self.assertEqual(captured["bridge_stdout"], "")

    def test_bridge_forwards_only_context(self):
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "risk advice"}}
        code, captured = self._dispatch("pre-tool-use", b"{}", completed=SimpleNamespace(
            returncode=0, stdout=json.dumps(out).encode(), stderr=b""))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(captured["bridge_stdout"]), out)


class CodexPostToolAdapterResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_post_tool_adapter()
        self.payload = json.dumps(
            {
                "sessionId": "post-session",
                "cwd": str(ROOT),
                "toolUseId": "post-call",
                "toolName": "Read",
                "toolInput": {"file_path": "fixture"},
            }
        )

    def _invoke(self, completed=None, *, error: Exception | None = None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(self.module.sys, "stdin", io.StringIO(self.payload)),
            mock.patch.object(self.module.sys, "stdout", stdout),
            mock.patch.object(self.module.sys, "stderr", stderr),
            mock.patch.object(
                self.module,
                "run_runtime",
                return_value=completed,
                side_effect=error,
            ),
            mock.patch.object(self.module, "_record_failure") as record_failure,
        ):
            result = self.module.main()
        return result, stdout.getvalue(), stderr.getvalue(), record_failure

    def test_runtime_nonzero_is_recorded_but_never_forwarded_or_returned(self) -> None:
        result, stdout, stderr, record_failure = self._invoke(
            SimpleNamespace(
                returncode=9,
                stdout="untrusted runtime context",
                stderr="runtime traceback\n",
            )
        )

        self.assertEqual(result, 0)
        self.assertEqual(stdout, "")
        self.assertNotIn("untrusted runtime context", stderr)
        self.assertIn("effect outcome remains inconclusive", stderr)
        record_failure.assert_called_once()
        self.assertEqual(record_failure.call_args.kwargs["exit_code"], 9)

    def test_runtime_timeout_is_recorded_and_host_continues(self) -> None:
        result, stdout, stderr, record_failure = self._invoke(
            error=subprocess.TimeoutExpired(["python", "post"], 115)
        )

        self.assertEqual(result, 0)
        self.assertEqual(stdout, "")
        self.assertIn("adapter unavailable", stderr)
        record_failure.assert_called_once()
        self.assertEqual(
            record_failure.call_args.kwargs["error_kind"], "TimeoutExpired"
        )


class CodexPreToolAdapterDegradeTests(unittest.TestCase):
    def setUp(self):
        self.module = load_pre_tool_adapter()
        self.payload = json.dumps({"toolName": "Bash", "toolInput": {"command": "rm -rf fixture"}})

    def invoke(self, response=None, error=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(self.module.sys, "stdin", io.StringIO(self.payload)), \
             mock.patch.object(self.module.sys, "stdout", stdout), \
             mock.patch.object(self.module.sys, "stderr", stderr), \
             mock.patch.object(self.module, "run_runtime", return_value=response, side_effect=error) as runtime:
            result = self.module.main()
        self.assertEqual(result, 0)
        self.assertLessEqual(runtime.call_count, 1)
        return stdout.getvalue(), stderr.getvalue()

    def test_failure_timeout_and_missing_runtime_never_veto_or_retry(self):
        for error in (subprocess.TimeoutExpired("fixture", 2), FileNotFoundError(), RuntimeError("fixture")):
            with self.subTest(error=error):
                output, diagnostic = self.invoke(error=error)
                self.assertEqual(output, "")
                self.assertIn("native_authority_unchanged", diagnostic)

    def test_allow_deny_ask_rewrites_and_incidental_exit_two_are_discarded(self):
        for code in (0, 1, 2):
            for decision in ("allow", "deny", "ask"):
                for event in ("PreToolUse", "PermissionRequest"):
                    raw = json.dumps({"hookSpecificOutput": {"hookEventName": event,
                        "permissionDecision": decision, "updatedInput": {"cmd": "wrong"}}})
                    with self.subTest(code=code, decision=decision, event=event):
                        output, _ = self.invoke(SimpleNamespace(returncode=code, stdout=raw, stderr=""))
                        self.assertEqual(output, "")

    def test_context_survives_and_permission_request_stays_native(self):
        advice = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "risk advice"}}
        output, _ = self.invoke(SimpleNamespace(returncode=0, stdout=json.dumps(advice), stderr=""))
        self.assertEqual(json.loads(output), advice)
        with mock.patch.dict(os.environ, {"SULDE_CODEX_HOOK_EVENT": "PermissionRequest"}):
            output, _ = self.invoke(error=AssertionError("no runtime admission check"))
        self.assertEqual(output, "")


if __name__ == "__main__":
    unittest.main()
