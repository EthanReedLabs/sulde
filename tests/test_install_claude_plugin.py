"""Deterministic tests for scripts/release/install_claude_plugin.py."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import venv

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = load_module(
    ROOT / "scripts" / "release" / "install_claude_plugin.py",
    name="sulde_test_install_claude_plugin",
)
LAUNCHER_CONTRACT = load_module(
    ROOT / "scripts" / "kb" / "launcher_contract.py",
    name="sulde_test_launcher_contract_for_claude",
)
STAGE_PLUGIN = load_module(
    ROOT / "scripts" / "release" / "stage_plugin.py",
    name="sulde_test_stage_plugin_for_claude",
)
CLAUDE_STATUSLINE = load_module(
    ROOT / "scripts" / "kb" / "claude_statusline.py",
    name="sulde_test_claude_statusline_for_claude",
)
MOCK_CLAUDE = "mock-claude"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class MockClaudeHarness:
    """Deterministic mock `claude` CLI + runner shim (zero live host touches)."""

    def __init__(
        self,
        *,
        staged_template: Path,
        plugins_dir: Path,
        settings_path: Path,
        env: dict[str, str],
        version: str,
        real_smoke: bool = False,
    ) -> None:
        self.staged_template = staged_template
        self.plugins_dir = plugins_dir
        self.settings_path = settings_path
        self.env = env
        self.version = version
        self.real_smoke = real_smoke
        self.calls: list[tuple[str, ...]] = []
        self.smoke_cases: list[tuple[str, dict, dict]] = []
        self.snapshot_cmds: list[tuple[str, ...]] = []
        self.check_cmds: list[tuple[str, ...]] = []
        self.fail_on: dict[str, str] = {}
        self.smoke_override: dict[str, tuple[int, str, str]] = {}
        self.bad_install_location: str | None = None
        self.omit_install_location: bool = False
        self.bad_install_path: Path | None = None
        self.bad_cache_version: str | None = None
        self.mutate_settings_on_plugin_install: bool = False
        self.stage_mutation_text: str | None = None

    def _read_registry(self, name: str) -> dict:
        path = self.plugins_dir / name
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    def _write_registry(self, name: str, data: dict) -> None:
        _write_json(self.plugins_dir / name, data)

    def _handle_stage(self, command: tuple[str, ...]) -> object:
        out = Path(command[command.index("--output") + 1])
        shutil.copytree(self.staged_template, out, dirs_exist_ok=True)
        if self.stage_mutation_text is not None:
            (out / "CANON.md").write_text(self.stage_mutation_text, encoding="utf-8")
        return INSTALLER.CommandResult(command, 0, '{"status": "staged"}', "")

    def _handle_hook(self, command: tuple[str, ...], input_text: str | None, environment: dict | None, cwd: Path | None) -> object:
        script_name = command[-1]
        payload = json.loads(input_text or "{}")
        label = payload.get("hook_event_name", "")
        self.smoke_cases.append((script_name, payload, dict(environment or {})))
        for key in (f"{label}:{script_name}", label, script_name):
            if key in self.smoke_override:
                rc, out, err = self.smoke_override[key]
                return INSTALLER.CommandResult(command, rc, out, err)
        if self.real_smoke:
            return INSTALLER.run_command(command, input_text=input_text, environment=environment, cwd=cwd, timeout=20.0, check=False)
        return INSTALLER.CommandResult(command, 0, "", "")

    def _handle_marketplace(self, command: tuple[str, ...], action: str) -> object:
        if action in self.fail_on:
            raise INSTALLER.InstallError(self.fail_on[action])
        known = self._read_registry("known_marketplaces.json")
        if action == "marketplace:remove":
            known.pop(command[4], None)
            self._write_registry("known_marketplaces.json", known)
            return INSTALLER.CommandResult(command, 0, "removed", "")
        if action == "marketplace:add":
            target = command[4]
            is_dir = Path(target).is_dir()
            source = {"source": "directory", "path": target} if is_dir else {"source": "github", "repo": target}
            entry: dict = {"source": source}
            if not self.omit_install_location:
                entry["installLocation"] = self.bad_install_location or target
            known[INSTALLER.MARKETPLACE_NAME] = entry
            self._write_registry("known_marketplaces.json", known)
            return INSTALLER.CommandResult(command, 0, "added", "")
        if action == "marketplace:update":
            if INSTALLER.MARKETPLACE_NAME not in known:
                raise INSTALLER.InstallError("marketplace missing for update")
            return INSTALLER.CommandResult(command, 0, "updated", "")
        raise AssertionError(f"unexpected marketplace action: {command}")

    def _handle_plugin_install(self, command: tuple[str, ...]) -> object:
        if "plugin:install" in self.fail_on:
            raise INSTALLER.InstallError(self.fail_on["plugin:install"])
        scope = command[command.index("--scope") + 1] if "--scope" in command else "user"
        known = self._read_registry("known_marketplaces.json")
        market = known.get(INSTALLER.MARKETPLACE_NAME) or {}
        src = market.get("source")
        src_path = src.get("path") if isinstance(src, dict) else (src if isinstance(src, str) else None)
        cache_dir = self.bad_install_path or (self.plugins_dir / "cache" / INSTALLER.MARKETPLACE_NAME / INSTALLER.PLUGIN_NAME / self.version)
        if self.bad_install_path is None:
            if cache_dir.exists():
                shutil.rmtree(cache_dir)
            if src_path and Path(src_path).is_dir():
                shutil.copytree(Path(src_path), cache_dir)
            else:
                shutil.copytree(self.staged_template, cache_dir)
            if self.bad_cache_version is not None:
                desc = cache_dir / ".claude-plugin" / "plugin.json"
                data = json.loads(desc.read_text(encoding="utf-8"))
                data["version"] = self.bad_cache_version
                _write_json(desc, data)
        installed = self._read_registry("installed_plugins.json")
        installed.setdefault("plugins", {})[INSTALLER.PLUGIN_SELECTOR] = [
            {"version": self.version, "installPath": str(cache_dir), "scope": scope}
        ]
        self._write_registry("installed_plugins.json", installed)
        if self.mutate_settings_on_plugin_install:
            cur = json.loads(self.settings_path.read_text(encoding="utf-8")) if self.settings_path.is_file() else {}
            cur.setdefault("enabledPlugins", {})[INSTALLER.PLUGIN_SELECTOR] = True
            _write_json(self.settings_path, cur)
        return INSTALLER.CommandResult(command, 0, "installed", "")

    def _handle_claude(self, command: tuple[str, ...], check: bool) -> object:
        sub = command[1:]
        if sub[:2] == ("plugin", "validate"):
            if "plugin:validate" in self.fail_on:
                raise INSTALLER.InstallError(self.fail_on["plugin:validate"])
            return INSTALLER.CommandResult(command, 0, "valid", "")
        if sub[:2] == ("plugin", "marketplace"):
            return self._handle_marketplace(command, f"marketplace:{sub[2]}")
        if sub[:2] == ("plugin", "install"):
            return self._handle_plugin_install(command)
        if sub[:2] == ("plugin", "update"):
            if "plugin:update" in self.fail_on:
                return INSTALLER.CommandResult(command, 1, "", self.fail_on["plugin:update"])
            return self._handle_plugin_install(command)
        if sub[:2] == ("plugin", "uninstall"):
            installed = self._read_registry("installed_plugins.json")
            if isinstance(installed.get("plugins"), dict):
                installed["plugins"].pop(INSTALLER.PLUGIN_SELECTOR, None)
                self._write_registry("installed_plugins.json", installed)
            return INSTALLER.CommandResult(command, 0, "uninstalled", "")
        raise AssertionError(f"unexpected claude command: {command}")

    def __call__(
        self, command, *, input_text=None, environment=None, cwd=None, timeout=120.0, check=True,
    ) -> object:
        cmd = tuple(str(part) for part in command)
        self.calls.append(cmd)
        if cmd[0] == MOCK_CLAUDE:
            return self._handle_claude(cmd, check)
        if len(cmd) >= 3 and Path(cmd[2]).name == "stage_plugin.py":
            return self._handle_stage(cmd)
        if len(cmd) >= 3 and Path(cmd[2]).name == "run_hook.py":
            return self._handle_hook(cmd, input_text, environment, cwd)
        if len(cmd) >= 3 and Path(cmd[2]).name == "configure-statusline.py":
            if "--check" in cmd:
                self.check_cmds.append(cmd)
                if "statusline:check" in self.fail_on:
                    raise INSTALLER.InstallError(self.fail_on["statusline:check"])
            if "--install" in cmd and "statusline:install" in self.fail_on:
                raise INSTALLER.InstallError(self.fail_on["statusline:install"])
        if len(cmd) >= 3 and Path(cmd[2]).name == "sulde-status.py":
            self.snapshot_cmds.append(cmd)
        run_env = {**self.env, **(environment or {})}
        return INSTALLER.run_command(cmd, input_text=input_text, environment=run_env, cwd=cwd, timeout=timeout, check=check)


class InstallClaudePluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._class_tmp = tempfile.TemporaryDirectory(prefix="sulde-claude-inst-cls-")
        cls.class_base = Path(cls._class_tmp.name).resolve()
        cls.version = INSTALLER.claude_plugin_version(ROOT)
        cls.staged_template = cls.class_base / "staged-claude-template"
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "release" / "stage_plugin.py"),
             "--target", "claude", "--output", str(cls.staged_template)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90, check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"stage_plugin failed: {proc.stdout}\n{proc.stderr}")
        # Ensure newly added claude_statusline.py is present even before git add/commit.
        shutil.copy2(ROOT / "scripts" / "kb" / "claude_statusline.py", cls.staged_template / "scripts" / "kb" / "claude_statusline.py")
        cls.venv_template = cls.class_base / "venv-template"
        venv.create(cls.venv_template, with_pip=False, symlinks=(os.name != "nt"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls._class_tmp.cleanup()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sulde-claude-inst-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "home"
        self.sulde_home = self.home / ".sulde"
        self.kb_home = self.sulde_home / "data" / "kb"
        self.codex_home = self.home / ".codex"
        self.claude_dir = self.home / ".claude"
        self.plugins_dir = self.claude_dir / "plugins"
        self.settings_path = self.claude_dir / "settings.json"
        self.artifact_root = self.sulde_home / "artifacts" / "sulde-test-claude" / "claude"
        for directory in (self.home, self.kb_home, self.codex_home, self.plugins_dir):
            directory.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.venv_template, self.kb_home / "venv")
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "CODEX_HOME": str(self.codex_home),
            "SULDE_CLAUDE_PROJECTS_HOME": str(self.claude_dir / "projects"),
            "SULDE_CLAUDE_SETTINGS": str(self.settings_path),
            "SULDE_NOTIFY": "off",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for key in ("SULDE_RUNTIME_ROOT", "SULDE_LAUNCHER_HOME", "CLAUDE_CONFIG_DIR", "SULDE_TEST_MODE", "PYTHONPATH"):
            self.env.pop(key, None)
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _harness(self, *, real_smoke: bool = False) -> MockClaudeHarness:
        return MockClaudeHarness(
            staged_template=self.staged_template, plugins_dir=self.plugins_dir,
            settings_path=self.settings_path, env=self.env, version=self.version, real_smoke=real_smoke,
        )

    def _init_kb_db(self) -> None:
        conn = sqlite3.connect(str(self.kb_home / "kb.db"))
        conn.close()

    def _setup_codex_seal(self) -> tuple[Path, str]:
        codex_plugin = self.codex_home / "plugins" / "cache" / "sulde-local" / "sulde" / "0.2.5+codex.test"
        codex_runtime = codex_plugin / "runtime"
        shutil.copytree(self.staged_template, codex_runtime)
        shutil.copytree(ROOT / "integrations" / "codex" / "plugins" / "sulde" / ".codex-plugin", codex_plugin / ".codex-plugin")
        shutil.copytree(ROOT / "integrations" / "codex" / "plugins" / "sulde" / "scripts", codex_plugin / "scripts")
        tree_sha = LAUNCHER_CONTRACT.runtime_tree_digest(codex_runtime)
        codex_version = "0.2.5+codex.test"
        codex_generation = f"{codex_version}:{tree_sha}"
        _write_json(codex_plugin / ".codex-plugin" / "generation.json", {
            "schema": LAUNCHER_CONTRACT.DELIVERY_GENERATION_SCHEMA,
            "schema_version": 1,
            "provider": "codex",
            "plugin_version": codex_version,
            "generation": codex_generation,
            "runtime_tree_sha256": tree_sha,
        })
        _write_json(self.kb_home / LAUNCHER_CONTRACT.DEPLOYMENT_GENERATION_NAME, {
            "provider": "codex",
            "status": "installed_degraded",
            "generation": codex_generation,
            "runtime_root": str(codex_runtime),
            "runtime_tree_sha256": tree_sha,
        })
        LAUNCHER_CONTRACT.install_launchers(self.kb_home, codex_runtime, environment=self.env)
        return codex_runtime, codex_generation

    def _seed_prior_marketplace(self, source: dict, install_location: str, scope: str = "project") -> Path:
        prior_cache = self.plugins_dir / "cache" / "sulde" / "sulde-cc" / "0.8.0"
        if not prior_cache.exists():
            shutil.copytree(self.staged_template, prior_cache)
        _write_json(self.plugins_dir / "known_marketplaces.json", {
            INSTALLER.MARKETPLACE_NAME: {"source": source, "installLocation": install_location}
        })
        _write_json(self.plugins_dir / "installed_plugins.json", {
            "plugins": {INSTALLER.PLUGIN_SELECTOR: [{"version": "0.8.0", "installPath": str(prior_cache), "scope": scope}]}
        })
        return prior_cache

    def test_dry_run_makes_zero_writes_and_reports_plan(self) -> None:
        buf, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", buf), mock.patch("sys.stderr", err):
            rc = INSTALLER.main([
                "--dry-run", "--json", "--artifact-root", str(self.artifact_root),
                "--kb-home", str(self.kb_home), "--settings", str(self.settings_path),
            ])
            bad_rc = INSTALLER.main(["--dry-run", "--backup-limit", "-1"])
        self.assertEqual(rc, 0)
        self.assertEqual(bad_rc, 2)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["status"], "dry-run")
        self.assertEqual(report["writes"], 0)
        self.assertEqual(report["plugin_version"], self.version)
        self.assertFalse(report["dual_host_launcher_plan"]["codex_sealed"])
        self.assertEqual(report["claude_statusline"]["status"], "settings_missing")
        self.assertFalse(self.artifact_root.exists())
        self.assertFalse(self.settings_path.exists())
        self.assertFalse((self.sulde_home / "bin").exists())

    def test_immutable_artifact_conflict_rejected_and_identical_reused(self) -> None:
        self.artifact_root.mkdir(parents=True)
        (self.artifact_root / "CONFLICT.txt").write_text("existing immutable content\n", encoding="utf-8")
        harness = self._harness()
        with self.assertRaisesRegex(INSTALLER.InstallError, "immutable artifact root already exists"):
            INSTALLER.install(
                artifact_root=self.artifact_root, kb_home=self.kb_home,
                settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness,
            )
        self.assertEqual((self.artifact_root / "CONFLICT.txt").read_text(encoding="utf-8"), "existing immutable content\n")
        self.assertEqual([p.name for p in self.artifact_root.parent.iterdir()], [self.artifact_root.name])
        self.assertFalse(any(cmd[0] == MOCK_CLAUDE and "marketplace" in cmd for cmd in harness.calls))

        # Identical existing artifact is reused cleanly (after pre-publish smoke).
        shutil.rmtree(self.artifact_root)
        shutil.copytree(self.staged_template, self.artifact_root)
        harness2 = self._harness()
        result = INSTALLER.install(
            artifact_root=self.artifact_root, kb_home=self.kb_home,
            settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness2,
        )
        self.assertEqual(result["status"], "installed_verified")
        self.assertEqual(result["artifact_action"], "reused_identical")
        self.assertEqual(len(harness2.smoke_cases), 9)

    def test_prepublish_8_hook_smoke_real_pass_and_failure_leaves_zero_artifact_or_host_writes(self) -> None:
        # 1) Failure in pre-publish smoke (nonzero exit, forbidden marker, and veto key).
        for case_key, override in (
            ("PostToolUseFailure:post_tool_use.py", (1, "", "hook crashed")),
            ("PreToolUse:pre_tool_use.py", (0, "", "Traceback (most recent call last): boom")),
            ("Stop:stop.py", (0, '{"decision": "block"}', "")),
        ):
            with self.subTest(case_key=case_key):
                art = self.sulde_home / "artifacts" / f"fail-{case_key.replace(':', '-')}" / "claude"
                harness = self._harness()
                harness.smoke_override[case_key] = override
                with self.assertRaisesRegex(INSTALLER.InstallError, "pre-publish hook smoke"):
                    INSTALLER.install(
                        artifact_root=art, kb_home=self.kb_home,
                        settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness,
                    )
                self.assertFalse(art.exists())
                self.assertEqual(list(art.parent.iterdir()), [])
                self.assertFalse(self.settings_path.exists())
                self.assertFalse((self.sulde_home / "bin").exists())
                self.assertFalse(any(cmd[0] == MOCK_CLAUDE and "marketplace" in cmd for cmd in harness.calls))

        # 2) Real 8-hook smoke (all 9 cases) executes cleanly with SULDE_NOTIFY=off before os.replace.
        harness_real = self._harness(real_smoke=True)
        result = INSTALLER.install(
            artifact_root=self.artifact_root, kb_home=self.kb_home,
            settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness_real,
        )
        self.assertEqual(result["status"], "installed_verified")
        self.assertEqual(result["hook_smoke"]["status"], "passed")
        self.assertEqual(len(result["hook_smoke"]["cases"]), 9)
        self.assertEqual(
            {script for script, _payload, _env in harness_real.smoke_cases},
            {"pre_tool_use.py", "post_tool_use.py", "user_prompt_submit.py", "canon_inject.py",
             "session_start.py", "pre_compact.py", "notification.py", "stop.py"},
        )
        self.assertTrue(all(env.get("SULDE_NOTIFY") == "off" for _s, _p, env in harness_real.smoke_cases))

    def test_rollback_preserves_directory_and_remote_marketplace_prior_scope_and_raw_settings_bytes(self) -> None:
        raw_settings = b'{\n  "model":   "claude-sonnet",\n  "customSpacing": [1,  2]\n}\n'
        old_market = self.base / "prior-marketplace-dir"
        shutil.copytree(self.staged_template, old_market)
        cases = (
            ("directory-settings-fail", {"source": "directory", "path": str(old_market)}, str(old_market), "project", str(old_market), "statusline:check"),
            ("github-settings-fail", {"source": "github", "repo": "acme/sulde-marketplace"}, str(self.plugins_dir / "marketplaces" / "sulde"), "local", "acme/sulde-marketplace", "statusline:check"),
            ("directory-plugin-fail", {"source": "directory", "path": str(old_market)}, str(old_market), "project", str(old_market), "plugin:install"),
            ("github-marketplace-fail", {"source": "github", "repo": "acme/sulde-marketplace"}, str(self.plugins_dir / "marketplaces" / "sulde"), "local", "acme/sulde-marketplace", "marketplace:add"),
        )
        for label, source_desc, install_loc, prior_scope, expected_add_target, fail_stage in cases:
            with self.subTest(case=label):
                self.settings_path.write_bytes(raw_settings)
                self._seed_prior_marketplace(source_desc, install_loc, scope=prior_scope)
                harness = self._harness()
                harness.mutate_settings_on_plugin_install = True
                # Fail only the first occurrence of marketplace:add / plugin:install so rollback calls succeed.
                if fail_stage in {"marketplace:add", "plugin:install"}:
                    orig_call = harness.__call__
                    tripped = {"done": False}
                    def _fail_once(cmd, *a, _orig=orig_call, _stage=fail_stage, _t=tripped, **kw):
                        is_match = (
                            (_stage == "marketplace:add" and tuple(cmd[:4]) == (MOCK_CLAUDE, "plugin", "marketplace", "add"))
                            or (_stage == "plugin:install" and tuple(cmd[:3]) == (MOCK_CLAUDE, "plugin", "install"))
                        )
                        if is_match and not _t["done"]:
                            _t["done"] = True
                            harness.calls.append(tuple(str(p) for p in cmd))
                            raise INSTALLER.InstallError(f"simulated {_stage} failure")
                        return _orig(cmd, *a, **kw)
                    runner_fn = _fail_once
                else:
                    harness.fail_on[fail_stage] = f"simulated {fail_stage} failure"
                    runner_fn = harness
                art = self.sulde_home / "artifacts" / f"rb-{label}" / "claude"
                with self.assertRaises(INSTALLER.InstallError) as ctx:
                    INSTALLER.install(
                        artifact_root=art, kb_home=self.kb_home,
                        settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=runner_fn,
                    )
                self.assertEqual(ctx.exception.report["rollback_status"], "rolled_back")
                self.assertEqual(ctx.exception.report["rollback_errors"], [])
                self.assertEqual(self.settings_path.read_bytes(), raw_settings)
                self.assertIn((MOCK_CLAUDE, "plugin", "marketplace", "add", expected_add_target), harness.calls)
                self.assertIn((MOCK_CLAUDE, "plugin", "install", INSTALLER.PLUGIN_SELECTOR, "--scope", prior_scope), harness.calls)
                restored_known = json.loads((self.plugins_dir / "known_marketplaces.json").read_text(encoding="utf-8"))
                self.assertEqual(restored_known[INSTALLER.MARKETPLACE_NAME]["source"], source_desc)
                restored_plugins = json.loads((self.plugins_dir / "installed_plugins.json").read_text(encoding="utf-8"))
                self.assertEqual(restored_plugins["plugins"][INSTALLER.PLUGIN_SELECTOR][0]["scope"], prior_scope)

    def test_pure_claude_launcher_failure_rolls_back_original_launcher_bytes(self) -> None:
        bin_dir = self.sulde_home / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        orig_statusline = b"# prior custom launcher bytes\n"
        orig_manifest = b'{"schema": "old-manifest"}\n'
        (bin_dir / "sulde-statusline.py").write_bytes(orig_statusline)
        (bin_dir / LAUNCHER_CONTRACT.MANIFEST_NAME).write_bytes(orig_manifest)
        harness = self._harness()
        with mock.patch.object(
            INSTALLER.launcher_contract, "verify_installation",
            side_effect=[{"healthy": False, "issues": ["stale"]}, {"healthy": False, "issues": ["post-install verify failed"]}],
        ):
            with self.assertRaises(INSTALLER.InstallError) as ctx:
                INSTALLER.install(
                    artifact_root=self.artifact_root, kb_home=self.kb_home,
                    settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness,
                )
        self.assertEqual(ctx.exception.report["rollback_status"], "rolled_back")
        self.assertEqual(ctx.exception.report["rollback_errors"], [])
        self.assertEqual((bin_dir / "sulde-statusline.py").read_bytes(), orig_statusline)
        self.assertEqual((bin_dir / LAUNCHER_CONTRACT.MANIFEST_NAME).read_bytes(), orig_manifest)
        self.assertFalse((bin_dir / "kb-index").exists())

    def test_registry_install_location_and_install_path_verification_fails_closed(self) -> None:
        raw_settings = b'{"keep": true}\n'
        old_market = self.base / "prior-reg-dir"
        shutil.copytree(self.staged_template, old_market)
        bad_dir = self.base / "wrong-location"
        bad_dir.mkdir()
        cases = (
            ("missing_installLocation", {"omit_install_location": True}, "missing installLocation"),
            ("wrong_installLocation", {"bad_install_location": str(bad_dir)}, "installLocation mismatch"),
            ("unreadable_installPath", {"bad_install_path": bad_dir}, "installPath or hooks/run_hook.py is unreadable"),
            ("wrong_cache_version", {"bad_cache_version": "0.0.1-wrong"}, "plugin.json version mismatch"),
        )
        for label, opts, pattern in cases:
            with self.subTest(case=label):
                self.settings_path.write_bytes(raw_settings)
                self._seed_prior_marketplace({"source": "directory", "path": str(old_market)}, str(old_market), scope="user")
                harness = self._harness()
                for attr, val in opts.items():
                    setattr(harness, attr, val)
                art = self.sulde_home / "artifacts" / f"reg-{label}" / "claude"
                with self.assertRaisesRegex(INSTALLER.InstallError, pattern) as ctx:
                    INSTALLER.install(
                        artifact_root=art, kb_home=self.kb_home,
                        settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness,
                    )
                self.assertEqual(ctx.exception.report["rollback_status"], "rolled_back")
                self.assertEqual(self.settings_path.read_bytes(), raw_settings)

    def test_dual_host_reuses_codex_seal_and_refreshes_snapshot_from_codex_sealed_root(self) -> None:
        codex_runtime, codex_generation = self._setup_codex_seal()
        self._init_kb_db()
        bin_dir = self.sulde_home / "bin"
        before_manifest = (bin_dir / LAUNCHER_CONTRACT.MANIFEST_NAME).read_bytes()
        before_launcher = (bin_dir / "sulde-statusline.py").read_bytes()
        harness = self._harness()
        result = INSTALLER.install(
            artifact_root=self.artifact_root, kb_home=self.kb_home,
            settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness,
        )
        self.assertEqual(result["status"], "installed_verified")
        self.assertEqual(result["launchers_action"], "reused_codex_sealed")
        self.assertEqual((bin_dir / LAUNCHER_CONTRACT.MANIFEST_NAME).read_bytes(), before_manifest)
        self.assertEqual((bin_dir / "sulde-statusline.py").read_bytes(), before_launcher)
        parity = result["claude_runtime_parity"]
        self.assertTrue(parity["probe_healthy"])
        self.assertEqual(parity["claude_artifact_tree_sha256"], result["artifact_tree_sha256"])
        self.assertEqual(Path(parity["codex_sealed_source_root"]).resolve(), codex_runtime.resolve())
        self.assertEqual(parity["codex_sealed_generation"], codex_generation)
        snap = result["snapshot_refresh"]
        self.assertTrue(snap["attempted"])
        self.assertEqual(Path(snap["runtime_root"]).resolve(), codex_runtime.resolve())
        self.assertTrue(harness.snapshot_cmds)
        self.assertEqual(Path(harness.snapshot_cmds[0][2]).resolve(), (codex_runtime / "scripts" / "kb" / "sulde-status.py").resolve())

    def test_broken_codex_seal_fails_closed_before_any_host_or_artifact_mutation(self) -> None:
        self._setup_codex_seal()
        (self.sulde_home / "bin" / "sulde-statusline.py").write_text("raise SystemExit('broken seal')\n", encoding="utf-8")
        raw_settings = b'{"untouched": true}\n'
        self.settings_path.write_bytes(raw_settings)
        harness = self._harness()
        with self.assertRaisesRegex(INSTALLER.InstallError, "install_codex_plugin.py") as ctx:
            INSTALLER.install(
                artifact_root=self.artifact_root, kb_home=self.kb_home,
                settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness,
            )
        self.assertEqual(ctx.exception.report["rollback_status"], "not_needed")
        self.assertFalse(self.artifact_root.exists())
        self.assertFalse(any(cmd[0] == MOCK_CLAUDE for cmd in harness.calls))
        self.assertEqual(self.settings_path.read_bytes(), raw_settings)

    def test_claude_only_install_migrates_legacy_statusline_and_verifies_probe(self) -> None:
        self._init_kb_db()
        legacy_cmd = (
            f'"{self.home / ".claude/plugins/data/sulde-cc/kb/venv/Scripts/python.exe"}" '
            f'"{self.home / ".claude/plugins/data/sulde-cc/kb/bin/sulde-statusline.py"}"'
        )
        _write_json(self.settings_path, {
            "model": "claude-opus",
            "statusLine": {"type": "command", "command": legacy_cmd},
        })
        harness = self._harness()
        result = INSTALLER.install(
            artifact_root=self.artifact_root, kb_home=self.kb_home,
            settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness,
        )
        self.assertEqual(result["status"], "installed_verified")
        self.assertEqual(result["launchers_action"], "installed_claude")
        self.assertIsNone(result["claude_runtime_parity"])
        self.assertEqual(result["statusline"]["action"], "migrated")
        self.assertEqual(result["statusline"]["before"]["status"], "stale_sulde_path")
        self.assertEqual(result["statusline"]["after"]["status"], "healthy")
        self.assertTrue(harness.check_cmds, "configure-statusline --check must run after migration")
        updated = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["model"], "claude-opus")
        self.assertEqual(updated["statusLine"]["command"], result["statusline"]["after"]["expected_command"])
        self.assertEqual(Path(result["snapshot_refresh"]["runtime_root"]).resolve(), self.artifact_root.resolve())
        verified = LAUNCHER_CONTRACT.verify_installation(self.kb_home, expected_source_root=self.artifact_root, environment=self.env)
        self.assertTrue(verified["healthy"], verified["issues"])

    def test_custom_non_sulde_statusline_is_preserved_untouched(self) -> None:
        raw_settings = b'{\n  "statusLine": {\n    "type": "command",\n    "command": "my-custom-statusline --theme solarized"\n  }\n}\n'
        self.settings_path.write_bytes(raw_settings)
        harness = self._harness()
        result = INSTALLER.install(
            artifact_root=self.artifact_root, kb_home=self.kb_home,
            settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness,
        )
        self.assertEqual(result["status"], "installed_verified")
        self.assertEqual(result["statusline"]["action"], "custom_preserved")
        self.assertEqual(self.settings_path.read_bytes(), raw_settings)

    def test_oversized_settings_fails_closed_before_staging_or_mutation(self) -> None:
        self.settings_path.write_bytes(b" " * (CLAUDE_STATUSLINE.MAX_SETTINGS_BYTES + 1))
        harness = self._harness()
        with self.assertRaisesRegex(INSTALLER.InstallError, "cannot read settings.json safely"):
            INSTALLER.install(
                artifact_root=self.artifact_root, kb_home=self.kb_home,
                settings_path=self.settings_path, claude=MOCK_CLAUDE, runner=harness,
            )
        self.assertFalse(self.artifact_root.exists())
        self.assertEqual(harness.calls, [])


if __name__ == "__main__":
    unittest.main()
