"""Artifact contract + real native registry faults; no production state/model."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts/kb"), str(ROOT / "scripts/release")]
import codex_hook_package as package
import codex_hook_trust as trust
import fixed_codex_hooks as fixed
import install_codex_plugin as installer
import install_transaction_journal as journal
from tests import test_install_transaction_journal as journal_fixture


def fixture(root):
    market = root / "market"
    source = ROOT / "integrations/codex/plugins/sulde-hooks"
    shutil.copytree(source, market / "plugins/sulde-hooks")
    content = market / "plugins/sulde"
    (content / ".codex-plugin").mkdir(parents=True)
    (content / ".codex-plugin/plugin.json").write_text(json.dumps({"name": "sulde",
        "version": "1.0.0", "description": "isolated content"}), encoding="utf-8")
    surface = (source / "hooks/hooks.json").read_bytes()
    (content / package.SURFACE).write_bytes(surface)
    binding = {"schema": package.SCHEMA, "plugin_id": package.SELECTOR, "version": package.VERSION,
               "tree_sha256": package.digest(source), "surface_sha256": hashlib.sha256(surface).hexdigest()}
    (content / package.BINDING).write_text(json.dumps(binding), encoding="utf-8")
    (market / ".agents/plugins").mkdir(parents=True)
    (market / ".agents/plugins/marketplace.json").write_text(json.dumps({"name": "sulde-local",
        "plugins": [{"name": name, "source": {"source": "local", "path": "./plugins/" + name}}
                    for name in ("sulde", "sulde-hooks")]}), encoding="utf-8")
    return market, content, binding


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.market, self.content, self.binding = fixture(self.root)

    def test_normal_and_content_change_keep_fixed_identity(self):
        fixed_root = self.market / "plugins/sulde-hooks"
        package.validate(fixed_root, package.read_binding(self.content))
        (self.content / "changed.txt").write_text("content update", encoding="utf-8")
        self.assertEqual(package.digest(fixed_root), self.binding["tree_sha256"])
        self.assertFalse((self.content / "hooks/hooks.json").exists())

    def test_fixed_root_symlink_and_extra_payload_are_rejected(self):
        root = self.market / "plugins/sulde-hooks"
        link = self.root / "alias"
        link.symlink_to(root, target_is_directory=True)
        with self.assertRaises(ValueError):
            package.validate(link, self.binding)
        (root / "runtime.py").write_text("pass", encoding="utf-8")
        with self.assertRaises(ValueError):
            package.validate(root, self.binding)

    def test_duplicate_native_surface_and_binding_drift_are_rejected(self):
        surface = self.content / "hooks/hooks.json"
        surface.parent.mkdir()
        surface.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "still declares"):
            package.read_binding(self.content)
        surface.unlink()
        (self.content / package.SURFACE).write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "drifted"):
            package.read_binding(self.content)

    def test_bundled_installation_cannot_claim_an_ordinary_fixed_update(self):
        previous = self.root / "old-content"
        previous.mkdir()
        with mock.patch.object(installer, "_stable_registry_installation", return_value=("old", previous)), \
                mock.patch.object(installer, "_canonical_cache_path", return_value=previous), \
                self.assertRaisesRegex(installer.InstallError, "migration_required|one maintenance transition"):
            installer._stable_entry_migration_gate(self.content, self.root / "kb", "fixture",
                lambda *a, **kw: self.fail("registry mutated"), platform="posix")

    def test_native_projection_detects_cross_package_duplicate_hooks(self):
        from tests.test_codex_hook_trust import inventory
        payload = inventory(self.root, self.content)
        extra = copy.deepcopy(payload["data"][0]["hooks"])
        for row in extra:
            row.update(pluginId=package.SELECTOR, key=row["key"].replace(trust.PLUGIN, package.SELECTOR))
        payload["data"][0]["hooks"].extend(extra)
        result = installer._codex_hook_trust_projection(payload, cwd=self.root)
        self.assertEqual(set(result["duplicate_events"]), set(trust.EVENTS))
        with self.assertRaisesRegex(trust.TrustError, "both bundled"):
            trust.definitions(payload, cwd=self.root, plugin_root=self.content, plugin_id=package.SELECTOR)

    def test_staging_emits_fixed_package_without_content_hooks(self):
        output = self.root / "staged"
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/release/stage_plugin.py"),
            "--target", "codex", "--output", str(output)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr)
        content = output / "plugins/sulde"
        binding = package.read_binding(content)
        self.assertEqual(binding, self.binding)
        package.validate(output / "plugins/sulde-hooks", binding)
        installer.validate_staged_marketplace(output, expected_version=installer.plugin_version())


@unittest.skipUnless(os.environ.get("LIVE_HANDOFF_TEST_CODEX"), "explicit isolated native CLI required")
class NativeFixedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fixed-native-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "codex"
        self.home.mkdir()
        self.market, self.content, self.binding = fixture(self.root)
        self.cli = os.environ["LIVE_HANDOFF_TEST_CODEX"]
        environment = {"HOME": str(self.root), "CODEX_HOME": str(self.home),
            "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        patch = mock.patch.dict(os.environ, environment, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        installer._registry_add_marketplace(self.cli, self.market, self.runner)
        self.plan = fixed.prepare(codex=self.cli, content=self.content, codex_home=self.home, cwd=self.root)
        self.old_tree, self.launcher = self.root / "old", self.root / "launcher"

    def runner(self, command, **kwargs):
        return subprocess.run(command, cwd=self.root, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", **kwargs)

    def transaction(self, trust_plan=None):
        descriptor = journal_fixture.InstallTransactionJournalTests.descriptor(self)
        descriptor["expected_postconditions"]["fixed_hook_package"] = self.plan
        if trust_plan:
            descriptor["expected_postconditions"]["hook_trust"] = trust_plan
        tx = journal.begin_transaction(self.root / "recovery", descriptor, snapshot_paths=())
        tx.append("prepared")
        return tx

    def install(self, tx, runner=None):
        fixed.install(self.plan, codex=self.cli, cwd=self.root, runner=runner or self.runner, transaction=tx)

    def test_normal_install_repeat_and_rollback_preserve_directory(self):
        tx = self.transaction()
        self.install(tx)
        root = Path(self.plan["root"])
        original = fixed._state(root, self.binding)
        again = fixed.prepare(codex=self.cli, content=self.content, codex_home=self.home, cwd=self.root)
        fixed.install(again, codex=self.cli, cwd=self.root,
                      runner=lambda *a, **kw: self.fail("fixed package was reinstalled"))
        fixed.restore(tx, codex=self.cli, cwd=self.root)
        fixed.restore(tx, codex=self.cli, cwd=self.root, readonly=True)
        self.assertEqual(fixed._state(root, self.binding), original)
        with trust.NativeClient(self.cli) as c:
            self.assertIs(fixed._read(c, self.plan, self.root)["enabled"], False)
        # Retained disabled package is reused, never installed a second time.
        again = fixed.prepare(codex=self.cli, content=self.content, codex_home=self.home, cwd=self.root)
        fixed.install(again, codex=self.cli, cwd=self.root,
                      runner=lambda *a, **kw: self.fail("retained package was reinstalled"))
        self.assertEqual(fixed._state(root, self.binding), original)

    def test_failure_before_native_add_has_no_registration_effect(self):
        tx = self.transaction()
        with self.assertRaisesRegex(OSError, "injected"):
            self.install(tx, lambda *a, **kw: (_ for _ in ()).throw(OSError("injected")))
        fixed.restore(tx, codex=self.cli, cwd=self.root)
        self.assertFalse(Path(self.plan["root"]).exists())

    def test_lost_native_reply_does_not_claim_or_compensate_unowned_write(self):
        tx = self.transaction()
        def lost(*a, **kw):
            self.runner(*a, **kw)
            raise OSError("lost reply")
        with self.assertRaisesRegex(OSError, "lost"):
            self.install(tx, lost)
        with self.assertRaisesRegex(trust.TrustError, "conflict"):
            fixed.restore(tx, codex=self.cli, cwd=self.root)
        fixed.verify(self.plan, codex=self.cli, cwd=self.root)
        self.assertEqual(list(tx.transaction_root.glob("hook-trust-fixed-ack-*")), [])

    def test_user_config_change_is_not_overwritten(self):
        tx = self.transaction()
        self.install(tx)
        with trust.NativeClient(self.cli) as c:
            state = fixed._read(c, self.plan, self.root)
            fixed._write(c, self.plan, state, None)
        with self.assertRaisesRegex(trust.TrustError, "conflict"):
            fixed.restore(tx, codex=self.cli, cwd=self.root)
        with trust.NativeClient(self.cli) as c:
            self.assertIsNone(fixed._read(c, self.plan, self.root)["enabled"])

    def test_native_null_trust_rollback_and_unchanged_no_write(self):
        self.install(None)
        root = Path(self.plan["root"])
        plan = trust.prepare_plan(codex=self.cli, config_file=self.home / "config.toml",
            artifact_tree_sha256="a" * 64, candidate_environment=dict(os.environ),
            candidate_root=root, candidate_cwd=self.root, production_cwd=self.root,
            production_environment=dict(os.environ), plugin_id=package.SELECTOR)
        self.assertEqual(set(plan["previous"].values()), {None})
        tx = self.transaction(plan)
        tx.append("launcher_published")
        trust.apply(tx, codex=self.cli, cwd=self.root, plugin_root=root)
        # Repeated exact approval does not refresh fixed-package trust.
        same = copy.deepcopy(plan)
        same["previous"] = trust.desired(plan)
        descriptor = journal_fixture.InstallTransactionJournalTests.descriptor(self, "b" * 32)
        descriptor["expected_postconditions"]["hook_trust"] = same
        noop = journal.begin_transaction(self.root / "repeat-recovery", descriptor, snapshot_paths=())
        noop.append("prepared")
        noop.append("launcher_published")
        class ReadOnlyClient(trust.NativeClient):
            def call(self, method, params):
                if method == "config/batchWrite":
                    raise AssertionError("fixed trust was refreshed")
                return super().call(method, params)
        trust.apply(noop, codex=self.cli, cwd=self.root, plugin_root=root, client_factory=ReadOnlyClient)
        self.assertEqual(noop.stage, "launcher_published")
        trust.restore(tx, codex=self.cli, cwd=self.root)
        trust.verify_previous(plan, codex=self.cli, cwd=self.root)


if __name__ == "__main__":
    unittest.main()
