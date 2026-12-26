from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from sulde.advisory.edit_hygiene import evaluate_edit_hygiene
from sulde.hygiene import HygieneConfig, HygieneConfigError, config_from_mapping
from sulde.hygiene.deps import inspect_manifest_diff, parse_manifest, scan_deps


class HygieneDepsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hygiene-deps-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, text: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_python310_fallback_parser_and_degraded_guard(self) -> None:
        toml_ok = '[project]\nname = "demo"\ndependencies = [\n  "PyYAML>=6.0",\n  "requests==2.32.0",\n]\n'
        toml_bad = '[project]\ndependencies = [\n  { name = "weird" }\n]\n'
        with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
            parsed = parse_manifest("pyproject.toml", toml_ok)
            degraded = parse_manifest("pyproject.toml", toml_bad)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.parse_status, "ok")
        self.assertEqual(parsed.runtime_deps, ("pyyaml", "requests"))
        self.assertIsNotNone(degraded)
        self.assertEqual(degraded.parse_status, "degraded")

    def test_manifest_diff_advisory_and_deprecated_and_overlap(self) -> None:
        before = '{"dependencies": {"dayjs": "^1.11.0"}}'
        after = '{"dependencies": {"dayjs": "^1.11.0", "moment": "^2.30.0", "axios": "^1.7.0"}}'
        findings = inspect_manifest_diff("package.json", before, after, HygieneConfig())
        kinds = {(f.kind, f.symbol) for f in findings}
        self.assertIn(("dep_added_review", "moment"), kinds)
        self.assertIn(("dep_added_review", "axios"), kinds)
        self.assertIn(("overlapping_dependency", "js_date"), kinds)
        self.assertTrue(any("DEPRECATED" in f.message for f in findings if f.symbol == "moment"))

        self._write("package.json", before)
        hint = evaluate_edit_hygiene(
            "PreToolUse",
            {"tool_name": "Write", "tool_input": {"file_path": str(self.root / "package.json"), "content": after}},
            self.root, ["package.json"], {},
        )
        self.assertIn("dep_added_review", hint)
        self.assertIn("overlapping_dependency", hint)

    def test_ghost_dependency_checks_runtime_only_skips_optional_and_dev_and_discloses_dynamic(self) -> None:
        self._write(
            "pyproject.toml",
            '[project]\nname = "demo"\ndependencies = ["PyYAML>=6.0", "httpx>=0.27", "unused-rt>=1.0"]\n'
            '[project.optional-dependencies]\ndev = ["pytest>=8.0", "ruff>=0.4"]\n',
        )
        self._write("package.json", '{"dependencies": {"lodash": "^4.17", "ghost-js": "^1.0"}, "devDependencies": {"vitest": "^1.0"}}')
        self._write("app/main.py", "import yaml\nimport httpx\nimport importlib\ndef load(n): return importlib.import_module(n)\n")
        self._write("web/app.ts", "import _ from 'lodash';\nconsole.log(_);\n")

        rep = scan_deps(self.root, HygieneConfig())
        self.assertEqual(rep.coverage, "partial_dynamic_imports")
        ghosts = {(f.path, f.symbol) for f in rep.findings if f.kind == "ghost_dependency"}
        self.assertEqual(ghosts, {("pyproject.toml", "unused-rt"), ("package.json", "ghost-js")})
        self.assertTrue(all("partial_dynamic_imports" in f.message for f in rep.findings if f.kind == "ghost_dependency"))

    def test_py310_fallback_multiline_extras_cargo_gradle_dotted_pkg_and_overlap_diff(self) -> None:
        toml_extras = (
            '[tool.meta]\ndescription = """\n[project]\ndependencies = ["fake-inside-doc>=1.0"]\n"""\n'
            '[project]\nname = "demo"\ndependencies = [\n'
            '  "requests[security]>=2.0", # inline comment ]\n'
            '  "uvicorn[standard]>=0.20",\n'
            ']\n'
        )
        toml_dyn = '[project]\ndependencies = dynamic_var\n'
        toml_unbal = '[project]\ndependencies = ["requests>=2.0"\n'
        cargo = (
            '[dependencies]\n'
            'tokio = {\n  version = "1.0",\n  features = ["full"]\n}\n'
            '[dependencies.serde]\nversion = "1.0"\n'
            '[dev-dependencies.insta]\nversion = "1.0"\n'
        )
        gradle = '[libraries]\nretrofit = {\n  module = "com.squareup.retrofit2:retrofit",\n  version = "2.9"\n}\n'

        with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
            p_ex = parse_manifest("pyproject.toml", toml_extras)
            p_dyn = parse_manifest("pyproject.toml", toml_dyn)
            p_unb = parse_manifest("pyproject.toml", toml_unbal)
            p_cargo = parse_manifest("Cargo.toml", cargo)
            p_grad = parse_manifest("libs.versions.toml", gradle)
        self.assertEqual((p_ex.parse_status, p_ex.runtime_deps), ("ok", ("requests", "uvicorn")))
        self.assertEqual(p_dyn.parse_status, "degraded")
        self.assertEqual(p_unb.parse_status, "degraded")
        self.assertEqual(p_cargo.runtime_deps, ("serde", "tokio"))
        self.assertEqual(p_cargo.dev_deps, ("insta",))
        self.assertEqual(p_grad.runtime_deps, ("retrofit",))

        # With real tomllib, Cargo & gradle also match
        self.assertEqual(parse_manifest("Cargo.toml", cargo).runtime_deps, ("serde", "tokio"))
        self.assertEqual(parse_manifest("libs.versions.toml", gradle).runtime_deps, ("retrofit",))

        # requirements token boundary, pubspec 4-space indent, go.mod require(
        self.assertEqual(parse_manifest("requirements-latest.txt", "httpx>=0.27\n").runtime_deps, ("httpx",))
        self.assertEqual(parse_manifest("requirements-docker.txt", "httpx>=0.27\n").runtime_deps, ("httpx",))
        self.assertEqual(parse_manifest("requirements-device.txt", "httpx>=0.27\n").runtime_deps, ("httpx",))
        self.assertEqual(parse_manifest("requirements-dev.txt", "pytest>=8\n").dev_deps, ("pytest",))
        self.assertEqual(parse_manifest("pubspec.yaml", "dependencies:\n    dio: ^5.0\n        nested: 1\n").runtime_deps, ("dio",))
        self.assertEqual(parse_manifest("go.mod", "module ex.com/a\nrequire(\n  github.com/pkg/errors v0.9.1\n)\n").runtime_deps, ("github.com/pkg/errors",))

        # Dotted Python package (ruamel.yaml) & normalized package_import_map
        self._write("pyproject.toml", '[project]\ndependencies = ["ruamel.yaml>=0.18", "My_Pkg>=1.0"]\n')
        self._write("app/cfg.py", "import ruamel.yaml\nimport custom_mod\n")
        cfg = config_from_mapping({"deps": {"package_import_map": {"My_Pkg": "custom_mod"}}})
        self.assertEqual([f for f in scan_deps(self.root, cfg).findings if f.kind == "ghost_dependency"], [])

        # Non-dict overlap_groups / package_import_map rejected
        with self.assertRaises(HygieneConfigError):
            config_from_mapping({"deps": {"overlap_groups": ["bad"]}})
        with self.assertRaises(HygieneConfigError):
            config_from_mapping({"deps": {"package_import_map": ["bad"]}})

        # Overlap diffing: unchanged overlap NOT re-emitted; growing overlap IS emitted
        b_ov = '{"dependencies": {"dayjs": "^1.11", "moment": "^2.30"}}'
        a_same = '{"dependencies": {"dayjs": "^1.11", "moment": "^2.30", "lodash": "^4.17"}}'
        a_grow = '{"dependencies": {"dayjs": "^1.11", "moment": "^2.30", "date-fns": "^3.0"}}'
        self.assertFalse(any(f.kind == "overlapping_dependency" for f in inspect_manifest_diff("package.json", b_ov, a_same, HygieneConfig())))
        self.assertTrue(any(f.kind == "overlapping_dependency" and f.symbol == "js_date" for f in inspect_manifest_diff("package.json", b_ov, a_grow, HygieneConfig())))

    def test_normalized_non_py_ignore_and_import_map_and_req_urls_and_empty_gomod(self) -> None:
        # requirements.txt filters URLs, .whl, and local paths; empty go.mod require () doesn't leak into replace
        req = "requests>=2.31\nfile:///tmp/pkg.tar.gz\nhttps://example.com/a.whl\ndist/local-1.0-py3-none-any.whl\n./vendor/pkg\n../up/pkg\n/abs/pkg\n"
        self.assertEqual(parse_manifest("requirements.txt", req).runtime_deps, ("requests",))
        gomod = "module ex.com/app\ngo 1.21\nrequire ()\nreplace ex.com/old => ex.com/new v1.0.0\n"
        self.assertEqual(parse_manifest("go.mod", gomod).runtime_deps, ())
        self.assertEqual(parse_manifest("go.mod", "module ex.com/app\nrequire ( github.com/a/b v1.0.0 )\n").runtime_deps, ("github.com/a/b",))

        # Underscore/case-preserving Dart/Rust/Go deps work in both ignore_ghost_packages and package_import_map
        self._write("pubspec.yaml", "name: my_app\ndependencies:\n  shared_preferences: ^2.0\n  flutter:\n    sdk: flutter\n")
        self._write("Cargo.toml", '[package]\nname = "r"\n[dependencies]\nrand_core = "0.6"\n')
        self._write("go.mod", "module ex.com/app\nrequire (\n  github.com/BurntSushi/toml v1.3.2\n)\n")
        self._write("lib/main.dart", "import 'package:flutter/material.dart';\n")
        self._write("src/lib.rs", "fn f() {}\n")
        self._write("cmd/main.go", 'package main\nfunc main() {}\n')

        cfg_ign = config_from_mapping({"deps": {"ignore_ghost_packages": ["shared_preferences", "rand_core", "github.com/BurntSushi/toml"]}})
        self.assertEqual([f for f in scan_deps(self.root, cfg_ign).findings if f.kind == "ghost_dependency"], [])

        self._write("lib/main.dart", "import 'package:prefs_alias/p.dart';\n")
        self._write("src/lib.rs", "use rand_alt::Rng;\n")
        self._write("cmd/main.go", 'package main\nimport "toml.example/alt"\n')
        cfg_map = config_from_mapping({
            "deps": {
                "package_import_map": {
                    "shared_preferences": "prefs_alias",
                    "rand_core": "rand_alt",
                    "github.com/BurntSushi/toml": "toml.example/alt",
                }
            }
        })
        self.assertEqual([f for f in scan_deps(self.root, cfg_map).findings if f.kind == "ghost_dependency"], [])


if __name__ == "__main__":
    unittest.main()
