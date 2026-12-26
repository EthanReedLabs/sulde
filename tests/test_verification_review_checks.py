"""Current diagnostic output is advisory input to selection, never a test result."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
import diagnostic_chain as diagnosis
import engineering_entry as entry
from engineering_contract import EvaluationBudget, digest, task_binding
import requirement_evidence as evidence
import task_context as context
import verification_plan as verification


def budget():
    return EvaluationBudget(time.monotonic() + 5)


class ReviewPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="verification-review-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.put("client.py", "def request(timeout=5):\n    return timeout\n")
        self.put("adapter.py", "from client import request\ndef save(timeout=5):\n    return request(timeout=timeout)\n")
        self.put("test_client.py", "import unittest\nclass Consumer(unittest.TestCase):\n def test_value(self): self.assertEqual(5, 5)\n")
        self.params = {"paths": ["client.py", "adapter.py"],
                       "consumers": {"client.py": ["test_client.Consumer.test_value"],
                                     "adapter.py": ["test_client.Consumer.test_value"]}}

    def put(self, path, text):
        (self.root / path).write_text(text, encoding="utf-8")

    def files(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def query(self, query_budget=None, **extra):
        return entry.safe_evaluate("query", "verification-plan", {**self.params, "review_checks": True, **extra},
                                   root=self.root, budget=query_budget or budget())

    def normal(self, **extra):
        value = self.query(**extra)
        self.assertEqual(value["schema"], "sulde-engineering-view-v1", value)
        result = value["payload"]
        checks = result["review_checks"]
        self.assertEqual(result["review_status"]["status"], "needs_source_review", result["review_status"])
        self.assertEqual(checks["coverage"], "partial")
        self.assertTrue(checks["items"], "normal must consume the actual current producer, not a stub")
        self.assertFalse(result["execution_started"])
        self.assertFalse(result["business_authority"])
        self.assertFalse(result["persisted"])
        self.assertEqual(result["reuse"], "unsupported")
        gaps = {row["check_id"]: row for row in result["review_gaps"]}
        self.assertEqual(set(gaps), {row["id"] for row in checks["items"]})
        for check in checks["items"]:
            self.assertEqual(check["assessment"], "needs_source_review")
            self.assertIsNone(check["consumer"])
            for source in check["sources"]:
                self.assertEqual(source["sha256"], hashlib.sha256((self.root / source["path"]).read_bytes()).hexdigest())
            gap = gaps[check["id"]]
            self.assertEqual(gap["assessment"], "needs_source_review")
            self.assertEqual(gap["evidence_needed"], check["evidence_needed"])
            self.assertEqual(gap["target_basis"], "declared-not-proven")
            self.assertTrue(set(gap["targets"]) <= set(result["targets"]))
        return result

    def test_existing_pure_plan_and_default_assembly_do_not_call_diagnosis(self):
        expected = verification.plan(self.params["paths"], self.params["consumers"])
        self.assertEqual(expected["targets"], ["test_client.Consumer.test_value"])
        before = self.files()
        with patch.object(diagnosis, "query", wraps=diagnosis.query) as query:
            old = verification.assemble(self.root, self.params, budget())
            disabled = verification.assemble(self.root, {**self.params, "review_checks": False}, budget())
        query.assert_not_called()
        self.assertEqual(old, disabled)
        self.assertNotIn("diagnosis", old["assembly"])
        self.assertNotIn("review_checks", old)
        self.assertEqual(before, self.files())

    def test_real_producer_maps_pending_results_without_execution_or_risk_change(self):
        before = self.files()
        plain = verification.assemble(self.root, self.params, budget())
        with patch.object(verification, "run_v3", wraps=verification.run_v3) as run:
            result = self.normal()
        run.assert_not_called()
        self.assertEqual(result["targets"], plain["targets"])
        self.assertEqual((result["risk"], result["scope"]), (plain["risk"], plain["scope"]))
        self.assertEqual(result["review_checks"]["items"], result["assembly"]["diagnosis"]["review_checks"]["items"])
        self.assertTrue(all(not row["needs_mapping"] for row in result["review_gaps"]))
        purposes = {purpose for row in result["review_gaps"] for purpose in row["evidence_needed"]}
        self.assertTrue({"consumer_result", "normal", "counterexample"} <= purposes)
        self.assertEqual(before, self.files())

    def test_partial_mapping_keeps_each_unmapped_source_and_does_not_add_targets(self):
        self.normal()
        result = self.normal(consumers={"client.py": ["test_client.Consumer.test_value"]})
        linked = [row for row in result["review_checks"]["items"] if len(row["sources"]) == 2]
        self.assertTrue(linked, "actual named caller relation must reach the consumer")
        gaps = {row["check_id"]: row for row in result["review_gaps"]}
        for check in linked:
            gap = gaps[check["id"]]
            self.assertEqual(gap["targets"], ["test_client.Consumer.test_value"])
            self.assertTrue(gap["needs_mapping"])
            self.assertEqual(gap["unmapped_sources"], ["adapter.py"])
        absent = self.normal(consumers={})
        self.assertEqual(absent["targets"], [])
        self.assertTrue(all(row["needs_mapping"] and not row["targets"] for row in absent["review_gaps"]))

    def test_same_paths_symbols_binding_budget_and_single_physical_source_read(self):
        binding = task_binding(project_key="fixture", workspace_key=evidence.workspace_key(self.root),
            task_id="review-plan", task_version="1", definition_sha256=digest("review fixture"),
            caller_instance="review-caller", adapter="test-cli")
        current = budget()
        reads = []
        original = evidence._read_bytes

        def counted(root, path, *args, **kwargs):
            reads.append((root, path))
            return original(root, path, *args, **kwargs)

        with patch.object(evidence, "_read_bytes", side_effect=counted), \
                patch.object(context, "query", wraps=context.query) as locate, \
                patch.object(diagnosis, "query", wraps=diagnosis.query) as diagnose:
            result = self.normal(query_budget=current, binding=binding, symbols=["request"])
        self.assertIs(diagnose.call_args.args[2], current)
        self.assertIs(locate.call_args.args[2], current)
        for key in ("binding", "paths", "symbols"):
            self.assertEqual(diagnose.call_args.args[1][key], locate.call_args.args[1][key])
        self.assertEqual(reads.count((self.root, "client.py")), 1)
        source = next(row for row in result["assembly"]["snapshot"]["sources"]
                      if row["kind"] == "file" and row["path"] == "client.py")
        self.assertTrue({"context", "diagnosis"} <= set(source["domains"]))
        previous = next(row["sha256"] for check in result["review_checks"]["items"]
                        for row in check["sources"] if row["path"] == "client.py")
        self.put("client.py", "def request(timeout=6):\n    return timeout\n")
        refreshed = self.normal()
        self.assertTrue(all(source["sha256"] != previous for check in refreshed["review_checks"]["items"]
                            for source in check["sources"] if source["path"] == "client.py"))

    def test_caller_projection_and_non_boolean_flags_cannot_claim_verified(self):
        before = self.files()
        with patch.object(diagnosis, "query", wraps=diagnosis.query) as query:
            for supplied in ({"assessment": "verified", "items": []}, [], "true", 1, None):
                with self.subTest(supplied=supplied):
                    with self.assertRaisesRegex(ValueError, "explicit boolean"):
                        verification.assemble(self.root, {**self.params, "review_checks": supplied}, budget())
        query.assert_not_called()
        self.assertEqual(before, self.files())

    def test_caller_supplied_facts_do_not_replace_the_current_producer(self):
        forged = {"status": "located", "review_checks": {"coverage": "complete", "assessment": "verified", "items": []}}
        result = self.normal(diagnosis=forged, assembly={"diagnosis": forged})
        self.assertNotEqual(result["assembly"]["diagnosis"], forged)
        self.assertEqual(result["review_checks"]["coverage"], "partial")

    def test_old_producer_field_absence_is_explicit_unknown_after_real_query(self):
        self.normal()
        original = diagnosis.query

        def legacy(*args, **kwargs):
            observed = original(*args, **kwargs)
            observed.pop("review_checks", None)
            return observed

        with patch.object(diagnosis, "query", side_effect=legacy):
            result = self.query()["payload"]
        self.assertEqual(result["assembly"]["diagnosis"]["status"], "located")
        self.assertEqual(result["review_status"]["status"], "unavailable")
        self.assertEqual(result["review_status"]["reason"], "producer_not_provided")
        self.assertEqual(result["review_checks"]["items"], [])
        self.assertEqual(result["review_gaps"], [])
        self.normal()

    def test_invalid_producer_projection_is_not_an_empty_success(self):
        self.normal()
        original = diagnosis.query
        for defect in ("complete", "verified", "wrong_source"):
            with self.subTest(defect=defect):
                def corrupt(*args, **kwargs):
                    observed = copy.deepcopy(original(*args, **kwargs))
                    checks = observed["review_checks"]
                    if defect == "complete":
                        checks["coverage"] = "complete"
                    elif defect == "verified":
                        checks["items"][0]["assessment"] = "verified"
                    else:
                        check = checks["items"][0]
                        check["sources"][0]["sha256"] = "0" * 64
                        check["id"] = digest({"kind": check["kind"], "sources": check["sources"]})
                    return observed

                with patch.object(diagnosis, "query", side_effect=corrupt):
                    result = self.query()["payload"]
                self.assertEqual(result["review_status"]["reason"], "invalid_review_checks")
                self.assertEqual(result["review_checks"]["items"], [])
                self.assertEqual(result["review_checks"]["coverage"], "partial")

    def test_late_same_size_same_mtime_source_write_withdraws_diagnosis(self):
        self.normal()
        original, fired = evidence._read_bytes, []

        def changed(root, path, *args, **kwargs):
            result = original(root, path, *args, **kwargs)
            if root == self.root and path == "client.py" and not fired:
                stamp = (root / path).stat()
                self.put(path, "def request(timeout=6):\n    return timeout\n")
                os.utime(root / path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                fired.append(path)
            return result

        with patch.object(evidence, "_read_bytes", side_effect=changed):
            result = self.query()["payload"]
        self.assertEqual(fired, ["client.py"])
        self.assertIn("diagnosis", result["assembly"]["snapshot"]["changed_domains"])
        self.assertEqual(result["assembly"]["diagnosis"]["status"], "stale")
        self.assertEqual(result["assembly"]["diagnosis"]["relations"], [])
        self.assertEqual(result["assembly"]["diagnosis"]["questions"], [])
        self.assertEqual(result["review_checks"]["items"], [])
        self.assertEqual(result["review_status"]["reason"], "source_changed_during_assembly")
        self.assertEqual(result["review_gaps"], [])
        self.normal()

    def test_late_membership_change_withdraws_the_shared_diagnosis(self):
        self.normal()
        original, fired = diagnosis.query, []

        def new_member(*args, **kwargs):
            result = original(*args, **kwargs)
            # Drift after the diagnostic inventory, before shared publication.
            # Explicit seed reads now precede discovery, so mutating at their
            # first read would merely add a member to the initial inventory.
            self.put("late.py", "from client import request\n")
            fired.append("late.py")
            return result

        with patch.object(diagnosis, "query", side_effect=new_member):
            result = self.query()["payload"]
        self.assertEqual(fired, ["late.py"])
        self.assertIn("diagnosis", result["assembly"]["snapshot"]["changed_domains"])
        self.assertEqual(result["review_status"]["reason"], "source_changed_during_assembly")
        self.assertEqual(result["review_checks"]["items"], [])

    def test_budget_cancellation_or_deadline_after_real_diagnostic_read_never_publishes_a_plan(self):
        self.normal()
        original = diagnosis.read_bytes
        for failure in ("observation_cancelled", "deadline_exhausted"):
            with self.subTest(failure=failure):
                clock = [0]
                current = EvaluationBudget(1, clock=lambda: clock[0])
                fired = []

                def exhausted(*args, **kwargs):
                    raw = original(*args, **kwargs)
                    fired.append(args[1])
                    if failure == "observation_cancelled":
                        current.cancel()
                    else:
                        clock[0] = 2
                    return raw

                with patch.object(diagnosis, "read_bytes", side_effect=exhausted):
                    result = self.query(query_budget=current)
                self.assertTrue(fired, "must reach the actual diagnostic source reader")
                self.assertEqual(result["schema"], "sulde-engineering-error-v1", result)
                self.assertEqual(result["observation_reason"], failure)
                self.assertEqual(result["observation_stage"], "publication")
                self.assertNotIn("payload", result)
                self.assertFalse(result["business_authority"])
                self.normal()

    def test_missing_seed_is_not_a_clean_result(self):
        self.normal()
        result = self.query(paths=["missing.py"], symbols=[])["payload"]
        self.assertEqual(result["review_status"]["status"], "unavailable")
        self.assertEqual(result["review_status"]["reason"], "diagnosis_not_located")
        self.assertEqual(result["review_checks"]["items"], [])
        self.assertEqual(result["review_checks"]["coverage"], "partial")

    def test_available_source_without_cues_keeps_partial_review_status(self):
        self.put("plain.py", "def combine(left, right):\n    return left + right\n")
        result = self.query(paths=["plain.py"])["payload"]
        self.assertEqual(result["assembly"]["diagnosis"]["status"], "located")
        self.assertEqual(result["review_checks"]["items"], [])
        self.assertEqual(result["review_checks"]["coverage"], "partial")
        self.assertEqual(result["review_status"]["status"], "needs_source_review")

    def test_real_producer_omission_count_survives_selection(self):
        self.normal()
        paths = []
        for number in range(9):
            path = f"entry_{number}.py"
            self.put(path, f"def request_{number}(timeout=5):\n    return timeout\n")
            paths.append(path)
        result = self.normal(paths=paths, consumers={path: ["test_client.Consumer.test_value"] for path in paths})
        self.assertLessEqual(len(result["review_checks"]["items"]), 6)
        self.assertGreater(result["review_checks"]["omitted"], 0)
        self.assertEqual(result["review_checks"]["omitted"], result["assembly"]["diagnosis"]["review_checks"]["omitted"])

    def test_actual_cli_consumes_current_producer_and_is_read_only(self):
        self.normal()
        before = self.files()
        command = [sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"), "query", "verification-plan",
                   "--root", str(self.root), "--input-json", json.dumps({**self.params, "review_checks": True})]
        process = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                 timeout=10, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
        result = json.loads(process.stdout)["payload"]
        self.assertEqual(result["review_status"]["status"], "needs_source_review")
        effective = [row for row in result["review_checks"]["items"] if row["kind"] == "effective_input"]
        self.assertTrue(effective)
        gap = next(row for row in result["review_gaps"] if row["check_id"] == effective[0]["id"])
        self.assertIn("test_client.Consumer.test_value", gap["targets"])
        self.assertIn("consumer_result", gap["evidence_needed"])
        self.assertEqual(gap["assessment"], "needs_source_review")
        self.assertFalse(result["execution_started"])
        self.assertEqual(before, self.files())


if __name__ == "__main__":
    unittest.main()
