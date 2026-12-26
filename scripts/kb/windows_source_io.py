"""Bounded Windows source observations using existing no-reparse handles.

Business sources need not have private journal ACLs. Derived cache leaves do.
Neither profile follows reparse points, accepts hard links, repairs ACLs or
imports project code. Parent leases survive through readback and cleanup.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sys

if os.name == "nt":
    import msvcrt
else:
    msvcrt = None  # type: ignore[assignment]

from engineering_contract import digest, relative_path
import windows_secure_store as _win_store
from windows_secure_store import Directory


def stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def directory_stamp(directory):
    directory.validate()
    return stamp(directory.path.stat(follow_symlinks=False))


def file_stamp(root, path):
    target = Path(root).absolute().joinpath(*relative_path(path).split("/"))
    with closing(Directory(target.parent, private=False)) as directory:
        return stamp(directory.stat(target.name))


def open_directory(root, path="", *, create=False, private=False):
    """Open (and optionally create) a canonical non-reparse directory under root."""
    if type(path) is not str:
        raise ValueError("invalid directory path")
    base = Path(root).absolute()
    parts = relative_path(path).split("/") if path else []
    if not create:
        return Directory(base.joinpath(*parts) if parts else base, private=private)
    with closing(Directory(base, private=private if not parts else False)):
        pass
    if not parts:
        return Directory(base, private=private)
    if private:
        return _win_store.ensure_private_directory(base.joinpath(*parts))
    current = Directory(base, private=False)
    try:
        for part in parts:
            if hasattr(_win_store, "_leaf"):
                _win_store._leaf(part)
            next_path = current.path / part
            try:
                child = Directory(next_path, private=False)
            except FileNotFoundError:
                try:
                    os.mkdir(next_path, mode=0o700)
                except FileExistsError:
                    pass
                child = Directory(next_path, private=False)
            current.validate()
            current.close()
            current = child
        return current
    except BaseException:
        current.close()
        raise


def directory_fd(root, path="", *, create=False, private=False) -> int:
    """Return an OS file descriptor for a validated non-reparse directory."""
    if msvcrt is None:
        raise OSError("msvcrt is Windows-only")
    directory = open_directory(root, path, create=create, private=private)
    handle = None
    try:
        handle = directory.handles.pop()
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_NOINHERIT)
        handle = None
        return fd
    finally:
        if handle is not None:
            directory.handles.append(handle)
        directory.close()


def watch_directory(snapshot, root, path, fd):
    def current():
        with closing(open_directory(root, path, private=False)) as opened:
            return directory_stamp(opened)
    snapshot.capture("directory", root, path, lambda: (None, directory_stamp(fd)), current)


def publish_receipt(directory, row, output, budget):
    if not budget.publishable():
        raise ValueError("record deadline exhausted")
    directory.publish(f"{row['revision']:08d}-{digest(row['request_id'])}.json", output)
    return row


@contextmanager
def open_new_file(path):
    """Exclusive private output under a retained parent; never follow a leaf."""
    target = Path(path).absolute()
    with closing(Directory(target.parent)) as directory:
        with os.fdopen(directory.open(target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as stream:
            yield stream


def read_bytes(root, path, budget, *, max_bytes=None, limit_error=ValueError, budget_error=ValueError, private=False):
    target = Path(root).absolute().joinpath(*relative_path(path).split("/"))
    with closing(Directory(target.parent, private=private)) as directory:
        return read_from(directory, target.name, budget, max_bytes=max_bytes,
                         limit_error=limit_error, budget_error=budget_error, private=private)


def read_from(directory, name, budget, *, max_bytes=None, limit_error=ValueError, budget_error=ValueError, private=False):
    """One bounded read under a caller-retained directory, never a global cache."""
    sys.audit("open", name, None, os.O_RDONLY)
    descriptor = directory.open(name, os.O_RDONLY, private=private)
    try:
        before = os.fstat(descriptor)
        if max_bytes is not None and before.st_size > max_bytes:
            raise limit_error("source exceeds per-file limit")
        if not budget.reserve(paths=1, references=1, read_bytes=before.st_size):
            raise budget_error("source budget exhausted")
        chunks = bytearray()
        while len(chunks) <= before.st_size:
            block = os.read(descriptor, min(65536, before.st_size + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
        after = os.fstat(descriptor)
        # One named reopen binds current identity and metadata together.
        # Every no-delete ancestor lease remains retained through this read.
        current_descriptor = directory.open(name, os.O_RDONLY, private=private)
        try:
            current = os.fstat(current_descriptor)
        finally:
            os.close(current_descriptor)
        if stamp(before) != stamp(after) or stamp(after) != stamp(current) or len(chunks) != before.st_size:
            raise ValueError("source changed during read")
        if not budget.publishable():
            raise budget_error("source deadline exhausted")
        return bytes(chunks), stamp(current)
    finally:
        os.close(descriptor)
