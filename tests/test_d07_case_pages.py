"""Same real producer/reader assertions on the frozen baseline and candidate."""
import json
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
from engineering_contract import digest
import requirement_evidence as evidence
import task_closeout as closeout
import verification_plan as verification
from tests import test_engineering_phase2 as fixtures


class CasePageDeliveryTests(unittest.TestCase):
    setUp = fixtures.Project.setUp
    put = fixtures.Project.put
    sha = fixtures.Project.sha
    produce = fixtures.Project.produce
    view = fixtures.Project.view

    def test_normal_inline_actual_producer_and_reader(self):
        rc, row = self.produce()
        self.assertEqual(rc, 0)
        self.assertEqual(row["cases"][0]["id"], "test_value.Value.test_value")
        self.assertEqual(self.view()["requirements"][0]["assessment"], "supported")

    def prepare_large_cases(self, *, fail=False):
        methods = "".join(f" def test_case_{i:04}(self): self.assertTrue(True)\n" for i in range(1600))
        self.put("test_value.py", "import unittest\nfrom value import VALUE\nclass Value(unittest.TestCase):\n"
                 + methods + " def test_value(self): self.assertEqual(VALUE, 2)\n")
        if fail:
            self.put("value.py", "VALUE = 3\n")

    def large_cases(self, *, fail=False):
        self.prepare_large_cases(fail=fail)
        return self.produce()

    def test_large_collection_keeps_case_evidence_and_reaches_closeout(self):
        rc, row = self.large_cases()
        self.assertEqual(rc, 0)
        self.assertEqual(row["case_coverage"], "observed-cases")
        self.assertEqual(row["case_count"], 1601)
        collection = json.loads((self.root / row["cases_ref"]["path"]).read_text(encoding="utf-8"))
        self.assertGreater(len(collection["case_pages"]["pages"]), 1)
        self.assertEqual(self.view()["requirements"][0]["assessment"], "supported")
        self.assertEqual(closeout.assess(self.view())["status"], "complete")

    def test_failed_large_collection_keeps_the_actual_counterexample(self):
        rc, row = self.large_cases(fail=True)
        self.assertNotEqual(rc, 0)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["case_coverage"], "observed-cases")
        self.assertEqual(self.view()["requirements"][0]["assessment"], "contradicted")

    def target_page(self, row):
        index_path = self.root / row["cases_ref"]["path"]
        index = json.loads(index_path.read_text(encoding="utf-8"))
        key = hashlib.sha256(b"test_value.Value.test_value").hexdigest()
        page = next(p for p in index["case_pages"]["pages"] if p["first"] <= key <= p["last"])
        return index_path, index, index_path.parent / page["path"]

    def rewrite_index(self, row, index):
        path = row["cases_ref"]["path"]
        self.put(path, json.dumps(index))
        row["cases_ref"]["sha256"] = self.sha(path)
        link = self.definition["associations"][0]
        self.put(link["path"], json.dumps(row))
        link["sha256"] = self.sha(link["path"])

    def assert_invalid_page(self):
        clause = self.view()["requirements"][0]
        self.assertEqual(clause["assessment"], "unverified")
        self.assertEqual(clause["observations"][0]["reason"], "unreadable_or_invalid_source")

    def test_missing_corrupt_and_symlink_page_cannot_support_requirement(self):
        _, row = self.large_cases()
        _, _, page = self.target_page(row)
        original = page.read_bytes()
        page.write_bytes(original + b"tamper")
        self.assert_invalid_page()
        page.unlink()
        self.assert_invalid_page()
        with tempfile.TemporaryDirectory() as temporary:
            outside = Path(temporary) / "page.json"
            outside.write_bytes(original)
            page.symlink_to(outside)
            self.assert_invalid_page()
            self.assertEqual(outside.read_bytes(), original)

    def test_overlapping_index_count_mismatch_and_escape_are_invalid(self):
        _, row = self.large_cases()
        _, original, _ = self.target_page(row)
        for mutation in ("overlap", "count", "escape"):
            with self.subTest(mutation=mutation):
                index = json.loads(json.dumps(original))
                pages = index["case_pages"]["pages"]
                if mutation == "overlap":
                    pages[1]["first"] = pages[0]["first"]
                elif mutation == "count":
                    pages[0]["count"] += 1
                else:
                    pages[0]["path"] = "../outside.json"
                self.rewrite_index(row, index)
                self.assert_invalid_page()

    def test_selected_page_drift_during_query_is_stale(self):
        _, row = self.large_cases()
        _, _, page = self.target_page(row)
        original_read = evidence.read_bytes
        reached = []

        def drift(root, path, budget, **kwargs):
            raw = original_read(root, path, budget, **kwargs)
            if root / path == page and not reached:
                reached.append(path)
                page.write_bytes(raw + b" ")
            return raw

        with mock.patch.object(evidence, "read_bytes", side_effect=drift):
            clause = self.view()["requirements"][0]
        self.assertEqual(len(reached), 1)
        self.assertEqual(clause["assessment"], "unverified")
        self.assertEqual(clause["observations"][0]["validity"], "stale")

    def test_event_observer_reads_paged_case_count(self):
        _, row = self.large_cases()
        from event_observer import adapt_test_evidence, EventSource
        source = EventSource(self.root, self.root / self.definition["associations"][0]["path"],
                             "test", "test_evidence", adapt_test_evidence, "json")
        observed = adapt_test_evidence(row, source, 1)
        self.assertEqual(observed["attributes"]["test_count"], 1601)
        self.assertEqual(observed["outcome"], "passed")

    def test_large_actual_v3_cli_to_cli_and_mcp_closeout(self):
        self.prepare_large_cases()
        selected = verification.plan(["value.py"], {"value.py": ["test_value"]})
        selected.update(binding=self.binding, inputs=["value.py", "test_value.py", "SPEC.md"],
                        argv=[sys.executable, "-m", "unittest", "test_value"], cwd=".", adapter="unittest",
                        project_root=str(self.root), evidence_dir=str(self.root / "evidence"))
        self.put("plan.json", json.dumps(selected))
        run = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/test-evidence.py"),
                              "run", "--plan-file", str(self.root / "plan.json")],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        row = json.loads(run.stdout)
        self.assertEqual(row["case_count"], 1601)
        path = "evidence/" + row["run_id"] + "/evidence.json"
        self.definition["associations"].append({"requirement_id": "R1", "requirement_version": "1",
            "path": path, "sha256": self.sha(path), "case_id": "test_value.Value.test_value",
            "assertion": {"method": "assertEqual", "expected_sha256": digest(2)}})
        params = {"binding": self.binding, "definition": self.definition}
        cli = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
                              "query", "closeout", "--root", str(self.root), "--input-json", json.dumps(params)],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)["payload"]["status"], "complete")
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "engineering_query", "arguments": {"operation": "closeout", "root": str(self.root), "parameters": params}}},
        ]
        mcp = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/kb-mcp"),
                              "--engineering-python", sys.executable], input="".join(json.dumps(r) + "\n" for r in requests),
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                             env={**os.environ, "SULDE_KB_HOME": str(self.root / "absent-kb"),
                                  "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)])})
        self.assertEqual(mcp.returncode, 0, mcp.stderr)
        response = json.loads(mcp.stdout.splitlines()[-1])
        self.assertEqual(json.loads(response["result"]["content"][0]["text"])["payload"]["status"], "complete")
        self.assertFalse((self.root / "absent-kb").exists())


class CasePageStorageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "cases.json"
        self.rows = [{"id": f"case.{i}", "outcome": "passed", "assertions": []} for i in range(1200)]

    def test_pages_are_bounded_and_existing_run_is_never_overwritten(self):
        value = verification.publish_cases(self.path, self.rows, {}, complete=True, tests_run=1200)
        self.assertEqual(value["case_count"], 1200)
        self.assertTrue(value["collection_complete"])
        self.assertLessEqual(self.path.stat().st_size, 65536)
        before = {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        for page in value["case_pages"]["pages"]:
            self.assertLessEqual((self.root / page["path"]).stat().st_size, verification.CASE_PAGE_BYTES + 1)
        with self.assertRaises(FileExistsError):
            verification.publish_cases(self.path, self.rows, {}, complete=True, tests_run=1200)
        after = {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_page_budget_keeps_partial_facts_without_complete_claim(self):
        with mock.patch.object(verification, "CASE_MAX_PAGES", 1):
            value = verification.publish_cases(self.path, self.rows, {}, complete=True, tests_run=1200)
        self.assertEqual(len(value["case_pages"]["pages"]), 1)
        self.assertGreater(value["case_count"], 0)
        self.assertLess(value["case_count"], 1200)
        self.assertFalse(value["collection_complete"])
        self.assertEqual(value["case_coverage"], "unknown")
        self.assertEqual(value["tests_run"], 1200)

    def test_fsync_failure_leaves_no_success_manifest(self):
        with mock.patch.object(verification.os, "fsync", side_effect=OSError("injected fsync failure")):
            with self.assertRaisesRegex(OSError, "injected"):
                verification.publish_cases(self.path, self.rows, {}, complete=True, tests_run=1200)
        self.assertFalse(self.path.exists())
        leaves = list(self.root.glob("cases.json.pages/*.json"))
        if os.name == "nt":
            self.assertFalse(leaves)  # atomic native publication removes its failed staging object
        else:
            self.assertTrue(leaves)  # POSIX direct exclusive write retains the incomplete leaf

    def test_capture_capacity_and_duplicate_negative_are_not_green(self):
        class Probe(unittest.TestCase):
            def test_one(self):
                self.assertTrue(True)

            def test_two(self):
                self.assertTrue(True)

        runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=verification.CaseResult)
        with mock.patch.object(verification, "CASE_MAX_COUNT", 1):
            result = runner.run(unittest.defaultTestLoader.loadTestsFromTestCase(Probe))
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(result.testsRun, 2)
        self.assertEqual(len(result.cases), 1)
        self.assertFalse(result.collection_complete)
        value = verification.publish_cases(self.path, result.cases, {},
                                           complete=result.collection_complete, tests_run=result.testsRun)
        self.assertEqual(value["case_coverage"], "unknown")
        duplicate = [dict(self.rows[0], outcome="failed"), self.rows[0]]
        value = verification.publish_cases(self.root / "duplicate.json", duplicate, {}, complete=True, tests_run=2)
        self.assertEqual(value["cases"][0]["outcome"], "failed")

    def test_same_id_passed_cases_keep_negative_assertion_or_lose_completeness(self):
        class Probe(unittest.TestCase):
            def runTest(self):
                if self.negative:
                    try:
                        self.assertTrue(False)
                    except AssertionError:
                        pass
                else:
                    self.assertTrue(True)

        for reverse in (False, True):
            probes = [Probe(), Probe()]
            probes[0].negative, probes[1].negative = reverse, not reverse
            runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=verification.CaseResult)
            result = runner.run(unittest.TestSuite(probes))
            self.assertTrue(result.wasSuccessful())
            self.assertEqual(len(result.cases), 2)
            self.assertEqual(sum(not a["passed"] for c in result.cases for a in c["assertions"]), 1)
            value = verification.publish_cases(self.root / f"duplicate-{reverse}.json", result.cases, {},
                                               complete=True, tests_run=2)
            self.assertTrue(any(not a["passed"] for a in value["cases"][0]["assertions"])
                            or not value["collection_complete"])
            self.assertFalse(value["collection_complete"])

    def test_page_read_limit_precedes_shared_budget_consumption(self):
        value = verification.publish_cases(self.path, self.rows, {}, complete=True, tests_run=1200)
        row = {"cases": [], "case_count": 1200, "collection_complete": True,
               "case_coverage": "observed-cases", "cases_ref": {
                   "path": "cases.json", "sha256": hashlib.sha256(self.path.read_bytes()).hexdigest()}}
        key = hashlib.sha256(b"case.10").hexdigest()
        page = next(p for p in value["case_pages"]["pages"] if p["first"] <= key <= p["last"])
        (self.root / page["path"]).write_bytes(b"x" * (300 * 1024))
        budget = fixtures.budget()
        before = budget.remaining["read_bytes"]
        with self.assertRaises(ValueError):
            verification.observed_case(row, "case.10", self.root,
                                       lambda r, p, **kw: evidence.read_bytes(r, p, budget, **kw))
        self.assertIsNone(budget.reason)
        self.assertEqual(before - budget.remaining["read_bytes"], self.path.stat().st_size)

    def test_source_revalidation_keeps_original_read_limit(self):
        self.path.write_bytes(b"normal source")
        budget = fixtures.budget()
        reads = evidence._SourceReadSet(budget)
        self.assertEqual(reads.read(self.root, "cases.json", "R1", max_bytes=32), b"normal source")
        self.path.write_bytes(b"x" * (300 * 1024))
        before = budget.remaining["read_bytes"]
        with mock.patch.object(evidence.os, "read", wraps=evidence.os.read) as read:
            self.assertEqual(reads.revalidate(), {"R1"})
        self.assertEqual(read.call_count, 0)
        self.assertEqual(before, budget.remaining["read_bytes"])
        self.assertIsNone(budget.reason)


if __name__ == "__main__":
    unittest.main()
