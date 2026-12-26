"""Windows owner-private Agent report handles; no ACL repair or POSIX emulation."""
from __future__ import annotations

import os
from pathlib import Path
import stat

if os.name != "nt":
    raise ImportError("windows_agent_output is Windows-only")

import windows_secure_store as store
from windows_agent_contract import _leaf, canonical_root


class OutputError(ValueError):
    pass


class PinnedRead:
    """Retain no-delete parents and a single-link leaf across report closure."""
    def __init__(self):
        self.directories = []
        self.fd = -1

    def close(self):
        descriptor, self.fd = self.fd, -1
        try:
            if descriptor >= 0:
                os.close(descriptor)
        finally:
            while self.directories:
                self.directories.pop().close()


def _root(path):
    path = Path(path)
    canonical_root(str(path))
    if path.resolve(strict=True) != path:
        raise OutputError("report root must be the accepted physical Windows path")
    return path


def _version(metadata):
    return metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns, metadata.st_mode


def read_regular(root, relative, *, maximum, snapshot=None, pins=None):
    root = _root(root)
    if type(relative) is not str or type(maximum) is not int or maximum <= 0:
        raise OutputError("bounded exact Windows report path required")
    parts = relative.split("/")
    for part in parts:
        _leaf(part)
    lease = PinnedRead()
    retained = False
    try:
        walked = root
        for part in [None, *parts[:-1]]:
            if part is not None:
                walked /= part
            lease.directories.append(store.Directory(walked))
        before_parents = tuple(directory.private_security_stamp() for directory in lease.directories)
        parent = lease.directories[-1]
        lease.fd = parent.open(parts[-1], os.O_RDONLY)
        stamp = store.private_file_stamp(lease.fd)
        before = os.fstat(lease.fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise OutputError("report is not a single-link regular file")
        if before.st_size > maximum:
            raise OutputError("report exceeds the fixed byte-size bound")
        chunks = []
        remaining = before.st_size
        while remaining:
            block = os.read(lease.fd, min(remaining, 64 * 1024))
            if not block:
                raise OutputError("report changed while being read")
            chunks.append(block)
            remaining -= len(block)
        raw = b"".join(chunks)
        if _version(os.fstat(lease.fd)) != _version(before) or store.private_file_stamp(lease.fd) != stamp:
            raise OutputError("report changed while being read")
        parent.validate_leaf(lease.fd, parts[-1])
        after_parents = tuple(directory.private_security_stamp() for directory in lease.directories)
        if after_parents != before_parents:
            raise OutputError("report parent identity/security changed while being read")
        if snapshot is not None:
            snapshot.update(identity=(before_parents, stamp), version=_version(before))
        if pins is not None:
            pins.append(lease)
            retained = True
        return raw
    finally:
        if not retained:
            lease.close()


def publish_canonical(root, path, payload, *, maximum):
    root, path = _root(root), Path(path)
    if path.parent != root / ".codex-agent" or type(payload) is not bytes or len(payload) > maximum:
        raise OutputError("canonical report requires a bounded direct state child")
    _leaf(path.name)
    root_directory = store.Directory(root)
    try:
        state = store.Directory(path.parent)
        try:
            before = root_directory.private_security_stamp(), state.private_security_stamp()
            state.publish(path.name, payload, replace=True)
            if (root_directory.private_security_stamp(), state.private_security_stamp()) != before:
                raise OutputError("canonical report parent identity/security changed")
            rebound = read_regular(path.parent, path.name, maximum=maximum)
            if rebound != payload:
                raise OutputError("canonical report changed after native publication")
            return rebound
        finally:
            state.close()
    finally:
        root_directory.close()
