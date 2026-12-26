"""The outer test process validates its own interpreter before any test state."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import venv

ROOT = Path(os.environ.get("SULDE_PREFLIGHT_TEST_ROOT") or Path(__file__).resolve().parents[1])


def runner():
    spec = importlib.util.spec_from_file_location("preflight_runner_fixture", ROOT / "scripts/kb/run-isolated-tests.py")
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


class RunnerEnvironmentPreflightTests(unittest.TestCase):
    def test_available_invoking_environment_normal_control(self):
        # The release preflight is the same one the candidate/installer use.
        module = runner()
        if hasattr(module, "preflight_python_environment"):
            result = module.preflight_python_environment()
        else:
            sys.path.insert(0, str(ROOT / "scripts/release"))
            from python_environment import invoking_environment
            result = invoking_environment()
        self.assertEqual(Path(result["executable"]), Path(sys.executable).absolute())
        self.assertIn("PyYAML", result["environment"]["dependencies"])

    def test_missing_yaml_stops_before_cursors_or_expensive_suite(self):
        with tempfile.TemporaryDirectory(prefix="runner-missing-dependency-") as directory:
            temporary = Path(directory)
            selected = temporary / "venv"
            venv.EnvBuilder(with_pip=False).create(selected)
            python = selected / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            cursor = temporary / "cursors"
            environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                "SULDE_AUDIT_CURSOR_HOME": str(cursor),
                "SULDE_PRODUCTION_KB_HOME": str(temporary / "protected")}
            environment.pop("SULDE_CANDIDATE_PYTHON", None)
            result = subprocess.run([str(python), "-B", str(ROOT / "scripts/kb/run-isolated-tests.py"),
                "tests.this_suite_must_not_start"], env=environment,
                capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace")
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn("isolated test environment failed", result.stderr)
            self.assertIn("yaml", result.stderr.lower())
            self.assertNotIn("this_suite_must_not_start", result.stderr)
            self.assertFalse(cursor.exists())


if __name__ == "__main__":
    unittest.main()
