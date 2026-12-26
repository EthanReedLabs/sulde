#!/usr/bin/env python3
"""Explicit Windows LIVE_SESSION_BRIDGE_FILES transactional migration leaf.

Pure leaf module (zero imports from install_codex_plugin or
install_transaction_journal) implementing the protocol specified in
``spec/platform-runtime.md``:

- Cryptographically pinned predecessor manifest (``KNOWN_BRIDGE_PREDECESSORS``).
- Fail-closed admission inspecting the live Windows cache tree directly via
  bounded iterative ``os.scandir`` (catching NTFS junctions/reparse points,
  hardlinks, bytecode, and non-bridge byte/mode drift).
- Versioned retirement record builder & strict schema/anti-smuggling validator.
- Same-volume external temp staging for atomic forward bridge replacement and
  idempotent byte-exact rollback (zero orphan temp files inside cache root).
- Handle-safe Windows in-place directory mirroring and zero-write ``--dry-run``
  preview.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

sys.dont_write_bytecode = True
if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

MIGRATION_SCHEMA = "sulde-windows-bridge-migration-v1"
MIGRATION_SCHEMA_VERSION = 1
RETIREMENT_RECORD_SCHEMA = "sulde-retired-codex-cache-v1"
ALIAS_MODE_RETAINED_DIRECTORY = "retained_directory"
ALIAS_MODE_RETAINED_BRIDGE_MIGRATION = "retained_directory_bridge_migration"
VALID_MIGRATION_POLICIES = ("strict-manifest", "deny")
DEFAULT_BRIDGE_MIGRATION_POLICY = "strict-manifest"
MIGRATION_FIELDS = frozenset({"migration_schema", "migration_schema_version", "migrated_bridge_files"})
BRIDGE_RELATIVES = frozenset({"scripts/run-hook.sh", "scripts/run-hook.ps1"})
KNOWN_BRIDGE_PREDECESSORS: Mapping[str, frozenset[str]] = MappingProxyType({
    "scripts/run-hook.ps1": frozenset({
        "ad235ea098dea56d0d48232a7f480f83a5b236067e8d5bc0a391e2196e9b5a74",
        "321081c5fb69da9750df009be3d4f89207f2b3e39a69307886fb96435a698092",
    }),
    "scripts/run-hook.sh": frozenset(),
})

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_MAX_TREE_ENTRIES = 20000
_READ_CHUNK = 1024 * 1024


class BridgeMigrationError(RuntimeError):
    """Raised when a Windows bridge migration or rollback check fails closed."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_reparse_or_symlink(path: Path, st: os.stat_result | None = None) -> bool:
    """True when *path* is a symlink, Windows NTFS junction, or reparse point."""
    try:
        meta = path.lstat() if st is None else st
    except OSError:
        return False
    if stat.S_ISLNK(meta.st_mode):
        return True
    if bool(getattr(meta, "st_file_attributes", 0) & _REPARSE_ATTR):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(callable(isjunction) and isjunction(path))


def _is_bytecode_rel(relative: str) -> bool:
    parts = relative.split("/")
    return "__pycache__" in parts or relative.lower().endswith((".pyc", ".pyo"))


def assert_no_reparse_ancestors(
    path: Path, *, stop_at: Path | None = None, error_cls: type[Exception] = BridgeMigrationError
) -> None:
    """Verify no existing ancestor of *path* is a symlink or reparse point."""
    current = Path(os.path.abspath(str(path.expanduser())))
    stop = Path(os.path.abspath(str(stop_at.expanduser()))) if stop_at is not None else None
    chain: list[Path] = []
    while True:
        chain.append(current)
        if stop is not None and current == stop:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
    for ancestor in reversed(chain):
        try:
            meta = ancestor.lstat()
        except FileNotFoundError:
            continue
        if is_reparse_or_symlink(ancestor, meta):
            raise error_cls(f"reparse or symbolic link ancestor refused: {ancestor}")


