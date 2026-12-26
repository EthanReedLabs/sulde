"""Compact table-driven tests for B-13 Prune-on-Fix ratchet and <50ms cross-language anti-slop scanner."""

from __future__ import annotations

import io, json, os, subprocess, tempfile, time, unittest
from pathlib import Path
from unittest import mock

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError
from sulde.hygiene.anti_slop import ANTI_SLOP_KINDS, inspect_anti_slop_text, scan_anti_slop
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.init_project import init_hygiene_config
from sulde.hygiene.structure import StaleBaselineEntry, build_baseline, evaluate_ratchet, load_baseline, prune_baseline, save_baseline


def _f(kind: str, path: str, sym: str, metric: int, sev: str = "error") -> Finding:
    return Finding("structure", kind, path, sym, metric, 5, f"{path} {sym}", sev, 1)


class BidirectionalRatchetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="b13-ratchet-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _w(self, rel: str, text: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
        return p

    def _cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = cli_main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_evaluate_ratchet_stale_generator_scoping_and_monotonic_prune(self) -> None:
        base = build_baseline([_f("function_too_long", "a.py", "fn1", 10), _f("function_too_long", "b.py", "fn2", 12), _f("silent_fallback", "a.py", "fn3", 2)], recorded_kinds=["function_too_long", "silent_fallback"])
        # One-shot generator: fn1 removed, fn2 reduced 12->8, fn3 unchanged
        gen = (x for x in [_f("function_too_long", "b.py", "fn2", 8), _f("silent_fallback", "a.py", "fn3", 2)])
        res_warn = evaluate_ratchet(gen, base)
        self.assertTrue(res_warn.passed)
        self.assertEqual([(e.symbol, e.reason, e.current_metric) for e in res_warn.stale_entries], [("fn1", "removed", 0), ("fn2", "reduced", 8)])
        self.assertEqual([f.severity for f in res_warn.stale_findings], ["warning", "warning"])
        self.assertEqual((res_warn.to_dict()["stale_count"], res_warn.to_dict()["stale_removed_count"], res_warn.to_dict()["stale_reduced_count"]), (2, 1, 1))

        res_fail = evaluate_ratchet([_f("function_too_long", "b.py", "fn2", 8)], base, fail_on_stale=True, scoped_kinds=["function_too_long"], scoped_paths=["b.py"])
        self.assertFalse(res_fail.passed)
        self.assertEqual([(e.symbol, e.reason) for e in res_fail.stale_entries], [("fn2", "reduced")])
        self.assertEqual(res_fail.stale_findings[0].severity, "error")

        # Empty scoped_paths set() must yield 0 stale entries (never coerced to None)
        self.assertEqual(evaluate_ratchet([], base, scoped_paths=set()).stale_entries, ())

        # Monotonic down-only prune refuses metric increase and unknown keys
        bad_inc = StaleBaselineEntry("function_too_long::b.py::fn2", "function_too_long", "b.py", "fn2", 12, 20, "reduced")
        pruned, cnt = prune_baseline(base, [*res_warn.stale_entries, bad_inc])
        self.assertEqual(cnt, 2)
        self.assertNotIn("function_too_long::a.py::fn1", pruned["entries"])
        self.assertEqual(pruned["entries"]["function_too_long::b.py::fn2"]["metric"], 8)
        self.assertIn("function_too_long::a.py::fn1", base["entries"])  # original unmutated

    def test_save_baseline_atomic_lf_and_symlink_rejection(self) -> None:
        bp = self.root / ".sulde-hygiene-baseline.json"
        save_baseline(bp, build_baseline([_f("function_too_long", "a.py", "fn1", 9)]))
        raw = bp.read_bytes()
        self.assertNotIn(b"\r\n", raw)
        self.assertTrue(raw.endswith(b"\n"))
        with mock.patch("sulde.hygiene.structure.is_reparse_or_symlink", return_value=True):
            with self.assertRaises(HygieneConfigError):
                save_baseline(bp, build_baseline([]))

    def test_cli_ratchet_warn_fail_prune_disabled_guard_and_flag_validation(self) -> None:
        self._w(".sulde-config.yaml", "hygiene:\n  max_function_lines: 4\n")
        long_fn = "def big():\n" + "".join(f"    v{i} = {i}\n" for i in range(6)) + "    return v5\n"
        self._w("pkg/a.py", long_fn)
        self._w("pkg/b.py", "def fb():\n    try:\n        go()\n    except Exception:\n        pass\n")
        self.assertEqual(self._cli("update-baseline", "--root", str(self.root))[0], 0)
        bp = self.root / ".sulde-hygiene-baseline.json"
        self.assertIn("anti_slop_trash_module", load_baseline(bp)["recorded_kinds"])

        # Early flag validation exits 2
        self.assertEqual(self._cli("check", "--root", str(self.root), "--prune-stale")[0], 2)
        self.assertEqual(self._cli("check", "--root", str(self.root), "--deps", "--ratchet", "--prune-stale")[0], 2)

        # Shrink big() 8->6 lines -> WARN exit 0; --fail-on-stale -> ERROR exit 1
        self._w("pkg/a.py", "def big():\n" + "".join(f"    v{i} = {i}\n" for i in range(4)) + "    return v3\n")
        rc_w, out_w, _ = self._cli("check", "--root", str(self.root), "--ratchet")
        self.assertEqual(rc_w, 0, out_w)
        self.assertIn("WARN  [ratchet:stale_ratchet]", out_w)
        self.assertIn("--prune-stale", out_w)
        rc_f, out_f, _ = self._cli("check", "--root", str(self.root), "--ratchet", "--fail-on-stale")
        self.assertEqual(rc_f, 1, out_f)
        self.assertIn("ERROR [ratchet:stale_ratchet]", out_f)

        # Config fail_on_stale + disabled fallback guard: disabling fallback_check MUST NOT prune fb()!
        self._w(".sulde-config.yaml", "hygiene:\n  max_function_lines: 4\n  fail_on_stale: true\n  enable_fallback_check: false\n  enable_anti_slop: false\n")
        self.assertEqual(self._cli("check", "--root", str(self.root), "--ratchet")[0], 1)
        rc_p, out_p, _ = self._cli("check", "--root", str(self.root), "--ratchet", "--prune-stale", "--json")
        self.assertEqual(rc_p, 0, out_p)
        data_p = json.loads(out_p)
        self.assertTrue(data_p["ok"] and data_p["checks"]["ratchet"]["passed"])
        self.assertEqual(data_p["checks"]["ratchet"]["pruned_count"], 1)
        entries = load_baseline(bp)["entries"]
        self.assertEqual(entries["function_too_long::pkg/a.py::big"]["metric"], 6)
        self.assertIn("silent_fallback::pkg/b.py::fb", entries)
        self.assertIn("anti_slop_swallowed_or_escape::pkg/b.py::fb", entries)

        # Second --prune-stale is a no-op write skip (mtime unchanged, pruned_count == 0)
        mtime_before = bp.stat().st_mtime_ns
        rc_n, out_n, _ = self._cli("check", "--root", str(self.root), "--ratchet", "--prune-stale", "--json")
        self.assertEqual(rc_n, 0, out_n)
        self.assertEqual(json.loads(out_n)["checks"]["ratchet"]["pruned_count"], 0)
        self.assertEqual(bp.stat().st_mtime_ns, mtime_before)

    def test_staged_ratchet_scoped_prune_and_init_baseline(self) -> None:
        self._w(".sulde-config.yaml", "hygiene:\n  max_function_lines: 4\n")
        long_fn = "def big():\n" + "".join(f"    v{i} = {i}\n" for i in range(6)) + "    return v5\n"
        self._w("pkg/a.py", long_fn)
        self._w("pkg/b.py", long_fn)
        for cmd in (("init", "-q"), ("config", "user.name", "Tester"), ("config", "user.email", "t@example.com"), ("add", "."), ("commit", "-q", "-m", "base")):
            self.assertEqual(subprocess.run(["git", *cmd], cwd=self.root, capture_output=True).returncode, 0)
        self.assertEqual(self._cli("update-baseline", "--root", str(self.root))[0], 0)
        bp = self.root / ".sulde-hygiene-baseline.json"

        # 0 staged files -> --staged --ratchet --prune-stale prunes 0 (never wipes baseline)
        rc0, out0, _ = self._cli("check", "--root", str(self.root), "--staged", "--ratchet", "--prune-stale", "--json")
        self.assertEqual(rc0, 0, out0)
        self.assertEqual(json.loads(out0)["checks"]["ratchet"]["pruned_count"], 0)
        self.assertEqual(len(load_baseline(bp)["entries"]), 2)

        # Fix ONLY pkg/a.py and stage it -> prunes pkg/a.py while preserving pkg/b.py
        self._w("pkg/a.py", "def big():\n    return 1\n")
        self.assertEqual(subprocess.run(["git", "add", "pkg/a.py"], cwd=self.root, capture_output=True).returncode, 0)
        rc1, out1, _ = self._cli("check", "--root", str(self.root), "--staged", "--ratchet", "--prune-stale", "--json")
        self.assertEqual(rc1, 0, out1)
        self.assertEqual(json.loads(out1)["checks"]["ratchet"]["pruned_count"], 1)
        self.assertEqual(list(load_baseline(bp)["entries"]), ["function_too_long::pkg/b.py::big"])

        # init_hygiene_config records ANTI_SLOP_KINDS in initial baseline
        init_dir = self.root / "fresh"
        init_dir.mkdir()
        (init_dir / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        init_hygiene_config(init_dir, apply=True, update_baseline=True)
        init_rk = set(load_baseline(init_dir / ".sulde-hygiene-baseline.json")["recorded_kinds"])
        self.assertTrue(set(ANTI_SLOP_KINDS).issubset(init_rk))

    def test_staged_ratchet_preserves_full_tree_layer_kinds(self) -> None:
        for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "t@e"], ["git", "config", "user.name", "t"]):
            subprocess.run(cmd, cwd=self.root, check=True)
        self._w("pkg/a.py", "import pkg.b\ndef f():\n    import pkg.b\n    return 1\n")
        self._w("pkg/b.py", "import pkg.a\nY = 1\n")
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.root, check=True)
        self.assertEqual(self._cli("update-baseline", "--root", str(self.root))[0], 0)
        bp = self.root / ".sulde-hygiene-baseline.json"
        before = load_baseline(bp)["entries"]
        self.assertTrue(any(k.startswith("circular_dependency::") for k in before))
        self.assertTrue(any(k.startswith("deferred_import_cycle_hack::") for k in before))
        self._w("pkg/a.py", "import pkg.b\nX = 2\ndef f():\n    import pkg.b\n    return 1\n")
        subprocess.run(["git", "add", "pkg/a.py"], cwd=self.root, check=True)
        rc0, out0, _ = self._cli("check", "--root", str(self.root), "--staged", "--ratchet", "--fail-on-stale", "--json")
        self.assertEqual((rc0, json.loads(out0)["checks"]["ratchet"]["stale_count"]), (0, 0), out0)
        rc1, out1, _ = self._cli("check", "--root", str(self.root), "--staged", "--ratchet", "--prune-stale", "--json")
        self.assertEqual((rc1, json.loads(out1)["checks"]["ratchet"]["pruned_count"]), (0, 0), out1)
        self.assertEqual(load_baseline(bp)["entries"], before)


