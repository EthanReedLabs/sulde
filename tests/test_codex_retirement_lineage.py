"""Historical cache absence differs from drift and current publication failure."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.test_codex_plugin_install import load_installer


class RetirementLineageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.env = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "codex")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.installer = load_installer()
        self.alias = self.installer._canonical_cache_path("0.0.7")
        self.alias.parent.mkdir(parents=True)
        self.target = self.root / "codex/plugins/retired/sulde-local/sulde/old"
        (self.target / ".codex-plugin").mkdir(parents=True)
        (self.target / ".codex-plugin/plugin.json").write_text(
            json.dumps({"name": "sulde", "version": "0.0.7"}), encoding="utf-8")
        digest = self.installer.warm_tree_state(self.target).tree_sha256
        self.record = self.target.with_suffix(".retirement.json")
        self.record.write_text(json.dumps({"schema": "sulde-retired-codex-cache-v1",
            "alias": str(self.alias), "target": str(self.target), "tree_sha256": digest}), encoding="utf-8")
        self.row = {"alias": str(self.alias), "target": str(self.target), "record": str(self.record),
                    "version": "0.0.7", "retired_tree_sha256": digest}
        self.alias.symlink_to(self.target, target_is_directory=True)

    def verify_history(self):
        self.installer._verify_retirement_descriptors([self.row], allow_absent_aliases=True)

    def test_present_alias_and_absent_alias_preserve_verified_bytes(self):
        before = self.record.read_bytes()
        self.verify_history()
        self.alias.unlink()
        self.verify_history()
        self.assertFalse(self.alias.exists())
        self.assertFalse(self.alias.is_symlink())
        self.assertEqual(self.record.read_bytes(), before)

    def test_current_publication_still_requires_alias(self):
        self.installer._verify_retirement_descriptors([self.row])
        self.alias.unlink()
        with self.assertRaisesRegex(self.installer.InstallError, "alias authority"):
            self.installer._verify_retirement_descriptors([self.row])

    def test_present_nonlink_is_not_absence(self):
        self.alias.unlink()
        self.alias.mkdir()
        with self.assertRaisesRegex(self.installer.InstallError, "alias authority"):
            self.verify_history()

    def test_dangling_wrong_link_is_not_absence(self):
        self.alias.unlink()
        self.alias.symlink_to(self.root / "missing")
        with self.assertRaisesRegex(self.installer.InstallError, "alias target"):
            self.verify_history()

    def test_absent_alias_does_not_accept_changed_target(self):
        self.alias.unlink()
        (self.target / "untrusted.py").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(self.installer.InstallError, "tree differs"):
            self.verify_history()

    def test_absent_alias_does_not_accept_changed_record(self):
        self.alias.unlink()
        record = json.loads(self.record.read_text(encoding="utf-8"))
        record["tree_sha256"] = "0" * 64
        self.record.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(self.installer.InstallError, "record differs"):
            self.verify_history()

    def test_absent_alias_does_not_accept_missing_target(self):
        self.alias.unlink()
        self.target.rename(self.target.with_name("moved"))
        with self.assertRaises(self.installer.InstallError):
            self.verify_history()

    def test_absence_cannot_authorize_an_out_of_inventory_path(self):
        self.row["alias"] = str(self.root / "elsewhere")
        with self.assertRaisesRegex(self.installer.InstallError, "alias authority"):
            self.verify_history()


if __name__ == "__main__":
    unittest.main()
