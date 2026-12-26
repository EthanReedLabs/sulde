"""Exercise the declared command and its interpreter boundary, without a host/model."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import venv

ROOT = Path(os.environ.get("SULDE_REUSE_TEST_ROOT", Path(__file__).resolve().parents[1]))
PROBE = """import json, pathlib, sys
raw = sys.stdin.buffer.read()
print(json.dumps({'prefix': sys.prefix, 'input_hex': raw.hex(), 'args': sys.argv[1:]}))
"""


class ManifestRouting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="sulde-hook-python-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.home = Path(cls.temporary.name).resolve()
        cls.kb = cls.home / "data/kb"
        venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(cls.kb / "venv")

    def setUp(self):
        self.plugin = Path(tempfile.mkdtemp(dir=self.home, prefix="plugin with spaces-"))
        self.hooks = self.plugin / "hooks"
        self.hooks.mkdir()
        for relative in ("hooks/run_hook.py", "hooks/lib/kb_cli.py", "scripts/kb/sulde_paths.py"):
            source = ROOT / relative
            if source.exists():
                target = self.plugin / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        self.document = json.loads((ROOT / "hooks/hooks.json").read_text())
        self.env = {**os.environ, "SULDE_HOME": str(self.home), "SULDE_KB_HOME": str(self.kb),
                    "PYTHONDONTWRITEBYTECODE": "1"}
        self.env.pop("PYTHONPATH", None)
        self.raw = b'{"prompt":"\xe4\xb8\xad\xe6\x96\x87"}\n\x00untouched'

    def declared(self, event="PreToolUse", index=0):
        command = self.document["hooks"][event][0]["hooks"][index]["command"]
        args = shlex.split(command.replace("${CLAUDE_PLUGIN_ROOT}", str(self.plugin)))
        self.assertEqual(args.pop(0), "python3")
        return [sys.executable, *args]

    def call(self, command=None):
        return subprocess.run(command or self.declared(), input=self.raw, env=self.env,
                              capture_output=True, timeout=8)

    def test_no_managed_environment_normal_control(self):
        self.env["SULDE_KB_HOME"] = str(self.home / "not-created")
        (self.hooks / "pre_tool_use.py").write_text(PROBE)
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["prefix"], sys.prefix)
        self.assertEqual(json.loads(result.stdout)["input_hex"], self.raw.hex())
        self.assertNotIn(b"permissionDecision", result.stdout)

    def test_declared_command_uses_managed_python(self):
        (self.hooks / "pre_tool_use.py").write_text(PROBE)
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads(result.stdout)
        self.assertEqual(Path(row["prefix"]).resolve(), self.kb / "venv")
        self.assertEqual(row["input_hex"], self.raw.hex())
        self.assertEqual(row["args"], [])

    def test_all_declared_hooks_use_same_launcher(self):
        for event, groups in self.document["hooks"].items():
            for index, hook in enumerate(groups[0]["hooks"]):
                with self.subTest(event=event, index=index):
                    args = self.declared(event, index)
                    self.assertEqual(Path(args[-2]).name, "run_hook.py")
                    (self.hooks / args[-1]).write_text(PROBE)
                    result = self.call(args)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(Path(json.loads(result.stdout)["prefix"]).resolve(), self.kb / "venv")

    def test_failed_hook_is_not_replayed(self):
        marker = self.home / "one-execution"
        (self.hooks / "pre_tool_use.py").write_text(
            f"from pathlib import Path\nimport sys\nwith Path({str(marker)!r}).open('a') as f: f.write('once\\n')\n"
            "sys.stderr.buffer.write(b'observed failure\\n')\nsys.exit(7)\n")
        result = self.call()
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stderr, b"observed failure\n")
        self.assertEqual(marker.read_text(), "once\n")

    def test_invalid_target_is_not_executed(self):
        (self.plugin / "outside.py").write_text("raise RuntimeError('must not run')\n")
        result = self.call([sys.executable, "-B", str(self.hooks / "run_hook.py"), "../outside.py"])
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"hook_entry_unavailable", result.stderr)
        self.assertEqual(result.stdout, b"")


class StartupBoundary(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("sulde_test_hook_python", ROOT / "hooks/run_hook.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def test_exec_failure_records_without_fallback_replay(self):
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", ["run_hook.py", "pre_tool_use.py"]), \
                mock.patch.object(self.module, "resolve_venv_python", return_value=Path("/missing/python")), \
                mock.patch.object(self.module, "_execute", side_effect=OSError("unavailable")) as execute, \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(self.module.main(), 0)
        execute.assert_called_once()
        self.assertIn("no replay", stderr.getvalue())

    def test_absent_environment_declares_fallback(self):
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", ["run_hook.py", "pre_tool_use.py"]), \
                mock.patch.object(self.module, "resolve_venv_python", return_value=None), \
                mock.patch.object(self.module, "_execute", return_value=0) as execute, \
                contextlib.redirect_stderr(stderr):
            self.module.main()
        self.assertEqual(execute.call_args.args[0][0], sys.executable)
        self.assertEqual(execute.call_args.args[0][1], "-B")
        self.assertEqual(execute.call_args.args[1]["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertIn("hook_python_degraded", stderr.getvalue())

    @unittest.skipUnless(os.name == "nt", "native Windows one-child launch")
    def test_windows_launch_waits_without_capturing_or_replaying_stdin(self):
        command, environment = [sys.executable, "-B", "fixture.py"], {"fixture": "only"}
        with mock.patch.object(self.module.subprocess, "run") as run:
            run.return_value.returncode = 7
            self.assertEqual(self.module._execute(command, environment), 7)
        run.assert_called_once_with(command, env=environment, check=False,
                                    stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
                                    creationflags=subprocess.CREATE_NO_WINDOW)

    def test_shared_resolver_windows_layout(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            executable = home / "venv/Scripts/python.exe"
            executable.parent.mkdir(parents=True)
            executable.touch()
            self.assertEqual(self.module.resolve_venv_python(home), executable)


if __name__ == "__main__":
    unittest.main()
