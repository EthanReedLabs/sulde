"""Executed proxies are not semantic acceptance; existing producer/reader only."""
import copy
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from tests import test_goal_feedback as fixture


class CompletionBoundaryTests(fixture.GoalFixture):
    def route(self):
        # A plausible green proxy with a visibly unusable result. No business data.
        self.put("value.py", "VALUE = {'view': 'prepare', 'content': 'not connected'}\n")
        self.put("test_value.py", "import unittest\nfrom value import VALUE\n"
                 "class Value(unittest.TestCase):\n"
                 " def test_value(self): self.assertEqual(VALUE['view'], 'prepare')\n")
        self.definition["requirements"][0].update(
            description="The preparation view is selected", scope="route identifier only")
        self.assertion = {"method": "assertEqual", "expected_sha256": fixture.digest("prepare")}
        rc, row = self.produce()
        self.assertEqual(rc, 0)
        self.assertEqual(row["cases"][0]["outcome"], "passed")
        actual = subprocess.run([sys.executable, "-B", "-c",
            "from value import VALUE; print(VALUE['content'])"], cwd=self.root,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        self.assertEqual(actual.returncode, 0, actual.stderr)
        self.assertEqual(actual.stdout.strip(), "not connected")
        return row

    def test_existing_route_normal_pair_is_a_valid_green_proxy(self):
        self.route()
        view = self.view()
        self.assertEqual(view["requirements"][0]["assessment"], "supported")
        # This legacy scope result is not changed into a tool/execution veto.
        self.assertEqual(fixture.closeout.assess(view)["status"], "complete")

    def test_green_route_exposes_scope_and_unassessed_outcome(self):
        self.route()
        result = fixture.closeout.assess(self.view())
        boundary = result["completion_boundary"]
        self.assertEqual(boundary["goal_assessment"], "not_assessed")
        self.assertEqual(boundary["semantic_verification"], "not_inferred")
        self.assertEqual(boundary["human_acceptance"], "not_inferred")
        item = boundary["requirements"][0]
        self.assertEqual(item["declared_scope"], "route identifier only")
        self.assertEqual(item["declared_claim"], "The preparation view is selected")
        self.assertEqual(item["assessment"], "supported")
        self.assertEqual(item["observed_cases"][0]["case_id"], "test_value.Value.test_value")
        self.assertEqual(item["observed_cases"][0]["evidence_sha256"], self.definition["associations"][0]["sha256"])
        self.assertFalse(result["accepted"])
        self.assertFalse(result["business_authority"])

    def test_existing_concern_and_current_review_remain_distinct(self):
        self.define_goal()
        self.assertEqual(self.result()["completion_boundary"]["goal_assessment"], "unverified")
        concern = self.record(self.concern(), "concern")
        result = self.result()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["completion_boundary"]["goal_assessment"], "needs_revision")
        self.record(self.review(concern["sha256"]), "review")
        result = self.result()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["completion_boundary"]["goal_assessment"], "agent_assessed")
        self.assertEqual(result["completion_boundary"]["semantic_verification"], "not_inferred")
        self.assertFalse(result["accepted"])

    def test_corrupt_or_drifted_evidence_does_not_expose_a_current_pass(self):
        self.produce()
        original = copy.deepcopy(self.definition)
        evidence_path = self.root / original["associations"][0]["path"]
        good_bytes = evidence_path.read_bytes()
        for mutation in ("log", "source", "receipt"):
            with self.subTest(mutation=mutation):
                self.definition = copy.deepcopy(original)
                row = json.loads(good_bytes)
                target = (self.root / row["log"]["path"] if mutation == "log" else
                          self.root / "value.py" if mutation == "source" else evidence_path)
                saved = target.read_bytes()
                try:
                    target.write_bytes(b"corrupt boundary input")
                    result = fixture.closeout.assess(self.view())
                    self.assertEqual(result["status"], "unverified")
                    self.assertEqual(result["completion_boundary"]["requirements"][0]["observed_cases"], [])
                finally:
                    target.write_bytes(saved)
        self.assertEqual(evidence_path.read_bytes(), good_bytes)

    def test_failed_experiment_is_not_a_failed_experiment_delivery(self):
        self.put("value.py", "VALUE = 0.93\n")
        self.put("test_value.py", "import unittest\nfrom value import VALUE\n"
                 "class Value(unittest.TestCase):\n"
                 " def test_value(self): self.assertEqual(VALUE, 0.93)\n")
        self.assertion = {"method": "assertEqual", "expected_sha256": fixture.digest(0.93)}
        self.definition["requirements"][0].update(
            description="Report the observed ratio, including negative results",
            scope="experiment delivery; no improvement claim")
        self.assertEqual(self.produce()[0], 0)
        result = fixture.closeout.assess(self.view())
        self.assertEqual(result["status"], "complete")
        self.assertIn("no improvement claim", result["completion_boundary"]["requirements"][0]["declared_scope"])
        self.assertEqual(result["completion_boundary"]["goal_assessment"], "not_assessed")

    def test_optional_unverified_goal_does_not_block_scoped_delivery(self):
        self.define_goal()
        self.definition["goals"][0].update(required=False, version="2")
        self.save_definition("optional")
        result = self.result()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["completion_boundary"]["goal_assessment"], "not_required")
        self.assertEqual(result["goal_alignment"]["goals"][0]["status"], "unverified")

    def test_cached_environment_claim_does_not_expand_to_fresh_environment(self):
        self.definition["requirements"][0]["scope"] = "local cached build; clean environment not tested"
        self.produce()
        result = fixture.closeout.assess(self.view())
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["completion_boundary"]["requirements"][0]["declared_scope"],
                         "local cached build; clean environment not tested")
        self.assertEqual(result["completion_boundary"]["semantic_verification"], "not_inferred")

    def test_unknown_and_empty_requirements_never_acquire_outcome_support(self):
        for clauses in (self.definition["requirements"], []):
            with self.subTest(clauses=bool(clauses)):
                self.definition["requirements"] = clauses
                result = fixture.closeout.assess(self.view())
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["completion_boundary"]["goal_assessment"], "not_assessed")

    def test_current_counterexample_and_explicit_supersession_are_preserved(self):
        self.put("test_value.py", "import os, unittest\nclass Value(unittest.TestCase):\n"
                 " def test_value(self): self.assertEqual(int(os.environ.get('COMPLETION_FIXTURE_VALUE', '2')), 2)\n")
        with mock.patch.dict(os.environ, {"COMPLETION_FIXTURE_VALUE": "3"}):
            self.assertNotEqual(self.produce()[0], 0)
        negative = self.definition["associations"][0]
        result = fixture.closeout.assess(self.view())
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["completion_boundary"]["requirements"][0]["observed_cases"][0]["outcome"], "failed")
        with mock.patch.dict(os.environ, {"COMPLETION_FIXTURE_VALUE": "2"}):
            self.assertEqual(self.produce()[0], 0)
        self.assertEqual(fixture.closeout.assess(self.view())["status"], "incomplete")
        self.definition["associations"][-1].update(supersedes=[negative["sha256"]],
            supersedes_reason="Explicit fixture input corrected and observed again.")
        view = self.view()
        before = copy.deepcopy(view)
        result = fixture.closeout.assess(view)
        self.assertEqual(view, before)
        self.assertEqual(result["status"], "complete")
        observed = result["completion_boundary"]["requirements"][0]["observed_cases"]
        self.assertEqual([row["outcome"] for row in observed], ["passed"])
        self.assertNotIn(negative["sha256"], [row["evidence_sha256"] for row in observed])
        self.assertTrue((self.root / negative["path"]).is_file())

    def test_cli_and_managed_observer_read_same_boundary_without_writes(self):
        self.route()
        params = {"binding": self.binding, "definition": self.definition}
        self.put("mapping.json", json.dumps(params))
        def snapshot():
            return {str(p.relative_to(self.root)): p.read_bytes()
                    for p in self.root.rglob("*") if p.is_file()}
        before = snapshot()
        done = subprocess.run([sys.executable, "-B", str(fixture.ROOT / "scripts/kb/engineering_entry.py"),
            "query", "closeout", "--root", str(self.root), "--input-json", json.dumps(params)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        cli = json.loads(done.stdout)["payload"]
        direct = fixture.entry.evaluate("query", "closeout", params, root=self.root)["payload"]
        managed = fixture.entry.managed_observation(self.root, "mapping.json", task_id="task")["payload"]
        self.assertEqual(cli, direct)
        self.assertEqual(managed, direct)
        self.assertEqual(cli["completion_boundary"]["goal_assessment"], "not_assessed")
        self.assertEqual(snapshot(), before)

    def test_duplicate_positive_associations_are_one_observation(self):
        self.produce()
        self.definition["associations"] *= 2
        result = fixture.closeout.assess(self.view())
        self.assertEqual(result["status"], "complete")
        self.assertEqual(len(result["completion_boundary"]["requirements"][0]["observed_cases"]), 1)

    def test_same_case_conflicting_assertions_survive_both_orders(self):
        # A caught assertion failure is retained by the real v3 producer even
        # when the test itself succeeds. Different links must not overwrite it.
        self.put("test_value.py", "import unittest\nclass Value(unittest.TestCase):\n"
                 " def test_value(self):\n"
                 "  try: self.assertEqual(1, 2)\n"
                 "  except AssertionError: pass\n"
                 "  self.assertEqual(3, 3)\n")
        rc, row = self.produce()
        self.assertEqual(rc, 0)
        self.assertEqual(row["cases"][0]["outcome"], "passed")
        negative = self.definition["associations"][0]
        positive = {**negative, "assertion": {"method": "assertEqual", "expected_sha256": fixture.digest(3)}}
        boundaries = []
        for links in ([negative, positive, negative], [positive, negative, positive]):
            self.definition["associations"] = links
            view = self.view()
            self.assertEqual(view["requirements"][0]["assessment"], "conflicting")
            result = fixture.closeout.assess(view)
            self.assertEqual(result["status"], "incomplete")
            observed = result["completion_boundary"]["requirements"][0]["observed_cases"]
            self.assertEqual(sorted(r["outcome"] for r in observed), ["failed", "passed"])
            boundaries.append(observed)
        self.assertEqual(*boundaries)

    def large_definition(self, *, count=26, scope_chars=145):
        prototype = self.definition["requirements"][0]
        self.definition["requirements"] = [{**prototype, "id": f"R{i}",
            "description": "x" * 2048, "scope": "s" * scope_chars} for i in range(count)]
        fixture.evidence.validate_definition(self.definition)
        return {"binding": self.binding, "definition": self.definition}

    def test_normal_large_output_keeps_existing_status_and_full_boundary(self):
        from engineering_contract import canonical_bytes
        params = self.large_definition(count=24)
        result = fixture.entry.evaluate("query", "closeout", params, root=self.root, budget=fixture.budget())
        self.assertEqual(result["payload"]["status"], "unverified")
        self.assertLessEqual(len(canonical_bytes(result)), 65536)
        self.assertEqual(result["payload"]["completion_boundary"]["requirements"][0]["declared_claim"], "x" * 2048)

    def test_large_legal_definition_keeps_status_in_complete_envelope(self):
        from engineering_contract import canonical_bytes
        params = self.large_definition()
        # Both caller input and real D03 projection are valid, not an oversized
        # invalid fixture. No optional details may erase the existing status.
        self.assertLessEqual(len(canonical_bytes(params)), 65536)
        view = self.view()
        self.assertLessEqual(len(canonical_bytes(view)), 65536)
        result = fixture.entry.safe_evaluate("query", "closeout", params, root=self.root, budget=fixture.budget())
        self.assertEqual(result["schema"], "sulde-engineering-view-v1", result)
        payload = result["payload"]
        self.assertEqual(payload["status"], "unverified")
        self.assertEqual(payload["source_sha256"], fixture.digest(view))
        self.assertFalse(payload["accepted"])
        self.assertFalse(payload["business_authority"])
        self.assertEqual(len(payload["completion_boundary"]["requirements"]), 26)
        self.assertEqual({r["assessment"] for r in payload["completion_boundary"]["requirements"]}, {"unverified"})
        self.assertIn("omitted", payload["completion_boundary"])
        self.assertLessEqual(len(canonical_bytes(result)), 65536)

    def test_invalid_definition_still_unavailable(self):
        params = self.large_definition(count=24)
        params["definition"]["requirements"][0]["description"] = "x" * 2049
        result = fixture.entry.safe_evaluate("query", "closeout", params, root=self.root, budget=fixture.budget())
        self.assertEqual(result["schema"], "sulde-engineering-error-v1")
        self.assertEqual(result["status"], "unavailable")

    def test_compact_boundary_preserves_original_fields_and_discloses_all_omissions(self):
        from engineering_contract import canonical_bytes, make_view
        params = self.large_definition()
        payload = fixture.closeout.assess(self.view())
        producer, sources = fixture.entry._identity(fixture.budget())
        envelope = make_view(producer=producer, evaluation_id="closeout", input_sha256=fixture.digest(params),
                             sources=sources, payload={}, coverage="unknown", binding=self.binding)
        original = {k: v for k, v in payload.items() if k != "completion_boundary"}
        before = copy.deepcopy((envelope, payload))
        # Fault injection is the output capacity, not a substituted reducer.
        limit = len(canonical_bytes({**envelope, "payload": original})) + 80
        result = fixture.closeout.fit_view(envelope, payload, max_bytes=limit)
        self.assertEqual({k: v for k, v in result["payload"].items() if k != "completion_boundary"}, original)
        detail = result["payload"]["completion_boundary"]
        self.assertEqual(detail["omitted_requirements"], 26)
        self.assertEqual(detail["assessment_counts"], {"unverified": 26})
        self.assertEqual(detail["detail_source_sha256"], payload["source_sha256"])
        self.assertEqual(result["sources"], [])
        self.assertIn("runtime source references omitted", result["diagnostics"][-1])
        self.assertEqual(result["producer"], producer)
        self.assertLessEqual(len(canonical_bytes(result)), limit)
        self.assertEqual((envelope, payload), before)
        with self.assertRaisesRegex(ValueError, "JSON byte limit"):
            fixture.closeout.fit_view(envelope, payload, max_bytes=100)

    def test_large_output_cli_mcp_and_managed_match_without_writes(self):
        params = self.large_definition()
        self.put("mapping.json", json.dumps(params))
        before = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        direct = fixture.entry.evaluate("query", "closeout", params, root=self.root)
        cli = subprocess.run([sys.executable, "-B", str(fixture.ROOT / "scripts/kb/engineering_entry.py"),
            "query", "closeout", "--root", str(self.root), "--input-json", json.dumps(params)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False)
        self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
        self.assertEqual(json.loads(cli.stdout), direct)
        self.assertEqual(fixture.entry.managed_observation(self.root, "mapping.json", task_id="task"), direct)
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "engineering_query",
                "arguments": {"operation": "closeout", "root": str(self.root), "parameters": params}}}]
        process = subprocess.run([sys.executable, "-S", "-B", str(fixture.ROOT / "scripts/kb/kb-mcp"),
            "--engineering-python", sys.executable], input="".join(json.dumps(r) + "\n" for r in requests),
            env={**os.environ, "SULDE_KB_HOME": str(self.root / "absent-kb"),
                 "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)])}, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=10, check=False)
        self.assertEqual(process.returncode, 0, process.stderr)
        response = [json.loads(line) for line in process.stdout.splitlines()][-1]
        self.assertFalse(response["result"]["isError"], response)
        self.assertEqual(json.loads(response["result"]["content"][0]["text"]), direct)
        self.assertEqual({str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, before)


if __name__ == "__main__":
    unittest.main()
