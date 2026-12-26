"""Cross-platform fail-closed exclusive non-blocking store lock backend."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Iterator

from sulde.loader import load_runtime_module
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.runtime import PlatformUnavailable, require_backend

_RESERVED_LEAF_RE = re.compile(
    r"(?i)(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?"
)


def _validate_leaf(name: str) -> str:
    if (
        type(name) is not str
        or not name
        or name in {".", ".."}
        or any(ch in name for ch in '\\/:\x00<>"|?*')
        or any(ord(ch) < 32 for ch in name)
        or name.endswith((" ", "."))
        or _RESERVED_LEAF_RE.fullmatch(name) is not None
    ):
        raise PermissionError(f"invalid lock leaf name: {name!r}")
    return name


def _validate_rel_parts(rel_dir: str | Path) -> tuple[str, ...]:
    if isinstance(rel_dir, Path):
        if rel_dir.is_absolute() or rel_dir.drive:
            raise ValueError("store lock directory must be relative to root")
        raw = rel_dir.as_posix()
        if raw == ".":
            return ()
    elif type(rel_dir) is str:
        raw = rel_dir
        if not raw:
            return ()
        if "\\" in raw or ":" in raw or raw.startswith("/") or raw.endswith("/"):
            raise ValueError("store lock directory must be a clean relative POSIX path")
    else:
        raise ValueError("store lock directory must be a relative path string")
    if any(ch in raw for ch in "\x00\r\n"):
        raise ValueError("invalid control character in store lock directory")
    parts = tuple(raw.split("/"))
    for part in parts:
        if not part or part in {".", ".."}:
            raise ValueError("invalid segment in store lock directory")
        _validate_leaf(part)
    return parts


def _canonical_root(root: str | Path) -> Path:
    if not isinstance(root, (str, Path)):
        raise ValueError("store lock root must be a path")
    raw = os.fspath(root)
    if not raw or any(ch in raw for ch in "\x00\r\n"):
        raise ValueError("invalid store lock root")
    candidate = Path(raw)
    if any(part == ".." for part in candidate.parts):
        raise ValueError("noncanonical store lock root")
    return candidate.absolute()


def _load_windows_store() -> Any:
    return load_runtime_module(
        "scripts/kb/windows_secure_store.py", name="windows_secure_store"
    )


def _close_lock_resources(
    handle: Any | None,
    fd: int,
    locked: bool,
    close_directory: Callable[[], None],
) -> None:
    try:
        try:
            if locked and handle is not None:
                unlock(handle)
        finally:
            if handle is not None:
                handle.close()
            elif fd >= 0:
                os.close(fd)
    finally:
        close_directory()


def _open_windows_directory(
    store: Any,
    base: Path,
    parts: tuple[str, ...],
    *,
    create: bool,
    private: bool,
) -> Any:
    target = base.joinpath(*parts) if parts else base
    if not create:
        return store.Directory(target, private=private)
    root_dir = store.Directory(base, private=private if not parts else False)
    if not parts:
        return root_dir
    if private:
        root_dir.close()
        return store.ensure_private_directory(target)
    current = root_dir
    try:
        for part in parts:
            next_path = current.path / part
            try:
                child = store.Directory(next_path, private=False)
            except FileNotFoundError:
                try:
                    os.mkdir(next_path, mode=0o700)
                except FileExistsError:
                    pass
                child = store.Directory(next_path, private=False)
            current.validate()
            current.close()
            current = child
        return current
    except BaseException:
        current.close()
        raise


def _open_posix_root(base: Path) -> int:
    fd = os.open(base.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in base.parts[1:]:
            if component in {".", ".."}:
                raise ValueError("noncanonical store lock root")
            child = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_posix_directory(
    base: Path, parts: tuple[str, ...], *, create: bool
) -> int:
    fd = _open_posix_root(base)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _windows_store_lock(
    base: Path,
    parts: tuple[str, ...],
    lock_name: str,
    *,
    create: bool,
    private: bool,
    windows_store: Any | None,
) -> Iterator[tuple[Any, Any]]:
    store = _load_windows_store() if windows_store is None else windows_store
    directory = _open_windows_directory(
        store, base, parts, create=create, private=private
    )
    fd = -1
    handle = None
    locked = False
    try:
        fd = directory.open(lock_name, os.O_RDWR | os.O_CREAT, private=private)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError("unsafe correction lock leaf")
        directory.validate_leaf(fd, lock_name, private=private)
        handle = os.fdopen(fd, "r+b")
        fd = -1
        lock_exclusive_nonblocking(handle)
        locked = True
        yield directory, handle
    finally:
        _close_lock_resources(handle, fd, locked, directory.close)


@contextmanager
def _posix_store_lock(
    base: Path,
    parts: tuple[str, ...],
    lock_name: str,
    *,
    create: bool,
) -> Iterator[tuple[int, Any]]:
    dir_fd = _open_posix_directory(base, parts, create=create)
    fd = -1
    handle = None
    locked = False
    try:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(lock_name, flags, 0o600, dir_fd=dir_fd)
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise PermissionError("unsafe correction lock leaf")
        named = os.stat(lock_name, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISREG(named.st_mode) or (named.st_dev, named.st_ino) != (
            opened.st_dev,
            opened.st_ino,
        ):
            raise PermissionError("correction lock leaf identity changed")
        handle = os.fdopen(fd, "r+b")
        fd = -1
        lock_exclusive_nonblocking(handle)
        locked = True
        yield dir_fd, handle
    finally:
        _close_lock_resources(handle, fd, locked, lambda: os.close(dir_fd))


@contextmanager
def exclusive_store_lock(
    root: str | Path,
    rel_dir: str | Path = "",
    lock_name: str = ".guard.lock",
    *,
    operation: str = "correction_lock",
    create: bool = True,
    private: bool = True,
    windows_store: Any | None = None,
) -> Iterator[tuple[Any, Any]]:
    """Acquire an exclusive non-blocking store lock under a pinned canonical directory.

    Yields ``(directory, handle)`` where ``directory`` is a pinned
    ``windows_secure_store.Directory`` on Windows and an integer ``dir_fd`` on
    POSIX. Fails closed with ``PlatformUnavailable`` if the backend is unavailable
    and ``BlockingIOError`` on lock contention.
    """
    backend = require_backend(operation)
    base = _canonical_root(root)
    parts = _validate_rel_parts(rel_dir)
    leaf = _validate_leaf(lock_name)
    if backend == "windows":
        with _windows_store_lock(
            base,
            parts,
            leaf,
            create=create,
            private=private,
            windows_store=windows_store,
        ) as leased:
            yield leased
        return
    if backend == "posix":
        with _posix_store_lock(base, parts, leaf, create=create) as leased:
            yield leased
        return
    raise PlatformUnavailable(
        {
            "operation": operation,
            "status": "unavailable",
            "backend": None,
            "reason": "unsupported_lock_backend",
            "scope": "backend-selection",
            "operation_verified": False,
            "business_authority": False,
        }
    )


@contextmanager
def correction_lock(
    root: str | Path,
    rel_dir: str | Path = "",
    lock_name: str = ".guard.lock",
    *,
    create: bool = True,
    private: bool = True,
    windows_store: Any | None = None,
) -> Iterator[tuple[Any, Any]]:
    """Acquire the canonical ``correction_lock`` exclusive store lock."""
    with exclusive_store_lock(
        root,
        rel_dir,
        lock_name,
        operation="correction_lock",
        create=create,
        private=private,
        windows_store=windows_store,
    ) as leased:
        yield leased


__all__ = ["correction_lock", "exclusive_store_lock"]
