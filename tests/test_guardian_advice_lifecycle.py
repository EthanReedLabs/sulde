"""Fault isolation for the guidance that cooperative pre-action confirmation needs."""
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "integrations/codex/plugins/sulde/scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "scripts/kb"))
import _adapter_common as common


def load(path):
    spec = importlib.util.spec_from_file_location("lifecycle_" + path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AdviceLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sulde-advice-lifecycle-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.base),
                "USERPROFILE": str(self.base),
                "SULDE_HOME": str(self.base / "sulde"),
                "SULDE_KB_HOME": str(self.base / "kb"),
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_optional_context_failure_never_removes_core_guidance(self):
        for path in (SCRIPTS / "session-start.py", SCRIPTS / "user-prompt-submit.py",
                     ROOT / "hooks/session_start.py", ROOT / "hooks/user_prompt_submit.py"):
            modes = (
                (("inprocess", {}, "optional_context"), ("subprocess", {"SULDE_HOOK_SUBPROCESS_FALLBACK": "1"}, None))
                if path.parent.name == "hooks"
                else (("adapter", {}, "run_runtime" if path.name == "user-prompt-submit.py" else None),)
            )
            for mode, extra_env, attr in modes:
                for failure in (RuntimeError("optional context failed"),
                                subprocess.TimeoutExpired("optional context", 2)):
                    with self.subTest(path=path, mode=mode, failure=failure):
                        with mock.patch.dict(os.environ, extra_env, clear=False), \
                             mock.patch("sulde.advisory.guardian.observe"), \
                             mock.patch("guardian_advisory.observe"):
                            module = load(path)
                            output, errors = io.StringIO(), io.StringIO()
                            target = module if attr else subprocess
                            method = attr or "run"
                            obs_ctx = (
                                mock.patch.object(module, "observe")
                                if hasattr(module, "observe")
                                else mock.patch("guardian_advisory.observe")
                            )
                            with mock.patch.object(target, method, side_effect=failure), \
                                 mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                                 mock.patch.object(sys, "stdout", output), \
                                 mock.patch.object(sys, "stderr", errors), \
                                 mock.patch.object(sys, "argv", [str(path)]), \
                                 obs_ctx:
                                self.assertEqual(module.main(), 0)
                        self.assertIn("advisory-v1", output.getvalue())
                        self.assertIn("非授权", output.getvalue())
                        self.assertIn("拒绝", output.getvalue())
                        self.assertNotIn("permissionDecision", output.getvalue())
                        self.assertIn("unavailable", errors.getvalue())
                        self.assertFalse((self.base / ".sulde").exists())

    @unittest.skipIf(os.name == "nt", "POSIX alarm nesting")
    def test_nested_optional_deadline_does_not_extend_outer_deadline(self):
        previous_handler = signal.getsignal(signal.SIGALRM)
        previous_timer = signal.getitimer(signal.ITIMER_REAL)
        try:
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                with common._execution_deadline(0.12, ["outer"]):
                    with common._execution_deadline(0.08, ["inner"]):
                        time.sleep(0.06)
                    time.sleep(0.11)
            self.assertLess(time.monotonic() - started, 0.18)
        finally:
            signal.signal(signal.SIGALRM, previous_handler)
            signal.setitimer(signal.ITIMER_REAL, *previous_timer)


if __name__ == "__main__":
    unittest.main()
