"""Windows hook byte transport: fake business adapter, real wrapper/firewall."""
from __future__ import annotations

import io
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.test_hook_observer_closure import observer

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "integrations/codex/plugins/sulde/scripts"


class HookChildLaunchTests(unittest.TestCase):
    def test_observer_hides_windows_child_without_changing_posix_session_contract(self):
        args = SimpleNamespace(command=["python.exe", "-c", "pass"], timeout=1,
            hook="sulde:pre-tool-use", stage="adapter", module="unknown", artifact="unknown")
        with mock.patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"{}"))), \
             mock.patch.object(observer, "record", return_value=True), \
             mock.patch.object(subprocess, "Popen", side_effect=FileNotFoundError) as launch:
            self.assertEqual(observer.run(args), 127)
        self.assertEqual(launch.call_args.kwargs.get("creationflags"), 0x08000000 if os.name == "nt" else 0)
        self.assertEqual(launch.call_args.kwargs["start_new_session"], os.name != "nt")


class HookRuntimeUtf8Tests(unittest.TestCase):
    def run_child(self, context, *, ascii_input):
        spec = importlib.util.spec_from_file_location("hook_codec_adapter_common", SCRIPTS / "_adapter_common.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as name:
            script = Path(name) / "child.py"
            script.write_text(
                "import json, sys\nvalue = json.load(sys.stdin)['context']\n"
                "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': value}}, ensure_ascii=False))\n"
                "sys.stderr.write(value)\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"PYTHONUTF8": "0", "PYTHONIOENCODING": "cp936",
                                               "SULDE_CODEX_IN_PROCESS_HOOK": "0"}):
                completed = module.run_runtime(script, input_text=json.dumps({"context": context}, ensure_ascii=ascii_input), timeout=5)
                self.assertEqual(os.environ["PYTHONUTF8"], "0")
                self.assertEqual(os.environ["PYTHONIOENCODING"], "cp936")
            return completed

    def test_runtime_child_advice_uses_utf8_despite_parent_cp936(self):
        context = "风险提示；已有同范围授权无需重复确认；状态正常"
        result = self.run_child(context, ascii_input=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(set(payload), {"hookSpecificOutput"})
        self.assertEqual(payload["hookSpecificOutput"], {"hookEventName": "PreToolUse", "additionalContext": context})
        self.assertEqual(result.stderr, context)

    def test_runtime_child_utf8_input_and_emoji_round_trip(self):
        context = '状态：知识库 340 篇 🙂 路径 D' ':\\项目\\甲'
        result = self.run_child(context, ascii_input=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"], context)
        self.assertEqual(result.stderr, context)


@unittest.skipUnless(os.name == "nt", "Windows PowerShell 5.1 transport")
@unittest.skipIf(os.name == "nt" and bool(os.environ.get("SULDE_ISOLATED_TEST_ROOT")),
                 "MXC denies PowerShell script startup; run the scoped native fixture supplement")
class WindowsHookPowerShellTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.plugin = self.root / "plugin"
        self.scripts = self.plugin / "scripts"
        self.scripts.mkdir(parents=True)
        self.kb = self.root / "kb"
        self.counter = self.root / "fixture-count"
        for name in ("run-hook.ps1", "_hook_observer.py", "_recovery_defer.py"):
            shutil.copy2(SCRIPTS / name, self.scripts / name)
        self.child = (
            "import json, os, sys\nfrom pathlib import Path\n"
            f"counter = Path({str(self.counter)!r})\n"
            "counter.write_text(counter.read_text() + 'x' if counter.exists() else 'x')\n"
            "payload = json.loads(sys.stdin.buffer.read().decode('utf-8'))\n"
            "event = os.environ.get('SULDE_CODEX_HOOK_EVENT') or payload['hook_event_name']\n"
            "out = {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': payload['prompt']}}\n"
            "sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + '\\n').encode('utf-8'))\n"
        )
        for name in ("pre-tool-use.py", "session-start.py", "user-prompt-submit.py", "post-tool-use.py", "stop.py"):
            (self.scripts / name).write_text(self.child, encoding="utf-8")
        self.system = Path(os.environ.get("SystemRoot", 'C' ':/Windows'))
        self.powershell = self.system / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("SULDE_")}
        # The wrapper must establish its own pipe encoding, not inherit the
        # isolated runner's UTF-8 defaults. The real sanitizer uses text stdout.
        self.env.update(SULDE_HOME=str(self.root / "home"), SULDE_KB_HOME=str(self.kb),
                        PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="0", PYTHONIOENCODING="ascii",
                        PATH=str(Path(sys.executable).parent) + os.pathsep + str(self.system / "System32"))

    def invoke(self, hook="session-start", *, prompt="状态：知识库 340 篇；上次刷新 7 分钟前 🙂", event="SessionStart"):
        payload = json.dumps({"session_id": "fixture-session", "cwd": str(self.root), "call_id": "fixture-call",
                              "hook_event_name": event, "prompt": prompt}, ensure_ascii=False).encode("utf-8")
        result = subprocess.run([str(self.powershell), "-NoProfile", "-NonInteractive", "-File",
                                 str(self.scripts / "run-hook.ps1"), hook], input=payload,
                                capture_output=True, env=self.env, timeout=20, creationflags=0x08000000)
        # Native parser/security-manager diagnostics can precede UTF-8 setup.
        diagnostic = result.stderr.decode("utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, diagnostic)
        return result.stdout.decode("utf-8"), diagnostic

    def test_unicode_payload_and_advice_survive_real_powershell_pipeline(self):
        expected = '状态：知识库 340 篇；上次刷新 7 分钟前 🙂\n路径 D' ':\\项目\\甲'
        stdout, stderr = self.invoke(prompt=expected)
        self.assertTrue(stdout.strip(), stderr)
        self.assertEqual(json.loads(stdout)["hookSpecificOutput"]["additionalContext"], expected, stderr)
        self.assertEqual(self.counter.read_text(), "x")
        self.assertNotIn("advisory_unavailable", stderr)
        row, = observer.read_rows(self.kb)["rows"]
        self.assertEqual(row["error_category"], "normal")
        self.assertNotIn(expected, json.dumps(row, ensure_ascii=False))

    def test_permission_request_remains_native_only(self):
        stdout, stderr = self.invoke("permission-request", event="PermissionRequest")
        self.assertEqual(stdout.strip(), "", stderr)
        self.assertEqual(self.counter.read_text(), "x")

    def test_legacy_permission_output_is_discarded_without_replay(self):
        (self.scripts / "pre-tool-use.py").write_text(
            "from pathlib import Path\n"
            f"Path({str(self.counter)!r}).write_text('x')\n"
            "print('{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"allow\"}}')\n",
            encoding="utf-8")
        stdout, stderr = self.invoke("pre-tool-use", event="PreToolUse")
        self.assertEqual(stdout.strip(), "")
        self.assertIn("advisory_output_discarded", stderr)
        self.assertEqual(self.counter.read_text(), "x")


if __name__ == "__main__":
    unittest.main()
