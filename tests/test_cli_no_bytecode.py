"""Verify sulde.cli/*, sulde.advisory.cli, sulde.hygiene.cli, and sulde.loader never write .pyc into sealed runtime."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER_CONTRACT = load_module(ROOT / "scripts" / "kb" / "launcher_contract.py", name="sulde_nopyc_launcher_contract")


def _find_bytecode(root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.name == "__pycache__" or path.suffix.casefold() == ".pyc":
            found.append(path.relative_to(root).as_posix())
    return found


class CliAndLoaderNoBytecodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-cli-nopyc-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.wheel_site = self.base / "wheel_site"
        self.runtime = self.base / "sealed_runtime"
        self.home = self.base / "home"
        self.sulde_home = self.home / ".sulde"
        self.kb_home = self.sulde_home / "data" / "kb"
        self.cwd = self.base / "workspace"
        for d in (self.wheel_site, self.runtime, self.kb_home, self.cwd):
            d.mkdir(parents=True, exist_ok=True)
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".git")
        shutil.copytree(ROOT / "sulde", self.wheel_site / "sulde", ignore=ignore)
        for rel in ("scripts", "hooks", "tools", "sulde"):
            src = ROOT / rel
            if src.is_dir():
                shutil.copytree(src, self.runtime / rel, ignore=ignore)
        self.assertEqual(_find_bytecode(self.runtime), [])
        self.before_digest = LAUNCHER_CONTRACT.runtime_tree_digest(self.runtime)

    def _subprocess_env(self, *, bytecode_mode: str) -> dict[str, str]:
        env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_RUNTIME_ROOT": str(self.runtime),
            "SULDE_LAUNCHER_HOME": "",
            "SULDE_CLAUDE_PROJECTS_HOME": str(self.home / ".claude" / "projects"),
            "CODEX_HOME": str(self.home / ".codex"),
            "PYTHONPATH": str(self.wheel_site),
        }
        if bytecode_mode == "deleted":
            env.pop("PYTHONDONTWRITEBYTECODE", None)
        elif bytecode_mode == "empty":
            env["PYTHONDONTWRITEBYTECODE"] = ""
        else:
            raise ValueError(bytecode_mode)
        return env

    def _run_without_dash_b(self, args: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        # Intentionally invoke Python WITHOUT -B to reproduce real console_scripts execution.
        return subprocess.run(
            [sys.executable, *args],
            cwd=self.cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )

    def _assert_sealed_runtime_untouched(self, label: str) -> None:
        self.assertEqual(_find_bytecode(self.runtime), [], f"bytecode leaked into sealed runtime ({label})")
        after_digest = LAUNCHER_CONTRACT.runtime_tree_digest(self.runtime)
        self.assertEqual(after_digest, self.before_digest, f"runtime_tree_sha256 drifted ({label})")

    def test_wheel_cli_status_advisory_hygiene_and_loader_produce_zero_pyc_without_dash_b(self) -> None:
        sample_proj = self.base / "sample_proj"
        sample_proj.mkdir()
        (sample_proj / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

        for mode in ("deleted", "empty"):
            env = self._subprocess_env(bytecode_mode=mode)

            with self.subTest(mode=mode, entry="sulde.cli.status.main"):
                code = (
                    "import os, sys, sulde.cli.status as mod\n"
                    "assert sys.dont_write_bytecode is True\n"
                    "assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
                    f"rc = mod.main(['--home', {str(self.kb_home)!r}, '--json', '--read-only'])\n"
                    "raise SystemExit(rc)\n"
                )
                proc = self._run_without_dash_b(["-c", code], env=env)
                self.assertIn(proc.returncode, (0, 1), proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn("ok", json.loads(proc.stdout))
                self._assert_sealed_runtime_untouched(f"status.main:{mode}")

            with self.subTest(mode=mode, entry="python -m sulde.cli.status"):
                proc = self._run_without_dash_b(
                    ["-m", "sulde.cli.status", "--home", str(self.kb_home), "--json", "--read-only"],
                    env=env,
                )
                self.assertIn(proc.returncode, (0, 1), proc.stderr)
                self.assertIn("ok", json.loads(proc.stdout))
                self._assert_sealed_runtime_untouched(f"status -m:{mode}")

            with self.subTest(mode=mode, entry="sulde.advisory.cli"):
                proc = self._run_without_dash_b(
                    ["-m", "sulde.advisory.cli", "doctor", "--home", str(self.kb_home), "--workspace", str(self.cwd)],
                    env=env,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["schema"], "sulde-advisory-doctor-v1")
                self._assert_sealed_runtime_untouched(f"advisory.cli:{mode}")

            with self.subTest(mode=mode, entry="sulde.hygiene.cli"):
                proc = self._run_without_dash_b(
                    ["-m", "sulde.hygiene.cli", "check", "--root", str(sample_proj), "--structure", "--json"],
                    env=env,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(json.loads(proc.stdout)["ok"])
                self._assert_sealed_runtime_untouched(f"hygiene.cli:{mode}")

            with self.subTest(mode=mode, entry="sulde.loader.load_runtime_module_after_reset"):
                code = (
                    "import os, sys, sulde.loader as L\n"
                    "assert sys.dont_write_bytecode is True\n"
                    "assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
                    "# Even if caller mutates flags after import, load_runtime_module re-enforces them.\n"
                    "sys.dont_write_bytecode = False\n"
                    "os.environ['PYTHONDONTWRITEBYTECODE'] = ''\n"
                    "mod = L.load_runtime_module('scripts/kb/sulde-status.py')\n"
                    "assert hasattr(mod, 'main')\n"
                    "assert sys.dont_write_bytecode is True\n"
                    "assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
                    "print('LOADER_OK')\n"
                )
                proc = self._run_without_dash_b(["-c", code], env=env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout.strip(), "LOADER_OK")
                self._assert_sealed_runtime_untouched(f"loader:{mode}")

            with self.subTest(mode=mode, entry="sulde.cli.__init__"):
                code = (
                    "import os, sys, sulde.cli\n"
                    "assert sys.dont_write_bytecode is True\n"
                    "assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
                    "print('CLI_INIT_OK')\n"
                )
                proc = self._run_without_dash_b(["-c", code], env=env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout.strip(), "CLI_INIT_OK")
                self._assert_sealed_runtime_untouched(f"cli_init:{mode}")


if __name__ == "__main__":
    unittest.main()