def _read_regular_file(
    path: Path, *, check_nlink: bool = True, error_cls: type[Exception] = BridgeMigrationError
) -> tuple[bytes, int, os.stat_result]:
    meta = path.lstat()
    if is_reparse_or_symlink(path, meta) or not stat.S_ISREG(meta.st_mode):
        raise error_cls(f"expected regular non-reparse file: {path}")
    if check_nlink and meta.st_nlink != 1:
        raise error_cls(f"hard-linked file refused: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if (meta.st_dev, meta.st_ino) != (opened.st_dev, opened.st_ino):
            raise error_cls(f"file identity changed during open: {path}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, _READ_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), stat.S_IMODE(meta.st_mode), meta
    finally:
        os.close(fd)


def scan_tree_strict(
    root: Path,
    *,
    check_nlink: bool = True,
    check_ancestors: bool = True,
    hash_only: frozenset[str] | set[str] | None = None,
    error_cls: type[Exception] = BridgeMigrationError,
) -> dict[str, tuple[str, int, str | None]]:
    """Bounded iterative os.scandir inventory rejecting symlinks, junctions & hardlinks."""
    if check_ancestors:
        assert_no_reparse_ancestors(root, error_cls=error_cls)
    root_meta = root.lstat()
    if is_reparse_or_symlink(root, root_meta) or not stat.S_ISDIR(root_meta.st_mode):
        raise error_cls(f"expected regular non-reparse directory: {root}")
    entries: dict[str, tuple[str, int, str | None]] = {
        ".": ("directory", stat.S_IMODE(root_meta.st_mode), None)
    }
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        current_dir, prefix = stack.pop()
        with os.scandir(current_dir) as it:
            children = sorted(it, key=lambda e: e.name)
        for entry in children:
            child = Path(entry.path)
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            meta = child.lstat()
            if is_reparse_or_symlink(child, meta):
                raise error_cls(f"reparse or symbolic link entry refused: {child}")
            if stat.S_ISDIR(meta.st_mode):
                entries[rel] = ("directory", stat.S_IMODE(meta.st_mode), None)
                stack.append((child, rel))
            elif stat.S_ISREG(meta.st_mode) and hash_only is not None and rel not in hash_only:
                if check_nlink and meta.st_nlink != 1:
                    raise error_cls(f"hard-linked file refused: {child}")
                entries[rel] = ("file", stat.S_IMODE(meta.st_mode), None)
            elif stat.S_ISREG(meta.st_mode):
                data, mode, _ = _read_regular_file(child, check_nlink=check_nlink, error_cls=error_cls)
                entries[rel] = ("file", mode, _sha256_bytes(data))
            else:
                raise error_cls(f"unsupported filesystem entry refused: {child}")
            if len(entries) > _MAX_TREE_ENTRIES:
                raise error_cls(f"directory tree exceeds bounded scan limit ({_MAX_TREE_ENTRIES}): {root}")
    return entries


def has_reparse_or_symlink_in_tree(root: Path) -> bool:
    """Bounded iterative check for any symlink or NTFS junction/reparse entry under *root*."""
    try:
        meta = root.lstat()
    except OSError:
        return False
    if is_reparse_or_symlink(root, meta):
        return True
    if not stat.S_ISDIR(meta.st_mode):
        return False
    seen = 0
    stack = [root]
    while stack:
        current = stack.pop()
        with os.scandir(current) as it:
            for entry in it:
                child = Path(entry.path)
                seen += 1
                if seen > _MAX_TREE_ENTRIES:
                    return True
                cmeta = child.lstat()
                if is_reparse_or_symlink(child, cmeta):
                    return True
                if stat.S_ISDIR(cmeta.st_mode):
                    stack.append(child)
    return False


def plan_retained_bridge_migration(
    *,
    alias: Path,
    snapshot: Path,
    prepared: Path,
    prestate_bytecode: Sequence[Any],
    prestate_sha256: str,
    prestate_normalized_sha256: str,
    bridge_relatives: Sequence[Path],
    target_bridges: Mapping[Path, tuple[bytes, int]],
    policy: str = DEFAULT_BRIDGE_MIGRATION_POLICY,
    allowed_predecessors: Mapping[str, frozenset[str]] | None = None,
) -> tuple[dict[str, Any], ...] | None:
    """Return explicit bridge migration records if strictly admitted, else None."""
    if policy != "strict-manifest" or prestate_bytecode or prestate_sha256 != prestate_normalized_sha256:
        return None
    predecessors = KNOWN_BRIDGE_PREDECESSORS if allowed_predecessors is None else allowed_predecessors
    bridge_set = {Path(rel).as_posix() for rel in bridge_relatives}
    target_sha_by_rel = {Path(rel).as_posix(): _sha256_bytes(val[0]) for rel, val in target_bridges.items()}
    try:
        live_map = scan_tree_strict(alias, check_nlink=True, check_ancestors=True)
        snap_map = scan_tree_strict(snapshot, check_nlink=False, check_ancestors=False)
        prep_map = scan_tree_strict(prepared, check_nlink=False, check_ancestors=False)
    except (OSError, BridgeMigrationError):
        return None
    if live_map != snap_map or set(snap_map) != set(prep_map):
        return None
    if any(_is_bytecode_rel(rel) for rel in snap_map) or any(_is_bytecode_rel(rel) for rel in prep_map):
        return None
    migrated: list[dict[str, Any]] = []
    for rel in sorted(snap_map):
        s_kind, s_mode, s_sha = snap_map[rel]
        p_kind, p_mode, p_sha = prep_map[rel]
        if rel not in bridge_set:
            if (s_kind, s_mode, s_sha) != (p_kind, p_mode, p_sha):
                return None
            continue
        if s_kind != "file" or p_kind != "file" or s_sha is None or p_sha is None:
            return None
        if s_sha == p_sha:
            if s_mode != p_mode:
                return None
            continue
        if s_sha not in predecessors.get(rel, frozenset()) or p_sha != target_sha_by_rel.get(rel):
            return None
        migrated.append({"relative": rel, "prestate_sha256": s_sha, "target_sha256": p_sha, "mode": p_mode})
    return tuple(migrated) if migrated else None


def retirement_record_payload(
    *,
    alias: Path,
    target: Path,
    version: str,
    tree_sha256: str,
    alias_mode: str | None = None,
    prestate_tree_sha256: str | None = None,
    migrated_bridge_files: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Single shared builder for ``*.retirement.json`` across publish & identity sealing."""
    payload: dict[str, Any] = {
        "schema": RETIREMENT_RECORD_SCHEMA,
        "schema_version": 1,
        "alias": str(alias),
        "target": str(target.resolve()),
        "version": version,
        "tree_sha256": tree_sha256,
    }
    if alias_mode == ALIAS_MODE_RETAINED_DIRECTORY:
        payload["alias_mode"] = ALIAS_MODE_RETAINED_DIRECTORY
    elif alias_mode == ALIAS_MODE_RETAINED_BRIDGE_MIGRATION:
        payload.update({
            "alias_mode": ALIAS_MODE_RETAINED_BRIDGE_MIGRATION,
            "migration_schema": MIGRATION_SCHEMA,
            "migration_schema_version": MIGRATION_SCHEMA_VERSION,
            "prestate_tree_sha256": prestate_tree_sha256,
            "migrated_bridge_files": [dict(item) for item in migrated_bridge_files],
        })
    return payload


def assert_no_smuggled_migration_fields(
    row: Mapping[str, Any], *, error_cls: type[Exception] = BridgeMigrationError
) -> None:
    if any(field in row for field in MIGRATION_FIELDS):
        raise error_cls(f"non-migrated retirement row contains smuggled migration fields: {row.get('alias')}")


def validate_migration_row(
    row: Mapping[str, Any],
    *,
    snapshot_target: Mapping[str, Any] | None = None,
    allowed_predecessors: Mapping[str, frozenset[str]] | None = None,
    error_cls: type[Exception] = BridgeMigrationError,
) -> list[dict[str, Any]]:
    """Fail-closed validation of a ``retained_directory_bridge_migration`` descriptor row."""
    predecessors = KNOWN_BRIDGE_PREDECESSORS if allowed_predecessors is None else allowed_predecessors
    pre_sha, norm_sha, ret_sha = row.get("prestate_tree_sha256"), row.get("prestate_normalized_tree_sha256"), row.get("retired_tree_sha256")
    if (
        row.get("alias_mode") != ALIAS_MODE_RETAINED_BRIDGE_MIGRATION
        or row.get("alias_preexisting") is not False
        or row.get("preexisting_target") is not None
        or row.get("prestate_bytecode_inventory") != []
        or row.get("migration_schema") != MIGRATION_SCHEMA
        or type(row.get("migration_schema_version")) is not int
        or row.get("migration_schema_version") != MIGRATION_SCHEMA_VERSION
        or not isinstance(pre_sha, str) or not _SHA256_RE.fullmatch(pre_sha)
        or not isinstance(norm_sha, str) or pre_sha != norm_sha
        or not isinstance(ret_sha, str) or not _SHA256_RE.fullmatch(ret_sha)
        or pre_sha == ret_sha
    ):
        raise error_cls(f"bridge migration descriptor authority is invalid: {row.get('alias')}")
    items = row.get("migrated_bridge_files")
    if not isinstance(items, list) or not items:
        raise error_cls(f"bridge migration descriptor lacks migrated_bridge_files: {row.get('alias')}")
    snap_files: dict[str, Mapping[str, Any]] | None = None
    if snapshot_target is not None:
        snap_entries = snapshot_target.get("entries")
        if snapshot_target.get("state") != "directory" or not isinstance(snap_entries, list):
            raise error_cls(f"bridge migration snapshot target is malformed: {row.get('alias')}")
        snap_files = {}
        for entry in snap_entries:
            rel = str(entry.get("relative", ""))
            if _is_bytecode_rel(rel):
                raise error_cls(f"bridge migration snapshot contains bytecode entry: {rel}")
            if entry.get("kind") == "file":
                snap_files[rel] = entry
    seen: set[str] = set()
    validated: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"relative", "prestate_sha256", "target_sha256", "mode"}:
            raise error_cls(f"bridge migration file entry is invalid: {row.get('alias')}")
        rel, old_h, new_h, mode = item["relative"], item["prestate_sha256"], item["target_sha256"], item["mode"]
        if (
            not isinstance(rel, str) or rel not in BRIDGE_RELATIVES or rel in seen
            or not isinstance(old_h, str) or not _SHA256_RE.fullmatch(old_h)
            or not isinstance(new_h, str) or not _SHA256_RE.fullmatch(new_h)
            or old_h == new_h
            or old_h not in predecessors.get(rel, frozenset())
            or type(mode) is not int or not (0 <= mode <= 0o7777)
        ):
            raise error_cls(f"bridge migration file digest or mode rejected: {rel}")
        if snap_files is not None:
            snap_entry = snap_files.get(rel)
            if snap_entry is None or snap_entry.get("sha256") != old_h:
                raise error_cls(f"bridge migration prestate differs from sealed snapshot: {rel}")
        seen.add(rel)
        validated.append({"relative": rel, "prestate_sha256": old_h, "target_sha256": new_h, "mode": mode})
    return validated


def verify_retirement_migration_row(
    row: Mapping[str, Any],
    *,
    alias: Path,
    target: Path,
    record: Mapping[str, Any],
    alias_present: bool,
    error_cls: type[Exception] = BridgeMigrationError,
) -> None:
    """Verify descriptor, retirement record, and on-disk target/alias bridge digests."""
    validated = validate_migration_row(row, error_cls=error_cls)
    if (
        record.get("alias_mode") != ALIAS_MODE_RETAINED_BRIDGE_MIGRATION
        or record.get("migration_schema") != MIGRATION_SCHEMA
        or type(record.get("migration_schema_version")) is not int
        or record.get("migration_schema_version") != MIGRATION_SCHEMA_VERSION
        or record.get("prestate_tree_sha256") != row.get("prestate_tree_sha256")
        or record.get("migrated_bridge_files") != validated
    ):
        raise error_cls(f"retired bridge migration record differs: {alias}")
    for item in validated:
        rel, expected_sha = item["relative"], item["target_sha256"]
        target_bytes, _, _ = _read_regular_file(target / rel, check_nlink=False, error_cls=error_cls)
        if _sha256_bytes(target_bytes) != expected_sha:
            raise error_cls(f"retired target bridge digest differs: {target / rel}")
        if alias_present:
            assert_no_reparse_ancestors(alias / rel, stop_at=alias, error_cls=error_cls)
            alias_bytes, _, _ = _read_regular_file(alias / rel, check_nlink=True, error_cls=error_cls)
            if _sha256_bytes(alias_bytes) != expected_sha:
                raise error_cls(f"retained alias bridge digest differs: {alias / rel}")


def _path_is_within(child: Path, parent: Path) -> bool:
    c = Path(os.path.abspath(str(child.expanduser())))
    p = Path(os.path.abspath(str(parent.expanduser())))
    try:
        return os.path.commonpath((str(c), str(p))) == str(p)
    except ValueError:
        return False


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        )
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.FlushFileBuffers.argtypes = (wintypes.HANDLE,)
        kernel.FlushFileBuffers.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateFileW(
            str(directory.resolve(strict=True)), 0xC0000000, 7, None, 3, 0x02000000, None
        )
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.FlushFileBuffers(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _prepare_external_staging(
    staging_dir: Path, alias: Path, *, error_cls: type[Exception] = BridgeMigrationError
) -> Path:
    """Verify/create *staging_dir* outside *alias* and its enumeration root on same st_dev."""
    staging = Path(os.path.abspath(str(staging_dir.expanduser())))
    alias_abs = Path(os.path.abspath(str(alias.expanduser())))
    if _path_is_within(staging, alias_abs) or _path_is_within(staging, alias_abs.parent):
        raise error_cls(f"bridge migration staging directory must lie outside cache root: {staging}")
    assert_no_reparse_ancestors(staging, error_cls=error_cls)
    if not staging.exists():
        staging.mkdir(parents=True, exist_ok=True)
    s_meta = staging.lstat()
    if is_reparse_or_symlink(staging, s_meta) or not stat.S_ISDIR(s_meta.st_mode):
        raise error_cls(f"bridge migration staging directory is unsafe: {staging}")
    a_meta = alias_abs.lstat()
    if s_meta.st_dev != a_meta.st_dev:
        raise error_cls(f"bridge migration staging directory crosses volumes: {staging}")
    return staging


def _write_via_external_staging(
    destination: Path,
    content: bytes,
    mode: int,
    staging_dir: Path,
    *,
    no_replace: bool = False,
    error_cls: type[Exception] = BridgeMigrationError,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{destination.name}.mig.", dir=staging_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            tmp_path.chmod(mode)
        if no_replace:
            if os.name != "nt":
                raise error_cls("no-replace bridge restoration requires Windows")
            os.rename(tmp_path, destination)
        else:
            os.replace(tmp_path, destination)
        _fsync_dir(destination.parent)
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


def _dir_identity(path: Path, *, error_cls: type[Exception]) -> tuple[int, int]:
    meta = path.lstat()
    if is_reparse_or_symlink(path, meta) or not stat.S_ISDIR(meta.st_mode):
        raise error_cls(f"expected non-reparse directory: {path}")
    return (meta.st_dev, meta.st_ino)


def apply_retained_bridge_migration(
    alias: Path,
    *,
    source: Path,
    migrated_bridge_files: Sequence[Mapping[str, Any]],
    staging_dir: Path,
    error_cls: type[Exception] = BridgeMigrationError,
) -> None:
    """Atomically apply whitelisted bridge updates to an occupied Windows cache root."""
    assert_no_reparse_ancestors(alias, error_cls=error_cls)
    root_id = _dir_identity(alias, error_cls=error_cls)
    dir_ids: dict[Path, tuple[int, int]] = {alias: root_id}
    planned: list[tuple[Path, bytes, int]] = []
    for item in migrated_bridge_files:
        rel = str(item["relative"])
        if rel not in BRIDGE_RELATIVES:
            raise error_cls(f"refusing bridge migration outside whitelist: {rel}")
        dest = alias / rel
        cur_parent = alias
        for part in Path(rel).parts[:-1]:
            cur_parent = cur_parent / part
            dir_ids.setdefault(cur_parent, _dir_identity(cur_parent, error_cls=error_cls))
        cur_bytes, _, _ = _read_regular_file(dest, check_nlink=True, error_cls=error_cls)
        cur_sha = _sha256_bytes(cur_bytes)
        if cur_sha not in {item["prestate_sha256"], item["target_sha256"]}:
            raise error_cls(f"refusing to overwrite unexpected live bridge bytes: {dest}")
        src_bytes, src_mode, _ = _read_regular_file(source / rel, check_nlink=False, error_cls=error_cls)
        if _sha256_bytes(src_bytes) != item["target_sha256"]:
            raise error_cls(f"staged bridge migration source digest mismatch: {rel}")
        if cur_sha != item["target_sha256"]:
            planned.append((dest, src_bytes, int(item.get("mode", src_mode))))
    if not planned:
        return
    ext_staging = _prepare_external_staging(staging_dir, alias, error_cls=error_cls)
    for dest, data, mode in planned:
        for tracked, expected_id in dir_ids.items():
            if _dir_identity(tracked, error_cls=error_cls) != expected_id:
                raise error_cls(f"directory identity drifted during bridge migration: {tracked}")
        _write_via_external_staging(dest, data, mode, ext_staging, no_replace=False, error_cls=error_cls)


def _validate_rollback_tree(
    alias: Path,
    expected: Mapping[str, Mapping[str, Any]],
    migrated_map: Mapping[str, Mapping[str, Any]],
    read_blob: Callable[[str], bytes],
    *,
    error_cls: type[Exception],
) -> tuple[set[Path], dict[Path, tuple[int, int]], dict[str, str]]:
    """Whole-tree pre-mutation validation for rollback; writes zero bytes."""
    identities: dict[Path, tuple[int, int]] = {}
    present: set[Path] = set()
    bridge_digests: dict[str, str] = {}
    if not (alias.exists() or alias.is_symlink()):
        return present, identities, bridge_digests
    stack: list[tuple[Path, str]] = [(alias, ".")]
    seen = 0
    while stack:
        current, rel = stack.pop()
        row = expected.get(rel)
        if row is None:
            raise error_cls(f"in-place bridge rollback conflict: unknown entry: {current}")
        meta = current.lstat()
        if is_reparse_or_symlink(current, meta):
            raise error_cls(f"in-place bridge rollback conflict: linked or reparse entry: {current}")
        kind = row["kind"]
        if kind == "directory":
            if not stat.S_ISDIR(meta.st_mode):
                raise error_cls(f"in-place bridge rollback conflict: wrong kind: {current}")
            present.add(current)
            identities[current] = (meta.st_dev, meta.st_ino)
            with os.scandir(current) as it:
                for entry in sorted(it, key=lambda e: e.name):
                    seen += 1
                    if seen > _MAX_TREE_ENTRIES:
                        raise error_cls(f"in-place bridge rollback scan limit exceeded: {alias}")
                    child_rel = entry.name if rel == "." else f"{rel}/{entry.name}"
                    stack.append((Path(entry.path), child_rel))
            continue
        raw, _, _ = _read_regular_file(current, check_nlink=True, error_cls=error_cls)
        present.add(current)
        if rel in migrated_map:
            cur_sha = _sha256_bytes(raw)
            allowed = {migrated_map[rel]["prestate_sha256"], migrated_map[rel]["target_sha256"]}
            if cur_sha not in allowed:
                raise error_cls(f"in-place bridge rollback conflict: foreign bridge bytes: {current}")
            bridge_digests[rel] = cur_sha
        elif raw != read_blob(row["sha256"]):
            raise error_cls(f"in-place bridge rollback conflict: changed non-bridge bytes: {current}")
    return present, identities, bridge_digests


def restore_migrated_bridge_cache(
    alias: Path,
    entries: Sequence[Mapping[str, Any]],
    read_blob: Callable[[str], bytes],
    *,
    migrated_bridge_files: Sequence[Mapping[str, Any]],
    staging_dir: Path,
    error_cls: type[Exception] = BridgeMigrationError,
) -> None:
    """Validate entire *alias* tree first, then restore missing files & revert migrated bridges."""
    assert_no_reparse_ancestors(alias.parent, error_cls=error_cls)
    if alias.parent.resolve() != alias.parent:
        raise error_cls(f"in-place bridge rollback conflict: linked parent: {alias}")
    expected = {str(row["relative"]): row for row in entries}
    migrated_map = {str(item["relative"]): item for item in migrated_bridge_files}
    present, identities, bridge_digests = _validate_rollback_tree(
        alias, expected, migrated_map, read_blob, error_cls=error_cls
    )
    dir_rows = sorted(
        (row for row in entries if row["kind"] == "directory"),
        key=lambda r: (0 if r["relative"] == "." else len(Path(r["relative"]).parts), r["relative"]),
    )
    missing_dirs = [r for r in dir_rows if (alias if r["relative"] == "." else alias / r["relative"]) not in present]
    missing_non_bridge = [
        r for r in entries if r["kind"] == "file" and r["relative"] not in migrated_map and (alias / r["relative"]) not in present
    ]
    bridge_actions = [
        (r, (alias / r["relative"]) not in present)
        for r in entries
        if r["kind"] == "file" and r["relative"] in migrated_map
        and ((alias / r["relative"]) not in present or bridge_digests.get(r["relative"]) != migrated_map[r["relative"]]["prestate_sha256"])
    ]
    if not (missing_dirs or missing_non_bridge or bridge_actions):
        return

    def _check_parents(dest: Path) -> None:
        for parent in reversed(dest.parents):
            if parent in identities and _dir_identity(parent, error_cls=error_cls) != identities[parent]:
                raise error_cls(f"in-place bridge rollback conflict: directory identity changed: {parent}")

    for row in missing_dirs:
        dest = alias if row["relative"] == "." else alias / row["relative"]
        _check_parents(dest)
        dest.mkdir()
        identities[dest] = _dir_identity(dest, error_cls=error_cls)
    ext_staging = _prepare_external_staging(staging_dir, alias, error_cls=error_cls) if (missing_non_bridge or bridge_actions) else None
    for row in missing_non_bridge:
        dest = alias / row["relative"]
        _check_parents(dest)
        _write_via_external_staging(dest, read_blob(row["sha256"]), int(row["mode"]), ext_staging, no_replace=True, error_cls=error_cls)
    for row, was_missing in bridge_actions:
        dest = alias / row["relative"]
        _check_parents(dest)
        _write_via_external_staging(
            dest, read_blob(row["sha256"]), int(row["mode"]), ext_staging, no_replace=was_missing, error_cls=error_cls
        )


def mirror_directory_in_place(source: Path, target: Path) -> dict[str, int]:
    """Windows handle-safe in-place mirror without unlinking *target* root directory."""
    src_abs = Path(os.path.abspath(str(source.expanduser())))
    dst_abs = Path(os.path.abspath(str(target.expanduser())))
    if _path_is_within(src_abs, dst_abs) or _path_is_within(dst_abs, src_abs):
        raise BridgeMigrationError(f"in-place mirror refuses overlapping paths: {src_abs} vs {dst_abs}")
    src_map = scan_tree_strict(src_abs, check_nlink=False, check_ancestors=True)
    assert_no_reparse_ancestors(dst_abs, error_cls=BridgeMigrationError)
    if os.path.lexists(dst_abs):
        dmeta = dst_abs.lstat()
        if is_reparse_or_symlink(dst_abs, dmeta) or not stat.S_ISDIR(dmeta.st_mode):
            raise BridgeMigrationError(f"in-place mirror target is not a regular directory: {dst_abs}")
        if has_reparse_or_symlink_in_tree(dst_abs):
            raise BridgeMigrationError(f"in-place mirror target contains symlink or reparse entry: {dst_abs}")
    else:
        dst_abs.mkdir(parents=True, exist_ok=True)
    written = skipped = removed_files = removed_dirs = 0
    for rel in sorted(r for r, v in src_map.items() if v[0] == "directory" and r != "."):
        dest = dst_abs / rel
        if os.path.lexists(dest) and not dest.is_dir():
            dest.unlink()
        dest.mkdir(parents=True, exist_ok=True)
    for rel in sorted(r for r, v in src_map.items() if v[0] == "file"):
        _, mode, src_sha = src_map[rel]
        dest = dst_abs / rel
        if os.path.lexists(dest):
            if dest.is_dir():
                shutil.rmtree(dest)
            elif _sha256_bytes(dest.read_bytes()) == src_sha:
                skipped += 1
                continue
        _write_via_external_staging(dest, (src_abs / rel).read_bytes(), mode, dst_abs.parent, no_replace=False)
        written += 1
    extra_files: list[Path] = []
    extra_dirs: list[Path] = []
    stack: list[tuple[Path, str]] = [(dst_abs, "")]
    while stack:
        cur, prefix = stack.pop()
        with os.scandir(cur) as it:
            for entry in it:
                child = Path(entry.path)
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                cmeta = child.lstat()
                if rel not in src_map:
                    (extra_dirs if stat.S_ISDIR(cmeta.st_mode) else extra_files).append(child)
                elif stat.S_ISDIR(cmeta.st_mode):
                    stack.append((child, rel))
    for fp in extra_files:
        fp.unlink(missing_ok=True)
        removed_files += 1
    for dp in sorted(extra_dirs, key=lambda p: len(p.parts), reverse=True):
        shutil.rmtree(dp, ignore_errors=False)
        removed_dirs += 1
    return {"written": written, "skipped": skipped, "removed_files": removed_files, "removed_dirs": removed_dirs}


def preview_windows_bridge_migrations(
    *,
    cache_root: Path,
    active_version: str,
    target_plugin_root: Path,
    fallback_plugin_root: Path,
    bridge_relatives: Sequence[Path],
    policy: str = DEFAULT_BRIDGE_MIGRATION_POLICY,
) -> dict[str, Any]:
    """Pure in-memory read-only preview for ``install_codex_plugin.py --dry-run`` (0 writes)."""
    src_root = target_plugin_root if (target_plugin_root / "scripts").is_dir() else fallback_plugin_root
    target_digests: dict[str, str] = {}
    for rel in bridge_relatives:
        rel_posix = Path(rel).as_posix()
        fp = src_root / rel
        if fp.is_file():
            target_digests[rel_posix] = _sha256_bytes(fp.read_bytes())
    caches: list[dict[str, Any]] = []
    counts = {"unchanged": 0, "migratable": 0, "rejected": 0}
    if cache_root.is_dir() and not is_reparse_or_symlink(cache_root):
        with os.scandir(cache_root) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            if entry.name == active_version:
                continue
            cpath = Path(entry.path)
            cmeta = cpath.lstat()
            if is_reparse_or_symlink(cpath, cmeta) or not stat.S_ISDIR(cmeta.st_mode):
                continue
            status, detail, mig_files = _classify_preview_cache(cpath, target_digests, policy)
            counts[status] += 1
            caches.append({"version": entry.name, "status": status, "detail": detail, "migrated_bridge_files": mig_files})
    return {
        "schema": MIGRATION_SCHEMA,
        "schema_version": MIGRATION_SCHEMA_VERSION,
        "policy": policy,
        "target_bridge_source": str(src_root),
        "target_bridge_sha256": target_digests,
        "unchanged_count": counts["unchanged"],
        "migratable_count": counts["migratable"],
        "rejected_count": counts["rejected"],
        "caches": caches,
    }


def _classify_preview_cache(
    cache_dir: Path, target_digests: Mapping[str, str], policy: str
) -> tuple[str, str, list[dict[str, Any]]]:
    try:
        tree = scan_tree_strict(
            cache_dir, check_nlink=True, check_ancestors=True, hash_only=frozenset(target_digests)
        )
    except (OSError, BridgeMigrationError) as err:
        return "rejected", str(err), []
    if any(_is_bytecode_rel(rel) for rel in tree):
        return "rejected", "prestate cache contains bytecode or __pycache__", []
    migrated: list[dict[str, Any]] = []
    for rel, new_sha in sorted(target_digests.items()):
        entry = tree.get(rel)
        if entry is None or entry[0] != "file" or entry[2] is None:
            return "rejected", f"missing bridge file: {rel}", []
        _, mode, old_sha = entry
        if old_sha == new_sha:
            continue
        if policy != "strict-manifest":
            return "rejected", f"bridge migration denied by policy={policy}: {rel}", []
        if old_sha not in KNOWN_BRIDGE_PREDECESSORS.get(rel, frozenset()):
            return "rejected", f"unpinned predecessor digest for {rel}: {old_sha[:16]}", []
        migrated.append({"relative": rel, "prestate_sha256": old_sha, "target_sha256": new_sha, "mode": mode})
    if not migrated:
        return "unchanged", "bridge files already match target", []
    return "migratable", f"{len(migrated)} pinned bridge file(s) eligible", migrated
