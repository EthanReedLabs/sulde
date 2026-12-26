"""Behavioral controls, constructed variants, then external-boundary injection.

The variants are test-strength samples, never old production defect evidence.
Queries only locate review questions; independent probes judge fixture behavior.
"""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import diagnostic_chain as diagnosis
from engineering_contract import EvaluationBudget, task_binding
from engineering_entry import safe_evaluate
from requirement_evidence import workspace_key


class DiagnosisTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="diagnostic-chain-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def query(self, paths=None, **params):
        return diagnosis.query(self.root, {"paths": ["client.py"] if paths is None else paths, **params},
                               EvaluationBudget(time.monotonic() + 2))

    def probe(self, code):
        result = subprocess.run([sys.executable, "-B", "-c", code], cwd=self.root,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        return result.returncode

    def assert_question(self, view, kind):
        self.assertEqual(view["status"], "located", view)
        question = next(q for q in view["questions"] if q["kind"] == kind)
        self.assertEqual(question["assessment"], "unverified")
        for basis in question["basis"]:
            self.assertEqual(basis["sha256"], hashlib.sha256((self.root / basis["path"]).read_bytes()).hexdigest())
        self.assertFalse(view["business_authority"])
        self.assertFalse(view["agent_behavior_verified"])
        return question

    def test_timeout_normal_default_and_missing_propagation_variant(self):
        self.write("client.py", "def request(timeout=5):\n    return timeout\n")
        self.write("service.py", "from client import request\ndef load():\n    return request()\n")
        assertion = "from service import load; assert load() == 5"
        self.assertEqual(self.probe(assertion), 0)
        normal = self.query()
        self.assert_question(normal, "configuration_propagation")
        self.assertTrue(any(e["source"]["path"] == "service.py" and e["target"]["path"] == "client.py"
                            for e in normal["relations"]))
        self.write("client.py", "def request(timeout=None):\n    return timeout\n")
        self.assertNotEqual(self.probe(assertion), 0)
        variant = self.query()
        self.assert_question(variant, "configuration_propagation")
        self.assertNotEqual(normal["sourceVersion"], variant["sourceVersion"])
        self.assertTrue(all(not e["resolved"] for e in variant["relations"]))

    def test_pagination_normal_boundary_and_first_page_only_variant(self):
        self.write("client.py", "def page(data, cursor=0, limit=100):\n    return data[cursor:cursor+limit]\n")
        self.write("service.py", "from client import page\ndef load(data):\n    result = []\n    for offset in range(0, len(data), 100):\n        result.extend(page(data, cursor=offset))\n    return result\n")
        assertion = "from service import load; [exec('assert load(list(range(n))) == list(range(n))') for n in (0, 99, 100, 101, 205)]"
        self.assertEqual(self.probe(assertion), 0)
        self.assert_question(self.query(), "data_boundary")
        self.write("service.py", "from client import page\ndef load(data):\n    return page(data)\n")
        self.assertNotEqual(self.probe(assertion), 0)
        self.assert_question(self.query(), "data_boundary")

    def test_session_normal_central_recovery_and_expiry_only_variant(self):
        self.write("client.py", "def request(expired=False):\n    if expired:\n        raise ValueError('expired')\n    return 'ok'\n")
        self.write("session.py", "from client import request\ndef recover():\n    return request(expired=False)\ndef load():\n    try:\n        return request(expired=True)\n    except ValueError:\n        return recover()\n")
        assertion = "from session import load; assert load() == 'ok'"
        self.assertEqual(self.probe(assertion), 0)
        normal = self.query()
        self.assert_question(normal, "recovery_owner")
        self.assert_question(normal, "retry_outcome")
        self.write("session.py", "from client import request\ndef load():\n    return request(expired=True)\n")
        self.assertNotEqual(self.probe(assertion), 0)
        view = self.query()
        self.assert_question(view, "recovery_owner")
        # Not seeing a recovery symbol must not assert that recovery doesn't exist elsewhere.
        self.assertTrue(view["unknowns"])
        self.assertNotIn("bug", {q["assessment"] for q in view["questions"]})

    def test_two_hops_related_not_whole_repository(self):
        self.write("client.py", "def request(timeout=5):\n    return timeout\n")
        self.write("service.py", "from client import request\ndef service():\n    return request()\n")
        self.write("ui.py", "from service import service\ndef display():\n    return service()\n")
        self.write("outer.py", "from ui import display\ndef entry():\n    return display()\n")
        self.write("unrelated.py", "def retry_refund():\n    pass\n")
        view = self.query()
        self.assertEqual({e["source"]["path"] for e in view["relations"]}, {"service.py", "ui.py"})
        self.assertNotIn("retry_outcome", {q["kind"] for q in view["questions"]})

    def test_common_name_candidates_cannot_crowd_out_explicit_entry_basis(self):
        self.write("zz_entry.py", "def main():\n    return send(timeout=5)\nmain()\n")
        self.write("zy_entry.py", "def other(timeout=5):\n    return timeout\n")
        for i in range(7):
            self.write(f"archive/a{i}.py", "def main(timeout=8):\n    return timeout\nmain()\n")
        view = self.query(paths=["zz_entry.py", "zy_entry.py"])
        basis = self.assert_question(view, "configuration_propagation")["basis"]
        self.assertEqual({b["path"] for b in basis[:2]}, {"zz_entry.py", "zy_entry.py"})
        self.assertIn({"path": "zz_entry.py", "line": 2, "sha256": hashlib.sha256((self.root / "zz_entry.py").read_bytes()).hexdigest(), "evidence": "syntax"}, basis)
        self.assertGreater(view["questions"][0]["basis_omitted"], 0)

    def test_stable_identity_no_state_unrelated_edit_and_worktree_separation(self):
        self.write("client.py", "def request(timeout=5):\n    return timeout\n")
        self.write("unrelated.py", "VALUE = 1\n")
        first = self.query()
        self.write("unrelated.py", "VALUE = 2\n")
        second = self.query(previous_observation_id=first["observation_id"])
        self.assertFalse(second["changed_since_previous"])
        sibling = self.root / "other"
        sibling.mkdir()
        (sibling / "client.py").write_bytes((self.root / "client.py").read_bytes())
        other = diagnosis.query(sibling, {"paths": ["client.py"]}, EvaluationBudget(time.monotonic() + 2))
        self.assertNotEqual(first["observation_id"], other["observation_id"])
        self.assertFalse(list(self.root.rglob("*.jsonl")))
        self.assertFalse(list(self.root.rglob("__pycache__")))

    def test_binding_caller_and_task_do_not_share_observation(self):
        self.write("client.py", "def request(timeout=5):\n    return timeout\n")
        binding = task_binding(project_key="project", workspace_key=workspace_key(self.root),
            task_id="one", task_version="1", definition_sha256="a" * 64, caller_instance="a", adapter="test")
        first = self.query(binding=binding)
        second = self.query(binding={**binding, "caller_instance": "b"})
        self.assertNotEqual(first["observation_id"], second["observation_id"])
        with self.assertRaises(ValueError):
            self.query(binding={**binding, "workspace_key": "other"})

    def test_missing_unreadable_parse_failure_never_no_consumers(self):
        for source in (None, "def request(:\n", "def request(timeout=5):\n    return timeout\n"):
            with self.subTest(source=source):
                if source is not None:
                    self.write("client.py", source)
                view = self.query()
                self.assertTrue(view["unknowns"])
                self.assertEqual(view["coverage"], "partial")
        (self.root / "client.py").unlink()
        (self.root / "client.py").symlink_to("/etc/hosts")
        view = self.query()
        self.assertEqual(view["sources"]["client.py"]["availability"], "unreadable")
        self.assertFalse(view["questions"])

    def test_external_source_change_discards_projection(self):
        self.write("client.py", "def request(timeout=5):\n    return timeout\n")
        original = diagnosis.read_bytes
        count = 0
        def changing(root, path, budget, **options):
            nonlocal count
            data = original(root, path, budget, **options)
            count += 1
            if count == 1:
                self.write("client.py", "def request(timeout=8):\n    return timeout\n")
            return data
        with patch.object(diagnosis, "read_bytes", side_effect=changing):
            view = self.query()
        self.assertEqual(view["status"], "stale")
        self.assertEqual(view["questions"], [])
        self.assertEqual(view["relations"], [])

    def test_membership_change_discards_projection(self):
        self.write("client.py", "def request(timeout=5):\n    return timeout\n")
        original = diagnosis.context.source_inventory
        def adding(*args, **options):
            data = original(*args, **options)
            self.write("added.py", "from client import request\nrequest()\n")
            return data
        # Inject after membership was observed, not after the seed read (which
        # now correctly precedes discovery). The drift invariant is unchanged.
        with patch.object(diagnosis.context, "source_inventory", side_effect=adding):
            view = self.query()
        self.assertEqual(view["status"], "stale")
        self.assertEqual(view["questions"], [])

    def test_query_never_imports_project_or_requires_graph(self):
        self.write("client.py", "raise RuntimeError('must not import')\ndef request(timeout=5):\n    return timeout\n")
        self.write(".ua/knowledge-graph.json", "{broken")
        self.assert_question(self.query(), "configuration_propagation")

    def test_status_code_and_configuration_are_unverified_cues(self):
        self.write("client.py", "def response(status):\n    return status == 401\n")
        self.assert_question(self.query(), "recovery_owner")
        self.write("settings.ini", "[network]\ntimeout=5\n")
        self.assert_question(self.query(paths=["settings.ini"]), "configuration_propagation")

    def test_io_failure_and_deadline_do_not_produce_success_or_writes(self):
        self.write("client.py", "def request(timeout=5):\n    return timeout\n")
        with patch.object(diagnosis, "read_bytes", side_effect=PermissionError):
            self.assertEqual(self.query()["sources"]["client.py"]["availability"], "unreadable")
        view = safe_evaluate("query", "diagnosis", {"paths": ["client.py"]}, root=self.root,
                             budget=EvaluationBudget(time.monotonic() - 1))
        self.assertEqual(view["status"], "unavailable")
        self.assertFalse(view["business_authority"])
        self.assertEqual([p.name for p in self.root.iterdir()], ["client.py"])

    def test_secret_literal_comments_not_python_diagnostic_facts(self):
        self.write("client.py", "# timeout password SECRET\nVALUE = 'expired timeout PRIVATE'\ndef value():\n    return 1\n")
        self.write(".env", "SECRET=never-read\n")
        view = self.query()
        self.assertEqual(view["questions"], [])
        output = json.dumps(view)
        for private in ("SECRET", "PRIVATE", "never-read", str(self.root)):
            self.assertNotIn(private, output)

    def test_missing_parser_and_unsupported_language_have_lexical_evidence(self):
        self.write("client.ts", "export function request(timeout = 5) { return timeout; }\n")
        with patch("reuse_languages._grammar", side_effect=ImportError):
            view = self.query(paths=["client.ts"])
        self.assertIn("lexical:parser_unavailable", view["capabilities"].values())
        self.assertEqual(self.assert_question(view, "configuration_propagation")["basis"][0]["evidence"], "lexical")
        self.write("client.custom", "request deadline = 5\n")
        self.assert_question(self.query(paths=["client.custom"]), "configuration_propagation")

    def test_no_graph_no_binding_and_invalid_seed(self):
        self.assertEqual(self.query(paths=[])["status"], "needs_location")
        for args in ({"paths": ["../outside.py"]}, {"symbols": ["a;import os"]}, {"revision": "a" * 40}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.query(**args)


if __name__ == "__main__":
    unittest.main()
