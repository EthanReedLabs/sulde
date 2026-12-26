from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sulde import SuldeLayout, SuldePathError, kb_home, launcher_home, layout, sulde_home, sync_repository_path
from sulde.hygiene import HygieneConfig, HygieneConfigError, load_config
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.structure import (
    build_baseline,
    evaluate_ratchet,
    inspect_edit_hygiene,
    load_baseline,
    save_baseline,
    scan_structure,
)


class SuldePackageAndBudgetTests(unittest.TestCase):
    def test_sulde_hygiene_stays_within_complexity_and_stitching_budget(self) -> None:
        hygiene_dir = ROOT / "sulde" / "hygiene"
        total_lines = 0
        for path in sorted(hygiene_dir.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            file_lines = len(source.splitlines())
            self.assertLessEqual(file_lines, 280, f"{path.name} is {file_lines} LOC (limit 280)")
            total_lines += file_lines
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    span = (node.end_lineno or node.lineno) - node.lineno + 1
                    self.assertLessEqual(span, 120, f"{path.name}:{node.name} is {span} LOC")
        self.assertLessEqual(total_lines, 3250, f"sulde/hygiene total LOC {total_lines} must be <= 3250")

        # Zero runpy.run_path or sys.path.insert anywhere inside sulde/ (except canonical loader.py)
        sulde_findings = scan_structure(
            ROOT / "sulde", HygieneConfig(stitching_allowlist=("loader.py",))
        )
        stitching = [f for f in sulde_findings if f.kind == "forbidden_stitching"]
        self.assertEqual(stitching, [], f"unexpected stitching in sulde/: {stitching}")

    def test_sulde_paths_canonical_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home_dir = Path(tmp) / "sulde-home"
            selected = layout(home=home_dir)
            self.assertIsInstance(selected, SuldeLayout)
            self.assertEqual(selected.root, home_dir.resolve())
            self.assertEqual(selected.kb, home_dir.resolve() / "data" / "kb")
            with mock.patch.dict(os.environ, {"SULDE_HOME": str(home_dir)}, clear=False):
                os.environ.pop("SULDE_KB_HOME", None)
                self.assertEqual(sulde_home(), home_dir.resolve())
                self.assertEqual(kb_home(), home_dir.resolve() / "data" / "kb")
                self.assertEqual(launcher_home(kb_home()), home_dir.resolve())
            sync_dir = selected.kb / "mem-sync-repo"
            sync_dir.mkdir(parents=True)
            self.assertEqual(sync_repository_path("mem-sync-repo", home=selected.kb), sync_dir.resolve())
            with self.assertRaises(SuldePathError):
                sync_repository_path("/tmp/outside-repo", home=selected.kb)


class StructureScannerAndRatchetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, content: str) -> Path:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def test_clean_python_and_ts_pass(self) -> None:
        self._write("pkg/clean.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
        self._write("web/util.ts", "export function greet(name: string): string {\n  return `hi ${name}`;\n}\n")
        self.assertEqual(scan_structure(self.root), [])

    def test_detects_long_file_long_function_and_deep_nesting(self) -> None:
        cfg = HygieneConfig(max_file_lines=30, max_function_lines=10, max_nesting_depth=3)
        deep_fn = (
            "def deep(x):\n"
            "    if x > 0:\n"
            "        for i in range(x):\n"
            '            while i' ':\n'
            "                with open('/dev/null') as f" ':\n'
            "                    return f\n"
        )
        long_fn = "def bloated():\n" + "".join(f"    v{i} = {i}\n" for i in range(12)) + "    return v0\n"
        filler = "\n".join(f"X{i} = {i}" for i in range(20))
        self._write("pkg/bad.py", deep_fn + "\n" + long_fn + "\n" + filler + "\n")

        findings = scan_structure(self.root, cfg)
        kinds = {(f.kind, f.symbol) for f in findings}
        self.assertIn(("file_too_long", "<file>"), kinds)
        self.assertIn(("function_too_long", "bloated"), kinds)
        self.assertIn(("nesting_too_deep", "deep"), kinds)

    def test_elif_chain_does_not_inflate_nesting_depth(self) -> None:
        cfg = HygieneConfig(max_nesting_depth=2)
        code = (
            "def route(k):\n"
            "    if k == 1:\n        return 1\n"
            "    elif k == 2:\n        return 2\n"
            "    elif k == 3:\n        return 3\n"
            "    elif k == 4:\n        return 4\n"
            "    else:\n        return 0\n"
        )
        self.assertEqual(inspect_edit_hygiene("pkg/route.py", code, cfg), [])

    def test_non_python_brace_file_checks(self) -> None:
        cfg = HygieneConfig(max_file_lines=20, max_function_lines=8, max_nesting_depth=2, canonical_helpers={"kbHome": "shared/paths.ts"})
        ts = (
            "export function kbHome() {\n"
            "  if (true) {\n"
            "    for (let i = 0; i < 3; i++) {\n"
            "      while (false) {\n"
            "        console.log(i);\n"
            "      }\n"
            "    }\n"
            "  }\n"
            "  const a = 1;\n"
            "  return a;\n"
            "}\n"
        ) + "// pad\n" * 15
        findings = inspect_edit_hygiene("app/dup.ts", ts, cfg)
        kinds = {f["kind"] for f in findings}
        self.assertEqual(kinds, {"file_too_long", "function_too_long", "nesting_too_deep", "duplicate_helper"})

    def test_forbidden_stitching_and_allowlist(self) -> None:
        code = (
            "import runpy, sys\n"
            "from runpy import run_path\n"
            "sys.path.insert(0, '/x')\n"
            "sys.path.append('/y')\n"
            "runpy.run_path('a.py')\n"
            "run_path('b.py')\n"
        )
        self._write("pkg/lib.py", code)
        self._write("hooks/entry.py", code)
        cfg = HygieneConfig(stitching_allowlist=("hooks/*",))
        findings = scan_structure(self.root, cfg)
        self.assertTrue(all(f.path == "pkg/lib.py" for f in findings))
        by_sym = {f.symbol: f.metric for f in findings}
        self.assertEqual(by_sym["runpy.run_path"], 2)
        self.assertEqual(by_sym["sys.path.insert"], 1)
        self.assertEqual(by_sym["sys.path.append"], 1)

    def test_duplicate_canonical_helper_respects_owner(self) -> None:
        cfg = HygieneConfig(canonical_helpers={"kb_home": "sulde.paths"})
        self._write("sulde/paths.py", "def kb_home():\n    return '/ok'\n")
        self._write("other/copy.py", "def kb_home():\n    return '/dup'\n")
        findings = scan_structure(self.root, cfg)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].kind, "duplicate_helper")
        self.assertEqual(findings[0].path, "other/copy.py")

    def test_ratchet_passes_unchanged_or_shrunk_and_fails_on_growth_or_new(self) -> None:
        cfg = HygieneConfig(max_function_lines=5)
        body6 = "def legacy():\n" + "".join(f"    x{i} = {i}\n" for i in range(6))
        self._write("pkg/mod.py", body6)
        baseline_path = self.root / ".sulde-hygiene-baseline.json"
        save_baseline(baseline_path, build_baseline(scan_structure(self.root, cfg)))
        baseline = load_baseline(baseline_path)

        # Unchanged passes
        res_same = evaluate_ratchet(scan_structure(self.root, cfg), baseline)
        self.assertTrue(res_same.passed)
        self.assertEqual(len(res_same.grandfathered), 1)

        # Shrunk (still > limit 5, now 6 lines total instead of 7) passes and marks improved
        body5 = "def legacy():\n" + "".join(f"    x{i} = {i}\n" for i in range(5))
        self._write("pkg/mod.py", body5)
        res_shrunk = evaluate_ratchet(scan_structure(self.root, cfg), baseline)
        self.assertTrue(res_shrunk.passed)
        self.assertEqual(len(res_shrunk.improved), 1)

        # Growth (now 8 lines > baseline 7) MUST FAIL
        body7 = "def legacy():\n" + "".join(f"    x{i} = {i}\n" for i in range(7))
        self._write("pkg/mod.py", body7)
        res_grew = evaluate_ratchet(scan_structure(self.root, cfg), baseline)
        self.assertFalse(res_grew.passed)
        self.assertEqual(len(res_grew.regressed_violations), 1)

        # Brand new violation MUST FAIL
        self._write("pkg/mod.py", body6 + "\ndef newcomer():\n" + "".join(f"    y{i} = {i}\n" for i in range(6)))
        res_new = evaluate_ratchet(scan_structure(self.root, cfg), baseline)
        self.assertFalse(res_new.passed)
        self.assertEqual(len(res_new.new_violations), 1)
        self.assertEqual(res_new.new_violations[0].symbol, "newcomer")

    def test_cli_ratchet_and_config_errors(self) -> None:
        self._write(".sulde-config.yaml", "hygiene:\n  max_function_lines: 4\n")
        self._write("pkg/a.py", "def big():\n    a=1\n    b=2\n    c=3\n    d=4\n    return d\n")
        self.assertEqual(cli_main(["update-baseline", "--root", str(self.root)]), 0)
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--ratchet", "--json"]), 0)

        # Grow function by 1 line -> exit 1
        self._write("pkg/a.py", "def big():\n    a=1\n    b=2\n    c=3\n    d=4\n    e=5\n    return e\n")
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--ratchet"]), 1)

        # Invalid config -> exit 2
        self._write(".sulde-config.yaml", "hygiene:\n  max_file_lines: -5\n")
        with self.assertRaises(HygieneConfigError):
            load_config(self.root)
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--structure"]), 2)
        self.assertEqual(cli_main(["check", "--root", str(self.root / "nonexistent")]), 2)

    def test_scan_structure_prunes_excluded_dirs_including_sulde_and_tmp(self) -> None:
        bad = "def huge():\n" + "".join(f"    v{i} = {i}\n" for i in range(15))
        self._write("pkg/ok.py", "x = 1\n")
        self._write(".ai-workspace/nested/bad.py", bad)
        self._write(".sulde/public-export/bad.py", bad)
        self._write(".tmp/s3b/bad.py", bad)
        visited: list[str] = []
        real_walk = os.walk

        def spy_walk(top, **kwargs):
            for dirpath, dirs, files in real_walk(top, **kwargs):
                visited.append(Path(dirpath).relative_to(self.root).as_posix())
                yield dirpath, dirs, files

        cfg = HygieneConfig(max_function_lines=5)
        with mock.patch("sulde.hygiene.os.walk", side_effect=spy_walk):
            self.assertEqual(scan_structure(self.root, cfg), [])
        self.assertFalse(any(p.startswith((".ai-workspace", ".sulde", ".tmp")) for p in visited), visited)

    def test_scan_structure_prunes_multistack_excluded_dirs_by_default(self) -> None:
        multistack_dirs = (
            ".next", "oh_modules", "third_party", "vendor", "Pods",
            ".gradle", ".dart_tool", ".native", "target", "out",
            ".nuxt", "DerivedData",
        )
        bad_py = "def huge():\n" + "".join(f"    v{i} = {i}\n" for i in range(15))
        bad_ts = "export function huge() {\n" + "".join(f"  const v{i} = {i};\n" for i in range(15)) + "}\n"
        self._write("pkg/ok.py", "x = 1\n")
        for dirname in multistack_dirs:
            self._write(f"{dirname}/nested/bad.py", bad_py)
            self._write(f"{dirname}/nested/bad.ts", bad_ts)
            self._write(f"app/{dirname}/deep/bad.py", bad_py)

        visited: list[str] = []
        real_walk = os.walk

        def spy_walk(top, **kwargs):
            for dirpath, dirs, files in real_walk(top, **kwargs):
                visited.append(Path(dirpath).relative_to(self.root).as_posix())
                yield dirpath, dirs, files

        cfg = HygieneConfig(max_function_lines=5)
        for dirname in multistack_dirs:
            self.assertIn(dirname, cfg.exclude_dirs)
        with mock.patch("sulde.hygiene.os.walk", side_effect=spy_walk):
            self.assertEqual(scan_structure(self.root, cfg), [])
        excluded_set = set(multistack_dirs)
        self.assertFalse(any(set(Path(p).parts) & excluded_set for p in visited), visited)

    def test_legacy_baseline_without_recorded_kinds_warns_by_default_and_strict_blocks(self) -> None:
        self._write("pkg/f.py", "def bad():\n    try:\n        go()\n    except Exception:\n        pass\n")
        # Legacy baseline missing recorded_kinds -> only structure kinds are ratcheted
        self._write(".sulde-hygiene-baseline.json", json.dumps({"schema": "sulde-hygiene-baseline-v1", "entries": {}}))
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--ratchet"]), 0)
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--ratchet", "--strict-unbaselined"]), 1)
        # After update-baseline, silent_fallback is recorded and ratcheted
        self.assertEqual(cli_main(["update-baseline", "--root", str(self.root)]), 0)
        saved = load_baseline(self.root / ".sulde-hygiene-baseline.json")
        self.assertIn("silent_fallback", saved["recorded_kinds"])
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--ratchet"]), 0)


if __name__ == "__main__":
    unittest.main()
