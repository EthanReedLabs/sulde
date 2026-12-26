"""Filesystem faults exercise the real copier; no production data or mounts."""
import errno
import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/release/sync_evidence.py"
spec = importlib.util.spec_from_file_location("evidence_sync", SCRIPT)
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


@unittest.skipUnless(os.name == "posix", "anchored-copy tests require POSIX; native Windows is unverified")
class EvidenceSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="evidence-sync-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / "queue"
        self.volume = self.root / "volume"
        self.target = self.volume / "Sulde/tasks"
        self.target.mkdir(parents=True)
        self.source.mkdir()
        self.name = "sample"
        self.package = self.source / self.name
        self.package.mkdir()
        self.destination = self.target / self.name
        self.content = b"immutable evidence\n"
        (self.package / "REPORT.txt").write_bytes(self.content)
        self.manifest = sync.encode({"files": [{"path": "REPORT.txt", "bytes": len(self.content), "sha256": sync.digest(self.content)}]})
        (self.package / "SHA256.json").write_bytes(self.manifest)
        self.pending = {"target": str(self.destination), "file_count": 1, "total_bytes": len(self.content), "manifest_sha256": sync.digest(self.manifest)}
        (self.package / "PENDING.json").write_bytes(sync.encode(self.pending))
        (self.package / "SOURCE-COMMIT.json").write_bytes(sync.encode({"commit": "a" * 40}))
        self.plan_path = self.root / "plan.json"
        self.freeze()
        # Only the mount-query OS boundary is simulated; all file I/O is real.
        volume = self.volume
        self.mount = mock.patch.object(Path, "is_mount", lambda path: path == volume)
        self.mount.start()
        self.addCleanup(self.mount.stop)

    def freeze(self):
        self.frozen = sync.plan([self.name], source_root=self.source, target_root=self.target)
        self.plan_path.write_bytes(sync.encode(self.frozen))

    def apply(self):
        return sync.apply(self.plan_path, source_root=self.source, target_root=self.target, volume=self.volume)

    def assert_no_receipts(self):
        self.assertFalse((self.package / sync.RECEIPT).exists())
        self.assertFalse((self.destination / sync.RECEIPT).exists())

    def test_normal_plan_is_read_only(self):
        self.assertFalse(self.destination.exists())
        self.assert_no_receipts()
        self.assertEqual(self.frozen["schema"], sync.PLAN_SCHEMA)
        self.assertEqual(len(self.frozen["packages"][0]["files"]), 4)

    def test_normal_copy_full_readback_and_idempotent_repeat(self):
        result = self.apply()
        self.assertEqual(result["status"], "synced_verified")
        self.assertEqual((self.destination / "REPORT.txt").read_bytes(), self.content)
        local = (self.package / sync.RECEIPT).read_bytes()
        self.assertEqual(local, (self.destination / sync.RECEIPT).read_bytes())
        before = {row["path"]: (self.destination / row["path"]).stat().st_mtime_ns for row in self.frozen["packages"][0]["files"]}
        self.assertEqual(self.apply(), result)
        self.assertEqual(local, (self.package / sync.RECEIPT).read_bytes())
        self.assertEqual(before, {name: (self.destination / name).stat().st_mtime_ns for name in before})
        self.assertEqual((self.package / "SHA256.json").read_bytes(), self.manifest)

    def test_legacy_mapping_manifest(self):
        (self.package / "files").mkdir()
        (self.package / "files/REPORT.txt").write_bytes(self.content)
        raw = sync.encode({"REPORT.txt": {"bytes": len(self.content), "sha256": sync.digest(self.content)}})
        (self.package / "SHA256.json").write_bytes(raw)
        self.pending["manifest_sha256"] = sync.digest(raw)
        (self.package / "PENDING.json").write_bytes(sync.encode(self.pending))
        self.freeze()
        self.assertEqual(self.apply()["status"], "synced_verified")
        self.assertEqual((self.destination / "files/REPORT.txt").read_bytes(), self.content)

    def test_cli_plan_and_real_main_with_constructed_mount_fact(self):
        output = self.root / "cli-plan.json"
        args = ["--source-root", str(self.source), "--target-root", str(self.target), "--volume", str(self.volume)]
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        planned = subprocess.run([sys.executable, "-B", str(SCRIPT), *args, "plan", str(output), self.name], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=10)
        self.assertEqual(planned.returncode, 0, planned.stderr)
        self.assertEqual(json.loads(planned.stdout)["status"], "planned")
        wrapper = "import pathlib,runpy,sys; m=runpy.run_path(sys.argv[1]); v=pathlib.Path(sys.argv[2]); pathlib.Path.is_mount=lambda p:p==v; raise SystemExit(m['main'](sys.argv[3:]))"
        applied = subprocess.run([sys.executable, "-B", "-c", wrapper, str(SCRIPT), str(self.volume), *args, "apply", str(output)], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=10)
        self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
        self.assertEqual(json.loads(applied.stdout)["manifest_files"], 1)
        self.assertEqual((self.package / sync.RECEIPT).read_bytes(), (self.destination / sync.RECEIPT).read_bytes())

    def test_unmounted_and_missing_task_root_never_created(self):
        with mock.patch.object(Path, "is_mount", return_value=False):
            with self.assertRaises(sync.SyncError):
                self.apply()
        self.assertFalse(self.destination.exists())
        self.target.rmdir()
        with self.assertRaises(FileNotFoundError):
            self.apply()
        self.assertFalse(self.target.exists())
        self.assert_no_receipts()

    def test_source_changed_after_plan(self):
        (self.package / "REPORT.txt").write_bytes(b"changed")
        with self.assertRaises(sync.SyncError):
            self.apply()
        self.assertFalse(self.destination.exists())
        self.assert_no_receipts()

    def test_existing_content_conflict_is_preserved(self):
        self.destination.mkdir()
        (self.destination / "REPORT.txt").write_bytes(b"other owner")
        with self.assertRaisesRegex(sync.SyncError, "existing_content_differs_or_partial"):
            self.apply()
        self.assertEqual((self.destination / "REPORT.txt").read_bytes(), b"other owner")
        self.assert_no_receipts()

    def test_target_symlink_does_not_change_victim(self):
        self.destination.mkdir()
        victim = self.root / "victim"
        victim.write_bytes(b"private")
        (self.destination / "REPORT.txt").symlink_to(victim)
        with self.assertRaises(OSError):
            self.apply()
        self.assertEqual(victim.read_bytes(), b"private")
        self.assert_no_receipts()

    def test_bad_paths_digests_and_duplicate_packages(self):
        with self.assertRaises(sync.SyncError):
            sync.plan([self.name, self.name], source_root=self.source, target_root=self.target)
        self.pending["manifest_sha256"] = "0" * 64
        (self.package / "PENDING.json").write_bytes(sync.encode(self.pending))
        with self.assertRaises(sync.SyncError):
            self.freeze()
        for bad in ("../escape", "/absolute", "a\\b"):
            with self.subTest(path=bad), self.assertRaises(sync.SyncError):
                sync.relative(bad)
        self.assertFalse(self.destination.exists())

    def test_raw_package_alias_names_are_not_distinct_packages(self):
        for alias in (self.name + "/", self.name + "/.", self.name + "//", "./" + self.name):
            with self.subTest(alias=alias), self.assertRaises(sync.SyncError):
                sync.plan([self.name, alias], source_root=self.source, target_root=self.target)
        self.assertFalse(self.destination.exists())
        self.assert_no_receipts()

    def test_legacy_alias_plan_cannot_copy_once_and_claim_two_packages(self):
        invalid = copy.deepcopy(self.frozen)
        duplicate = copy.deepcopy(invalid["packages"][0])
        duplicate["name"] += "/"
        invalid["packages"].append(duplicate)
        self.plan_path.write_bytes(sync.encode(invalid))
        with self.assertRaises(sync.SyncError):
            self.apply()
        self.assertFalse(self.destination.exists())
        self.assert_no_receipts()

    def test_mkdir_errno_failures_keep_source_without_success_receipt(self):
        real = os.mkdir
        for number in (errno.EINVAL, errno.EROFS, errno.ENOSPC):
            def fail(path, *args, **kwargs):
                if path == self.name and kwargs.get("dir_fd") is not None:
                    raise OSError(number, os.strerror(number), path)
                return real(path, *args, **kwargs)
            with self.subTest(errno=number), mock.patch.object(os, "mkdir", side_effect=fail):
                with self.assertRaises(OSError) as observed:
                    self.apply()
                self.assertEqual(observed.exception.errno, number)
            self.assertFalse(self.destination.exists())
            self.assertEqual((self.package / "REPORT.txt").read_bytes(), self.content)
            self.assert_no_receipts()

    def test_cli_error_reports_actual_stage_errno_and_target(self):
        real = os.mkdir
        def fail(path, *args, **kwargs):
            if path == self.name and kwargs.get("dir_fd") is not None:
                raise OSError(errno.EINVAL, "constructed mkdir error", path)
            return real(path, *args, **kwargs)
        output = io.StringIO()
        args = ["--source-root", str(self.source), "--volume", str(self.volume), "--target-root", str(self.target), "apply", str(self.plan_path)]
        with mock.patch.object(os, "mkdir", side_effect=fail), contextlib.redirect_stdout(output):
            result = sync.main(args)
        row = json.loads(output.getvalue())
        self.assertEqual(result, 2)
        self.assertEqual(row["phase"], "copy")
        self.assertEqual(row["errno"], errno.EINVAL)
        self.assertEqual(row["path"], str(self.destination / "REPORT.txt"))
        self.assertEqual(row["recovery"], "inspect_target_and_receipts_before_retry")
        self.assert_no_receipts()

    def test_partial_write_is_visible_and_not_overwritten(self):
        real = os.fdopen
        class Partial:
            def __init__(self, fd):
                self.output = real(fd, "wb")
            def __enter__(self):
                return self
            def write(self, data):
                self.output.write(data[:3])
                self.output.flush()
                raise OSError(errno.ENOSPC, "constructed partial write")
            def __exit__(self, *args):
                self.output.close()
        def fail(fd, mode, *args, **kwargs):
            return Partial(fd) if mode == "wb" else real(fd, mode, *args, **kwargs)
        with mock.patch.object(os, "fdopen", side_effect=fail), self.assertRaises(OSError):
            self.apply()
        self.assertEqual((self.destination / "REPORT.txt").read_bytes(), self.content[:3])
        self.assert_no_receipts()
        with self.assertRaisesRegex(sync.SyncError, "existing_content_differs_or_partial"):
            self.apply()
        self.assertEqual((self.destination / "REPORT.txt").read_bytes(), self.content[:3])

    def test_fsync_failure_does_not_publish_receipt(self):
        with mock.patch.object(os, "fsync", side_effect=OSError(errno.EIO, "constructed fsync failure")), self.assertRaises(OSError):
            self.apply()
        self.assert_no_receipts()
        self.assertEqual(self.apply()["status"], "synced_verified")

    def test_corrupt_target_readback_is_not_success(self):
        real = os.fsync
        changed = False
        def corrupt(fd):
            nonlocal changed
            real(fd)
            if not changed:
                changed = True
                (self.destination / "REPORT.txt").write_bytes(b"corrupted")
        with mock.patch.object(os, "fsync", side_effect=corrupt), self.assertRaises(sync.SyncError):
            self.apply()
        self.assert_no_receipts()

    def test_mount_path_replaced_between_check_and_mkdir_no_internal_fallback(self):
        real = os.mkdir
        moved = self.root / "original-volume"
        swapped = False
        def replace(path, *args, **kwargs):
            nonlocal swapped
            if not swapped and path == self.name and kwargs.get("dir_fd") is not None:
                swapped = True
                self.volume.rename(moved)
                real(self.volume)
            return real(path, *args, **kwargs)
        with mock.patch.object(os, "mkdir", side_effect=replace), self.assertRaises((OSError, sync.SyncError)):
            self.apply()
        self.assertTrue(swapped)
        self.assertFalse((self.volume / "Sulde").exists())
        self.assertFalse((self.package / sync.RECEIPT).exists())
        self.assertFalse((moved / "Sulde/tasks/sample" / sync.RECEIPT).exists())

    def test_task_root_replaced_between_check_and_mkdir(self):
        real = os.mkdir
        moved = self.volume / "retired-tasks"
        swapped = False
        def replace(path, *args, **kwargs):
            nonlocal swapped
            if not swapped and path == self.name and kwargs.get("dir_fd") is not None:
                swapped = True
                self.target.rename(moved)
                real(self.target)
            return real(path, *args, **kwargs)
        with mock.patch.object(os, "mkdir", side_effect=replace), self.assertRaises(sync.SyncError):
            self.apply()
        self.assertTrue(swapped)
        self.assertFalse(self.destination.exists())
        self.assert_no_receipts()

    def test_remote_receipt_then_local_failure_can_recover(self):
        real = os.open
        source_inode = self.package.stat().st_ino
        def fail(path, flags, *args, **kwargs):
            descriptor = kwargs.get("dir_fd")
            source_fd = descriptor is not None and os.fstat(descriptor).st_ino == source_inode
            if flags & os.O_WRONLY and (Path(path) == self.package / sync.RECEIPT or source_fd and str(path) == sync.RECEIPT):
                raise PermissionError(errno.EACCES, "constructed local receipt failure", str(path))
            return real(path, flags, *args, **kwargs)
        with mock.patch.object(os, "open", side_effect=fail), self.assertRaises(PermissionError):
            self.apply()
        remote = (self.destination / sync.RECEIPT).read_bytes()
        self.assertFalse((self.package / sync.RECEIPT).exists())
        self.assertEqual(self.apply()["status"], "synced_verified")
        self.assertEqual(remote, (self.package / sync.RECEIPT).read_bytes())
        self.assertEqual(remote, (self.destination / sync.RECEIPT).read_bytes())

    def test_source_package_replacement_never_writes_foreign_receipt(self):
        real = os.open
        original = self.package.stat()
        moved = self.source / "original-sample"
        foreign = self.root / "foreign"
        foreign.mkdir()
        swapped = False
        def replace(path, flags, *args, **kwargs):
            nonlocal swapped
            fd = kwargs.get("dir_fd")
            local_directory = fd is not None and os.fstat(fd).st_ino == original.st_ino
            local_path = Path(path) == self.package / sync.RECEIPT
            if not swapped and flags & os.O_WRONLY and (local_path or local_directory and str(path) == sync.RECEIPT):
                swapped = True
                self.package.rename(moved)
                self.package.symlink_to(foreign, target_is_directory=True)
            return real(path, flags, *args, **kwargs)
        with mock.patch.object(os, "open", side_effect=replace), self.assertRaises((OSError, sync.SyncError)):
            self.apply()
        self.assertTrue(swapped)
        self.assertFalse((foreign / sync.RECEIPT).exists())
        self.assertEqual((moved / "REPORT.txt").read_bytes(), self.content)

    def test_local_plan_parent_replacement_never_writes_foreign_file(self):
        real = os.open
        output = self.root / "output"
        output.mkdir()
        original = output.stat()
        moved = self.root / "original-output"
        foreign = self.root / "foreign"
        foreign.mkdir()
        path = output / "prepared.json"
        swapped = False
        def replace(name, flags, *args, **kwargs):
            nonlocal swapped
            fd = kwargs.get("dir_fd")
            local_directory = fd is not None and os.fstat(fd).st_ino == original.st_ino
            local_path = Path(name) == path
            if not swapped and flags & os.O_WRONLY and (local_path or local_directory and str(name) == path.name):
                swapped = True
                output.rename(moved)
                output.symlink_to(foreign, target_is_directory=True)
            return real(name, flags, *args, **kwargs)
        with mock.patch.object(os, "open", side_effect=replace), self.assertRaises((OSError, sync.SyncError)):
            sync.put_local(path, b"planned evidence\n")
        self.assertTrue(swapped)
        self.assertFalse((foreign / path.name).exists())

    def test_receipt_identity_and_paired_content_are_not_overwritten(self):
        self.apply()
        local = self.package / sync.RECEIPT
        old = local.read_bytes()
        row = json.loads(old)
        row["plan_sha256"] = "f" * 64
        local.write_bytes(sync.encode(row))
        with self.assertRaisesRegex(sync.SyncError, "receipt_identity_mismatch"):
            self.apply()
        self.assertEqual((self.destination / sync.RECEIPT).read_bytes(), old)
        self.assertEqual(local.read_bytes(), sync.encode(row))

    def test_fifo_and_unsupported_anchor_are_explicit(self):
        fifo = self.package / "fifo"
        os.mkfifo(fifo)
        with self.assertRaises(sync.SyncError):
            sync.body(fifo)
        with mock.patch.object(sync, "ANCHORED_IO_SUPPORTED", False), self.assertRaisesRegex(sync.SyncError, "anchored_io_unavailable"):
            self.apply()
        self.assert_no_receipts()


if __name__ == "__main__":
    unittest.main()
