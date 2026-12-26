"""Configuration drift and Hook attribution at existing release boundaries."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts/kb"), str(ROOT / "scripts/release")]
import candidate_codex_plugin as candidate
import codex_hook_trust as trust
import install_codex_plugin as installer


class ReleaseDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "codex-home"
        self.home.mkdir()

    def snapshot(self):
        with mock.patch.object(installer, "default_codex_home", return_value=self.home), \
                mock.patch.object(installer, "current_marketplace_root", return_value=None), \
                mock.patch.object(installer, "current_plugin_installation", return_value=None):
            return installer.deployment_cas_snapshot(self.root / "kb", "/fixture/codex")

    def test_configuration_source_and_bytes_are_bound_without_exposing_contents(self):
        config = self.home / "config.toml"
        missing = self.snapshot()
        original = 'unknown_private_field = "must-not-appear-in-evidence"\n'
        config.write_text(original, encoding="utf-8")
        before = self.snapshot()
        self.assertNotEqual(missing, before)
        self.assertEqual(before["configuration"]["codex_home"], str(self.home))
        self.assertEqual(before, self.snapshot())
        self.assertNotIn("must-not-appear", json.dumps(before))
        config.write_text(original + "another_unknown_field = true\n", encoding="utf-8")
        self.assertNotEqual(before, self.snapshot())
        self.assertIn(original, config.read_text(encoding="utf-8"))

    def test_verify_consumes_prepare_config_identity_before_environment_setup(self):
        config = self.home / "config.toml"
        config.write_text('unknown_user_field = "old"\n', encoding="utf-8")
        before = self.snapshot()
        slot = self.root / "candidate"
        slot.mkdir()
        state = {"schema": candidate.STATE_SCHEMA, "status": "prepared", "python": {},
            "codex": {"executable": "/fixture/codex", "executable_sha256": "a" * 64,
                      "version": installer.AUDITED_CODEX_VERSION},
            "prepare_live_observation": before}
        candidate._write_state(slot, state)
        identity = {"codex_command": "/fixture/codex", "codex_command_sha256": "a" * 64}
        for changed in (False, True):
            if changed:
                config.write_text('unknown_user_field = "new"\n', encoding="utf-8")
            with self.subTest(changed=changed), \
                    mock.patch.object(installer, "_codex_command_identity", return_value=identity), \
                    mock.patch.object(installer, "_codex_version_preflight", return_value=installer.AUDITED_CODEX_VERSION), \
                    mock.patch.object(installer, "deployment_cas_snapshot", return_value=self.snapshot()), \
                    mock.patch.object(candidate, "validate_python", side_effect=candidate.CandidateError("normal dependency boundary reached")) as python, \
                    mock.patch.object(candidate, "_candidate_environment") as environment:
                with self.assertRaisesRegex(candidate.CandidateError,
                        "changed after preparation" if changed else "normal dependency boundary reached"):
                    candidate.verify(candidate_home=self.root, candidate_id=slot.name)
                self.assertEqual(python.call_count, 0 if changed else 1)
                environment.assert_not_called()
        self.assertEqual(config.read_text(encoding="utf-8"), 'unknown_user_field = "new"\n')

    def test_linked_configuration_binds_target_contents_as_well_as_source(self):
        config = self.home / "config.toml"
        config.write_text('unknown_field = "original"\n', encoding="utf-8")
        normal = self.snapshot()["configuration"]["sha256"]
        self.assertIsNotNone(normal)
        target = self.root / "settings.toml"
        config.rename(target)
        try:
            config.symlink_to(target)
        except OSError as error:
            self.skipTest(f"native config symlink unavailable: {type(error).__name__}")
        before = self.snapshot()
        self.assertEqual(before["configuration"]["sha256"], normal)
        target.write_text('unknown_field = "changed"\n', encoding="utf-8")
        self.assertNotEqual(before, self.snapshot())

    def test_inventory_status_is_sulde_scoped_and_preserves_third_party_owners(self):
        current = "sha256:" + "a" * 64 + "/sha256:" + "b" * 64
        approved = "sha256:" + "c" * 64 + "/sha256:" + "d" * 64
        hooks = [{"key": event, "eventName": event, "pluginId": "sulde-hooks@sulde-local",
            "source": "plugin", "handlerType": "command", "enabled": True,
            "trustStatus": "trusted", "currentHash": current} for event in trust.EVENTS]
        hooks += [{"key": "third-" + event, "eventName": event,
            "pluginId": "understand-anything@understand-anything", "enabled": True,
            "trustStatus": "modified", "currentHash": current} for event in ("sessionStart", "postToolUse")]
        payload = {"data": [{"cwd": str(self.root), "hooks": hooks, "errors": [], "warnings": []}]}
        before = copy.deepcopy(payload)
        values = {hook["key"]: current if hook["pluginId"].startswith("sulde-") else approved for hook in hooks}
        result = installer._codex_hook_trust_projection(payload, cwd=self.root, trusted_values=values)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["other_unrunnable_hook_count"], 2)
        self.assertEqual(len(result["hook_owners"]), 8)
        third = [row for row in result["hook_owners"] if row["plugin_id"].startswith("understand")]
        self.assertEqual({row["event_name"] for row in third}, {"sessionStart", "postToolUse"})
        self.assertTrue(all(row["hash_comparison"]["status"] == "definition_and_content_changed" for row in third))
        self.assertFalse(result["historical_session_bound"])
        self.assertFalse(result["trust_write_performed"])
        self.assertEqual(payload, before)

    def test_native_hash_components_legacy_missing_and_content_only_change(self):
        definition, content = "sha256:" + "a" * 64, "sha256:" + "b" * 64
        current = definition + "/" + content
        for approved, expected in ((current, "matches"), (definition, "content_approval_missing"),
                (definition + "/sha256:" + "c" * 64, "content_changed"),
                ("sha256:" + "d" * 64 + "/" + content, "definition_changed"),
                (None, "not_approved")):
            self.assertEqual(trust.hash_comparison(current, approved)["status"], expected)
        self.assertEqual(trust.hash_comparison(current, None, observed=False)["status"], "approval_unobserved")


if __name__ == "__main__":
    unittest.main()
