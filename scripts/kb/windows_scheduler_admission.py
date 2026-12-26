"""Cooperating installer/task leases, not permission or scheduler authority.

Tasks retain a shared lease for their entire synchronous child lifetime. The
Windows installer retains the exclusive lease before any deployment effects.
Legacy task runners do not participate: native scheduler preflight must still
reject their Running/Queued actors. Never remove the persistent lock file.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import stat
import uuid

MARKERS = (".deployment.lock", ".generation-switch-fence.json", ".install-recovery/active.json")
_DEPLOYMENT_LEASE = ContextVar("windows_scheduler_deployment_lease", default=None)


def require_deployment_admission(kb_home):
    """Assert the current scope still holds its exclusive lease, not permission."""
    lease = _DEPLOYMENT_LEASE.get()
    if lease is None or not lease["active"] or lease["root"] != Path(kb_home):
        raise RuntimeError("Windows scheduler exclusive deployment lease is required")
    if lease["store"] is not None:
        lease["store"].validate_leaf(lease["fd"], "generation.lock")
    else:
        opened = os.fstat(lease["fd"])
        named = (lease["root"] / ".windows-scheduler-admission/generation.lock").lstat()
        if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
            raise RuntimeError("Windows scheduler deployment lease identity changed")


def require_no_pending_deployment(kb_home):
    # Presence, including malformed bytes or a dangling link, is a refusal.
    # This deliberately does not use general-task fence_refusal's fail-open
    # recovery policy. A background job may simply wait for its next trigger.
    for relative in MARKERS:
        if os.path.lexists(Path(kb_home) / relative):
            raise RuntimeError(f"Windows scheduler not admitted: pending {relative}")


@contextmanager
def admission(kb_home, *, deployment=False, native_store=None):
    root = Path(kb_home)
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise RuntimeError("Windows scheduler admission requires a canonical existing KB home")
    if not deployment:
        require_no_pending_deployment(root)
    directory = root / ".windows-scheduler-admission"
    leaf = "generation.lock"
    store = None
    fd = -1
    locked = False
    claim = None
    completed = False
    lease = None
    lease_token = None
    if os.name == "nt":
        if native_store is None:
            import windows_secure_store as native_store
        store = native_store.ensure_private_directory(directory)
    try:
        if store is not None:
            fd = store.open(leaf, os.O_RDWR | os.O_CREAT)
            native_store.lock(fd, blocking=False, exclusive=deployment)
            locked = True
            store.validate_leaf(fd, leaf)
        else:
            # POSIX supports fixture/contract verification, not native Windows
            # Task Scheduler evidence. Fail closed on aliases or broad modes.
            import fcntl
            directory.mkdir(mode=0o700, exist_ok=True)
            meta = directory.lstat()
            if (not stat.S_ISDIR(meta.st_mode) or directory.resolve() != directory
                    or meta.st_uid != os.getuid() or stat.S_IMODE(meta.st_mode) & 0o077):
                raise PermissionError("scheduler admission directory is not private")
            fd = os.open(directory / leaf, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            meta = os.fstat(fd)
            if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
                    or meta.st_uid != os.getuid() or stat.S_IMODE(meta.st_mode) & 0o077):
                raise PermissionError("scheduler admission lock is not private")
            fcntl.flock(fd, (fcntl.LOCK_EX if deployment else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            locked = True
            named = (directory / leaf).lstat()
            if (meta.st_dev, meta.st_ino) != (named.st_dev, named.st_ino):
                raise PermissionError("scheduler admission lock identity changed")
        if not deployment:
            require_no_pending_deployment(root)
            claim = "task-" + uuid.uuid4().hex + ".json"
            payload = (json.dumps({"schema": "sulde-windows-task-lease-v1", "pid": os.getpid(),
                                   "claim": claim}, sort_keys=True) + "\n").encode("utf-8")
            if store is not None:
                store.publish(claim, payload)
            else:
                claim_fd = os.open(directory / claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(claim_fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                _flush_directory(directory)
        else:
            # Once exclusive, no cooperating task is running. Any remaining
            # receipt is an interrupted/unknown outcome, not proof all child
            # processes exited. Never auto-clear it on parent PID liveness.
            if any(path.name != leaf for path in directory.iterdir()):
                raise RuntimeError("Windows scheduler not admitted: unclosed task lease evidence")
            lease = {"root": root, "store": store, "fd": fd, "active": True}
            lease_token = _DEPLOYMENT_LEASE.set(lease)
        yield
        completed = True
    except BlockingIOError as error:
        raise RuntimeError("Windows scheduler not admitted: generation lease is busy") from error
    finally:
        if lease is not None:
            lease["active"] = False
            _DEPLOYMENT_LEASE.reset(lease_token)
        try:
            if claim is not None and completed:
                if store is not None:
                    store.validate()
                (directory / claim).unlink()
                if store is not None:
                    store.flush()
                else:
                    _flush_directory(directory)
        finally:
            try:
                if locked:
                    if store is not None:
                        native_store.unlock(fd)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                if fd >= 0:
                    os.close(fd)
                if store is not None:
                    store.close()


def _flush_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
