"""Source/guidance contracts on old and candidate roots; no model or installation."""
import hashlib
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(os.environ.get("SULDE_C_TEST_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
import reuse_advice as advice
import reuse_cache
import task_context as context
from engineering_contract import DEFAULT_LIMITS, EvaluationBudget, task_binding
from requirement_evidence import workspace_key


class SourceGuidanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="source-guidance-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        environment = patch.dict(os.environ, {"SULDE_HOME": str(self.base / "sulde")})
        environment.start()
        self.addCleanup(environment.stop)
        self.write("shared.py", "def normalize(value):\n    return str(value).strip()\n")
        self.write("app.py", "from shared import normalize\ndef page(value):\n    return normalize(value)\n")
        self.binding = task_binding(project_key="project", workspace_key=workspace_key(self.root),
            task_id="task", task_version="1", definition_sha256="a" * 64,
            caller_instance="session", adapter="test")
        self.params = {"binding": self.binding, "paths": ["app.py", "shared.py"]}
        self.payload = {"cwd": str(self.root), "client": "codex", "session_id": "one",
                        "task_id": "task", "task_epoch": "v1", "task_version": "1",
                        "prompt": "修复 app.py 的 normalize 结果"}

    def write(self, path, text):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text, encoding="utf-8")

    def budget(self, **limits):
        return EvaluationBudget(time.monotonic() + 3, limits={**DEFAULT_LIMITS, **limits})

    def test_normal_control_current_sources_no_graph_or_business_execution(self):
        result = context.query(self.root, self.params, self.budget())
        self.assertEqual(result["status"], "located")
        self.assertEqual(result["entries"]["app.py"]["definitions"], [{"name": "page", "line": 2}])
        self.assertEqual(result["graph"]["status"], "absent")
        self.assertFalse((self.base / "sulde").exists())
        self.assertIn('"shared.py":', advice.context("UserPromptSubmit", self.payload))

    def test_explicit_source_survives_local_inventory_limit(self):
        for number in range(40):
            self.write(f"noise/{number}.py", "x=1\n")
        result = context.query(self.root, {**self.params, "paths": ["shared.py"]}, self.budget(targets=12))
        self.assertIn("shared.py", result["entries"], result)
        self.assertFalse(result["inventory_complete"])
        self.assertEqual(result["coverage"], "partial")
        self.assertIn("continuation", result)
        self.assertTrue(result["unknowns"])

    def test_incremental_relationship_sources_and_deleted_targets(self):
        first = context.refresh(self.root, self.params, self.budget())
        self.assertEqual(first["cache_status"], "published", first)
        normal = context.query(self.root, self.params, self.budget())
        self.assertEqual(normal["reused_paths"], ["app.py", "shared.py"])
        relations = normal["relations"]
        self.assertTrue(relations)
        for row in relations:
            self.assertIn(row["evidence"], {"syntax", "name_candidate"})
            self.assertFalse(row["resolved"])
            self.assertTrue(row["extractor"])
            self.assertEqual(row["generatorVersion"], normal["generatorVersion"])
            source = row["source"]
            self.assertEqual(source["sha256"], hashlib.sha256((self.root / source["path"]).read_bytes()).hexdigest())
        before = (self.root / "shared.py").stat()
        self.write("shared.py", "def normalize(value):\n    return str(value).upper()\n")
        os.utime(self.root / "shared.py", ns=(before.st_atime_ns, before.st_mtime_ns))
        with patch.object(context, "_parse", wraps=context._parse) as parse:
            changed = context.query(self.root, self.params, self.budget())
        self.assertEqual([call.args[0] for call in parse.call_args_list], ["shared.py"])
        self.assertEqual(changed["reused_paths"], ["app.py"])
        self.assertNotEqual(changed["sourceVersion"], first["sourceVersion"])
        (self.root / "shared.py").rename(self.root / "renamed.py")
        deleted = context.query(self.root, self.params, self.budget())
        self.assertFalse(any(r.get("target", {}).get("path") == "shared.py" for r in deleted["relations"]))
        self.assertTrue(any("dynamic" in text for text in deleted["unknowns"]))

    def test_optional_discovery_failure_keeps_explicit_valid_source(self):
        normal = context.query(self.root, self.params, self.budget())
        self.assertIn("app.py", normal["entries"])
        with patch.object(context, "source_inventory", side_effect=PermissionError("fixture directory failure")):
            result = context.query(self.root, self.params, self.budget())
        self.assertEqual(set(result["entries"]), {"app.py", "shared.py"})
        self.assertFalse(result["inventory_complete"])
        self.assertTrue(result["continuation"]["unseen_membership"])

    def test_source_change_during_revalidation_removes_old_endpoint(self):
        original = context.source_snapshot
        calls = 0
        def changing(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.write("shared.py", "def unrelated(value):\n    return value\n")
            return original(*args, **kwargs)
        with patch.object(context, "source_snapshot", side_effect=changing):
            result = context.query(self.root, self.params, self.budget())
        self.assertIn("shared.py", result["stale_paths"])
        self.assertNotIn("shared.py", result["entries"])
        self.assertFalse(any(r["target"].get("path") == "shared.py" for r in result["relations"]))

    def test_generator_and_optional_parser_failure_are_explicit(self):
        self.assertEqual(context.refresh(self.root, self.params, self.budget())["cache_status"], "published")
        with patch.object(context, "generator", return_value="b" * 64):
            self.assertEqual(context.query(self.root, self.params, self.budget())["reused_paths"], [])
        self.write("client.js", "export function load() { return client.send(); }\n")
        self.assertIn("client.js", context.query(self.root, {"paths": ["client.js"]}, self.budget())["entries"])
        with patch("reuse_languages._grammar", side_effect=ImportError("fixture parser unavailable")):
            missing = context.query(self.root, {"paths": ["client.js"]}, self.budget())
        self.assertEqual(missing["entries"]["client.js"]["adapter"], "lexical:parser_unavailable")
        self.assertEqual(missing["relations"], [])
        parser = Mock()
        parser.parse.side_effect = TimeoutError("fixture parser timeout")
        with patch("reuse_languages._grammar", return_value=(lambda *args, **kwargs: parser, object())):
            timed = context.refresh(self.root, {**self.params, "paths": ["client.js"]}, self.budget())
        self.assertEqual(timed["cache_status"], "parse_unavailable")
        self.assertFalse(timed["persisted"])

    def test_same_task_guidance_reuses_source_and_refreshes_affected_rule(self):
        self.write("AGENTS.md", "Use explicit failures.\n")
        first = advice.context("UserPromptSubmit", self.payload)
        self.assertIn('"AGENTS.md"', first)
        self.assertEqual(advice.context("UserPromptSubmit", self.payload), "")
        self.write("unrelated.py", "NEW=1\n")
        self.assertEqual(advice.context("UserPromptSubmit", self.payload), "")
        self.write("AGENTS.md", "Use explicit failures and release resources.\n")
        updated = advice.context("UserPromptSubmit", self.payload)
        self.assertIn('"AGENTS.md"', updated)
        self.assertNotEqual(first, updated)
        self.assertEqual(advice.context("UserPromptSubmit", self.payload), "")
        next_version = {**self.payload, "task_version": "2"}
        self.assertTrue(advice.context("UserPromptSubmit", next_version))

    def test_package_contains_static_caller_and_release_locations_not_adoption(self):
        self.write("screen.py", "from app import page\ndef display(resource):\n    try:\n        return page(resource)\n    finally:\n        resource.close()\n")
        text = advice.context("UserPromptSubmit", self.payload)
        self.assertIn('"screen.py":', text)
        self.assertIn("结果", text)
        self.assertIn("释放", text)
        state = reuse_cache.load(reuse_cache.key(self.payload, self.root))[0]
        self.assertNotIn("adopted", str(state))
        self.assertNotIn("verified", str(state))
        observed = reuse_cache.guidance_observation(state, "reuse-prompt")
        self.assertEqual(observed["provided"], "return_prepared")
        for key in ("loaded", "agent_disposition", "independent_outcome"):
            self.assertEqual(observed[key], "unobserved")

    def test_actual_cli_and_hook_deliver_current_source_without_adoption_claim(self):
        env = {**os.environ, "SULDE_ACTIVE_RUNTIME_ROOT": str(ROOT), "SULDE_SOURCE_ROOT": str(ROOT),
               "PYTHONDONTWRITEBYTECODE": "1"}
        command = [sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"), "query", "context",
                   "--root", str(self.root), "--input-json", json.dumps({"paths": self.params["paths"]})]
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, result.stderr)
        body = json.loads(result.stdout)
        self.assertEqual(body["payload"]["status"], "located")
        self.assertTrue(body["payload"]["relations"])
        self.assertFalse((self.base / "sulde").exists())
        hook = [sys.executable, "-B", str(ROOT / "integrations/codex/plugins/sulde/scripts/user-prompt-submit.py")]
        first = subprocess.run(hook, input=json.dumps(self.payload), env=env, capture_output=True, text=True, timeout=5, encoding="utf-8", errors="replace")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn('"shared.py":', json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"])
        again = subprocess.run(hook, input=json.dumps(self.payload), env=env, capture_output=True, text=True, timeout=5, encoding="utf-8", errors="replace")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("[Sulde 主动复用辅助", again.stdout)

    def test_existing_consumer_normal_failure_and_finally_release(self):
        self.write("screen.py", "from app import page\ndef display(resource):\n    try:\n        return page(resource.value)\n    finally:\n        resource.close()\n")
        self.write("shared.py", "def normalize(value):\n    if value is None:\n        raise ValueError('missing')\n    return str(value).strip()\n")
        # The production module under test observes this fixture; the independent
        # subprocess consumes its actual return/failure and release behavior.
        probe = """from screen import display
class Resource:
    def __init__(self, value): self.value, self.closed = value, False
    def close(self): self.closed = True
normal = Resource(' a ')
assert display(normal) == 'a' and normal.closed
failed = Resource(None)
try: display(failed)
except ValueError: pass
else: raise AssertionError('expected explicit failure')
assert failed.closed
"""
        result = subprocess.run([sys.executable, "-B", "-c", probe], cwd=self.root,
                                capture_output=True, text=True, timeout=5, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = advice.context("UserPromptSubmit", self.payload)
        self.assertIn('"screen.py":', text)

    def test_long_references_keep_critical_method_and_explicit_truncation(self):
        directory = "a" * 160 + "/" + "b" * 160
        self.write(directory + "/AGENTS.md", "Read callers and cleanup.\n")
        self.write(directory + "/app.py", "def page():\n    return 1\n")
        for number in range(4):
            self.write(directory + "/" + str(number) + "x" * 190 + ".py",
                       f"def normalize{number}(value):\n    return value\n")
        payload = {**self.payload, "prompt": "修复 " + directory + "/app.py normalize0 normalize1 normalize2 normalize3"}
        text = advice.context("UserPromptSubmit", payload)
        self.assertLessEqual(len(text), 2500)
        self.assertIn("职责、状态归属、生命周期", text)
        self.assertIn("不预建大基类", text)
        self.assertIn("输出已截断", text)


if __name__ == "__main__":
    unittest.main()
