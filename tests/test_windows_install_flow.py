"""Windows locked main install/recovery flow, with external host services faked.

Real: artifact producer/validator, venv, launchers, global-rules publication,
private snapshots/journal/fence, scheduler controller, runner verification and
postconditions. Substitutes: Codex registry/config transport, native authority
observation, Hook/MCP smoke and Task Scheduler service. This is control-flow
evidence, NOT live host acceptance or real task registration. Outer install
preflight is real; automatic dependency bootstrap, home migration and hard
process-death/lock reclamation are outside this fixture. Upgrade fixtures use
version-distinct, independently sealed artifacts, not historical releases.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import unittest
import venv
from unittest import mock

from tests.test_codex_plugin_install import load_installer, ROOT
from tests.test_windows_scheduler_native import Transport, desired, SID
from tests.windows_task_fixture import authority
import codex_plugin_config as config_guard
import install_transaction_journal as journal
import windows_scheduler as scheduler
import windows_scheduler_install as controller


class Interrupted(BaseException):
    """Leave durable nonterminal authority without in-process compensation."""


@unittest.skipUnless(os.name == "nt", "actual Windows filesystem and interpreter")
class WindowsInstallFlowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sulde-win-flow-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.installer = load_installer()
        self.sulde = self.root / ".sulde"
        self.kb = self.sulde / "data/kb"
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir()
        self.artifact = self.root / "artifact"
        self.fake_codex = self.root / "codex-fixture.exe"
        self.fake_codex.write_bytes(b"non-executable host service fixture; never launch")
        self.leases = self.root / "leases"
        self.leases.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            "SULDE_HOME": str(self.sulde), "SULDE_KB_HOME": str(self.kb),
            "CODEX_HOME": str(self.codex_home), "SULDE_TEST_MODE": "1",
            "SULDE_LAUNCHAGENTS_DIR": str(self.root / "unused-launchagents"),
            "SULDE_ACTIVE_LEASES_DIRS": str(self.leases), "SULDE_GENERATION_SWITCH_POLICY": "block",
            "SULDE_INSTALL_FAILPOINT": "", "PYTHONDONTWRITEBYTECODE": "1",
            "SULDE_TEST_PREPARED_ARTIFACT": "", "SULDE_CANDIDATE_PYTHON": sys.executable,
            "USERPROFILE": str(self.root / "user-profile"),
        }))
        self.kb.mkdir(parents=True)
        venv.EnvBuilder(with_pip=False, system_site_packages=False).create(self.kb / "venv")
        # Reuse only the dependency already selected by the test interpreter.
        # The disposable venv installs nothing and writes no production path.
        import yaml
        (self.kb / "venv/Lib/site-packages/fixture-dependencies.pth").write_text(
            str(Path(yaml.__file__).resolve().parents[1]) + "\n", encoding="utf-8")
        self.python = self.kb / "venv/Scripts/python.exe"
        self.pythonw = self.python.with_name("pythonw.exe")
        helper_root = self.codex_home / "skills/.system/plugin-creator/scripts"
        helper_root.mkdir(parents=True)
        for name in ("validate_plugin.py", "update_plugin_cachebuster.py"):
            (helper_root / name).write_text("# fixture identity, not a native validator\n", encoding="utf-8")
        self.agents = self.codex_home / "AGENTS.md"
        self.original_agents = b"# User rules\nKeep user content.\n"
        self.agents.write_bytes(self.original_agents)
        self.config = self.codex_home / "config.toml"
        self.config_bytes = json.dumps({"plugins": {"sulde@sulde-local": {
            "enabled": True, "future_user_field": "preserve-中文"}}}).encode("utf-8")
        # JSON is only the fake native service's backing store, never parsed as
        # TOML by production code; it still exercises exact-byte continuity.
        self.config.write_bytes(self.config_bytes)
        test = self

        class ConfigClient:
            def __init__(self, codex):
                test.assertEqual(codex, str(test.fake_codex))
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return None
            def call(self, method, params):
                test.assertEqual(method, "config/read")
                return {"layers": [{"name": {"type": "user", "file": str(test.config)},
                    "version": "fixture-only", "config": json.loads(test.config.read_bytes())}]}

        self.enterContext(mock.patch.object(config_guard, "NativeClient", ConfigClient))
        self.marketplace = None
        self.installation = None
        self.commands = []
        self.boundaries = []
        self.fail_at = None
        self.allow_held_old_prune = False
        self.held_prune_observed = False
        self.failure_type = RuntimeError
        self.enterContext(mock.patch.object(self.installer, "_failure_boundary", self.boundary))
        self.enterContext(mock.patch.object(self.installer, "_installed_native_runtime_authority",
            side_effect=lambda plugin, sealed, **kw: authority(plugin / "runtime", sealed["generation"], self.fake_codex)))
        self.enterContext(mock.patch.object(self.installer, "_smoke_installed", return_value={
            "observation_source": "fixture_only_no_live_host", "hook_trust": {"status": "fixture_unverified"},
            "host_readiness": {"status": "fixture_unverified"},
            "supervision_protocol": {"status": "fixture_unverified"}}))
        rows = copy.deepcopy(desired()["tasks"][:1])
        rows[0]["xml"] = rows[0]["xml"].replace("<Enabled>false</Enabled>", "<Enabled>true</Enabled>")
        rows[0].update(enabled=True, state="Ready")
        self.before = scheduler.snapshot(rows)
        self.transport = Transport(self.before["tasks"])
        self.enterContext(mock.patch.object(controller, "current_sid", return_value=SID))
        self.enterContext(mock.patch.object(controller, "transport_for", return_value=self.transport))
        self.prepared = self.installer._stage_artifact(self.artifact, platform="windows", runner=self.runner)
        self.installed = self.installer._canonical_cache_path(self.installer.plugin_version())
        self.launcher = self.sulde / "bin/.sulde-launchers.json"

    def boundary(self, label):
        self.boundaries.append(label)
        if label == "journal.after.prepared":
            active = journal.load_active_transaction(self.kb / ".install-recovery")
            self.bound_transaction = (active.transaction_id, active.descriptor_sha256)
        if label == self.fail_at:
            self.fail_at = None
            raise self.failure_type("fixture interrupted at " + label)

    def runner(self, command, **kwargs):
        command = [str(part) for part in command]
        self.commands.append(command)
        def reply(value):
            return self.installer.CommandResult(tuple(command), 0,
                value if isinstance(value, str) else json.dumps(value), "")
        if command[0] == str(self.fake_codex):
            args = command[1:]
            if args == ["plugin", "marketplace", "list"]:
                return reply("" if self.marketplace is None else "sulde-local " + str(self.marketplace))
            if args[:3] == ["plugin", "marketplace", "add"]:
                self.marketplace = Path(args[3]).resolve()
                self.assertTrue(self.marketplace.is_relative_to(self.root))
                return reply({"marketplaceName": "sulde-local", "installedRoot": str(self.marketplace)})
            if args == ["plugin", "marketplace", "remove", "sulde-local", "--json"]:
                self.marketplace = self.installation = None
                return reply({})
            if args == ["plugin", "add", "sulde@sulde-local", "--json"]:
                source = self.marketplace / "plugins/sulde"
                version = json.loads((source / ".codex-plugin/plugin.json").read_bytes())["version"]
                destination = self.installer._canonical_cache_path(version)
                self.assertTrue(destination.is_relative_to(self.root))
                # Model native cache replacement/pruning, never touch the
                # production cache. Recovery must recreate any removed tree.
                for cache in destination.parent.iterdir() if destination.parent.exists() else ():
                    self.assertTrue(cache.absolute().is_relative_to(self.root))
                    if cache.is_symlink():
                        cache.unlink()
                    elif cache.is_dir():
                        try:
                            shutil.rmtree(cache)
                        except OSError as error:
                            if (not self.allow_held_old_prune or cache != self.old_plugin
                                    or cache == destination or error.winerror != 32):
                                raise
                            # The observed native best-effort old-cache prune
                            # removes children but leaves the reader-held root.
                            self.assertEqual(list(cache.iterdir()), [])
                            self.held_prune_observed = True
                    else:
                        self.fail("unexpected cache fixture object")
                shutil.copytree(source, destination)
                self.installation = {"name": "sulde", "pluginId": "sulde@sulde-local",
                    "marketplaceName": "sulde-local", "installed": True, "enabled": True,
                    "version": version, "source": {"source": "local", "path": str(destination)}}
                return reply({"version": version, "installedPath": str(destination)})
            self.fail("Unexpected native host command: " + repr(args))
        if str(ROOT / "scripts/release/codex_installed_inventory.py") in command:
            return reply({"installed": [] if self.installation is None else [copy.deepcopy(self.installation)]})
        self.assertIn(Path(command[0]).resolve(), {Path(sys.executable).resolve(), self.python, self.pythonw},
                      "fixture must never launch a provider or task service")
        return self.installer.run_command(command, **kwargs)

    def install(self, *, refresh_windows_host=True):
        actor = self.installer._scheduler_actor_preflight(self.artifact / "plugins/sulde/runtime",
                                                        self.runner, platform="windows")
        gate = self.installer._generation_switch_projection(self.prepared.descriptor["delivery_generation"]["generation"])
        with self.installer._deployment_lock(self.kb) as token:
            return self.installer._install_locked(artifact=self.artifact, kb_home=self.kb,
                codex=str(self.fake_codex), platform="windows", actor_preflight=actor,
                host_preflight=self.installer._codex_host_preflight(self.runner), deployment_lock_token=token,
                artifact_prepared=True, prepared_artifact=self.prepared, runner=self.runner,
                generation_switch_gate=gate, refresh_windows_host=refresh_windows_host)

    def records(self):
        identifier, digest = self.bound_transaction
        return journal.load_transaction(self.kb / ".install-recovery", identifier,
                                        expected_descriptor_sha256=digest)

    def outer_install(self):
        return self.installer.install(artifact=self.artifact, kb_home=self.kb,
            codex=str(self.fake_codex), platform="windows", runner=self.runner)

    def seed_previous_generation(self):
        """Install a full distinct generation through the same real main flow."""
        current_artifact, current_prepared = self.artifact, self.prepared
        old_artifact = self.root / "old-artifact"
        shutil.copytree(current_artifact, old_artifact)
        plugin = old_artifact / "plugins/sulde"
        descriptor = plugin / ".codex-plugin/plugin.json"
        document = json.loads(descriptor.read_bytes())
        old_version = document["version"].split("+", 1)[0] + "-old-fixture"
        document["version"] = old_version
        descriptor.write_bytes((json.dumps(document, ensure_ascii=False) + "\n").encode("utf-8"))
        # Distinct runtime bytes force a real generation switch, not just a
        # version-label change. The production sealer/validator accept it.
        (plugin / "runtime/upgrade-fixture.txt").write_bytes(b"old fixture generation\n")
        stage = runpy.run_path(str(ROOT / "scripts/release/stage_plugin.py"))
        stage["write_delivery_generation"](plugin, "windows")
        validated = self.installer.validate_staged_marketplace(old_artifact, expected_version=old_version)
        prepared = self.installer.PreparedArtifact(old_artifact, validated, self.installer.tree_digest(plugin))
        self.artifact, self.prepared = old_artifact, prepared
        try:
            with mock.patch.object(self.installer, "plugin_version", return_value=old_version):
                result = self.install()
        finally:
            self.artifact, self.prepared = current_artifact, current_prepared
        self.assertEqual(result["status"], "generation_verified")
        self.old_plugin = self.installer._canonical_cache_path(old_version)
        self.old_registry = copy.deepcopy(self.installation)
        self.old_marketplace = self.marketplace
        self.old_tasks = scheduler.snapshot(self.transport.rows)
        self.old_generation = result["deployment_generation"]["generation"]
        self.old_plugin_digest = self.installer.tree_digest(self.old_plugin)
        self.old_documents = {path: path.read_bytes() for path in (
            self.agents, self.launcher, self.config, self.kb / "deployment-generation.json",
            self.kb / "runtime-owner.json", self.kb / "bin/sulde-windows-task.py")}
        self.assertNotEqual(self.old_generation, self.prepared.descriptor["delivery_generation"]["generation"])

    def assert_upgrade_rolled_back(self):
        self.assertEqual(self.marketplace, self.old_marketplace)
        self.assertEqual(self.installation, self.old_registry)
        self.assertEqual(scheduler.snapshot(self.transport.rows), self.old_tasks)
        self.assertTrue(self.old_plugin.is_dir())
        self.assertFalse(self.old_plugin.is_symlink())
        self.assertEqual(self.installer.tree_digest(self.old_plugin), self.old_plugin_digest)
        self.assertFalse(self.installed.exists())
        for path, content in self.old_documents.items():
            self.assertEqual(path.read_bytes(), content, str(path))
        self.assertIsNone(journal.load_active_transaction(self.kb / ".install-recovery"))
        self.assertFalse(self.installer._generation_fence_path(self.kb).exists())
        transaction = self.records()
        self.assertEqual(transaction.stage, "rolled_back")
        self.assertTrue(transaction.verify_restored_snapshot())

    def assert_clean_rollback(self):
        self.assertEqual(scheduler.snapshot(self.transport.rows), self.before)
        self.assertIsNone(self.marketplace)
        self.assertIsNone(self.installation)
        self.assertFalse(self.installed.exists())
        self.assertFalse(self.launcher.exists())
        for name in ("deployment-generation.json", "runtime-owner.json", "bin/sulde-windows-task.py"):
            self.assertFalse((self.kb / name).exists(), name)
        self.assertEqual(self.agents.read_bytes(), self.original_agents)
        self.assertEqual(self.config.read_bytes(), self.config_bytes)
        self.assertIsNone(journal.load_active_transaction(self.kb / ".install-recovery"))
        self.assertFalse(self.installer._generation_fence_path(self.kb).exists())
        transaction = self.records()
        self.assertTrue(transaction.verify_restored_snapshot())
        self.assertIn("rolled_back", [row["stage"] for row in transaction.read_records()])

    def test_success_keeps_final_scheduler_seal_and_commits_real_journal(self):
        result = self.install()
        self.assertEqual(result["status"], "generation_verified")
        self.assertFalse(result["operational_ready"], "service fixtures cannot prove a live host")
        self.assertEqual(result["smoke"]["observation_source"], "fixture_only_no_live_host")
        self.assertTrue(result["scheduler_generation"]["healthy"])
        self.assertIn("launcher.final_repin.after_publish", self.boundaries)
        deployment = json.loads((self.kb / "deployment-generation.json").read_bytes())
        launcher = json.loads(self.launcher.read_bytes())
        self.assertEqual(launcher["scheduler_runner"], deployment["scheduler_runner"])
        self.assertEqual(launcher["scheduler_runner_sha256"], deployment["scheduler_runner_sha256"])
        self.assertEqual(result["launcher_contract"]["scheduler_seal"]["status"], "verified")
        self.assertEqual(self.config.read_bytes(), self.config_bytes)
        self.assertIn(self.original_agents.decode(), self.agents.read_text(encoding="utf-8"))
        self.assertIsNone(journal.load_active_transaction(self.kb / ".install-recovery"))
        self.assertFalse(self.installer._generation_fence_path(self.kb).exists())
        transaction = self.records()
        self.assertIn("committed", [row["stage"] for row in transaction.read_records()])
        self.assertEqual(transaction.stage, "committed")
        # Recheck after the final repin, not just the main flow's earlier check.
        self.installer._verify_new_postconditions(transaction.descriptor, runner=self.runner)

    def test_existing_host_refresh_is_after_commit_without_live_acceptance_claim(self):
        def refresh(**values):
            self.assertEqual(journal.load_active_transaction(self.kb / ".install-recovery").stage, "committed")
            self.assertEqual(self.records().stage, "committed")
            self.assertEqual(values["installed_path"], self.installed)
            return {"status": "native_reload_acknowledged", "live_execution": "unobserved"}
        with mock.patch("windows_host_refresh.refresh", side_effect=refresh) as called:
            result = self.install()
        called.assert_called_once()
        self.assertEqual(result["current_host_reload"]["status"], "native_reload_acknowledged")
        self.assertFalse(result["operational_ready"])
        self.assertIsNone(result["restart_required"])
        self.assertIsNone(result["skill_catalog_restart_required"])
        self.assertEqual(self.config.read_bytes(), self.config_bytes)

    def test_notification_maintenance_is_after_commit_and_upgrade_keeps_task_preferences(self):
        def notification(**values):
            self.assertEqual(journal.load_active_transaction(self.kb/".install-recovery").stage, "committed")
            self.assertEqual(values["codex_home"], self.codex_home)
            return {"status": "preserved", "trust_writes": 0, "live_execution": "unobserved"}
        with mock.patch("install_windows_notify.refresh", side_effect=notification) as called:
            self.seed_previous_generation()
            result = self.install()
        self.assertEqual(called.call_count, 2)
        self.assertEqual(result["windows_notification"]["status"], "preserved")
        self.assertEqual(self.config.read_bytes(), self.config_bytes)
        self.assertTrue(result["scheduler_generation"]["healthy"])
        self.assertIsNone(journal.load_active_transaction(self.kb/".install-recovery"))

    def test_notification_uncertainty_does_not_reverse_commit_or_repeat_native_reload(self):
        with mock.patch("install_windows_notify.refresh", return_value={
            "status": "repair_unconfirmed", "automatic_retry": False,
            "backup": "owned-notification-evidence"}) as notification, \
             mock.patch("windows_host_refresh.refresh") as reload:
            result = self.install()
        notification.assert_called_once()
        reload.assert_not_called()
        self.assertEqual(result["status"], "generation_verified")
        self.assertEqual(result["current_host_reload"]["status"], "skipped_after_notification_uncertainty")
        self.assertEqual(self.records().stage, "committed")
        self.assertIsNone(journal.load_active_transaction(self.kb/".install-recovery"))

    def test_failed_plugin_transaction_never_enters_notification_maintenance(self):
        self.fail_at = "registry.after_add"
        with mock.patch("install_windows_notify.refresh") as notification:
            with self.assertRaises(self.installer.InstallError):
                self.install()
        notification.assert_not_called()
        self.assertEqual(self.config.read_bytes(), self.config_bytes)

    def test_same_version_reinstall_keeps_held_cache_and_reuses_exact_registration(self):
        from tests.windows_cache_fixture import held_directory
        self.install()
        before_commands = len(self.commands)
        before_tasks = scheduler.snapshot(self.transport.rows)
        before_registry = copy.deepcopy(self.installation)
        identity = self.installed.stat().st_ino
        with held_directory(self.installed), mock.patch("windows_host_refresh.refresh", return_value={
                "status": "native_reload_acknowledged", "live_execution": "unobserved"}) as refreshed:
            result = self.install()
        self.assertEqual(result["status"], "generation_verified")
        self.assertEqual(result["registry_update"]["status"], "reused_exact_registration")
        self.assertEqual(self.installed.stat().st_ino, identity)
        native_writes = [cmd for cmd in self.commands[before_commands:]
                         if cmd[0] == str(self.fake_codex) and any(word in cmd for word in ("add", "remove"))]
        self.assertEqual(native_writes, [])
        self.assertEqual(self.installation, before_registry)
        self.assertEqual(scheduler.snapshot(self.transport.rows), before_tasks)
        self.assertEqual(self.config.read_bytes(), self.config_bytes)
        refreshed.assert_called_once()
        self.installer._verify_new_postconditions(self.records().descriptor, runner=self.runner)

    def test_caller_can_defer_global_host_refresh_without_restarting_or_claiming_adoption(self):
        with mock.patch("windows_host_refresh.refresh") as refreshed, \
             mock.patch("install_windows_notify.refresh") as notification:
            result = self.installer.install(artifact=self.artifact, kb_home=self.kb,
                codex=str(self.fake_codex), platform="windows", runner=self.runner,
                refresh_windows_host=False)
        refreshed.assert_not_called()
        notification.assert_not_called()
        self.assertEqual(result["status"], "generation_verified")
        self.assertEqual(result["windows_notification"]["status"], "deferred_by_caller_scope")
        self.assertEqual(result["windows_notification"]["config_edits"], 0)
        self.assertEqual(result["windows_notification"]["trust_writes"], 0)
        self.assertEqual(self.config.read_bytes(), self.config_bytes)
        self.assertEqual(result["current_host_reload"]["status"], "deferred_by_caller_scope")
        self.assertEqual(result["current_host_reload"]["live_execution"], "unobserved")
        self.assertIsNone(result["restart_required"])
        self.assertTrue(self.records().verify_snapshot())
        self.installer._verify_new_postconditions(self.records().descriptor, runner=self.runner)

    def test_durable_same_version_recovery_restores_held_empty_cache_before_native_retry(self):
        from tests.windows_cache_fixture import held_directory
        self.install()
        before_registry = copy.deepcopy(self.installation)
        before_tasks = scheduler.snapshot(self.transport.rows)
        before_digest = self.installer.tree_digest(self.installed)
        identity = self.installed.stat().st_ino
        self.fail_at, self.failure_type = "registry.before_add", Interrupted
        with self.assertRaises(Interrupted):
            self.install()
        # Model the independently observed post-failure service state: the
        # official registry still names this install, but its cache is empty.
        self.marketplace, self.installation = self.artifact, before_registry
        with held_directory(self.installed):
            with self.assertRaises(OSError) as blocked:
                shutil.rmtree(self.installed)
            self.assertEqual(blocked.exception.winerror, 32)
            self.assertEqual(list(self.installed.iterdir()), [])
            commands = len(self.commands)
            recovered = self.installer.recover_only(kb_home=self.kb,
                codex=str(self.fake_codex), runner=self.runner)
            self.assertEqual(recovered["status"], "recovered_old_generation")
            self.assertEqual(self.installed.stat().st_ino, identity)
            self.assertEqual(self.installer.tree_digest(self.installed), before_digest)
            self.assertEqual(self.installation, before_registry)
            self.assertEqual(scheduler.snapshot(self.transport.rows), before_tasks)
            self.assertEqual(self.config.read_bytes(), self.config_bytes)
            self.assertTrue(self.records().verify_restored_snapshot())
            self.assertIsNone(journal.load_active_transaction(self.kb / ".install-recovery"))
            self.assertFalse(any(cmd[0] == str(self.fake_codex) and "add" in cmd
                                 for cmd in self.commands[commands:]))

    def test_same_version_reuse_rejects_changed_binding_disabled_plugin_or_bytes(self):
        self.install()
        descriptor = copy.deepcopy(self.records().descriptor)
        descriptor["registry"].update(old_version=self.installer.plugin_version(),
            old_marketplace=str(self.artifact.resolve()))
        registration = copy.deepcopy(self.installation)
        commands = len(self.commands)
        for key, value in (("enabled", False), ("version", "different-version"),
                           ("source", {"source": "local", "path": str(self.root / "other-source")})):
            with self.subTest(key=key):
                self.installation = copy.deepcopy(registration)
                self.installation[key] = value
                with self.assertRaisesRegex(self.installer.InstallError, "refusing destructive reinstall"):
                    self.installer._exact_windows_registration(descriptor, runner=self.runner)
        self.installation = registration
        changed = self.installed / "unknown-user-file"
        changed.write_bytes(b"do not clear")
        with self.assertRaisesRegex(self.installer.InstallError, "refusing destructive reinstall"):
            self.installer._exact_windows_registration(descriptor, runner=self.runner)
        self.assertEqual(changed.read_bytes(), b"do not clear")
        self.assertFalse(any(cmd[0] == str(self.fake_codex) and any(x in cmd for x in ("add", "remove"))
                             for cmd in self.commands[commands:]))

    def test_cross_version_recovery_restores_held_partial_cache_before_native_retry(self):
        from tests.windows_cache_fixture import held_directory
        self.seed_previous_generation()
        self.fail_at, self.failure_type = "bridge.before_publish", Interrupted
        with self.assertRaises(Interrupted):
            self.outer_install()
        # Native pruning has removed children but cannot remove the reader's
        # root. Inventory can report the old version once the new cache is
        # rolled back; exact old-byte validation still fails until restoration.
        self.old_plugin.mkdir(exist_ok=True)
        self.marketplace, self.installation = self.old_marketplace, self.old_registry
        identity = self.old_plugin.stat().st_ino
        commands = len(self.commands)
        with held_directory(self.old_plugin):
            result = self.installer.recover_only(kb_home=self.kb,
                codex=str(self.fake_codex), runner=self.runner)
            self.assertEqual(result["status"], "recovered_old_generation")
            self.assertEqual(self.old_plugin.stat().st_ino, identity)
            self.assert_upgrade_rolled_back()
            self.assertFalse(any(cmd[0] == str(self.fake_codex) and "add" in cmd
                                 for cmd in self.commands[commands:]))

    def test_same_version_prejournal_conflict_does_not_run_destructive_rollback(self):
        from tests.windows_cache_fixture import held_directory
        self.install()
        changed = self.installed / "unknown-user-file"
        changed.write_bytes(b"preserve this change\n")
        before = self.installer.tree_digest(self.installed)
        identity = self.installed.stat().st_ino
        tasks = scheduler.snapshot(self.transport.rows)
        with held_directory(self.installed):
            with self.assertRaisesRegex(self.installer.InstallError, "refusing destructive reinstall"):
                self.install()
            self.assertEqual(self.installer.tree_digest(self.installed), before)
            self.assertEqual(self.installed.stat().st_ino, identity)
        self.assertEqual(changed.read_bytes(), b"preserve this change\n")
        self.assertEqual(scheduler.snapshot(self.transport.rows), tasks)
        self.assertEqual(self.config.read_bytes(), self.config_bytes)
        self.assertIsNone(journal.load_active_transaction(self.kb / ".install-recovery"))

    def test_same_version_recheck_conflict_retains_recovery_without_native_fallback(self):
        self.install()
        commands = len(self.commands)
        changed = self.installed / "concurrent-user-file"
        normal_boundary = self.boundary

        def concurrent_change(label):
            normal_boundary(label)
            if label == "registry.before_add":
                changed.write_bytes(b"preserve concurrent change\n")

        with mock.patch.object(self.installer, "_failure_boundary", side_effect=concurrent_change):
            with self.assertRaisesRegex(self.installer.InstallError, "recovery retained"):
                self.install()
        self.assertEqual(changed.read_bytes(), b"preserve concurrent change\n")
        self.assertTrue((self.installed / ".codex-plugin/plugin.json").is_file())
        self.assertEqual(self.config.read_bytes(), self.config_bytes)
        self.assertEqual(journal.load_active_transaction(self.kb / ".install-recovery").stage, "rollback_started")
        self.assertFalse(any(cmd[0] == str(self.fake_codex) and any(x in cmd for x in ("add", "remove"))
                             for cmd in self.commands[commands:]))

    def test_unconfirmed_host_refresh_does_not_reverse_a_committed_install(self):
        with mock.patch("windows_host_refresh.refresh", return_value={
            "status": "reload_unconfirmed", "live_execution": "unobserved", "automatic_retry": False}) as called:
            result = self.install()
        called.assert_called_once()
        self.assertEqual(result["status"], "generation_verified")
        self.assertEqual(result["current_host_reload"]["status"], "reload_unconfirmed")
        self.assertEqual(self.records().stage, "committed")
        self.assertNotIn("rollback_started", [row["stage"] for row in self.records().read_records()])
        self.assertEqual(self.config.read_bytes(), self.config_bytes)

    def test_host_refresh_helper_change_is_rebound_before_return(self):
        import launcher_contract

        def refresh(**_values):
            helper = self.codex_home / "skills/.system/plugin-creator/scripts/validate_plugin.py"
            helper.write_bytes(helper.read_bytes() + b"# native host refreshed its bundled helper\n")
            return {"status": "native_reload_acknowledged", "live_execution": "unobserved"}

        with mock.patch("windows_host_refresh.refresh", side_effect=refresh):
            result = self.install()
        actual = launcher_contract.verify_command_effect_snapshot(self.kb)
        self.assertTrue(actual["healthy"], actual["issues"])
        self.assertEqual(result["launcher_contract"]["generation"], result["deployment_generation"]["generation"])
        self.assertEqual(self.config.read_bytes(), self.config_bytes)

    def test_late_precheckpoint_failure_restores_files_registry_and_task_preferences(self):
        self.fail_at = "scheduler.after_reconcile"
        with self.assertRaisesRegex(self.installer.InstallError, "restored old generation"):
            self.install()
        self.assertIn("scheduler.after_reconcile", self.boundaries)
        self.assert_clean_rollback()

    def test_postcheckpoint_failure_verifies_and_finishes_new_generation(self):
        self.fail_at = "launcher.final_repin.after_publish"
        with self.assertRaisesRegex(self.installer.CommittedCleanupError, "recovered new generation"):
            self.install()
        self.assertTrue(self.installed.is_dir())
        self.assertIsNone(journal.load_active_transaction(self.kb / ".install-recovery"))
        self.assertFalse(self.installer._generation_fence_path(self.kb).exists())
        transaction = self.records()
        self.assertEqual(transaction.stage, "committed")
        self.assertNotIn("rollback_started", [row["stage"] for row in transaction.read_records()])
        self.installer._verify_new_postconditions(transaction.descriptor, runner=self.runner)
        effects = copy.deepcopy(self.transport.effects)
        result = self.installer.recover_only(kb_home=self.kb, codex=str(self.fake_codex), runner=self.runner)
        self.assertEqual(result["status"], "no_recovery_required")
        self.assertEqual(self.transport.effects, effects)

    def test_interrupted_flow_reloads_durable_authority_and_recovers_once(self):
        self.fail_at = "scheduler.after_reconcile"
        self.failure_type = Interrupted
        with self.assertRaises(Interrupted):
            self.install()
        active = journal.load_active_transaction(self.kb / ".install-recovery")
        self.assertEqual(active.stage, "scheduler_activated")
        self.assertTrue(self.installer._generation_fence_path(self.kb).exists())
        result = self.installer.recover_only(kb_home=self.kb, codex=str(self.fake_codex), runner=self.runner)
        self.assertEqual(result["status"], "recovered_old_generation")
        self.assert_clean_rollback()
        effects = copy.deepcopy(self.transport.effects)
        second = self.installer.recover_only(kb_home=self.kb, codex=str(self.fake_codex), runner=self.runner)
        self.assertEqual(second["status"], "no_recovery_required")
        self.assertEqual(self.transport.effects, effects)

    def test_outer_install_runs_real_python_preflight_and_staging(self):
        with mock.patch.object(self.installer, "invoking_environment",
                               wraps=self.installer.invoking_environment) as invoking, \
             mock.patch.object(self.installer, "inspect_python",
                               wraps=self.installer.inspect_python) as target:
            result = self.outer_install()
        invoking.assert_called_once()
        target.assert_called_once_with(self.python)
        self.assertEqual(result["status"], "generation_verified")
        self.assertFalse(result["operational_ready"])
        self.assertIn("scheduler_and_home_preflight", result["install_timings_seconds"])
        self.assertIn("total", result["install_timings_seconds"])
        self.assertEqual(self.records().stage, "committed")
        self.installer._verify_new_postconditions(self.records().descriptor, runner=self.runner)

    def test_outer_missing_venv_fails_before_deployment_or_host_mutation(self):
        self.python.rename(self.python.with_suffix(".held"))
        with self.assertRaisesRegex(self.installer.InstallError, "runtime venv is missing"):
            self.outer_install()
        self.assertEqual(self.transport.effects, [])
        self.assertIsNone(self.marketplace)
        self.assertFalse((self.kb / ".install-recovery").exists())
        self.assertFalse(self.installer.deployment_lock_dir(self.kb).exists())
        self.assertEqual(self.agents.read_bytes(), self.original_agents)
        self.assertEqual(self.config.read_bytes(), self.config_bytes)

    def test_upgrade_preserves_static_cache_and_disabled_task_preferences(self):
        self.seed_previous_generation()
        result = self.outer_install()
        self.assertEqual(result["status"], "generation_verified")
        self.assertEqual(result["previous_plugin_version"], self.old_registry["version"])
        self.assertEqual(result["previous_marketplace"], str(self.old_marketplace))
        self.assertFalse(self.old_plugin.is_symlink())
        self.assertEqual(result["legacy_cache_restorations"][0]["mode"], "retained_directory")
        self.assertEqual(self.installer.tree_digest(self.old_plugin.resolve()), self.old_plugin_digest)
        self.assertEqual(result["scheduler_generation"]["owner"]["disabled_labels"], self.old_tasks["disabled_labels"])
        self.assertEqual(self.config.read_bytes(), self.config_bytes)
        self.assertEqual(self.records().descriptor["old_generation"], self.old_generation)
        self.installer._verify_new_postconditions(self.records().descriptor, runner=self.runner)

    def test_upgrade_restores_native_pruned_occupied_static_cache_without_replacing_root(self):
        from tests.windows_cache_fixture import held_directory
        self.seed_previous_generation()
        identity = self.old_plugin.stat().st_ino
        self.allow_held_old_prune = True
        with held_directory(self.old_plugin):
            result = self.outer_install()
            self.assertTrue(self.held_prune_observed, "real no-delete handle control did not run")
            self.assertEqual(result["status"], "generation_verified")
            self.assertEqual(self.old_plugin.stat().st_ino, identity)
            self.assertEqual(self.installer.tree_digest(self.old_plugin), self.old_plugin_digest)
            self.assertFalse(self.old_plugin.is_symlink())
            self.installer._verify_new_postconditions(self.records().descriptor, runner=self.runner)
            (self.old_plugin / "foreign-file").write_bytes(b"do not overwrite")
            with self.assertRaisesRegex(self.installer.InstallError, "retained cache tree differs"):
                self.installer._verify_new_postconditions(self.records().descriptor, runner=self.runner)
            self.assertEqual((self.old_plugin / "foreign-file").read_bytes(), b"do not overwrite")

    def test_retained_static_cache_rejects_bridge_changes_before_switch(self):
        self.seed_previous_generation()
        bridge = self.old_plugin / self.installer.LIVE_SESSION_BRIDGE_FILES[0]
        bridge.write_bytes(b"different retained bridge: keep me\n")
        commands = len(self.commands)
        with self.assertRaisesRegex(self.installer.InstallError, "requires different retirement bytes"):
            self.outer_install()
        self.assertEqual(bridge.read_bytes(), b"different retained bridge: keep me\n")
        self.assertEqual(self.installation, self.old_registry)
        self.assertEqual(scheduler.snapshot(self.transport.rows), self.old_tasks)
        self.assertIsNone(journal.load_active_transaction(self.kb / ".install-recovery"))
        self.assertFalse(any(cmd[0] == str(self.fake_codex) and "add" in cmd
                             for cmd in self.commands[commands:]))

    def test_partial_artifact_recovery_refuses_before_registry_switch(self):
        from tests.windows_cache_fixture import held_directory
        version = "0.2.5-old-partial-fixture"
        product = self.installer.product_version().replace("+", "-")
        artifact = Path.home()/".sulde/artifacts"/f"sulde-{product}-{version}"/"codex"
        self.assertTrue(artifact.is_relative_to(self.root), "artifact must stay in the owned fixture")
        shutil.copytree(self.artifact, artifact)
        plugin = artifact/"plugins/sulde"
        manifest = plugin/".codex-plugin/plugin.json"
        value = json.loads(manifest.read_bytes())
        value["version"] = version
        manifest.write_text(json.dumps(value)+"\n", encoding="utf-8")
        stage = runpy.run_path(str(ROOT/"scripts/release/stage_plugin.py"))
        stage["write_delivery_generation"](plugin, "windows")
        self.installer.validate_staged_marketplace(artifact, expected_version=version)
        partial = self.installer._canonical_cache_path(version)
        for relative in self.installer.LIVE_SESSION_BRIDGE_FILES:
            target = partial/relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(plugin/relative, target)
        sources = self.installer._legacy_install_sources(())
        self.assertEqual([(row.target, row.mode) for row in sources], [(partial, "persistent_artifact_recovery")])
        before = self.installer.warm_tree_state(partial)
        tasks = scheduler.snapshot(self.transport.rows)
        commands = len(self.commands)
        with held_directory(partial):
            with self.assertRaisesRegex(self.installer.InstallError, "requires reconstruction before switching"):
                self.outer_install()
        self.assertEqual(self.installer.warm_tree_state(partial), before)
        self.assertEqual(scheduler.snapshot(self.transport.rows), tasks)
        self.assertIsNone(self.installation)
        self.assertIsNone(journal.load_active_transaction(self.kb/".install-recovery"))
        self.assertEqual(self.config.read_bytes(), self.config_bytes)
        self.assertFalse(any(cmd[0] == str(self.fake_codex) and any(word in cmd for word in ("add", "remove"))
                             for cmd in self.commands[commands:]))

    def test_next_hot_install_keeps_reader_on_the_now_historical_cache(self):
        from tests.windows_cache_fixture import held_directory
        self.seed_previous_generation()
        old_identity = self.old_plugin.stat().st_ino
        self.allow_held_old_prune = True
        with held_directory(self.old_plugin):
            self.outer_install()
            current_identity = self.installed.stat().st_ino
            commands = len(self.commands)
            with held_directory(self.installed):
                result = self.outer_install()
                self.assertEqual(result["status"], "generation_verified")
                self.assertEqual((self.old_plugin.stat().st_ino, self.installed.stat().st_ino),
                                 (old_identity, current_identity))
                self.assertEqual(self.installer.tree_digest(self.old_plugin), self.old_plugin_digest)
                self.installer._verify_new_postconditions(self.records().descriptor, runner=self.runner)
                self.assertFalse(any(cmd[0] == str(self.fake_codex) and "add" in cmd
                                     for cmd in self.commands[commands:]))
                self.fail_at, self.failure_type = "bridge.after_publish", Interrupted
                with self.assertRaises(Interrupted):
                    self.outer_install()
                recovered = self.installer.recover_only(kb_home=self.kb,
                    codex=str(self.fake_codex), runner=self.runner)
                self.assertEqual(recovered["status"], "recovered_old_generation")
                self.assertTrue(self.records().verify_restored_snapshot())
                self.assertIsNone(journal.load_active_transaction(self.kb / ".install-recovery"))
                self.assertEqual((self.old_plugin.stat().st_ino, self.installed.stat().st_ino),
                                 (old_identity, current_identity))
                self.assertFalse(any(cmd[0] == str(self.fake_codex) and "add" in cmd
                                     for cmd in self.commands[commands:]))

    def test_upgrade_late_failure_restores_complete_previous_generation(self):
        self.seed_previous_generation()
        self.fail_at = "scheduler.after_reconcile"
        with self.assertRaisesRegex(self.installer.InstallError, "restored old generation"):
            self.outer_install()
        self.assert_upgrade_rolled_back()

    def test_outer_entry_recovers_interrupted_upgrade_without_replaying_install(self):
        self.seed_previous_generation()
        self.fail_at = "scheduler.after_reconcile"
        self.failure_type = Interrupted
        with self.assertRaises(Interrupted):
            self.outer_install()
        active = journal.load_active_transaction(self.kb / ".install-recovery")
        self.assertEqual(active.stage, "scheduler_activated")
        commands_before = len(self.commands)
        recovered = self.outer_install()
        self.assertEqual(recovered["status"], "recovered_old_generation")
        self.assertEqual(recovered["generation"], self.old_generation)
        self.assert_upgrade_rolled_back()
        self.assertFalse(any(str(ROOT / "scripts/release/stage_plugin.py") in cmd
                             for cmd in self.commands[commands_before:]), "recovery must not rebuild a candidate")


if __name__ == "__main__":
    unittest.main()
