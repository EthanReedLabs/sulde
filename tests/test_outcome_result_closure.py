"""Actual result consumption across the existing producer, goals and closeout.

These are isolated constructed products, not claims about old business defects
or real model adoption. The oracle reads output, never the provider's success.
"""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from tests import test_engineering_phase2 as fixture


class OutcomeResultClosureTests(unittest.TestCase):
    def setUp(self):
        self.project = fixture.Project()
        self.project.setUp()
        self.addCleanup(self.project.doCleanups)
        self.root = self.project.root
        self.project.put("GOAL.md", "Export JSON value 2 so a separate consumer can use it.")
        self.project.put("FEEDBACK.md", "The internal test passes; the required export is absent.")
        self.project.put("REVIEW.md", "Read the real export through an independent process.")
        self.project.put("exporter.py", "def export():\n    return {'value': 2}\n"
                         "if __name__ == '__main__':\n    export()\n")
        self.project.put("consumer.py", "import json\nfrom pathlib import Path\n"
                         "print(json.loads(Path('export.json').read_text())['value'])\n")
        self.project.put("test_result.py", "import json, unittest\nfrom pathlib import Path\n"
                         "from exporter import export\nclass Result(unittest.TestCase):\n"
                         " def test_export(self):\n"
                         "  export()\n"
                         "  self.assertTrue(Path('export.json').is_file())\n"
                         "  self.assertEqual(json.loads(Path('export.json').read_text()), {'value': 2})\n")
        self.definition = self.project.definition
        self.definition["requirements"].append({
            "id": "R2", "version": "1", "required": True,
            "description": "A separate consumer reads the persisted export",
            "scope": "isolated local persistence and readback",
            "source": self.ref("GOAL.md"),
        })
        self.definition["goals"] = [{
            "id": "G1", "version": "1", "required": True,
            "description": "The exported value is available to its consumer",
            "acceptance": "Consumer reads value 2 from the actual JSON; a constant test is insufficient.",
            "source": self.ref("GOAL.md"), "requirement_ids": ["R1", "R2"],
        }]

    def ref(self, name):
        return {"path": name, "sha256": self.project.sha(name)}

    def cli(self, action, operation, parameters):
        done = subprocess.run([
            sys.executable, "-B", str(fixture.ROOT / "scripts/kb/engineering_entry.py"),
            action, operation, "--root", str(self.root), "--input-json", json.dumps(parameters),
        ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)["payload"]

    def history(self):
        return fixture.evidence.receipts(self.root, self.project.binding, fixture.budget())

    def save(self, request):
        return self.cli("record", "requirements", {
            "binding": self.project.binding, "request_id": request,
            "expected_revision": len(self.history()), "definition": self.definition,
        })

    def result(self):
        return self.cli("query", "closeout", {"binding": self.project.binding})

    def feedback(self, payload, request):
        return self.cli("record", "goal-feedback", {
            "binding": self.project.binding, "request_id": request,
            "expected_revision": len(self.history()), "feedback": payload,
        })

    def produce_result(self):
        selected = fixture.verification.plan(["exporter.py"], {"exporter.py": ["test_result"]})
        selected.update(binding=self.project.binding, inputs=["exporter.py", "consumer.py", "test_result.py", "GOAL.md"],
                        argv=[sys.executable, "-m", "unittest", "test_result"], adapter="unittest", timeout_seconds=10)
        rc, row = fixture.verification.run_v3(selected, root=self.root, evidence_dir=self.root / "evidence")
        path = "evidence/" + row["run_id"] + "/evidence.json"
        self.definition["associations"].append({
            "requirement_id": "R2", "requirement_version": "1", **self.ref(path),
            "case_id": "test_result.Result.test_export",
            "assertion": {"method": "assertTrue", "expected_sha256": fixture.digest(True)},
        })
        return rc, row

    def consume(self):
        return subprocess.run([sys.executable, "-B", "consumer.py"], cwd=self.root,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)

    def fix_export(self):
        self.project.put("exporter.py", "import json\nfrom pathlib import Path\n"
                         "def export():\n"
                         "    Path('export.json').write_text(json.dumps({'value': 2}), encoding='utf-8')\n"
                         "if __name__ == '__main__':\n    export()\n")

    def test_valid_control_and_fault_have_distinct_consumer_results(self):
        # The control establishes the same fixture/oracle before injecting the
        # omitted persistence variant. Neither variant is historical production.
        self.fix_export()
        self.assertEqual(self.produce_result()[0], 0)
        good = self.consume()
        self.assertEqual((good.returncode, good.stdout.strip()), (0, "2"))
        (self.root / "export.json").unlink()
        self.project.put("exporter.py", "def export():\n    return {'value': 2}\n")
        rc, _ = self.produce_result()
        self.assertNotEqual(rc, 0)
        self.assertNotEqual(self.consume().returncode, 0)

    def test_green_proxy_then_real_failure_repair_and_current_closeout(self):
        self.assertEqual(self.project.produce()[0], 0)
        self.save("initial")
        self.assertNotEqual(self.result()["status"], "complete")
        concern = self.feedback({
            "goal_id": "G1", "goal_version": "1", "kind": "concern",
            "summary": "The consumer cannot read the missing export.",
            "source": self.ref("FEEDBACK.md"), "origin": "agent_observed",
        }, "missing-result")
        self.assertEqual(self.result()["status"], "incomplete")
        rc, _ = self.produce_result()
        self.assertNotEqual(rc, 0)
        failed = copy.deepcopy(self.definition["associations"][-1])
        failed_bytes = (self.root / failed["path"]).read_bytes()
        self.save("observed-failure")
        self.assertNotEqual(self.result()["status"], "complete")

        self.fix_export()
        self.assertEqual(self.produce_result()[0], 0)
        observed = self.consume()
        self.assertEqual((observed.returncode, observed.stdout.strip()), (0, "2"))
        self.definition["associations"][-1].update(
            supersedes=[failed["sha256"]], supersedes_reason="Persistence implemented; same consumer oracle now succeeds.")
        self.save("repaired")
        # Mechanical behavior passes, but the original concern still exists.
        self.assertEqual(self.result()["status"], "incomplete")
        self.feedback({
            "goal_id": "G1", "goal_version": "1", "kind": "review",
            "summary": "An independent consumer process reads the persisted value 2.",
            "source": self.ref("REVIEW.md"), "assessment": "agent_supported",
            "evidence": [self.ref("export.json")], "resolves": [concern["sha256"]],
            "method_change": "Replaced constant-only verification with persistence and consumer readback.",
        }, "result-review")
        final = self.result()
        self.assertEqual(final["status"], "complete")
        self.assertEqual(final["goal_alignment"]["status"], "agent_assessed")
        self.assertEqual(final["completion_boundary"]["semantic_verification"], "not_inferred")
        self.assertFalse(final["accepted"])
        self.assertFalse(final["business_authority"])
        self.assertEqual((self.root / failed["path"]).read_bytes(), failed_bytes)
        # A later source/result drift cannot retain that earlier completed goal.
        self.project.put("export.json", '{"value": 999}')
        self.assertEqual(self.consume().stdout.strip(), "999")
        self.assertNotEqual(self.result()["status"], "complete")

    def test_verified_experience_changes_a_different_task_actual_verification(self):
        spec = importlib.util.spec_from_file_location("outcome_experience", fixture.ROOT / "scripts/kb/agent-experience.py")
        experience = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(experience)
        self.fix_export()
        rc, evidence = self.produce_result()
        self.assertEqual(rc, 0)
        actual = self.consume()
        self.assertEqual((actual.returncode, actual.stdout.strip()), (0, "2"))
        home = self.root / "private-experience"
        record = experience.build_record(
            task_id="previous-task", run_id=evidence["run_id"], project_id="fixture", session_id="s1",
            task_instance_id="i1", problem_type="result_consumption",
            symptom="export returns success without persistence", handling="verify consumer readback",
            outcome="verified", result="consumer process reads expected value", source_summary="constructed isolated result probe",
            evidence=[experience.evidence_item("consumer_probe", "real local consumer result", {"rc": actual.returncode, "value": actual.stdout.strip()})],
            occurred_at="2026-10-31T00:00:00+00:00", recommended_tests=["test_result"],
            affected_components=["exporter"],
        )
        experience.record(home, record)
        recalled = experience.recall(home, problem_type="result_consumption",
                                    symptom="export persistence", now="2026-10-31T01:00:00+00:00", ttl_seconds=86400)
        self.assertEqual(recalled["strategy"]["recommended_tests"], ["test_result"])
        later = {**self.project.binding, "task_id": "different-later-task"}
        selected = fixture.verification.plan(["exporter.py"], {"exporter.py": recalled["strategy"]["recommended_tests"]})
        selected.update(binding=later, inputs=["exporter.py", "consumer.py", "test_result.py"],
                        argv=[sys.executable, "-m", "unittest", *selected["targets"]], adapter="unittest")
        later_rc, later_row = fixture.verification.run_v3(selected, root=self.root, evidence_dir=self.root / "later-evidence")
        self.assertEqual(later_rc, 0)
        self.assertNotEqual(later_row["run_id"], evidence["run_id"])
        self.assertEqual(later_row["binding"]["task_id"], "different-later-task")
        self.assertEqual(self.consume().stdout.strip(), "2")
        expired = experience.recall(home, problem_type="result_consumption", symptom="export persistence",
                                    now="2026-11-05T00:00:00+00:00", ttl_seconds=86400)
        self.assertEqual(expired["strategy"]["recommended_tests"], [])
        self.assertEqual(expired["expired_verified_excluded"], 1)
        self.assertEqual(len(experience.load_records(home)), 1)


if __name__ == "__main__":
    unittest.main()
