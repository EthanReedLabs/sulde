"""Disposable, bounded delivery metadata. Never task/approval/effect authority."""
from __future__ import annotations

from contextlib import closing
import hashlib
import importlib
import json
import os
from pathlib import Path
import stat
import sys
import time
import uuid

from engineering_contract import EvaluationBudget, canonical_bytes
from file_lock import lock_exclusive_nonblocking, unlock
from requirement_evidence import _directory, read_bytes
from sulde_paths import layout


def _load_sibling(name: str, script: str | None = None):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(script or f"{name}.py"), name=name)

SCHEMA = "sulde-reuse-delivery-v1"
TTL = 7 * 86400
MAX_ROWS = 64
MAX_BYTES = 512 * 1024
EPOCH_SLOTS = 4096


def session_key(payload: dict) -> str | None:
    session = payload.get("session_id") or payload.get("sessionId")
    if not isinstance(session, str) or not session:
        return None
    parts = [str(payload.get("client") or payload.get("provider") or "hook"), session]
    return hashlib.sha256(canonical_bytes(parts)).hexdigest()


def key(payload: dict, root: Path) -> str | None:
    session = session_key(payload)
    if session is None:
        return None
    # Physical worktrees, hosts and explicit tasks never share delivery state.
    parts = [str(root), session, str(payload.get("task_id") or ""), str(payload.get("task_epoch") or ""),
             str(payload.get("task_version") or "")]
    return hashlib.sha256(canonical_bytes(parts)).hexdigest()


def offer_guidance(state: dict, topic: str, source_version: str) -> bool:
    """Deduplicate prepared returns in an already task-bound disposable row.

    The caller saves by the existing CAS and returns context only on success.
    This marker establishes no transport receipt, Agent load/adoption or outcome.
    """
    if (not isinstance(topic, str) or not topic or len(topic) > 80
            or not isinstance(source_version, str) or len(source_version) != 64
            or any(c not in "0123456789abcdef" for c in source_version)):
        raise ValueError("invalid guidance identity")
    topics = state.get("guidance", {})
    if type(topics) is not dict:
        topics = {}
    if topics.get(topic) == source_version:
        return False
    state["guidance"] = dict([*(pair for pair in topics.items() if pair[0] != topic), (topic, source_version)][-4:])
    return True


def guidance_observation(state: dict, topic: str) -> dict:
    """Separate optional delivery metadata from unobserved behavior layers."""
    topics = state.get("guidance", {})
    version = topics.get(topic) if isinstance(topics, dict) else None
    return {"topic": topic, "sourceVersion": version, "provided": "return_prepared" if version else "unobserved",
            "loaded": "unobserved", "agent_disposition": "unobserved", "independent_outcome": "unobserved"}


def location() -> Path:
    return layout().cache / "reuse-advice"


def _epoch_name(binding: str) -> str:
    # Bounded invalidation slots, independent of the contended delivery cache.
    # A collision loses optional observations, never adopts the other identity.
    return f"epoch-{int(binding[:8], 16) % EPOCH_SLOTS:03x}.json"


def epoch(binding: str) -> str | None:
    path = location() / _epoch_name(binding)
    try:
        raw = _read_file(path, 256)
    except FileNotFoundError:
        return None
    row = json.loads(raw)
    if (type(row) is not dict or row.get("schema") != SCHEMA or row.get("binding") != binding
            or not isinstance(row.get("epoch"), str) or len(row["epoch"]) != 32):
        return None
    return row["epoch"]


def reset_epoch(binding: str) -> str:
    """Invalidate old delivery before touching the shared cache lock/CAS.

    This is only observed input-boundary metadata. Missing/unreadable/mismatched
    slots make Post ineligible; no permission or task state is affected.
    """
    path = location()
    if os.name == "nt":
        ensure_private_directory = _load_sibling("windows_secure_store", "windows_secure_store.py").ensure_private_directory
        value = uuid.uuid4().hex
        raw = canonical_bytes({"schema": SCHEMA, "binding": binding, "epoch": value})
        with closing(ensure_private_directory(path)) as parent:
            parent.publish(_epoch_name(binding), raw, replace=True)
        return value
    parent = _directory(Path(path.anchor), path.relative_to(path.anchor).as_posix(), create=True)
    value = uuid.uuid4().hex
    temporary = value + ".tmp"
    try:
        raw = canonical_bytes({"schema": SCHEMA, "binding": binding, "epoch": value})
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, _epoch_name(binding), src_dir_fd=parent, dst_dir_fd=parent)
        temporary = None
        return value
    finally:
        if temporary is not None:
            os.unlink(temporary, dir_fd=parent)
        os.close(parent)