class AntiSlopScannerTests(unittest.TestCase):
    def test_cross_language_anti_slop_matrix(self) -> None:
        cfg = HygieneConfig()
        cases: list[tuple[str, str, list[str]]] = [
            # (a) trash module: hits prod, skips tests/ and __tests__/ and allow-slop
            ("pkg/utils.py", "X = 1\n", ["anti_slop_trash_module"]),
            ("src/helpers.ts", "export const x = 1;\n", ["anti_slop_trash_module"]),
            ("internal/common.go", "package internal\n", ["anti_slop_trash_module"]),
            ("tests/helpers.py", "X = 1\n", []),
            ("__tests__/helpers.ts", "export const x = 1;\n", []),
            ("pkg/misc.py", "# sulde:allow-slop(reason=legacy)\nX = 1\n", []),
            # (b) Python swallowed / cast(Any, ...) vs cleanup / commented / exempted
            ("pkg/sw.py", "def f():\n    try:\n        go()\n    except Exception:\n        pass\n", ["anti_slop_swallowed_or_escape"]),
            ("pkg/cast.py", "from typing import Any, cast\nx = cast(Any, y)\n", ["anti_slop_swallowed_or_escape"]),
            ("pkg/ok_comment.py", "def f():\n    try:\n        go()\n    except Exception:  # intentional\n        pass\n", []),
            ("pkg/ok_cleanup.py", "def f(fp):\n    try:\n        fp.close()\n    except Exception:\n        pass\n", []),
            ("pkg/ok_exempt.py", "from typing import Any, cast\nx = cast(Any, y)  # sulde:allow-slop(reason=ffi)\n", []),
            # (b) TS/JS escape, multi-line empty catch, nested template ${...} vs static template
            ("src/e.ts", "const a = x as any;\nconst b = y as unknown as Foo;\ntry { go(); } catch (e) {\n  ;\n}\n", ["anti_slop_swallowed_or_escape"]),
            ("src/tmpl.ts", "const s = `static x as any`;\nconst t = `ok ${v as any}`;\n", ["anti_slop_swallowed_or_escape"]),
            ("src/tmpl_ok.ts", "const s = `static x as any and catch (e) {}`;\ntry { go(); } catch (e) { /* ok */ }\n", []),
            # (b) Go raw backtick ending with backslash + _ = err + multi-line empty if err != nil
            ("pkg/g.go", 'package p\nfunc f() {\n\tp := `C' ':\\work\\`\n\t_ = p\n\t_ = err\n\tif err != nil {\n\n\t}\n}\n', ["anti_slop_swallowed_or_escape"]),
            ("pkg/g_ok.go", 'package p\nfunc f() {\n\ts := `_ = err`\n\t_ = s\n\tif err != nil {\n\t\t// logged elsewhere\n\t}\n}\n', []),
            # (c) Python loop I/O + O(N^2) vs trivial loop & per-item read_text
            ("pkg/loop.py", "import copy, subprocess\ndef f(xs, cfg, acc):\n    for x in xs:\n        subprocess.run(['echo', x])\n        copy.deepcopy(x)\n        cfg.read_text()\n        acc.sort()\n        acc = acc + [x]\n", ["anti_slop_loop_io_or_quad"]),
            ("pkg/loop_star.py", "def f(xs, acc):\n    for x in xs:\n        acc = [*acc, x]\n", ["anti_slop_loop_io_or_quad"]),
            ("pkg/loop_ok.py", "def f(root, files):\n    for i in range(4):\n        subprocess.run(['echo', str(i)])\n    for rel in files:\n        p = root / rel\n        p.read_text()\n", []),
            # (c) TS & Go loop I/O / reduce spread
            ("src/loop.ts", "for (const p of xs) {\n  readFileSync(p);\n}\nconst r = xs.reduce((a, x) => [...a, x], []);\n", ["anti_slop_loop_io_or_quad"]),
            ("pkg/loop.go", "package p\nfunc f(xs []string) {\n\tfor _, x := range xs {\n\t\tos.ReadFile(x)\n\t\tsort.Slice(xs, func(i, j int) bool { return i < j })\n\t}\n}\n", ["anti_slop_loop_io_or_quad"]),
            # (d) Python async blocking vs nested sync def
            ("pkg/a.py", "import time\nasync def f(p):\n    time.sleep(1)\n    open('x')\n    p.read_text()\n", ["anti_slop_async_blocking"]),
            ("pkg/a_ok.py", "import time\nasync def f():\n    def inner():\n        time.sleep(1)\n    return inner\n", []),
            # (d) TS async blocking across all 4 syntactic forms + exemption
            ("src/a.ts", "async function f(p: string) { return readFileSync(p); }\nconst g = async (p: string) => { execSync(p); };\nclass C { public async load(p: string) { return statSync(p); } }\nconst h = async (p: string) => readFileSync(p);\n", ["anti_slop_async_blocking"]),
            ("src/a_ok.ts", "async function f(p: string) { return readFileSync(p); } // sulde:allow-slop(reason=cli)\n", []),
        ]
        for rel, code, expected_kinds in cases:
            with self.subTest(rel=rel):
                got = inspect_anti_slop_text(rel, code, cfg)
                self.assertEqual([f.kind for f in got], expected_kinds, f"{rel}: {got}")
        # Verify exact metric counts for multi-hit TS async (4 forms) & Go raw-backtick swallow (2 hits)
        self.assertEqual(inspect_anti_slop_text("src/a.ts", cases[-2][1], cfg)[0].metric, 4)
        self.assertEqual(inspect_anti_slop_text("pkg/g.go", cases[14][1], cfg)[0].metric, 2)

    def test_allowlist_disable_and_sub_50ms_latency_budget(self) -> None:
        with tempfile.TemporaryDirectory(prefix="b13-slop-") as tmp:
            root = Path(tmp).resolve()
            (root / "pkg").mkdir()
            (root / "pkg" / "utils.py").write_text("X = 1\n", encoding="utf-8")
            self.assertEqual(scan_anti_slop(root, HygieneConfig(anti_slop_allowlist=("pkg/utils.py",))), [])
            self.assertEqual(scan_anti_slop(root, HygieneConfig(enable_anti_slop=False)), [])
            big_py = "import time\n" + "".join(f"def fn_{i}(x):\n    return x + {i}\n" for i in range(180)) + "async def bad():\n    time.sleep(1)\n"
            t0 = time.perf_counter()
            hits = inspect_anti_slop_text("pkg/big.py", big_py, HygieneConfig())
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual([f.kind for f in hits], ["anti_slop_async_blocking"])
            self.assertLess(elapsed_ms, 50.0, f"single 540-LOC file took {elapsed_ms:.2f}ms")


if __name__ == "__main__":
    unittest.main()
