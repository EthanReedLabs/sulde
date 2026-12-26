"""Idempotent formal publication. Unknown writes are observed, never replayed.

The caller owns source qualification and the normal document import contract.
This adapter only invokes the established writer and its read-only verifier.
It has no business authority and never writes vectors or knowledge rows itself.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import hashlib
from pathlib import Path
import tempfile

from file_lock import lock_exclusive_nonblocking, unlock
from memory_review import digest


def publish_source(home: Path, checksum: str, body: str) -> Path:
    """No-clobber, rebuildable source projection, never a fabricated fact."""
    directory = home / "sediment-sources"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("source projection directory is a symlink")
    path = directory / (checksum + ".txt")
    raw = body.encode("utf-8")
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError("source projection checksum mismatch")
    descriptor, temporary = tempfile.mkstemp(prefix=".source-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.is_symlink() or not path.is_file() or path.stat().st_size != len(raw) or path.read_bytes() != raw:
                raise ValueError("source projection identity changed")
    finally:
        Path(temporary).unlink(missing_ok=True)
    return path


@contextmanager
def _publication_lock(directory: Path):
    lock_path = directory / ".publish.lock"
    with lock_path.open("a+", encoding="utf-8") as stream:
        if lock_path.stat().st_size == 0:
            stream.write("0")
            stream.flush()
        stream.seek(0)
        lock_exclusive_nonblocking(stream)
        try:
            yield
        finally:
            unlock(stream)


def _write(path: Path, record: dict) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".publish-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        Path(temporary).unlink(missing_ok=True)


def publish(home: Path, *, payload: dict, work_binding: dict,
            qualifications: list[dict], target: dict, writer, observe, context=None) -> dict:
    """Publish once; callbacks are the formal writer and same-target readback.

    `writer(op_key, work_binding)` performs the normal atomic body/history/index
    transaction. `observe(op_key, payload)` must return status=complete only
    after formal body, history and index readback; an operation receipt alone
    is not accepted as verification. Exceptions are kept as safe type labels.
    The operation key binds the store/routing epoch, input work and canonical
    payload. Recovery always uses this exact persisted key without a writer.
    """
    if (not qualifications or any(item.get("status") != "qualified" for item in qualifications)
            or not isinstance(work_binding, dict) or not work_binding):
        return {"status": "needs_evidence", "knowledge_write_performed": False,
                "business_authority": False}
    identity = {key: target[key] for key in ("backend", "store_id", "routing_epoch")}
    canonical = json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    # Document byte hashes are already canonicalized by the normal store.
    # Sorting the unordered import set avoids a new operation for iteration order.
    canonical["documents"] = sorted(canonical["documents"], key=lambda item: item["source_path"])
    for document in canonical["documents"]:
        document["content"] = document["content"].replace("\r\n", "\n").replace("\r", "\n")
    payload_sha256 = digest(canonical)
    binding = {"schema": "sulde-knowledge-publication-v1", "target": identity,
               "work": work_binding, "payload_sha256": payload_sha256,
               "qualifications": sorted(item["qualification_sha256"] for item in qualifications)}
    op_key = "memory-kb:" + digest(binding)
    directory = home / "sediment-runs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ("publish-" + op_key.split(":", 1)[1] + ".json")
    pending = directory / "pending-publications"
    pending.mkdir(mode=0o700, exist_ok=True)
    pending_path = pending / (op_key.split(":", 1)[1] + ".json")
    work_path = directory / ("publish-work-" + digest({"target": identity, "work_key": work_binding["work_key"]}) + ".json")
    lock_path = directory / ".publish.lock"
    with lock_path.open("a+", encoding="utf-8") as lock:
        if lock_path.stat().st_size == 0:
            lock.write("0")
            lock.flush()
        lock.seek(0)
        lock_exclusive_nonblocking(lock)
        try:
            if work_path.exists():
                previous = json.loads(work_path.read_text(encoding="utf-8"))
                if previous.get("op_key") != op_key:
                    return {"status": "unknown", "op_key": previous.get("op_key"),
                            "knowledge_write_performed": False, "write_attempted": False,
                            "business_authority": False, "recovery": "readback_existing_work_before_requalification"}
            else:
                # One source work cannot silently become a second publication
                # because a new model response changed the draft or reviewer.
                _write(work_path, {"op_key": op_key})
            _write(pending_path, {"op_key": op_key})
            exists = path.exists()
            if exists:
                record = json.loads(path.read_text(encoding="utf-8"))
                if record.get("binding") != binding or record.get("op_key") != op_key:
                    raise ValueError("publication operation binding mismatch")
            else:
                record = {"schema": "sulde-knowledge-publication-state-v1", "op_key": op_key,
                          "binding": binding, "status": "started", "writer_calls": 0,
                          "payload": canonical, "context": context or {}}
                # If this sync or any subsequent step fails, it is never safe to
                # infer that the writer was not reached from a missing response.
                _write(path, record)
            if not exists:
                record["writer_calls"] = 1
                _write(path, record)
                try:
                    writer(op_key, binding)
                except Exception as error:
                    record["writer_error"] = type(error).__name__
            try:
                observation = observe(op_key, canonical)
                if not isinstance(observation, dict):
                    raise ValueError("invalid publication observation")
                complete = observation.get("status") == "complete"
                record["status"] = "verified" if complete else "unknown"
                record["observation"] = observation
                record.pop("observer_error", None)
            except Exception as error:
                record["status"] = "unknown"
                record["observer_error"] = type(error).__name__
            _write(path, record)
            return {"status": record["status"], "op_key": op_key,
                    "payload_sha256": payload_sha256, "readback_only": exists,
                    "knowledge_write_performed": not exists and record["status"] == "verified",
                    "write_attempted": record["writer_calls"] > 0,
                    "business_authority": False,
                    "recovery": None if record["status"] == "verified" else "readback_same_operation"}
        finally:
            unlock(lock)


def recover(home: Path, op_key: str, *, target: dict, observe) -> dict:
    """Read-only database recovery; never call a writer or prepare a new job."""
    with _publication_lock(home / "sediment-runs"):
        return _recover(home, op_key, target=target, observe=observe)


def _recover(home: Path, op_key: str, *, target: dict, observe) -> dict:
    import re
    if not isinstance(op_key, str) or re.fullmatch(r"memory-kb:[0-9a-f]{64}", op_key) is None:
        raise ValueError("invalid publication operation key")
    path = home / "sediment-runs" / ("publish-" + op_key.split(":", 1)[1] + ".json")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 110_000_000:
        raise ValueError("publication recovery record unavailable")
    record = json.loads(path.read_text(encoding="utf-8"))
    identity = {key: target[key] for key in ("backend", "store_id", "routing_epoch")}
    binding, payload = record["binding"], record["payload"]
    if (record.get("op_key") != op_key or binding.get("target") != identity
            or "memory-kb:" + digest(binding) != op_key
            or digest(payload) != binding["payload_sha256"]):
        raise ValueError("publication recovery identity mismatch")
    observation = observe(op_key, payload)
    complete = isinstance(observation, dict) and observation.get("status") == "complete"
    record.update(status="verified" if complete else "unknown", observation=observation)
    _write(path, record)
    return {"status": record["status"], "op_key": op_key, "readback_only": True,
            "knowledge_write_performed": False, "business_authority": False,
            "context": record["context"], "payload": payload, "binding": binding}


def acknowledge_projection(home: Path, op_key: str) -> None:
    """Remove only a rebuildable delivery pointer, never its audit/operation."""
    import re
    if re.fullmatch(r"memory-kb:[0-9a-f]{64}", op_key) is None:
        raise ValueError("invalid publication operation key")
    path = home / "sediment-runs/pending-publications" / (op_key.split(":", 1)[1] + ".json")
    path.unlink(missing_ok=True)
