"""Outcome checks, occurrence joins and no-model evaluation through real readers."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
from engineering_contract import EvaluationBudget, digest, task_binding
import engineering_entry as entry
import requirement_evidence as evidence
import task_closeout as closeout
import task_issues as issues
import verification_plan as verification


def budget():
    return EvaluationBudget(time.monotonic() + 5)


class Results(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.put("SPEC.md", "Save exact result; the consumer reads it; recovery keeps state.")
        self.put("result.py", "def save(path):\n path.write_text('saved')\n return 200\n")
        self.put("test_result.py", "import unittest\nfrom pathlib import Path\nfrom result import save\nclass Result(unittest.TestCase):\n def test_delivery(self):\n  self.assertEqual(save(Path('result.txt')), 200)\n def test_persistence(self):\n  path=Path('persisted.txt')\n  path.unlink(missing_ok=True)\n  save(path)\n  self.assertEqual(path.read_text() if path.exists() else None, 'saved')\n def test_consumption(self):\n  path=Path('consumed.txt')\n  path.unlink(missing_ok=True)\n  save(path)\n  self.assertEqual('UI:'+path.read_text() if path.exists() else None, 'UI:saved')\n def test_recovery(self):\n  path=Path('recovered.txt')\n  path.unlink(missing_ok=True)\n  from unittest import mock\n  with mock.patch.object(Path, 'write_text', side_effect=OSError('injected write failure')):\n   with self.assertRaises(OSError): save(path)\n  self.assertFalse(path.exists())\n  save(path)\n  self.assertTrue(path.exists())\n")
        self.binding = task_binding(project_key="project", workspace_key=evidence.workspace_key(self.root),
            task_id="task", task_version="1", definition_sha256=digest("task"), caller_instance="session", adapter="test-cli")
        self.definition = {"binding": self.binding, "requirements": [{"id": "R1", "version": "1", "required": True,
            "scope": "result consumed", "description": "Saved result reaches consumer", "source": self.ref("SPEC.md")}], "associations": []}
        self.target = issues.make_target(adapter="test-cli", workspace_key=evidence.workspace_key(self.root),
            session_id="session", task_id="task", task_version="1")

    def put(self, path, text):
        (self.root / path).write_text(text, encoding="utf-8")

    def ref(self, path):
        return {"path": path, "sha256": hashlib.sha256((self.root / path).read_bytes()).hexdigest()}

    def produce(self, tests=("delivery",), checks=None):
        selected = verification.plan(["result.py"], {"result.py": ["test_result"]})
        selected.update(binding=self.binding, inputs=["result.py", "test_result.py", "SPEC.md"],
            argv=[sys.executable, "-m", "unittest", *["test_result.Result.test_" + t for t in tests]], adapter="unittest")
        rc, row = verification.run_v3(selected, root=self.root, evidence_dir=self.root / "evidence")
        for test in tests:
            assertion = {"method": "assertTrue", "expected_sha256": digest(True)} if test == "recovery" else {
                "method": "assertEqual", "expected_sha256": digest({"delivery": 200, "persistence": "saved", "consumption": "UI:saved"}[test])}
            link = {"requirement_id": "R1", "requirement_version": "1",
                    **self.ref("evidence/" + row["run_id"] + "/evidence.json"),
                    "case_id": "test_result.Result.test_" + test, "assertion": assertion}
            if checks and test in checks:
                link["result_check"] = checks[test]
            self.definition["associations"].append(link)
        return rc, row

    def view(self):
        return evidence.project(self.root, self.definition, budget())

    def record(self):
        return evidence.record(self.root, self.binding, "requirements", "requirements", 0, self.definition, budget())

    def issue(self, request="issue"):
        return issues.record_issue(self.home, target=self.target, request_id=request, kind="outcome_violation",
            invariant="consumer-result", summary="Result was accepted without persistence", source_version="baseline",
            subject_sha256=digest("save"), origin="baseline_defect")["issue"]

    def test_normal_existing_case_still_completes(self):
        self.assertEqual(self.produce()[0], 0)
        self.assertEqual(closeout.assess(self.view())["status"], "complete")

    def test_delivery_green_does_not_complete_missing_result_checks(self):
        self.definition["requirements"][0]["result_checks"] = ["persistence", "consumption", "failure_recovery"]
        self.assertEqual(self.produce()[0], 0)
        self.assertEqual(closeout.assess(self.view())["status"], "unverified")

    def test_trivial_assertion_label_is_declared_coverage_never_semantic_success(self):
        self.definition["requirements"][0]["result_checks"] = ["persistence"]
        self.put("test_result.py", "import unittest\nclass Result(unittest.TestCase):\n def test_persistence(self): self.assertEqual(1, 1)\n")
        self.produce(("persistence",), {"persistence": "persistence"})
        self.definition["associations"][0]["assertion"]["expected_sha256"] = digest(1)
        view = self.view()
        check = view["requirements"][0]["result_assessment"][0]
        self.assertEqual(check["coverage"], "declared_case_assertion_not_semantic_verification")
        self.assertEqual(check["semantic_verification"], "not_inferred")
        outcome = closeout.assess(view)
        self.assertFalse(outcome["accepted"])
        self.assertEqual(outcome["completion_boundary"]["semantic_verification"], "not_inferred")
        self.assertFalse((self.root / "persisted.txt").exists())

    def test_exit_only_result_label_has_no_case_or_business_support(self):
        self.definition["requirements"][0]["result_checks"] = ["persistence"]
        selected = verification.plan(["result.py"], {"result.py": ["test_result"]})
        selected.update(binding=self.binding, inputs=["result.py", "SPEC.md"], argv=[sys.executable, "-c", "pass"], adapter="exit-only")
        rc, row = verification.run_v3(selected, root=self.root, evidence_dir=self.root / "evidence")
        self.assertEqual(rc, 0)
        self.definition["associations"] = [{"requirement_id": "R1", "requirement_version": "1",
            **self.ref("evidence/" + row["run_id"] + "/evidence.json"), "case_id": "trivial",
            "result_check": "persistence", "assertion": {"method": "assertTrue", "expected_sha256": digest(True)}}]
        self.assertEqual(closeout.assess(self.view())["status"], "unverified")

    def test_real_persistence_consumer_and_recovery_cases_close_each_check(self):
        self.definition["requirements"][0]["result_checks"] = ["persistence", "consumption", "failure_recovery"]
        self.assertEqual(self.produce(("persistence", "consumption", "recovery"),
            {"persistence": "persistence", "consumption": "consumption", "recovery": "failure_recovery"})[0], 0)
        view = self.view()
        self.assertEqual([r["assessment"] for r in view["requirements"][0]["result_assessment"]], ["supported"] * 3)
        self.assertEqual(closeout.assess(view)["status"], "complete")
        self.put("result.py", "def save(path):\n return 200\n")
        self.assertEqual(closeout.assess(self.view())["status"], "unverified")
        self.definition["associations"] = []
        self.assertNotEqual(self.produce(("persistence", "consumption", "recovery"),
            {"persistence": "persistence", "consumption": "consumption", "recovery": "failure_recovery"})[0], 0)
        self.assertEqual(closeout.assess(self.view())["status"], "incomplete")

    def test_occurrence_results_leave_original_observation_unverified(self):
        row = self.issue()
        ref = issues.result_ref(row)
        self.definition["requirements"][0]["issue_refs"] = [ref]
        self.assertEqual(self.produce(("persistence",))[0], 0)
        self.record()
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}):
            result = entry.evaluate("query", "issues", {"target": self.target, "binding": self.binding}, root=self.root, budget=budget())["payload"]
        self.assertEqual(result["independent_results"]["results"][0]["assessment"], "supported")
        self.assertFalse(result["issues"][0]["independently_verified"])
        self.assertEqual(result["issues"][0]["status"], "open")
        self.assertEqual(issues.compose_closeout(closeout.assess(self.view()), result)["status"], "complete")
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}):
            composed = entry.evaluate("query", "closeout", {"binding": self.binding,
                "issue_target": self.target}, root=self.root, budget=budget())["payload"]
        self.assertEqual(composed["status"], "complete")
        self.assertFalse(composed["accepted"])
        recurrence = self.issue("second-occurrence")
        query = issues.query_issues(self.home, target=self.target, root=self.root, deadline=time.monotonic() + 5)
        projected = issues.project_results(query, self.view())
        states = {r["issue_id"]: r["assessment"] for r in projected["results"]}
        self.assertEqual(states[row["id"]], "supported")
        self.assertEqual(states[recurrence["id"]], "unverified")
        self.put("result.py", "def save(path):\n return 200\n")
        drifted = {r["issue_id"]: r["assessment"] for r in issues.project_results(query, self.view())["results"]}
        self.assertEqual(drifted[row["id"]], "stale")

    def test_other_session_and_bad_occurrence_do_not_borrow_result(self):
        row = self.issue()
        self.produce()
        other = {**self.target, "session_key": digest("other")}
        other_row = self.issue_for(other)
        self.definition["requirements"][0]["issue_refs"] = [issues.result_ref(other_row)]
        query = issues.query_issues(self.home, target=self.target, root=self.root, deadline=time.monotonic() + 5)
        self.assertEqual(issues.project_results(query, self.view())["results"][0]["assessment"], "unverified")
        self.definition["requirements"][0]["issue_refs"] = [issues.result_ref(row)]
        self.definition["requirements"][0]["issue_refs"][0]["observation_sha256"] = "0" * 64
        self.assertEqual(issues.project_results(query, self.view())["results"][0]["assessment"], "stale")

    def issue_for(self, target):
        return issues.record_issue(self.home, target=target, request_id="other-issue", kind="verification_gap",
            invariant="consumer-result", summary="Another exact recipient")["issue"]

    def sample(self, row, **changes):
        return {"schema": "sulde-outcome-sample-v1", "run_id": row["run_id"], "case_id": "test_result.Result.test_persistence",
            "kind": "synthetic", "binding": self.binding, "expectation": self.ref("SPEC.md"),
            "independent_expectation": True, "answers_in_input": False, "executor_changed_probe": False,
            "host": "codex", "model": None, "configuration": "fixture", **changes}

    def test_mechanical_batch_separates_quality_usage_and_insufficient_samples(self):
        _, row = self.produce(("persistence",))
        self.record()
        sample = self.sample(row)
        result = closeout.evaluate_batch(self.root, [sample, sample], budget())
        self.assertEqual(result["sample_count"], 1)
        self.assertEqual(result["samples"][0]["quality"], {"state": "observed", "value": "supported"})
        self.assertEqual(result["usage"]["metrics"]["input_tokens"], {"state": "unknown", "value": None})
        self.assertEqual(result["batch_status"], "insufficient_samples")
        self.assertEqual(result["model_calls_started"], 0)
        self.assertEqual(result["causal_benefit"], "not_established")
        routed = entry.evaluate("query", "closeout", {"evaluation_samples": [sample, sample]},
                                root=self.root, budget=budget())["payload"]
        self.assertIsInstance(routed["usage"].pop("aggregate_at"), str)
        self.assertIsInstance(result["usage"].pop("aggregate_at"), str)
        self.assertEqual(routed, result)
        with self.assertRaisesRegex(ValueError, "exclusive"):
            entry.evaluate("query", "closeout", {"evaluation_samples": [sample],
                "binding": self.binding}, root=self.root, budget=budget())

    def test_handoff_does_not_reuse_changed_result_expectations(self):
        self.record()
        entry.evaluate("record", "prepare-handoff", {"binding": self.binding,
            "request_id": "handoff", "expected_revision": 1,
            "successor": {"task_id": "next", "slug": "next", "output": "REPORT.md",
                          "request_id": "next-request"}}, root=self.root, budget=budget())
        before = copy.deepcopy(self.definition["requirements"][0])
        self.definition["requirements"][0]["result_checks"] = ["persistence"]
        self.assertNotEqual(closeout._clause_sha256(before),
                            closeout._clause_sha256(self.definition["requirements"][0]))
        self.definition["requirements"][0]["version"] = "2"
        evidence.record(self.root, self.binding, "requirements", "new-expectations", 2,
                        self.definition, budget())
        result = entry.evaluate("query", "closeout", {"binding": self.binding,
            "handoff_request_id": "handoff"}, root=self.root, budget=budget())["payload"]
        unmatched = result["handoff_reconciliation"]["unmatched"]
        self.assertEqual(unmatched[0]["reason"], "requirement_changed_or_removed")
        self.assertFalse(result["accepted"])

    def test_bad_sample_does_not_gain_quality_from_green_tests(self):
        _, row = self.produce(("persistence",))
        self.record()
        for changes in ({"answers_in_input": True}, {"executor_changed_probe": True}, {"independent_expectation": False}, {"run_id": "another-run"}):
            result = closeout.evaluate_batch(self.root, [self.sample(row, **changes)], budget())
            self.assertEqual(result["samples"][0]["quality"]["state"], "unknown")
        with self.assertRaisesRegex(ValueError, "conflicting duplicate"):
            closeout.evaluate_batch(self.root, [self.sample(row), self.sample(row, host="other")], budget())

    def test_batch_retracts_nested_requirement_reads_changed_before_publication(self):
        _, row = self.produce(("persistence",))
        self.record()
        original = evidence.FrozenReadSet.finish
        def mutate_then_revalidate(snapshot):
            self.put("result.py", "def save(path):\n return 200\n")
            return original(snapshot)
        with mock.patch.object(evidence.FrozenReadSet, "finish", mutate_then_revalidate):
            result = closeout.evaluate_batch(self.root, [self.sample(row)], budget())
        self.assertEqual(result["samples"][0]["validity"], "stale")
        self.assertEqual(result["samples"][0]["quality"]["state"], "unknown")
        self.assertEqual(result["evaluable_natural_samples"], 0)

    def test_lower_bound_and_cached_tokens_are_not_zero_or_added_twice(self):
        _, row = self.produce(("persistence",))
        self.record()
        report = {"schema": "sulde-usage-report-v1", "run_id": row["run_id"], "state": "lower_bound",
                  "metrics": {"input_tokens": {"state": "lower_bound", "value": 12},
                              "cached_input_tokens": {"state": "lower_bound", "value": 8}}}
        self.put("usage.json", json.dumps(report))
        result = closeout.evaluate_batch(self.root, [self.sample(row, usage=self.ref("usage.json")),
            self.sample(row, case_id="consumption", usage=self.ref("usage.json"))], budget())
        self.assertEqual(result["usage"]["run_count"], 1)
        self.assertEqual(result["usage"]["metrics"]["input_tokens"], {"state": "lower_bound", "value": 12})
        self.assertEqual(result["usage"]["metrics"]["output_tokens"]["value"], None)

    def test_bad_usage_does_not_erase_known_case_coverage_or_fabricate_zero(self):
        _, row = self.produce(("persistence",))
        self.record()
        self.put("usage.json", json.dumps({"schema": "sulde-usage-report-v1", "run_id": row["run_id"],
            "metrics": {"input_tokens": {"state": "unknown", "value": 0}}}))
        result = closeout.evaluate_batch(self.root, [self.sample(row, usage=self.ref("usage.json"))], budget())
        self.assertEqual(result["samples"][0]["quality"]["value"], "supported")
        self.assertEqual(result["usage"]["metrics"]["input_tokens"], {"state": "unknown", "value": None})

    def test_experience_link_readback_and_correction_keep_history(self):
        _, execution = self.produce(("persistence",))
        self.record()
        spec = importlib.util.spec_from_file_location("linked_experience", ROOT / "scripts/kb/agent-experience.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        context = dict(task_id="task", run_id=execution["run_id"], project_id="project", session_id="session", task_instance_id="instance",
            problem_type="persistence", symptom="save result missing", handling="read consumer", result="consumer reads result",
            source_summary="synthetic case", occurred_at="2026-11-11T00:00:00Z")
        row = module.build_result_record(root=self.root, requirement_view=self.view(), actions=[self.ref("result.py")],
            adoption="reported_adopted", **context)
        self.assertEqual(row["outcome"], "verified")
        module.record(self.home, row)
        self.put("experience-input.json", json.dumps({"binding": self.binding, "actions": [self.ref("result.py")],
            "adoption": "reported_adopted", "context": context}))
        cli = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/agent-experience.py"), "record-result",
            "--root", str(self.root), "--home", str(self.home), "--input-file", str(self.root / "experience-input.json")],
            capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=10, encoding="utf-8", errors="replace")
        self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
        self.assertEqual(json.loads(cli.stdout), row)
        self.assertEqual(len(module.load_records(self.home)), 1)
        self.assertEqual(module.recall(self.home, problem_type="persistence", symptom="save", root=self.root)["strategy"]["experience_ids"], [row["experience_id"]])
        self.assertEqual(module.recall(self.home, problem_type="persistence", symptom="save")["strategy"]["experience_ids"], [])
        correction = module.build_result_record(root=self.root, requirement_view=self.view(), supersedes=row["experience_id"],
            **{**context, "occurred_at": "2026-11-11T00:01:00Z"})
        module.record(self.home, correction)
        self.assertEqual(module.recall(self.home, problem_type="persistence", symptom="save", root=self.root)["strategy"]["experience_ids"], [])
        self.assertEqual(len(module.load_records(self.home)), 2)
        self.put("result.py", "def save(path):\n return 200\n")
        self.assertEqual(module.recall(self.home, problem_type="persistence", symptom="save", root=self.root)["stale_result_links_excluded"], 2)

    def test_result_experience_cannot_borrow_other_session_without_issue_refs(self):
        _, execution = self.produce(("persistence",))
        self.record()
        spec = importlib.util.spec_from_file_location("session_result_experience", ROOT / "scripts/kb/agent-experience.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        context = dict(task_id="task", run_id=execution["run_id"], project_id="project",
            session_id="session", task_instance_id="instance", problem_type="test_selection",
            symptom="result.py", handling="read consumer", result="consumer result",
            source_summary="isolated review fixture", occurred_at="2026-11-11T00:00:00Z")
        normal = module.build_result_record(root=self.root, requirement_view=self.view(),
            actions=[self.ref("result.py")], adoption="reported_adopted", **context)
        self.assertEqual(normal["outcome"], "verified")
        with self.assertRaises(module.ExperienceError):
            module.build_result_record(root=self.root, requirement_view=self.view(),
                actions=[self.ref("result.py")], adoption="reported_adopted",
                **{**context, "session_id": "other-session"})
        forged = {**normal, "session_id_sha256": digest("other-session")}
        self.assertFalse(module._result_current(forged, self.root))

    def test_actual_cli_record_query_closeout(self):
        self.definition["requirements"][0]["result_checks"] = ["persistence"]
        self.produce(("persistence",), {"persistence": "persistence"})
        def command(action, operation, params):
            result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"), action, operation,
                "--root", str(self.root), "--input-json", json.dumps(params)], capture_output=True, text=True,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "SULDE_KB_HOME": str(self.home)}, timeout=10, encoding="utf-8", errors="replace")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)["payload"]
        receipt = command("record", "requirements", {"binding": self.binding, "request_id": "request", "expected_revision": 0, "definition": self.definition})
        self.assertTrue(receipt["revision"])
        self.assertEqual(command("query", "closeout", {"binding": self.binding})["status"], "complete")
        self.put("result.py", "def save(path):\n return 200\n")
        self.assertEqual(command("query", "closeout", {"binding": self.binding})["status"], "unverified")

    def test_result_cli_expected_failure_keeps_private_input_out_of_output(self):
        self.put("bad-experience.json", json.dumps({"context": [], "binding": self.binding}))
        cli = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/agent-experience.py"), "record-result",
            "--root", str(self.root), "--home", str(self.home), "--input-file", str(self.root / "bad-experience.json")],
            capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=10, encoding="utf-8", errors="replace")
        self.assertEqual(cli.returncode, 2)
        result = json.loads(cli.stdout)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["persisted"], "unknown")
        self.assertEqual(result["recovery"], "list-existing-experience-before-any-authorized-retry")
        self.assertNotIn(str(self.root), cli.stdout + cli.stderr)
        self.assertFalse(self.home.exists())


if __name__ == "__main__":
    unittest.main()
