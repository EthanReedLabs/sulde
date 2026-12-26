"""Windows OS boundary: no advisory-only fallback or production ACL writes."""
from __future__ import annotations

import os
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import windows_test_isolation as isolation
from platform_runtime import toml_loads


class WindowsIsolationCommandTests(unittest.TestCase):
    def test_runner_owner_replacement_is_never_recursively_removed(self):
        spec = importlib.util.spec_from_file_location("windows_owner_runner", ROOT / "scripts/kb/run-isolated-tests.py")
        runner = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = runner
        spec.loader.exec_module(runner)
        roots = []
        parent = Path(tempfile.gettempdir()).resolve()
        try:
            with self.assertRaisesRegex(RuntimeError, "owner changed; retained"):
                with runner.isolated_test_directory() as (root, retain):
                    moved = root.with_name(root.name + "-moved")
                    root.rename(moved)
                    roots.append(moved)
                    root.mkdir(mode=0o700)
                    roots.append(root)
                    (root / "replacement").write_bytes(b"must-remain")
            self.assertTrue(moved.is_dir())
            self.assertEqual((root / "replacement").read_bytes(), b"must-remain")
        finally:
            for owned in roots:
                if owned.parent != parent or not owned.name.startswith("sulde-tests-"):
                    raise ValueError("refuse unrelated owner fixture cleanup")
                if owned.exists():
                    shutil.rmtree(owned)

    def test_repository_runner_routes_windows_to_explicit_native_wrapper(self):
        spec = importlib.util.spec_from_file_location("windows_runner_test", ROOT / "scripts/kb/run-isolated-tests.py")
        runner = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = runner
        spec.loader.exec_module(runner)
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            codex = root / "codex.exe"
            codex.touch()
            with mock.patch.object(runner.sys, "platform", "win32"), mock.patch.dict(
                os.environ, {"SULDE_TEST_SANDBOX_CODEX": str(codex)}
            ):
                command = runner.os_isolated_test_command(["fixture", "a & b"], root / "protected")
            self.assertEqual(command[:3], [sys.executable, "-I", "-B"])
            self.assertEqual(command[-3:], ["--", "fixture", "a & b"])
            self.assertIn(str(codex), command)
            self.assertEqual(Path(command[3]), ROOT / "scripts/kb/windows_test_isolation.py")

    def test_explicit_mxc_profile_is_bounded_and_forwards_argv_without_shell(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            workspace, temporary, protected = (root / part for part in ("workspace", "temporary", "production"))
            command = isolation.build_command(
                str(root / "codex.exe"), [sys.executable, "-S", "-c", "print('a & b')"],
                workspace=workspace, temporary=temporary, protected=protected,
            )
            self.assertEqual(command[:4], [str(root / "codex.exe"), "sandbox", "-c", "windows.sandbox=\"mxc\""])
            self.assertIn("--include-managed-config", command)
            self.assertIn("--permission-profile", command)
            profile = command[5]
            parsed = toml_loads(profile)["permissions"]["sulde-tests"]
            self.assertEqual(parsed["filesystem"][str(protected)], "read")
            self.assertEqual(parsed["filesystem"][str(workspace)], "write")
            self.assertEqual(parsed["filesystem"][str(temporary)], "write")
            self.assertFalse(parsed["network"]["enabled"])
            self.assertEqual(command[command.index("--") + 1:], [sys.executable, "-S", "-c", "print('a & b')"])
            self.assertFalse(any("bypass" in value for value in command))

    def test_refuses_writable_root_inside_protected_root(self):
        with tempfile.TemporaryDirectory() as name:
            protected = Path(name).resolve()
            with self.assertRaisesRegex(ValueError, "protected"):
                isolation.build_command("codex.exe", ["fixture"], workspace=protected / "workspace",
                                        temporary=protected.parent / "temp-fixture", protected=protected)


@unittest.skipUnless(os.name == "nt" and os.environ.get("SULDE_REQUIRE_NATIVE_OS_EVIDENCE") == "1",
                     "explicit native Windows isolation audit required")
class WindowsIsolationNativeTests(unittest.TestCase):
    def test_native_child_can_write_fixture_but_not_protected_tree(self):
        self.check_native_boundary(nested=False)

    def test_readonly_subtree_overrides_its_writable_parent(self):
        self.check_native_boundary(nested=True)

    def check_native_boundary(self, *, nested):
        codex = os.environ["SULDE_TEST_SANDBOX_CODEX"]
        with tempfile.TemporaryDirectory(prefix="sulde-windows-isolation-") as name:
            root = Path(name).resolve()
            workspace, temporary, protected = (root / part for part in ("workspace", "temporary", "production"))
            if nested:
                protected = temporary / "production"
            for path in (workspace, temporary, protected):
                path.mkdir(parents=True, exist_ok=True)
            home = temporary / "codex-home"
            home.mkdir()
            (protected / "original").write_text("preserve", encoding="utf-8")
            code = """import pathlib, subprocess, sys
allowed, denied = map(pathlib.Path, sys.argv[1:])
allowed.write_text('ok')
original = denied.parent / 'original'
assert original.read_text() == 'preserve'
for operation in (lambda: original.write_text('bad'), lambda: original.unlink(),
                  lambda: original.rename(allowed.parent / 'moved')):
    try:
        operation()
    except PermissionError:
        pass
    else:
        raise AssertionError('native protected-file mutation was allowed')
result = subprocess.run([sys.executable, '-S', '-c',
    'from pathlib import Path; import sys; Path(sys.argv[1]).write_text(\"bad\")', str(denied)],
    capture_output=True, text=True)
assert result.returncode != 0 and 'PermissionError' in result.stderr, result
assert not denied.exists()
print('sulde-native-write-denied-v1')
"""
            command = isolation.build_command(codex,
                [sys.executable, "-S", "-c", code, str(temporary / "allowed"), str(protected / "denied")],
                workspace=workspace, temporary=temporary, protected=protected)
            env = dict(os.environ, CODEX_HOME=str(home))
            completed = subprocess.run(command, env=env, cwd=workspace, capture_output=True,
                                       text=True, encoding="utf-8", timeout=30, errors="replace")
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertEqual((temporary / "allowed").read_text(), "ok")
            self.assertFalse((protected / "denied").exists())
            self.assertEqual((protected / "original").read_text(), "preserve")
            self.assertIn("sulde-native-write-denied-v1", completed.stdout)


if __name__ == "__main__":
    unittest.main()
