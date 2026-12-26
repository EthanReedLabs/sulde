"""Recovery uses the target block, not a still-healthy installation source."""
from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_configure_global_cli import CONFIGURATOR, ROOT, load_configurator_module


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sulde recovery ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.runtime = self.root / "runtime"
        self.script = self.runtime / "scripts/kb/configure-global.py"
        self.script.parent.mkdir(parents=True)
        shutil.copyfile(CONFIGURATOR, self.script)
        self.targets = (self.root / "CLAUDE.md", self.root / "AGENTS.md")
        self.user = b"User rules before.\n"
        self.block = b"<!-- sulde:rules:begin -->\nOld guidance\n<!-- sulde:rules:end -->\n"
        self.original = self.user + b"\n" + self.block
        for target in self.targets:
            target.write_bytes(self.original)
            target.chmod(0o640)
        self.args = ["--claude-md", str(self.targets[0]), "--agents-md", str(self.targets[1]),
                     "--kb-home", str(self.root / "absent-kb")]
        self.env = {**os.environ, "SULDE_PLUGIN_ROOT": str(self.runtime)}

    def templates(self, content=b"Replacement guidance\n"):
        for name in ("claude-rules.md", "codex-agents-rules.md"):
            path = self.runtime / "templates/global" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        shutil.copyfile(ROOT / "scripts/kb/sulde_paths.py", self.script.with_name("sulde_paths.py"))
        if not (self.runtime / "sulde").exists():
            shutil.copytree(ROOT / "sulde", self.runtime / "sulde", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    def cli(self, *args):
        # Only the home-location boundary is replaced. Run the byte-identical
        # real script, including argument parsing and main, in a fresh process.
        # This keeps legacy user caches out of source discovery on any test host.
        source = (
            "import runpy, sys\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "home, script = sys.argv[1:3]\n"
            "sys.argv = sys.argv[2:]\n"
            "with patch.object(Path, 'home', return_value=Path(home)):\n"
            "    runpy.run_path(script, run_name='__main__')\n"
        )
        return subprocess.run([sys.executable, "-I", "-B", "-c", source,
                               str(self.root / "empty-home"), str(self.script), *self.args, *args],
                              env=self.env, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=10)

    def assert_removed(self):
        for target in self.targets:
            self.assertEqual(target.read_bytes(), self.user)
            backups = list(self.root.glob(target.name + ".*.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), self.original)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertFalse(list(self.root.glob(".*.tmp")))
        self.assertFalse((self.root / "absent-kb").exists())

    def test_normal_install_check_uninstall_control(self):
        self.templates()
        for target in self.targets:
            target.write_bytes(self.user)
        installed = self.cli("--install")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        checked = self.cli("--check")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        removed = self.cli("--uninstall")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        for target in self.targets:
            self.assertEqual(target.read_bytes(), self.user)
        self.assertFalse(list(self.root.glob(".*.tmp")))

    def test_uninstall_without_source_keeps_user_bytes_backup_and_mode(self):
        removed = self.cli("--uninstall")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assert_removed()

    def test_uninstall_ignores_invalid_template_encoding(self):
        self.templates(b"\xff\xfe invalid UTF-8")
        removed = self.cli("--uninstall")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assert_removed()

    def test_repeated_uninstall_is_read_only_after_recovery(self):
        removed = self.cli("--uninstall")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.iterdir() if p.is_file()}
        again = self.cli("--uninstall")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(again.stdout.count("no change"), 2)
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns)
                          for p in self.root.iterdir() if p.is_file()}, before)

    def test_missing_targets_need_no_source_and_create_nothing(self):
        for target in self.targets:
            target.unlink()
        result = self.cli("--uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(p.is_file() for p in self.root.iterdir()))
        self.assertFalse((self.root / "absent-kb").exists())

    def test_dry_run_without_source_preserves_targets(self):
        result = self.cli("--uninstall", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("dry-run: would write"), 2)
        for target in self.targets:
            self.assertEqual(target.read_bytes(), self.original)
        self.assertFalse(list(self.root.glob("*.bak")))

    def test_malformed_target_still_returns_failure_without_writes(self):
        self.templates()
        malformed = self.user + b"<!-- sulde:rules:begin -->\nincomplete\n"
        self.targets[0].write_bytes(malformed)
        result = self.cli("--uninstall")
        self.assertEqual(result.returncode, 1)
        self.assertIn("malformed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.targets[0].read_bytes(), malformed)
        self.assertEqual(self.targets[1].read_bytes(), self.original)
        self.assertFalse(list(self.root.glob("*.bak")))

    def test_install_and_check_still_need_templates(self):
        for action in ("--install", "--check"):
            with self.subTest(action=action):
                result = self.cli(action)
                self.assertEqual(result.returncode, 1)
                self.assertIn("could not locate canonical templates", result.stderr)
                for target in self.targets:
                    self.assertEqual(target.read_bytes(), self.original)
        self.assertFalse(list(self.root.glob("*.bak")))

    def test_force_keeps_existing_marker_repair_boundary(self):
        self.templates()
        for target in self.targets:
            target.write_bytes(self.original + self.block)
        repaired = self.cli("--uninstall", "--force")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        for target in self.targets:
            self.assertEqual(target.read_bytes(), self.user)
        reversed_markers = self.user + b"<!-- sulde:rules:end -->\n<!-- sulde:rules:begin -->\n"
        self.targets[0].write_bytes(reversed_markers)
        unsafe = self.cli("--uninstall", "--force")
        self.assertEqual(unsafe.returncode, 1)
        self.assertIn("cannot safely repair", unsafe.stderr)
        self.assertEqual(self.targets[0].read_bytes(), reversed_markers)

    def test_replace_failure_and_cancel_keep_original_and_release_temporary(self):
        self.templates()
        module = load_configurator_module()
        for error in (PermissionError("injected replace failure"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                output = io.StringIO()
                with mock.patch.dict(os.environ, self.env), mock.patch.object(module.os, "replace", side_effect=error), \
                     contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
                    if isinstance(error, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            module.main([*self.args, "--uninstall"])
                    else:
                        self.assertEqual(module.main([*self.args, "--uninstall"]), 1)
                        self.assertIn("filesystem error", output.getvalue())
                for target in self.targets:
                    self.assertEqual(target.read_bytes(), self.original)
                backups = list(self.root.glob("CLAUDE.md.*.bak"))
                self.assertTrue(backups)
                self.assertTrue(all(p.read_bytes() == self.original for p in backups))
                self.assertFalse(list(self.root.glob(".*.tmp")))


if __name__ == "__main__":
    unittest.main()
