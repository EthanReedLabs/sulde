"""Normal controls then malformed input/clock boundaries; no model or authority."""
import ast
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import engineering_contract as ec


def reference(path="src/value.py", **changes):
    return ec.source_ref(**{"root_alias": "project", "path": path, "schema": "text-v1",
                            "role": "source", "availability": "available", "sha256": "a" * 64,
                            **changes})


class ContractTests(unittest.TestCase):
    def test_normal_canonical_identity_and_detached_view(self):
        self.assertEqual(ec.canonical_bytes({"b": 2, "a": "文本"}), '{"a":"文本","b":2}'.encode())
        self.assertEqual(ec.digest({"a": 1, "b": 2}), ec.digest({"b": 2, "a": 1}))
        payload = {"assessment": "unverified", "validity": "current"}
        view = ec.make_view(producer={"id": "test", "schema": "test-v1", "generatorVersion": "1",
                                      "code_sha256": "b" * 64}, evaluation_id="e1", input_sha256="c" * 64,
                            sources=[reference()], payload=payload, coverage="unknown")
        payload["assessment"] = "supported"
        self.assertEqual(view["payload"]["assessment"], "unverified")
        self.assertEqual(view["binding"], {"kind": "ephemeral"})
        self.assertEqual(view["coverage"], "unknown")
        self.assertNotIn("authorized", json.dumps(view))

    def test_malformed_or_excessive_json_is_not_a_digest(self):
        for value in ({1: "wrong key"}, {"a": float("nan")}, float("inf"), (1, 2), object()):
            with self.subTest(value=repr(value)), self.assertRaises(ValueError):
                ec.canonical_bytes(value)
        with self.assertRaises(ValueError):
            ec.canonical_bytes("x" * 65536)
        cyclic = []
        cyclic.append(cyclic)
        with self.assertRaises(ValueError):
            ec.canonical_bytes(cyclic)

    def test_locations_determine_order_not_content_ids(self):
        first, last = reference("a.py", sha256="f" * 64), reference("z.py", sha256="0" * 64)
        self.assertEqual(ec.normalize_sources([last, first, first]), [first, last])
        self.assertEqual(ec.digest(ec.normalize_sources([first, last])),
                         ec.digest(ec.normalize_sources([last, first])))
        with self.assertRaises(ValueError):
            ec.normalize_sources([first, reference("a.py")])

    def test_source_schema_and_availability_are_strict(self):
        self.assertEqual(reference(availability="missing", sha256=None)["availability"], "missing")
        self.assertEqual(ec.source_ref(root_alias="task", record_id="row-1", schema="v1",
                                      role="observation", availability="unknown")["record_id"], "row-1")
        for changes in ({"sha256": "abc"}, {"availability": "missing"}, {"sha256": None},
                        {"availability": "success"}, {"path": None}, {"record_id": "row-1"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                reference(**changes)
        with self.assertRaises(ValueError):
            ec.normalize_sources([{**reference(), "arbitrary_field": 1}])

    def test_path_escape_control_char_and_windows_drive(self):
        self.assertEqual(ec.relative_path("src/模块.py"), "src/模块.py")
        for path in ("/private/x", "../x", "src/../x", "a//b", "./a", 'C' ':/x', "a\\b", "a\nb", ""):
            with self.subTest(path=path), self.assertRaises(ValueError):
                reference(path)

    def test_explicit_binding_separates_workspaces_and_callers(self):
        args = dict(project_key="p", workspace_key="w1", task_id="t", task_version="r1",
                    definition_sha256="c" * 64, caller_instance="c1", adapter="cli")
        original = ec.task_binding(**args)
        for field, value in (("workspace_key", "w2"), ("caller_instance", "c2"), ("task_version", "r2")):
            self.assertNotEqual(ec.digest(original), ec.digest(ec.task_binding(**{**args, field: value})))
        with self.assertRaises(ValueError):
            ec.task_binding(**{**args, "workspace_key": "/private/project"})

    def test_operation_lists_are_explicit_and_unique(self):
        self.assertEqual(len(ec.QUERY_OPERATIONS), 11)
        self.assertEqual(len(ec.RECORD_OPERATIONS), 11)
        self.assertEqual(len(set(ec.QUERY_OPERATIONS)), 11)
        self.assertEqual(len(set(ec.RECORD_OPERATIONS)), 11)

    def test_no_authority_or_io_dependencies(self):
        source = ast.parse((ROOT / "scripts/kb/engineering_contract.py").read_text())
        imports = {node.module for node in ast.walk(source) if isinstance(node, ast.ImportFrom)}
        imports |= {name.name for node in ast.walk(source) if isinstance(node, ast.Import) for name in node.names}
        self.assertLessEqual(imports, {"__future__", "dataclasses", "hashlib", "json", "math", "re", "time", "typing"})


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.budget = ec.EvaluationBudget(deadline=10.1, clock=lambda: self.now)

    def test_normal_shared_reservation_across_consumers(self):
        self.assertTrue(self.budget.reserve(paths=100, read_bytes=4))
        second_consumer = self.budget
        self.assertTrue(second_consumer.reserve(paths=100, read_bytes=8))
        self.assertEqual(self.budget.remaining["paths"], 0)
        self.assertEqual(self.budget.remaining["read_bytes"], ec.DEFAULT_LIMITS["read_bytes"] - 12)
        self.assertTrue(self.budget.publishable())
        self.budget.remaining["paths"] = 500
        self.assertEqual(self.budget.remaining["paths"], 0)

    def test_capacity_failure_is_atomic_and_terminal(self):
        before = self.budget.remaining
        self.assertFalse(self.budget.reserve(paths=201, read_bytes=1))
        self.assertEqual(self.budget.remaining, before)
        self.assertFalse(self.budget.reserve(paths=1))
        self.assertEqual(self.budget.reason, "capacity_exhausted")

    def test_queued_expiry_and_late_publication(self):
        self.assertTrue(self.budget.reserve(paths=1))
        self.now = 10.1
        self.assertFalse(self.budget.publishable())
        self.assertFalse(self.budget.reserve(paths=1))
        expired = ec.EvaluationBudget(deadline=10.0, clock=lambda: 10.2)
        self.assertFalse(expired.reserve(paths=1))
        self.assertEqual(expired.remaining, ec.DEFAULT_LIMITS)

    def test_cancel_suppresses_only_observation(self):
        self.budget.cancel()
        self.assertFalse(self.budget.publishable())
        self.assertEqual(self.budget.reason, "observation_cancelled")

    def test_invalid_cost_cannot_increase_remaining(self):
        for costs in ({"paths": -1}, {"paths": True}, {"paths": 1.0}, {"bogus": 0}):
            with self.subTest(costs=costs), self.assertRaises(ValueError):
                self.budget.reserve(**costs)
        self.assertEqual(self.budget.remaining, ec.DEFAULT_LIMITS)
        for deadline in (float("nan"), float("inf"), "tomorrow", True):
            with self.assertRaises(ValueError):
                ec.EvaluationBudget(deadline=deadline)
