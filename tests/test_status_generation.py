"""Identical file-boundary cases can target the baseline or candidate source."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from contextlib import closing, redirect_stdout

ROOT = Path(os.environ.get("SULDE_STATUS_GENERATION_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / "scripts/kb"))
spec = importlib.util.spec_from_file_location("generation_snapshot", ROOT / "scripts/kb/sulde_status_snapshot.py")
SNAPSHOT = importlib.util.module_from_spec(spec)
spec.loader.exec_module(SNAPSHOT)
CURRENT = "fixture-2:" + "b" * 64
OLD = "fixture-1:" + "a" * 64


def deployment(home, generation=CURRENT):
    value = {"schema": "sulde-installed-deployment-generation-v1", "schema_version": 1,
             "status": "generation_verified", "generation": generation,
             "runtime_tree_sha256": generation.rsplit(":", 1)[1]}
    path = home / "deployment-generation.json"
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(value), encoding="utf-8")
    pending.chmod(0o600)
    pending.replace(path)


def life(now, generation=CURRENT):
    return {"global_status": "degraded", "background_status": "ready",
            "interactive_status": "unobserved", "source_scope": "scheduler",
            "generated_at": (now - timedelta(hours=8)).isoformat(), "generation": generation,
            "background_reasons": [], "source_reasons": {"human_gates": "no current human lane"}}


def publish(home, now, *, life_generation=CURRENT, publisher=CURRENT, healthy=True, line=None):
    # Use the same existing production writer signature on both roots. The
    # optional new provenance is an external input to the reader under test.
    assert SNAPSHOT.write_snapshot(home, line=line or "sulde \033[32m●\033[0m 后台·交互未观测 kb:fixture",
                                   healthy=healthy, life=life(now, life_generation), now=now - timedelta(hours=2))
    path = SNAPSHOT.snapshot_path(home)
    value = json.loads(path.read_text())
    if publisher is not None:
        value["publisher_generation"] = publisher
    path.write_text(json.dumps(value), encoding="utf-8")


class GenerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.now = datetime.now(timezone.utc)
        deployment(self.home)

    def test_normal_control(self):
        publish(self.home, self.now)
        actual = SNAPSHOT.read_snapshot(self.home, now=self.now)
        self.assertEqual(actual["snapshot_status"], "fresh")
        self.assertTrue(actual["healthy"], actual)
        self.assertIn("后台·交互未观测", actual["line"])
        self.assertEqual(actual["life"]["interactive_status"], "unobserved")

    def test_fresh_old_life_never_claims_current_ready(self):
        publish(self.home, self.now, life_generation=OLD)
        actual = SNAPSHOT.read_snapshot(self.home, now=self.now)
        self.assertEqual(actual["snapshot_status"], "fresh")
        self.assertFalse(actual["healthy"], actual)
        self.assertEqual(actual["generation"]["status"], "mismatch")
        self.assertIn("待刷新", actual["line"])
        self.assertNotIn("调度降级", actual["line"])

    def test_other_generation_directions(self):
        for publisher, source, expected in (
            (OLD, CURRENT, CURRENT),
            (CURRENT, "fixture-2:" + "c" * 64, CURRENT),
            (CURRENT, CURRENT, OLD),
        ):
            with self.subTest(publisher=publisher, life=source, deployment=expected):
                deployment(self.home, expected)
                publish(self.home, self.now, publisher=publisher, life_generation=source)
                actual = SNAPSHOT.read_snapshot(self.home, now=self.now)
                self.assertEqual(actual["snapshot_status"], "fresh")
                self.assertFalse(actual["healthy"], actual)
                self.assertEqual(actual["generation"]["status"], "mismatch")

    def test_legacy_identity_is_unknown_not_corrupt(self):
        publish(self.home, self.now, publisher=None)
        actual = SNAPSHOT.read_snapshot(self.home, now=self.now)
        self.assertEqual(actual["snapshot_status"], "fresh")
        self.assertFalse(actual["healthy"])
        self.assertEqual(actual["generation"]["status"], "unknown")
        self.assertIn("publisher_generation_unobserved", actual["generation"]["reasons"])
        self.assertTrue(SNAPSHOT.write_snapshot(self.home, line="sulde legacy", healthy=True, now=self.now))
        legacy = SNAPSHOT.read_snapshot(self.home, now=self.now)
        self.assertEqual(legacy["snapshot_status"], "fresh")
        self.assertEqual(legacy["life"]["source_scope"], "unknown")
        self.assertFalse(legacy["healthy"])

    def test_deployment_failures_are_bounded_read_only_unknown(self):
        publish(self.home, self.now)
        path = self.home / "deployment-generation.json"
        for case in ("missing", "json", "large", "schema", "digest", "unverified", "mode", "symlink", "fifo"):
            with self.subTest(case=case):
                if path.exists() or path.is_symlink():
                    path.unlink()
                if case == "missing":
                    pass
                elif case == "json":
                    path.write_text("{broken")
                elif case == "large":
                    path.write_bytes(b"x" * (64 * 1024 + 1))
                elif case in {"schema", "digest", "unverified"}:
                    deployment(self.home)
                    value = json.loads(path.read_text())
                    value[{"schema": "schema", "digest": "runtime_tree_sha256", "unverified": "status"}[case]] = "invalid"
                    path.write_text(json.dumps(value))
                elif case == "mode":
                    if os.name == "nt":
                        continue
                    deployment(self.home)
                    path.chmod(0o644)
                elif case == "symlink":
                    target = self.home / "external.json"
                    target.write_text("private sentinel")
                    path.symlink_to(target)
                elif case == "fifo":
                    if not hasattr(os, "mkfifo"):
                        continue
                    os.mkfifo(path, 0o600)
                if path.is_file() and not path.is_symlink() and case != "mode":
                    path.chmod(0o600)
                before = SNAPSHOT.snapshot_path(self.home).read_bytes()
                actual = SNAPSHOT.read_snapshot(self.home, now=self.now)
                self.assertEqual(actual["snapshot_status"], "fresh", actual)
                self.assertEqual(actual["generation"]["status"], "unknown", actual)
                self.assertFalse(actual["healthy"])
                self.assertEqual(SNAPSHOT.snapshot_path(self.home).read_bytes(), before)
                if case == "symlink":
                    self.assertEqual(target.read_text(), "private sentinel")

    def test_two_ttls_remain_independent(self):
        publish(self.home, self.now)
        self.assertEqual(SNAPSHOT.read_snapshot(self.home, now=self.now + timedelta(hours=2))["snapshot_status"], "stale")
        path = SNAPSHOT.snapshot_path(self.home)
        value = json.loads(path.read_text())
        value["generated_at"] = self.now.isoformat()
        value["life"]["generated_at"] = (self.now - timedelta(hours=13)).isoformat()
        path.write_text(json.dumps(value))
        actual = SNAPSHOT.read_snapshot(self.home, now=self.now)
        self.assertEqual(actual["snapshot_status"], "stale")
        self.assertFalse(actual["healthy"])
        self.assertEqual(actual["generation"]["status"], "current")

    def test_atomic_deployment_switch_is_observed_then_recovers(self):
        publish(self.home, self.now)
        path = SNAPSHOT.snapshot_path(self.home)
        original_read = os.read
        changed = []

        def read(descriptor, limit):
            value = original_read(descriptor, limit)
            if not changed and os.fstat(descriptor).st_ino == path.stat().st_ino:
                deployment(self.home, OLD)
                changed.append(True)
            return value

        with mock.patch.object(SNAPSHOT.os, "read", side_effect=read):
            actual = SNAPSHOT.read_snapshot(self.home, now=self.now)
        self.assertEqual(changed, [True], "injection must reach the real snapshot read")
        self.assertEqual(actual["snapshot_status"], "fresh")
        self.assertEqual(actual["generation"]["status"], "changing")
        self.assertFalse(actual["healthy"])
        deployment(self.home)
        publish(self.home, self.now)
        self.assertTrue(SNAPSHOT.read_snapshot(self.home, now=self.now)["healthy"])

    def test_real_faults_and_hot_path_constraints(self):
        events = self.home / "events"
        events.mkdir()
        (events / "large.jsonl").write_text('{"history":true}\n' * 100_000)
        for text in ("运行时不可用", "接线漂移", "后台视图·调度降级:failed:actor", "缺:memory"):
            line = "sulde \033[31m●\033[0m " + text
            publish(self.home, self.now, life_generation=OLD, healthy=False, line=line)
            before = {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in self.home.rglob("*") if p.is_file()}
            with mock.patch.object(Path, "rglob", side_effect=AssertionError("tree scan")), \
                 mock.patch.object(subprocess, "run", side_effect=AssertionError("subprocess")), \
                 mock.patch.object(sqlite3, "connect", side_effect=AssertionError("database")):
                actual = SNAPSHOT.read_snapshot(self.home, now=self.now)
            self.assertIn(text, actual["line"])
            self.assertIn("\033[31m", actual["line"])
            self.assertFalse(actual["healthy"])
            self.assertEqual({str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in self.home.rglob("*") if p.is_file()}, before)


class EntryTests(unittest.TestCase):
    setUp = GenerationTests.setUp
    def environment(self):
        return {**os.environ, "SULDE_KB_HOME": str(self.home), "SULDE_HOME": str(self.home / "isolated"),
                "SULDE_MCP_OBSERVE_INITIALIZE": "0", "PYTHONDONTWRITEBYTECODE": "1",
                "CODEX_HOME": str(self.home / "codex"), "SULDE_NOTIFY": "off"}

    def test_actual_status_readers_and_session_start(self):
        plugin = self.home / "plugin"
        adapters = plugin / "scripts"
        runtime = plugin / "runtime/scripts/kb"
        adapters.mkdir(parents=True)
        runtime.mkdir(parents=True)
        for name in ("session-start.py", "_adapter_common.py"):
            shutil.copy2(ROOT / "integrations/codex/plugins/sulde/scripts" / name, adapters / name)
        for name in ("sulde-statusline.py", "sulde_status_snapshot.py", "sulde_paths.py"):
            shutil.copy2(ROOT / "scripts/kb" / name, runtime / name)
        runtime_sulde = plugin / "runtime" / "sulde"
        runtime_sulde.mkdir(parents=True)
        for name in ("__init__.py", "paths.py"):
            shutil.copy2(ROOT / "sulde" / name, runtime_sulde / name)
        (plugin / "runtime/CANON.md").write_text("fixture canon")
        for source, code, phrase in ((CURRENT, 0, "后台·交互未观测"), (OLD, 1, "代际待刷新")):
            publish(self.home, self.now, life_generation=source)
            for script in ("sulde-statusline.py", "sulde-status.py"):
                result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb" / script), "--statusline"],
                    env=self.environment(), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=5)
                self.assertEqual(result.returncode, code, result.stderr + result.stdout)
                self.assertIn(phrase, result.stdout)
                self.assertNotIn("快照过期", result.stdout)
            started = time.perf_counter()
            session = subprocess.run([sys.executable, "-B", str(adapters / "session-start.py")],
                input=json.dumps({"cwd": str(self.home), "sessionId": "generation-entry"}),
                env=self.environment(), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=3)
            self.assertEqual(session.returncode, 0, session.stderr)
            self.assertLess(time.perf_counter() - started, 1)
            self.assertIn(phrase, session.stderr)
            self.assertIn(phrase, json.loads(session.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(list(plugin.rglob("*.pyc")), [])

    def test_stdio_mcp_keeps_get_and_engineering_query_available(self):
        sys.path.insert(0, str(ROOT))
        sys.path.insert(0, str(ROOT / "tools/kb-index"))
        from tests.synthetic_sedimentation import write_examples
        store = runpy.run_path(str(ROOT / "tools/kb-index/document_store.py"))
        _, paths = write_examples(self.home / "synthetic")
        content = paths["work-model/synthetic-range-0"].read_text()
        original = store["original"]("knowledge/work-model/synthetic-range-0.md", content,
                                     "local", "constructed generation fixture")
        database = self.home / "kb.db"
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            store["create_store"](connection)
            store["persist"](connection, 0, {original.document.doc_id: original})
        before = database.read_bytes()
        for source in (CURRENT, OLD):
            publish(self.home, self.now, life_generation=source)
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "generation-fixture", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "kb_status", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "kb_get", "arguments": {"doc_id": original.document.doc_id}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "engineering_query", "arguments": {"operation": "describe"}}},
            ]
            result = subprocess.run([sys.executable, "-B", str(ROOT / "tools/kb-mcp/server.py")],
                input="".join(json.dumps(row) + "\n" for row in requests), env=self.environment(),
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = [json.loads(row) for row in result.stdout.splitlines()]
            self.assertEqual([row["id"] for row in rows], [1, 2, 3, 4])
            self.assertTrue(all("result" in row and not row["result"].get("isError") for row in rows), rows)
            status = json.loads(rows[1]["result"]["content"][0]["text"])
            self.assertEqual(status["snapshot_status"], "fresh")
            self.assertEqual(status["status"], "ready" if source == CURRENT else "degraded")
            self.assertEqual(status["generation"]["status"], "current" if source == CURRENT else "mismatch")
            self.assertEqual(json.loads(rows[2]["result"]["content"][0]["text"])["content"], original.content)
            self.assertEqual(json.loads(rows[3]["result"]["content"][0]["text"])["payload"]["operations"]["query"]["diagnosis"], "available")
            self.assertEqual(database.read_bytes(), before)
            print(json.dumps({"entry": "stdio-mcp", "generation": status["generation"], "kb_get": "content_verified", "engineering_query": "available"}))


class PublisherTests(unittest.TestCase):
    setUp = GenerationTests.setUp

    def test_real_collect_publishes_verified_source_and_retains_scope(self):
        # The production collector and operational projection both run. This
        # supported test-root override hashes a tiny immutable fixture; it does
        # not establish production installation or live launchd health.
        status_spec = importlib.util.spec_from_file_location("generation_status", ROOT / "scripts/kb/sulde-status.py")
        status = importlib.util.module_from_spec(status_spec)
        status_spec.loader.exec_module(status)
        import operational_readiness as operational
        runtime = self.home / "fixture-runtime"
        sentinel = runtime / "scripts/kb/guardian_advisory.py"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_text("# constructed immutable runtime fixture\n")
        digest = operational.runtime_tree_digest(runtime)
        generation = "fixture-2:" + digest
        labels = ["com.sulde.status-notify", "com.sulde.life-cycle"]
        owner = {"status": "active", "provider": "codex", "scheduler": "launchd",
                 "executable": sys.executable, "runtime_root": str(runtime.resolve()),
                 "generation": generation, "runtime_tree_sha256": digest,
                 "managed_labels": labels, "retired_labels": []}
        (self.home / "runtime-owner.json").write_text(json.dumps(owner))
        descriptor = {**owner, "schema": "sulde-installed-deployment-generation-v1",
                      "schema_version": 1, "status": "generation_verified"}
        path = self.home / "deployment-generation.json"

        def restore():
            path.write_text(json.dumps(descriptor))
            path.chmod(0o600)

        restore()
        state = {"schema": "sulde-life-cycle-v2", "status": "degraded",
                 "generated_at": (self.now - timedelta(hours=8)).isoformat(),
                 "levels": {name: {"status": "ready"} for name in ("L2", "L3", "L4")},
                 "evolution": {"status": "ready"},
                 "closed_loop": {"dimensions": {name: True for name in ("sense", "persist", "decide", "act", "verify")},
                     "readback": {name: True for name in ("l2", "l3", "l4", "evolution")},
                     "human_gates": {"preserved": False, "unknown_effects_fail_closed": True},
                     "identity_resume": {"guarded": False}},
                 "operational_readiness": {"readiness_scope": "scheduler", "status": "ready",
                     "scheduler_readiness": {"status": "ready"},
                     "artifact_generation_readiness": {"generation": generation}}}
        (self.home / "life").mkdir()
        life_path = self.home / "life/state.json"
        environment = EntryTests.environment(self)
        environment.update(SULDE_RUNTIME_ROOT=str(runtime), SULDE_TEST_MODE="1",
                           SULDE_RUNTIME_GENERATION=generation, SULDE_HOST_PROVIDER="codex",
                           SULDE_HOST_SESSION_ID="", CODEX_THREAD_ID="", CLAUDE_SESSION_ID="",
                           SULDE_WORKSPACE_ROOT="")

        def invoke(source, *, readonly=False, mode="--json"):
            state["operational_readiness"]["artifact_generation_readiness"]["generation"] = source
            life_path.write_text(json.dumps(state))
            args = ["sulde-status.py", mode, "--home", str(self.home)]
            if readonly:
                args.append("--read-only")
            with mock.patch.dict(os.environ, environment), \
                 mock.patch.object(sys, "argv", args), \
                 mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected external process")), \
                 redirect_stdout(io.StringIO()) as output:
                result = status.main()
            if mode != "--json":
                return result, None
            value = json.loads(output.getvalue())
            print(json.dumps({"entry": "real-collector", "generation": value.get("generation"),
                              "artifact": value["operational_readiness"].get("artifact_generation_readiness"),
                              "source_scope": value.get("life_projection", {}).get("source_scope")}))
            return result, value

        for source, expected in ((generation, "current"), (OLD, "mismatch")):
            _, value = invoke(source)
            self.assertEqual(value["operational_readiness"]["artifact_generation_readiness"]["status"], "ready")
            self.assertEqual(value["generation"]["status"], expected)
            self.assertEqual(value["life_projection"]["background_status"], "ready")
            self.assertEqual(value["life_projection"]["interactive_status"], "unobserved")
            snapshot = json.loads(SNAPSHOT.snapshot_path(self.home).read_text())
            self.assertEqual(snapshot["publisher_generation"], generation)
            self.assertEqual(snapshot["life"]["generation"], source)
            self.assertEqual(SNAPSHOT.read_snapshot(self.home)["generation"]["status"], expected)
            if expected == "mismatch":
                self.assertTrue(any("代际待刷新" in warning for warning in status.notification_warnings(value)))
        # A final-boundary replacement must not reuse the earlier artifact fact.
        real_open = os.open
        changed = []

        def opening(target, flags, *args, **kwargs):
            if Path(target) == path and not changed:
                deployment(self.home, OLD)
                changed.append(True)
            return real_open(target, flags, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=opening):
            _, value = invoke(generation, readonly=True)
        self.assertEqual(changed, [True])
        self.assertEqual(value["generation"]["status"], "mismatch")
        self.assertFalse(value["statusline_snapshot_published"])
        restore()
        _, value = invoke(generation)
        self.assertEqual(value["generation"]["status"], "current")
        before = SNAPSHOT.snapshot_path(self.home).read_bytes()
        _, value = invoke(generation, readonly=True)
        self.assertFalse(value["statusline_snapshot_published"])
        self.assertEqual(SNAPSHOT.snapshot_path(self.home).read_bytes(), before)
        # If the execution bytes drift, the deployment value cannot be copied
        # into a publisher claim. This injects the real filesystem dependency.
        sentinel.write_text("# changed fixture bytes\n")
        _, value = invoke(generation)
        self.assertEqual(value["generation"]["status"], "unknown")
        self.assertIsNone(value["generation"]["publisher"])
        self.assertNotIn("publisher_generation", json.loads(SNAPSHOT.snapshot_path(self.home).read_text()))
        code, _ = invoke(generation, mode="--notify")
        self.assertEqual(code, 0, "observing degradation must not poison scheduler status")

    def test_dual_host_claude_observer_collect_avoids_false_drift_and_subprocess(self):
        status_spec = importlib.util.spec_from_file_location("dual_host_gen_status", ROOT / "scripts/kb/sulde-status.py")
        status_mod = importlib.util.module_from_spec(status_spec)
        status_spec.loader.exec_module(status_mod)
        claude_cache = self.home / "claude-cache" / "0.9.0"
        (claude_cache / ".claude-plugin").mkdir(parents=True)
        (claude_cache / ".claude-plugin" / "plugin.json").write_text('{"name":"sulde-cc"}\n', encoding="utf-8")
        codex_plugin = self.home / "codex-cache" / "0.2.5"
        codex_root = codex_plugin / "runtime"
        codex_root.mkdir(parents=True)
        (codex_plugin / ".codex-plugin").mkdir(parents=True)
        (codex_plugin / ".codex-plugin" / "generation.json").write_text('{"schema":"sulde-delivery-generation-v1"}\n', encoding="utf-8")
        dep = self.home / "deployment-generation.json"
        dep.write_text(json.dumps({
            "schema": "sulde-installed-deployment-generation-v1", "schema_version": 1,
            "status": "generation_verified", "provider": "codex",
            "runtime_root": str(codex_root.resolve()), "generation": CURRENT,
            "runtime_tree_sha256": CURRENT.rsplit(":", 1)[1],
        }), encoding="utf-8")
        if os.name != "nt":
            dep.chmod(0o600)
        captured: list[Path] = []

        def fake_verify(home_arg, *, expected_source_root=None, **_kw):
            captured.append(expected_source_root)
            return {"healthy": True, "spec_version": 14, "issues": []}

        env = {**EntryTests.environment(self), "SULDE_TEST_MODE": "1"}
        env.pop("SULDE_CLAUDE_SETTINGS", None)
        env.pop("CLAUDE_CONFIG_DIR", None)
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(status_mod, "ROOT", claude_cache),
            mock.patch.object(status_mod, "verify_launcher_installation", side_effect=fake_verify),
            mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess in collect")),
        ):
            collected = status_mod.collect(read_only=True)
        self.assertEqual(captured, [codex_root.resolve()])
        self.assertTrue(collected["launcher_contract_healthy"])
        self.assertEqual(collected["claude_statusline"]["status"], "unobserved_isolated_home")
        self.assertFalse(collected["claude_statusline"]["needs_attention"])


def performance():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        now = datetime.now(timezone.utc)
        deployment(home)
        publish(home, now)
        samples = []
        for _ in range(400):
            start = time.perf_counter_ns()
            result = SNAPSHOT.read_snapshot(home, now=now)
            samples.append((time.perf_counter_ns() - start) / 1_000_000)
            assert result["healthy"] and result["snapshot_status"] == "fresh"
        print(json.dumps({"root": str(ROOT), "samples": len(samples),
                          "median_ms": statistics.median(samples),
                          "p95_ms": sorted(samples)[int(len(samples) * .95) - 1],
                          "all_ms": samples}))


if __name__ == "__main__":
    if sys.argv[1:] == ["--performance"]:
        performance()
    else:
        unittest.main()
