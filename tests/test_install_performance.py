"""Installation I/O budgets with real trees; failures injected at I/O boundaries."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from tests.test_codex_plugin_install import CodexPluginInstallFixture, load_installer


@unittest.skipIf(os.name == "nt", "POSIX aliases and executable mode semantics")
class RetirementPreparationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="retirement-io-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.m = load_installer()
        for patch in (mock.patch.object(self.m, "default_codex_home", return_value=self.root / "codex"),
                      mock.patch.object(self.m, "plugin_version", return_value="0.0.9")):
            patch.start()
            self.addCleanup(patch.stop)
        self.current = self.root / "current"
        self.old = self.m._canonical_cache_root() / "0.0.7"
        self.plugin(self.current, "0.0.9", b"bridge\n")
        self.plugin(self.old, "0.0.7", b"old bridge\n")
        initial = self.m._prepare_cache_retirements(
            ((self.old, self.old),), current_install=self.current,
            preparation_root=self.root / "initial")
        self.m._publish_retirement_targets(initial)
        self.m._publish_retirement_aliases(initial)
        self.target = initial[0].target
        self.before = self.m.warm_tree_state(self.target)

    def plugin(self, path, version, bridge):
        (path / ".codex-plugin").mkdir(parents=True)
        (path / ".codex-plugin/plugin.json").write_text(
            json.dumps({"name": "sulde", "version": version}), encoding="utf-8")
        for relative in self.m.LIVE_SESSION_BRIDGE_FILES:
            dest = path / relative
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(bridge)
            dest.chmod(0o755)
        (path / "payload.txt").write_text("old static content\n", encoding="utf-8")

    def prepare(self):
        return self.m._prepare_cache_retirements(
            ((self.old, self.target),), current_install=self.current,
            preparation_root=self.root / "repeat")

    def test_normal_repeat_preserves_tree_identity_and_modes(self):
        plans = self.prepare()
        self.m._publish_retirement_targets(plans)
        self.m._publish_retirement_aliases(plans)
        self.m._verify_retirement_descriptors(self.m._retirement_descriptors(plans))
        self.assertEqual(self.old.resolve(), self.target)
        self.assertEqual(self.m.warm_tree_state(self.target), self.before)

    def test_unchanged_bridges_need_no_normalization_copy(self):
        with mock.patch.object(self.m.shutil, "copytree", wraps=shutil.copytree) as copies:
            plans = self.prepare()
        self.m._publish_retirement_targets(plans)
        self.assertEqual(self.m.warm_tree_state(self.target), self.before)
        self.assertEqual(copies.call_count, 0, "already normalized tree was copied again")
        self.assertFalse((self.root / "repeat").exists())

    def test_changed_bytes_or_mode_are_normalized_without_mutating_source(self):
        bridge = self.current / self.m.LIVE_SESSION_BRIDGE_FILES[0]
        for change in ("bytes", "mode"):
            with self.subTest(change=change):
                if change == "bytes":
                    bridge.write_bytes(b"new bridge\n")
                else:
                    bridge.chmod(0o700)
                plans = self.prepare()
                self.assertNotEqual(plans[0].target, self.target)
                self.assertEqual(self.m._snapshot_file(plans[0].source / self.m.LIVE_SESSION_BRIDGE_FILES[0]),
                                 self.m._snapshot_file(bridge))
                self.assertEqual(self.m.warm_tree_state(self.target), self.before)
                self.m._publish_retirement_targets(plans)
                self.assertEqual(self.m.warm_tree_state(plans[0].target).tree_sha256,
                                 plans[0].expected_tree_sha256)
                shutil.rmtree(self.root / "repeat")

    def test_bytecode_is_not_reused_as_normalized_content(self):
        cache = self.target / "__pycache__"
        cache.mkdir()
        (cache / "old.pyc").write_bytes(b"derived fixture")
        plans = self.prepare()
        self.assertTrue(plans[0].prestate.bytecode_inventory)
        self.assertFalse(self.m.warm_tree_state(plans[0].source).bytecode_inventory)
        self.assertTrue((cache / "old.pyc").exists(), "normalization changed the live source")

    def test_empty_derived_directories_still_require_normalization(self):
        for relative in ("__pycache__", "scripts/__pycache__/nested"):
            with self.subTest(relative=relative):
                directory = self.target / relative
                directory.mkdir(parents=True)
                state = self.m.warm_tree_state(self.target)
                self.assertFalse(state.bytecode_inventory)
                self.assertNotEqual(state.tree_sha256, state.normalized_tree_sha256)
                plans = self.prepare()
                self.assertEqual(plans[0].expected_tree_sha256, state.normalized_tree_sha256)
                self.assertFalse(any(p.name == "__pycache__" for p in plans[0].source.rglob("*")))
                self.assertTrue(directory.is_dir(), "normalization changed the live source")
                shutil.rmtree(self.root / "repeat")
                shutil.rmtree(self.target / ("scripts/__pycache__" if relative.startswith("scripts/") else "__pycache__"))

    def test_copy_failure_leaves_previous_alias_usable(self):
        (self.current / self.m.LIVE_SESSION_BRIDGE_FILES[0]).write_bytes(b"changed\n")
        with mock.patch.object(self.m.shutil, "copytree", side_effect=OSError("injected copy failure")):
            with self.assertRaisesRegex(OSError, "injected copy failure"):
                self.prepare()
        self.assertEqual(self.old.resolve(), self.target)
        self.assertEqual(self.m.warm_tree_state(self.old.resolve()), self.before)

    def test_changed_source_copy_must_match_observed_prestate(self):
        (self.current / self.m.LIVE_SESSION_BRIDGE_FILES[0]).write_bytes(b"changed\n")
        copytree = shutil.copytree

        def changing_copy(source, destination, *args, **kwargs):
            result = copytree(source, destination, *args, **kwargs)
            if Path(source) == self.target:
                (Path(destination) / "payload.txt").write_text("changed during copy\n", encoding="utf-8")
            return result

        with mock.patch.object(self.m.shutil, "copytree", side_effect=changing_copy):
            with self.assertRaisesRegex(self.m.InstallError, "changed.*preparation"):
                self.prepare()
        self.assertEqual(self.m.warm_tree_state(self.target), self.before)

    def test_reused_tree_drift_is_detected_at_publication(self):
        plans = self.prepare()
        (self.target / "payload.txt").write_text("outside write\n", encoding="utf-8")
        with self.assertRaisesRegex(self.m.InstallError, "conflicting bytes"):
            self.m._publish_retirement_targets(plans)
        self.assertEqual(self.old.resolve(), self.target)

    def test_empty_scope_does_not_require_bridge_sources(self):
        self.assertEqual(self.m._prepare_cache_retirements((), current_install=self.root / "missing",
                         preparation_root=self.root / "empty"), ())
        self.assertFalse((self.root / "empty").exists())


@unittest.skipIf(os.name == "nt", "POSIX stable transport fixture")
class StableProjectionTests(CodexPluginInstallFixture, unittest.TestCase):
    hook_protocol = "stable-v1"

    def test_one_read_per_tree_and_fresh_checks_after_projection(self):
        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        m = load_installer()
        installed = Path(json.loads(first.stdout)["installed_path"])
        old = m._canonical_cache_root() / "0.0.7"
        shutil.copytree(installed, old)
        descriptor = old / ".codex-plugin/plugin.json"
        value = json.loads(descriptor.read_text(encoding="utf-8"))
        value["version"] = old.name
        descriptor.write_text(json.dumps(value), encoding="utf-8")
        plans = m._prepare_cache_retirements(((old, old),), current_install=installed,
                                            preparation_root=self.root / "retire")
        m._publish_retirement_targets(plans)
        m._publish_retirement_aliases(plans)
        with mock.patch.dict("os.environ", {"FAKE_CODEX_STATE": str(self.state)}):
            with mock.patch.object(m, "warm_tree_state", wraps=m.warm_tree_state) as reads:
                projection = m._stable_entry_migration_gate(self.artifact / "plugins/sulde",
                    self.kb_home, str(self.fake), m.run_command, platform="posix")
            self.assertEqual(projection["status"], "stable_update")
            # Independent effect-boundary recheck remains a real read.
            target = plans[0].target
            (target / "late.txt").write_text("late change\n", encoding="utf-8")
            with self.assertRaisesRegex(m.InstallError, "changed before prune"):
                m._recheck_stable_entry_before_prune(projection, str(self.fake), m.run_command)
            with self.assertRaisesRegex(m.InstallError, "migration_required"):
                m._stable_entry_migration_gate(self.artifact / "plugins/sulde",
                    self.kb_home, str(self.fake), m.run_command, platform="posix")
            self.assertEqual(reads.call_count, 2, "one projection read a historical tree more than once")


@unittest.skipIf(os.name == "nt", "fixture uses a POSIX executable shim")
class RetirementInstallTests(CodexPluginInstallFixture, unittest.TestCase):
    def test_controlled_source_survives_update_crash_and_recovery(self):
        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        m = load_installer()
        installed = Path(json.loads(first.stdout)["installed_path"])
        old = m._canonical_cache_root() / "0.0.7"
        shutil.copytree(installed, old)
        descriptor = old / ".codex-plugin/plugin.json"
        value = json.loads(descriptor.read_text(encoding="utf-8")); value["version"] = old.name
        descriptor.write_text(json.dumps(value), encoding="utf-8")
        second = self.run_installer()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertTrue(old.is_symlink())
        target = old.resolve()
        before = m.warm_tree_state(target)
        failed = self.run_installer(failpoint="registry.after_remove")
        self.assertEqual(failed.returncode, 86, failed.stderr)
        self.assertTrue((self.kb_home / ".install-recovery/active.json").is_file())
        recovered = self.run_installer(recover_only=True)
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(old.resolve(), target)
        self.assertEqual(m.warm_tree_state(target), before)
        self.assertTrue((old / "scripts/run-hook.sh").is_file())
        self.assertFalse((self.kb_home / ".install-recovery/active.json").exists())


@unittest.skipUnless(os.environ.get("LIVE_FIXED_INSTALL_TEST_CODEX"), "explicit isolated native CLI required")
class NativeRetirementInstallTests(RetirementInstallTests):
    """Same update/crash/recovery assertions with the actual native registry."""
    def setUp(self):
        executable = os.environ["LIVE_FIXED_INSTALL_TEST_CODEX"]
        super().setUp()
        self.fake = Path(executable)

    def prepare_artifact(self):
        from tests.test_fixed_hook_install import FixedInstallTests
        FixedInstallTests.prepare_artifact(self)


if __name__ == "__main__":
    unittest.main()
