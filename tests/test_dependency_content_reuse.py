"""Real run_plan subprocesses: same version and environment, changed package bytes."""
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_test_evidence import load_module

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/release"))


class DependencyContentReuseTests(unittest.TestCase):
    def test_same_version_content_change_reexecutes_and_exposes_real_runner_failure(self):
        module = load_module()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            dependency = root / "dependencies"
            dependency.mkdir()
            package = dependency / "review_identity_dep.py"
            package.write_text("VALUE = 1\n", encoding="utf-8")
            metadata = dependency / "review_identity_dep-1.0.dist-info"
            metadata.mkdir()
            (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: review_identity_dep\nVersion: 1.0\n", encoding="utf-8")
            (metadata / "RECORD").write_text("review_identity_dep.py,,\nreview_identity_dep-1.0.dist-info/METADATA,,\nreview_identity_dep-1.0.dist-info/RECORD,,\n", encoding="utf-8")
            distribution = importlib.metadata.PathDistribution(metadata)
            scripts = root / "scripts"
            scripts.mkdir()
            runner = scripts / "runner.py"
            runner.write_text("import review_identity_dep\nassert review_identity_dep.VALUE == 1\n", encoding="utf-8")
            plan = {"base": "dev", "head": "fixture", "risk": "small", "tests": ["tests.fixture"], "suite": "targeted"}
            env = {"PYTHONPATH": str(dependency), "PYTHONDONTWRITEBYTECODE": "1"}
            allowed = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), Path(__file__).resolve().parents[1])
            search = list(dict.fromkeys(str(Path(path or os.getcwd()).resolve()) for path in sys.path
                if "site-packages" not in Path(path).parts
                and any(Path(path or os.getcwd()).resolve().is_relative_to(base) for base in allowed)))
            with mock.patch.dict(os.environ, env), mock.patch.object(module, "ROOT", root), \
                    mock.patch.object(sys, "path", search), \
                    mock.patch.object(module, "RUNNER", runner), \
                    mock.patch.object(module, "_git", return_value="scripts/runner.py\0"), \
                    mock.patch.object(module, "evidence_root", return_value=root / "evidence"), \
                    mock.patch.object(module, "clean_source_bytecode", return_value={}), \
                    mock.patch.object(module.importlib.metadata, "distributions", return_value=[distribution]):
                first_code, first = module.run_plan(plan)
                self.assertEqual((first_code, first["status"], first["reused"]), (0, "passed", False))
                second_code, second = module.run_plan(plan)
                self.assertEqual((second_code, second["reused"], second["execution_summary"]["executed"]), (0, True, 0))
                self.assertEqual(first["run_id"], second["reuse_decision"]["source_run_id"])
                package.write_text("VALUE = 2\n", encoding="utf-8")
                third_code, third = module.run_plan(plan)
                self.assertNotEqual(third_code, 0)
                self.assertFalse(third["reused"])
                self.assertIn("dependencies", third["reuse_decision"]["changed_inputs"])
                self.assertEqual(third["input_identity_before"]["python_dependencies"], first["input_identity_before"]["python_dependencies"])
                self.assertNotEqual(third["evidence_key"], first["evidence_key"])
                with mock.patch.object(module, "DEPENDENCY_MAX_FILES", 0):
                    package.write_text("VALUE = 1\n", encoding="utf-8")
                    code, limited = module.run_plan(plan)
                    self.assertEqual((code, limited["status"], limited["reused"]), (0, "passed", False))
                    self.assertEqual(limited["execution_summary"]["executed"], 1)
                    self.assertEqual(limited["reuse_decision"]["reason"], "dependency_closure_unproven")
                    self.assertFalse(limited["reuse_eligible"])
                unrecorded = dependency / "unrecorded_dep.py"
                unrecorded.write_text("VALUE = 1\n", encoding="utf-8")
                runner.write_text("import unrecorded_dep\nassert unrecorded_dep.VALUE == 1\n", encoding="utf-8")
                unrecorded_code, unrecorded_first = module.run_plan(plan)
                self.assertEqual(unrecorded_code, 0)
                unrecorded.write_text("VALUE = 2\n", encoding="utf-8")
                changed_code, changed = module.run_plan(plan)
                direct = subprocess.run([sys.executable, "-B", str(runner)], cwd=root,
                    env=dict(os.environ), capture_output=True)
                self.assertNotEqual(direct.returncode, 0)
                self.assertNotEqual(changed_code, 0, "an unrecorded import must not reuse an old pass")
                self.assertFalse(changed["reused"])
                self.assertFalse(unrecorded_first["reuse_eligible"])
                self.assertEqual(changed["reuse_decision"]["dependency_reason"], "dependency_directory_membership_unproven")
                unrecorded.unlink()
                runner.write_text("import review_identity_dep\nassert review_identity_dep.VALUE == 1\n", encoding="utf-8")
                package.unlink()
                missing_code, missing = module.run_plan(plan)
                self.assertNotEqual(missing_code, 0)
                self.assertFalse(missing["reused"])
                self.assertEqual(missing["reuse_decision"]["dependency_reason"], "dependency_file_unavailable")
                package.write_text("VALUE = 1\n", encoding="utf-8")
                data = dependency / "config.json"
                data.write_text('{"value": 1}', encoding="utf-8")
                runner.write_text("import json\nfrom pathlib import Path\nimport review_identity_dep\n"
                    "assert json.loads(Path(review_identity_dep.__file__).with_name('config.json').read_text())['value'] == 1\n", encoding="utf-8")
                data_code, data_first = module.run_plan(plan)
                self.assertEqual(data_code, 0)
                self.assertFalse(data_first["reuse_eligible"])
                data.write_text('{"value": 2}', encoding="utf-8")
                changed_code, changed = module.run_plan(plan)
                self.assertNotEqual(changed_code, 0)
                self.assertFalse(changed["reused"])
                self.assertEqual(changed["reuse_decision"]["dependency_reason"], "dependency_directory_membership_unproven")
                data.unlink()
                runner.write_text("import review_identity_dep\nassert review_identity_dep.VALUE == 1\n", encoding="utf-8")
                unknown_directory = dependency / "unproven-directory"
                unknown_directory.mkdir()
                self.assertEqual(module._dependency_contents()["reason"], "dependency_directory_membership_unproven")
                unknown_directory.rmdir()
                with mock.patch.object(module.os, "scandir", side_effect=PermissionError("unreadable directory")):
                    self.assertEqual(module._dependency_contents()["status"], "unproven")
                with mock.patch.object(module, "DEPENDENCY_MAX_FILES", 6):
                    member_budget_code, member_budget = module.run_plan(plan)
                    self.assertEqual((member_budget_code, member_budget["reused"]), (0, False))
                    self.assertEqual(member_budget["reuse_decision"]["dependency_reason"], "dependency_scan_budget")
                external = root / "external-source"
                external.mkdir()
                outside_package = external / "review_identity_dep.py"
                outside_package.write_text("VALUE = 1\n", encoding="utf-8")
                (dependency / "editable.pth").write_text(str(external) + "\n", encoding="utf-8")
                (metadata / "RECORD").write_text("editable.pth,,\nreview_identity_dep-1.0.dist-info/METADATA,,\nreview_identity_dep-1.0.dist-info/RECORD,,\n", encoding="utf-8")
                with mock.patch.dict(os.environ, {"PYTHONPATH": str(external)}):
                    editable_code, editable = module.run_plan(plan)
                    self.assertEqual((editable_code, editable["reused"]), (0, False))
                    self.assertEqual(editable["reuse_decision"]["dependency_reason"], "dependency_search_indirection")
                    outside_package.write_text("VALUE = 2\n", encoding="utf-8")
                    self.assertNotEqual(module.run_plan(plan)[0], 0)
                (metadata / "direct_url.json").write_text('{"dir_info":{"editable":true}}', encoding="utf-8")
                (dependency / "editable.pth").unlink()
                (metadata / "RECORD").write_text("review_identity_dep-1.0.dist-info/METADATA,,\nreview_identity_dep-1.0.dist-info/RECORD,,\n", encoding="utf-8")
                self.assertEqual(module._dependency_contents()["reason"], "direct_url_dependency_unproven")
                (metadata / "direct_url.json").unlink()
                (dependency / "unlisted.pth").write_text(str(external), encoding="utf-8")
                self.assertEqual(module._dependency_contents()["reason"], "dependency_search_indirection")
                with mock.patch.object(sys, "path", [str(root.parent / "unproven-search")]):
                    self.assertEqual(module._dependency_contents()["reason"], "external_python_search_root")

    def test_preflight_content_identity_is_bound_and_observation_times_are_not(self):
        module = load_module()
        selected = {"risk": "small", "tests": ["tests.fixture"]}
        runtime = {"schema": "sulde-python-environment-v1", "executable": "/python", "executable_sha256": "a" * 64,
            "checked_at": "first", "environment": {"dependencies": {"PyYAML": {"version": "6.0", "content_sha256": "b" * 64}}}}
        with mock.patch.object(module, "_workspace_digest", return_value="workspace"), \
                mock.patch.object(module, "_dependency_contents", return_value={"status": "complete"}), \
                mock.patch.object(module.importlib.metadata, "distributions", return_value=[]):
            first = module.input_identity(selected, python_runtime=runtime)
            later = module.input_identity(selected, python_runtime={**runtime, "checked_at": "later"})
            self.assertEqual(first, later)
            changed = module.input_identity(selected, python_runtime={**runtime, "executable_sha256": "c" * 64})
            self.assertNotEqual(first, changed)
            runtime["environment"]["dependencies"]["PyYAML"]["content_sha256"] = "d" * 64
            self.assertNotEqual(first, module.input_identity(selected, python_runtime=runtime))

    def test_path_symlink_loops_are_unproven_and_do_not_stop_successful_runner(self):
        module = load_module()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            dependency = root / "dependencies"
            metadata = dependency / "loop_fixture-1.0.dist-info"
            metadata.mkdir(parents=True)
            (dependency / "ordinary_dep.py").write_text("VALUE = 1\n", encoding="utf-8")
            (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: loop_fixture\nVersion: 1.0\n", encoding="utf-8")
            record = metadata / "RECORD"
            normal_manifest = "ordinary_dep.py,,\nloop_fixture-1.0.dist-info/METADATA,,\nloop_fixture-1.0.dist-info/RECORD,,\n"
            record.write_text(normal_manifest, encoding="utf-8")
            distribution = importlib.metadata.PathDistribution(metadata)
            scripts = root / "scripts"
            scripts.mkdir()
            runner = scripts / "runner.py"
            runner.write_text("from pathlib import Path\np = Path('executions.txt')\n"
                "p.write_text((p.read_text() if p.exists() else '') + 'ran\\n')\n", encoding="utf-8")
            loop = dependency / "loop.py"
            try:
                loop.symlink_to(loop.name)
            except OSError as error:
                self.skipTest(f"native symlink unavailable: {type(error).__name__}")
            loop.unlink()
            allowed = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), Path(__file__).resolve().parents[1])
            search = list(dict.fromkeys(str(Path(path or os.getcwd()).resolve()) for path in sys.path
                if "site-packages" not in Path(path).parts
                and any(Path(path or os.getcwd()).resolve().is_relative_to(base) for base in allowed)))
            plan = {"base": "dev", "head": "fixture", "risk": "small", "tests": ["tests.fixture"], "suite": "targeted"}
            with mock.patch.dict(os.environ, {"PYTHONPATH": str(dependency), "PYTHONDONTWRITEBYTECODE": "1"}), \
                    mock.patch.object(sys, "path", search), mock.patch.object(module, "ROOT", root), \
                    mock.patch.object(module, "RUNNER", runner), \
                    mock.patch.object(module, "_git", return_value="scripts/runner.py\0"), \
                    mock.patch.object(module, "evidence_root", return_value=root / "evidence"), \
                    mock.patch.object(module, "clean_source_bytecode", return_value={}), \
                    mock.patch.object(module.importlib.metadata, "distributions", return_value=[distribution]):
                self.assertEqual(module._dependency_contents()["status"], "complete")
                self.assertEqual(module.run_plan(plan)[0], 0)
                self.assertTrue(module.run_plan(plan)[1]["reused"])
                locate = distribution.locate_file
                for boundary in ("manifest", "search_root", "distribution_root"):
                    loop = (dependency if boundary == "manifest" else root) / "loop.py"
                    loop.symlink_to(loop.name)
                    record.write_text(normal_manifest + ("loop.py,,\n" if boundary == "manifest" else ""), encoding="utf-8")
                    with mock.patch.object(sys, "path", [*search, *([str(loop)] if boundary == "search_root" else [])]), \
                            mock.patch.object(distribution, "locate_file", side_effect=lambda value:
                                loop if boundary == "distribution_root" and str(value) == "" else locate(value)):
                        with self.subTest(boundary=boundary, observation="helper"):
                            self.assertEqual(module._dependency_contents()["status"], "unproven")
                        with self.subTest(boundary=boundary, observation="run_plan"):
                            count = len((root / "executions.txt").read_text().splitlines())
                            code, row = module.run_plan(plan)
                            self.assertEqual((code, row["status"], row["reused"]), (0, "passed", False))
                            self.assertFalse(row["reuse_eligible"])
                            self.assertEqual(row["execution_summary"]["executed"], 1)
                            self.assertEqual(len((root / "executions.txt").read_text().splitlines()), count + 1)
                    loop.unlink()


if __name__ == "__main__":
    unittest.main()
