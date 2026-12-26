"""Native private publication at privacy/review call sites, no production data."""
from __future__ import annotations

import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "nt", "Windows native publication")
class WindowsPublicationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(sys, "path", [str(ROOT / "scripts/kb"), *sys.path]))
        import observation_privacy as privacy
        import windows_secure_store as store
        from tests.windows_acl_fixture import private_directory
        self.privacy, self.store = privacy, store
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = private_directory(Path(temporary.name).resolve() / "private")
        self.path = self.root / "payload.json"
        self.raw = "中文\r\npublication\n".encode("utf-8") + b"\x00\x1a"

    def review(self):
        module = runpy.run_path(str(ROOT / "scripts/kb/auto-sediment.py"))
        return module["_publish_review_import"], module["SedimentError"]

    def prepare_export(self):
        from event_observer import collect_snapshot
        home = self.root / "kb"
        self.privacy.set_mode(home, "approved-export")
        (home / "notify-log.jsonl").write_text(
            '{"ts":"2026-08-15T10:00:00+08:00","message":"private-fixture-only"}\n', encoding="utf-8")
        snapshot = collect_snapshot(home, include_events=True)
        card = self.privacy.prepare_advisory_export(home, None, output=self.path, snapshot=snapshot)
        return home, card

    def test_privacy_native_publication_is_exact_and_exclusive(self):
        self.privacy._atomic_private_write(self.path, self.raw, replace=False)
        self.assertEqual(self.path.read_bytes(), self.raw)
        with self.assertRaises(self.privacy.ObservationPrivacyError):
            self.privacy._atomic_private_write(self.path, b"must not overwrite", replace=False)
        self.assertEqual(self.path.read_bytes(), self.raw)

    def test_privacy_explicit_replace_keeps_exact_private_bytes(self):
        self.privacy._atomic_private_write(self.path, self.raw, replace=True)
        replacement = self.raw + b"replacement"
        self.privacy._atomic_private_write(self.path, replacement, replace=True)
        self.assertEqual(self.path.read_bytes(), replacement)
        directory = self.store.Directory(self.root)
        try:
            descriptor = directory.open(self.path.name, os.O_RDONLY)
            os.close(descriptor)
        finally:
            directory.close()

    def test_privacy_flush_failure_is_not_reported_as_success(self):
        original = self.store.Directory.flush
        def fail(directory):
            if directory.path == self.root:
                raise OSError("fixture privacy sync failure")
            return original(directory)
        with mock.patch.object(self.store.Directory, "flush", autospec=True, side_effect=fail):
            with self.assertRaisesRegex(OSError, "fixture privacy sync failure"):
                self.privacy._atomic_private_write(self.path, self.raw, replace=False)
        self.assertEqual(self.path.read_bytes(), self.raw)
        with self.assertRaises(self.privacy.ObservationPrivacyError):
            self.privacy._atomic_private_write(self.path, b"must not replace a visible result", replace=False)
        self.assertEqual(self.path.read_bytes(), self.raw)

    def test_privacy_write_failure_cleans_only_its_unpublished_staging(self):
        with mock.patch.object(os, "write", side_effect=OSError("fixture data write failure")):
            with self.assertRaisesRegex(OSError, "fixture data write failure"):
                self.privacy._atomic_private_write(self.path, self.raw, replace=False)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_privacy_symlink_and_broad_existing_acl_are_not_repaired(self):
        from tests.windows_acl_fixture import set_dacl
        target = self.root / "target"
        target.write_bytes(self.raw)
        self.path.symlink_to(target)
        for replace in (False, True):
            with self.subTest(replace=replace), self.assertRaises((OSError, self.privacy.ObservationPrivacyError)):
                self.privacy._atomic_private_write(self.path, b"bad replacement", replace=replace)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_bytes(), self.raw)
        self.path.unlink()
        self.path.write_bytes(self.raw)
        set_dacl(self.path, f"D:P(A;;FA;;;{self.store.current_sid()})(A;;FR;;;WD)")
        for _ in range(2):
            with self.assertRaises(PermissionError):
                self.privacy._atomic_private_write(self.path, b"bad replacement", replace=True)
        self.assertEqual(self.path.read_bytes(), self.raw)

    def test_parent_pin_prevents_publication_redirection_and_is_released(self):
        original = self.store._move
        renamed = self.root.with_name("released")
        def move(*args):
            with self.assertRaises(PermissionError):
                self.root.rename(renamed)
            return original(*args)
        with mock.patch.object(self.store, "_move", side_effect=move) as observed:
            self.privacy._atomic_private_write(self.path, self.raw, replace=False)
        self.assertEqual(observed.call_count, 1)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self.root.rename(renamed)

    def test_review_exact_replay_never_overwrites_a_conflict(self):
        publish, error = self.review()
        text = "中文\r\nreview\n"
        publish(self.path, text)
        before = self.path.stat().st_ino, self.path.read_bytes()
        publish(self.path, text)
        self.assertEqual((self.path.stat().st_ino, self.path.read_bytes()), before)
        with self.assertRaises(error):
            publish(self.path, text + "changed")
        self.assertEqual((self.path.stat().st_ino, self.path.read_bytes()), before)

    def test_review_duplicate_after_failed_sync_must_sync_again_before_ack(self):
        publish, _ = self.review()
        with mock.patch.object(self.store.Directory, "flush", side_effect=OSError("fixture review sync")):
            for _ in range(2):
                with self.assertRaisesRegex(OSError, "fixture review sync"):
                    publish(self.path, self.raw.decode("utf-8"))
                self.assertEqual(self.path.read_bytes(), self.raw)
        before = self.path.stat().st_ino
        original = self.store.Directory.flush
        with mock.patch.object(self.store.Directory, "flush", autospec=True, side_effect=original) as synced:
            publish(self.path, self.raw.decode("utf-8"))
        self.assertEqual(synced.call_count, 1)
        self.assertEqual(self.path.stat().st_ino, before)

    def test_review_duplicate_refuses_unsafe_acl_and_in_place_drift(self):
        from tests.windows_acl_fixture import set_dacl
        publish, error = self.review()
        text = "review\n"
        publish(self.path, text)
        set_dacl(self.path, f"D:P(A;;FA;;;{self.store.current_sid()})(A;;FR;;;WD)")
        for _ in range(2):
            with self.assertRaises(error):
                publish(self.path, text)
        self.assertEqual(self.path.read_bytes(), text.encode())
        # Independent safe fixture for the real bounded read-drift seam.
        self.path = self.root / "drift.json"
        publish(self.path, text)
        original, changed = os.read, False
        def mutate(descriptor, count):
            nonlocal changed
            raw = original(descriptor, count)
            if raw and not changed:
                changed = True
                self.path.write_bytes(b"different longer bytes\n")
            return raw
        with mock.patch.object(os, "read", side_effect=mutate):
            with self.assertRaises(error):
                publish(self.path, text)
        self.assertTrue(changed)
        self.assertEqual(self.path.read_bytes(), b"different longer bytes\n")

    def test_review_same_bytes_with_valid_acl_drift_are_not_acknowledged(self):
        from tests.windows_acl_fixture import set_dacl
        publish, error = self.review()
        text = "same bytes\n"
        publish(self.path, text)
        original, changed = os.read, False
        def mutate(descriptor, count):
            nonlocal changed
            raw = original(descriptor, count)
            if raw and not changed:
                changed = True
                set_dacl(self.path, f"D:P(A;;FR;;;{self.store.current_sid()})")
            return raw
        with mock.patch.object(os, "read", side_effect=mutate):
            with self.assertRaises(error):
                publish(self.path, text)
        self.assertTrue(changed)
        self.assertEqual(self.path.read_bytes(), text.encode())

    def test_review_symlink_winner_is_not_followed_or_overwritten(self):
        publish, error = self.review()
        target = self.root / "target"
        winner = b"independent original\n"
        target.write_bytes(winner)
        self.path.symlink_to(target)
        for _ in range(2):
            with self.assertRaises(error):
                publish(self.path, winner.decode())
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_bytes(), winner)

    def test_review_replay_changed_during_sync_is_not_acknowledged(self):
        publish, error = self.review()
        text = "expected review\n"
        publish(self.path, text)
        original = self.store.Directory.flush
        def change_during_sync(directory):
            original(directory)
            if directory.path == self.root:
                self.path.write_bytes(b"independently changed during sync\n")
        with mock.patch.object(self.store.Directory, "flush", autospec=True, side_effect=change_during_sync):
            with self.assertRaises(error):
                publish(self.path, text)
        self.assertEqual(self.path.read_bytes(), b"independently changed during sync\n")

    def test_review_replay_same_bytes_replaced_during_sync_is_not_acknowledged(self):
        publish, error = self.review()
        text = "expected review\n"
        publish(self.path, text)
        before = self.path.stat().st_ino
        displaced = self.root / "displaced-review.json"
        original = self.store.Directory.flush
        def replace_during_sync(directory):
            original(directory)
            if directory.path == self.root:
                self.path.rename(displaced)
                self.path.write_bytes(text.encode("utf-8"))
        with mock.patch.object(self.store.Directory, "flush", autospec=True, side_effect=replace_during_sync):
            with self.assertRaises(error):
                publish(self.path, text)
        self.assertEqual(displaced.stat().st_ino, before)
        self.assertNotEqual(self.path.stat().st_ino, before)
        self.assertEqual(self.path.read_bytes(), text.encode("utf-8"))

    def test_export_failed_sync_is_failed_not_completed_and_never_replayed(self):
        home, card = self.prepare_export()
        original = self.store.Directory.flush
        def fail(directory):
            if directory.path == self.root:
                raise OSError("fixture export sync failure")
            return original(directory)
        with mock.patch.object(self.privacy, "_atomic_private_write",
                               wraps=self.privacy._atomic_private_write) as writes:
            with mock.patch.object(self.store.Directory, "flush", autospec=True, side_effect=fail):
                with self.assertRaises(self.privacy.ObservationPrivacyError):
                    self.privacy.export_advisory(home, None, card["proposalDigest"])
            self.assertEqual([row["state"] for row in self.privacy._read_ledger(home)], ["reserved", "failed"])
            before = self.path.read_bytes(), self.path.stat().st_ino
            with self.assertRaises(self.privacy.ObservationPrivacyError):
                self.privacy.export_advisory(home, None, card["proposalDigest"])
            self.assertEqual(writes.call_count, 1)
            self.assertEqual((self.path.read_bytes(), self.path.stat().st_ino), before)

    def test_export_destination_race_preserves_winner_and_no_completed_ledger(self):
        home, card = self.prepare_export()
        winner = b"independent destination winner\n"
        self.path.write_bytes(winner)
        with self.assertRaises(self.privacy.ObservationPrivacyError):
            self.privacy.export_advisory(home, None, card["proposalDigest"])
        self.assertEqual(self.path.read_bytes(), winner)
        self.assertEqual([row["state"] for row in self.privacy._read_ledger(home)], ["reserved", "failed"])
        with self.assertRaises(self.privacy.ObservationPrivacyError):
            self.privacy.export_advisory(home, None, card["proposalDigest"])
        self.assertEqual(self.path.read_bytes(), winner)


if __name__ == "__main__":
    unittest.main()
