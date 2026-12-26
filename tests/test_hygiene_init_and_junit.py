from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from unittest import mock

from sulde.hygiene import HygieneConfig, load_config
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.init_project import detect_stacks, init_hygiene_config
from sulde.loader import load_runtime_module

ROOT = Path(__file__).resolve().parents[1]
for _m in ("engineering_contract", "platform_runtime", "process_lifecycle", "requirement_projection", "goal_feedback", "verification_plan", "requirement_evidence", "task_closeout"):
    load_runtime_module(f"scripts/kb/{_m}.py", name=_m)
if os.name == "nt":
    load_runtime_module("scripts/kb/windows_source_io.py", name="windows_source_io")

from engineering_contract import EvaluationBudget
from requirement_evidence import FrozenReadSet, project, workspace_key
import task_closeout
import verification_plan
from verification_plan import EVIDENCE_SCHEMA, JUNIT_MAX_BYTES, PLAN_SCHEMA, _pytest_command, parse_junit_xml_bytes, publish_cases, run_v3


class HygieneInitAndJunitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hygiene-init-junit-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, text: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_lossless_append_preserves_comments_and_key_order_and_idempotent(self) -> None:
        original = (
            "# Top comment kept intact\n"
            "project: demo-app  # inline comment\n"
            "enabled: true\n"
            "team: []\n"
        )
        self._write(".sulde-config.yaml", original)
        self._write("pyproject.toml", '[project]\nname = "demo"\n')
        self._write("package.json", '{"name": "web"}\n')
        self._write("src/app.py", "def ok():\n    return 1\n")

        self.assertEqual(detect_stacks(self.root), ("python", "node-ts"))
        self.assertEqual(cli_main(["init", "--root", str(self.root), "--apply"]), 0)

        updated = (self.root / ".sulde-config.yaml").read_text(encoding="utf-8")
        self.assertTrue(updated.startswith(original.rstrip("\n")))
        self.assertIn("# Top comment kept intact", updated)
        self.assertIn("# inline comment", updated)
        self.assertIn("\nhygiene:\n", updated)
        self.assertTrue((self.root / ".sulde-hygiene-baseline.json").is_file())
        cfg = load_config(self.root)
        self.assertEqual(cfg.max_file_lines, 800)

        # Second run does NOT overwrite or duplicate hygiene section
        res2 = init_hygiene_config(self.root, apply=True)
        self.assertEqual(res2["action"], "already_configured")
        self.assertEqual((self.root / ".sulde-config.yaml").read_text(encoding="utf-8"), updated)

    def test_default_entrypoints_decoupled_and_sulde_init_skill_order(self) -> None:
        default_eps = HygieneConfig().dead_module_entrypoints
        self.assertNotIn("templates/launchagents", default_eps)
        self.assertNotIn("hooks", default_eps)
        skill = (ROOT / "skills/coordinator/configure-sulde/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("sulde.hygiene.cli init --root . --apply", skill)
        self.assertLess(skill.index("生成 `.sulde-config.yaml`"), skill.index("sulde.hygiene.cli init --root . --apply"))

    def test_junit_xml_hard_rejects_xxe_doctype_and_oversized_input(self) -> None:
        with self.assertRaises(ValueError):
            parse_junit_xml_bytes(b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><testsuite/>')
        with self.assertRaises(ValueError):
            parse_junit_xml_bytes(b'<!dOcTyPe test><testsuite/>')
        with self.assertRaises(ValueError):
            parse_junit_xml_bytes(b'<!ENTITY a "b"><testsuite/>')
        with self.assertRaises(ValueError):
            parse_junit_xml_bytes(b" " * (JUNIT_MAX_BYTES + 1))

        cases = parse_junit_xml_bytes(
            b'<testsuite><testcase classname="pkg.t" name="test_ok"/><testcase classname="pkg.t" name="test_bad"><failure>boom</failure></testcase></testsuite>'
        )
        self.assertEqual([(c["id"], c["outcome"]) for c in cases], [("pkg.t::test_ok", "passed"), ("pkg.t::test_bad", "failed")])

    def test_junit_evidence_requires_explicit_accept_case_outcome_only_opt_in(self) -> None:
        spec = self._write("docs/req.md", "# Req\n")
        inp = self._write("src/mod.py", "X = 1\n")
        log = self._write("ev/output.log", "passed\n")
        runtime_root = ROOT
        executor_inputs = [
            {"path": f"scripts/kb/{n}", "sha256": hashlib.sha256((runtime_root / "scripts/kb" / n).read_bytes()).hexdigest()}
            for n in ("platform_runtime.py", "process_lifecycle.py", "execution_backend.py")
        ]
        validator_sha = hashlib.sha256((runtime_root / "scripts/kb/verification_plan.py").read_bytes()).hexdigest()
        spec_sha = hashlib.sha256(spec.read_bytes()).hexdigest()
        binding = {
            "kind": "task", "project_key": "proj-junit",
            "workspace_key": workspace_key(self.root), "task_id": "t-junit",
            "task_version": "v1", "definition_sha256": spec_sha,
            "caller_instance": "test", "adapter": "junit-xml",
        }
        ev_row = {
            "schema": EVIDENCE_SCHEMA, "run_id": "run-1", "binding": binding,
            "validator_sha256": validator_sha, "executor_inputs": executor_inputs,
            "adapter": "junit-xml", "assertion_observation": "case_outcome_only",
            "input_stable": True, "complete": True, "exit_code": 0,
            "inputs": [{"path": "src/mod.py", "sha256": hashlib.sha256(inp.read_bytes()).hexdigest()}],
            "log": {"path": "ev/output.log", "sha256": hashlib.sha256(log.read_bytes()).hexdigest()},
            "cases": [{"id": "pkg.t::test_ok", "outcome": "passed", "assertions": []}],
        }
        ev_file = self._write("ev/evidence.json", json.dumps(ev_row))
        ev_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()
        definition = {
            "binding": binding,
            "requirements": [
                {"id": "req-strict", "version": "v1", "required": True, "description": "strict", "scope": "src/mod.py", "source": {"path": "docs/req.md", "sha256": spec_sha}},
                {"id": "req-optin", "version": "v1", "required": True, "accept_case_outcome_only": True, "description": "optin", "scope": "src/mod.py", "source": {"path": "docs/req.md", "sha256": spec_sha}},
            ],
            "associations": [
                {"requirement_id": "req-strict", "requirement_version": "v1", "path": "ev/evidence.json", "sha256": ev_sha, "case_id": "pkg.t::test_ok"},
                {"requirement_id": "req-optin", "requirement_version": "v1", "path": "ev/evidence.json", "sha256": ev_sha, "case_id": "pkg.t::test_ok"},
            ],
        }
        budget = EvaluationBudget(time.monotonic() + 5)
        with FrozenReadSet(budget):
            view = project(self.root, definition, budget, history=[])
        by_id = {r["id"]: r for r in view["requirements"]}
        self.assertEqual(by_id["req-strict"]["assessment"], "unverified")
        self.assertEqual(by_id["req-strict"]["observations"][0]["reason"], "linked_assertion_not_observed")
        self.assertEqual(by_id["req-optin"]["assessment"], "supported")
        self.assertEqual(by_id["req-optin"]["observations"][0]["association_basis"], "declared-case-outcome-only")
        self.assertEqual(by_id["req-optin"]["observations"][0]["assertion_semantics"], "not_inferred")

    def test_junit_xml_rejects_utf16_bom_le_be_xxe_and_accepts_valid_utf16(self) -> None:
        xxe_doc = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><testsuite/>'
        for enc in ("utf-16", "utf-16-le", "utf-16-be"):
            with self.subTest(encoding=enc):
                with self.assertRaises(ValueError):
                    parse_junit_xml_bytes(xxe_doc.encode(enc))
        valid_utf16 = '<?xml version="1.0" encoding="utf-16"?><testsuite><testcase classname="pkg.u16" name="test_ok"/></testsuite>'.encode("utf-16")
        cases = parse_junit_xml_bytes(valid_utf16)
        self.assertEqual([(c["id"], c["outcome"]) for c in cases], [("pkg.u16::test_ok", "passed")])

    def test_run_v3_junit_and_pytest_publish_terminal_evidence_on_errors_and_double_dash(self) -> None:
        junit_rel = Path("out/junit.xml")
        self.assertEqual(
            _pytest_command(["pytest", "-q", "--", "tests/test_a.py"], junit_rel),
            ["pytest", "-q", f"--junitxml={junit_rel}", "--", "tests/test_a.py"],
        )
        inp = self._write("src/mod.py", "X = 1\n")
        spec_sha = hashlib.sha256(inp.read_bytes()).hexdigest()
        binding = {
            "kind": "task", "project_key": "proj-v3",
            "workspace_key": workspace_key(self.root), "task_id": "t-v3",
            "task_version": "v1", "definition_sha256": spec_sha,
            "caller_instance": "test", "adapter": "junit-xml",
        }
        ev_dir = self.root / ".ai-workspace" / "ev"

        # 1. Missing junit XML -> terminal evidence.json with status=inconclusive, diagnostic=junit_xml_missing
        plan_missing = {
            "schema": PLAN_SCHEMA, "binding": binding, "adapter": "junit-xml",
            "junit_xml": "reports/absent.xml", "inputs": ["src/mod.py"],
            "argv": [sys.executable, "-c", "pass"], "cwd": ".",
        }
        rc_miss, row_miss = run_v3(plan_missing, root=self.root, evidence_dir=ev_dir)
        self.assertNotEqual(rc_miss, 0)
        self.assertEqual(row_miss["status"], "inconclusive")
        self.assertEqual(row_miss["diagnostic"], "junit_xml_missing")
        self.assertTrue((ev_dir / row_miss["run_id"] / "evidence.json").is_file())

        # 2. Invalid/XXE junit XML -> terminal evidence.json with status=inconclusive, diagnostic=junit_xml_invalid
        self._write("reports/bad.xml", '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY x SYSTEM "file:///etc/passwd">]><testsuite/>')
        plan_bad = {**plan_missing, "junit_xml": "reports/bad.xml"}
        rc_bad, row_bad = run_v3(plan_bad, root=self.root, evidence_dir=ev_dir)
        self.assertNotEqual(rc_bad, 0)
        self.assertEqual(row_bad["status"], "inconclusive")
        self.assertEqual(row_bad["diagnostic"], "junit_xml_invalid")
        self.assertTrue((ev_dir / row_bad["run_id"] / "evidence.json").is_file())

        # 3. Traversal junit_xml -> terminal evidence.json with status=inconclusive, diagnostic=junit_xml_invalid
        plan_escape = {**plan_missing, "junit_xml": "../outside.xml"}
        rc_esc, row_esc = run_v3(plan_escape, root=self.root, evidence_dir=ev_dir)
        self.assertNotEqual(rc_esc, 0)
        self.assertEqual(row_esc["status"], "inconclusive")
        self.assertEqual(row_esc["diagnostic"], "junit_xml_invalid")
        self.assertTrue((ev_dir / row_esc["run_id"] / "evidence.json").is_file())

        # 4. pytest adapter without generated junit.xml -> terminal evidence.json with diagnostic=junit_xml_missing
        plan_pytest = {
            "schema": PLAN_SCHEMA, "binding": binding, "adapter": "pytest",
            "inputs": ["src/mod.py"], "argv": [sys.executable, "-c", "pass", "--"], "cwd": ".",
        }
        rc_py, row_py = run_v3(plan_pytest, root=self.root, evidence_dir=ev_dir)
        self.assertNotEqual(rc_py, 0)
        self.assertEqual(row_py["status"], "inconclusive")
        self.assertEqual(row_py["diagnostic"], "junit_xml_missing")
        self.assertTrue((ev_dir / row_py["run_id"] / "evidence.json").is_file())

    def test_junit_xml_preserves_failures_under_xml_namespaces(self) -> None:
        ns_xml = (
            b'<testsuites xmlns="http://example.com/junit">'
            b'<testsuite name="s">'
            b'<testcase classname="pkg.ns" name="test_ok"/>'
            b'<testcase classname="pkg.ns" name="test_fail"><failure xmlns="http://example.com/junit">boom</failure></testcase>'
            b'<testcase classname="pkg.ns" name="test_err"><error xmlns="http://example.com/junit">err</error></testcase>'
            b'<testcase classname="pkg.ns" name="test_skip"><skipped xmlns="http://example.com/junit"/></testcase>'
            b'</testsuite></testsuites>'
        )
        cases = parse_junit_xml_bytes(ns_xml)
        self.assertEqual(
            [(c["id"], c["outcome"]) for c in cases],
            [
                ("pkg.ns::test_ok", "passed"),
                ("pkg.ns::test_fail", "failed"),
                ("pkg.ns::test_err", "error"),
                ("pkg.ns::test_skip", "skipped"),
            ],
        )

    def test_pytest_rejects_caller_junitxml_and_publish_cases_enforces_limits(self) -> None:
        for bad_argv in (
            ["pytest", "--junitxml=evil.xml"],
            ["pytest", "-q", "--junitxml", "evil.xml"],
            ["pytest", "--", "--junitxml=evil.xml"],
        ):
            with self.assertRaisesRegex(ValueError, "pytest adapter manages --junitxml destination"):
                _pytest_command(bad_argv, Path("junit.xml"))

        inp = self._write("src/mod.py", "X = 1\n")
        spec_sha = hashlib.sha256(inp.read_bytes()).hexdigest()
        binding = {
            "kind": "task", "project_key": "proj-v3",
            "workspace_key": workspace_key(self.root), "task_id": "t-py",
            "task_version": "v1", "definition_sha256": spec_sha,
            "caller_instance": "test", "adapter": "pytest",
        }
        with self.assertRaisesRegex(ValueError, "pytest adapter manages --junitxml destination"):
            run_v3(
                {
                    "schema": PLAN_SCHEMA, "binding": binding, "adapter": "pytest",
                    "inputs": ["src/mod.py"], "argv": [sys.executable, "-c", "pass", "--junitxml=evil.xml"], "cwd": ".",
                },
                root=self.root,
                evidence_dir=self.root / ".ai-workspace" / "ev",
            )

        rows = [{"id": f"case.{i:04d}", "outcome": "passed", "assertions": []} for i in range(6)]
        with mock.patch.object(verification_plan, "CASE_MAX_COUNT", 3):
            out = publish_cases(self.root / "cases_max.json", rows, {}, complete=True, tests_run=6)
        self.assertEqual(out["case_count"], 3)
        self.assertFalse(out["collection_complete"])
        self.assertEqual(out["case_coverage"], "unknown")
        self.assertEqual(out["diagnostic"], "case_collection_budget_exhausted")

        big_rows = [{"id": f"big.{i:04d}." + ("x" * 100), "outcome": "passed", "assertions": []} for i in range(600)]
        with mock.patch.object(verification_plan, "CASE_TOTAL_BYTES", 4096):
            out_bytes = publish_cases(self.root / "cases_bytes.json", big_rows, {}, complete=True, tests_run=600)
        self.assertFalse(out_bytes["collection_complete"])
        self.assertEqual(out_bytes["case_coverage"], "unknown")
        self.assertEqual(out_bytes["diagnostic"], "case_collection_budget_exhausted")
        self.assertLessEqual(sum(p["bytes"] for p in out_bytes["case_pages"]["pages"]), 4096)

    def test_run_v3_junit_and_pytest_reject_symlink_xml(self) -> None:
        inp = self._write("src/mod.py", "X = 1\n")
        spec_sha = hashlib.sha256(inp.read_bytes()).hexdigest()
        binding = {
            "kind": "task", "project_key": "proj-sym",
            "workspace_key": workspace_key(self.root), "task_id": "t-sym",
            "task_version": "v1", "definition_sha256": spec_sha,
            "caller_instance": "test", "adapter": "junit-xml",
        }
        ev_dir = self.root / ".ai-workspace" / "ev"
        outside = Path(self.tmp.name).parent / f"outside-{os.getpid()}.xml"
        outside.write_text("<testsuite><testcase name='x'/></testsuite>", encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        (self.root / "reports").mkdir(parents=True, exist_ok=True)
        sym_path = self.root / "reports" / "sym.xml"
        try:
            os.symlink(outside, sym_path)
        except OSError as err:
            self.skipTest(f"symlink creation unavailable: {err}")  # sulde:allow-test-change(reason=Windows unprivileged symlink skipTest replaces silent return)

        rc_sym, row_sym = run_v3(
            {
                "schema": PLAN_SCHEMA, "binding": binding, "adapter": "junit-xml",
                "junit_xml": "reports/sym.xml", "inputs": ["src/mod.py"],
                "argv": [sys.executable, "-c", "pass"], "cwd": ".",
            },
            root=self.root, evidence_dir=ev_dir,
        )
        self.assertNotEqual(rc_sym, 0)
        self.assertEqual(row_sym["status"], "inconclusive")
        self.assertEqual(row_sym["diagnostic"], "junit_xml_invalid")

        # pytest adapter routes through bounded no-symlink read_bytes too
        py_script = (
            "import os, sys; "
            "dst = next(a.split('=', 1)[1] for a in sys.argv[1:] if a.startswith('--junitxml=')); "
            "os.symlink(sys.argv[1], dst)"
        )
        rc_py_sym, row_py_sym = run_v3(
            {
                "schema": PLAN_SCHEMA, "binding": {**binding, "adapter": "pytest"}, "adapter": "pytest",
                "inputs": ["src/mod.py"], "argv": [sys.executable, "-c", py_script, str(outside)], "cwd": ".",
            },
            root=self.root, evidence_dir=ev_dir,
        )
        self.assertNotEqual(rc_py_sym, 0)
        self.assertEqual(row_py_sym["status"], "inconclusive")
        self.assertEqual(row_py_sym["diagnostic"], "junit_xml_invalid")

    def test_run_v3_junit_green_end_to_end_to_closeout_and_multistack_init(self) -> None:
        spec = self._write("docs/req.md", "# Spec\n")
        self._write("src/mod.py", "X = 1\n")
        spec_sha = hashlib.sha256(spec.read_bytes()).hexdigest()
        binding = {
            "kind": "task", "project_key": "proj-e2e",
            "workspace_key": workspace_key(self.root), "task_id": "t-e2e",
            "task_version": "v1", "definition_sha256": spec_sha,
            "caller_instance": "test", "adapter": "junit-xml",
        }
        ev_dir = self.root / ".ai-workspace" / "ev"
        xml_writer = (
            "from pathlib import Path; "
            "p = Path('reports/pass.xml'); p.parent.mkdir(parents=True, exist_ok=True); "
            "p.write_text('<testsuite xmlns=\"http://example.com/junit\"><testcase classname=\"pkg.t\" name=\"test_ok\"/></testsuite>', encoding='utf-8')"
        )
        rc, row = run_v3(
            {
                "schema": PLAN_SCHEMA, "binding": binding, "adapter": "junit-xml",
                "junit_xml": "reports/pass.xml", "inputs": ["src/mod.py"],
                "argv": [sys.executable, "-c", xml_writer], "cwd": ".",
            },
            root=self.root, evidence_dir=ev_dir,
        )
        self.assertEqual(rc, 0, row)
        self.assertEqual(row["status"], "passed")
        self.assertEqual(row["assertion_observation"], "case_outcome_only")

        ev_rel = f".ai-workspace/ev/{row['run_id']}/evidence.json"
        ev_sha = hashlib.sha256((self.root / ev_rel).read_bytes()).hexdigest()
        definition = {
            "binding": binding,
            "requirements": [
                {"id": "req-optin", "version": "v1", "required": True, "accept_case_outcome_only": True,
                 "description": "e2e case outcome", "scope": "src/mod.py",
                 "source": {"path": "docs/req.md", "sha256": spec_sha}},
            ],
            "associations": [
                {"requirement_id": "req-optin", "requirement_version": "v1",
                 "path": ev_rel, "sha256": ev_sha, "case_id": "pkg.t::test_ok"},
            ],
        }
        budget = EvaluationBudget(time.monotonic() + 5)
        with FrozenReadSet(budget):
            view = project(self.root, definition, budget, history=[])
        self.assertEqual(view["requirements"][0]["assessment"], "supported")
        self.assertEqual(task_closeout.assess(view)["status"], "complete")

        # Multi-stack init_project coverage for Go, Rust, Flutter
        for stack, manifest, body in (
            ("go", "go.mod", "module example.com/app\n\ngo 1.22\n"),
            ("rust", "Cargo.toml", "[package]\nname = \"app\"\nversion = \"0.1.0\"\n"),
            ("flutter", "pubspec.yaml", "name: app\nenvironment:\n  sdk: '>=3.0.0 <4.0.0'\n"),
        ):
            with self.subTest(stack=stack):
                sroot = self.root / f"stack_{stack}"
                sroot.mkdir()
                (sroot / manifest).write_text(body, encoding="utf-8")
                self.assertEqual(detect_stacks(sroot), (stack,))
                res = init_hygiene_config(sroot, apply=True)
                self.assertEqual(res["action"], "create")
                self.assertTrue((sroot / ".sulde-config.yaml").is_file())
                self.assertTrue((sroot / ".sulde-hygiene-baseline.json").is_file())
                self.assertEqual(cli_main(["check", "--root", str(sroot), "--ratchet"]), 0)


if __name__ == "__main__":
    unittest.main()
