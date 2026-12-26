from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(
    os.environ.get("SULDE_PLUGIN_UNDER_TEST", Path(__file__).resolve().parents[1])
)
CONFIGURATOR = ROOT / "scripts" / "kb" / "configure-statusline.py"
BOOTSTRAP = ROOT / "scripts" / "kb" / "bootstrap.sh"
WINDOWS_GIT_BASH = Path('C' ':\\Program Files\\Git\\bin\\bash.exe')
BASH = WINDOWS_GIT_BASH if os.name == "nt" else Path(shutil.which("bash") or "")

# Protect pre-existing bootstrap tests that predate injectable settings support.
# Every test in this module still passes its own tmpdir path explicitly.
_ORIGINAL_SULDE_CLAUDE_SETTINGS = os.environ.get("SULDE_CLAUDE_SETTINGS")
_SUITE_SETTINGS_TMP = tempfile.TemporaryDirectory(prefix="sulde-pytest-settings-")
os.environ["SULDE_CLAUDE_SETTINGS"] = str(
    Path(_SUITE_SETTINGS_TMP.name) / "settings.json"
)


def _cleanup_suite_settings() -> None:
    if _ORIGINAL_SULDE_CLAUDE_SETTINGS is None:
        os.environ.pop("SULDE_CLAUDE_SETTINGS", None)
    else:
        os.environ["SULDE_CLAUDE_SETTINGS"] = _ORIGINAL_SULDE_CLAUDE_SETTINGS
    _SUITE_SETTINGS_TMP.cleanup()


unittest.addModuleCleanup(_cleanup_suite_settings)


def to_msys_path(path: Path) -> str:
    posix = path.resolve().as_posix()
    if os.name == "nt" and len(posix) >= 3 and posix[1] == ":":
        return f"/{posix[0].lower()}{posix[2:]}"
    return posix


class ConfigureStatusLineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.kb_home = self.root / "KB Home with spaces"
        self.settings = self.root / "Claude Settings" / "settings.json"
        if os.name == "nt":
            self.venv_python = self.kb_home / "venv" / "Scripts" / "python.exe"
        else:
            self.venv_python = self.kb_home / "venv" / "bin" / "python"
        self.launcher = self.kb_home / "bin" / "sulde-statusline.py"
        self.venv_python.parent.mkdir(parents=True)
        self.venv_python.write_text("placeholder", encoding="utf-8")
        if os.name != "nt":
            self.venv_python.chmod(0o755)
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text('print("sulde test")\n', encoding="utf-8")

    def run_configurator(
        self,
        *arguments: str,
        settings: Path | None = None,
        python_path: Path | None = None,
        environment: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [
            sys.executable,
            str(CONFIGURATOR),
            *arguments,
            "--kb-home",
            str(self.kb_home),
            "--settings",
            str(settings or self.settings),
        ]
        if python_path is not None:
            command.extend(("--python", str(python_path)))
        return subprocess.run(
            command,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )

    def write_settings(self, value: dict[str, object]) -> bytes:
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        original = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        self.settings.write_bytes(original)
        return original

    def backups(self) -> list[Path]:
        return list(self.settings.parent.glob(f"{self.settings.name}.*.bak"))

    def write_checked_launcher(self, body: str = 'print("sulde test")\n', *, probe=None) -> None:
        # Model the external launcher's probe protocol; the configurator is real.
        if probe is None:
            probe = {"healthy": True, "launcher": "sulde-statusline.py"}
        self.launcher.write_text(
            "import json, sys\n"
            "if sys.argv[1:] == ['--sulde-launcher-probe']:\n"
            f"    print({json.dumps(json.dumps(probe))})\n"
            "else:\n" + textwrap.indent(body, "    "),
            encoding="utf-8",
        )

    def test_install_handles_spaced_paths_and_json_escaping(self) -> None:
        result = self.run_configurator("--install")
        self.assertEqual(result.returncode, 0, result.stderr)
        raw = self.settings.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        command = parsed["statusLine"]["command"]
        self.assertIn(f'"{self.venv_python.resolve()}"', command)
        self.assertIn(f'"{self.launcher.resolve()}"', command)
        self.assertIn(json.dumps(str(self.venv_python.resolve()))[1:-1], raw)
        self.assertEqual(parsed["statusLine"]["type"], "command")

    def test_non_sulde_conflict_requires_force(self) -> None:
        original = {"model": "opus", "statusLine": {"type": "command", "command": "other"}}
        original_bytes = self.write_settings(original)
        refused = self.run_configurator("--install")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("non-Sulde", refused.stderr)
        self.assertEqual(self.settings.read_bytes(), original_bytes)
        self.assertEqual(self.backups(), [])

        forced = self.run_configurator("--install", "--force")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertIn("sulde-statusline.py", json.loads(self.settings.read_text())["statusLine"]["command"])

        self.write_settings({"statusLine": None})
        null_conflict = self.run_configurator("--install")
        self.assertNotEqual(null_conflict.returncode, 0)
        self.assertIn("non-Sulde", null_conflict.stderr)

    def test_repeated_install_is_idempotent_without_extra_backup(self) -> None:
        original_bytes = self.write_settings({"theme": "dark"})
        first = self.run_configurator("--install")
        self.assertEqual(first.returncode, 0, first.stderr)
        installed_bytes = self.settings.read_bytes()
        first_backups = self.backups()
        self.assertEqual(len(first_backups), 1)
        self.assertEqual(first_backups[0].read_bytes(), original_bytes)

        second = self.run_configurator("--install")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already up to date", second.stdout)
        self.assertEqual(self.settings.read_bytes(), installed_bytes)
        self.assertEqual(self.backups(), first_backups)

    def test_backup_retention_is_bounded_and_only_prunes_generated_names(self) -> None:
        self.write_settings({"theme": "dark"})
        unrelated = [
            self.settings.with_name(f"{self.settings.name}.manual.bak"),
            self.settings.with_name(
                f"{self.settings.name}.20000101T000000.000000Z.keep.bak"
            ),
        ]
        for path in unrelated:
            path.write_text("keep\n", encoding="utf-8")

        for index in range(6):
            action = "--install" if index % 2 == 0 else "--uninstall"
            result = self.run_configurator(action, "--backup-limit", "2")
            self.assertEqual(result.returncode, 0, result.stderr)

        generated_pattern = re.compile(
            rf"^{re.escape(self.settings.name)}\.\d{{8}}T\d{{6}}\.\d{{6}}Z"
            r"(?:\.[1-9]\d*)?\.bak$"
        )

        def generated_backups() -> list[Path]:
            return [
                path
                for path in self.settings.parent.iterdir()
                if generated_pattern.fullmatch(path.name)
            ]

        self.assertEqual(len(generated_backups()), 2)
        self.assertTrue(
            all(path.read_text(encoding="utf-8") == "keep\n" for path in unrelated)
        )

        for action in ("--install", "--uninstall"):
            result = self.run_configurator(action, "--backup-limit", "0")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(generated_backups()), 4)

        help_result = self.run_configurator("--help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("default: 5", help_result.stdout)
        self.assertIn("0 disables pruning", help_result.stdout)

    def test_uninstall_removes_only_owned_status_line(self) -> None:
        retained = {"model": "sonnet", "hooks": {"Stop": [{"command": "keep-me"}]}}
        self.write_settings(retained)
        self.assertEqual(self.run_configurator("--install").returncode, 0)
        removed = self.run_configurator("--uninstall")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), retained)

        self.write_settings({**retained, "statusLine": {"type": "command", "command": "other"}})
        refused = self.run_configurator("--uninstall")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("non-Sulde", refused.stderr)

    def test_nested_existing_values_are_preserved(self) -> None:
        original = {
            "model": "opus",
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo 一"}]},
                    {"matcher": "Write", "hooks": []},
                ]
            },
            "enabledPlugins": {"sulde": True},
            "theme": "dark",
        }
        self.write_settings(original)
        installed = self.run_configurator("--install")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        result = json.loads(self.settings.read_text(encoding="utf-8"))
        del result["statusLine"]
        self.assertEqual(result, original)

    def test_dry_run_has_no_filesystem_side_effect(self) -> None:
        alternate = self.root / "not created" / "settings.json"
        result = self.run_configurator("--install", "--dry-run", settings=alternate)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dry-run: would write", result.stdout)
        self.assertIn("statusLine", result.stdout)
        self.assertFalse(alternate.parent.exists())

    def test_missing_venv_is_an_explicit_error(self) -> None:
        self.venv_python.unlink()
        result = self.run_configurator("--install")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("runtime file is missing", result.stderr)
        self.assertFalse(self.settings.exists())

    def test_check_runs_command_and_rejects_empty_output(self) -> None:
        self.write_checked_launcher()
        installed = self.run_configurator("--install", python_path=Path(sys.executable))
        self.assertEqual(installed.returncode, 0, installed.stderr)
        checked = self.run_configurator("--check", python_path=Path(sys.executable))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("sulde test", checked.stdout)
        self.assertIn("ms", checked.stdout)

        self.write_checked_launcher("pass\n")
        empty = self.run_configurator("--check", python_path=Path(sys.executable))
        self.assertNotEqual(empty.returncode, 0)
        self.assertIn("empty output", empty.stderr)

    def test_check_survives_cp936_strict_console_output(self) -> None:
        self.write_checked_launcher(
            "import os, sys\n"
            "os.write(sys.stdout.fileno(), "
            "'\\x1b[33m待嵌 � 🙂\\x1b[0m\\n'.encode('utf-8'))\n",
        )
        installed = self.run_configurator("--install", python_path=Path(sys.executable))
        self.assertEqual(installed.returncode, 0, installed.stderr)

        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = "cp936:strict"
        checked = self.run_configurator(
            "--check",
            python_path=Path(sys.executable),
            environment=environment,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertNotIn("UnicodeEncodeError", checked.stderr)
        self.assertIn("待嵌 � 🙂", checked.stdout)

    def test_legacy_owned_migration_checks_actual_command_and_preserves_settings(self) -> None:
        legacy = self.root / "Legacy Claude KB" / "bin" / "sulde-statusline.py"
        legacy.parent.mkdir(parents=True)
        legacy.write_text('print("sulde 🔴(接线未同步: delivery generation seal changed)")\n', encoding="utf-8")
        old = subprocess.run([sys.executable, str(legacy)], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=5)
        self.assertEqual(old.returncode, 0)
        self.assertIn("接线未同步", old.stdout)
        original = self.write_settings({"statusLine": {"type": "command",
            "command": f'"{sys.executable}" "{legacy}"'},
            "permissions": {"allow": ["keep"]}, "enabledPlugins": {"other": True}})
        self.write_checked_launcher()
        before = self.run_configurator("--check", python_path=Path(sys.executable))
        self.assertNotEqual(before.returncode, 0)
        installed = self.run_configurator("--install", "--backup-limit", "0", python_path=Path(sys.executable))
        self.assertEqual(installed.returncode, 0, installed.stderr)
        checked = self.run_configurator("--check", python_path=Path(sys.executable))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        actual = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual({k:v for k,v in actual.items() if k != "statusLine"},
                         {k:v for k,v in json.loads(original).items() if k != "statusLine"})
        self.assertEqual([p.read_bytes() for p in self.backups()], [original])

    def test_check_rejects_exit_zero_wiring_error(self) -> None:
        self.launcher.write_text('print("sulde 🔴(接线未同步: delivery generation seal changed)")\n', encoding="utf-8")
        self.assertEqual(self.run_configurator("--install", python_path=Path(sys.executable)).returncode, 0)
        checked = self.run_configurator("--check", python_path=Path(sys.executable))
        self.assertNotEqual(checked.returncode, 0)
        self.assertNotIn("check OK", checked.stdout)

    def test_check_rejects_invalid_probe(self) -> None:
        self.assertEqual(self.run_configurator("--install", python_path=Path(sys.executable)).returncode, 0)
        for probe in ([], {"healthy": False, "launcher": "sulde-statusline.py"},
                      {"healthy": "true", "launcher": "sulde-statusline.py"},
                      {"healthy": True, "launcher": "other"}):
            with self.subTest(probe=probe):
                self.write_checked_launcher(probe=probe)
                checked = self.run_configurator("--check", python_path=Path(sys.executable))
                self.assertNotEqual(checked.returncode, 0)
                self.assertNotIn("check OK", checked.stdout)

    def test_check_distinguishes_healthy_wiring_from_degraded_backend(self) -> None:
        self.write_checked_launcher('print("sulde 🔴 后台状态未观测")\n')
        self.assertEqual(self.run_configurator("--install", python_path=Path(sys.executable)).returncode, 0)
        checked = self.run_configurator("--check", python_path=Path(sys.executable))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("后台状态未观测", checked.stdout)

    def test_probe_and_render_share_one_timeout_budget(self) -> None:
        self.launcher.write_text(
            'import json, sys, time\ntime.sleep(0.12)\n'
            'if sys.argv[1:]:\n'
            '    print(json.dumps({"healthy": True, "launcher": "sulde-statusline.py"}))\n'
            'else:\n    print("sulde test")\n', encoding="utf-8")
        self.assertEqual(self.run_configurator("--install", python_path=Path(sys.executable)).returncode, 0)
        checked = self.run_configurator("--check", "--timeout", "0.2", python_path=Path(sys.executable))
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn("timed out", checked.stderr)

    def test_error_output_survives_cp936_strict_console_output(self) -> None:
        invalid_settings = self.root / "坏 � 🙂" / "settings.json"
        invalid_settings.parent.mkdir()
        invalid_settings.write_text("{", encoding="utf-8")
        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = "cp936:strict"

        failed = self.run_configurator(
            "--install",
            settings=invalid_settings,
            environment=environment,
        )
        self.assertEqual(failed.returncode, 1)
        self.assertNotIn("UnicodeEncodeError", failed.stderr)
        self.assertIn("坏 � 🙂", failed.stderr)


    def _load_shared(self):
        from sulde.loader import load_module
        return load_module(ROOT / "scripts" / "kb" / "claude_statusline.py", name="claude_statusline")

    def test_inherits_sulde_home_and_claude_config_dir(self) -> None:
        sulde_home = self.root / "Neutral Sulde"
        kb_home = sulde_home / "data" / "kb"
        claude_dir = self.root / "Claude Config"
        venv_py = kb_home / ("venv/Scripts/python.exe" if os.name == "nt" else "venv/bin/python")
        launcher = sulde_home / "bin" / "sulde-statusline.py"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("placeholder", encoding="utf-8")
        if os.name != "nt":
            venv_py.chmod(0o755)
        launcher.parent.mkdir(parents=True)
        launcher.write_text('print("ok")\n', encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in {"SULDE_KB_HOME", "SULDE_CLAUDE_SETTINGS", "SULDE_LAUNCHER_HOME"}}
        env["SULDE_HOME"] = str(sulde_home)
        env["CLAUDE_CONFIG_DIR"] = str(claude_dir)
        installed = subprocess.run(
            [sys.executable, "-B", str(CONFIGURATOR), "--install"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        settings_file = claude_dir / "settings.json"
        self.assertTrue(settings_file.is_file())
        parsed = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertIn(str(venv_py.resolve()), parsed["statusLine"]["command"])
        self.assertIn(str(launcher.resolve()), parsed["statusLine"]["command"])

    def test_is_sulde_status_line_rejects_injection_and_roundtrips_quotes(self) -> None:
        cs = self._load_shared()
        posix_py = Path('/opt/kb home/a$b`c"d/venv/bin/python3.13')
        posix_launcher = Path('/opt/kb home/a$b`c"d/bin/sulde-statusline.py')
        posix_cmd = f"{cs.quote_path(posix_py, os_name='posix')} {cs.quote_path(posix_launcher, os_name='posix')}"
        self.assertTrue(cs.is_sulde_status_line({"type": "command", "command": posix_cmd}, os_name="posix"))
        self.assertTrue(cs.is_sulde_status_line({"type": "command", "command": posix_cmd + " --statusline"}, os_name="posix"))
        self.assertTrue(cs.is_sulde_status_line({"type": "command", "command": cs.quote_path(posix_launcher, os_name="posix")}, os_name="posix"))
        self.assertTrue(cs.is_sulde_status_line({"type": "command", "command": cs.quote_path(posix_launcher, os_name="posix") + " --statusline"}, os_name="posix"))

        win_py = Path('X' ":\\KB Home & O'Brien\\venv\\Scripts\\pythonw.exe")
        win_launcher = Path('X' ":\\KB Home & O'Brien\\bin\\sulde-statusline.py")
        win_cmd = f"{cs.quote_path(win_py, os_name='nt')} {cs.quote_path(win_launcher, os_name='nt')}"
        self.assertTrue(cs.is_sulde_status_line({"type": "command", "command": win_cmd}, os_name="nt"))
        self.assertTrue(cs.is_sulde_status_line({"type": "command", "command": win_cmd + " --statusline"}, os_name="nt"))

        rejected = (
            {"type": "other", "command": "/opt/sulde/bin/sulde-statusline.py"},
            {"type": "command", "command": 'python3 "/opt/sulde/bin/sulde-statusline.py" && id'},
            {"type": "command", "command": 'echo pwn; "/opt/sulde/bin/sulde-statusline.py"'},
            {"type": "command", "command": '"/opt/sulde/bin/sulde-statusline.py" | cat'},
            {"type": "command", "command": 'python3 "$(id)/bin/sulde-statusline.py"'},
            {"type": "command", "command": 'python3 "`id`/bin/sulde-statusline.py"'},
            {"type": "command", "command": 'bash "/opt/sulde/bin/sulde-statusline.py"'},
            {"type": "command", "command": 'python3 -c "import os" "/opt/sulde/bin/sulde-statusline.py"'},
            {"type": "command", "command": 'python3 "/opt/sulde/bin/sulde-statusline.py" --unexpected'},
            {"type": "command", "command": 'python3 "/opt/sulde/bin/other.py"'},
        )
        for value in rejected:
            with self.subTest(value=value):
                self.assertFalse(cs.is_sulde_status_line(value))

    def test_symlink_or_junction_ancestor_and_dangling_backup_guards(self) -> None:
        cs = self._load_shared()
        real_dir = self.root / "real-claude"
        real_dir.mkdir()
        real_settings = real_dir / "settings.json"
        real_settings.write_text('{"theme":"dark"}\n', encoding="utf-8")
        link_dir = self.root / "linked-claude"
        os.symlink(real_dir, link_dir, target_is_directory=True)
        linked_settings = link_dir / "settings.json"
        with self.assertRaisesRegex(cs.ConfigError, "symlink or reparse"):
            cs.assert_safe_settings_path(linked_settings)
        inspected = cs.inspect_statusline(linked_settings, self.kb_home)
        self.assertEqual(inspected["status"], "settings_unsafe")
        self.assertTrue(inspected["needs_attention"])
        refused = self.run_configurator("--install", settings=linked_settings)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("symlink or reparse", refused.stderr)

        # Direct symlink target file is also refused before resolve().
        direct_link = self.root / "direct-settings-link.json"
        os.symlink(real_settings, direct_link)
        self.assertEqual(cs.inspect_statusline(direct_link, self.kb_home)["status"], "settings_unsafe")

        # Dangling symlink at generated backup name is skipped by lexists and untouched by prune.
        self.write_settings({"theme": "dark"})
        fake_bak = self.settings.with_name(f"{self.settings.name}.20260101T000000.000000Z.bak")
        os.symlink(self.root / "does-not-exist", fake_bak)
        self.assertTrue(os.path.lexists(fake_bak))
        self.assertFalse(fake_bak.exists())
        cs.prune_generated_backups(self.settings, limit=1)
        self.assertTrue(os.path.lexists(fake_bak))
        self.assertEqual(self.run_configurator("--install").returncode, 0)
        self.assertTrue(os.path.lexists(fake_bak))

    def test_inspect_json_full_state_machine_and_observer_isolation(self) -> None:
        cs = self._load_shared()

        def run_inspect(*extra: str, env: dict[str, str] | None = None) -> dict[str, object]:
            proc = self.run_configurator("--inspect", "--json", *extra, python_path=Path(sys.executable), environment=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        plugins_json = self.settings.parent / "plugins" / "installed_plugins.json"
        plugins_json.parent.mkdir(parents=True)
        plugins_json.write_text(json.dumps({"plugins": {"sulde-cc@sulde": [{"version": "0.9.0"}]}}), encoding="utf-8")
        missing = run_inspect()
        self.assertEqual(missing["schema"], cs.SCHEMA)
        self.assertEqual(missing["status"], "settings_missing")
        self.assertFalse(missing["needs_attention"])
        self.assertTrue(missing["claude_plugin_installed"])

        self.settings.write_text("{broken", encoding="utf-8")
        invalid = run_inspect()
        self.assertEqual(invalid["status"], "settings_invalid")
        self.assertTrue(invalid["needs_attention"])

        self.write_settings({"theme": "dark"})
        absent = run_inspect()
        self.assertEqual(absent["status"], "absent")
        self.assertFalse(absent["needs_attention"])
        self.assertFalse(absent["is_sulde_managed"])

        self.write_settings({"statusLine": {"type": "command", "command": "custom-bar"}})
        custom = run_inspect()
        self.assertEqual(custom["status"], "custom_preserved")
        self.assertFalse(custom["needs_attention"])
        self.assertFalse(custom["is_sulde_managed"])

        stale_launcher = self.root / "Legacy" / "bin" / "sulde-statusline.py"
        self.write_settings({"statusLine": {"type": "command", "command": f'"{sys.executable}" "{stale_launcher}"'}})
        stale = run_inspect()
        self.assertEqual(stale["status"], "stale_sulde_path")
        self.assertTrue(stale["needs_attention"])
        self.assertTrue(stale["is_sulde_managed"])
        self.assertIn("configure-statusline.py", str(stale["repair_command"]))

        self.write_checked_launcher()
        self.assertEqual(self.run_configurator("--install", python_path=Path(sys.executable)).returncode, 0)
        healthy = run_inspect()
        self.assertEqual(healthy["status"], "healthy")
        self.assertFalse(healthy["needs_attention"])
        self.assertFalse(healthy["probe_executed"])
        healthy_probed = run_inspect("--probe")
        self.assertEqual(healthy_probed["status"], "healthy")
        self.assertTrue(healthy_probed["probe_executed"])
        self.write_checked_launcher(probe={"healthy": False, "launcher": "sulde-statusline.py"})
        probe_failed = run_inspect("--probe")
        self.assertEqual(probe_failed["status"], "probe_failed")
        self.assertTrue(probe_failed["needs_attention"])

        self.launcher.unlink()
        runtime_missing = run_inspect()
        self.assertEqual(runtime_missing["status"], "runtime_missing")
        self.assertFalse(runtime_missing["needs_attention"])
        self.assertTrue(runtime_missing["is_sulde_managed"])

        isolated_env = {k: v for k, v in os.environ.items() if k not in {"SULDE_CLAUDE_SETTINGS", "CLAUDE_CONFIG_DIR"}}
        isolated_env["SULDE_TEST_MODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-B", str(CONFIGURATOR), "--inspect", "--json", "--observer-isolated", "--kb-home", str(self.kb_home)],
            env=isolated_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        unobserved = json.loads(proc.stdout)
        self.assertEqual(unobserved["status"], "unobserved_isolated_home")
        self.assertFalse(unobserved["needs_attention"])
        self.assertIsNone(unobserved["settings_path"])


@unittest.skipUnless(BASH.is_file(), "requires bash")
class BootstrapStatusLineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.kb_home = self.root / "Bootstrap KB Home"
        self.settings = self.root / "Fake Claude Home" / "settings.json"
        self.modules = self.root / "modules"
        self.kb_home.mkdir()
        self.settings.parent.mkdir()
        self.modules.mkdir()
        for module in ("jieba", "cryptography", "yaml"):
            (self.modules / f"{module}.py").write_text("", encoding="utf-8")
        fastembed = self.modules / "fastembed"
        cross_encoder = fastembed / "rerank" / "cross_encoder"
        cross_encoder.mkdir(parents=True)
        (fastembed / "__init__.py").write_text(
            "class TextEmbedding:\n"
            "    def __init__(self, *args, **kwargs): pass\n",
            encoding="utf-8",
        )
        (fastembed / "rerank" / "__init__.py").write_text("", encoding="utf-8")
        (cross_encoder / "__init__.py").write_text(
            "class TextCrossEncoder:\n"
            "    def __init__(self, *args, **kwargs): pass\n",
            encoding="utf-8",
        )
        (self.kb_home / "kb.db").touch()
        (self.kb_home / "memory.db").touch()

    def bootstrap_env(self) -> dict[str, str]:
        environment = os.environ.copy()
        environment["SULDE_KB_HOME"] = to_msys_path(self.kb_home)
        environment["SULDE_CLAUDE_SETTINGS"] = str(self.settings)
        environment["SULDE_HOST_PROVIDER"] = "claude"
        environment["PYTHONPATH"] = str(self.modules)
        return environment

    def run_bootstrap(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(BASH), to_msys_path(BOOTSTRAP), *arguments],
            env=self.bootstrap_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )

    def test_bootstrap_dry_run_reports_plan_without_side_effects(self) -> None:
        shutil.rmtree(self.kb_home)
        result = self.run_bootstrap("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Merge Sulde statusLine", result.stdout)
        self.assertIn("settings write executed in dry-run mode", result.stdout)
        self.assertFalse(self.kb_home.exists())
        self.assertFalse(self.settings.exists())

    def test_bootstrap_wires_config_and_launcher_always_degrades_cleanly(self) -> None:
        original = {"model": "opus", "hooks": {"Stop": [{"command": "keep"}]}}
        self.settings.write_text(json.dumps(original), encoding="utf-8")
        result = self.run_bootstrap()
        self.assertEqual(result.returncode, 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")
        self.assertIn("statusLine:        已自动接线", result.stdout)
        self.assertIn("statusLine check OK", result.stdout)
        configured = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual({key: configured[key] for key in original}, original)

        if os.name == "nt":
            venv_python = self.kb_home / "venv" / "Scripts" / "python.exe"
        else:
            venv_python = self.kb_home / "venv" / "bin" / "python"
        launcher = self.kb_home / "bin" / "sulde-statusline.py"
        target = self.root / "fake-status.py"
        environment = os.environ.copy()
        environment["SULDE_STATUS_SCRIPT"] = str(target)

        cases = (
            ('print("normal output")\n', "normal output"),
            ('print("bad"); raise SystemExit(7)\n', "bad"),
            ("pass\n", "sulde 🔴(状态脚本无输出)"),
            ('import time; time.sleep(2)\n', "sulde 🔴(状态脚本异常)"),
        )
        for source, expected in cases:
            with self.subTest(source=source):
                target.write_text(source, encoding="utf-8")
                started = __import__("time").perf_counter()
                launched = subprocess.run(
                    [str(venv_python), str(launcher)],
                    env=environment,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=4,
                    check=False,
                )
                elapsed = __import__("time").perf_counter() - started
                self.assertEqual(launched.returncode, 0, launched.stderr)
                self.assertEqual(launched.stdout.strip(), expected)
                if "sleep" in source:
                    self.assertLess(elapsed, 1.8)

        conflicting = {**original, "statusLine": {"type": "command", "command": "other"}}
        self.settings.write_text(json.dumps(conflicting), encoding="utf-8")
        rerun = self.run_bootstrap()
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertIn("warning: statusLine 自动接线失败", rerun.stderr)
        self.assertIn("statusLine:        需手工处理", rerun.stdout)
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), conflicting)

    def test_codex_bootstrap_never_touches_claude_settings(self) -> None:
        original = {"model": "opus", "hooks": {"Stop": [{"command": "keep"}]}}
        self.settings.write_text(json.dumps(original), encoding="utf-8")
        result = self.run_bootstrap("--host", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), original)
        self.assertIn("host provider:     codex", result.stdout)
        self.assertIn("不使用 Claude Code settings.json", result.stdout)

    def test_generated_launcher_forces_child_utf8_under_cp936_locale(self) -> None:
        bootstrapped = self.run_bootstrap()
        self.assertEqual(
            bootstrapped.returncode,
            0,
            f"stdout:\n{bootstrapped.stdout}\nstderr:\n{bootstrapped.stderr}",
        )
        if os.name == "nt":
            venv_python = self.kb_home / "venv" / "Scripts" / "python.exe"
        else:
            venv_python = self.kb_home / "venv" / "bin" / "python"
        launcher = self.kb_home / "bin" / "sulde-statusline.py"

        payload = (
            b"\x1b[33m\xe5\xbe\x85\xe5\xb5\x8c "
            b"\xe6\x94\xb6\xe5\x89\xb2 \xe2\x97\x8f\x1b[0m\n"
        )
        target = self.root / "utf8-status.py"
        target.write_text(
            "print('\\x1b[33m待嵌 收割 ●\\x1b[0m')\n",
            encoding="utf-8",
        )
        environment = os.environ.copy()
        environment["SULDE_STATUS_SCRIPT"] = str(target)
        environment["PYTHONIOENCODING"] = "cp936:strict"

        launched = subprocess.run(
            [str(venv_python), str(launcher)],
            env=environment,
            capture_output=True,
            timeout=4,
            check=False,
        )
        self.assertEqual(launched.returncode, 0, launched.stderr)
        self.assertEqual(launched.stdout, payload)
        self.assertIn(bytes.fromhex("e5 be 85 e5 b5 8c"), launched.stdout)
        self.assertIn(bytes.fromhex("e6 94 b6 e5 89 b2"), launched.stdout)
        self.assertNotIn(bytes.fromhex("ef bf bd"), launched.stdout)

    def test_launchers_only_claude_migrates_only_stale_sulde_silently(self) -> None:
        # First bootstrap so a real venv exists in self.kb_home.
        initial = self.run_bootstrap()
        self.assertEqual(initial.returncode, 0, initial.stderr)

        # 1. Stale Sulde-managed path -> migrated cleanly with no raw JSON on stdout.
        stale_launcher = self.root / "Old Legacy KB" / "bin" / "sulde-statusline.py"
        self.settings.write_text(
            json.dumps({"theme": "dark", "statusLine": {"type": "command", "command": f'"{sys.executable}" "{stale_launcher}"'}}),
            encoding="utf-8",
        )
        migrated = self.run_bootstrap("--launchers-only", "--host", "claude")
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        self.assertNotIn('"schema"', migrated.stdout)
        self.assertIn("已迁移至当前稳定启动器", migrated.stdout)
        updated = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertIn(str((self.kb_home / "bin" / "sulde-statusline.py").resolve()), updated["statusLine"]["command"])
        self.assertEqual(updated["theme"], "dark")

        # 2. Absent statusLine -> zero writes, exit 0.
        absent_bytes = json.dumps({"theme": "dark"}).encode("utf-8")
        self.settings.write_bytes(absent_bytes)
        absent_run = self.run_bootstrap("--launchers-only", "--host", "claude")
        self.assertEqual(absent_run.returncode, 0, absent_run.stderr)
        self.assertNotIn('"schema"', absent_run.stdout)
        self.assertEqual(self.settings.read_bytes(), absent_bytes)

        # 3. Custom non-Sulde statusLine -> preserved with warning, exit 0.
        custom_bytes = json.dumps({"statusLine": {"type": "command", "command": "my-custom-status"}}).encode("utf-8")
        self.settings.write_bytes(custom_bytes)
        custom_run = self.run_bootstrap("--launchers-only", "--host", "claude")
        self.assertEqual(custom_run.returncode, 0, custom_run.stderr)
        self.assertIn("warning:", custom_run.stderr)
        self.assertEqual(self.settings.read_bytes(), custom_bytes)

        # 4. Codex --launchers-only never touches Claude settings even when stale.
        stale_bytes = json.dumps({"statusLine": {"type": "command", "command": f'"{sys.executable}" "{stale_launcher}"'}}).encode("utf-8")
        self.settings.write_bytes(stale_bytes)
        codex_run = self.run_bootstrap("--launchers-only", "--host", "codex")
        self.assertEqual(codex_run.returncode, 0, codex_run.stderr)
        self.assertEqual(self.settings.read_bytes(), stale_bytes)


if __name__ == "__main__":
    unittest.main()
