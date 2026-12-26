"""Windows evidence storage integration; run with the isolated test runner."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "kb"))


@unittest.skipUnless(os.name == "nt", "Windows evidence storage")
class WindowsEvidenceStoreTests(unittest.TestCase):
    def setUp(self):
        import audit_cursor
        import host_capabilities
        import windows_secure_store
        from tests.windows_acl_fixture import private_directory
        self.audit = audit_cursor
        self.host = host_capabilities
        self.store = windows_secure_store
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = private_directory(Path(self.temp.name).resolve() / "private")

    def cursor(self):
        log = self.root / "events.jsonl"
        log.write_bytes(b'{"event":{"sequence":1,"runtime_generation":"g"}}\r\n')
        return log, self.audit.scan_increment(log, runtime_generation="g").cursor

    def test_cursor_crlf_bytes_cas_and_noncanonical_storage(self):
        log, cursor = self.cursor()
        self.assertEqual(cursor.offset, log.stat().st_size)
        path = self.root / "cursors" / "audit.json"
        digest = self.audit.save_cursor(path, cursor, expected_digest=None)
        loaded = self.audit.load_cursor(path)
        self.assertEqual(self.audit.cursor_digest(loaded), digest)
        self.assertEqual(self.audit.scan_increment(log, runtime_generation="g", cursor=loaded).bytes_read, 0)
        winner = self.audit.with_projection(loaded, {"winner": True})
        self.audit.save_cursor(path, winner, expected_digest=digest)
        before = path.read_bytes()
        with self.assertRaises(self.audit.AuditCursorConflict):
            self.audit.save_cursor(path, loaded, expected_digest=digest)
        self.assertEqual(path.read_bytes(), before)
        path.write_bytes(b" " + before)
        with self.assertRaisesRegex(self.audit.AuditCursorError, "canonical"):
            self.audit.load_cursor(path)

    def test_concurrent_cursor_updates_have_exactly_one_winner(self):
        _log, cursor = self.cursor()
        path = self.root / "cursor.json"
        digest = self.audit.save_cursor(path, cursor, expected_digest=None)
        def update(index):
            try:
                self.audit.save_cursor(path, self.audit.with_projection(cursor, {"writer": index}), expected_digest=digest)
                return index
            except self.audit.AuditCursorConflict:
                return None
        with ThreadPoolExecutor(max_workers=8) as executor:
            winners = [value for value in executor.map(update, range(16)) if value is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.audit.load_cursor(path).projection, {"writer": winners[0]})

    def test_cursor_acl_drift_and_symlink_fail_closed(self):
        from tests.windows_acl_fixture import set_dacl
        _log, cursor = self.cursor()
        path = self.root / "cursor.json"
        digest = self.audit.save_cursor(path, cursor, expected_digest=None)
        before = path.read_bytes()
        set_dacl(path, f"D:P(A;;FA;;;{self.store.current_sid()})(A;;FR;;;WD)")
        with self.assertRaises(self.audit.AuditCursorError):
            self.audit.save_cursor(path, cursor, expected_digest=digest)
        self.assertEqual(path.read_bytes(), before)
        alias = self.root / "alias.json"
        alias.symlink_to(path)
        with self.assertRaises(self.audit.AuditCursorError):
            self.audit.load_cursor(alias)

    def test_provenance_key_preserves_all_binary_bytes_and_never_repairs_corruption(self):
        payload = bytes(range(32))
        with mock.patch.object(self.host.secrets, "token_bytes", return_value=payload):
            key = self.host.provision_provenance_key(self.root)
        self.assertEqual(self.host._read_provenance_key(self.root), payload)
        key.write_bytes(b"corrupt")
        with self.assertRaises(self.host.HostProvenanceError):
            self.host.provision_provenance_key(self.root)
        self.assertEqual(key.read_bytes(), b"corrupt")

    def test_provenance_key_rejects_broad_acl_without_changing_it(self):
        from tests.windows_acl_fixture import set_dacl
        key = self.host.provision_provenance_key(self.root)
        before = key.read_bytes()
        set_dacl(key, f"D:P(A;;FA;;;{self.store.current_sid()})(A;;FR;;;WD)")
        for _ in range(2):
            with self.assertRaises(self.host.HostProvenanceError):
                self.host.provision_provenance_key(self.root)
        self.assertEqual(key.read_bytes(), before)

    def test_provenance_key_rejects_preplanted_symlink(self):
        directory = self.store.ensure_private_directory(self.root / "runtime")
        directory.close()
        target = self.root / "outside.key"
        target.write_bytes(b"x" * 32)
        key = self.host.provenance_key_path(self.root)
        key.symlink_to(target)
        with self.assertRaises(self.host.HostProvenanceError):
            self.host.provision_provenance_key(self.root)
        self.assertTrue(key.is_symlink())
        self.assertEqual(target.read_bytes(), b"x" * 32)

    def test_concurrent_observation_appends_do_not_overwrite_rows(self):
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda index: self.host._append_observation(self.root, {"fixture": index}), range(128)))
        rows = [json.loads(line) for line in self.host.observation_path(self.root).read_bytes().splitlines()]
        self.assertEqual(len(rows), 128)
        self.assertEqual({row["fixture"] for row in rows}, set(range(128)))


if __name__ == "__main__":
    unittest.main()