def _read_file(path, limit):
    budget = EvaluationBudget(time.monotonic() + .1)
    if os.name == "nt":
        windows_read = _load_sibling("windows_source_io", "windows_source_io.py").read_bytes
        return windows_read(path.parent, path.name, budget, max_bytes=limit, private=True)[0]
    return read_bytes(Path(path.anchor), path.relative_to(path.anchor).as_posix(), budget, max_bytes=limit)


def _read() -> dict:
    path = location() / "delivery.json"
    try:
        raw = _read_file(path, MAX_BYTES)
    except FileNotFoundError:
        return {}
    data = json.loads(raw)
    if (type(data) is not dict or data.get("schema") != SCHEMA
            or type(data.get("rows")) is not dict or len(data["rows"]) > MAX_ROWS):
        raise ValueError("reuse cache schema")
    rows = data["rows"]
    for name, row in rows.items():
        if (not isinstance(name, str) or len(name) != 64 or type(row) is not dict
                or type(row.get("updated")) not in (int, float)
                or type(row.get("value")) is not dict):
            raise ValueError("reuse cache row")
    return rows


def load(binding: str) -> tuple[dict, str | None]:
    row = _read().get(binding)
    if row is None:
        return {}, None
    token = hashlib.sha256(canonical_bytes(row)).hexdigest()
    if not 0 <= time.time() - row["updated"] <= TTL:
        return {}, token
    return row["value"], token


def _publication(binding, expected, value, invalidate_epoch):
    rows = _read()
    current = rows.get(binding)
    token = hashlib.sha256(canonical_bytes(current)).hexdigest() if current is not None else None
    if token != expected:
        return None
    now = time.time()
    rows = {k: v for k, v in rows.items() if 0 <= now - v["updated"] <= TTL}
    if invalidate_epoch is not None:
        # Only observed delivery is invalidated, never business/permission state.
        for row in rows.values():
            if row["value"].get("epoch") == invalidate_epoch:
                row["value"] = {**row["value"], "epoch": "unobserved-input-boundary", "pending": {}}
    rows[binding] = {"updated": now, "value": value}
    rows = dict(sorted(rows.items(), key=lambda pair: pair[1]["updated"])[-MAX_ROWS:])
    return canonical_bytes({"schema": SCHEMA, "rows": rows}, max_bytes=MAX_BYTES)


def _save_windows(binding, expected, value, invalidate_epoch):
    ensure_private_directory = _load_sibling("windows_secure_store", "windows_secure_store.py").ensure_private_directory
    with closing(ensure_private_directory(location())) as parent:
        with os.fdopen(parent.open(".lock", os.O_RDWR | os.O_CREAT), "r+b") as handle:
            lock_exclusive_nonblocking(handle)
            try:
                raw = _publication(binding, expected, value, invalidate_epoch)
                if raw is None:
                    return False
                parent.publish("delivery.json", raw, replace=True)
                return True
            finally:
                unlock(handle)


def save(binding: str, expected: str | None, value: dict, *, invalidate_epoch: str | None = None) -> bool:
    """Short nonblocking CAS; analysis happens before this lock, never inside it.

    Only derived delivery metadata is evicted. Original Hook observations and all
    engineering/approval/effect evidence are outside this cache and untouched.
    """
    canonical_bytes(value, max_bytes=7000)
    if os.name == "nt":
        return _save_windows(binding, expected, value, invalidate_epoch)
    path = location()
    parent = _directory(Path(path.anchor), path.relative_to(path.anchor).as_posix(), create=True)
    lock = None
    temporary = None
    try:
        lock = os.open(".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=parent)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("reuse cache lock")
        with os.fdopen(lock, "r+b", closefd=False) as handle:
            lock_exclusive_nonblocking(handle)
            try:
                raw = _publication(binding, expected, value, invalidate_epoch)
                if raw is None:
                    return False
                temporary = uuid.uuid4().hex + ".tmp"
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=parent)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, "delivery.json", src_dir_fd=parent, dst_dir_fd=parent)
                temporary = None
                return True
            finally:
                unlock(handle)
    finally:
        if temporary is not None:
            os.unlink(temporary, dir_fd=parent)
        if lock is not None:
            os.close(lock)
        os.close(parent)
