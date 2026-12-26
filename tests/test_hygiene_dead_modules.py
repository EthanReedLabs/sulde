from __future__ import annotations

import io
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

from sulde.hygiene import HygieneConfig
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.dead_modules import scan_dead_modules


class DeadModulesScannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_distinguishes_reachable_test_only_and_unreferenced_islands(self) -> None:
        self._write("pyproject.toml", '[project.scripts]\nmycli = "app.cli:main"\n')
        self._write("hooks/hooks.json", '{"cmd": "python3 scripts/kb/hook_target.py"}\n')
        self._write("hooks/run.py", "from app.core import run_core\nrun_core()\n")
        self._write("app/__init__.py", "")
        self._write("app/cli.py", "from .worker import execute\n")
        self._write("app/worker.py", "SCRIPT = 'helper_by_name.py'\n")
        self._write("app/core.py", "def run_core():\n    return 1\n")
        self._write("scripts/kb/hook_target.py", "def handle():\n    return True\n")
        self._write("scripts/kb/helper_by_name.py", "def assist():\n    return True\n")
        # Island 1: referenced ONLY by tests
        self._write("app/legacy_tested.py", "def old_api():\n    return 0\n")
        self._write("tests/test_legacy.py", "from app.legacy_tested import old_api\n")
        # Island 2: completely unreferenced
        self._write("app/zombie.py", "def dead():\n    return None\n")
        # Allowlisted & ignored-dir modules should NOT be flagged
        self._write("app/plugin_slot.py", "def slot():\n    pass\n")
        self._write("docs/example_snippet.py", "print('doc example')\n")

        cfg = HygieneConfig(
            dead_module_entrypoints=("hooks",),
            dead_module_allowlist=("app/plugin_slot.py",),
            dead_module_ignored_dirs=("tests", "docs"),
        )
        report = scan_dead_modules(self.root, cfg)
        by_path = {isl.path: isl for isl in report.islands}

        self.assertEqual(set(by_path), {"app/legacy_tested.py", "app/zombie.py"})
        self.assertEqual(by_path["app/legacy_tested.py"].status, "test_only")
        self.assertEqual(by_path["app/legacy_tested.py"].referenced_by_tests, ("tests/test_legacy.py",))
        self.assertEqual(by_path["app/zombie.py"].status, "unreferenced")
        self.assertEqual(by_path["app/zombie.py"].referenced_by_tests, ())

    def test_clean_project_passes_cli_and_islands_fail_cli(self) -> None:
        self._write(".sulde-config.yaml", "hygiene:\n  dead_module_entrypoints:\n    - hooks\n")
        self._write("hooks/entry.py", "import core\n")
        self._write("core.py", "X = 1\n")
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--dead-modules"]), 0)

        # Inject unreferenced zombie module -> CLI returns 1 with JSON payload
        self._write("orphan.py", "Y = 2\n")
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.root), "--dead-modules", "--json"])
        self.assertEqual(rc, 1)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["ok"])
        islands = payload["checks"]["dead_modules"]["islands"]
        self.assertEqual(len(islands), 1)
        self.assertEqual(islands[0]["path"], "orphan.py")
        self.assertEqual(islands[0]["status"], "unreferenced")

    def test_launchagent_plist_and_dynamic_component_imports_are_reachable(self) -> None:
        self._write("templates/launchagents/com.demo.job.plist", "<string>scripts/job.py</string>\n")
        self._write("scripts/job.py", 'from importlib import import_module\nimport_module(".worker", __package__)\ncomponent("helper_mod")\n')
        self._write("scripts/worker.py", "X = 1\n")
        self._write("scripts/helper_mod.py", "Y = 2\n")
        self._write("scripts/truly_dead.py", "Z = 3\n")
        cfg = HygieneConfig(dead_module_entrypoints=("templates/launchagents",))
        report = scan_dead_modules(self.root, cfg)
        self.assertEqual([isl.path for isl in report.islands], ["scripts/truly_dead.py"])

    def test_scan_dead_modules_prunes_excluded_dirs_including_sulde_and_tmp(self) -> None:
        self._write("hooks/entry.py", "import core\n")
        self._write("core.py", "X = 1\n")
        self._write(".ai-workspace/diag/orphan.py", "A = 1\n")
        self._write(".sulde/public-export/r13.py", "B = 2\n")
        self._write(".tmp/cand/orphan.py", "C = 3\n")
        cfg = HygieneConfig(dead_module_entrypoints=("hooks",))
        report = scan_dead_modules(self.root, cfg)
        self.assertEqual(report.islands, ())
        self.assertEqual(report.total_production_modules, 2)

    def test_scan_dead_modules_prunes_multistack_excluded_dirs_by_default(self) -> None:
        multistack_dirs = (
            ".next", "oh_modules", "third_party", "vendor", "Pods",
            ".gradle", ".dart_tool", ".native", "target", "out",
            ".nuxt", "DerivedData",
        )
        self._write("hooks/entry.py", "import core\n")
        self._write("core.py", "X = 1\n")
        for dirname in multistack_dirs:
            self._write(f"{dirname}/nested/orphan.py", "A = 1\n")
            self._write(f"sub/{dirname}/deep/orphan.py", "B = 2\n")

        visited: list[str] = []
        real_walk = os.walk

        def spy_walk(top, **kwargs):
            for dirpath, dirs, files in real_walk(top, **kwargs):
                visited.append(Path(dirpath).relative_to(self.root).as_posix())
                yield dirpath, dirs, files

        cfg = HygieneConfig(dead_module_entrypoints=("hooks",))
        with mock.patch("sulde.hygiene.os.walk", side_effect=spy_walk):
            report = scan_dead_modules(self.root, cfg)
        self.assertEqual(report.islands, ())
        self.assertEqual(report.total_production_modules, 2)
        excluded_set = set(multistack_dirs)
        self.assertFalse(any(set(Path(p).parts) & excluded_set for p in visited), visited)


if __name__ == "__main__":
    unittest.main()
