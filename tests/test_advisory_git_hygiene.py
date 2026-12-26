"""Unit tests for Phase 4C git pre-commit advisory hygiene runner."""
from __future__ import annotations

from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "hooks" / "git-precommit" / "advisory_runner.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("sulde_advisory_runner_test", RUNNER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class AdvisoryGitHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-git-hygiene-")
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve() / "repo"
        self.repo.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(Path(self.tmp.name).resolve()),
            "SULDE_HOME": str(Path(self.tmp.name).resolve() / "sulde-home"),
            "SULDE_KB_HOME": str(Path(self.tmp.name).resolve() / "kb"),
            "CODEX_HOME": str(Path(self.tmp.name).resolve() / "codex"),
            "SULDE_TEST_MODE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self._git("init", "-q")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")
        self.runner = _load_runner()

    def _git(self, *args: str) -> None:
        proc = subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def _write(self, rel: str, content: str) -> None:
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def test_clean_staged_files_exit_zero_silently(self) -> None:
        self._write("src/clean.py", "def ok():\n    return 1\n")
        self._write("data/small.json", json.dumps({"ok": True}))
        self._git("add", "src/clean.py", "data/small.json")

        err = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=False), redirect_stderr(err):
            rc = self.runner.run_hygiene_check(RUNNER_PATH.parent, repo_root=self.repo, plugin_root=ROOT, timeout=2.0)
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")

    def test_dirty_staged_log_and_oversized_json_warn_with_exit_zero(self) -> None:
        self._write(".sulde-config.yaml", "hygiene:\n  max_staged_json_kb: 10\n")
        self._write("logs/debug.log", "noisy trace\n")
        self._write("dumps/huge.json", json.dumps({"payload": "x" * 20480}))
        self._git("add", ".sulde-config.yaml", "logs/debug.log", "dumps/huge.json")

        err = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=False), redirect_stderr(err):
            rc = self.runner.run_hygiene_check(RUNNER_PATH.parent, repo_root=self.repo, plugin_root=ROOT, timeout=2.0)
        self.assertEqual(rc, 0)
        output = err.getvalue()
        self.assertIn("forbidden_extension", output)
        self.assertIn("logs/debug.log", output)
        self.assertIn("oversized_json", output)
        self.assertIn("dumps/huge.json", output)
        self.assertIn("commit continues", output)

    def test_cli_entry_returns_zero_even_when_staged_hygiene_fails(self) -> None:
        self._write("trace.log", "dirty\n")
        self._git("add", "trace.log")
        env = {**self.env}
        env.pop("PYTHONPATH", None)  # Prove advisory_runner sets PYTHONPATH itself
        proc = subprocess.run(
            [sys.executable, "-B", str(RUNNER_PATH)],
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("trace.log", proc.stderr)
        self.assertIn("commit continues", proc.stderr)

    def test_timeout_and_error_resilience_never_veto_commit(self) -> None:
        self._write("src/ok.py", "x = 1\n")
        self._git("add", "src/ok.py")

        # 1. Timeout resilience: inject a sleeping fake process + POSIX killpg ProcessLookupError/TimeoutExpired race
        fake_proc = mock.Mock()
        fake_proc.pid = 999999
        fake_proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="sulde-hygiene", timeout=0.05),
            subprocess.TimeoutExpired(cmd="sulde-hygiene", timeout=1),
        ]
        err = io.StringIO()
        started = time.monotonic()
        with (
            mock.patch.object(self.runner.subprocess, "Popen", return_value=fake_proc),
            mock.patch.object(self.runner.os, "killpg", side_effect=ProcessLookupError, create=True),
            redirect_stderr(err),
        ):
            rc = self.runner.run_hygiene_check(RUNNER_PATH.parent, repo_root=self.repo, plugin_root=ROOT, timeout=0.05)
        self.assertEqual(rc, 0)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertIn("commit continues", err.getvalue())

        fake_posix = mock.Mock(pid=888888)
        fake_posix.wait.side_effect = subprocess.TimeoutExpired(cmd="sulde-hygiene", timeout=1)
        with (
            mock.patch.object(self.runner.os, "name", "posix"),
            mock.patch.object(self.runner.signal, "SIGKILL", 9, create=True),
            mock.patch.object(self.runner.os, "killpg", side_effect=ProcessLookupError, create=True) as mock_killpg,
        ):
            self.runner._terminate_timed_out(fake_posix)
        mock_killpg.assert_called_once_with(888888, 9)

        # 2. Subprocess spawn failure resilience
        err2 = io.StringIO()
        with mock.patch.object(self.runner.subprocess, "Popen", side_effect=OSError("spawn failed")), redirect_stderr(err2):
            rc2 = self.runner.run_hygiene_check(RUNNER_PATH.parent, repo_root=self.repo, plugin_root=ROOT, timeout=0.5)
        self.assertEqual(rc2, 0)
        self.assertIn("sulde-hygiene unavailable", err2.getvalue())
        self.assertIn("commit continues", err2.getvalue())

        # 3. Missing sulde module resilience
        empty_dir = Path(self.tmp.name).resolve() / "empty-plugin"
        empty_dir.mkdir()
        err3 = io.StringIO()
        clean_env = {**self.env, "PYTHONPATH": ""}
        clean_env.pop("CLAUDE_PLUGIN_ROOT", None)
        clean_env.pop("SULDE_SOURCE_ROOT", None)
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(self.runner, "_hygiene_pythonpath", return_value=str(empty_dir)),
            redirect_stderr(err3),
        ):
            rc3 = self.runner.run_hygiene_check(empty_dir, repo_root=self.repo, plugin_root=empty_dir, timeout=2.0)
        self.assertEqual(rc3, 0)
        self.assertIn("commit continues", err3.getvalue())

    def test_staged_semantic_checks_and_auto_ratchet_remain_advisory(self) -> None:
        self._write("src/bad.py", "def f():\n    try:\n        go()\n    except Exception:\n        pass\n")
        self._git("add", "src/bad.py")
        err = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=False), redirect_stderr(err):
            rc = self.runner.run_hygiene_check(RUNNER_PATH.parent, repo_root=self.repo, plugin_root=ROOT, timeout=3.0)
        self.assertEqual(rc, 0)
        self.assertIn("silent_fallback", err.getvalue())
        self.assertIn("commit continues", err.getvalue())

        # With a baseline recording the legacy violation, auto --ratchet silences unchanged debt
        self._write(
            ".sulde-hygiene-baseline.json",
            json.dumps({
                "schema": "sulde-hygiene-baseline-v1",
                "recorded_kinds": ["file_too_long", "function_too_long", "nesting_too_deep", "duplicate_helper", "forbidden_stitching", "silent_fallback"],
                "entries": {"silent_fallback::src/bad.py::f": {"kind": "silent_fallback", "path": "src/bad.py", "symbol": "f", "metric": 1}},
            }),
        )
        err2 = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=False), redirect_stderr(err2):
            rc2 = self.runner.run_hygiene_check(RUNNER_PATH.parent, repo_root=self.repo, plugin_root=ROOT, timeout=3.0)
        self.assertEqual(rc2, 0)
        self.assertEqual(err2.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
