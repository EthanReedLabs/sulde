"""Comprehensive tests for R4A (Codex hook resilience) and R4B (streaming harvest & capture)."""

from __future__ import annotations

from contextlib import closing
import ctypes
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace
import unittest
from unittest import mock

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "integrations" / "codex" / "plugins" / "sulde" / "scripts"
HOST_CAPS = load_module(ROOT / "scripts" / "kb" / "host_capabilities.py", name="host_capabilities")
BRIDGE = load_module(ROOT / "scripts" / "kb" / "codex_hook_bridge.py", name="codex_hook_bridge")
HARVEST = load_module(ROOT / "scripts" / "kb" / "codex-harvest.py", name="sulde_r4_codex_harvest")
MEM_CAPTURE = load_module(ROOT / "hooks" / "lib" / "mem_capture.py", name="sulde_r4_mem_capture")
MEMORY = load_module(ROOT / "tools" / "kb-index" / "memory.py", name="memory")
OBSERVER = load_module(SCRIPTS / "_hook_observer.py", name="sulde_r4_hook_observer")


def _process_rss_bytes() -> int:
    if os.name == "nt":
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        handle = k32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
        return 0
    import resource
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss * (1 if sys.platform == "darwin" else 1024))


def _codex_message_line(text: str, *, role: str = "assistant", ts: str = "2026-11-30T08:00:00Z") -> bytes:
    row = {
        "timestamp": ts,
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "phase": "final_answer",
            "content": [{"type": "output_text" if role == "assistant" else "input_text", "text": text}],
        },
    }
    return (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")


class HostCapabilityCrossPlatformReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-r4a-hc-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.workspace = self.root / "repo"
        self.workspace.mkdir(parents=True, exist_ok=True)

    def test_record_hook_failure_succeeds_and_projects_on_current_platform(self) -> None:
        at = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)
        first = HOST_CAPS.record_hook_failure(
            provider="codex",
            hook_event="PreToolUse",
            stage="bridge",
            error_kind="adapter_nonzero_exit",
            session_id="r4a-sess",
            workspace=self.workspace,
            call_id="call-r4a-1",
            exit_code=7,
            home=self.home,
            now=at,
        )
        second = HOST_CAPS.record_hook_failure(
            provider="codex",
            hook_event="PreToolUse",
            stage="bridge",
            error_kind="adapter_nonzero_exit",
            session_id="r4a-sess",
            workspace=self.workspace,
            call_id="call-r4a-1",
            exit_code=7,
            home=self.home,
            now=at,
        )
        self.assertEqual(first["failure_id"], second["failure_id"])
        self.assertEqual(first["stage"], "bridge")
        self.assertFalse((self.home / "runtime" / "host-provenance.key").exists())
        proj = HOST_CAPS.hook_failure_projection(
            self.home, provider="codex", session_id="r4a-sess", workspace=self.workspace
        )
        self.assertEqual(proj["status"], "observed")
        self.assertEqual(proj["current_lane_total"], 1)

    def test_record_hook_failure_rejects_reparse_point_and_posix_group_world_mode(self) -> None:
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        fake_reparse = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=0, st_file_attributes=reparse_flag)
        with mock.patch.object(Path, "lstat", return_value=fake_reparse):
            with self.assertRaisesRegex(HOST_CAPS.HostCapabilityError, "unsafe"):
                HOST_CAPS.record_hook_failure(
                    provider="codex", hook_event="PreToolUse", stage="bridge",
                    error_kind="unavailable", home=self.home,
                )
            rows, invalid = HOST_CAPS._read_hook_failures(self.home)
            self.assertEqual((rows, invalid), ([], 1))

        fake_posix_wide = SimpleNamespace(st_mode=stat.S_IFDIR | 0o775, st_uid=0, st_file_attributes=0)
        with mock.patch.object(HOST_CAPS.os, "name", "posix"), \
             mock.patch.object(Path, "lstat", return_value=fake_posix_wide):
            with self.assertRaisesRegex(HOST_CAPS.HostCapabilityError, "unsafe"):
                HOST_CAPS.record_hook_failure(
                    provider="codex", hook_event="PreToolUse", stage="bridge",
                    error_kind="unavailable", home=self.home,
                )

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction test")
    def test_record_hook_failure_rejects_real_windows_junction(self) -> None:
        target = self.root / "outside-target"
        target.mkdir()
        receipt_dir = HOST_CAPS.hook_failure_path(self.home)
        receipt_dir.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(receipt_dir), str(target)],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            self.skipTest(f"NTFS junction unavailable: {proc.stderr}")  # sulde:allow-test-change(reason=Windows unprivileged junction fallback)
        self.addCleanup(lambda: os.rmdir(receipt_dir) if os.path.lexists(receipt_dir) else None)
        with self.assertRaisesRegex(HOST_CAPS.HostCapabilityError, "unsafe"):
            HOST_CAPS.record_hook_failure(
                provider="codex", hook_event="PreToolUse", stage="bridge",
                error_kind="unavailable", home=self.home,
            )
        rows, invalid = HOST_CAPS._read_hook_failures(self.home)
        self.assertEqual((rows, invalid), ([], 1))


class CodexHookBridgeResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-r4a-bridge-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.scripts = self.root / "plugin" / "scripts"
        self.scripts.mkdir(parents=True)
        self.adapter = self.scripts / "pre-tool-use.py"
        self.adapter.write_text("# fixture\n", encoding="utf-8")

    def test_in_process_adapter_survives_non_utf8_stdin_surrogate_stdout_and_raw_buffer(self) -> None:
        self.adapter.write_text(
            "import json, sys\n"
            "text = sys.stdin.read()\n"
            "assert '\\ufffd' in text\n"
            "sys.stdout.write(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': 'ok \\udcff'}}, ensure_ascii=False) + '\\n')\n",
            encoding="utf-8",
        )
        raw_bad = b'{"prompt": "gbk \xff\xfe bytes"}'
        completed = BRIDGE._run_codex_adapter_in_process(
            self.adapter, environment=dict(os.environ), input_bytes=raw_bad
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        parsed = json.loads(completed.stdout.decode("utf-8"))
        self.assertEqual(parsed["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(parsed["hookSpecificOutput"]["additionalContext"], "ok ?")

        # Raw buffer write contract remains intact.
        self.adapter.write_text("import sys\nsys.stdout.buffer.write(b'raw-bytes\\n')\n", encoding="utf-8")
        raw_out = BRIDGE._run_codex_adapter_in_process(
            self.adapter, environment=dict(os.environ), input_bytes=b"{}"
        )
        self.assertEqual(raw_out.returncode, 0)
        self.assertEqual(raw_out.stdout, b"raw-bytes\n")

    def test_dispatch_str_stdin_with_lone_surrogate_uses_replace(self) -> None:
        self.adapter.write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch.object(BRIDGE.sys, "stdin", io.StringIO('{"prompt":"bad \udcff"}')), \
             mock.patch.object(BRIDGE.sys, "stdout", out_buf), \
             mock.patch.object(BRIDGE.sys, "stderr", err_buf), \
             mock.patch.object(BRIDGE, "_resolve_codex_hook", return_value=(self.root, self.adapter)):
            rc = BRIDGE._dispatch_codex_hook("pre-tool-use", self.home)
        self.assertEqual(rc, 0)
        self.assertNotIn("UnicodeEncodeError", err_buf.getvalue())
        self.assertNotIn("advisory_unavailable", err_buf.getvalue())

    def test_probe_reports_health_telemetry_read_only(self) -> None:
        class RefuseRead(io.BytesIO):
            def read(self, *args, **kwargs):
                raise AssertionError("probe must not consume stdin")

        def run_probe() -> dict:
            out = io.StringIO()
            with mock.patch.object(BRIDGE.sys, "stdin", io.TextIOWrapper(RefuseRead(b"{}"), encoding="utf-8")), \
                 mock.patch.object(BRIDGE.sys, "stdout", out), \
                 mock.patch.object(BRIDGE, "_resolve_codex_hook", return_value=(self.root, self.adapter)):
                self.assertEqual(BRIDGE._probe_codex_hook("pre-tool-use", self.home), 0)
            return json.loads(out.getvalue())

        without_obs = run_probe()
        self.assertTrue(without_obs["healthy"])
        self.assertEqual(without_obs["event"], "pre-tool-use")
        self.assertEqual(without_obs["platform"], "windows" if os.name == "nt" else "posix")
        self.assertEqual(without_obs["python_executable"], sys.executable)
        self.assertIsInstance(without_obs["dont_write_bytecode"], bool)
        self.assertTrue(without_obs["adapter_exists"])
        self.assertFalse(without_obs["in_process_observer_supported"])
        self.assertFalse((self.home / "runtime" / "host-provenance.key").exists())

        (self.scripts / "_hook_observer.py").write_text("# observer\n", encoding="utf-8")
        with_obs = run_probe()
        self.assertTrue(with_obs["in_process_observer_supported"])

    def test_report_failure_records_receipt_compatibly_and_fails_soft(self) -> None:
        # Backward-compatible 3-arg signature does not write receipt when event is omitted.
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch.object(BRIDGE.sys, "stdout", out_buf), \
             mock.patch.object(BRIDGE.sys, "stderr", err_buf):
            BRIDGE._report_codex_pre_tool_failure(b"{}", self.home, "legacy detail")
        self.assertEqual(out_buf.getvalue(), "")
        self.assertIn("advisory_unavailable (legacy detail)", err_buf.getvalue())
        self.assertFalse(HOST_CAPS.hook_failure_path(self.home).exists())

        # Canonical event writes stage="bridge" receipt; kebab-case is ignored safely.
        payload = json.dumps({"session_id": "s-bridge", "cwd": str(self.root), "tool_use_id": "call-77"}).encode()
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch.object(BRIDGE.sys, "stdout", out_buf), \
             mock.patch.object(BRIDGE.sys, "stderr", err_buf):
            BRIDGE._report_codex_pre_tool_failure(payload, self.home, "bad", event="pre-tool-use")
            self.assertFalse(HOST_CAPS.hook_failure_path(self.home).exists())
            BRIDGE._report_codex_pre_tool_failure(
                payload, self.home, "adapter exit 7", event="PreToolUse", error_kind="adapter_nonzero_exit", exit_code=7
            )
        self.assertEqual(out_buf.getvalue(), "")
        self.assertFalse((self.home / "runtime" / "host-provenance.key").exists())
        receipts = list(HOST_CAPS.hook_failure_path(self.home).glob("*.json"))
        self.assertEqual(len(receipts), 1)
        row = json.loads(receipts[0].read_text(encoding="utf-8"))
        self.assertEqual((row["stage"], row["hook_event"], row["exit_code"], row["error_kind"]),
                         ("bridge", "PreToolUse", 7, "adapter_nonzero_exit"))

        # Unwritable home fails soft to stderr with zero stdout.
        blocked_home = self.root / "not-a-dir"
        blocked_home.write_text("file", encoding="utf-8")
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch.object(BRIDGE.sys, "stdout", out_buf), \
             mock.patch.object(BRIDGE.sys, "stderr", err_buf):
            BRIDGE._report_codex_pre_tool_failure(
                payload, blocked_home, "adapter exit 9", event="PreToolUse", exit_code=9
            )
        self.assertEqual(out_buf.getvalue(), "")
        self.assertIn("hook_failure_receipt_unavailable", err_buf.getvalue())


class RunHookPowerShellResilienceTests(unittest.TestCase):
    def test_run_hook_ps1_static_contract(self) -> None:
        text = (SCRIPTS / "run-hook.ps1").read_text(encoding="utf-8")
        for token in (
            r'venv\Scripts\python.exe',
            r'data\kb\venv\Scripts\python.exe',
            "[IO.FileAttributes]::ReparsePoint",
            r"*\WindowsApps\*",
            " -B ",
            "Remove-Item Env:SULDE_INTENT_GUARDIAN",
            "# sulde-observer-in-process-v1",
            "SULDE_BRIDGE_OWNS_OBSERVATION",
            "--stage bridge",
            "--record-shell-exit",
            "--category nonzero_exit",
        ):
            self.assertIn(token, text)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell runtime tests")
    @unittest.skipIf(os.name == "nt" and bool(os.environ.get("SULDE_ISOLATED_TEST_ROOT")),
                     "MXC denies PowerShell script startup")
    def test_run_hook_ps1_ast_windowsapps_skip_inprocess_legacy_and_reparse(self) -> None:
        system = Path(os.environ.get("SystemRoot", 'C' ':/Windows'))
        ps = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
        # 1. PowerShell AST parse check: zero syntax errors.
        ast_cmd = (
            "$tokens = $null; $errs = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile({str(SCRIPTS / 'run-hook.ps1')!r}, [ref]$tokens, [ref]$errs); "
            "if ($errs.Count -gt 0) { $errs | ForEach-Object { [Console]::Error.WriteLine($_.Message) }; exit 1 }"
        )
        ast_res = subprocess.run(
            [str(ps), "-NoProfile", "-NonInteractive", "-Command", ast_cmd],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, creationflags=0x08000000,
        )
        self.assertEqual(ast_res.returncode, 0, ast_res.stderr)

        with tempfile.TemporaryDirectory(prefix="sulde-r4a-ps1-") as tmp:
            root = Path(tmp).resolve()
            scripts = root / "plugin" / "scripts"
            scripts.mkdir(parents=True)
            for name in ("run-hook.ps1", "_hook_observer.py", "_recovery_defer.py"):
                shutil.copy2(SCRIPTS / name, scripts / name)
            sulde_home = root / "sulde"
            kb_home = sulde_home / "data" / "kb"
            bridge = sulde_home / "bin" / "intent-guardian"
            bridge.parent.mkdir(parents=True)
            # Fake WindowsApps store stub first on PATH (must be skipped!).
            winapps = root / "Microsoft" / "WindowsApps"
            winapps.mkdir(parents=True)
            poison_marker = root / "winapps-invoked"
            for stub in ("python3.cmd", "python.cmd"):
                (winapps / stub).write_text(f"@echo hit > \"{poison_marker}\"\r\n@exit /b 99\r\n", encoding="utf-8")

            base_env = {k: v for k, v in os.environ.items() if not k.startswith("SULDE_")}
            base_env.update(
                SULDE_HOME=str(sulde_home),
                SULDE_KB_HOME=str(kb_home),
                SULDE_INTENT_GUARDIAN="must-be-cleared",
                PATH=os.pathsep.join([str(winapps), str(Path(sys.executable).parent), str(system / "System32")]),
            )

            def invoke(hook: str, payload: dict, env_override: dict | None = None) -> subprocess.CompletedProcess[str]:
                env = dict(base_env)
                if env_override:
                    env.update(env_override)
                return subprocess.run(
                    [str(ps), "-NoProfile", "-NonInteractive", "-File", str(scripts / "run-hook.ps1"), hook],
                    input=json.dumps(payload, ensure_ascii=False),
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    env=env, timeout=20, creationflags=0x08000000,
                )

            # 2. In-process bridge success: checks -B, SULDE_BRIDGE_OWNS_OBSERVATION=1, cleared SULDE_INTENT_GUARDIAN, and WindowsApps skip.
            probe_out = root / "bridge-probe.json"
            bridge.write_text(
                "#!/usr/bin/env python3\n"
                "# sulde-observer-in-process-v1\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                f"Path({str(probe_out)!r}).write_text(json.dumps({{"
                "'dont_write_bytecode': sys.dont_write_bytecode, "
                "'owns_obs': os.environ.get('SULDE_BRIDGE_OWNS_OBSERVATION'), "
                "'guardian_env': os.environ.get('SULDE_INTENT_GUARDIAN'), "
                "'exe': sys.executable, "
                "'argv': sys.argv[1:]"
                "}), encoding='utf-8')\n"
                "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': 'bridge-ok'}}))\n",
                encoding="utf-8",
            )
            res = invoke("pre-tool-use", {"session_id": "ps1-s1", "cwd": str(root), "call_id": "c1", "hook_event_name": "PreToolUse"})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(poison_marker.exists())
            self.assertEqual(json.loads(res.stdout)["hookSpecificOutput"]["additionalContext"], "bridge-ok")
            probed = json.loads(probe_out.read_text(encoding="utf-8"))
            self.assertTrue(probed["dont_write_bytecode"])
            self.assertEqual(probed["owns_obs"], "1")
            self.assertIsNone(probed["guardian_env"])
            self.assertEqual(probed["argv"], ["codex-hook", "pre-tool-use"])
            # Observer was NOT spawned as wrapper on success.
            self.assertEqual(OBSERVER.read_rows(kb_home)["rows"], [])

            # 3. Managed KB venv python.exe preferred over PATH.
            venv_dir = kb_home / "venv"
            mkvenv = subprocess.run(
                [sys.executable, "-B", "-m", "venv", "--without-pip", str(venv_dir)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if mkvenv.returncode == 0 and (venv_dir / "Scripts" / "python.exe").is_file():
                res_venv = invoke("pre-tool-use", {"session_id": "ps1-venv", "cwd": str(root), "call_id": "c-venv", "hook_event_name": "PreToolUse"})
                self.assertEqual(res_venv.returncode, 0, res_venv.stderr)
                probed_venv = json.loads(probe_out.read_text(encoding="utf-8"))
                self.assertEqual(
                    Path(probed_venv["exe"]).resolve(),
                    (venv_dir / "Scripts" / "python.exe").resolve(),
                )

            # 4. In-process bridge nonzero exit: preserves $bridgeExit=73, records via _hook_observer --stage bridge, no retry.
            count_file = root / "fail-count"
            bridge.write_text(
                "#!/usr/bin/env python3\n"
                "# sulde-observer-in-process-v1\n"
                "import sys\nfrom pathlib import Path\n"
                f"p = Path({str(count_file)!r})\n"
                "p.write_text((p.read_text() if p.exists() else '') + 'x')\n"
                "raise SystemExit(73)\n",
                encoding="utf-8",
            )
            fail_res = invoke("pre-tool-use", {"session_id": "ps1-fail", "cwd": str(root), "call_id": "c-fail", "hook_event_name": "PreToolUse"})
            self.assertEqual(fail_res.returncode, 0, fail_res.stderr)
            self.assertEqual(fail_res.stdout.strip(), "")
            self.assertIn("advisory_unavailable", fail_res.stderr)
            self.assertEqual(count_file.read_text(encoding="utf-8"), "x")
            rows = OBSERVER.read_rows(kb_home)["rows"]
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["phase"], rows[0]["exit_code"], rows[0]["error_category"]), ("bridge", 73, "nonzero_exit"))

            # 5. Legacy bridge (without marker) routes through _hook_observer with --stage bridge.
            kb_legacy = root / "kb-legacy"
            bridge.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os\n"
                "assert os.environ.get('SULDE_BRIDGE_OWNS_OBSERVATION') is None\n"
                "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': 'legacy-ok'}}))\n",
                encoding="utf-8",
            )
            leg_res = invoke(
                "pre-tool-use",
                {"session_id": "ps1-leg", "cwd": str(root), "call_id": "c-leg", "hook_event_name": "PreToolUse"},
                env_override={"SULDE_KB_HOME": str(kb_legacy)},
            )
            self.assertEqual(leg_res.returncode, 0, leg_res.stderr)
            self.assertEqual(json.loads(leg_res.stdout)["hookSpecificOutput"]["additionalContext"], "legacy-ok")
            leg_rows = OBSERVER.read_rows(kb_legacy)["rows"]
            self.assertEqual(len(leg_rows), 1)
            self.assertEqual((leg_rows[0]["phase"], leg_rows[0]["error_category"]), ("bridge", "normal"))

            # 6. Directory bridge is rejected with bridge_unavailable.
            bridge.unlink()
            bridge.mkdir()
            dir_res = invoke("pre-tool-use", {"session_id": "ps1-dir", "cwd": str(root), "call_id": "c-dir", "hook_event_name": "PreToolUse"})
            self.assertEqual(dir_res.returncode, 0)
            self.assertEqual(dir_res.stdout.strip(), "")
            self.assertIn("bridge_unavailable", dir_res.stderr)


class CodexHarvestStreamAndCursorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-r4b-harvest-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir()
        self.env_patch = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.source = self.root / "rollout-2026-11-30T08-00-00-00000000-0000-7000-8000-000000000001.jsonl"

    def _run_harvest(self, dry_run: bool = False) -> dict:
        with mock.patch.object(HARVEST, "rollout_files", return_value=[self.source]):
            return HARVEST.run(7, dry_run)

    def test_raw_bytes_skip_world_state_and_non_message_while_counting_corrupt_lines(self) -> None:
        meta = (json.dumps({"timestamp": "2026-11-30T08:00:00Z", "type": "session_meta",
                            "payload": {"id": "sess-skip-1", "cwd": str(self.root / "alpha-proj")}}) + "\n").encode()
        world_state = b'{"timestamp":"2026-11-30T08:00:01Z","type":"world_state","blob":"' + (b"W" * (3_400_000)) + b'"}\n'
        event_msg = b'{"timestamp":"2026-11-30T08:00:02Z","type":"event_msg","payload":{"x":"' + (b"E" * 100_000) + b'"}}\n'
        tool_out = b'{"timestamp":"2026-11-30T08:00:03Z","type":"response_item","payload":{"type":"function_call_output","output":"' + (b"T" * 150_000) + b'"}}\n'
        corrupt = b"{broken complete row}\n"
        msg = _codex_message_line("Real assistant conclusion after massive world_state and tool output.")
        self.source.write_bytes(meta + world_state + event_msg + tool_out + corrupt + msg)

        loads_calls = 0
        real_loads = json.loads

        def spy_loads(*args, **kwargs):
            nonlocal loads_calls
            loads_calls += 1
            return real_loads(*args, **kwargs)

        with mock.patch.object(HARVEST.json, "loads", side_effect=spy_loads):
            entries, last_line, parse_errors = HARVEST.parse_file(self.source, 0)

        self.assertEqual((len(entries), last_line, parse_errors), (1, 6, 1))
        # json.loads only called on meta, corrupt, and msg (NOT on world_state/event_msg/tool_out)!
        self.assertEqual(loads_calls, 3)
        self.assertEqual(entries[0]["project"], "alpha-proj")
        self.assertEqual(json.loads(entries[0]["source"]["ref"])["line"], 6)

    def test_dual_cursor_incremental_seek_preserves_project_truncation_legacy_and_atomic_rollback(self) -> None:
        meta = (json.dumps({"timestamp": "2026-11-30T08:00:00Z", "type": "session_meta",
                            "payload": {"id": "sess-inc-1", "cwd": str(self.root / "omega-proj")}}) + "\n").encode()
        ws = b'{"timestamp":"2026-11-30T08:00:01Z","type":"world_state","blob":"' + (b"Z" * 200_000) + b'"}\n'
        m1 = _codex_message_line("First harvested observation with full context.")
        self.source.write_bytes(meta + ws + m1)

        r1 = self._run_harvest()
        self.assertEqual((r1["new_entries"], r1["parse_errors"], r1["failed_files"]), (1, 0, 0))
        expected_offset = self.source.stat().st_size
        with closing(MEMORY.connect()) as db:
            self.assertEqual(MEMORY.capture_offset(db, f"codex-lines:{self.source}"), 3)
            self.assertEqual(MEMORY.capture_offset(db, f"codex-bytes:{self.source}"), expected_offset)

        # Append line 4; incremental seek must recover project="omega-proj" from header and preserve line=4.
        m2 = _codex_message_line("Second incremental observation after byte seek.")
        with self.source.open("ab") as fh:
            fh.write(m2)
        r2 = self._run_harvest()
        self.assertEqual((r2["new_entries"], r2["parse_errors"], r2["failed_files"]), (1, 0, 0))
        with closing(MEMORY.connect()) as db:
            rows = db.execute("SELECT project, content FROM mem_entries ORDER BY id").fetchall()
            sources = [json.loads(r[0]) for r in db.execute("SELECT source_json FROM mem_entry_sources ORDER BY entry_id").fetchall()]
            self.assertEqual([r["project"] for r in rows], ["omega-proj", "omega-proj"])
            self.assertEqual([json.loads(s["ref"])["line"] for s in sources], [3, 4])
            self.assertEqual(MEMORY.capture_offset(db, f"codex-lines:{self.source}"), 4)
            self.assertEqual(MEMORY.capture_offset(db, f"codex-bytes:{self.source}"), self.source.stat().st_size)

        # Atomic rollback when the second cursor write (codex-bytes:) fails.
        m3 = _codex_message_line("Third observation whose byte cursor write fails atomically.")
        with self.source.open("ab") as fh:
            fh.write(m3)
        orig_set = MEMORY.set_capture_offset

        def fail_byte_cursor(conn, key, value):
            if key.startswith("codex-bytes:"):
                raise sqlite3.OperationalError("injected byte cursor failure")
            return orig_set(conn, key, value)

        with mock.patch.object(MEMORY, "set_capture_offset", side_effect=fail_byte_cursor):
            r_fail = self._run_harvest()
        self.assertEqual(r_fail["failed_files"], 1)
        with closing(MEMORY.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mem_entries").fetchone()[0], 2)
            self.assertEqual(MEMORY.capture_offset(db, f"codex-lines:{self.source}"), 4)

        # Legacy line-only DB migration (codex-lines=4, codex-bytes=0) backfills codex-bytes and keeps line=5.
        with closing(MEMORY.connect()) as db:
            MEMORY.set_capture_offset(db, f"codex-bytes:{self.source}", 0)
            db.commit()
        r_mig = self._run_harvest()
        self.assertEqual((r_mig["new_entries"], r_mig["failed_files"]), (1, 0))
        with closing(MEMORY.connect()) as db:
            self.assertEqual(MEMORY.capture_offset(db, f"codex-lines:{self.source}"), 5)
            self.assertEqual(MEMORY.capture_offset(db, f"codex-bytes:{self.source}"), self.source.stat().st_size)
            last_src = json.loads(db.execute("SELECT source_json FROM mem_entry_sources ORDER BY entry_id DESC LIMIT 1").fetchone()[0])
            self.assertEqual(json.loads(last_src["ref"])["line"], 5)

        # Truncation & non-newline boundary fallback safely rescan from 0.
        m_new = _codex_message_line("Replacement rollout entry after truncation.")
        self.source.write_bytes(meta + m_new)
        r_trunc = self._run_harvest()
        self.assertEqual((r_trunc["new_entries"], r_trunc["failed_files"]), (1, 0))
        with closing(MEMORY.connect()) as db:
            self.assertEqual(MEMORY.capture_offset(db, f"codex-lines:{self.source}"), 2)
            self.assertEqual(MEMORY.capture_offset(db, f"codex-bytes:{self.source}"), self.source.stat().st_size)
        # Corrupt byte offset (not preceded by \n) falls back cleanly.
        entries_bad, lines_bad, errs_bad, off_bad = HARVEST._parse_file_stream(self.source, 2, start_byte=10)
        self.assertEqual((len(entries_bad), lines_bad, errs_bad, off_bad), (1, 2, 0, self.source.stat().st_size))

    def test_50mb_synthetic_rollout_with_3_3mb_world_state_stress_budget(self) -> None:
        meta = (json.dumps({"timestamp": "2026-11-30T08:00:00Z", "type": "session_meta",
                            "payload": {"id": "sess-stress-50mb", "cwd": str(self.root / "stress-proj")}}) + "\n").encode()
        ws_blob = b'{"timestamp":"2026-11-30T08:00:01Z","type":"world_state","state":"' + (b"S" * 3_460_000) + b'"}\n'
        tool_blob = b'{"timestamp":"2026-11-30T08:00:02Z","type":"response_item","payload":{"type":"function_call_output","output":"' + (b"O" * 120_000) + b'"}}\n'
        expected_lines: list[int] = []
        line_no = 0
        with self.source.open("wb") as fh:
            fh.write(meta)
            line_no += 1
            for idx in range(15):
                fh.write(ws_blob)
                line_no += 1
                fh.write(tool_blob)
                line_no += 1
                fh.write(_codex_message_line(f"Stress valid assistant observation #{idx} confirming streaming capture."))
                line_no += 1
                expected_lines.append(line_no)
        file_bytes = self.source.stat().st_size
        self.assertGreaterEqual(file_bytes, 50 * 1024 * 1024)

        rss_before = _process_rss_bytes()
        tracemalloc.start()
        t0 = time.perf_counter()
        entries, last_line, parse_errors, end_byte = HARVEST._parse_file_stream(self.source, 0, start_byte=0)
        elapsed = time.perf_counter() - t0
        _, py_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        rss_after = _process_rss_bytes()
        rss_delta_mb = max(0.0, (rss_after - rss_before) / (1024 * 1024))
        py_peak_mb = py_peak / (1024 * 1024)

        self.assertLess(elapsed, 2.0, f"50MB scan too slow: {elapsed:.3f}s")
        self.assertLess(rss_delta_mb, 64.0, f"RSS delta too high: {rss_delta_mb:.2f} MiB")
        self.assertLess(py_peak_mb, 16.0, f"Python peak alloc too high: {py_peak_mb:.2f} MiB")
        self.assertEqual((len(entries), last_line, parse_errors, end_byte), (15, line_no, 0, file_bytes))
        self.assertTrue(all(e["project"] == "stress-proj" for e in entries))
        self.assertEqual([json.loads(e["source"]["ref"])["line"] for e in entries], expected_lines)

        # Follow-up incremental seek over the 50MB file is O(1) and keeps project.
        with self.source.open("ab") as fh:
            fh.write(_codex_message_line("Incremental tail observation after 50MB rollout."))
        t1 = time.perf_counter()
        inc_entries, inc_line, inc_errs, inc_byte = HARVEST._parse_file_stream(self.source, last_line, start_byte=end_byte)
        inc_elapsed = time.perf_counter() - t1
        self.assertLess(inc_elapsed, 0.5)
        self.assertEqual((len(inc_entries), inc_line, inc_errs, inc_byte), (1, line_no + 1, 0, self.source.stat().st_size))
        self.assertEqual(inc_entries[0]["project"], "stress-proj")


class MemCaptureWorldStateDrainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-r4b-capture-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir()
        self.db_path = MEMORY.initialize(self.home / "memory.db")
        self.transcript = self.root / "rollout-capture.jsonl"

    def test_3_3mb_leading_world_state_does_not_block_capture_or_report_parse_errors(self) -> None:
        ws_3_3mb = b'{"timestamp":"2026-11-30T08:00:00Z","type":"world_state","blob":"' + (b"W" * 3_460_000) + b'"}\n'
        msg1 = _codex_message_line("First visible Codex assistant reply after 3.3MB world_state.")
        msg2 = _codex_message_line("Second visible Codex assistant reply after 3.3MB world_state.")
        self.transcript.write_bytes(ws_3_3mb + msg1 + msg2)

        records, new_offset, parse_errors = MEM_CAPTURE._read_bounded_transcript_lines(self.transcript, 0)
        self.assertEqual((len(records), parse_errors, new_offset), (2, 0, self.transcript.stat().st_size))

        inserted = MEM_CAPTURE.run(
            {
                "client": "codex",
                "session_id": "codex:ws-cap-1",
                "cwd": str(self.root / "demo"),
                "transcript_path": str(self.transcript),
            },
            home=self.home,
        )
        self.assertEqual(inserted, 2)
        with closing(sqlite3.connect(self.db_path)) as db:
            contents = [r[0] for r in db.execute("SELECT content FROM mem_entries ORDER BY id").fetchall()]
        self.assertEqual(len(contents), 2)
        self.assertIn("First visible Codex assistant reply", contents[0])
        health = self.home / "mem-adoption-health.jsonl"
        if health.is_file():
            self.assertNotIn("source_parse_error", health.read_text(encoding="utf-8"))

    def test_cumulative_drain_cap_bounds_multi_world_state_and_unknown_oversized_keeps_error(self) -> None:
        ws_3_3mb = b'{"timestamp":"2026-11-30T08:00:00Z","type":"world_state","blob":"' + (b"M" * 3_460_000) + b'"}\n'
        trailing = _codex_message_line("Real reply after 6 consecutive 3.3MB world_state lines.")
        # 6 * 3.46MB = 20.76MB > 16 MiB MAX_OVERSIZED_DRAIN_BYTES.
        self.transcript.write_bytes((ws_3_3mb * 6) + trailing)

        rec1, off1, err1 = MEM_CAPTURE._read_bounded_transcript_lines(self.transcript, 0)
        self.assertEqual((len(rec1), err1), (0, 0))
        self.assertEqual(off1, len(ws_3_3mb) * 4)
        self.assertLessEqual(off1, MEM_CAPTURE.MAX_OVERSIZED_DRAIN_BYTES)

        rec2, off2, err2 = MEM_CAPTURE._read_bounded_transcript_lines(self.transcript, off1)
        self.assertEqual((len(rec2), err2, off2), (1, 0, self.transcript.stat().st_size))

        # Unrecognized oversized line (> MAX_LINE_BYTES) preserves parse_errors=1 and MAX_SCAN_BYTES stop.
        unknown_big = b'{"type":"unrecognized_blob","data":"' + (b"U" * (MEM_CAPTURE.MAX_LINE_BYTES + 100_000)) + b'"}\n'
        other_path = self.root / "unknown-oversized.jsonl"
        other_path.write_bytes(unknown_big + trailing)
        u_recs, u_off, u_errs = MEM_CAPTURE._read_bounded_transcript_lines(other_path, 0)
        self.assertEqual((len(u_recs), u_errs, u_off), (0, 1, len(unknown_big)))


if __name__ == "__main__":
    unittest.main()
