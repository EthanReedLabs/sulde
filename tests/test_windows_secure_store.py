"""Native Windows authority-store tests; never touch installed state."""
from __future__ import annotations

import os
from contextlib import closing
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

KB = Path(__file__).resolve().parents[1] / "scripts" / "kb"
sys.path.insert(0, str(KB))


@unittest.skipUnless(os.name == "nt", "Windows handle/ACL/locking contract")
class WindowsSecureStoreTests(unittest.TestCase):
    def setUp(self):
        import windows_secure_store as store
        self.store = store
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        from tests.windows_acl_fixture import private_directory
        self.root = private_directory(Path(self.temp.name).resolve() / "private")
        self.directory = store.Directory(self.root)
        self.addCleanup(self.directory.close)

    def test_private_create_binary_roundtrip_and_no_truncation(self):
        fd = self.directory.open("ledger", os.O_RDWR | os.O_CREAT | os.O_EXCL)
        try:
            data = bytes(range(256)) + b"\r\n\x1a"
            os.write(fd, data)
            os.fsync(fd)
            self.directory.validate_leaf(fd, "ledger")
            with self.assertRaises(FileExistsError):
                self.directory.open("ledger", os.O_RDWR | os.O_CREAT | os.O_EXCL)
        finally:
            os.close(fd)
        fd = self.directory.open("ledger", os.O_RDONLY)
        try:
            self.assertEqual(os.read(fd, 1024), data)
        finally:
            os.close(fd)
        self.directory.flush()

    def test_atomic_publish_no_clobber_and_explicit_replace(self):
        first = bytes(range(256)) + b"\r\n\x1a"
        self.directory.publish("evidence", first)
        self.assertEqual((self.root / "evidence").read_bytes(), first)
        with self.assertRaises(FileExistsError):
            self.directory.publish("evidence", b"must-not-win")
        self.assertEqual((self.root / "evidence").read_bytes(), first)
        self.directory.publish("evidence", b"next", replace=True)
        self.assertEqual((self.root / "evidence").read_bytes(), b"next")
        self.assertEqual({p.name for p in self.root.iterdir()}, {"evidence"})

    def test_native_move_no_replace_semantics(self):
        import ctypes as C
        from ctypes import wintypes as W
        source, target = self.root / "source", self.root / "target"
        source.write_bytes(b"candidate")
        target.write_bytes(b"winner")
        move = self.store._api(self.store._kernel, "MoveFileExW", [W.LPCWSTR, W.LPCWSTR, W.DWORD], W.BOOL)
        self.assertFalse(move(str(source), str(target), 8))
        self.assertEqual(C.get_last_error(), 183)
        self.assertEqual(target.read_bytes(), b"winner")
        self.assertEqual(source.read_bytes(), b"candidate")

    def test_retained_stage_survives_close_and_publishes_without_clobber(self):
        stage = self.store.StagedFile(self.directory, ".stage-fixture", create=True)
        os.write(stage.fd, b"binary\r\n\x1a")
        os.fsync(stage.fd)
        stage.close()
        self.assertEqual((self.root / ".stage-fixture").read_bytes(), b"binary\r\n\x1a")
        stage = self.store.StagedFile(self.directory, ".stage-fixture", create=False)
        try:
            stage.publish("evidence")
            stage.validate()
        finally:
            stage.close()
        self.assertFalse((self.root / ".stage-fixture").exists())
        stage = self.store.StagedFile(self.directory, ".stage-loser", create=True)
        try:
            os.write(stage.fd, b"loser")
            with self.assertRaises(FileExistsError):
                stage.publish("evidence")
            stage.discard()
        finally:
            stage.close()
        self.assertEqual((self.root / "evidence").read_bytes(), b"binary\r\n\x1a")
        self.assertFalse((self.root / ".stage-loser").exists())

    def test_private_directory_creation_and_existing_acl_not_repaired(self):
        from tests.windows_acl_fixture import set_dacl
        child = self.store.ensure_private_directory(self.root / "child")
        child.close()
        set_dacl(self.root / "child", f"D:P(A;;FA;;;{self.store.current_sid()})(A;;FW;;;WD)")
        with self.assertRaises(PermissionError):
            self.store.ensure_private_directory(self.root / "child")

    def test_owner_rights_directory_matches_existing_recovery_store(self):
        from tests.windows_acl_fixture import set_dacl
        # Exact grants observed on the pre-existing Windows recovery directory.
        set_dacl(self.root, "D:P(A;OICI;FA;;;S-1-3-4)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)")
        with closing(self.store.Directory(self.root)) as directory:
            directory.validate()
            directory.publish("evidence", b"owner-scoped\r\n\x1a")
        self.assertEqual((self.root / "evidence").read_bytes(), b"owner-scoped\r\n\x1a")

    def test_owner_rights_private_leaf_is_read_without_replacement(self):
        from tests.windows_acl_fixture import set_dacl
        path = self.root / "ledger"
        path.write_bytes(b"original\r\n\x1a")
        before = path.stat()
        set_dacl(path, "D:P(A;;FA;;;S-1-3-4)(A;;FA;;;SY)(A;;FA;;;BA)")
        fd = self.directory.open(path.name, os.O_RDONLY)
        try:
            self.directory.validate_leaf(fd, path.name)
            self.assertEqual(os.read(fd, 1024), b"original\r\n\x1a")
        finally:
            os.close(fd)
        after = path.stat()
        self.assertEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))
        self.assertEqual(path.read_bytes(), b"original\r\n\x1a")

    @unittest.skipIf(sys.version_info < (3, 13), "Windows mkdir(0700) requires Python 3.13")
    def test_stdlib_private_directory_is_accepted(self):
        path = Path(self.temp.name).resolve() / "stdlib-private"
        path.mkdir(mode=0o700)
        with closing(self.store.Directory(path)) as directory:
            directory.validate()

    def test_owner_rights_does_not_bypass_effective_owner_check(self):
        from tests.windows_acl_fixture import set_dacl
        set_dacl(self.root, "D:P(A;OICI;FA;;;S-1-3-4)")
        with mock.patch.object(self.store, "current_sid", return_value="S-1-5-21-1-2-3-999"):
            with self.assertRaisesRegex(PermissionError, "owner is not the effective user"):
                self.directory.validate()

    def test_owner_rights_does_not_mask_broad_parent_grants(self):
        from tests.windows_acl_fixture import set_dacl
        set_dacl(self.root, "D:P(A;OICI;FA;;;S-1-3-4)(A;;FW;;;WD)")
        with self.assertRaisesRegex(PermissionError, "untrusted access"):
            self.directory.open("ledger", os.O_RDWR | os.O_CREAT)
        self.assertFalse((self.root / "ledger").exists())

    def test_owner_rights_does_not_mask_broad_leaf_grants(self):
        from tests.windows_acl_fixture import set_dacl
        path = self.root / "ledger"
        path.write_bytes(b"unchanged")
        set_dacl(path, "D:P(A;;FA;;;S-1-3-4)(A;;FR;;;WD)")
        with self.assertRaisesRegex(PermissionError, "untrusted access"):
            self.directory.open(path.name, os.O_RDONLY)
        self.assertEqual(path.read_bytes(), b"unchanged")

    def test_atomic_publish_rejects_symlink_without_touching_target(self):
        target = self.root / "foreign"
        target.write_bytes(b"foreign")
        (self.root / "alias").symlink_to(target)
        with self.assertRaises(OSError):
            self.directory.publish("alias", b"bad", replace=True)
        self.assertEqual(target.read_bytes(), b"foreign")

    def test_kernel_append_does_not_use_stale_per_handle_offset(self):
        first = self.directory.open("log", os.O_WRONLY | os.O_CREAT)
        second = self.directory.open("log", os.O_WRONLY)
        try:
            self.assertEqual(self.store.append(first, b"first\n"), 6)
            self.assertEqual(self.store.append(second, b"second\n"), 7)
            os.fsync(first)
        finally:
            os.close(first)
            os.close(second)
        self.assertEqual((self.root / "log").read_bytes(), b"first\nsecond\n")

    def test_publication_interruption_does_not_overwrite_or_delete_winner(self):
        self.directory.publish("evidence", b"winner")
        with mock.patch.object(self.store, "_move", side_effect=OSError("injected pre-publish failure")):
            with self.assertRaisesRegex(OSError, "injected pre-publish failure"):
                self.directory.publish("evidence", b"candidate", replace=True)
        self.assertEqual((self.root / "evidence").read_bytes(), b"winner")
        self.assertEqual({p.name for p in self.root.iterdir()}, {"evidence"})

    def test_post_publication_flush_failure_is_not_reported_as_success(self):
        with mock.patch.object(self.directory, "flush", side_effect=OSError("injected flush failure")):
            with self.assertRaisesRegex(OSError, "injected flush failure"):
                self.directory.publish("evidence", b"committed-before-flush")
        self.assertEqual((self.root / "evidence").read_bytes(), b"committed-before-flush")
        with self.assertRaises(FileExistsError):
            self.directory.publish("evidence", b"must-not-replace")

    def test_reject_path_traversal_ads_and_devices(self):
        for name in ("../outside", "x/y", "x\\y", "x:stream", "NUL", "COM1.txt", "x.", "x "):
            with self.subTest(name=name), self.assertRaises(OSError):
                self.directory.open(name, os.O_RDWR | os.O_CREAT)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_open_parent_and_leaf_cannot_be_renamed(self):
        with self.assertRaises(OSError):
            self.root.rename(self.root.with_name(self.root.name + "-moved"))
        fd = self.directory.open("lock", os.O_RDWR | os.O_CREAT)
        try:
            with self.assertRaises(OSError):
                (self.root / "lock").rename(self.root / "replaced")
            self.directory.validate_leaf(fd, "lock")
        finally:
            os.close(fd)

    def test_hardlink_is_rejected_without_writing(self):
        fd = self.directory.open("ledger", os.O_RDWR | os.O_CREAT)
        os.close(fd)
        try:
            os.link(self.root / "ledger", self.root / "alias")
        except PermissionError:
            self.skipTest("host refuses hardlink fixture; native Windows run required")
        with self.assertRaises(OSError):
            self.directory.open("ledger", os.O_WRONLY | os.O_APPEND)
        self.assertEqual((self.root / "ledger").read_bytes(), b"")

    def test_broad_leaf_acl_rejected_without_repair(self):
        from tests.windows_acl_fixture import set_dacl
        fd = self.directory.open("ledger", os.O_RDWR | os.O_CREAT)
        os.write(fd, b"original")
        os.close(fd)
        sid = self.store.current_sid()
        set_dacl(self.root / "ledger", f"D:P(A;;FA;;;{sid})(A;;FR;;;WD)")
        with self.assertRaisesRegex(PermissionError, "untrusted access"):
            self.directory.open("ledger", os.O_WRONLY | os.O_APPEND)
        with self.assertRaisesRegex(PermissionError, "untrusted access"):
            self.directory.open("ledger", os.O_RDONLY)
        self.assertEqual((self.root / "ledger").read_bytes(), b"original")

    def test_broad_parent_acl_rejected(self):
        from tests.windows_acl_fixture import set_dacl
        sid = self.store.current_sid()
        set_dacl(self.root, f"D:P(A;;FA;;;{sid})(A;;FW;;;WD)")
        with self.assertRaisesRegex(PermissionError, "untrusted access"):
            self.directory.open("ledger", os.O_RDWR | os.O_CREAT)
        self.assertFalse((self.root / "ledger").exists())

    def test_symlink_and_directory_leaves_rejected_without_target_write(self):
        target = self.root / "target"
        target.write_bytes(b"unchanged")
        (self.root / "alias").symlink_to(target)
        (self.root / "directory").mkdir()
        for name in ("alias", "directory"):
            with self.subTest(name=name), self.assertRaises(OSError):
                self.directory.open(name, os.O_WRONLY | os.O_APPEND)
        self.assertEqual(target.read_bytes(), b"unchanged")

    def test_owner_mismatch_is_rejected(self):
        with mock.patch.object(self.store, "current_sid", return_value="S-1-5-21-1-2-3-999"):
            with self.assertRaisesRegex(PermissionError, "owner"):
                self.directory.validate()

    def test_readonly_leaf_does_not_become_writable(self):
        fd = self.directory.open("ledger", os.O_RDWR | os.O_CREAT)
        os.write(fd, b"original")
        os.close(fd)
        os.chmod(self.root / "ledger", 0o400)
        try:
            with self.assertRaises(OSError):
                self.directory.open("ledger", os.O_WRONLY | os.O_APPEND)
            self.assertEqual((self.root / "ledger").read_bytes(), b"original")
        finally:
            os.chmod(self.root / "ledger", 0o600)

    def test_parent_symlink_is_not_followed_by_native_store(self):
        alias = self.root / "parent-alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            self.store.Directory(alias)

    def test_lock_is_cross_process_and_recovers_after_exit(self):
        fd = self.directory.open("lock", os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, fd)
        self.store.lock(fd)
        code = (
            "import os,sys;sys.path.insert(0,sys.argv[1]);"
            "import windows_secure_store as s;"
            "d=s.Directory(sys.argv[2]);f=d.open('lock',os.O_RDWR);"
            "s.lock(f,blocking=False);os.close(f);d.close()"
        )
        child = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(KB), str(self.root)],
                               capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace")
        self.assertNotEqual(child.returncode, 0)
        self.assertIn("BlockingIOError", child.stderr)
        self.store.unlock(fd)
        child = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(KB), str(self.root)],
                               capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace")
        self.assertEqual(child.returncode, 0, child.stderr)
        self.store.lock(fd, blocking=False)
        self.store.unlock(fd)


