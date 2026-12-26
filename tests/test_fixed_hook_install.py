"""Full install/recover CLI with real Codex, synthetic OS scheduler only.

The existing fixture owns HOME, caches and launchd observations. No real label
is loaded. Native cache, config, install journal and rollback are not replaced.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
import venv
from unittest import mock

from tests import test_codex_plugin_install as old_fixture

CLI = os.environ.get("LIVE_FIXED_INSTALL_TEST_CODEX")


@unittest.skipUnless(CLI, "explicit native install fixture CLI required")
class FixedInstallTests(old_fixture.CodexPluginInstallFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.fake = Path(CLI)

    def prepare_artifact(self):
        if not (self.kb_home / "venv").is_dir():
            self.kb_home.mkdir(parents=True, exist_ok=True)
            venv.EnvBuilder(with_pip=False, system_site_packages=True).create(self.kb_home / "venv")
        if self.artifact.exists():
            return
        subprocess.run([sys.executable, "-B", str(old_fixture.ROOT / "scripts/release/stage_plugin.py"),
            "--target", "codex", "--output", str(self.artifact)], check=True,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40)
        old_fixture.load_installer()._complete_staged_native_runtime(self.artifact, platform="posix")

    def test_fresh_install_then_same_version_reuses_fixed_root(self):
        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        installed = self.codex_home / "plugins/cache/sulde-local/sulde-hooks/1.0.0"
        before = (installed.stat().st_ino, old_fixture.load_installer().tree_digest(installed))
        second = self.run_installer(initialize_launchctl_state=False)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(before, (installed.stat().st_ino, old_fixture.load_installer().tree_digest(installed)))
        self.assertFalse(installed.is_symlink())
        value = json.loads(second.stdout)
        self.assertEqual(value["hook_entry_migration"]["status"], "stable_update")

    def test_crash_after_registry_add_recovers_and_retains_disabled_fixed_root(self):
        failed = self.run_installer(failpoint="registry.after_add")
        self.assertEqual(failed.returncode, 86, failed.stderr)
        installed = self.codex_home / "plugins/cache/sulde-local/sulde-hooks/1.0.0"
        inode = installed.stat().st_ino
        recovered = self.run_installer(recover_only=True)
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(installed.stat().st_ino, inode)
        self.assertFalse(installed.is_symlink())
        import codex_hook_trust as trust
        import fixed_codex_hooks as fixed
        with trust.NativeClient(str(self.fake)) as client:
            state = fixed._read(client, {"config_file": str(self.codex_home.resolve() / "config.toml")}, self.root)
        self.assertIs(state["enabled"], False)
        # Recover-only must not install or re-enable the retained package.
        repeated = self.run_installer(recover_only=True)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(installed.stat().st_ino, inode)
        self.assertFalse((self.kb_home / ".install-recovery/active.json").exists())

    def test_bundled_stable_migration_uses_real_native_trust_and_existing_transaction(self):
        self.migrate_bundled()

    def test_current_host_migration_and_crash_recovery(self):
        self.migrate_bundled(current_host=True, crash="registry.after_add")

    def test_current_host_migration_commits_original_transaction(self):
        self.migrate_bundled(current_host=True)

    def test_current_host_commit_crash_retains_reload_recovery(self):
        self.migrate_bundled(current_host=True, crash="current_host.before_reload")

    def test_current_host_reload_error_retains_committed_recovery(self):
        self.migrate_bundled(current_host=True, reload_error=True)

    def migrate_bundled(self, *, current_host=False, crash=None, reload_error=False):
        from tests import test_legacy_maintenance_install as migration_fixture
        self.prepare_artifact()
        fixed_candidate = self.root / "fixed-candidate"
        shutil.copytree(self.artifact, fixed_candidate)
        old_fixture.bundled_hook_fixture(self.artifact)
        m = old_fixture.load_installer()
        initial = old_fixture.INSTALLER
        if current_host:
            manifest = self.artifact / "plugins/sulde/.codex-plugin/plugin.json"
            value = json.loads(manifest.read_text(encoding="utf-8"))
            value["version"] = "0.0.7"
            manifest.write_text(json.dumps(value), encoding="utf-8")
            initial = self.root / "old-install.py"
            initial.write_text(f"import sys\nsys.path.insert(0,{str(old_fixture.ROOT / 'scripts/release')!r})\nimport install_codex_plugin as m\nm.plugin_version=lambda: '0.0.7'\nsys.exit(m.main())\n", encoding="utf-8")
        m._complete_staged_native_runtime(self.artifact, platform="posix")
        with mock.patch.object(old_fixture, "INSTALLER", initial):
            first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.artifact = fixed_candidate
        import candidate_codex_plugin as candidate
        import codex_hook_package as package
        import codex_hook_trust as trust
        isolated = self.root.resolve() / "trust-isolated"
        isolated.mkdir()
        environment = {"HOME": str(isolated), "CODEX_HOME": str(isolated / "codex"),
                       "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        Path(environment["CODEX_HOME"]).mkdir()
        with candidate._process_environment(environment):
            installed = m._registry_add(str(self.fake), self.artifact, m.run_command,
                                        expected_version=m.plugin_version())
            hook_root = m._native_hook_root(installed)
        plan = trust.prepare_plan(codex=str(self.fake), config_file=self.codex_home.resolve() / "config.toml",
            artifact_tree_sha256=m.tree_digest(self.artifact / "plugins/sulde"),
            candidate_environment=environment, candidate_root=hook_root, candidate_cwd=isolated,
            production_cwd=old_fixture.ROOT, production_environment=dict(os.environ), plugin_id=package.SELECTOR)
        plan_file = self.root / "fixture-trust.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        stage = self.root / "fixture-stage.py"
        stage.write_text("import pathlib,shutil,sys\n"
            f"source=pathlib.Path({str(self.artifact)!r})\n"
            "output=pathlib.Path(sys.argv[sys.argv.index('--output')+1])\n"
            "shutil.copytree(source,output,dirs_exist_ok=True)\n", encoding="utf-8")
        shim = self.root / "migration-entry.py"
        body = migration_fixture.SHIM
        if current_host:
            # Only native backend/OS observations are replaced. Artifact,
            # official registry/trust, transaction and recovery remain real.
            body = body.replace('raw=maintenance.canonical(plan); ctx=maintenance.MaintenanceContext(raw,hashlib.sha256(raw).hexdigest())',
                'plan.update(schema=maintenance.CURRENT_SCHEMA,cohort=[],current_host={"socket":str(kb/"fixture.sock"),"thread_id":"00000000-0000-7000-8000-000000000001"})\n'
                ' maintenance.CurrentHostContext.check_processes=lambda self,rows=None: None\n'
                ' raw=maintenance.canonical(plan); ctx=maintenance.CurrentHostContext(raw,hashlib.sha256(raw).hexdigest())')
            body = body.replace('real_install=m.install',
                'import current_host_migration as current\n'
                'current.check_host=lambda *a,**k: None\n'
                'current.reload_host=lambda *a,**k: (_ for _ in ()).throw(RuntimeError("fixture-disconnected")) if os.environ.get("FIXTURE_RELOAD_ERROR") else {"status":"fixture-native-reload-ack","live_execution":"unobserved","hooks":[]}\n'
                'current.verify_fixed_hooks=lambda *a,**k: None\n'
                'maintenance.process_inventory=lambda: [{"pid":100,"started":"fixture-host-start","executable":"/fixture/codex","parent_pid":1}]\n'
                'real_install=m.install')
        shim.write_text(f"SOURCE={str(old_fixture.ROOT)!r}\nSTAGER={str(stage)!r}\n" + body, encoding="utf-8")
        with mock.patch.object(old_fixture, "INSTALLER", shim):
            result = self.run_installer(prepare_artifact=False,
                failpoint=crash,
                extra_environment={"FIXTURE_HOOK_TRUST_PLAN": str(plan_file), "FIXTURE_RELOAD_ERROR": "1" if reload_error else "",
                                   **({"SULDE_TEST_MODE": "0"} if current_host else {})})
            if crash or reload_error:
                self.assertEqual(result.returncode, 86 if crash else 1, result.stderr)
                self.assertTrue((self.kb_home / ".install-recovery/active.json").exists())
                recovered = self.run_installer(recover_only=True, extra_environment={
                    "SULDE_TEST_MODE": "0", "FAKE_LAUNCHCTL_STATE": str(self.root / "launchctl-state.json")})
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                facts = list((self.kb_home / ".install-recovery/transactions").rglob("*current-host-recovered*"))
                self.assertTrue(facts, "recovery did not call the original-host reload consumer")
                self.assertIn("fixture-native-reload-ack", "".join(p.read_text(encoding="utf-8") for p in facts))
                self.assertFalse((self.kb_home / ".install-recovery/active.json").exists())
                return
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual(value["hook_entry_migration"]["lineage_origin"], "maintenance-window")
        self.assertEqual(value["smoke"]["hook_trust"]["plugin_id"], package.SELECTOR)
        root = package.installed_root(self.codex_home, package.read_binding(self.artifact / "plugins/sulde"))
        trust.verify(plan, codex=str(self.fake), cwd=old_fixture.ROOT, plugin_root=root)


if __name__ == "__main__":
    unittest.main()
