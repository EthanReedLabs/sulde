from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import runpy
import selectors
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import venv


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts" / "kb" / "kb-mcp"
STATUS = ROOT / "scripts" / "kb" / "sulde-status.py"


def create_venv(home: Path) -> Path:
    venv.EnvBuilder(with_pip=False).create(home / "venv")
    return (
        home / "venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else home / "venv" / "bin" / "python"
    )


def minimal_environment(home: Path) -> dict[str, str]:
    empty_path = home / "empty-path"
    empty_path.mkdir(exist_ok=True)
    environment = {
        "PATH": str(empty_path),
        "PYTHONDONTWRITEBYTECODE": "1",
        "SULDE_KB_HOME": str(home),
    }
    for name in ("SYSTEMROOT", "WINDIR", "USERPROFILE", "HOME", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            environment[name] = value
    return environment


class KbMcpEntryTests(unittest.TestCase):
    def test_windows_launch_moves_cwd_before_waiting_and_preserves_child_failure(self):
        namespace = runpy.run_path(str(ENTRY))
        python, target, directory = Path(sys.executable), ROOT / 'fixture.py', ROOT
        events = []
        result = subprocess.CompletedProcess([], 7)
        with mock.patch.object(namespace['os'], 'name', 'nt'), \
             mock.patch.object(namespace['os'], 'chdir', side_effect=lambda _path: events.append('cwd')), \
             mock.patch.object(namespace['subprocess'], 'run', side_effect=lambda *a, **k: events.append('child') or result):
            self.assertEqual(namespace['launch'](python, target, [], {}, directory), 7)
        self.assertEqual(events, ['cwd', 'child'])

    def test_explicit_stable_route_missing_launcher_does_not_fall_back_to_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            result = subprocess.run([sys.executable, '-B', str(ENTRY), '--stable'],
                input='', capture_output=True, text=True, encoding='utf-8', errors='replace',
                env={**minimal_environment(home), 'SULDE_HOME': str(home), 'SULDE_LAUNCHER_HOME': ''}, timeout=8)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, '')
            self.assertIn('stable launcher unavailable', result.stderr)
            self.assertFalse((home / 'kb.db').exists())

    def test_normal_initialize_preserves_observation_but_explicit_independent_mode_does_not(self):
        server = runpy.run_path(str(ROOT / "tools/kb-mcp/server.py"))
        observe = mock.Mock()
        with mock.patch.dict(server["dispatch"].__globals__, {"_observe_initialize": observe}):
            with mock.patch.dict(os.environ, {"SULDE_MCP_OBSERVE_INITIALIZE": "1"}):
                server["dispatch"]({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, {})
            with mock.patch.dict(os.environ, {"SULDE_MCP_OBSERVE_INITIALIZE": "0"}):
                server["dispatch"]({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, {})
        self.assertEqual(observe.call_count, 1)

    def test_public_candidate_actual_requests_follow_handshake(self):
        import ast
        source = ROOT / "scripts/release/verify_public_harness_candidate.py"
        if source.is_file():
            tree = ast.parse(source.read_text(encoding="utf-8"))
            requests = next(ast.literal_eval(node.value) for node in ast.walk(tree)
                            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "requests" for t in node.targets))
        else:
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "synthetic-public-probe", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "kb_search", "arguments": {"query": "synthetic empty corpus"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "memory_search", "arguments": {"query": "synthetic empty memory"}}},
            ]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            result = subprocess.run([sys.executable, "-B", str(ROOT / "tools/kb-mcp/server.py")],
                input="".join(json.dumps(row) + "\n" for row in requests),
                env=minimal_environment(home), capture_output=True, text=True,
                encoding="utf-8", errors="replace", check=False, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([row["id"] for row in rows], [1, 2, 3, 4])
        self.assertTrue(all("result" in row and "error" not in row for row in rows), result.stdout)

    def test_search_uses_persistent_in_process_backend_without_cli_spawn(self) -> None:
        server = runpy.run_path(str(ROOT / "tools" / "kb-mcp" / "server.py"))
        calls: list[tuple[str, int]] = []
        backend = SimpleNamespace(
            search_results=lambda query, **kwargs: calls.append(
                (query, kwargs["limit"])
            ) or [{"doc_id": "fixture"}]
        )
        globals_dict = server["kb_search"].__globals__
        with (
            mock.patch.dict(globals_dict, {"_direct_runtime": lambda _name: backend}),
            mock.patch.object(
                server["kb_cli"],
                "run_cli",
                side_effect=AssertionError("MCP search spawned the CLI backend"),
            ),
        ):
            first = server["kb_search"]({"query": "first", "top_k": 3})
            second = server["kb_search"]({"query": "second", "top_k": 4})
        self.assertEqual(calls, [("first", 3), ("second", 4)])
        self.assertFalse(first.get("isError", False))
        self.assertFalse(second.get("isError", False))

    def test_explicit_force_cli_preserves_recovery_fallback(self) -> None:
        server = runpy.run_path(str(ROOT / "tools" / "kb-mcp" / "server.py"))
        backend = SimpleNamespace(
            search_results=mock.Mock(side_effect=AssertionError("direct backend used"))
        )
        result = SimpleNamespace(
            ok=True,
            stdout='[{"doc_id":"fallback"}]',
            stderr="",
            detail="",
            status="ok",
            returncode=0,
        )
        globals_dict = server["kb_search"].__globals__
        with (
            mock.patch.dict(os.environ, {"SULDE_MCP_FORCE_CLI": "1"}),
            mock.patch.dict(globals_dict, {"_direct_runtime": lambda _name: backend}),
            mock.patch.object(server["kb_cli"], "run_cli", return_value=result) as run_cli,
        ):
            response = server["kb_search"]({"query": "fallback"})
        run_cli.assert_called_once()
        backend.search_results.assert_not_called()
        self.assertEqual(
            json.loads(response["content"][0]["text"])[0]["doc_id"],
            "fallback",
        )

    def test_kb_status_reads_bounded_snapshot_without_deep_subprocess(self) -> None:
        server = runpy.run_path(str(ROOT / "tools" / "kb-mcp" / "server.py"))
        snapshots = runpy.run_path(str(ROOT / "scripts" / "kb" / "sulde_status_snapshot.py"))
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "kb-home"
            self.assertTrue(
                snapshots["write_snapshot"](
                    home,
                    line="sulde \033[31m●\033[0m 交互未就绪:pre_execution_safety_clear",
                    healthy=False,
                )
            )
            with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(home)}), mock.patch.object(
                server["subprocess"], "run", side_effect=AssertionError("deep scan")
            ):
                result = server["kb_status"]({})

        self.assertIsNot(result.get("isError"), True)
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["schema"], "sulde-kb-status-readiness-v1")
        self.assertEqual(payload["authority"], "bounded_background_status_snapshot")
        self.assertEqual(payload["snapshot_status"], "fresh")
        self.assertEqual(payload["status"], "degraded")
        self.assertFalse(payload["ok"])

    def test_child_processes_use_the_kb_venv_interpreter(self) -> None:
        namespace = runpy.run_path(str(ENTRY))
        home = Path("fixture-kb-home")
        python = home / "venv" / (
            "Scripts/python.exe" if os.name == "nt" else "bin/python"
        )

        class ExecCalled(Exception):
            pass

        cases = (
            (["--status"], STATUS, ["--json"], False),
            ([], ROOT / "tools" / "kb-mcp" / "server.py", [], True),
        )
        for arguments, target, target_arguments, unbuffered in cases:
            patches = (
                mock.patch.object(
                    namespace["os"], "execve", side_effect=ExecCalled
                )
                if os.name != "nt"
                else mock.patch.object(
                    namespace["subprocess"],
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                )
            )
            with self.subTest(arguments=arguments), mock.patch.dict(
                os.environ, {"SULDE_KB_HOME": str(home)}
            ), mock.patch.object(
                namespace["kb_cli"], "resolve_venv_python", return_value=python
            ), mock.patch.object(namespace["os"], "chdir") as change_cwd, patches as execute:
                if os.name != "nt":
                    with self.assertRaises(ExecCalled):
                        namespace["main"](arguments)
                else:
                    self.assertEqual(namespace["main"](arguments), 0)

            if os.name != "nt":
                executable, command, environment = execute.call_args.args
                self.assertEqual(executable, str(python.absolute() if unbuffered else python))
            else:
                command = execute.call_args.args[0]
                environment = execute.call_args.kwargs["env"]
                self.assertIs(execute.call_args.kwargs["check"], False)
            self.assertEqual(command, [str(python.absolute() if unbuffered else python), str(target), *target_arguments])
            self.assertEqual(environment.get("PYTHONUNBUFFERED") == "1", unbuffered)
            if unbuffered:
                change_cwd.assert_called_once_with(ROOT)
            else:
                change_cwd.assert_not_called()

    def test_print_home_preserves_output_and_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "kb-home"
            home.mkdir()
            completed = subprocess.run(
                [sys.executable, str(ENTRY), "--print-home"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=minimal_environment(home),
                timeout=20,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stdout, f"{home}\n")
            self.assertEqual(completed.stderr, "")

    def test_status_matches_direct_venv_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "kb-home"
            home.mkdir()
            python = create_venv(home)
            environment = minimal_environment(home)

            via_entry = subprocess.run(
                [sys.executable, str(ENTRY), "--status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=environment,
                timeout=20,
                check=False,
            )
            direct = subprocess.run(
                [str(python), str(STATUS), "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=environment,
                timeout=20,
                check=False,
            )

            self.assertEqual(via_entry.returncode, direct.returncode, via_entry.stderr)
            via_status = json.loads(via_entry.stdout)
            direct_status = json.loads(direct.stdout)
            self.assertIn("checked_at", via_status)
            self.assertIn("checked_at", direct_status)
            via_status.pop("checked_at")
            direct_status.pop("checked_at")
            # Each independent collection has its own timestamp; compare every
            # factual field while checking the observation clock separately.
            via_collected = via_status["health_domains"]["synchronization"].pop("collected_at")
            direct_collected = direct_status["health_domains"]["synchronization"].pop("collected_at")
            self.assertRegex(via_collected, r"^\d{4}-\d{2}-\d{2}T")
            self.assertRegex(direct_collected, r"^\d{4}-\d{2}-\d{2}T")
            self.assertLessEqual(via_collected, direct_collected)
            if isinstance(via_status.get("memory_freshness"), dict) and "checked_at" in via_status["memory_freshness"]:
                via_mf_ts = via_status["memory_freshness"].pop("checked_at")
                direct_mf_ts = direct_status["memory_freshness"].pop("checked_at")
                self.assertRegex(via_mf_ts, r"^\d{4}-\d{2}-\d{2}T")
                self.assertLessEqual(via_mf_ts, direct_mf_ts)
            self.assertEqual(via_status, direct_status)
            self.assertEqual(via_entry.stderr, direct.stderr)

    def test_minimal_environment_completes_initialize_handshake(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "kb-home"
            home.mkdir()
            python = create_venv(home)
            request = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                },
                separators=(",", ":"),
            )
            completed = subprocess.run(
                [str(python), str(ENTRY)],
                input=request + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=minimal_environment(home),
                timeout=20,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            response = json.loads(completed.stdout.strip().splitlines()[-1])
            self.assertEqual(response["result"]["serverInfo"]["name"], "sulde-kb")

    def test_event_observe_is_read_only_redacted_and_declared(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "kb-home"
            approvals = home / "self-repair" / "approvals.jsonl"
            approvals.parent.mkdir(parents=True)
            approvals.write_text(
                json.dumps(
                    {
                        "slug": "repair-one",
                        "decision": "approve",
                        "by": "human",
                        "at": "2026-08-14T10:00:00+08:00",
                        "reason": "private approval rationale",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            before = approvals.read_bytes()
            python = create_venv(home)
            requests = [
                {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "event_observe",
                        "arguments": {
                            "domains": ["approval"],
                            "include_events": True,
                            "limit": 10,
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "event_observe",
                        "arguments": {"domains": ["approval"]},
                    },
                },
            ]
            completed = subprocess.run(
                [str(python), str(ENTRY)],
                input="".join(json.dumps(request) + "\n" for request in requests),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=minimal_environment(home),
                timeout=20,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            responses = [json.loads(line) for line in completed.stdout.splitlines()][1:]
            names = {tool["name"] for tool in responses[0]["result"]["tools"]}
            self.assertIn("event_observe", names)
            payload = json.loads(responses[1]["result"]["content"][0]["text"])
            self.assertEqual(payload["stateVersion"], 3)
            self.assertEqual(payload["asOfSeq"], 0)
            self.assertRegex(payload["sourceRevision"], r"^[0-9a-f]{64}$")
            self.assertEqual(payload["projectionCache"]["status"], "full_rebuild")
            self.assertEqual(payload["privacy"]["mode"], "local")
            self.assertFalse(payload["privacy"]["portableExportEnabled"])
            self.assertEqual(payload["summary"]["events_total"], 1)
            self.assertEqual(payload["events"][0]["domain"], "approval")
            summary_only = json.loads(responses[2]["result"]["content"][0]["text"])
            self.assertNotIn("events", summary_only)
            self.assertNotIn("sources", summary_only)
            self.assertEqual(summary_only["stateVersion"], 3)
            self.assertEqual(summary_only["projectionCache"]["status"], "hit")
            self.assertNotIn("private approval rationale", completed.stdout)
            self.assertEqual(approvals.read_bytes(), before)

    def test_event_observe_respects_disabled_privacy_without_reading_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "kb-home"
            source = home / "notify-log.jsonl"
            source.parent.mkdir(parents=True)
            source.write_text(
                json.dumps(
                    {
                        "ts": "2026-08-15T10:00:00+08:00",
                        "message": "private disabled message",
                        "cwd": "/private/customer",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            policy = home / "privacy" / "observation-policy.json"
            policy.parent.mkdir(parents=True)
            policy.write_text(
                json.dumps(
                    {
                        "schema": "sulde-observation-privacy-policy-v1",
                        "mode": "disabled",
                        "updatedAt": "2026-08-15T02:00:00Z",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            before = source.read_bytes()
            python = create_venv(home)
            request = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "event_observe",
                        "arguments": {"include_events": True},
                    },
                }
            )
            completed = subprocess.run(
                [str(python), str(ENTRY)],
                input=(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}) + "\n"
                       + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n" + request + "\n"),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=minimal_environment(home),
                timeout=20,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            response = json.loads(completed.stdout.strip().splitlines()[-1])
            payload = json.loads(response["result"]["content"][0]["text"])
            self.assertEqual(payload["privacy"]["mode"], "disabled")
            self.assertFalse(payload["privacy"]["observationEnabled"])
            self.assertIsNone(payload["summary"]["events_total"])
            self.assertEqual(payload["events"], [])
            self.assertEqual(payload["projectionCache"]["status"], "privacy_disabled")
            self.assertEqual(source.read_bytes(), before)
            self.assertNotIn("private disabled message", completed.stdout)


@unittest.skipUnless(os.name == "nt", "Windows PowerShell 5.1 MCP entry")
@unittest.skipIf(os.name == "nt" and bool(os.environ.get("SULDE_ISOLATED_TEST_ROOT")),
                 "MXC denies PowerShell script startup; run the scoped native fixture supplement")
class WindowsPowerShellMcpEntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sulde-mcp-entry-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.public = self.root / "public home 中文"
        self.kb = self.root / "kb"
        self.python = create_venv(self.kb)
        self.binary = self.public / "bin"
        self.binary.mkdir(parents=True)
        self.launcher = self.binary / "sulde-kb-mcp"
        self.counter = self.root / "started"
        self.launcher.write_text(
            "import json, os, sys\nfrom pathlib import Path\n"
            f"Path({str(self.counter)!r}).write_text('started')\n"
            "for line in sys.stdin:\n"
            " request = json.loads(line)\n"
            " result = {'python':sys.executable,'params':request.get('params'), 'argv':sys.argv[1:]}\n"
            " print(json.dumps({'jsonrpc':'2.0','id':request['id'],'result':result}, ensure_ascii=False), flush=True)\n"
            " sys.stderr.write('诊断：正常 🙂\\n'); sys.stderr.flush()\n"
            "sys.exit(int(os.environ.get('FIXTURE_EXIT_CODE', '0')))\n", encoding="utf-8")
        self.manifest = self.binary / ".sulde-launchers.json"
        self.manifest.write_text(json.dumps({"schema": "sulde-launcher-install-v1",
            "interpreter": str(self.python),
            "interpreter_sha256": hashlib.sha256(self.python.read_bytes()).hexdigest()}), encoding="utf-8")
        system = Path(os.environ.get("SystemRoot", 'C' ':/Windows'))
        self.powershell = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.command = [str(self.powershell), "-NoProfile", "-NonInteractive", "-File",
                        str(ROOT / "integrations/codex/plugins/sulde/scripts/run-mcp.ps1")]
        self.env = minimal_environment(self.kb)
        self.env.update(SULDE_HOME=str(self.public), HOME=str(self.root),
                        USERPROFILE=str(self.root), CODEX_HOME=str(self.root / "codex"),
                        PYTHONUTF8="0", PYTHONIOENCODING="ascii",
                        PATH=str(Path(sys._base_executable).parent) + os.pathsep + str(system / "System32"))

    def invoke(self, *arguments, environment=None):
        request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": "中文路径 🙂"}
        return subprocess.run([*self.command, *arguments],
            input=(json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"),
            capture_output=True, env=environment or self.env, cwd=self.root,
            timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)

    def test_pinned_interpreter_and_utf8_stdio_ignore_conflicting_path(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        row, = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(Path(row["result"]["python"]), self.python)
        self.assertEqual(row["result"]["params"], "中文路径 🙂")
        self.assertEqual(result.stderr.decode("utf-8"), "诊断：正常 🙂\r\n")

    def test_child_nonzero_exit_is_propagated(self):
        result = self.invoke(environment={**self.env, "FIXTURE_EXIT_CODE": "7"})
        self.assertEqual(result.returncode, 7, result.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(len(result.stdout.splitlines()), 1)

    def test_early_child_failure_exits_without_waiting_for_host_stdin_eof(self):
        self.launcher.write_text("import sys\nsys.stderr.write('fixture failed')\nraise SystemExit(7)\n", encoding="utf-8")
        process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=self.env, cwd=self.root,
            creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            self.assertEqual(process.wait(timeout=5), 7)
            self.assertEqual(process.stdout.read(), b"")
            self.assertEqual(process.stderr.read(), b"fixture failed")
        finally:
            process.stdin.close()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()

    def test_arguments_preserve_spaces_quotes_unicode_and_trailing_backslash(self):
        arguments = ["value with spaces", 'quote"inside', "中文", 'C' ':\\two words\\']
        result = self.invoke(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        row, = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(row["result"]["argv"], arguments)

    def test_missing_manifest_refuses_before_starting_target(self):
        self.manifest.unlink()
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertFalse(self.counter.exists())

    def test_invalid_manifest_or_missing_pinned_interpreter_refuses(self):
        for value in ("not-json", json.dumps({"schema": "wrong", "interpreter": str(self.python)}),
                      json.dumps({"schema": "sulde-launcher-install-v1", "interpreter": "python.exe"}),
                      json.dumps({"schema": "sulde-launcher-install-v1", "interpreter": str(self.python),
                                  "interpreter_sha256": "0" * 64}),
                      json.dumps({"schema": "sulde-launcher-install-v1", "interpreter": str(self.root / "missing.exe")})):
            with self.subTest(manifest=value):
                self.manifest.write_text(value, encoding="utf-8")
                result = self.invoke()
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertFalse(self.counter.exists())

    def test_initialize_and_ping_respond_before_stdin_eof(self):
        pipe_selector = runpy.run_path(str(ROOT / "scripts/release/pipe_read_selector.py"))["pipe_read_selector"]
        process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=self.env, cwd=self.root,
            creationflags=subprocess.CREATE_NO_WINDOW)
        selector = pipe_selector()
        selector.register(process.stdout, selectors.EVENT_READ)
        pending = b""
        try:
            for number, method in ((1, "initialize"), (2, "ping")):
                process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": number, "method": method}) + "\n").encode())
                process.stdin.flush()
                deadline = time.monotonic() + 5
                while b"\n" not in pending:
                    self.assertTrue(selector.select(max(0, deadline - time.monotonic())), "no response before stdin EOF")
                    data = os.read(process.stdout.fileno(), 65536)
                    self.assertTrue(data, "MCP stdout closed before response")
                    pending += data
                line, pending = pending.split(b"\n", 1)
                self.assertEqual(json.loads(line)["id"], number)
                self.assertIsNone(process.poll(), "MCP must stay alive until stdin EOF")
            process.stdin.close()
            self.assertEqual(process.wait(timeout=5), 0)
        finally:
            selector.close()
            if not process.stdin.closed:
                process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()  # Only this test-owned bootstrap, never unrelated user processes.
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()


if __name__ == "__main__":
    unittest.main()
