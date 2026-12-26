from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import sys
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
JOURNAL = ROOT / "scripts" / "release" / "install_transaction_journal.py"
sys.path.insert(0, str(ROOT / "scripts/kb"))


def load_journal():
    spec = importlib.util.spec_from_file_location("test_install_transaction_journal", JOURNAL)
    if spec is None or spec.loader is None:
        raise RuntimeError("install_transaction_journal.py cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InstallTransactionJournalTests(unittest.TestCase):
    def test_snapshot_reads_exact_crlf_nul_and_ctrl_z_bytes(self):
        journal = load_journal()
        payload = bytes(range(256)) + b"\r\n\x1a\x00end\r\n"
        source = self.old_tree / "runtime.py"
        source.write_bytes(payload)
        content, _mode = journal._source_file(source)
        self.assertEqual(content, payload)
        private = self.recovery / "private-record"
        journal._atomic_write(private, payload)
        self.assertEqual(journal._read_secure(private), payload)
        self.assertEqual(private.read_bytes(), payload)

    def test_directory_sync_does_not_suppress_missing_target(self):
        journal = load_journal()
        with self.assertRaises(OSError):
            journal._fsync_directory(self.root / "absent")

    @unittest.skipUnless(os.name == "nt", "Windows private recovery DACL")
    def test_windows_existing_untrusted_directory_is_rejected_not_repaired(self):
        journal = load_journal()
        from tests.windows_acl_fixture import private_directory, set_dacl
        from windows_secure_store import current_sid
        directory = private_directory(self.root / "unsafe-recovery")
        set_dacl(directory, f"D:P(A;;FA;;;{current_sid()})(A;;FW;;;WD)")
        for _ in range(2):
            with self.assertRaisesRegex(journal.JournalError, "privacy"):
                journal.begin_transaction(directory, self.descriptor(), snapshot_paths=(self.launcher,))
        self.assertEqual(list(directory.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows private recovery DACL")
    def test_windows_recovery_revalidates_directory_and_leaf_acl_drift(self):
        journal = load_journal()
        from tests.windows_acl_fixture import set_dacl
        from windows_secure_store import current_sid
        for target in ("transaction_root", "active_path", "journal_path", "snapshot_root"):
            with self.subTest(target=target):
                recovery = self.root / target
                transaction = journal.begin_transaction(recovery, self.descriptor(), snapshot_paths=(self.launcher,))
                transaction.append("prepared")
                path = getattr(transaction, target)
                before = transaction.active_path.read_bytes()
                access = "FW" if path.is_dir() else "FR"
                set_dacl(path, f"D:P(A;;FA;;;{current_sid()})(A;;{access};;;WD)")
                with self.assertRaisesRegex(journal.JournalError, "privacy"):
                    journal.load_active_transaction(recovery)
                self.assertEqual(transaction.active_path.read_bytes(), before)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.recovery = self.root / "kb" / ".install-recovery"
        self.old_tree = self.root / "old-plugin"
        self.old_tree.mkdir()
        (self.old_tree / "runtime.py").write_bytes(b"old runtime\r\n")
        (self.old_tree / "runtime.py").chmod(0o640)
        self.old_runtime_mode = (self.old_tree / "runtime.py").stat().st_mode & 0o777
        self.launcher = self.root / "kb" / "bin" / "launcher"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_bytes(b"old launcher\n")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def descriptor(self, transaction_id: str = "a" * 32) -> dict[str, object]:
        digest = "1" * 64
        return {
            "transaction_id": transaction_id,
            "old_generation": "0.2.4:" + "0" * 64,
            "new_generation": "0.2.5:" + digest,
            "artifact": {"path": str(self.root / "artifact"), "tree_sha256": digest},
            "runtime": {"path": str(self.root / "new-plugin"), "tree_sha256": digest},
            "registry": {
                "codex_command": str(self.root / "fake-codex"),
                "old_marketplace": str(self.root / "old-artifact"),
                "old_version": "0.2.4",
                "old_installed_path": str(self.old_tree),
                "new_marketplace": str(self.root / "artifact"),
                "new_version": "0.2.5",
            },
            "launcher": {"path": str(self.launcher), "new_generation": "0.2.5:" + digest},
            "deployment": {
                "path": str(self.root / "kb" / "deployment-generation.json"),
                "new_generation": "0.2.5:" + digest,
            },
            "installed_tree": {"path": str(self.root / "new-plugin"), "tree_sha256": digest},
            "expected_postconditions": {
                "provider": "codex",
                "platform": "windows",
                "generation": "0.2.5:" + digest,
                "runtime_tree_sha256": digest,
            },
        }

    def test_owner_only_content_addressed_snapshot_and_monotonic_journal(self) -> None:
        journal = load_journal()
        transaction = journal.begin_transaction(
            self.recovery,
            self.descriptor(),
            snapshot_paths=(self.old_tree, self.launcher, self.root / "missing"),
        )
        transaction.append("prepared")
        transaction.append("registry_remove_started")
        transaction.append("registry_removed")

        loaded = journal.load_active_transaction(self.recovery)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.transaction_id, "a" * 32)
        self.assertEqual(loaded.stage, "registry_removed")
        self.assertEqual(loaded.descriptor["snapshot_sha256"], loaded.snapshot_sha256)
        self.assertTrue(loaded.verify_snapshot())
        self.assertEqual(loaded.read_records()[-1]["stage"], "registry_removed")
        self.assertTrue(loaded.journal_path.read_bytes().endswith(b"\n"))
        if os.name != "nt":
            self.assertEqual(loaded.transaction_root.stat().st_mode & 0o777, 0o700)
            for path in (loaded.descriptor_path, loaded.journal_path, loaded.active_path):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.stat().st_nlink, 1)

        with self.assertRaisesRegex(journal.JournalError, "monotonic"):
            loaded.append("registry_remove_started")

    def test_snapshot_restore_is_byte_and_mode_exact_and_idempotent(self) -> None:
        journal = load_journal()
        transaction = journal.begin_transaction(
            self.recovery,
            self.descriptor(),
            snapshot_paths=(self.old_tree, self.launcher, self.root / "missing"),
        )
        transaction.append("prepared")
        (self.old_tree / "runtime.py").write_bytes(b"new bytes\n")
        (self.old_tree / "extra").write_bytes(b"remove me")
        self.launcher.write_bytes(b"new launcher\n")
        (self.root / "missing").write_bytes(b"new file")

        transaction.restore_snapshot()
        transaction.restore_snapshot()
        self.assertEqual((self.old_tree / "runtime.py").read_bytes(), b"old runtime\r\n")
        self.assertEqual((self.old_tree / "runtime.py").stat().st_mode & 0o777, self.old_runtime_mode)
        self.assertFalse((self.old_tree / "extra").exists())
        self.assertEqual(self.launcher.read_bytes(), b"old launcher\n")
        self.assertFalse((self.root / "missing").exists())
        self.assertTrue(transaction.verify_restored_snapshot())

    @unittest.skipUnless(os.name == "nt", "Windows held-directory deletion semantics")
    def test_windows_held_same_version_cache_recovers_exactly_without_replacing_root(self):
        from tests.windows_cache_fixture import held_directory
        journal = load_journal()
        descriptor = self.descriptor()
        descriptor["registry"]["old_version"] = descriptor["registry"]["new_version"]
        transaction = journal.begin_transaction(self.recovery, descriptor,
                                                snapshot_paths=(self.old_tree, self.launcher))
        transaction.append("prepared")
        identity = self.old_tree.stat().st_ino
        # Valid normal control: journal capture and readback work before the
        # external native-cache boundary partially removes this directory.
        self.assertTrue(transaction.verify_restored_snapshot())
        with held_directory(self.old_tree):
            with self.assertRaises(OSError) as blocked:
                shutil.rmtree(self.old_tree)
            self.assertEqual(blocked.exception.winerror, 32)
            self.assertEqual(list(self.old_tree.iterdir()), [])
            transaction.restore_snapshot()
            self.assertTrue(transaction.verify_restored_snapshot())
            self.assertEqual(self.old_tree.stat().st_ino, identity)
            transaction.restore_snapshot()
            self.assertTrue(transaction.verify_restored_snapshot())

    @unittest.skipUnless(os.name == "nt", "Windows same-version partial recovery")
    def test_windows_same_version_recovery_preserves_conflicting_user_bytes(self):
        journal = load_journal()
        descriptor = self.descriptor()
        descriptor["registry"]["old_version"] = descriptor["registry"]["new_version"]
        transaction = journal.begin_transaction(self.recovery, descriptor,
                                                snapshot_paths=(self.old_tree, self.launcher))
        transaction.append("prepared")
        changed = self.old_tree / "runtime.py"
        changed.write_bytes(b"concurrent change: do not overwrite\n")
        with self.assertRaisesRegex(journal.JournalError, "in-place.*conflict"):
            transaction.restore_snapshot()
        self.assertEqual(changed.read_bytes(), b"concurrent change: do not overwrite\n")
        self.assertEqual(transaction.stage, "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows occupied cross-version cache")
    def test_windows_cross_version_partial_cache_recovers_without_replacing_root(self):
        from tests.windows_cache_fixture import held_directory
        journal = load_journal()
        descriptor = self.descriptor()
        descriptor["registry"]["old_plugin_tree_sha256"] = "2" * 64
        descriptor["expected_postconditions"]["retirements"] = [{
            "alias": str(self.old_tree), "alias_preexisting": False,
            "prestate_tree_sha256": "2" * 64, "retired_tree_sha256": "2" * 64}]
        transaction = journal.begin_transaction(self.recovery, descriptor,
                                                snapshot_paths=(self.old_tree, self.launcher))
        transaction.append("prepared")
        identity = self.old_tree.stat().st_ino
        with held_directory(self.old_tree):
            with self.assertRaises(OSError) as blocked:
                shutil.rmtree(self.old_tree)
            self.assertEqual(blocked.exception.winerror, 32)
            self.assertEqual(list(self.old_tree.iterdir()), [])
            transaction.restore_snapshot()
            transaction.restore_snapshot()
            self.assertEqual(self.old_tree.stat().st_ino, identity)
            self.assertTrue(transaction.verify_restored_snapshot())

    @unittest.skipUnless(os.name == "nt", "Windows historical held-cache recovery")
    def test_windows_sealed_historical_cache_uses_same_matching_byte_boundary(self):
        from tests.windows_cache_fixture import held_directory
        journal = load_journal()
        historical = self.root / "historical-plugin"
        historical.mkdir()
        leaf = historical / "static.txt"
        leaf.write_bytes(b"sealed static\r\n")
        descriptor = self.descriptor()
        descriptor["expected_postconditions"]["retirements"] = [{
            "alias": str(historical), "alias_preexisting": False,
            "alias_mode": "retained_directory", "prestate_tree_sha256": "2" * 64,
            "retired_tree_sha256": "2" * 64}]
        transaction = journal.begin_transaction(self.recovery, descriptor,
            snapshot_paths=(self.old_tree, historical, self.launcher))
        transaction.append("prepared")
        identity = historical.stat().st_ino
        leaf.unlink()
        with held_directory(historical):
            transaction.restore_in_place_cache(historical)
            transaction.restore_snapshot()
            self.assertTrue(transaction.verify_restored_snapshot())
            self.assertEqual(historical.stat().st_ino, identity)
            (historical / "foreign").write_bytes(b"keep")
            with self.assertRaisesRegex(journal.JournalError, "in-place.*conflict"):
                transaction.restore_snapshot()
            self.assertEqual((historical / "foreign").read_bytes(), b"keep")
            with self.assertRaisesRegex(journal.JournalError, "lacks sealed"):
                transaction.restore_in_place_cache(self.root / "outside")

    @unittest.skipUnless(os.name == "nt", "Windows matching partial cache recovery")
    def test_windows_matching_partial_cache_resumes_with_nested_readers(self):
        from tests.windows_cache_fixture import held_directory
        journal = load_journal()
        nested = self.old_tree / "runtime"
        nested.mkdir()
        (nested / "module.py").write_bytes(b"sealed module\r\n")
        descriptor = self.descriptor()
        descriptor["registry"]["old_version"] = descriptor["registry"]["new_version"]
        transaction = journal.begin_transaction(self.recovery, descriptor, snapshot_paths=(self.old_tree,))
        transaction.append("prepared")
        missing = self.old_tree / "runtime.py"
        missing.unlink()
        identity = (self.old_tree.stat().st_ino, nested.stat().st_ino)
        with held_directory(self.old_tree), held_directory(nested):
            transaction.restore_snapshot()
            transaction.restore_snapshot()
            self.assertEqual((self.old_tree.stat().st_ino, nested.stat().st_ino), identity)
            self.assertTrue(transaction.verify_restored_snapshot())

    @unittest.skipUnless(os.name == "nt", "Windows cache conflict ownership")
    def test_windows_cache_unknown_entry_does_not_authorize_overlay(self):
        journal = load_journal()
        descriptor = self.descriptor()
        descriptor["registry"]["old_version"] = descriptor["registry"]["new_version"]
        transaction = journal.begin_transaction(self.recovery, descriptor, snapshot_paths=(self.old_tree,))
        transaction.append("prepared")
        unknown = self.old_tree / "unknown-user-file"
        unknown.write_bytes(b"keep")
        with self.assertRaisesRegex(journal.JournalError, "in-place.*conflict"):
            transaction.restore_snapshot()
        self.assertEqual(unknown.read_bytes(), b"keep")

    @unittest.skipUnless(os.name == "nt", "Windows cache hard-link ownership")
    def test_windows_cache_hardlink_does_not_authorize_overlay(self):
        journal = load_journal()
        descriptor = self.descriptor()
        descriptor["registry"]["old_version"] = descriptor["registry"]["new_version"]
        transaction = journal.begin_transaction(self.recovery, descriptor, snapshot_paths=(self.old_tree,))
        transaction.append("prepared")
        outside = self.root / "hardlink-reader"
        try:
            os.link(self.old_tree / "runtime.py", outside)
        except PermissionError as error:
            self.skipTest(f"native hard-link fixture creation denied by test environment: {error.winerror}")
        with self.assertRaisesRegex(journal.JournalError, "in-place.*conflict"):
            transaction.restore_snapshot()
        self.assertEqual(outside.read_bytes(), b"old runtime\r\n")

    @unittest.skipUnless(os.name == "nt", "Windows no-replace publication")
    def test_windows_cache_file_created_during_publication_is_not_overwritten(self):
        journal = load_journal()
        descriptor = self.descriptor()
        descriptor["registry"]["old_version"] = descriptor["registry"]["new_version"]
        transaction = journal.begin_transaction(self.recovery, descriptor, snapshot_paths=(self.old_tree,))
        transaction.append("prepared")
        destination = self.old_tree / "runtime.py"
        destination.unlink()
        rename = os.rename

        def concurrent_writer(source, target):
            if Path(target) == destination:
                destination.write_bytes(b"concurrent file\n")
            return rename(source, target)

        with mock.patch.object(journal.os, "rename", side_effect=concurrent_writer):
            with self.assertRaises(FileExistsError):
                transaction.restore_snapshot()
        self.assertEqual(destination.read_bytes(), b"concurrent file\n")
        self.assertTrue(transaction.active_path.exists())

    def test_truncation_snapshot_corruption_and_metadata_drift_fail_closed(self) -> None:
        journal = load_journal()
        transaction = journal.begin_transaction(
            self.recovery,
            self.descriptor(),
            snapshot_paths=(self.old_tree, self.launcher),
        )
        transaction.append("prepared")
        raw = transaction.journal_path.read_bytes()
        transaction.journal_path.write_bytes(raw[:-1])
        with self.assertRaisesRegex(journal.JournalError, "truncated"):
            journal.load_active_transaction(self.recovery)
        self.assertTrue(transaction.transaction_root.exists())

        transaction.journal_path.write_bytes(raw)
        blob = next((transaction.snapshot_root / "blobs").iterdir())
        blob.write_bytes(blob.read_bytes() + b"corrupt")
        with self.assertRaisesRegex(journal.JournalError, "snapshot"):
            journal.load_active_transaction(self.recovery)
        self.assertTrue(transaction.transaction_root.exists())

        # A fresh transaction exercises owner-only mode, link, and owner checks.
        second_recovery = self.root / "kb2" / ".install-recovery"
        second = journal.begin_transaction(
            second_recovery,
            self.descriptor("b" * 32),
            snapshot_paths=(self.old_tree,),
        )
        second.append("prepared")
        if os.name != "nt":
            second.journal_path.chmod(0o644)
            with self.assertRaisesRegex(journal.JournalError, "mode"):
                journal.load_active_transaction(second_recovery)
            second.journal_path.chmod(0o600)
            linked = self.root / "journal-link"
            os.link(second.journal_path, linked)
            with self.assertRaisesRegex(journal.JournalError, "link"):
                journal.load_active_transaction(second_recovery)
            linked.unlink()

            original_uid = second.journal_path.stat().st_uid
            with mock.patch.object(journal, "_current_uid", return_value=original_uid + 1):
                with self.assertRaisesRegex(journal.JournalError, "owner"):
                    journal.load_active_transaction(second_recovery)

    def test_same_transaction_replay_and_different_transaction_collision(self) -> None:
        journal = load_journal()
        secret_descriptor = self.descriptor("d" * 32)
        secret_descriptor["artifact"]["credential"] = "must-never-be-persisted"
        with self.assertRaisesRegex(journal.JournalError, "forbidden"):
            journal.begin_transaction(
                self.root / "secret-recovery",
                secret_descriptor,
                snapshot_paths=(self.old_tree,),
            )
        first = journal.begin_transaction(
            self.recovery,
            self.descriptor(),
            snapshot_paths=(self.old_tree,),
        )
        first.append("prepared")
        replay = journal.begin_transaction(
            self.recovery,
            self.descriptor(),
            snapshot_paths=(self.old_tree,),
        )
        self.assertEqual(replay.transaction_id, first.transaction_id)
        self.assertEqual(replay.stage, "prepared")
        with self.assertRaisesRegex(journal.TransactionCollision, "different transaction"):
            journal.begin_transaction(
                self.recovery,
                self.descriptor("c" * 32),
                snapshot_paths=(self.old_tree,),
            )

    def test_detached_lookup_reuses_strict_authority_and_never_recreates_active(self):
        journal = load_journal()
        transaction = journal.begin_transaction(self.recovery, self.descriptor(),
                                                snapshot_paths=(self.old_tree,))
        transaction.append("prepared")
        transaction.append("rollback_started")
        transaction.append("rolled_back")
        transaction.clear_active()

        def load():
            return journal.load_transaction(self.recovery, transaction.transaction_id,
                expected_descriptor_sha256=transaction.descriptor_sha256)

        self.assertEqual(load().stage, "rolled_back")
        self.assertIsNone(journal.load_active_transaction(self.recovery))
        original = transaction.journal_path.read_bytes()
        first = json.loads(original.splitlines()[0])
        cases = [b"[]\n", b"{}\n", original[:-1], b"{broken\n"]
        for key, value in (("schema", "unknown"), ("schema_version", True),
                           ("sequence", 9), ("transaction_id", "b" * 32),
                           ("record_sha256", "0" * 64), ("previous_sha256", "1" * 64)):
            cases.append((json.dumps({**first, key: value}) + "\n").encode("utf-8"))
        for corrupt in cases:
            with self.subTest(corrupt=corrupt[:80]):
                transaction.journal_path.write_bytes(corrupt)
                with self.assertRaises(journal.JournalError):
                    load()
                self.assertFalse(transaction.active_path.exists())
        transaction.journal_path.write_bytes(original)
        for transaction_id, digest in (("../escape", transaction.descriptor_sha256),
                                       (transaction.transaction_id, "0" * 64),
                                       (transaction.transaction_id, None)):
            with self.assertRaises(journal.JournalError):
                journal.load_transaction(self.recovery, transaction_id,
                                         expected_descriptor_sha256=digest)
        for ancestor in (self.recovery, self.recovery / "transactions", self.recovery / "snapshots"):
            with self.subTest(ancestor=ancestor.name):
                # Windows chmod does not implement Unix ownership/mode bits.
                # Link rejection below remains exercised on both platforms.
                if os.name != "nt":
                    ancestor.chmod(0o755)
                    try:
                        with self.assertRaisesRegex(journal.JournalError, "mode"):
                            load()
                    finally:
                        ancestor.chmod(0o700)
                held = ancestor.with_name(ancestor.name + "-held")
                ancestor.rename(held)
                ancestor.symlink_to(held, target_is_directory=True)
                try:
                    with self.assertRaisesRegex(journal.JournalError, "linked"):
                        load()
                finally:
                    ancestor.unlink()
                    held.rename(ancestor)
        self.assertEqual(load().stage, "rolled_back")
        self.assertFalse(transaction.active_path.exists())


if __name__ == "__main__":
    unittest.main()
