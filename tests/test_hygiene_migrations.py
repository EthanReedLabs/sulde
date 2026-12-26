"""Unit tests for sulde.hygiene.migrations (P-03 dual-track ratchet/ban & brief summary)."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from sulde.hygiene import HygieneConfig
from sulde.hygiene.migrations import scan_migrations, summarize_baseline_migrations
from sulde.hygiene.structure import build_baseline, evaluate_ratchet, save_baseline

ROOT = Path(__file__).resolve().parents[1]


def _load_session_brief():
    spec = importlib.util.spec_from_file_location("sulde_session_brief_mig_test", ROOT / "hooks" / "lib" / "session_brief.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class MigrationsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, content: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_ratchet_vs_ban_modes_and_comment_stripping(self) -> None:
        cfg = HygieneConfig(
            migrations=(
                {
                    "id": "legacy-router",
                    "pattern": r"\blegacy_route\(",
                    "replacement": "sulde.storage.routing.resolve",
                    "include_globs": ["**/*.py"],
                    "exclude_paths": ["legacy_router.py"],
                    "mode": "ratchet",
                },
                {
                    "id": "banned-eval",
                    "pattern": r"\bunsafe_legacy_eval\(",
                    "replacement": "safe_parse",
                    "include_globs": ["**/*.py"],
                    "mode": "ban",
                },
            )
        )
        # Comment-only mention must NOT trigger
        self._write("pkg/clean.py", "# previously used legacy_route() and unsafe_legacy_eval()\nx = 1\n")
        self._write("legacy_router.py", "def legacy_route():\n    return 1\n")
        self._write("app.py", "legacy_route('a')\n")
        findings = scan_migrations(self.root, cfg)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].kind, "migration_legacy_ref")
        self.assertEqual(findings[0].path, "app.py")
        self.assertIn("sulde.storage.routing.resolve", findings[0].message)

        # Baseline grandfathers existing ratchet ref
        baseline = build_baseline(findings, recorded_kinds=("migration_legacy_ref",))
        self.assertTrue(evaluate_ratchet(findings, baseline).passed)

        # Increasing legacy count fails ratchet
        self._write("app.py", "legacy_route('a')\nlegacy_route('b')\n")
        res_reg = evaluate_ratchet(scan_migrations(self.root, cfg), baseline)
        self.assertFalse(res_reg.passed)
        self.assertEqual(len(res_reg.regressed_violations), 1)

        # mode='ban' ALWAYS bypasses ratchet even if baseline exists
        self._write("app.py", "legacy_route('a')\nunsafe_legacy_eval('x')\n")
        all_f = scan_migrations(self.root, cfg)
        res_ban = evaluate_ratchet(all_f, baseline)
        self.assertFalse(res_ban.passed)
        self.assertTrue(any(f.kind == "migration_banned_ref" and f.symbol == "banned-eval" for f in res_ban.new_violations))

    def test_baseline_summary_and_session_brief_display(self) -> None:
        cfg = HygieneConfig(
            migrations=(
                {"id": "legacy-router", "pattern": r"\blegacy_route\(", "include_globs": ["**/*.py"], "mode": "ratchet"},
            )
        )
        self._write("a.py", "legacy_route(1)\nlegacy_route(2)\n")
        self._write("sub/b.py", "legacy_route(3)\n")
        baseline_path = self.root / ".sulde-hygiene-baseline.json"
        save_baseline(baseline_path, build_baseline(scan_migrations(self.root, cfg)))
        self.assertEqual(summarize_baseline_migrations(baseline_path), {"legacy-router": 3})

        brief_mod = _load_session_brief()
        iso_env = {
            "HOME": str(self.root),
            "USERPROFILE": str(self.root),
            "SULDE_HOME": str(self.root / ".sulde"),
            "SULDE_KB_HOME": str(self.root / ".isolated-kb"),
            "SULDE_CLAUDE_PROJECTS_HOME": str(self.root / ".isolated-claude-projects"),
        }
        with mock.patch.dict(os.environ, iso_env, clear=False):
            brief_mod.build(self.root)  # warm module imports
            t0 = time.perf_counter()
            out = brief_mod.build(self.root)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertIn("基线迁移余量: legacy-router=3", out)
        self.assertLess(elapsed_ms, 50.0)

    def test_double_star_glob_matches_direct_and_nested_and_rejects_bool_metric(self) -> None:
        cfg = HygieneConfig(migrations=({"id": "mig-dir", "pattern": r"\bold_fn\(", "include_globs": ["dir/**/*.py"], "mode": "ratchet"},))
        self._write("dir/top.py", "old_fn(1)\n")
        self._write("dir/a/b/deep.py", "old_fn(2)\n")
        self._write("other/top.py", "old_fn(3)\n")
        self.assertEqual({f.path for f in scan_migrations(self.root, cfg)}, {"dir/top.py", "dir/a/b/deep.py"})

        bad_baseline = self.root / ".sulde-hygiene-baseline.json"
        bad_baseline.write_text(
            '{"schema":"sulde-hygiene-baseline-v1","entries":{'
            '"k1":{"kind":"migration_legacy_ref","symbol":"bool-mig","metric":true},'
            '"k2":{"kind":"migration_legacy_ref","symbol":"int-mig","metric":2}}}',
            encoding="utf-8",
        )
        self.assertEqual(summarize_baseline_migrations(bad_baseline), {"int-mig": 2})
        brief_mod = _load_session_brief()
        self.assertEqual(brief_mod._baseline_migrations(self.root), {"int-mig": 2})

    def test_symlinked_baseline_is_ignored(self) -> None:
        bad_baseline = self.root / ".sulde-hygiene-baseline.json"
        real_b = self.root / "real-baseline.json"
        real_b.write_text('{"schema":"sulde-hygiene-baseline-v1","entries":{"k2":{"kind":"migration_legacy_ref","symbol":"int-mig","metric":2}}}', encoding="utf-8")
        try:
            os.symlink(real_b, bad_baseline)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")  # sulde:allow-test-change(reason=Windows unprivileged symlink skipTest replaces silent return)
        self.assertEqual(summarize_baseline_migrations(bad_baseline), {})
        self.assertEqual(_load_session_brief()._baseline_migrations(self.root), {})


if __name__ == "__main__":
    unittest.main()