@unittest.skipUnless(os.name == "nt", "Windows authority journal integration")
class WindowsSupervisorStateTests(unittest.TestCase):
    def setUp(self):
        import supervisor_state
        from tests.windows_acl_fixture import private_directory
        self.module = supervisor_state
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = private_directory(Path(self.temp.name).resolve() / "private")
        self.path = self.root / "state.jsonl"
        self.state = supervisor_state.SupervisorState(self.path)
        self.addCleanup(self.state.close)

    def test_append_replay_idempotence_and_tamper_rejection(self):
        self.assertEqual(self.state.snapshot_read_only()["sequence"], 0)
        self.assertFalse(self.state.lock_path.exists())
        self.assertEqual(self.state.append("observed", {"detail": "中文\r\n"})["status"], "appended")
        self.assertEqual(self.state.append("observed", {"detail": "中文\r\n"})["status"], "duplicate")
        self.assertEqual(self.state.snapshot_read_only()["sequence"], 1)
        raw = self.path.read_bytes()
        self.path.write_bytes(raw.replace(b"observed", b"tampered"))
        with self.assertRaises(self.module.SupervisorStateError):
            self.state.snapshot()

    def test_crash_after_append_replays_once(self):
        def crash(boundary):
            if boundary == "after_fsync":
                raise RuntimeError("injected crash")
        self.state._failpoint = crash
        with self.assertRaisesRegex(RuntimeError, "injected crash"):
            self.state.append("observed", {"n": 1})
        self.state._failpoint = lambda _: None
        self.assertEqual(self.state.append("observed", {"n": 1})["status"], "duplicate")
        self.assertEqual(self.state.snapshot()["sequence"], 1)

    def test_busy_lock_and_identity_replacement_fail_closed(self):
        import windows_secure_store as store
        self.state.append("observed", {"n": 1})
        directory = store.Directory(self.root)
        self.addCleanup(directory.close)
        fd = directory.open(self.state.lock_path.name, os.O_RDWR)
        try:
            store.lock(fd)
            with self.assertRaises(self.module.SupervisorStateBusyError):
                self.state.append("observed", {"n": 2})
        finally:
            os.close(fd)
        self.path.rename(self.root / "old-state")
        replacement = directory.open(self.path.name, os.O_RDWR | os.O_CREAT | os.O_EXCL)
        os.close(replacement)
        with self.assertRaisesRegex(self.module.SupervisorStateError, "identity changed"):
            self.state.append("observed", {"n": 2})
        self.assertEqual(self.path.read_bytes(), b"")

    def test_acl_drift_fails_before_append(self):
        import windows_secure_store as store
        from tests.windows_acl_fixture import set_dacl
        self.state.append("observed", {"n": 1})
        before = self.path.read_bytes()
        set_dacl(self.path, f"D:P(A;;FA;;;{store.current_sid()})(A;;FR;;;WD)")
        with self.assertRaises(self.module.SupervisorStateError):
            self.state.append("observed", {"n": 2})
        self.assertEqual(self.path.read_bytes(), before)

    def test_unlock_failure_still_closes_handle_and_local_lock(self):
        import windows_secure_store as store
        with mock.patch.object(store, "unlock", side_effect=OSError("injected unlock failure")):
            with self.assertRaisesRegex(OSError, "injected unlock failure"):
                self.state.append("observed", {"n": 1})
        self.state.append("observed", {"n": 2})
        self.assertEqual(self.state.snapshot()["sequence"], 2)


if __name__ == "__main__":
    unittest.main()
