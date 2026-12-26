"""The real plan CLI consumes source-bound v2 experience from B's public API."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from tests import test_capability_results as results

ROOT = Path(__file__).resolve().parents[1]


class ExperienceSelectionEntryTests(unittest.TestCase):
    def test_plan_consumes_current_v2_result_and_excludes_result_drift(self):
        fixture = results.Results("test_normal_existing_case_still_completes")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        runtime = fixture.root / "scripts/kb"
        runtime.mkdir(parents=True)
        shutil.copytree(ROOT / "sulde", fixture.root / "sulde", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for path in (ROOT / "scripts/kb").glob("*.py"):
            shutil.copyfile(path, runtime / path.name)
        (fixture.root / "tests").mkdir()
        shutil.copyfile(fixture.root / "test_result.py", fixture.root / "tests/test_result_hint.py")
        rc, execution = fixture.produce(("persistence",))
        self.assertEqual(rc, 0)
        fixture.record()
        spec = importlib.util.spec_from_file_location("selection_experience", ROOT / "scripts/kb/agent-experience.py")
        experience = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(experience)
        row = experience.build_result_record(root=fixture.root, requirement_view=fixture.view(),
            actions=[fixture.ref("result.py")], adoption="reported_adopted", task_id="task",
            run_id=execution["run_id"], project_id="project", session_id="session", task_instance_id="instance",
            problem_type="test_selection", symptom="event_query.py", handling="read consumer",
            result="persistence assertion supported", source_summary="synthetic consumer case",
            recommended_tests=["tests.test_result_hint"], affected_components=["scripts/kb/event_query.py"])
        experience.record(fixture.home, row)
        self.assertEqual(experience.recall(fixture.home, problem_type="test_selection", symptom="event_query.py",
            root=fixture.root)["strategy"]["experience_ids"], [row["experience_id"]])

        def git(*arguments):
            result = subprocess.run(["git", "-c", "user.name=Selection Fixture", "-c",
                "user.email=fixture@example.com", *arguments], cwd=fixture.root,
                capture_output=True, text=True, encoding="utf-8", timeout=15, errors="replace")
            self.assertEqual(result.returncode, 0, result.stderr)

        git("init", "-q")
        git("add", ".")
        git("commit", "-qm", "valid current result control")
        path = runtime / "event_query.py"
        path.write_text(path.read_text(encoding="utf-8") + "\n# selection consumer change\n", encoding="utf-8")

        def plan():
            result = subprocess.run([sys.executable, "-B", str(runtime / "test-evidence.py"),
                "plan", "--base", "HEAD"], cwd=fixture.root,
                env={**os.environ, "SULDE_KB_HOME": str(fixture.home), "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True, text=True, encoding="utf-8", timeout=15, errors="replace")
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        current = plan()
        self.assertEqual(current["experience_recall"]["strategy"]["experience_ids"], [row["experience_id"]])
        self.assertIn("tests.test_result_hint", current["tests"])
        fixture.put("result.py", "def save(path):\n return 200\n")
        drifted = plan()["experience_recall"]
        self.assertEqual(drifted["strategy"]["experience_ids"], [])
        self.assertEqual(drifted["stale_result_links_excluded"], 1)
        self.assertEqual(len(experience.load_records(fixture.home)), 1)


if __name__ == "__main__":
    unittest.main()
