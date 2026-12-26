"""Real source and cache boundaries; no mocked parse/query decisions."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import task_context as context
from engineering_contract import EvaluationBudget, task_binding
from requirement_evidence import workspace_key


class ContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        self.home = self.base / "sulde"
        env = patch.dict(os.environ, {"SULDE_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.source = self.root / "app.py"
        self.source.write_text("def value():\n    return 1\n", encoding="utf-8")
        self.binding = task_binding(project_key="project", workspace_key=workspace_key(self.root),
            task_id="task", task_version="1", definition_sha256="a" * 64, caller_instance="session", adapter="test")
        self.params = {"binding": self.binding, "paths": ["app.py"], "symbols": ["value"]}

    def budget(self):
        return EvaluationBudget(time.monotonic() + 3)

    def query(self, **changes):
        return context.query(self.root, {**self.params, **changes}, self.budget())

    def refresh(self):
        result = context.refresh(self.root, self.params, self.budget())
        self.assertEqual(result["cache_status"], "published", result)
        return result

    def git_fixture(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.root), *args], text=True,
                encoding="utf-8", errors="replace", stderr=subprocess.PIPE).strip()
        git("init", "-q")
        git("add", "app.py")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-qm", "base")
        return git, git("rev-parse", "HEAD")

    def test_git_observer_normal_sources_and_untracked(self):
        _, oid = self.git_fixture()
        self.source.write_text("def value():\n    return 2\n", encoding="utf-8")
        (self.root / "added.py").write_text("VALUE=3\n", encoding="utf-8")
        result = self.query(baseline=oid)
        self.assertEqual(result["status"], "located")
        self.assertEqual(result["diff"]["changed_paths"], ["added.py", "app.py"])
        self.assertFalse(self.home.exists())

    def test_git_observer_never_executes_configured_fsmonitor(self):
        from engineering_entry import safe_evaluate
        from prediction_checkpoint import record, checkpoint
        git, oid = self.git_fixture()
        normal = safe_evaluate("query", "context", {**self.params, "baseline": oid},
                               root=self.root, budget=self.budget())
        self.assertEqual(normal["payload"]["status"], "located")
        marker = self.base / "fsmonitor-executed"
        hook = self.base / "fsmonitor"
        hook.write_text("#!" + sys.executable + "\nimport os\n"
            + "with open(" + repr(str(marker)) + ", 'a') as f: f.write('executed\\n')\n"
            + "os.write(1, b'1\\0')\n", encoding="utf-8")
        hook.chmod(0o700)
        git("config", "core.fsmonitor", str(hook))
        config_before = (self.root / ".git/config").read_bytes()
        # The fixture hook really works for ordinary Git; only our observer is restricted.
        git("--no-optional-locks", "ls-files")
        self.assertTrue(marker.exists())
        marker.unlink()
        definition = {"baseline": oid, "timing": "before_change", "expectations": [
            {"path": "app.py", "role": "required_change", "due_node": "after_logical_change_complete"}]}
        for name, env in (("repository", {}),
                ("count", {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": str(hook)}),
                ("parameters", {"GIT_CONFIG_PARAMETERS": "'core.fsmonitor=" + str(hook) + "'"})):
            with self.subTest(configuration=name), patch.dict(os.environ, env):
                marker.unlink(missing_ok=True)
                value = safe_evaluate("query", "context", {**self.params, "baseline": oid},
                                      root=self.root, budget=self.budget())
                binding = {**self.binding, "task_id": "task-" + name}
                opened = record(self.root, binding, "prediction", {"request_id": "open", "expected_revision": 0,
                    "data": {"action": "open", "definition": definition}}, self.budget())
                self.assertTrue(opened["persisted"])
                observed = checkpoint(self.root, binding, {"prediction_version": 1,
                    "trigger": "after_logical_change_complete"}, self.budget())
                self.assertEqual(observed["status"], "checked")
                self.assertEqual(value["payload"]["status"], "located")
                self.assertEqual((self.root / ".git/config").read_bytes(), config_before)
                self.assertFalse(marker.exists(), "a read-only observer executed project code")

    def test_missing_blob_never_launches_a_promisor_transport(self):
        git, oid = self.git_fixture()
        args = ["cat-file", "blob", oid + ":app.py"]
        self.assertEqual(context.git_read(self.root, args, self.budget()), self.source.read_bytes())
        marker = self.base / "transport-executed"
        transport = self.base / "local-transport"
        transport.write_text("#!" + sys.executable + "\n"
            + "with open(" + repr(str(marker)) + ", 'a') as f: f.write('executed\\n')\n"
            + "raise SystemExit(1)\n", encoding="utf-8")
        transport.chmod(0o700)
        git("config", "remote.origin.promisor", "true")
        git("config", "remote.origin.url", "ext::" + str(transport))
        git("config", "protocol.ext.allow", "always")
        blob = git("hash-object", "app.py")
        (self.root / ".git/objects" / blob[:2] / blob[2:]).rename(self.base / "held-blob")
        env = {"GIT_NO_LAZY_FETCH": "0"}
        with patch.dict(os.environ, env):
            ordinary = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, timeout=5)
            self.assertNotEqual(ordinary.returncode, 0)
            self.assertTrue(marker.exists(), "the missing-object fixture must reach its local transport")
            marker.unlink()
            with self.assertRaises(ValueError):
                context.git_read(self.root, args, self.budget())
            self.assertFalse(marker.exists(), "read-only observation must not fetch missing objects")

    def test_normal_no_graph_no_kb_then_explicit_cache(self):
        result = self.query(binding=None)
        self.assertEqual(result["entries"]["app.py"]["definitions"], [{"name": "value", "line": 1}])
        self.assertEqual(result["graph"]["status"], "absent")
        self.assertFalse(self.home.exists())
        self.refresh()
        self.assertEqual(self.query()["reused_paths"], ["app.py"])
        objects = list(self.home.rglob("*.json"))
        self.assertTrue(objects)
        self.assertFalse(any("return 1" in p.read_text(encoding="utf-8") for p in objects))

    def test_default_nongit_inventory_keeps_configuration_without_text_suffix(self):
        (self.root / "setup.cfg").write_text("[options]\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("generated/\n", encoding="utf-8")
        names, complete = context.source_inventory(self.root, {}, self.budget())
        self.assertTrue(complete)
        self.assertIn("setup.cfg", names)
        self.assertIn(".gitignore", names)

    def test_same_size_same_time_body_changes_and_delete_rename(self):
        self.refresh()
        old = self.source.stat()
        self.source.write_text("def value():\n    return 2\n", encoding="utf-8")
        os.utime(self.source, ns=(old.st_atime_ns, old.st_mtime_ns))
        result = self.query()
        self.assertEqual(result["reused_paths"], [])
        self.assertEqual(result["sources"]["app.py"]["sha256"], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.source.rename(self.root / "renamed.py")
        result = self.query()
        self.assertEqual(result["sources"]["app.py"]["availability"], "missing")
        self.assertNotIn("app.py", result["entries"])
        self.assertIn("renamed.py", self.query(paths=[])["entries"])

    def test_corrupt_pointer_falls_back_source(self):
        self.refresh()
        pointer = next(self.home.rglob("current.json"))
        pointer.write_text("{broken", encoding="utf-8")
        result = self.query()
        self.assertEqual(result["reused_paths"], [])
        self.assertIn("app.py", result["entries"])

    def test_configuration_and_missing_membership_invalidate(self):
        self.refresh()
        (self.root / "pyproject.toml").write_text('[project]\nname="changed"\n', encoding="utf-8")
        self.assertEqual(self.query()["reused_paths"], [])
        result = self.query(paths=["absent.py", "app.py"])
        old_version = result["sourceVersion"]
        (self.root / "absent.py").write_text("x=1\n", encoding="utf-8")
        self.assertNotEqual(self.query(paths=["absent.py", "app.py"])["sourceVersion"], old_version)

    def test_concurrent_writers_do_not_overwrite_new_pointer(self):
        self.refresh()
        self.source.write_text("def value():\n    return 2\n", encoding="utf-8")
        barrier = threading.Barrier(2)
        original = os.open
        results = []
        def sync_open(path, flags, *args, **kwargs):
            if path == ".guard.lock":
                barrier.wait(timeout=3)
            return original(path, flags, *args, **kwargs)
        def writer():
            results.append(context.refresh(self.root, self.params, self.budget()))
        with patch.object(os, "open", side_effect=sync_open):
            threads = [threading.Thread(target=writer) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
        self.assertEqual(len(results), 2)
        self.assertEqual(sum(r["cache_status"] == "published" for r in results), 1)
        self.assertTrue(all(r["cache_status"] in {"published", "conflict", "unavailable"} for r in results))
        self.assertEqual(self.query()["reused_paths"], ["app.py"])

    def test_understand_edges_require_project_and_source_match(self):
        raw = hashlib.sha256(self.source.read_bytes()).hexdigest()
        graph = {"version": "1.0.0", "project": {"gitCommitHash": "a" * 40}, "nodes": [
            {"id": "one", "filePath": "app.py"}, {"id": "two", "filePath": "app.py"}], "edges": [{"source": "one", "target": "two"}]}
        marks = {"version": "1.0.0", "gitCommitHash": "a" * 40, "files": {"app.py": {"contentHash": raw}}}
        (self.root / "graph.json").write_text(json.dumps(graph), encoding="utf-8")
        (self.root / "marks.json").write_text(json.dumps(marks), encoding="utf-8")
        result = self.query(graph="graph.json", fingerprints="marks.json", baseline="a" * 40)
        self.assertEqual(result["graph"]["edges"][0]["assessment"], "inference")
        self.source.write_text("def value():\n    return 2\n", encoding="utf-8")
        self.assertEqual(self.query(graph="graph.json", fingerprints="marks.json", baseline="a" * 40)["graph"]["edges"], [])

    def test_worktree_identity_and_readonly_no_state(self):
        other = self.base / "other"
        other.mkdir()
        with self.assertRaises(ValueError):
            context.query(other, self.params, self.budget())
        self.assertFalse(self.home.exists())

    def test_symlink_secret_syntax_and_unsupported_language(self):
        (self.root / "escape.py").symlink_to(self.source)
        (self.root / ".env").write_text("TOKEN=private", encoding="utf-8")
        (self.root / "bad.py").write_text("def broken(:", encoding="utf-8")
        (self.root / "app.kt").write_text("fun value() = 1", encoding="utf-8")
        result = self.query(paths=["escape.py", ".env", "bad.py", "app.kt"])
        self.assertEqual(result["sources"]["escape.py"]["availability"], "unreadable")
        self.assertEqual(result["sources"][".env"]["availability"], "excluded")
        self.assertTrue(result["entries"]["app.kt"]["adapter"].startswith(("syntax:kotlin:", "lexical:")))
        self.assertIn("parse unavailable", result["entries"]["bad.py"]["unknown"][0])

    def test_expired_budget_no_write_or_publish(self):
        result = context.refresh(self.root, self.params, EvaluationBudget(time.monotonic() - 1))
        self.assertFalse(result["persisted"])
        self.assertFalse(self.home.exists())

    def test_actual_cli_physical_readonly(self):
        # CPython audit catches transient writes, not merely a clean final snapshot.
        script = '''import os, runpy, sys
sys.dont_write_bytecode = True
def audit(event, args):
    if event == "open" and ((isinstance(args[1], str) and any(c in args[1] for c in "wax+")) or (isinstance(args[2], int) and args[2] & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND))):
        raise RuntimeError("write during query")
    if event in {"os.mkdir", "os.remove", "os.rename", "os.rmdir"}:
        raise RuntimeError("mutation during query")
sys.path.insert(0, sys.argv[1]); sys.addaudithook(audit)
sys.argv = [sys.argv[1]+"/engineering_entry.py", "query", "context", "--root", sys.argv[2], "--input-json", '{"paths":["app.py"]}']
runpy.run_path(sys.argv[0], run_name="__main__")
'''
        p = subprocess.run([sys.executable, "-S", "-B", "-c", script, str(ROOT / "scripts/kb"), str(self.root)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(json.loads(p.stdout)["payload"]["status"], "located")
        self.assertFalse(self.home.exists())

    def test_immutable_baseline_overlay_and_git_ignore_are_separate(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.root), *args], text=True,
                encoding="utf-8", errors="replace", stderr=subprocess.DEVNULL).strip()
        git("init")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.com")
        (self.root / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
        git("add", "app.py", ".gitignore")
        git("commit", "-m", "baseline")
        oid = git("rev-parse", "HEAD")
        old = hashlib.sha256(self.source.read_bytes()).hexdigest()
        baseline = context.refresh(self.root, {**self.params, "revision": oid}, self.budget())
        self.assertTrue(baseline["persisted"], baseline)
        self.source.write_text("def value():\n    return 2\n", encoding="utf-8")
        (self.root / "ignored.py").write_text("PRIVATE=1\n", encoding="utf-8")
        self.refresh()
        self.assertNotEqual(self.query()["sources"]["app.py"]["sha256"], old)
        current = self.query(revision=oid)
        self.assertEqual(current["sources"]["app.py"]["sha256"], old)
        self.assertIn("app.py", current["reused_paths"])
        self.assertNotIn("ignored.py", self.query(paths=[])["entries"])
        self.assertNotEqual(context.cache_location(self.root, self.binding)[1],
                            context.cache_location(self.root, self.binding, oid)[1])

    def test_project_capacity_includes_other_overlays_without_eviction(self):
        self.refresh()
        base, selected = context.cache_location(self.root, self.binding)
        other = base / selected.rsplit("/", 1)[0] / "overlay-other"
        other.mkdir()
        with (other / "occupied.detail.json").open("wb") as stream:
            stream.truncate(64 * 1024 * 1024)
        pointer = (base / selected / "current.json").read_bytes()
        self.source.write_text("def value():\n    return 2\n", encoding="utf-8")
        result = context.refresh(self.root, self.params, self.budget())
        self.assertFalse(result["persisted"])
        self.assertEqual((base / selected / "current.json").read_bytes(), pointer)
        self.assertEqual((other / "occupied.detail.json").stat().st_size, 64 * 1024 * 1024)

    def test_parse_failure_is_not_published_as_successful_cache(self):
        self.source.write_text("def broken(:\n", encoding="utf-8")
        result = context.refresh(self.root, self.params, self.budget())
        self.assertFalse(result["persisted"])
        self.assertEqual(result["cache_status"], "parse_unavailable")
        self.assertFalse(self.home.exists())
        self.source.write_text("def value():\n    return 1\n", encoding="utf-8")
        self.refresh()
