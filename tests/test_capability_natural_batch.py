"""Natural labels exercise the CLI protocol, not real Agent adoption or benefit."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests import test_capability_results as fixtures


ROOT = Path(__file__).resolve().parents[1]


class NaturalBatchTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.Results("test_normal_existing_case_still_completes")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.definition = copy.deepcopy(self.fixture.definition)

    def samples(self, task, configuration, *, cases=("persistence",), kind="natural"):
        fixture = self.fixture
        fixture.binding = fixtures.task_binding(
            project_key="project", workspace_key=fixtures.evidence.workspace_key(fixture.root),
            task_id=task, task_version="1", definition_sha256=fixtures.digest(task),
            caller_instance="session", adapter="test-cli")
        fixture.definition = copy.deepcopy(self.definition)
        fixture.definition.update(binding=fixture.binding, associations=[])
        code, run = fixture.produce(cases)
        self.assertEqual(code, 0)
        fixture.record()
        return [fixture.sample(run, case_id="test_result.Result.test_" + case,
                               kind=kind, configuration=configuration) for case in cases]

    def cli(self, samples, *, root=None):
        root = root or self.fixture.root
        before = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in root.rglob("*") if p.is_file()}
        done = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
             "query", "closeout", "--root", str(root), "--input-json",
             json.dumps({"evaluation_samples": samples})],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        after = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in root.rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        result = json.loads(done.stdout)["payload"]
        self.assertFalse(result["persisted"])
        self.assertFalse(result["business_authority"])
        self.assertEqual(result["model_calls_started"], 0)
        self.assertEqual(result["causal_benefit"], "not_established")
        return result

    def test_cli_missing_usage_preserves_observed_quality(self):
        result = self.cli(self.samples("task-a", "configuration-a"))
        self.assertEqual(result["samples"][0]["quality"],
                         {"state": "observed", "value": "supported"})
        self.assertEqual(result["usage"]["metrics"]["input_tokens"],
                         {"state": "unknown", "value": None})
        self.assertEqual(result["batch_status"], "insufficient_samples")

    def test_cli_three_natural_labelled_tasks_and_two_configurations(self):
        samples = [*self.samples("task-a", "configuration-a"),
                   *self.samples("task-b", "configuration-a"),
                   *self.samples("task-c", "configuration-b")]
        result = self.cli(samples)
        self.assertEqual(len({s["binding"]["task_id"] for s in samples}), 3)
        self.assertEqual(len({s["run_id"] for s in samples}), 3)
        self.assertEqual(result["sample_count"], 3)
        self.assertEqual(result["evaluable_natural_samples"], 3)
        self.assertEqual(result["known_configurations"], 2)
        self.assertEqual(result["batch_status"], "sufficient_for_descriptive_review")
        self.assertTrue(all(s["quality"] == {"state": "observed", "value": "supported"}
                            for s in result["samples"]))

    def test_cli_synthetic_labels_do_not_count_as_natural(self):
        samples = [*self.samples("task-a", "configuration-a", kind="synthetic"),
                   *self.samples("task-b", "configuration-a", kind="synthetic"),
                   *self.samples("task-c", "configuration-b", kind="synthetic")]
        result = self.cli(samples)
        self.assertEqual(result["sample_count"], 3)
        self.assertEqual(result["evaluable_natural_samples"], 0)
        self.assertEqual(result["known_configurations"], 0)
        self.assertEqual(result["batch_status"], "insufficient_samples")
        self.assertTrue(all(s["quality"]["state"] == "observed" for s in result["samples"]))

    def test_cli_case_threshold_does_not_establish_independent_task_count(self):
        samples = self.samples("task-a", "configuration-a",
                               cases=("persistence", "consumption", "recovery"))
        result = self.cli(samples)
        self.assertEqual(result["evaluable_natural_samples"], 3)
        self.assertEqual(result["known_configurations"], 1)
        self.assertEqual(result["batch_status"], "insufficient_samples")
        self.assertEqual(len({s["run_id"] for s in samples}), 1)
        self.assertEqual(len({s["binding"]["task_id"] for s in samples}), 1)

        samples += self.samples("task-b", "configuration-b")
        result = self.cli(samples)
        # The existing machine threshold counts (run, case); the human review
        # still has only two tasks/runs, below the separate three-task criterion.
        self.assertEqual(result["evaluable_natural_samples"], 4)
        self.assertEqual(result["known_configurations"], 2)
        self.assertEqual(result["batch_status"], "sufficient_for_descriptive_review")
        self.assertEqual(len({s["binding"]["task_id"] for s in samples}), 2)
        self.assertEqual(len({s["run_id"] for s in samples}), 2)

    def test_cli_copied_receipts_cannot_borrow_quality_from_another_root(self):
        samples = self.samples("task-a", "configuration-a")
        temporary = tempfile.TemporaryDirectory(prefix="outcome-other-root-")
        self.addCleanup(temporary.cleanup)
        other = Path(temporary.name).resolve()
        shutil.copytree(self.fixture.root, other, dirs_exist_ok=True)
        self.assertNotEqual(fixtures.evidence.workspace_key(other), samples[0]["binding"]["workspace_key"])
        result = self.cli(samples, root=other)
        self.assertEqual(result["samples"][0]["quality"], {"state": "unknown", "value": None})
        self.assertEqual(result["samples"][0]["validity"], "unconfirmed")
        self.assertIn("sample_sources_unavailable_stale_or_unbound", result["samples"][0]["limitations"])
        self.assertEqual(result["evaluable_natural_samples"], 0)
        self.assertEqual(result["batch_status"], "insufficient_samples")


if __name__ == "__main__":
    unittest.main()
