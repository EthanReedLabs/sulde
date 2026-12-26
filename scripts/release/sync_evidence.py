#!/usr/bin/env python3
"""Copy immutable evidence packages, then verify and publish paired receipts.

Reuses the task-level sync format. This is a filesystem tool, not an authority
or a background service. Errors never authorize retries or delete evidence.
"""
from __future__ import annotations

import argparse
import datetime
import functools
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys

sys.dont_write_bytecode = True
PLAN_SCHEMA = "sulde-evidence-sync-plan-v1"
RECEIPT_SCHEMA = "sulde-evidence-sync-receipt-v1"
RECEIPT = "SYNC-RECEIPT.json"
ANCHORED_IO_SUPPORTED = (os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd
                         and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"))


class SyncError(ValueError):
    def __init__(self, phase, reason, path=None, error=None):
        super().__init__(reason)
        self.phase, self.reason, self.path = phase, reason, str(path) if path else None
        self.errno = getattr(error, "errno", None)


def digest(content):
    return hashlib.sha256(content).hexdigest()


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def relative(value):
    if not isinstance(value, str) or not value or "\\" in value:
        raise SyncError("validate", "invalid_relative_path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise SyncError("validate", "invalid_relative_path", value)
    return path


def body(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise SyncError("read", "noncanonical_or_symlinked_path", path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise SyncError("read", "not_a_regular_file", path)
        return source.read()


def put_local(path, content):
    """Existing task directories only; never replace a local fact or receipt."""
    path = Path(path)
    with LocalDirectory(path.parent) as directory:
        directory.put(path.name, content)


def plan(names, *, source_root, target_root):
    source_root, target_root = Path(source_root), Path(target_root)
    packages = []
    seen_sources = set()
    if len(set(names)) != len(names) or not names:
        raise SyncError("plan", "empty_or_duplicate_package_names")
    for name in names:
        if len(relative(name).parts) != 1 or name != str(relative(name)) or "/" in name:
            raise SyncError("plan", "invalid_package_name", name)
        source = source_root / name
        metadata = source.lstat()
        identity = metadata.st_dev, metadata.st_ino
        if not stat.S_ISDIR(metadata.st_mode) or identity in seen_sources:
            raise SyncError("plan", "duplicate_or_non_directory_package", source)
        seen_sources.add(identity)
        pending = json.loads(body(source / "PENDING.json"))
        raw = body(source / "SHA256.json")
        if not isinstance(pending, dict):
            raise SyncError("plan", "invalid_pending_record", source)
        if digest(raw) != pending.get("manifest_sha256"):
            raise SyncError("plan", "manifest_digest_mismatch", source)
        manifest = json.loads(raw)
        if not isinstance(manifest, dict):
            raise SyncError("plan", "invalid_manifest", source)
        rows = manifest.get("files")
        prefix = PurePosixPath(".")
        if rows is None:
            rows = [dict(path=key, **value) for key, value in manifest.items()]
            prefix = PurePosixPath("files")
        if not isinstance(rows, list):
            raise SyncError("plan", "invalid_manifest_rows", source)
        target = Path(pending["target"])
        if (not target.is_absolute() or not target.is_relative_to(target_root)
                or target == target_root or target.resolve() != target):
            raise SyncError("plan", "target_outside_canonical_root", target)
        if len(rows) != pending.get("file_count", pending.get("files")):
            raise SyncError("plan", "manifest_count_mismatch", source)
        files = []
        for row in rows:
            if not isinstance(row, dict):
                raise SyncError("plan", "invalid_manifest_row", source)
            rel = prefix / relative(row["path"])
            content = body(source / rel)
            if type(row["bytes"]) is not int or row["bytes"] < 0 or len(content) != row["bytes"] or digest(content) != row["sha256"]:
                raise SyncError("plan", "source_size_or_digest_mismatch", source / rel)
            files.append(dict(path=str(rel), bytes=len(content), sha256=digest(content)))
        if sum(row["bytes"] for row in rows) != pending.get("total_bytes", pending.get("bytes")):
            raise SyncError("plan", "manifest_total_mismatch", source)
        for metadata in ("SHA256.json", "PENDING.json", "SOURCE-COMMIT.json"):
            if (source / metadata).exists() and not any(row["path"] == metadata for row in files):
                content = body(source / metadata)
                files.append(dict(path=metadata, bytes=len(content), sha256=digest(content)))
        if len({row["path"] for row in files}) != len(files) or any(row["path"] == RECEIPT for row in files):
            raise SyncError("plan", "duplicate_or_reserved_path", source)
        packages.append(dict(name=name, source=str(source), target=str(target), files=files,
                             manifest_sha256=digest(raw), manifest_files=len(rows)))
    return dict(schema=PLAN_SCHEMA, packages=packages, deletes=False)


def file_operation(method):
    """Attach the failing I/O owner's context before nested guards unwind."""
    @functools.wraps(method)
    def call(self, rel, *args, **kwargs):
        try:
            return method(self, rel, *args, **kwargs)
        except OSError as error:
            if not hasattr(error, "sync_phase"):
                error.sync_phase = self.phase
                native = getattr(error, "filename", None)
                error.sync_path = str(native if native and Path(native).is_absolute() else self.root / rel)
            raise
    return call


class Target:
    """Pin the existing mounted root; all child I/O is relative to its fd."""
    write_phase = "copy"
    read_phase = "readback"
    def __init__(self, volume, root):
        self.volume, self.root = Path(volume), Path(root)
        self.volume_fd = self.fd = None
        self.phase, self.path = "target", self.root

    def __enter__(self):
        if not ANCHORED_IO_SUPPORTED:
            raise SyncError("target", "anchored_io_unavailable")
        if (not self.volume.is_mount() or self.volume.resolve(strict=True) != self.volume
                or not self.root.is_relative_to(self.volume) or self.root.resolve(strict=True) != self.root):
            raise SyncError("target", "mounted_existing_canonical_root_required", self.root)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            self.volume_fd = os.open(self.volume, flags)
            current = os.dup(self.volume_fd)
            try:
                for part in self.root.relative_to(self.volume).parts:
                    child = os.open(part, flags, dir_fd=current)
                    os.close(current)
                    current = child
                self.fd = current
            except BaseException:
                os.close(current)
                raise
            self.volume_identity = self.identity(self.volume_fd)
            self.root_identity = self.identity(self.fd)
            self.check()
            return self
        except BaseException as error:
            self.__exit__(type(error), error, error.__traceback__)
            raise

    @staticmethod
    def identity(fd):
        value = os.fstat(fd)
        return value.st_dev, value.st_ino

    def check(self):
        for path, expected in ((self.volume, self.volume_identity), (self.root, self.root_identity)):
            value = path.lstat()
            if (not stat.S_ISDIR(value.st_mode) or path.resolve(strict=True) != path
                    or (value.st_dev, value.st_ino) != expected):
                raise SyncError("target", "root_identity_changed", path)
        if not self.volume.is_mount() or self.root_identity[0] != self.volume_identity[0]:
            raise SyncError("target", "mount_identity_changed", self.volume)

    def parent(self, rel, *, create=False):
        self.check()
        fd = os.dup(self.fd)
        try:
            for part in relative(str(rel)).parent.parts:
                try:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    self.check()
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
                if os.fstat(fd).st_dev != self.root_identity[0]:
                    raise SyncError("target", "nested_mount_not_allowed", rel)
            self.check()
            return fd
        except BaseException:
            os.close(fd)
            raise

    @file_operation
    def read(self, rel):
        self.phase, self.path = self.read_phase, self.root / rel
        fd = self.parent(rel)
        try:
            leaf = os.open(relative(str(rel)).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(leaf, "rb") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise SyncError("readback", "not_a_regular_file", rel)
                content = source.read()
            self.check()
            return content
        finally:
            os.close(fd)

    @file_operation
    def put(self, rel, content):
        self.phase, self.path = self.write_phase, self.root / rel
        fd = self.parent(rel, create=True)
        try:
            self.check()
            try:
                leaf = os.open(relative(str(rel)).name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            except FileExistsError:
                if self.read(rel) != content:
                    raise SyncError("copy", "existing_content_differs_or_partial", rel)
                return
            with os.fdopen(leaf, "wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.fsync(fd)
            self.check()
        finally:
            os.close(fd)
        if self.read(rel) != content:
            raise SyncError("readback", "target_content_mismatch", rel)

    def __exit__(self, _kind, error, _traceback):
        if isinstance(error, OSError) and not hasattr(error, "sync_phase"):
            error.sync_phase = self.phase
            native = getattr(error, "filename", None)
            error.sync_path = str(native if native and Path(native).is_absolute() else self.path)
        for name in ("fd", "volume_fd"):
            descriptor = getattr(self, name)
            if descriptor is not None:
                os.close(descriptor)
                setattr(self, name, None)


class LocalDirectory(Target):
    """The same anchored I/O, with a pinned local package instead of a mount."""
    write_phase = "local_record"
    read_phase = "source_read"

    def __init__(self, root):
        super().__init__(root, root)

    def __enter__(self):
        if not ANCHORED_IO_SUPPORTED:
            raise SyncError("local_record", "anchored_io_unavailable", self.root)
        before = self.root.lstat()
        if not stat.S_ISDIR(before.st_mode) or self.root.resolve(strict=True) != self.root:
            raise SyncError("local_record", "unsafe_directory", self.root)
        try:
            self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self.root_identity = self.identity(self.fd)
            if self.root_identity != (before.st_dev, before.st_ino):
                raise SyncError("local_record", "directory_identity_changed", self.root)
            self.check()
            return self
        except BaseException as error:
            self.__exit__(type(error), error, error.__traceback__)
            raise

    def check(self):
        value = self.root.lstat()
        if (not stat.S_ISDIR(value.st_mode) or self.root.resolve(strict=True) != self.root
                or (value.st_dev, value.st_ino) != self.root_identity):
            raise SyncError("local_record", "directory_identity_changed", self.root)


def optional(read):
    try:
        return read()
    except FileNotFoundError:
        return None


def apply(path, *, source_root, target_root, volume):
    raw = body(Path(path))
    frozen = json.loads(raw)
    if (not isinstance(frozen, dict) or frozen.get("schema") != PLAN_SCHEMA or frozen.get("deletes") is not False
            or not isinstance(frozen.get("packages"), list)
            or frozen != plan([row["name"] for row in frozen["packages"]], source_root=source_root, target_root=target_root)):
        raise SyncError("apply", "plan_or_source_changed", path)
    completed = []
    with Target(volume, target_root) as target:
        for package in frozen["packages"]:
            source = Path(package["source"])
            with LocalDirectory(source) as source_directory:
                base = Path(package["target"]).relative_to(target_root)
                for row in package["files"]:
                    target.phase, target.path = "source_read", source / row["path"]
                    content = source_directory.read(row["path"])
                    if len(content) != row["bytes"] or digest(content) != row["sha256"]:
                        raise SyncError("copy", "source_changed", source / row["path"])
                    target.put(base / row["path"], content)
                for row in package["files"]:
                    content = target.read(base / row["path"])
                    if len(content) != row["bytes"] or digest(content) != row["sha256"]:
                        raise SyncError("readback", "target_size_or_digest_mismatch", base / row["path"])
                local = optional(lambda: source_directory.read(RECEIPT))
                remote = optional(lambda: target.read(base / RECEIPT))
                def validate(content):
                    receipt = json.loads(content)
                    if (not isinstance(receipt, dict) or receipt.get("schema") != RECEIPT_SCHEMA or receipt.get("status") != "synced_verified"
                            or receipt.get("source") != str(source) or receipt.get("target") != package["target"]
                            or receipt.get("manifest_sha256") != package["manifest_sha256"]
                            or receipt.get("plan_sha256") != digest(raw)
                            or receipt.get("manifest_files") != package["manifest_files"]
                            or receipt.get("copied_files_including_metadata") != len(package["files"])
                            or receipt.get("bytes_including_metadata") != sum(row["bytes"] for row in package["files"])
                            or receipt.get("external_readback") != "all_matched"
                            or receipt.get("source_retained") is not True or receipt.get("deletes") is not False):
                        raise SyncError("receipt", "receipt_identity_mismatch", source)
                    return receipt
                if local is not None:
                    validate(local)
                if remote is not None:
                    validate(remote)
                if local is not None and remote is not None and local != remote:
                    raise SyncError("receipt", "paired_receipts_differ", source)
                content = local or remote
                if content is None:
                    content = encode(dict(schema=RECEIPT_SCHEMA, status="synced_verified",
                        recorded_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        source=str(source), target=package["target"], manifest_sha256=package["manifest_sha256"],
                        plan_sha256=digest(raw), manifest_files=package["manifest_files"],
                        copied_files_including_metadata=len(package["files"]),
                        bytes_including_metadata=sum(row["bytes"] for row in package["files"]),
                        external_readback="all_matched", source_retained=True, deletes=False))
                try:
                    target.put(base / RECEIPT, content)
                except SyncError as error:
                    if error.reason != "existing_content_differs_or_partial" or local is not None:
                        raise
                    # Another complete publisher may have won the exclusive create.
                    content = target.read(base / RECEIPT)
                    validate(content)
                target.phase, target.path = "local_receipt", source / RECEIPT
                source_directory.put(RECEIPT, content)
                if target.read(base / RECEIPT) != source_directory.read(RECEIPT):
                    raise SyncError("receipt", "paired_receipt_readback_mismatch", source)
                completed.append(validate(content))
        target.check()
    return dict(status="synced_verified", packages=len(completed),
        manifest_files=sum(row["manifest_files"] for row in completed),
        copied_files_including_metadata=sum(row["copied_files_including_metadata"] for row in completed),
        local_sources_retained=True, deletes=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path.cwd() / ".ai-workspace/pending-archives")
    parser.add_argument("--volume", type=Path, default=Path("/Volumes/Optimus"))
    parser.add_argument("--target-root", type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    prepare = sub.add_parser("plan")
    prepare.add_argument("output", type=Path)
    prepare.add_argument("names", nargs="+")
    execute = sub.add_parser("apply")
    execute.add_argument("input", type=Path)
    args = parser.parse_args(argv)
    root = args.target_root or args.volume / "Sulde/tasks"
    try:
        if args.action == "plan":
            result = plan(args.names, source_root=args.source_root, target_root=root)
            put_local(args.output.absolute(), encode(result))
            output = dict(status="planned", plan=str(args.output), sha256=digest(body(args.output.absolute())),
                          packages=len(result["packages"]), manifest_files=sum(row["manifest_files"] for row in result["packages"]))
        else:
            output = apply(args.input.absolute(), source_root=args.source_root, target_root=root, volume=args.volume)
        print(json.dumps(output, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(json.dumps(dict(status="incomplete", phase=getattr(error, "phase", getattr(error, "sync_phase", args.action)),
            reason=getattr(error, "reason", type(error).__name__), errno=getattr(error, "errno", None),
            path=getattr(error, "path", None) or getattr(error, "sync_path", None) or getattr(error, "filename", None),
            recovery="inspect_target_and_receipts_before_retry",
            local_sources_retained=True, deletes=False), ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
