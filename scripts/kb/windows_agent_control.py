"""Current Windows task controls, not an execution/approval permission profile.

External controls permit shared read but no untrusted mutation. Frozen copies
are private with read-only grants. Existing ACLs are validated, never repaired;
only new publication staging is sealed before visibility. As on POSIX, a file
owner can deliberately change its permissions: bounded digest/identity/security
revalidation remains necessary and is not replaced by a READONLY attribute.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat

if os.name != "nt":
    raise ImportError("windows_agent_control is Windows-only")

import msvcrt
import windows_secure_store as store


def _absolute(path):
    return Path(os.path.abspath(Path(path).expanduser()))


def _directory_stamp(directory, *, static):
    directory.validate()
    return directory.identity, store._validate_security(directory.handle, directory=not static)


def _file_stamp(descriptor, *, static):
    handle = msvcrt.get_osfhandle(descriptor)
    return (store._identity(handle, directory=False),
            store._validate_security(handle, directory=not static, readonly=static))


def _version(metadata):
    return (metadata.st_dev, metadata.st_ino, metadata.st_nlink, metadata.st_size,
            metadata.st_mtime_ns, metadata.st_ctime_ns, metadata.st_mode)


def state_directory(root):
    root = _absolute(root)
    parent = store.Directory(root)
    try:
        before = _directory_stamp(parent, static=False)
        state = root / ".codex-agent"
        directory = store.ensure_private_directory(state)
        try:
            directory.private_security_stamp()
            if _directory_stamp(parent, static=False) != before:
                raise PermissionError("control workspace identity or security changed")
        finally:
            directory.close()
        # A retry after a visible mkdir/failed flush must also prove resync.
        parent.flush()
        return state
    finally:
        parent.close()


def control_root(path):
    """Owner checked and mutation protected, but shared read is permitted."""
    path = _absolute(path)
    directory = store.Directory(path)
    try:
        _directory_stamp(directory, static=False)
        return path
    finally:
        directory.close()


def directory_identity(path):
    """Native volume serial/file index, not synthetic POSIX UID/mode metadata."""
    path = _absolute(path)
    # This entrypoint binds identity, not an additional ACL admission policy.
    # The control-root and individual file entrypoints enforce their own ACLs.
    directory = store.Directory(path, private=False)
    try:
        directory.validate()
        volume, index = directory.identity
        return {"path": str(path), "device": volume, "inode": index}
    finally:
        directory.close()


def read_control(path, *, allowed_parent, expected_sha256, static, maximum):
    if type(static) is not bool or type(maximum) is not int or maximum <= 0:
        raise ValueError("explicit bounded Windows control read required")
    if expected_sha256 is not None and (type(expected_sha256) is not str
            or re.fullmatch(r"[a-f0-9]{64}", expected_sha256) is None):
        raise ValueError("control SHA-256 binding is invalid")
    parent_path, candidate = _absolute(allowed_parent), _absolute(path)
    store._leaf(candidate.name)
    if candidate.parent != parent_path:
        raise ValueError("control must be a direct child of its accepted parent")
    parent = store.Directory(parent_path)
    descriptor = -1
    try:
        parent_stamp = _directory_stamp(parent, static=static)
        descriptor = parent.open(candidate.name, os.O_RDONLY, private=static)
        stamp = _file_stamp(descriptor, static=static)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise PermissionError("control is not a single-link regular file")
        if not 0 < before.st_size <= maximum:
            raise ValueError("control size is empty or exceeds the safety bound")
        chunks, remaining = [], before.st_size + 1
        while remaining:
            block = os.read(descriptor, min(remaining, 65536))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        raw = b"".join(chunks)
        if (len(raw) != before.st_size or _version(os.fstat(descriptor)) != _version(before)
                or _file_stamp(descriptor, static=static) != stamp):
            raise ValueError("control changed while it was read")
        parent.validate_leaf(descriptor, candidate.name, private=static)
        if _directory_stamp(parent, static=static) != parent_stamp:
            raise ValueError("control parent identity or security changed while it was read")
        digest = hashlib.sha256(raw).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise ValueError("control SHA-256 binding mismatch")
        return raw, digest, candidate
    finally:
        try:
            if descriptor >= 0:
                os.close(descriptor)
        finally:
            parent.close()


def install_static(state, target_name, payload, *, maximum):
    store._leaf(target_name)
    if type(payload) is not bytes or not 0 < len(payload) <= maximum:
        raise ValueError("static control requires bounded nonempty exact bytes")
    state = _absolute(state)
    parent = store.Directory(state)
    try:
        before = parent.private_security_stamp()
        target = state / target_name
        digest = hashlib.sha256(payload).hexdigest()
        try:
            existing = read_control(target, allowed_parent=state, expected_sha256=digest,
                                    static=True, maximum=maximum)
        except FileNotFoundError:
            try:
                parent.publish(target_name, payload, readonly=True)
            except FileExistsError:
                # Race winner is evidence to validate, never overwrite/repair.
                pass
        else:
            if existing[0] != payload:
                raise ValueError("existing static control has different bytes")
        # Includes the existing-file/retry path: a visible file by itself is
        # not acknowledgment of a previous failed directory sync.
        parent.flush()
        if read_control(target, allowed_parent=state, expected_sha256=digest,
                        static=True, maximum=maximum)[0] != payload:
            raise ValueError("installed static control bytes changed")
        if parent.private_security_stamp() != before:
            raise PermissionError("static control parent identity or security changed")
        return target
    finally:
        parent.close()
