"""Tests for AGY plugin staging, installer, tri-host seal, and configure-global."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
STAGE_PLUGIN = load_module(ROOT / "scripts" / "release" / "stage_plugin.py", name="sulde_test_agy_stage_plugin")
INSTALL_AGY = load_module(ROOT / "scripts" / "release" / "install_agy_plugin.py", name="sulde_test_install_agy")
COMMON = INSTALL_AGY.common
INSTALL_CLAUDE = load_module(ROOT / "scripts" / "release" / "install_claude_plugin.py", name="sulde_test_install_claude_for_agy")
CONFIGURE_GLOBAL = load_module(ROOT / "scripts" / "kb" / "configure-global.py", name="sulde_test_configure_global")


def _create_dir_link(target: Path, link_path: Path) -> None:
    try:
        os.symlink(target, link_path, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi  # type: ignore[import-not-found]
        _winapi.CreateJunction(str(target), str(link_path))


class AgyStageAndInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-agy-install-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.sulde_home = self.root / "sulde"
        self.kb_home = self.sulde_home / "data" / "kb"
        self.home.mkdir(parents=True)
        self.kb_home.mkdir(parents=True)

    def test_stage_agy_windows_and_posix_layout_and_1level_skills(self) -> None:
        for plat in ("windows", "posix"):
            out = self.root / f"staged-{plat}"
            STAGE_PLUGIN.stage_agy(ROOT, out, plat)
            plugin_dir = out / "plugins" / "sulde"
            self.assertTrue((plugin_dir / "plugin.json").is_file())
            pjson = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            self.assertTrue(pjson.get("version"))
            self.assertEqual(pjson.get("logo"), "assets/logo.svg")
            self.assertNotIn("hooks", pjson)
            self.assertTrue((plugin_dir / "assets" / "logo.svg").is_file())
            self.assertTrue((plugin_dir / "scripts" / "_hook_observer.py").is_file())

            hjson = json.loads((plugin_dir / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("sulde", hjson)
            self.assertNotIn("hooks", hjson)
            self.assertNotIn("PreToolUse", hjson["sulde"])

            self.assertTrue((plugin_dir / "mcp_config.json").is_file())
            rules_file = plugin_dir / "rules" / "AGENTS.md"
            self.assertTrue(rules_file.is_file())
            self.assertLessEqual(len(rules_file.read_bytes()), 24_000)
            self.assertTrue((plugin_dir / ".antigravity-plugin" / "generation.json").is_file())

            # Every skill MUST be flattened to 1-level skills/<name>/SKILL.md
            skill_mds = list((plugin_dir / "skills").rglob("SKILL.md"))
            self.assertGreaterEqual(len(skill_mds), 20)
            for smd in skill_mds:
                rel_parts = smd.relative_to(plugin_dir / "skills").parts
                self.assertEqual(len(rel_parts), 2, f"nested skill not flattened: {rel_parts}")

        # Live strict validation when `agy` binary is present on PATH
        agy_bin = shutil.which("agy")
        if agy_bin:
            win_plugin = self.root / "staged-windows" / "plugins" / "sulde"
            proc = subprocess.run(
                [agy_bin, "plugin", "validate", str(win_plugin), "--strict", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
            )
            self.assertEqual(proc.returncode, 0, f"agy validate failed: {proc.stdout}\n{proc.stderr}")
            val_json = json.loads(proc.stdout)
            for key in ("errors", "warnings", "notes", "issues", "diagnostics"):
                if isinstance(val_json.get(key), list):
                    self.assertEqual(val_json[key], [], f"unexpected agy validate {key}: {val_json}")
                elif isinstance(val_json.get(key), int):
                    self.assertEqual(val_json[key], 0, f"unexpected agy validate {key}: {val_json}")

    def test_install_agy_dry_run_and_isolated_install_without_touching_settings_json(self) -> None:
        settings_json = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        settings_json.parent.mkdir(parents=True)
        sentinel = '{"do_not_touch": true}\n'
        settings_json.write_text(sentinel, encoding="utf-8")

        env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_TEST_MODE": "1",
        }
        dry = INSTALL_AGY.install_agy(
            artifact_root=self.sulde_home / "artifacts" / "agy-dry",
            kb_home=self.kb_home,
            dry_run=True,
            environment=env,
            source_root=ROOT,
        )
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(settings_json.read_text(encoding="utf-8"), sentinel)
        self.assertFalse((self.home / ".gemini" / "config" / "plugins" / "sulde").exists())

        def fake_runner(cmd, **kw):
            if "install" in cmd and "plugin" in cmd:
                src_plugin = Path(cmd[-1])
                dst = self.home / ".gemini" / "config" / "plugins" / "sulde"
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(src_plugin, dst)
            return subprocess.CompletedProcess(cmd, 0, "installed", "")

        with mock.patch.dict(os.environ, env, clear=False):
            res = INSTALL_AGY.install_agy(
                artifact_root=self.sulde_home / "artifacts" / "agy-live",
                kb_home=self.kb_home,
                agy_exe="mock-agy",
                environment=env,
                runner=fake_runner,
                source_root=ROOT,
            )
            self.assertEqual(res["status"], "installed")
            self.assertEqual(res["install_mode"], "agy_cli")
            self.assertEqual(settings_json.read_text(encoding="utf-8"), sentinel)
            self.assertTrue((self.home / ".gemini" / "config" / "plugins" / "sulde" / "plugin.json").is_file())
            self.assertFalse((self.kb_home / "deployment-generation.json").exists())

            # Verify Claude installer detects and reuses healthy AGY seal
            seal = INSTALL_CLAUDE._detect_codex_seal(self.kb_home)
        self.assertFalse(seal["codex_sealed"])
        self.assertTrue(seal["agy_sealed"])
        self.assertEqual(seal["sealed_provider"], "agy")

    def test_configure_global_agy_signed_markers_tamper_backup_and_check_templates(self) -> None:
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "SULDE_PLUGIN_ROOT": str(ROOT)}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(CONFIGURE_GLOBAL.main(["--check-templates"]), 0)

            agy_md = self.home / ".gemini" / "GEMINI.md"
            rc = CONFIGURE_GLOBAL.main(["--install", "--target", "agy", "--agy-md", str(agy_md)])
            self.assertEqual(rc, 0)
            text = agy_md.read_text(encoding="utf-8")
            self.assertIn("<!-- sulde:rules:begin sha256=", text)
            self.assertIn("<!-- sulde:rules:end -->", text)
            self.assertLessEqual(len(text.encode("utf-8")), 24_000)

            # Tamper inside signed block -> --dry-run MUST NOT write .bak; non-force install refuses & saves .bak; --force restores
            tampered = text.replace("CANON 法典", "TAMPERED_CANON", 1)
            self.assertNotEqual(tampered, text)
            agy_md.write_text(tampered, encoding="utf-8")
            rc_dry = CONFIGURE_GLOBAL.main(
                ["--install", "--dry-run", "--target", "agy", "--agy-md", str(agy_md)]
            )
            self.assertEqual(rc_dry, 1)
            self.assertEqual(list(agy_md.parent.glob("*.bak*")), [])

            rc_refuse = CONFIGURE_GLOBAL.main(["--install", "--target", "agy", "--agy-md", str(agy_md)])
            self.assertEqual(rc_refuse, 1)
            self.assertTrue(list(agy_md.parent.glob("*.bak*")))

            rc_fix = CONFIGURE_GLOBAL.main(["--install", "--force", "--target", "agy", "--agy-md", str(agy_md)])
            self.assertEqual(rc_fix, 0)
            self.assertIn("CANON 法典", agy_md.read_text(encoding="utf-8"))

    def test_restore_snapshot_survives_winerror_32_on_rmtree_without_emptying_target(self) -> None:
        target = self.home / ".gemini" / "config" / "plugins" / "sulde"
        (target / "runtime" / "sub").mkdir(parents=True)
        (target / "plugin.json").write_text('{"name":"sulde","version":"0.9.1"}\n', encoding="utf-8")
        (target / "runtime" / "CANON.md").write_text("original canon\n", encoding="utf-8")
        (target / "runtime" / "sub" / "keep.txt").write_text("keep-me\n", encoding="utf-8")
        before_digest = COMMON.tree_digest(target)

        outside = self.root / "outside_protected"
        outside.mkdir()
        precious = outside / "precious.txt"
        precious.write_text("do-not-delete\n", encoding="utf-8")

        backup_root = self.root / "rollback-backup"
        records = COMMON.snapshot_paths({"plugin": target}, backup_root)

        # Simulate a destructive failed upgrade leaving stale files and a directory link inside target.
        (target / "plugin.json").write_text('{"name":"sulde","version":"broken"}\n', encoding="utf-8")
        (target / "runtime" / "sub" / "keep.txt").unlink()
        (target / "stale_dir").mkdir()
        (target / "stale_dir" / "junk.txt").write_text("stale\n", encoding="utf-8")
        _create_dir_link(outside, target / "linked_outside")

        real_rmtree = shutil.rmtree

        def win32_locked_root_rmtree(path, *args, **kwargs):
            if Path(path).resolve() == target.resolve():
                # Mimic Windows shutil.rmtree: removes regular files, then fails rmdir(target) with WinError 32.
                (target / "plugin.json").unlink(missing_ok=True)
                raise PermissionError(
                    13,
                    "[WinError 32] The process cannot access the file because it is being used by another process",
                )
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.object(COMMON.shutil, "rmtree", side_effect=win32_locked_root_rmtree):
            COMMON.restore_snapshot(records)

        self.assertTrue(target.is_dir())
        self.assertEqual(COMMON.tree_digest(target), before_digest)
        self.assertEqual((target / "runtime" / "sub" / "keep.txt").read_text(encoding="utf-8"), "keep-me\n")
        self.assertFalse((target / "stale_dir").exists())
        self.assertFalse(os.path.lexists(target / "linked_outside"))
        self.assertTrue(precious.is_file())
        self.assertEqual(precious.read_text(encoding="utf-8"), "do-not-delete\n")

    def test_install_agy_in_place_sync_on_winerror_32_and_fail_closed_on_other_error(self) -> None:
        installed_plugin = self.home / ".gemini" / "config" / "plugins" / "sulde"
        (installed_plugin / "runtime").mkdir(parents=True)
        (installed_plugin / "plugin.json").write_text('{"name":"sulde","version":"0.9.1"}\n', encoding="utf-8")
        (installed_plugin / "stale.txt").write_text("stale-old-file\n", encoding="utf-8")
        (installed_plugin / "runtime" / "obsolete.txt").write_text("obsolete\n", encoding="utf-8")
        env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_TEST_MODE": "1",
        }

        def win32_in_use_runner(cmd, **kw):
            # Simulate agy CLI partially emptying plugins/sulde before hitting WinError 32 on root dir.
            (installed_plugin / "plugin.json").unlink(missing_ok=True)
            return subprocess.CompletedProcess(
                cmd,
                1,
                "",
                "OSError: [WinError 32] The process cannot access the file because it is being used by another process",
            )

        res = INSTALL_AGY.install_agy(
            artifact_root=self.sulde_home / "artifacts" / "agy-win32",
            platform="windows",
            kb_home=self.kb_home,
            agy_exe="mock-agy",
            skip_launchers=True,
            environment=env,
            runner=win32_in_use_runner,
            source_root=ROOT,
        )
        self.assertEqual(res["status"], "installed")
        self.assertEqual(res["install_mode"], "in_place_sync")
        staged_plugin = Path(res["staged_plugin"])
        self.assertEqual(res["runtime_tree_sha256"], COMMON.tree_digest(staged_plugin / "runtime"))
        self.assertEqual(res["runtime_tree_sha256"], COMMON.tree_digest(installed_plugin / "runtime"))
        self.assertEqual(len(res["runtime_sha256"]), 64)
        self.assertEqual(len(res["contract_sha256"]), 64)
        self.assertFalse((installed_plugin / "stale.txt").exists())
        self.assertFalse((installed_plugin / "runtime" / "obsolete.txt").exists())
        installed_manifest = json.loads((installed_plugin / "plugin.json").read_text(encoding="utf-8"))
        staged_manifest = json.loads((staged_plugin / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(installed_manifest["version"], staged_manifest["version"])

        # Genuine non-WinError-32 install failure MUST fail closed and restore snapshot (never empty target).
        before_failed_upgrade = COMMON.tree_digest(installed_plugin)

        def failing_non_lock_runner(cmd, **kw):
            (installed_plugin / "plugin.json").unlink(missing_ok=True)
            return subprocess.CompletedProcess(cmd, 1, "", "fatal: manifest signature invalid")

        with self.assertRaises(INSTALL_AGY.AgyInstallError):
            INSTALL_AGY.install_agy(
                artifact_root=self.sulde_home / "artifacts" / "agy-fail-closed",
                kb_home=self.kb_home,
                agy_exe="mock-agy",
                skip_launchers=True,
                environment=env,
                runner=failing_non_lock_runner,
                source_root=ROOT,
            )
        self.assertTrue((installed_plugin / "plugin.json").is_file())
        self.assertEqual(COMMON.tree_digest(installed_plugin), before_failed_upgrade)

        # Fresh install hitting WinError 32 MUST fail closed (no prior registration to sync into).
        fresh_home = self.root / "fresh-home"
        fresh_home.mkdir()
        fresh_env = {**env, "HOME": str(fresh_home), "USERPROFILE": str(fresh_home)}

        def fresh_win32_runner(cmd, **kw):
            (fresh_home / ".gemini" / "config" / "plugins" / "sulde").mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 1, "", "[WinError 32] being used by another process")

        with self.assertRaises(INSTALL_AGY.AgyInstallError):
            INSTALL_AGY.install_agy(
                artifact_root=self.sulde_home / "artifacts" / "agy-fresh-fail",
                platform="windows",
                kb_home=self.kb_home,
                agy_exe="mock-agy",
                skip_launchers=True,
                environment=fresh_env,
                runner=fresh_win32_runner,
                source_root=ROOT,
            )

        # POSIX EPIPE ('Broken pipe (os error 32)') MUST NOT trigger Windows in-place sync; must fail closed.
        before_posix_fail = COMMON.tree_digest(installed_plugin)

        def posix_epipe_runner(cmd, **kw):
            (installed_plugin / "plugin.json").unlink(missing_ok=True)
            return subprocess.CompletedProcess(cmd, 1, "", "Broken pipe (os error 32)")

        with self.assertRaises(INSTALL_AGY.AgyInstallError):
            INSTALL_AGY.install_agy(
                artifact_root=self.sulde_home / "artifacts" / "agy-posix-epipe",
                platform="posix",
                kb_home=self.kb_home,
                agy_exe="mock-agy",
                skip_launchers=True,
                environment=env,
                runner=posix_epipe_runner,
                source_root=ROOT,
            )
        self.assertTrue((installed_plugin / "plugin.json").is_file())
        self.assertEqual(COMMON.tree_digest(installed_plugin), before_posix_fail)

    def test_sync_directory_in_place_refuses_reparse_target(self) -> None:
        src = self.root / "sync-src"
        src.mkdir()
        (src / "a.txt").write_text("new\n", encoding="utf-8")
        outside = self.root / "sync-outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("intact\n", encoding="utf-8")
        link_target = self.root / "sync-link"
        _create_dir_link(outside, link_target)

        with self.assertRaises(ValueError):
            COMMON.sync_directory_in_place(src, link_target)
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "intact\n")
        self.assertFalse((outside / "a.txt").exists())

        # Symlinks nested under __pycache__ or .git inside source MUST also be inspected and rejected.
        for hidden_dir in ("__pycache__", ".git"):
            bad_src = self.root / f"bad-src-{hidden_dir.strip('_')}"
            (bad_src / hidden_dir).mkdir(parents=True)
            _create_dir_link(outside, bad_src / hidden_dir / "escape_link")
            dst = self.root / f"dst-{hidden_dir.strip('_')}"
            dst.mkdir()
            with self.assertRaises(ValueError):
                COMMON.sync_directory_in_place(bad_src, dst)
            self.assertFalse((dst / hidden_dir / "escape_link").exists())

        # Exercise non-symlink _unlink_reparse_entry branches (directory rmdir + regular file fallback).
        empty_dir = self.root / "non-symlink-dir"
        empty_dir.mkdir()
        COMMON._unlink_reparse_entry(empty_dir)
        self.assertFalse(os.path.lexists(empty_dir))
        plain_file = self.root / "non-symlink-file.txt"
        plain_file.write_text("x", encoding="utf-8")
        COMMON._unlink_reparse_entry(plain_file)
        self.assertFalse(os.path.lexists(plain_file))

        # Intermediate symlink ancestor (.gemini/config/plugins -> outside) MUST be rejected pre-install.
        sym_home = self.root / "sym-ancestor-home"
        (sym_home / ".gemini" / "config").mkdir(parents=True)
        _create_dir_link(outside, sym_home / ".gemini" / "config" / "plugins")
        sym_env = {
            **os.environ,
            "HOME": str(sym_home),
            "USERPROFILE": str(sym_home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_TEST_MODE": "1",
        }
        with self.assertRaisesRegex(INSTALL_AGY.AgyInstallError, "symlink or reparse"):
            INSTALL_AGY.install_agy(
                artifact_root=self.sulde_home / "artifacts" / "agy-sym-ancestor",
                platform="windows",
                kb_home=self.kb_home,
                dry_run=True,
                skip_launchers=True,
                environment=sym_env,
                source_root=ROOT,
            )

    def test_install_agy_parity_failure_triggers_hardened_rollback(self) -> None:
        installed_plugin = self.home / ".gemini" / "config" / "plugins" / "sulde"
        (installed_plugin / "runtime").mkdir(parents=True)
        (installed_plugin / "plugin.json").write_text('{"name":"sulde","version":"0.9.1"}\n', encoding="utf-8")
        (installed_plugin / "runtime" / "keep.txt").write_text("before-upgrade\n", encoding="utf-8")
        before_digest = COMMON.tree_digest(installed_plugin)
        env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_TEST_MODE": "1",
        }

        def win32_runner(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, "", "[WinError 32] 另一个程序正在使用此文件")

        real_rmtree = shutil.rmtree

        def locked_root_rmtree(path, *args, **kwargs):
            if Path(path).resolve() == installed_plugin.resolve():
                (installed_plugin / "plugin.json").unlink(missing_ok=True)
                raise PermissionError(13, "[WinError 32] locked root")
            return real_rmtree(path, *args, **kwargs)

        with (
            mock.patch.object(INSTALL_AGY, "_verify_dual_root_parity", side_effect=INSTALL_AGY.AgyInstallError("parity mismatch")),
            mock.patch.object(COMMON.shutil, "rmtree", side_effect=locked_root_rmtree),
            self.assertRaisesRegex(INSTALL_AGY.AgyInstallError, "parity mismatch"),
        ):
            INSTALL_AGY.install_agy(
                artifact_root=self.sulde_home / "artifacts" / "agy-parity-rb",
                platform="windows",
                kb_home=self.kb_home,
                agy_exe="mock-agy",
                skip_launchers=True,
                environment=env,
                runner=win32_runner,
                source_root=ROOT,
            )

        self.assertTrue((installed_plugin / "plugin.json").is_file())
        self.assertEqual((installed_plugin / "runtime" / "keep.txt").read_text(encoding="utf-8"), "before-upgrade\n")
        self.assertEqual(COMMON.tree_digest(installed_plugin), before_digest)

    def test_post_commit_status_snapshot_refresh_guards_fail_soft_and_publishes(self) -> None:
        # 1) SULDE_TEST_MODE=1 skips cleanly without running sulde-status.py.
        skipped_test = COMMON.refresh_status_snapshot(
            self.kb_home, ROOT, environment={"SULDE_TEST_MODE": "1"},
        )
        self.assertFalse(skipped_test["attempted"])
        self.assertEqual(skipped_test["reason"], "test_mode_skipped")

        # 2) Missing kb.db skips cleanly without spawning subprocess.
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in {
                "SULDE_TEST_MODE", "SULDE_RUNTIME_ROOT", "SULDE_HOST_SESSION_ID",
                "CODEX_THREAD_ID", "CLAUDE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
            }
        }
        clean_env.update({
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
        })
        skipped_db = COMMON.refresh_status_snapshot(self.kb_home, ROOT, environment=clean_env)
        self.assertFalse(skipped_db["attempted"])
        self.assertEqual(skipped_db["reason"], "kb_db_missing")

        # 3) Real post-commit publish writes projections/sulde-statusline-v1.json in isolated kb_home.
        (self.kb_home / "kb.db").write_bytes(b"")
        published = COMMON.refresh_status_snapshot(self.kb_home, ROOT, environment=clean_env)
        self.assertTrue(published["attempted"])
        self.assertTrue(published["published"])
        snap_path = self.kb_home / "projections" / "sulde-statusline-v1.json"
        self.assertTrue(snap_path.is_file())
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["schema"], "sulde-statusline-snapshot-v1")
        self.assertTrue(snap.get("generated_at"))

        # 4) All interactive/session/generation/provider env vars are stripped before calling sulde-status.py.
        captured_envs: list[dict[str, str]] = []

        def capture_runner(cmd, **kw):
            captured_envs.append(dict(kw["env"]))
            return subprocess.CompletedProcess(cmd, 0, '{"statusline_snapshot_published": true}', "")

        polluted_env = {
            **clean_env,
            "SULDE_RUNTIME_ROOT": str(self.root / "old-runtime"),
            "SULDE_RUNTIME_GENERATION": "0.9.1:" + "a" * 64,
            "SULDE_HOST_SESSION_ID": "sess-old",
            "CODEX_THREAD_ID": "thread-old",
            "CLAUDE_SESSION_ID": "claude-old",
            "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-old",
            "AGY_CONVERSATION_ID": "agy-short-old",
            "SULDE_WORKSPACE_ROOT": str(self.root / "ws"),
            "SULDE_HOST_PROVIDER": "agy",
            "SULDE_LLM_PROVIDER": "agy",
            "SULDE_AGENT_PROVIDER": "agy",
        }
        stripped_res = COMMON.refresh_status_snapshot(
            self.kb_home, ROOT, environment=polluted_env, runner=capture_runner,
        )
        self.assertTrue(stripped_res["attempted"])
        self.assertTrue(stripped_res["published"])
        self.assertEqual(len(captured_envs), 1)
        for key in COMMON._SNAPSHOT_STRIPPED_ENV_KEYS:
            self.assertNotIn(key, captured_envs[0], f"env var {key} was not stripped")

        # 5) Subprocess failure AND pre-check OSError/RuntimeError are strictly fail-soft.
        def failing_runner(*_args, **_kwargs):
            raise OSError("status unavailable")

        failed = COMMON.refresh_status_snapshot(
            self.kb_home, ROOT, environment=clean_env, runner=failing_runner,
        )
        self.assertTrue(failed["attempted"])
        self.assertFalse(failed["published"])
        self.assertIn("OSError", failed["error"])

        with mock.patch.object(COMMON, "is_reparse_or_symlink", side_effect=OSError("stat permission denied")):
            pre_failed = COMMON.refresh_status_snapshot(self.kb_home, ROOT, environment=clean_env)
        self.assertFalse(pre_failed["attempted"])
        self.assertFalse(pre_failed["published"])
        self.assertIn("OSError", pre_failed["error"])

        # 6) Dry-run install_agy never calls snapshot refresh; real commit calls it post-rollback-block.
        test_env = {**clean_env, "SULDE_TEST_MODE": "1"}
        with mock.patch.object(COMMON, "refresh_status_snapshot", side_effect=AssertionError("dry-run called refresh")):
            dry = INSTALL_AGY.install_agy(
                artifact_root=self.sulde_home / "artifacts" / "agy-dry-snap",
                kb_home=self.kb_home,
                dry_run=True,
                skip_launchers=True,
                environment=test_env,
                source_root=ROOT,
            )
            self.assertEqual(dry["status"], "dry_run")
            self.assertNotIn("snapshot_refresh", dry)

        def fake_install_runner(cmd, **kw):
            src_plugin = Path(cmd[-1])
            dst = self.home / ".gemini" / "config" / "plugins" / "sulde"
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src_plugin, dst)
            return subprocess.CompletedProcess(cmd, 0, "installed", "")

        with mock.patch.object(
            COMMON,
            "refresh_status_snapshot",
            return_value={"attempted": True, "published": False, "error": "simulated"},
        ) as refresh_mock:
            installed = INSTALL_AGY.install_agy(
                artifact_root=self.sulde_home / "artifacts" / "agy-post-snap",
                kb_home=self.kb_home,
                agy_exe="mock-agy",
                skip_launchers=True,
                environment=test_env,
                runner=fake_install_runner,
                source_root=ROOT,
            )
        self.assertEqual(installed["status"], "installed")
        self.assertEqual(refresh_mock.call_count, 1)
        self.assertFalse(installed["snapshot_refresh"]["published"])
        self.assertTrue((self.home / ".gemini" / "config" / "plugins" / "sulde" / "plugin.json").is_file())

    def test_install_agy_cli_json_stdout_is_pure_json_and_stage_cli_default_preserved(self) -> None:
        env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_TEST_MODE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        installer = ROOT / "scripts" / "release" / "install_agy_plugin.py"
        # 1) Auto-staging (no --artifact-root) with --json must emit 100% pure JSON.
        proc = subprocess.run(
            [sys.executable, "-B", str(installer), "--dry-run", "--skip-launchers", "--kb-home", str(self.kb_home), "--json"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "dry_run")
        self.assertEqual(payload["provider"], "agy")
        auto_stage_root = Path(payload["staged_plugin"]).parents[1]
        if auto_stage_root.is_dir():
            shutil.rmtree(auto_stage_root, ignore_errors=True)

        # 2) Un-staged --artifact-root with --json must also emit 100% pure JSON.
        unstaged = self.root / "unstaged-cli-json"
        proc2 = subprocess.run(
            [sys.executable, "-B", str(installer), "--dry-run", "--skip-launchers", "--artifact-root", str(unstaged), "--kb-home", str(self.kb_home), "--json"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        payload2 = json.loads(proc2.stdout)
        self.assertEqual(payload2["status"], "dry_run")

        # 3) stage_plugin.py default CLI output still prints the summary; --quiet suppresses it.
        stage_cli = ROOT / "scripts" / "release" / "stage_plugin.py"
        plat = "windows" if os.name == "nt" else "posix"
        out_default = self.root / "stage-cli-default"
        proc3 = subprocess.run(
            [sys.executable, "-B", str(stage_cli), "--target", "agy", "--platform", plat, "--output", str(out_default)],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        )
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        self.assertIn("staged ", proc3.stdout)
        out_quiet = self.root / "stage-cli-quiet"
        proc4 = subprocess.run(
            [sys.executable, "-B", str(stage_cli), "--target", "agy", "--platform", plat, "--output", str(out_quiet), "--quiet"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        )
        self.assertEqual(proc4.returncode, 0, proc4.stderr)
        self.assertEqual(proc4.stdout.strip(), "")

    def test_staged_agy_sulde_status_publishes_modern_life_snapshot(self) -> None:
        plat = "windows" if os.name == "nt" else "posix"
        staged_root = self.root / "staged-agy-status"
        STAGE_PLUGIN.stage_agy(ROOT, staged_root, plat, quiet=True)
        staged_runtime = staged_root / "plugins" / "sulde" / "runtime"
        (self.kb_home / "kb.db").write_bytes(b"")
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in {
                "SULDE_TEST_MODE", "SULDE_RUNTIME_ROOT", "SULDE_RUNTIME_GENERATION",
                "SULDE_HOST_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_SESSION_ID",
                "ANTIGRAVITY_CONVERSATION_ID", "AGY_CONVERSATION_ID",
                "SULDE_HOST_PROVIDER", "SULDE_LLM_PROVIDER", "SULDE_AGENT_PROVIDER",
            }
        }
        clean_env.update({
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_NOTIFY": "off",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        proc = subprocess.run(
            [sys.executable, "-B", str(staged_runtime / "scripts" / "kb" / "sulde-status.py"), "--home", str(self.kb_home), "--json"],
            env=clean_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr + proc.stdout)
        status = json.loads(proc.stdout)
        self.assertTrue(status.get("statusline_snapshot_published"))
        self.assertIn("hooks", status.get("health_domains", {}))
        self.assertNotEqual(status["health_domains"]["hooks"]["status"], "unavailable")

        snapshot_mod = load_module(ROOT / "scripts" / "kb" / "sulde_status_snapshot.py", name="sulde_test_agy_snap_read")
        raw_snap = json.loads((self.kb_home / "projections" / "sulde-statusline-v1.json").read_text(encoding="utf-8"))
        self.assertIsInstance(raw_snap.get("life"), dict)
        observed = snapshot_mod.read_snapshot(self.kb_home)
        self.assertEqual(observed["snapshot_status"], "fresh")
        self.assertFalse(observed["healthy"])
        self.assertEqual(observed["life"]["background_reasons"], ["life_state_missing"])
        self.assertNotIn("legacy_snapshot_without_life_scope", observed["life"]["background_reasons"])
        self.assertIn("life_generation_unobserved", observed["generation"]["reasons"])

    def test_skip_launchers_snapshot_refresh_uses_installed_agy_runtime_not_stale_codex(self) -> None:
        stale_codex = self.root / "stale-codex" / "sulde"
        stale_runtime = stale_codex / "runtime"
        (stale_codex / ".codex-plugin").mkdir(parents=True)
        stale_runtime.mkdir(parents=True)
        (stale_codex / ".codex-plugin" / "generation.json").write_text(
            json.dumps({"schema": "sulde-delivery-generation-v1", "schema_version": 1, "provider": "codex", "generation": "0.9.0:" + "c" * 64, "runtime_tree_sha256": "c" * 64}),
            encoding="utf-8",
        )
        (self.kb_home / "deployment-generation.json").write_text(
            json.dumps({"schema": "sulde-installed-deployment-generation-v1", "schema_version": 1, "provider": "codex", "status": "generation_verified", "runtime_root": str(stale_runtime), "runtime_tree_sha256": "c" * 64, "generation": "0.9.0:" + "c" * 64}),
            encoding="utf-8",
        )
        (self.sulde_home / "launcher-manifest.json").write_text(
            json.dumps({"provider": "codex", "source_root": str(stale_runtime), "generation": "0.9.0:" + "c" * 64}),
            encoding="utf-8",
        )

        installed_runtime = self.home / ".gemini" / "config" / "plugins" / "sulde" / "runtime"
        self.assertEqual(
            INSTALL_AGY._snapshot_runtime_root(self.kb_home, {"action": "skipped"}, installed_runtime),
            installed_runtime,
        )
        self.assertEqual(
            INSTALL_AGY._snapshot_runtime_root(
                self.kb_home,
                {"action": "reused_codex_sealed", "primary_provider": "codex", "source_root": str(stale_runtime)},
                installed_runtime,
            ),
            stale_runtime,
        )

        def fake_install_runner(cmd, **kw):
            src_plugin = Path(cmd[-1])
            dst = self.home / ".gemini" / "config" / "plugins" / "sulde"
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src_plugin, dst)
            return subprocess.CompletedProcess(cmd, 0, "installed", "")

        env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_TEST_MODE": "1",
        }
        with mock.patch.object(COMMON, "refresh_status_snapshot", return_value={"attempted": True, "published": True}) as refresh_mock:
            installed = INSTALL_AGY.install_agy(
                artifact_root=self.sulde_home / "artifacts" / "agy-skip-launcher-snap",
                kb_home=self.kb_home,
                agy_exe="mock-agy",
                skip_launchers=True,
                environment=env,
                runner=fake_install_runner,
                source_root=ROOT,
            )
        self.assertEqual(installed["status"], "installed")
        self.assertEqual(refresh_mock.call_count, 1)
        self.assertEqual(refresh_mock.call_args.args[1], installed_runtime)


if __name__ == "__main__":
    unittest.main()
