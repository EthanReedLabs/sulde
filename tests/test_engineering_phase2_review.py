"""Real v3 producer controls and external-boundary review regressions."""
import os
import unittest
from unittest import mock

from tests import test_engineering_phase2 as fixtures

evidence, closeout = fixtures.evidence, fixtures.closeout


class ReviewRegressions(unittest.TestCase):
    def setUp(self):
        self.project = fixtures.Project(methodName="runTest")
        self.project.setUp()
        self.addCleanup(self.project.doCleanups)

    def test_executor_dependency_drift_invalidates_actual_producer_evidence(self):
        project = self.project
        code, row = project.produce()
        self.assertEqual(code, 0)
        self.assertEqual({r["path"] for r in row["executor_inputs"]}, {
            "scripts/kb/platform_runtime.py", "scripts/kb/process_lifecycle.py", "scripts/kb/execution_backend.py"})
        link = project.definition["associations"][-1]
        read = lambda root, path, **limits: evidence.read_bytes(root, path, fixtures.budget(), **limits)
        normal = evidence._observation(project.root, project.definition, link, fixtures.budget(), reader=read)
        self.assertEqual(normal["validity"], "current")
        def drift(root, path, **limits):
            raw = read(root, path, **limits)
            return raw + b"\n# external dependency drift\n" if path == "scripts/kb/process_lifecycle.py" else raw
        changed = evidence._observation(project.root, project.definition, link, fixtures.budget(), reader=drift)
        self.assertEqual((changed["validity"], changed["reason"]), ("stale", "executor_runtime_changed"))

    def test_source_changed_after_its_read_is_not_complete(self):
        project = self.project
        self.assertEqual(project.produce()[0], 0)
        self.assertEqual(closeout.assess(project.view())["status"], "complete")
        original, changed = evidence.read_bytes, []

        def mutate(root, path, budget):
            data = original(root, path, budget)
            if root == project.root and path == "value.py" and not changed:
                project.put("SPEC.md", "VALUE is three")
                changed.append(path)
            return data

        with mock.patch.object(evidence, "read_bytes", side_effect=mutate):
            view = project.view()
        self.assertEqual(changed, ["value.py"])
        self.assertNotEqual(closeout.assess(view)["status"], "complete")
        self.assertEqual(view["requirements"][0]["assessment"], "unverified")

    def test_input_changed_after_its_read_is_not_complete(self):
        project = self.project
        _, row = project.produce()
        self.assertEqual(closeout.assess(project.view())["status"], "complete")
        original, changed = evidence.read_bytes, []

        def mutate(root, path, budget):
            data = original(root, path, budget)
            if root == project.root and path == row["log"]["path"] and not changed:
                stamp = (root / "value.py").stat()
                project.put("value.py", "VALUE = 3\n")
                os.utime(root / "value.py", ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                changed.append(path)
            return data

        with mock.patch.object(evidence, "read_bytes", side_effect=mutate):
            self.assertNotEqual(closeout.assess(project.view())["status"], "complete")
        self.assertEqual(changed, [row["log"]["path"]])

    def test_unrelated_clause_remains_supported_during_source_drift(self):
        project = self.project
        project.produce()
        project.put("OTHER.md", "OTHER is three")
        project.put("test_other.py", "import unittest\nclass Other(unittest.TestCase):\n def test_other(self): self.assertEqual(3, 3)\n")
        clause = {**project.definition["requirements"][0], "id": "R2",
                  "source": {"path": "OTHER.md", "sha256": project.sha("OTHER.md")}}
        project.definition["requirements"].append(clause)
        selected = fixtures.verification.plan(["test_other.py"], {"test_other.py": ["test_other"]})
        selected.update(binding=project.binding, inputs=["OTHER.md", "test_other.py"],
                        argv=[fixtures.sys.executable, "-m", "unittest", "test_other"], adapter="unittest")
        rc, row = fixtures.verification.run_v3(selected, root=project.root, evidence_dir=project.root / "evidence")
        self.assertEqual(rc, 0)
        path = "evidence/" + row["run_id"] + "/evidence.json"
        project.definition["associations"].append({"requirement_id": "R2", "requirement_version": "1",
            "path": path, "sha256": project.sha(path), "case_id": "test_other.Other.test_other",
            "assertion": {"method": "assertEqual", "expected_sha256": fixtures.digest(3)}})
        self.assertEqual(closeout.assess(project.view())["status"], "complete")
        original, changed = evidence.read_bytes, []

        def mutate(root, path, budget):
            data = original(root, path, budget)
            if root == project.root and path == "value.py" and not changed:
                project.put("SPEC.md", "VALUE is three")
                changed.append(path)
            return data

        with mock.patch.object(evidence, "read_bytes", side_effect=mutate):
            rows = project.view()["requirements"]
        self.assertEqual([row["assessment"] for row in rows], ["unverified", "supported"])

    def observations(self, modes):
        project = self.project
        project.assertion = {"method": "assertNotEqual", "expected_sha256": fixtures.digest("fail")}
        project.put("test_value.py", "import os, unittest\nclass Value(unittest.TestCase):\n def test_value(self):\n  self.assertNotEqual(os.environ.get('SULDE_REVIEW_MODE'), 'fail')\n  if os.environ.get('SULDE_REVIEW_MODE') == 'skip': self.skipTest('environment unavailable')\n")
        for mode in modes:
            with mock.patch.dict(os.environ, {"SULDE_REVIEW_MODE": mode}):
                rc, row = project.produce()
            self.assertEqual(rc, 1 if mode == "fail" else 0)
            self.assertEqual(row["cases"][0]["outcome"], {"pass": "passed", "fail": "failed", "skip": "skipped"}[mode])
        return project.definition["associations"]

    def test_skip_cannot_supersede_a_current_failure(self):
        links = self.observations(["pass", "fail"])
        self.assertEqual(self.project.view()["requirements"][0]["assessment"], "conflicting")
        with mock.patch.dict(os.environ, {"SULDE_REVIEW_MODE": "skip"}):
            self.project.produce()
        links[-1].update(supersedes=[links[1]["sha256"]], supersedes_reason="environment retry")
        row = self.project.view()["requirements"][0]
        self.assertEqual(row["assessment"], "conflicting")
        self.assertNotIn(links[1]["sha256"], row["superseded"])
        self.assertNotEqual(closeout.assess(self.project.view())["status"], "complete")

    def test_skip_after_pass_keeps_validation_gap(self):
        self.observations(["pass", "skip"])
        self.assertEqual(self.project.view()["requirements"][0]["assessment"], "unverified")

    def test_correction_needs_reason_but_keeps_old_records_readable(self):
        links = self.observations(["pass", "fail", "pass"])
        links[-1]["supersedes"] = [links[1]["sha256"]]
        self.assertEqual(self.project.view()["requirements"][0]["assessment"], "conflicting")
        links[-1]["supersedes_reason"] = "failure-triggering environment corrected; same clause and test"
        row = self.project.view()["requirements"][0]
        self.assertEqual(row["assessment"], "supported")
        self.assertEqual(len(row["observations"]), 3)
        self.assertIn(links[1]["sha256"], row["superseded"])

    def test_passing_correction_can_resolve_a_skipped_observation(self):
        links = self.observations(["pass", "skip", "pass"])
        links[-1].update(supersedes=[links[1]["sha256"]], supersedes_reason="environment now permits the whole case")
        self.assertEqual(self.project.view()["requirements"][0]["assessment"], "supported")


if __name__ == "__main__":
    unittest.main()
