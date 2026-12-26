"""Windows artifact inventory and actual producer/validator seams, no host install."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_codex_plugin_install import load_installer

ROOT = Path(__file__).resolve().parents[1]
STAGER = ROOT / "scripts/release/stage_plugin.py"
WINDOWS_RUNTIME_INPUTS = (
    "scripts/kb/windows_secure_store.py",
    "scripts/kb/windows_scheduler_admission.py",
    "scripts/kb/windows_test_isolation.py",
    "scripts/kb/windows_agent_contract.py",
    "scripts/kb/windows_agent_output.py",
    "scripts/kb/windows_agent_control.py",
)


class WindowsStagingTests(unittest.TestCase):
    def test_required_inventory_explicitly_contains_windows_dependencies(self):
        module = runpy.run_path(str(STAGER))
        required = {path.as_posix() for path in module["REQUIRED_RUNTIME_SOURCE_FILES"]}
        self.assertTrue(set(WINDOWS_RUNTIME_INPUTS).issubset(required),
                        sorted(set(WINDOWS_RUNTIME_INPUTS) - required))
        release_entries = module["release_entries"]
        with mock.patch.dict(release_entries.__globals__, {"git_entries": lambda _: []}):
            self.assertEqual({entry.path.as_posix() for entry in release_entries(ROOT)}, required)

    def test_real_windows_artifact_passes_independent_validator_with_exact_dependencies(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            artifact = root / "artifact"
            result = subprocess.run([sys.executable, "-B", str(STAGER), "--target", "codex",
                "--platform", "windows", "--output", str(artifact)], cwd=ROOT,
                capture_output=True, text=True, encoding="utf-8", timeout=90, errors="replace")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            plugin = artifact / "plugins/sulde"
            runtime = plugin / "runtime"
            for relative in WINDOWS_RUNTIME_INPUTS:
                with self.subTest(required=relative):
                    self.assertEqual((runtime / relative).read_bytes(), (ROOT / relative).read_bytes())
            generation = json.loads((plugin / ".codex-plugin/generation.json").read_bytes())
            installer = load_installer()
            verified = installer.validate_staged_marketplace(artifact,
                expected_version=generation["plugin_version"])
            self.assertEqual(verified["delivery_generation"], generation)
            self.assertEqual(generation["runtime_tree_sha256"], installer.tree_digest(runtime))
            absent_kb = root / "absent-kb"
            runner = subprocess.run([sys.executable, "-I", "-B", str(runtime / "scripts/kb/windows-task.py"),
                "--kb-home", str(absent_kb), "--runtime-root", str(runtime), "--generation",
                generation["generation"], "verify-staged"], cwd=root, capture_output=True,
                text=True, encoding="utf-8", timeout=20, creationflags=0x08000000 if os.name == "nt" else 0, errors="replace")
            self.assertEqual(runner.returncode, 0, runner.stderr)
            self.assertEqual(json.loads(runner.stdout)["generation"], generation["generation"])
            self.assertFalse(absent_kb.exists())
            if os.name == "nt":
                probe = subprocess.run([sys.executable, "-I", "-B", "-c",
                    "import sys; from pathlib import Path; "
                    f"sys.path.insert(0, {str(runtime / 'scripts/kb')!r}); "
                    "import windows_secure_store, windows_scheduler_admission, generation_fence, windows_agent_contract, windows_agent_output, windows_agent_control; "
                    "assert all(Path(m.__file__).parent == Path(sys.path[0]) for m in "
                    "(windows_secure_store, windows_scheduler_admission, generation_fence, windows_agent_contract, windows_agent_output, windows_agent_control))"],
                    cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=10,
                    creationflags=0x08000000, errors="replace")
                self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertFalse(any(path.name == "__pycache__" or path.suffix == ".pyc"
                                 for path in plugin.rglob("*")))
            # Validation is read-only, including generated history metadata.
            self.assertEqual(generation["runtime_tree_sha256"], installer.tree_digest(runtime))
            # Newline conversion in a sealed runtime is still a byte change,
            # never an excuse to normalize the verifier's integrity checks.
            target = runtime / WINDOWS_RUNTIME_INPUTS[1]
            before = target.read_bytes()
            changed = before.replace(b"\r\n", b"\n") if b"\r\n" in before else before.replace(b"\n", b"\r\n")
            self.assertNotEqual(before, changed)
            target.write_bytes(changed)
            with self.assertRaisesRegex(installer.InstallError, "runtime_tree_sha256"):
                installer.validate_staged_marketplace(artifact, expected_version=generation["plugin_version"])


if __name__ == "__main__":
    unittest.main()
