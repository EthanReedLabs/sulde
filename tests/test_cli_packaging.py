"""Tests for wheel-safe sulde.loader resolution, CLI entrypoints, and sulde-hygiene launcher."""

from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


class CliPackagingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sulde-cli-packaging-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.wheel_site = self.base / "wheel_site"
        self.cwd = self.base / "user_cwd"
        self.home = self.base / "home"
        self.sulde_home = self.home / ".sulde"
        self.kb_home = self.sulde_home / "data" / "kb"
        self.codex_home = self.home / ".codex"
        self.projects_home = self.home / ".claude" / "projects"
        for directory in (self.wheel_site, self.cwd, self.home):
            directory.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            ROOT / "sulde",
            self.wheel_site / "sulde",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )

    def _wheel_env(self, *, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_LAUNCHER_HOME": "",
            "CODEX_HOME": str(self.codex_home),
            "SULDE_CLAUDE_PROJECTS_HOME": str(self.projects_home),
            "PYTHONPATH": str(self.wheel_site),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.pop("SULDE_RUNTIME_ROOT", None)
        if extra:
            env.update(extra)
        return env

    def _run_wheel_module(
        self,
        module_name: str,
        *args: str,
        env: dict[str, str],
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", "-m", module_name, *args],
            cwd=self.cwd,
            env=env,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )

    def _write_manifest(self, launcher_home: Path, source_root: str) -> Path:
        manifest = launcher_home / "bin" / ".sulde-launchers.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            json.dumps({"schema": "sulde-launcher-install-v1", "source_root": source_root}),
            encoding="utf-8",
        )
        return manifest

    def _load_wheel_loader(self):
        return runpy.run_path(str(self.wheel_site / "sulde" / "loader.py"))

    def test_wheel_with_runtime_root_env_runs_cli_entrypoints_cleanly(self) -> None:
        env = self._wheel_env(extra={"SULDE_RUNTIME_ROOT": str(ROOT)})
        status_help = self._run_wheel_module("sulde.cli.status", "--help", env=env)
        self.assertEqual(status_help.returncode, 0, status_help.stderr)
        self.assertIn("usage:", status_help.stdout)
        self.assertNotIn("RuntimeWarning", status_help.stderr)

        status_ro = self._run_wheel_module(
            "sulde.cli.status", "--json", "--read-only", env=env
        )
        self.assertIn(status_ro.returncode, (0, 1), status_ro.stderr)
        self.assertNotIn("Traceback", status_ro.stderr)
        payload = json.loads(status_ro.stdout)
        self.assertIn("ok", payload)

        advisory_help = self._run_wheel_module("sulde.advisory.cli", "--help", env=env)
        self.assertEqual(advisory_help.returncode, 0, advisory_help.stderr)
        self.assertIn("usage:", advisory_help.stdout)

        hygiene_help = self._run_wheel_module("sulde.hygiene.cli", "--help", env=env)
        self.assertEqual(hygiene_help.returncode, 0, hygiene_help.stderr)
        self.assertIn("sulde-hygiene", hygiene_help.stdout)

    def test_wheel_with_launcher_manifest_resolves_runtime_for_sulde_home_and_explicit_launcher_home(
        self,
    ) -> None:
        self._write_manifest(self.sulde_home, str(ROOT))
        env = self._wheel_env()
        for module_name in ("sulde.cli.status", "sulde.advisory.cli"):
            with self.subTest(mode="sulde_home", module=module_name):
                res = self._run_wheel_module(module_name, "--help", env=env)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("usage:", res.stdout)

        status_ro = self._run_wheel_module(
            "sulde.cli.status", "--json", "--read-only", env=env
        )
        self.assertIn(status_ro.returncode, (0, 1), status_ro.stderr)
        self.assertNotIn("Traceback", status_ro.stderr)
        self.assertIn("ok", json.loads(status_ro.stdout))

        explicit_home = self.base / "explicit-launchers"
        self._write_manifest(explicit_home, str(ROOT))
        (self.sulde_home / "bin" / ".sulde-launchers.json").unlink()
        explicit_env = self._wheel_env(
            extra={"SULDE_LAUNCHER_HOME": str(explicit_home)}
        )
        for module_name in ("sulde.cli.status", "sulde.advisory.cli"):
            with self.subTest(mode="explicit_launcher_home", module=module_name):
                res = self._run_wheel_module(module_name, "--help", env=explicit_env)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("usage:", res.stdout)

    def test_wheel_without_runtime_root_or_manifest_fails_cleanly_with_exit_2(self) -> None:
        env = self._wheel_env()
        hygiene_help = self._run_wheel_module("sulde.hygiene.cli", "--help", env=env)
        self.assertEqual(hygiene_help.returncode, 0, hygiene_help.stderr)
        self.assertIn("sulde-hygiene", hygiene_help.stdout)

        for module_name, prefix in (
            ("sulde.cli.status", "sulde-status:"),
            ("sulde.advisory.cli", "sulde-guardian:"),
        ):
            with self.subTest(module=module_name):
                res = self._run_wheel_module(module_name, "--help", env=env)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertNotIn("Traceback", res.stderr)
                self.assertIn(prefix, res.stderr)
                self.assertIn("SULDE_RUNTIME_ROOT", res.stderr)
                self.assertEqual(len(res.stderr.strip().splitlines()), 1)

    def test_loader_rejects_traversal_symlink_and_malformed_manifest(self) -> None:
        loader_ns = self._load_wheel_loader()
        runtime_root_fn = loader_ns["runtime_root"]
        base_env = self._wheel_env(extra={"SULDE_RUNTIME_ROOT": str(ROOT)})
        with mock.patch.dict(os.environ, base_env, clear=True):
            for bad_rel in ("../outside.py", "../../etc/passwd", "/etc/passwd", "scripts/kb/../../evil.py"):
                with self.subTest(bad_rel=bad_rel):
                    with self.assertRaises(RuntimeError):
                        runtime_root_fn(bad_rel)

        # Malformed / oversized / relative-source_root manifests are ignored safely.
        malformed_cases = (
            "{not json",
            json.dumps(["not", "a", "dict"]),
            json.dumps({"source_root": "relative/path"}),
            "x" * (300 * 1024),
        )
        for index, payload in enumerate(malformed_cases):
            with self.subTest(case=index):
                lh = self.base / f"bad-lh-{index}"
                manifest = lh / "bin" / ".sulde-launchers.json"
                manifest.parent.mkdir(parents=True, exist_ok=True)
                manifest.write_text(payload, encoding="utf-8")
                env = self._wheel_env(extra={"SULDE_LAUNCHER_HOME": str(lh)})
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(RuntimeError):
                        runtime_root_fn("scripts/kb/sulde-status.py")

        symlink_root = self.base / "symlink-runtime"
        try:
            symlink_root.symlink_to(ROOT, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                return
            raise
        sym_env = self._wheel_env(extra={"SULDE_RUNTIME_ROOT": str(symlink_root)})
        with mock.patch.dict(os.environ, sym_env, clear=True):
            with self.assertRaises(RuntimeError):
                runtime_root_fn("scripts/kb/sulde-status.py")

    def test_scripts_kb_sulde_hygiene_and_launcher_contract_work_without_pythonpath(
        self,
    ) -> None:
        env = self._wheel_env(extra={"PYTHONPATH": ""})
        direct = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "kb" / "sulde-hygiene"), "--help"],
            cwd=self.cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("sulde-hygiene", direct.stdout)

        contract = runpy.run_path(str(ROOT / "scripts" / "kb" / "launcher_contract.py"))
        installed = contract["install_launchers"](
            self.kb_home, ROOT, environment=env
        )
        self.assertIn("sulde-hygiene", installed["launchers"])
        verified = contract["verify_installation"](
            self.kb_home, expected_source_root=ROOT, environment=env
        )
        self.assertTrue(verified["healthy"], verified["issues"])

        launcher = self.kb_home / "bin" / "sulde-hygiene"
        launched = subprocess.run(
            [sys.executable, "-B", str(launcher), "--help"],
            cwd=self.cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        self.assertEqual(launched.returncode, 0, launched.stderr)
        self.assertIn("sulde-hygiene", launched.stdout)

    def test_wheel_guardian_subcommands_run_cleanly_without_module_not_found(self) -> None:
        env = self._wheel_env(extra={"SULDE_RUNTIME_ROOT": str(ROOT)})
        doctor = self._run_wheel_module(
            "sulde.advisory.cli", "doctor", "--workspace", str(self.cwd), env=env
        )
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        self.assertNotIn("ModuleNotFoundError", doctor.stderr)
        self.assertEqual(json.loads(doctor.stdout)["schema"], "sulde-advisory-doctor-v1")

        legacy = self._run_wheel_module("sulde.advisory.cli", "legacy-inspect", "--json", env=env)
        self.assertEqual(legacy.returncode, 0, legacy.stderr)
        self.assertNotIn("ModuleNotFoundError", legacy.stderr)
        self.assertEqual(json.loads(legacy.stdout)["schema"], "sulde-legacy-ledger-inspect-v1")

        uninstalled_probe = self._run_wheel_module(
            "sulde.advisory.cli", "codex-hook-probe", "session-start", env=env
        )
        self.assertEqual(uninstalled_probe.returncode, 2, uninstalled_probe.stderr)
        self.assertIn("Codex hook runtime bridge refused:", uninstalled_probe.stderr)
        self.assertNotIn("No module named 'sulde_paths'", uninstalled_probe.stderr)
        self.assertNotIn("ModuleNotFoundError", uninstalled_probe.stderr)

        staged = self.base / "staged-codex"
        platform = "windows" if os.name == "nt" else "posix"
        stage_proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/release/stage_plugin.py"),
             "--target", "codex", "--platform", platform, "--output", str(staged)],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        )
        self.assertEqual(stage_proc.returncode, 0, stage_proc.stdout + stage_proc.stderr)
        staged_runtime = staged / "plugins" / "sulde" / "runtime"
        with mock.patch.dict(os.environ, env, clear=True):
            from sulde.loader import load_module
            contract = load_module(staged_runtime / "scripts" / "kb" / "launcher_contract.py", name="staged_launcher_contract")
            contract.install_launchers(self.kb_home, staged_runtime, environment=env)

        staged_env = self._wheel_env(extra={"SULDE_RUNTIME_ROOT": str(staged_runtime)})
        probe = self._run_wheel_module("sulde.advisory.cli", "codex-hook-probe", "session-start", env=staged_env)
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
        self.assertTrue(json.loads(probe.stdout)["healthy"])

        for event, payload in (
            ("session-start", {"session_id": "s-wheel-1", "cwd": str(self.cwd)}),
            ("user-prompt-submit", {"session_id": "s-wheel-1", "cwd": str(self.cwd), "prompt": "fix code"}),
        ):
            hook = self._run_wheel_module(
                "sulde.advisory.cli", "codex-hook", event, env=staged_env, input_text=json.dumps(payload),
            )
            self.assertEqual(hook.returncode, 0, hook.stderr)
            self.assertNotIn("advisory_unavailable", hook.stderr)
            self.assertNotIn("ModuleNotFoundError", hook.stderr)
            if hook.stdout.strip():
                self.assertIn("hookSpecificOutput", json.loads(hook.stdout))

    def test_wheel_sulde_status_reports_real_worktree_conflicts_matching_direct(self) -> None:
        repo = self.base / "conflict-repo"
        repo.mkdir()
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        def git(cwd: Path, *args: str) -> None:
            proc = subprocess.run(["git", *args], cwd=cwd, env=git_env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        git(repo, "init", "-b", "main")
        (repo / "shared.py").write_text("X = 1\n", encoding="utf-8")
        git(repo, "add", "shared.py")
        git(repo, "commit", "-m", "init")
        wt_a, wt_b = self.base / "wt-a", self.base / "wt-b"
        git(repo, "worktree", "add", "-b", "task/a", str(wt_a), "main")
        git(repo, "worktree", "add", "-b", "task/b", str(wt_b), "main")
        (wt_a / "shared.py").write_text("X = 2\n", encoding="utf-8")
        (wt_b / "shared.py").write_text("X = 3\n", encoding="utf-8")

        self.kb_home.mkdir(parents=True, exist_ok=True)
        (self.kb_home / "fleet-projects.json").write_text(json.dumps([str(repo)]), encoding="utf-8")
        env = self._wheel_env(extra={"SULDE_RUNTIME_ROOT": str(ROOT)})
        direct = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/kb/sulde-status.py"), "--home", str(self.kb_home), "--json", "--read-only"],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        wheel = self._run_wheel_module("sulde.cli.status", "--home", str(self.kb_home), "--json", "--read-only", env=env)
        self.assertIn(direct.returncode, (0, 1), direct.stderr)
        self.assertIn(wheel.returncode, (0, 1), wheel.stderr)
        direct_payload, wheel_payload = json.loads(direct.stdout), json.loads(wheel.stdout)
        self.assertEqual(direct_payload["worktree_conflicts"], 1)
        self.assertEqual(wheel_payload["worktree_conflicts"], 1)
        self.assertNotIn("event_observation_error", wheel_payload)

    def test_loader_rejects_ancestor_symlink_or_junction_and_none_sys_modules(self) -> None:
        real_parent = self.base / "real_parent"
        runtime = real_parent / "runtime"
        (runtime / "scripts" / "kb").mkdir(parents=True)
        (runtime / "scripts" / "kb" / "sulde-status.py").write_text("OK = True\n", encoding="utf-8")
        lh_real = real_parent / "lh"
        self._write_manifest(lh_real, str(runtime))

        # Deterministic in-wheel verification for canonical acceptance, mock ancestor check, and sys.modules[name]=None.
        probe_code = "\n".join([
            "import os, sys",
            "from pathlib import Path",
            "from unittest import mock",
            "import sulde.loader as L",
            "rt, lh, sym_parent = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])",
            "assert L._canonical_runtime_dir(str(rt)) == rt",
            "with mock.patch.dict(os.environ, {'SULDE_LAUNCHER_HOME': str(lh), 'SULDE_RUNTIME_ROOT': ''}):",
            "    assert L._launcher_manifest_runtime_dir() == rt",
            "with mock.patch.object(L, 'has_symlink_ancestor', side_effect=lambda p, **kw: 'sym_parent' in str(p)):",
            "    assert L._canonical_runtime_dir(str(sym_parent / 'runtime')) is None",
            "    with mock.patch.dict(os.environ, {'SULDE_LAUNCHER_HOME': str(sym_parent / 'lh'), 'SULDE_RUNTIME_ROOT': ''}):",
            "        assert L._launcher_manifest_runtime_dir() is None",
            "with mock.patch.dict(sys.modules, {'blocked_sibling': None}):",
            "    try:",
            "        L.load_module(rt / 'scripts/kb/sulde-status.py', name='blocked_sibling')",
            "    except ModuleNotFoundError as exc:",
            "        assert exc.name == 'blocked_sibling'",
            "    else:",
            "        raise AssertionError('expected ModuleNotFoundError')",
            "print('OK')",
        ])
        sym_parent = self.base / "sym_parent"
        env = self._wheel_env()
        det = subprocess.run(
            [sys.executable, "-B", "-c", probe_code, str(runtime), str(lh_real), str(sym_parent)],
            cwd=self.cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, check=False,
        )
        self.assertEqual(det.returncode, 0, det.stdout + det.stderr)
        self.assertEqual(det.stdout.strip(), "OK")

        def _cleanup_link() -> None:
            if os.path.lexists(sym_parent):
                try:
                    sym_parent.unlink()
                except OSError:
                    os.rmdir(sym_parent)

        self.addCleanup(_cleanup_link)
        # Real OS symlink (or NTFS junction fallback on Windows) ancestor rejection when permitted by host.
        try:
            sym_parent.symlink_to(real_parent, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314 or os.name != "nt":
                self.skipTest(f"symlink creation unavailable: {error}")  # sulde:allow-test-change(reason=Windows unprivileged symlink skipTest fallback)
            junc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(sym_parent), str(real_parent)],
                capture_output=True, text=True, check=False,
            )
            if junc.returncode != 0:
                self.skipTest(f"symlink/junction unavailable: {junc.stderr}")  # sulde:allow-test-change(reason=Windows unprivileged junction skipTest fallback)

        os_code = "\n".join([
            "import os, sys",
            "from pathlib import Path",
            "from unittest import mock",
            "import sulde.loader as L",
            "sp = Path(sys.argv[1])",
            "assert L._canonical_runtime_dir(str(sp / 'runtime')) is None",
            "with mock.patch.dict(os.environ, {'SULDE_LAUNCHER_HOME': str(sp / 'lh'), 'SULDE_RUNTIME_ROOT': ''}):",
            "    assert L._launcher_manifest_runtime_dir() is None",
            "print('REAL_OS_OK')",
        ])
        real_os = subprocess.run(
            [sys.executable, "-B", "-c", os_code, str(sym_parent)],
            cwd=self.cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, check=False,
        )
        self.assertEqual(real_os.returncode, 0, real_os.stdout + real_os.stderr)
        self.assertEqual(real_os.stdout.strip(), "REAL_OS_OK")

    def test_installer_smoke_checks_sulde_hygiene_help(self) -> None:
        from sulde.loader import load_module

        env = self._wheel_env(extra={"PYTHONPATH": ""})
        installer = load_module(
            ROOT / "scripts" / "release" / "install_codex_plugin.py",
            name="test_install_codex_plugin_smoke",
        )
        contract = load_module(
            ROOT / "scripts" / "kb" / "launcher_contract.py",
            name="test_launcher_contract_smoke",
        )
        with mock.patch.dict(os.environ, env, clear=True):
            contract.install_launchers(self.kb_home, ROOT, environment=env)
            seen: list[list[str]] = []

            def runner(command, *, timeout=30, **_kwargs):
                seen.append(list(command))
                proc = subprocess.run(
                    command, cwd=self.cwd, env=env, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout, check=False,
                )
                return installer.CommandResult(tuple(command), proc.returncode, proc.stdout, proc.stderr)

            probe = installer._smoke_launchers_and_dispatch(self.kb_home, runner)
            self.assertTrue(probe.get("healthy"))
            self.assertTrue(any(Path(cmd[1]).name == "sulde-hygiene" and cmd[2:] == ["--help"] for cmd in seen))

            def failing_hygiene_runner(command, *, timeout=30, **_kwargs):
                if Path(command[1]).name == "sulde-hygiene":
                    return installer.CommandResult(tuple(command), 1, "", "boom")
                return runner(command, timeout=timeout)

            with self.assertRaisesRegex(installer.InstallError, "sulde-hygiene"):
                installer._smoke_launchers_and_dispatch(self.kb_home, failing_hygiene_runner)

    def test_wheel_status_and_doctor_claude_statusline_isolation_and_stale_detection(self) -> None:
        isolated_kb = self.base / "non-canonical-kb"
        isolated_kb.mkdir(parents=True, exist_ok=True)
        # Plant a decoy legacy statusLine at HOME/.claude/settings.json to prove
        # isolated non-canonical SULDE_KB_HOME does not cross-read host Claude settings.
        decoy_settings = self.home / ".claude" / "settings.json"
        decoy_settings.parent.mkdir(parents=True, exist_ok=True)
        legacy_cmd = '"/old/.claude/plugins/data/sulde-cc/kb/venv/Scripts/python.exe" "/old/.claude/plugins/data/sulde-cc/kb/bin/sulde-statusline.py"'
        decoy_settings.write_text(
            json.dumps({"statusLine": {"type": "command", "command": legacy_cmd}}),
            encoding="utf-8",
        )
        base_env = self._wheel_env(
            extra={"SULDE_RUNTIME_ROOT": str(ROOT), "SULDE_KB_HOME": str(isolated_kb)}
        )
        for key in ("SULDE_CLAUDE_SETTINGS", "CLAUDE_CONFIG_DIR", "SULDE_TEST_MODE"):
            base_env.pop(key, None)

        status_iso = self._run_wheel_module(
            "sulde.cli.status", "--home", str(isolated_kb), "--json", "--read-only", env=base_env
        )
        self.assertIn(status_iso.returncode, (0, 1), status_iso.stderr)
        self.assertNotIn("Traceback", status_iso.stderr)
        status_iso_wire = json.loads(status_iso.stdout)["claude_statusline"]
        self.assertEqual(status_iso_wire["status"], "unobserved_isolated_home")
        self.assertFalse(status_iso_wire["needs_attention"])
        self.assertIsNone(status_iso_wire["settings_path"])

        doctor_iso = self._run_wheel_module(
            "sulde.advisory.cli", "doctor", "--workspace", str(self.cwd), env=base_env
        )
        self.assertEqual(doctor_iso.returncode, 0, doctor_iso.stderr)
        doctor_iso_wire = json.loads(doctor_iso.stdout)["claude_statusline"]
        self.assertEqual(doctor_iso_wire["status"], "unobserved_isolated_home")
        self.assertFalse(doctor_iso_wire["needs_attention"])
        self.assertIsNone(doctor_iso_wire["settings_path"])

        # Provision managed venv python + launcher for isolated_kb and explicitly
        # point SULDE_CLAUDE_SETTINGS at a legacy Sulde statusLine entry.
        venv_py = isolated_kb / ("venv/Scripts/python.exe" if os.name == "nt" else "venv/bin/python")
        venv_py.parent.mkdir(parents=True, exist_ok=True)
        venv_py.write_text("placeholder", encoding="utf-8")
        if os.name != "nt":
            venv_py.chmod(0o755)
        launcher = isolated_kb / "bin" / "sulde-statusline.py"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text("# launcher\n", encoding="utf-8")

        explicit_settings = self.base / "explicit-claude" / "settings.json"
        explicit_settings.parent.mkdir(parents=True, exist_ok=True)
        explicit_settings.write_text(
            json.dumps({"statusLine": {"type": "command", "command": legacy_cmd}}),
            encoding="utf-8",
        )
        stale_env = {**base_env, "SULDE_CLAUDE_SETTINGS": str(explicit_settings)}

        status_stale = self._run_wheel_module(
            "sulde.cli.status", "--home", str(isolated_kb), "--json", "--read-only", env=stale_env
        )
        self.assertIn(status_stale.returncode, (0, 1), status_stale.stderr)
        self.assertNotIn("Traceback", status_stale.stderr)
        status_stale_wire = json.loads(status_stale.stdout)["claude_statusline"]
        self.assertEqual(status_stale_wire["status"], "stale_sulde_path")
        self.assertTrue(status_stale_wire["needs_attention"])
        self.assertTrue(status_stale_wire["is_sulde_managed"])

        doctor_stale = self._run_wheel_module(
            "sulde.advisory.cli", "doctor", "--workspace", str(self.cwd), env=stale_env
        )
        self.assertEqual(doctor_stale.returncode, 0, doctor_stale.stderr)
        doctor_stale_payload = json.loads(doctor_stale.stdout)
        doctor_stale_wire = doctor_stale_payload["claude_statusline"]
        self.assertEqual(doctor_stale_wire["status"], "stale_sulde_path")
        self.assertTrue(doctor_stale_wire["needs_attention"])
        self.assertTrue(doctor_stale_wire["is_sulde_managed"])
        self.assertIn("configure-statusline.py", doctor_stale_payload["next_action"])


if __name__ == "__main__":
    unittest.main()
