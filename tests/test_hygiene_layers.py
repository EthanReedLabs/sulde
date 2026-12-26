from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from sulde.advisory.edit_hygiene import evaluate_edit_hygiene
from sulde.hygiene import HygieneConfig, HygieneConfigError, config_from_mapping
from sulde.hygiene._cache import ParsedFileCache
from sulde.hygiene._imports import build_import_graph
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.layers import _gmatch, inspect_layers_text, scan_layers, tarjan_scc


class HygieneLayersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hygiene-layers-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, text: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_precise_vs_over_approx_eliminates_os_path_false_edge(self) -> None:
        self._write("app/caller.py", "import os.path\n")
        self._write("app/path.py", "from app.caller import *\n")
        self._write("other/paths.py", "X = 1\n")
        rels = ["app/caller.py", "app/path.py", "other/paths.py"]
        fc = ParsedFileCache(self.root)
        over = build_import_graph(self.root, rels, fc, mode="over_approx")
        prec = build_import_graph(self.root, rels, fc, mode="precise")
        self.assertIn("app/path.py", over.edges["app/caller.py"])
        self.assertNotIn("app/path.py", prec.edges["app/caller.py"])
        self.assertEqual(tarjan_scc(prec.edges), [])

    def test_dynamic_wrappers_and_unresolved_calls_recorded(self) -> None:
        self._write("hooks/a.py", 'from sulde.loader import load_runtime_module\nload_runtime_module("scripts/kb/mod_a.py")\n_optional_script("mod_b")\n_load_sibling("sib")\nimport importlib\nimportlib.import_module(dynamic_name)\n')
        self._write("hooks/sib.py", "X = 1\n")
        self._write("scripts/kb/mod_a.py", "A = 1\n")
        self._write("scripts/kb/mod_b.py", "B = 2\n")
        rels = ["hooks/a.py", "hooks/sib.py", "scripts/kb/mod_a.py", "scripts/kb/mod_b.py"]
        graph = build_import_graph(self.root, rels, ParsedFileCache(self.root), mode="precise")
        self.assertEqual(set(graph.edges["hooks/a.py"]), {"hooks/sib.py", "scripts/kb/mod_a.py", "scripts/kb/mod_b.py"})
        self.assertEqual(len(graph.unresolved_dynamic_calls), 1)
        self.assertEqual(graph.unresolved_dynamic_calls[0].callee, "import_module")

    def test_type_checking_branch_does_not_create_false_cycle(self) -> None:
        self._write("pkg/__init__.py", "")
        self._write("pkg/a.py", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from pkg.b import B\nclass A: pass\n")
        self._write("pkg/b.py", "from pkg.a import A\nclass B(A): pass\n")
        rep = scan_layers(self.root, HygieneConfig())
        self.assertEqual([f for f in rep.findings if f.kind == "circular_dependency"], [])

    def test_iterative_tarjan_detects_real_cycle_and_handles_deep_graph(self) -> None:
        self._write("pkg/__init__.py", "")
        self._write("pkg/a.py", "from pkg import b\n")
        self._write("pkg/b.py", "from pkg import c\n")
        self._write("pkg/c.py", "from pkg import a\n")
        rep = scan_layers(self.root, HygieneConfig())
        cycles = [f for f in rep.findings if f.kind == "circular_dependency"]
        self.assertEqual(len(cycles), 1)
        expected = ("pkg/a.py", "pkg/b.py", "pkg/c.py")
        digest = hashlib.sha256("\n".join(expected).encode("utf-8")).hexdigest()[:8]
        self.assertEqual(cycles[0].key(), f"circular_dependency::pkg/a.py::{digest}")
        self.assertEqual(cycles[0].metric, 3)
        deep = {f"n{i}": (f"n{i+1}",) for i in range(1200)}
        deep["n1200"] = ("n1198",)
        self.assertEqual(tarjan_scc(deep), [("n1198", "n1199", "n1200")])

    def test_layer_violation_cli_and_realtime_advisory_and_non_py_aliases(self) -> None:
        self._write("core/base.py", "from ui import view\n")
        self._write("ui/view.py", "X = 1\n")
        self._write("src/domain/model.ts", "import { btn } from '@/ui/button';\n")
        self._write("src/ui/button.ts", "export const btn = 1;\n")
        self._write(
            ".sulde-config.yaml",
            "hygiene:\n  layers:\n    order:\n      - name: ui\n        globs: ['ui/**', 'src/ui/**']\n      - name: core\n        globs: ['core/**', 'src/domain/**']\n    path_aliases:\n      '@/': 'src/'\n",
        )
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.root), "--layers", "--json"])
        self.assertEqual(rc, 1)
        payload = json.loads(buf.getvalue())
        kinds = {(f["path"], f["symbol"]) for f in payload["checks"]["layers"]["findings"] if f["kind"] == "layer_violation"}
        self.assertIn(("core/base.py", "ui/view.py"), kinds)
        self.assertIn(("src/domain/model.ts", "src/ui/button.ts"), kinds)
        hint = evaluate_edit_hygiene(
            "PreToolUse",
            {"tool_name": "Write", "tool_input": {"file_path": str(self.root / "core/bad.py"), "content": "from ui import view\n"}},
            self.root, ["core/bad.py"], {},
        )
        self.assertIn("layer_violation", hint)
        self.assertIn("仅建议，不改变权限", hint)

    def test_deferred_import_cycle_hack_skips_tests_and_heavy_allowlist(self) -> None:
        self._write("app/a.py", "def run():\n    from app import b\n    from app import heavy_mod\n    return b, heavy_mod\n")
        self._write("app/b.py", "X = 1\n")
        self._write("app/heavy_mod.py", "Y = 2\n")
        self._write("tests/test_a.py", "def test_it():\n    from app import b\n    assert b.X == 1\n")
        cfg = config_from_mapping({"layers": {"heavy_lazy_modules": ["app/heavy_mod.py"]}})
        rep = scan_layers(self.root, cfg)
        defs = [f for f in rep.findings if f.kind == "deferred_import_cycle_hack"]
        self.assertEqual([(f.path, f.symbol) for f in defs], [("app/a.py", "run->app/b.py")])

    def test_go_import_blocks_py_wrapper_alias_dunder_import_ts_dot_and_class_deferred(self) -> None:
        self._write("go.mod", "module example.com/myrepo\n")
        self._write("cmd/main.go", 'package main\nimport (\n  "fmt"\n  "example.com/myrepo/pkg/util"\n  "github.com/pkg/errors"\n)\nfunc main() { _ = "https://not.an/import"; _ = "fake.org/pkg" }\n')
        self._write("pkg/util/u.go", "package util\n")
        self._write("hooks/aliased.py", 'from sulde.loader import load_runtime_module as _load_mod\n_load_mod("app/target.py")\n__import__("app.target")\n')
        self._write("app/target.py", "X = 1\n")
        self._write("web/sub/item.ts", "import a from '.';\nimport b from '..';\n")
        self._write("web/sub/index.ts", "export const a = 1;\n")
        self._write("web/index.ts", "export const b = 2;\n")
        self._write("app/cls.py", "class Svc:\n    def run(self):\n        from app import target\n        return target\n")

        rels = ["cmd/main.go", "pkg/util/u.go", "hooks/aliased.py", "app/target.py", "web/sub/item.ts", "web/sub/index.ts", "web/index.ts", "app/cls.py"]
        graph = build_import_graph(self.root, rels, ParsedFileCache(self.root), mode="precise")
        self.assertEqual(set(graph.edges["cmd/main.go"]), {"pkg/util/u.go"})
        self.assertEqual(set(graph.external_imports["cmd/main.go"]), {"github.com/pkg/errors"})
        self.assertIn("app/target.py", graph.edges["hooks/aliased.py"])
        self.assertNotIn("app", graph.external_imports["hooks/aliased.py"])
        self.assertEqual(set(graph.edges["web/sub/item.ts"]), {"web/sub/index.ts", "web/index.ts"})
        self.assertEqual(graph.external_imports["web/sub/item.ts"], ())

        rep = scan_layers(self.root, HygieneConfig())
        defs = [(f.path, f.symbol) for f in rep.findings if f.kind == "deferred_import_cycle_hack"]
        self.assertIn(("app/cls.py", "Svc.run->app/target.py"), defs)

        # inspect_layers_text skips test files; _gmatch guards empty pattern; non-string config rejected
        lcfg = config_from_mapping({"layers": {"order": [{"name": "ui", "globs": ["ui/**"]}, {"name": "core", "globs": ["core/**"]}]}})
        self._write("ui/v.py", "V = 1\n")
        self.assertEqual(inspect_layers_text(self.root, "tests/test_core.py", "from ui import v\n", lcfg), [])
        self.assertFalse(_gmatch("core/a.py", ""))
        self.assertFalse(_gmatch("core/a.py", "/"))
        with self.assertRaises(HygieneConfigError):
            config_from_mapping({"layers": {"path_aliases": {"@/": 123}}})
        with self.assertRaises(HygieneConfigError):
            config_from_mapping({"layers": {"dynamic_import_wrappers": {"fn": ["bad"]}}})

    def test_bottom_up_direction_forbidden_edges_go_root_and_dart_implicit_relative(self) -> None:
        # 1. direction="bottom_up" and forbidden_edges with custom reason
        self._write("ui/view.py", "from core import base\n")
        self._write("core/base.py", "X = 1\n")
        self._write("infra/db.py", "from ui import view\n")
        cfg = config_from_mapping({
            "layers": {
                "direction": "bottom_up",
                "order": [{"name": "ui", "globs": ["ui/**"]}, {"name": "core", "globs": ["core/**"]}],
                "forbidden_edges": [{"from": ["infra/**"], "to": ["ui/**"], "reason": "no infra->ui"}],
            }
        })
        rep = scan_layers(self.root, cfg)
        lv = [(f.path, f.symbol, f.message) for f in rep.findings if f.kind == "layer_violation"]
        self.assertTrue(any(p == "ui/view.py" and s == "core/base.py" for p, s, _ in lv))
        self.assertTrue(any(p == "infra/db.py" and s == "ui/view.py" and "no infra->ui" in m for p, s, m in lv))
        self.assertEqual(inspect_layers_text(self.root, "core/base.py", "from ui import view\n", cfg), [])

        # 2. Go root-module self-import (`spec == idx.go_module`) and Dart implicit relative import (`:` not in spec)
        self._write("go.mod", "module example.com/myrepo\n")
        self._write("root_pkg.go", "package myrepo\n")
        self._write("cmd/main.go", 'package main\nimport "example.com/myrepo"\nfunc main() {}\n')
        self._write("pubspec.yaml", "name: my_app\n")
        self._write("lib/helper.dart", "int h() => 1;\n")
        self._write("lib/sub/part.dart", "part of '../main.dart';\n")
        self._write("lib/main.dart", "import 'dart:async';\nimport 'helper.dart';\npart 'sub/part.dart';\n")

        rels = ["root_pkg.go", "cmd/main.go", "lib/helper.dart", "lib/sub/part.dart", "lib/main.dart"]
        graph = build_import_graph(self.root, rels, ParsedFileCache(self.root), mode="precise")
        self.assertEqual(graph.edges["cmd/main.go"], ("root_pkg.go",))
        self.assertEqual(graph.external_imports["cmd/main.go"], ())
        self.assertEqual(set(graph.edges["lib/main.dart"]), {"lib/helper.dart", "lib/sub/part.dart"})
        self.assertEqual(graph.external_imports["lib/main.dart"], ())


if __name__ == "__main__":
    unittest.main()
