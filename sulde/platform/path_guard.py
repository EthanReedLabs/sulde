"""Zero-dependency cross-platform symlink, junction, containment, and lock helpers."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import stat
from typing import IO


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if *path* is a POSIX/Windows symlink, Windows junction, or reparse point."""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(os.path, "isjunction", None)
        if callable(is_junction) and is_junction(path):
            return True
        reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if reparse_attr:
            attrs = getattr(path.lstat(), "st_file_attributes", 0)
            if bool(attrs & reparse_attr):
                return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return True
    return False


def has_symlink_ancestor(path: Path, stop_at: Path | None = None) -> bool:
    """Walk components from *stop_at* (or filesystem root) to *path*; True if any is a symlink/junction."""
    rel: Path | None = None
    cur: Path | None = None
    if stop_at is not None:
        try:
            rel = path.relative_to(stop_at)
            cur = stop_at
        except ValueError:
            abs_stop = Path(os.path.abspath(stop_at))
            abs_path = Path(os.path.abspath(path))
            try:
                rel = abs_path.relative_to(abs_stop)
                cur = abs_stop
            except ValueError:
                rel = None
                cur = None
    if rel is not None and cur is not None:
        if is_reparse_or_symlink(cur):
            return True
        for part in rel.parts:
            cur = cur / part
            if is_reparse_or_symlink(cur):
                return True
        return False

    parts = path.parts
    if not parts:
        return False
    if path.is_absolute():
        cur = Path(parts[0])
        if is_reparse_or_symlink(cur):
            return True
        tail = parts[1:]
    else:
        cur = Path(".")
        tail = parts
    for part in tail:
        cur = cur / part
        if is_reparse_or_symlink(cur):
            return True
    return False


def safe_relative_under(raw: str, root: Path) -> tuple[str, Path] | None:
    """Validate *raw* as a safe path strictly inside *root* with zero symlink/junction escapes.

    Rejects empty strings, NUL/newline bytes, drive-relative paths (e.g. ``C:foo``),
    root-relative paths (``/foo`` or ``\\foo`` unless actually inside *root*), ``..``
    traversal, ``.git`` path segments, and any symlink or Windows junction from *root*
    down to the target.
    """
    if not isinstance(raw, str) or not raw or not raw.strip() or any(c in raw for c in "\x00\r\n"):
        return None
    has_drive = len(raw) >= 2 and raw[0].isascii() and raw[0].isalpha() and raw[1] == ":"
    if has_drive:
        if len(raw) == 2 or raw[2] not in ("/", "\\") or os.name != "nt":
            return None
    if os.name != "nt" and raw.startswith("\\"):
        return None
    if ".." in raw.replace("\\", "/").split("/"):
        return None

    anchored = has_drive or raw.startswith(("/", "\\")) or Path(raw).is_absolute()
    root_res = root.resolve()
    if anchored:
        cand = Path(os.path.abspath(raw))
        root_abs = Path(os.path.abspath(root))
        anchor_root: Path | None = None
        rel_obj: Path | None = None
        for candidate_root in (root_abs, root_res):
            try:
                rel_obj = cand.relative_to(candidate_root)
                anchor_root = candidate_root
                break
            except ValueError:
                continue
        if rel_obj is None or anchor_root is None:
            return None
        parts = PurePosixPath(rel_obj.as_posix()).parts
        if not parts or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in parts):
            return None
        rel_posix = PurePosixPath(*parts).as_posix()
        target = anchor_root / rel_posix
    else:
        norm = raw.replace("\\", "/")
        if norm.endswith("/"):
            return None
        while norm.startswith("./"):
            norm = norm[2:]
        raw_parts = norm.split("/")
        if not norm or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in raw_parts):
            return None
        rel_posix = "/".join(raw_parts)
        anchor_root = root
        target = root / rel_posix

    if has_symlink_ancestor(target, stop_at=anchor_root):
        return None
    target_res = target.resolve(strict=False)
    if not target_res.is_relative_to(root_res):
        return None
    return rel_posix, target_res


def open_regular_lock(lock_path: Path, *, stop_at: Path | None = None) -> IO[bytes]:
    """Open *lock_path* as a binary R/W lock file after refusing symlinks/junctions."""
    parent = lock_path.parent
    if stop_at is not None and has_symlink_ancestor(parent, stop_at=stop_at):
        raise OSError(f"unsafe lock ancestor path: {lock_path}")
    if is_reparse_or_symlink(parent):
        raise OSError(f"unsafe lock parent directory: {parent}")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if is_reparse_or_symlink(parent) or is_reparse_or_symlink(lock_path):
        raise OSError(f"unsafe lock path: {lock_path}")
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    if os.name != "nt":
        flags |= os.O_NONBLOCK
    fd = os.open(lock_path, flags, 0o600)
    try:
        st_f = os.fstat(fd)
        if not stat.S_ISREG(st_f.st_mode) or is_reparse_or_symlink(lock_path):
            raise OSError(f"lock path is not a regular file: {lock_path}")
        st_l = lock_path.lstat()
        if not stat.S_ISREG(st_l.st_mode):
            raise OSError(f"lock path is not a regular file: {lock_path}")
        if st_l.st_ino and (st_l.st_dev, st_l.st_ino) != (st_f.st_dev, st_f.st_ino):
            raise OSError(f"lock path identity changed: {lock_path}")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "r+b")


def read_bounded_regular_bytes(
    path: Path, *, limit: int, stop_at: Path | None = None
) -> bytes:
    """Read up to *limit* bytes from regular file *path*, refusing symlinks/junctions."""
    if stop_at is not None and has_symlink_ancestor(path, stop_at=stop_at):
        raise OSError(f"unsafe ancestor path: {path}")
    if is_reparse_or_symlink(path):
        raise OSError(f"unsafe reparse or symlink path: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if os.name != "nt":
        flags |= os.O_NONBLOCK
    fd = os.open(path, flags)
    try:
        st_f = os.fstat(fd)
        if not stat.S_ISREG(st_f.st_mode) or st_f.st_size > limit or is_reparse_or_symlink(path):
            raise OSError(f"file is not a bounded regular file: {path}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(limit + 1)
    finally:
        os.close(fd)
    if len(raw) > limit:
        raise OSError(f"file exceeds size limit ({limit} bytes): {path}")
    return raw
