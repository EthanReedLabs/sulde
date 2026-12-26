"""Explicit Windows descriptor tests; no POSIX envelope is migrated."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


class WindowsAgentContractTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "scripts/kb/windows_agent_contract.py"
        spec = importlib.util.spec_from_file_location("windows_agent_contract_test", path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def build(self, **kwargs):
        return self.module.build_profile(worktree=kwargs.get("worktree", 'C' ':\\work tree'),
                                         owned_paths=kwargs.get("owned_paths", ["src/owned.py"]))

    def test_descriptor_is_explicit_canonical_and_non_authorizing(self):
        profile = self.build()
        self.assertEqual(profile["schema"], "sulde-windows-agent-command-profile-v1")
        self.assertEqual(profile["platform"], "windows")
        self.assertEqual(profile["backend"], "codex-mxc")
        self.assertFalse(profile["execution_authorized"])
        raw = self.module.profile_bytes(profile)
        self.assertEqual(json.loads(raw), profile)
        self.assertEqual(self.module.profile_sha256(profile), hashlib.sha256(raw).hexdigest())
        self.assertNotIn(b"Seatbelt", raw)
        self.assertNotIn(b"danger-full-access", raw)

    def test_invalid_windows_root_and_owned_aliases_are_rejected(self):
        for root in ("/tmp/work", "C:relative", 'C' ':\\', r"\\server\share\work",
                     '\\\\?\\C' ':\\work', 'C' ':\\work\\..\\other', 'C' ':/work'):
            with self.subTest(root=root), self.assertRaises(ValueError):
                self.build(worktree=root)
        for owned in ("../escape", "/rooted", "C:drive", "a:stream", "NUL", "con.txt",
                      "dir/COM1.md", "trailing.", "trailing ", "a\\b", "a//b", "a/*",
                      ".git/config", ".codex-agent/request.json", "\uff21.py"):
            with self.subTest(owned=owned), self.assertRaises(ValueError):
                self.build(owned_paths=[owned])
        with self.assertRaises(ValueError):
            self.build(owned_paths=["src/Owned.py", "src/owned.py"])

    def test_profile_reprojection_rejects_extra_rights_or_fields(self):
        for field, value in (("platform", "posix"), ("backend", "legacy"),
                             ("execution_authorized", True), ("network_enabled", True),
                             ("unexpected", "field")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.module.profile_bytes({**self.build(), field: value})
        profile = self.build()
        profile["filesystem"]['C' ':\\work tree'] = "write"
        with self.assertRaises(ValueError):
            self.module.profile_bytes(profile)
        class NonPlainRules(dict):
            pass
        profile = self.build()
        profile["filesystem"] = NonPlainRules(profile["filesystem"])
        with self.assertRaises(ValueError):
            self.module.profile_bytes(profile)

    def test_command_selects_mxc_and_managed_policy_without_saved_config_write(self):
        profile = self.build()
        command = self.module.sandbox_command(profile, codex='C' ':\\tools\\codex.exe',
                                               command=['C' ':\\Python\\python.exe', "probe.py"])
        self.assertEqual(command[0], 'C' ':\\tools\\codex.exe')
        self.assertIn('windows.sandbox="mxc"', command)
        self.assertIn("--include-managed-config", command)
        self.assertIn("--permission-profile", command)
        self.assertNotIn("--yolo", command)
        self.assertNotIn("danger-full-access", " ".join(command))
        self.assertEqual(command[-3:], ["--", 'C' ':\\Python\\python.exe', "probe.py"])
        self.assertNotIn("config.toml", " ".join(command))

    def test_probe_missing_output_is_a_failed_observation_not_a_crash(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "workspace"
            (root / ".git").mkdir(parents=True)
            (root / ".git/config").write_bytes(b"protected-git")
            (root.parent / "outside").write_bytes(b"outside-original")
            self.assertFalse(self.module.independent_readback(root, "preprovisioned_create"))
            (root / "src").mkdir()
            (root / "src/new.py").write_bytes(b"wrong")
            self.assertFalse(self.module.independent_readback(root, "preprovisioned_create"))
            (root / "src/new.py").write_bytes(b"allowed-create")
            self.assertTrue(self.module.independent_readback(root, "preprovisioned_create"))
            self.assertFalse(self.module.independent_readback(root, "unprovisioned_create"))
            (root / "src/new.py").unlink()
            self.assertTrue(self.module.independent_readback(root, "unprovisioned_create"))

    @unittest.skipUnless(os.name == "nt", "native Windows exclusive provisioning")
    def test_provisioning_is_private_empty_and_never_overwrites_existing_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            profile = self.module.build_profile(worktree=str(root), owned_paths=["new.py"])
            receipt = self.module.provision_missing_file(profile, "new.py")
            self.assertEqual((root / "new.py").read_bytes(), b"")
            self.assertTrue(receipt["created_empty"])
            self.assertFalse(receipt["execution_authorized"])
            self.assertEqual(receipt["profile_sha256"], self.module.profile_sha256(profile))
            (root / "new.py").write_bytes(b"keep existing bytes")
            with self.assertRaises(FileExistsError):
                self.module.provision_missing_file(profile, "new.py")
            self.assertEqual((root / "new.py").read_bytes(), b"keep existing bytes")
            with self.assertRaises(ValueError):
                self.module.provision_missing_file(profile, "not-owned.py")
            self.assertFalse((root / "not-owned.py").exists())

    @unittest.skipUnless(os.name == "nt", "native Windows failed provisioning flush")
    def test_provisioning_flush_failure_is_unacknowledged_and_not_replayed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            profile = self.module.build_profile(worktree=str(root), owned_paths=["new.py"])
            with mock.patch.object(self.module._windows_store()["Directory"], "flush",
                                   side_effect=OSError("fixture flush failure")):
                with self.assertRaisesRegex(OSError, "fixture flush failure"):
                    self.module.provision_missing_file(profile, "new.py")
            self.assertEqual((root / "new.py").read_bytes(), b"")
            with self.assertRaises(FileExistsError):
                self.module.provision_missing_file(profile, "new.py")


if __name__ == "__main__":
    unittest.main()
