"""Connection observation and explicit query fallback, never business replay."""
import hashlib
import json
import os
from pathlib import Path
import queue
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mcp-connection-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir()
        self.env = mock.patch.dict(os.environ, {
            "SULDE_HOME": str(self.root / "sulde"), "SULDE_KB_HOME": str(self.home),
            "SULDE_LAUNCHER_HOME": "",
            "SULDE_MCP_OBSERVE_INITIALIZE": "0", "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)]),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.server = runpy.run_path(str(ROOT / "tools/kb-mcp/server.py"))
        self.manifest = self.home / "deployment-generation.json"

    def deployment(self, root=ROOT):
        self.manifest.write_text(json.dumps({"runtime_root": str(root), "status": "generation_verified"}), encoding="utf-8")

    def describe(self):
        result = self.server["engineering_tool"]("query", {"operation": "describe"})
        self.assertFalse(result.get("isError"), result)
        payload = json.loads(result["content"][0]["text"])["payload"]
        self.assertEqual(payload["operations"]["query"]["diagnosis"], "available")
        self.assertFalse(payload["business_authority"])
        return payload

    def test_normal_core_describe_and_tool_list(self):
        payload = self.describe()
        self.assertFalse(payload["agent_behavior_verified"])
        tools = self.server["tool_definitions"]()
        query = next(row for row in tools if row["name"] == "engineering_query")
        self.assertIn("diagnosis", query["inputSchema"]["properties"]["operation"]["enum"])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_launcher_path_failure_keeps_observation_and_direct_hint_usable(self):
        source = runpy.run_path(str(ROOT / "scripts/kb/execution_method.py"))
        failing = mock.Mock(side_effect=OSError("private path detail"))
        with mock.patch("sulde_paths.launcher_home", failing), \
                mock.patch("sulde.paths.launcher_home", failing), \
                mock.patch.dict(self.server["engineering_tool"].__globals__, {"launcher_home": failing}):
            observed = self.describe()["connection"]
            self.assertEqual(observed["source_state"], "unknown")
            self.assertEqual(observed["read_only_cli_argv"], [])
            hint = source["diagnostic_hint"]("fix the timeout")
        self.assertIn("query diagnosis", hint)
        self.assertIn("稳定入口不可定位", hint)
        self.assertNotIn("private path detail", hint)

    def test_matching_snapshot_is_not_host_catalog_refresh(self):
        self.deployment()
        observed = self.describe()["connection"]
        self.assertEqual(observed["source_state"], "matching")
        self.assertEqual(observed["started_source_sha256"], observed["installed_source_sha256"])
        self.assertEqual(observed["host_catalog"], "unverified")
        self.assertFalse(observed["automatic_reconnect"])
        self.assertFalse(observed["automatic_replay"])
        self.assertEqual(observed["read_only_cli_argv"], [str(self.home / "bin/sulde-kb-mcp"), "--engineering-query"])

    def test_fallback_paths_follow_existing_launcher_layout(self):
        source = runpy.run_path(str(ROOT / "scripts/kb/execution_method.py"))
        home = self.root / "host"
        product = self.root / "product"
        override = self.root / "custom launchers"
        cases = [
            ({}, home / ".sulde"),
            ({"SULDE_KB_HOME": str(self.home)}, self.home),
            ({"SULDE_HOME": str(product)}, product),
            ({"SULDE_HOME": str(product), "SULDE_KB_HOME": str(product / "data/kb")}, product),
            ({"SULDE_KB_HOME": str(self.home), "SULDE_LAUNCHER_HOME": str(override)}, override),
        ]
        defaults = {"SULDE_HOME": "", "SULDE_KB_HOME": "", "SULDE_LAUNCHER_HOME": ""}
        for environment, expected in cases:
            with self.subTest(environment=environment), mock.patch.dict(os.environ, {**defaults, **environment}), mock.patch.object(Path, "home", return_value=home):
                command = str(expected / "bin/sulde-kb-mcp")
                observed = self.server["connection_observation"]()
                self.assertEqual(observed["read_only_cli_argv"], [command, "--engineering-query"])
                self.assertIn(shlex.quote(command) + " --engineering-query", source["diagnostic_hint"]("fix the timeout"))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_home_override_selects_current_deployment_manifest(self):
        product = self.root / "product"
        manifest = product / "data/kb/deployment-generation.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"runtime_root": str(ROOT), "status": "generation_verified"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"SULDE_HOME": str(product), "SULDE_KB_HOME": "", "SULDE_LAUNCHER_HOME": ""}), mock.patch.object(Path, "home", return_value=self.root / "host"):
            observed = self.describe()["connection"]
        self.assertEqual(observed["source_state"], "matching")
        self.assertEqual(observed["read_only_cli_argv"], [str(product / "bin/sulde-kb-mcp"), "--engineering-query"])

    def test_changed_install_keeps_serving_identity_and_operations(self):
        self.deployment()
        first = self.describe()
        other = self.root / "other"
        for relative in ("tools/kb-mcp/server.py", "scripts/kb/engineering_entry.py", "scripts/kb/engineering_contract.py",
                         "scripts/kb/platform_runtime.py"):
            target = other / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / relative).read_bytes() + b"\n# isolated install\n")
        self.deployment(other)
        second = self.describe()
        self.assertEqual(second["connection"]["source_state"], "changed")
        self.assertEqual(first["connection"]["started_source_sha256"], second["connection"]["started_source_sha256"])
        self.assertNotEqual(second["connection"]["started_source_sha256"], second["connection"]["installed_source_sha256"])
        self.assertEqual(first["operations"], second["operations"])

    def test_changed_platform_rules_alone_are_not_a_matching_connection(self):
        self.deployment()
        self.assertEqual(self.describe()["connection"]["source_state"], "matching")
        other = self.root / "other"
        for relative in ("tools/kb-mcp/server.py", "scripts/kb/engineering_entry.py", "scripts/kb/engineering_contract.py",
                         "scripts/kb/platform_runtime.py"):
            target = other / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            raw = (ROOT / relative).read_bytes()
            target.write_bytes(raw + (b"\n# isolated new platform rules\n" if target.name == "platform_runtime.py" else b""))
        self.deployment(other)
        connection = self.describe()["connection"]
        self.assertEqual(connection["source_state"], "changed")
        self.assertFalse(connection["automatic_reconnect"])
        self.assertFalse(connection["automatic_replay"])

    def test_missing_corrupt_oversized_and_invalid_metadata_are_unknown(self):
        cases = [None, b"{broken", b"x" * 65537, b"[]", b'[' * 1500 + b'0' + b']' * 1500, b'{"runtime_root":1}',
                 json.dumps({"runtime_root": str(ROOT), "status": "activating"}).encode()]
        for raw in cases:
            with self.subTest(raw_type=None if raw is None else len(raw)):
                if raw is None:
                    self.manifest.unlink(missing_ok=True)
                else:
                    self.manifest.write_bytes(raw)
                observed = self.describe()["connection"]
                self.assertEqual(observed["source_state"], "unknown")
                self.assertIsNone(observed["installed_source_sha256"])
        self.assertEqual([p.name for p in self.home.iterdir()], [self.manifest.name])

    def test_symlink_metadata_is_unknown(self):
        target = self.root / "external.json"
        target.write_text(json.dumps({"runtime_root": str(ROOT), "status": "generation_verified"}), encoding="utf-8")
        try:
            self.manifest.symlink_to(target)
        except OSError:
            self.skipTest("host cannot create symlink")
        self.assertEqual(self.describe()["connection"]["source_state"], "unknown")

    def test_metadata_changes_during_sampling_are_not_coherent(self):
        self.deployment()
        original = self.server["_connection_bytes"]
        calls = 0

        def changed(path, limit):
            nonlocal calls
            data = original(path, limit)
            if path == self.manifest:
                calls += 1
                if calls == 1:
                    self.manifest.write_text('{"status":"activating"}', encoding="utf-8")
            return data

        globals_ = self.server["connection_observation"].__globals__
        with mock.patch.dict(globals_, {"_connection_bytes": changed}):
            observed = self.describe()["connection"]
        self.assertEqual(observed["source_state"], "unknown")
        self.assertIsNone(observed["installed_source_sha256"])

    def test_permission_failure_does_not_break_describe(self):
        self.deployment()
        with mock.patch.dict(self.server["connection_observation"].__globals__, {
            "_connection_bytes": mock.Mock(side_effect=PermissionError("private detail")),
        }):
            result = self.describe()
        self.assertEqual(result["connection"]["source_state"], "unknown")
        self.assertNotIn("private detail", json.dumps(result))

    def test_ordinary_query_record_and_tool_list_do_not_sample_or_replay(self):
        (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        globals_ = self.server["engineering_tool"].__globals__
        with mock.patch.dict(globals_, {"connection_observation": mock.Mock(side_effect=AssertionError("unexpected sample"))}):
            query = self.server["engineering_tool"]("query", {"operation": "context", "root": str(self.root), "parameters": {"paths": ["app.py"]}})
            self.assertFalse(query.get("isError"), query)
            record = self.server["engineering_tool"]("record", {"operation": "requirements", "root": str(self.root)})
            pending = json.loads(record["content"][0]["text"])["payload"]
            self.assertEqual(pending, {"status": "unknown", "reason": "task_mapping_missing", "persisted": False})
            self.server["tool_definitions"]()
        self.assertEqual(list(self.home.iterdir()), [])


class EntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mcp-entry-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir()
        self.project = self.root / "project with spaces"
        self.project.mkdir()
        (self.project / "client.py").write_text("def request(timeout=5):\n    return timeout\n", encoding="utf-8")
        self.env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "",
                    "SULDE_KB_HOME": str(self.home), "SULDE_HOME": str(self.root / "sulde"),
                    "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.project)]), "SULDE_MCP_OBSERVE_INITIALIZE": "0"}

    def invoke(self, *arguments):
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/kb-mcp"), *arguments],
            input="", text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=8, env=self.env)

    def test_existing_print_home_and_independent_stdio(self):
        output = self.invoke("--print-home")
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertEqual(output.stdout.strip(), str(self.home))
        output = self.invoke("--engineering-python", sys.executable)
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertEqual(output.stdout, "")

    def test_query_route_matches_direct_cli_and_writes_nothing(self):
        for operation in ("describe", "diagnosis"):
            args = [operation] if operation == "describe" else [operation, "--root", str(self.project), "--input-json", '{"paths":["client.py"]}']
            output = self.invoke("--engineering-python", sys.executable, "--engineering-query", *args)
            direct = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"), "query", *args],
                env=self.env, text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=8)
            self.assertEqual(output.returncode, 0, output.stderr)
            self.assertEqual(json.loads(output.stdout), json.loads(direct.stdout))
        self.assertEqual([p.name for p in self.project.iterdir()], ["client.py"])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_query_route_does_not_accept_record_or_shell_input(self):
        before = (self.project / "client.py").read_bytes()
        for operation in ("record", "requirements; touch marker", "--invalid"):
            output = self.invoke("--engineering-python", sys.executable, "--engineering-query", operation)
            self.assertNotEqual(output.returncode, 0)
        output = self.invoke("--engineering-python", sys.executable, "--engineering-query", "diagnosis", "--root", str(self.project), "--input-json", "{")
        self.assertEqual(output.returncode, 2)
        self.assertEqual(json.loads(output.stdout)["reason"], "invalid_input")
        self.assertEqual((self.project / "client.py").read_bytes(), before)
        self.assertEqual([p.name for p in self.project.iterdir()], ["client.py"])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_missing_interpreter_fails_without_starting_server(self):
        output = self.invoke("--engineering-query", "describe")
        self.assertEqual(output.returncode, 2)
        self.assertIn("venv Python not found", output.stderr)
        self.assertEqual(output.stdout, "")

    def test_default_pinned_interpreter_uses_query_route(self):
        from tests.test_kb_mcp_entry import create_venv
        python = create_venv(self.home)
        output = self.invoke("--engineering-query", "describe")
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertTrue(python.is_file())
        self.assertEqual(json.loads(output.stdout)["payload"]["operations"]["query"]["diagnosis"], "available")

    def test_live_connection_survives_install_change_and_fresh_query(self):
        manifest = self.home / "deployment-generation.json"
        manifest.write_text(json.dumps({"runtime_root": str(ROOT), "status": "generation_verified"}), encoding="utf-8")
        process = subprocess.Popen([sys.executable, "-B", str(ROOT / "tools/kb-mcp/server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors='replace', env=self.env)
        received = queue.Queue()

        def read():
            for line in process.stdout:
                received.put(line)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()

        def rpc(method, identifier=None, params=None):
            message = {"jsonrpc": "2.0", "method": method}
            if identifier is not None:
                message["id"] = identifier
            if params is not None:
                message["params"] = params
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
            if identifier is None:
                return None
            reply = json.loads(received.get(timeout=5))
            self.assertEqual(reply["id"], identifier)
            self.assertNotIn("error", reply, reply)
            return reply["result"]

        def describe(identifier):
            result = rpc("tools/call", identifier, {"name": "engineering_query", "arguments": {"operation": "describe"}})
            self.assertFalse(result["isError"], result)
            return json.loads(result["content"][0]["text"])["payload"]

        try:
            rpc("initialize", 1, {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "isolated-lifecycle", "version": "1"}})
            rpc("notifications/initialized")
            first = describe(2)
            self.assertEqual(first["connection"]["source_state"], "matching")
            catalogue = rpc("tools/list", 3)
            other = self.root / "candidate"
            for relative in ("sulde", "scripts/kb", "tools/kb-mcp", "tools/kb-index", "hooks/lib", "spec"):
                shutil.copytree(ROOT / relative, other / relative, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            # Constructed deployment variant, not a historical defect mutation.
            server = other / "tools/kb-mcp/server.py"
            server.write_bytes(server.read_bytes() + b"\n# isolated deployment variant\n")
            manifest.write_text(json.dumps({"runtime_root": str(other), "status": "generation_verified"}), encoding="utf-8")
            changed = describe(4)
            self.assertEqual(changed["connection"]["source_state"], "changed")
            self.assertEqual(first["operations"], changed["operations"])
            self.assertEqual(first["connection"]["started_source_sha256"], changed["connection"]["started_source_sha256"])
            self.assertEqual(rpc("tools/list", 5), catalogue)
            fingerprint = hashlib.sha256((self.project / "client.py").read_bytes()).hexdigest()
            fresh = subprocess.run([sys.executable, "-B", str(other / "scripts/kb/kb-mcp"),
                "--engineering-python", sys.executable, "--engineering-query", "diagnosis", "--root", str(self.project),
                "--input-json", '{"paths":["client.py"]}'], env=self.env, text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=8)
            self.assertEqual(fresh.returncode, 0, fresh.stderr)
            self.assertEqual(json.loads(fresh.stdout)["payload"]["status"], "located")
            self.assertEqual(hashlib.sha256((self.project / "client.py").read_bytes()).hexdigest(), fingerprint)
            self.assertIsNone(process.poll())
            self.assertEqual(rpc("ping", 6), {})
            manifest.write_text("{broken", encoding="utf-8")
            self.assertEqual(describe(7)["connection"]["source_state"], "unknown")
            self.assertEqual(rpc("ping", 8), {})
            self.assertEqual([p.name for p in self.project.iterdir()], ["client.py"])
            self.assertEqual([p.name for p in self.home.iterdir()], [manifest.name])
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            reader.join(timeout=1)
            process.stdout.close()
            stderr = process.stderr.read()
            process.stderr.close()
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stderr, "")


class GuidanceTests(unittest.TestCase):
    def test_repair_hint_has_query_only_fallback_without_prompt_scan_io(self):
        source = runpy.run_path(str(ROOT / "scripts/kb/execution_method.py"))
        with mock.patch.object(Path, "open", side_effect=AssertionError("prompt scanned disk")):
            self.assertEqual(source["diagnostic_hint"]("continue the approved task"), "")
            hint = source["diagnostic_hint"]("fix the timeout")
        self.assertIn("--engineering-query", hint)
        self.assertIn("describe", hint)
        self.assertIn("describe 不传 root", hint)
        self.assertIn("project root not explicitly configured", hint)
        self.assertIn("已有项目只读授权", hint)
        self.assertIn("宿主权限仍有效", hint)
        self.assertIn("query diagnosis", hint)
        self.assertIn("不重放 record", hint)
        self.assertIn("旧连接", source["execution_method_prompt"]())


if __name__ == "__main__":
    unittest.main()
