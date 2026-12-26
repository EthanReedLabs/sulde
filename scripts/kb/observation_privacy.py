#!/usr/bin/env python3
"""Privacy policy and one-shot redacted export control for event observation.

Authoritative domain logs remain outside this control plane and are never
mutated or deleted by privacy mode transitions. Privacy modes govern only
derived projections, caches, and explicit redacted exports.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Iterator, Mapping, Sequence

try:
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
except ImportError:
    from file_lock import lock_exclusive_nonblocking, unlock  # noqa: E402


POLICY_SCHEMA = "sulde-observation-privacy-policy-v1"
PROPOSAL_SCHEMA = "sulde-observation-export-proposal-v1"
EXPORT_SCHEMA = "sulde-observation-export-v1"
LEDGER_EVENT_SCHEMA = "sulde-observation-export-event-v1"
MODES = {"local", "approved-export", "disabled"}
MAX_POLICY_BYTES = 64 * 1024
MAX_PROPOSAL_BYTES = 64 * 1024 * 1024
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


class ObservationPrivacyError(RuntimeError):
    """A privacy policy or approved-export invariant was not satisfied."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _digest(value: Any) -> str:
    material = value if isinstance(value, bytes) else str(value).encode(
        "utf-8", errors="replace"
    )
    return hashlib.sha256(material).hexdigest()


def _scope_digest(path: Path) -> str:
    try:
        identity = str(path.expanduser().resolve())
    except OSError:
        identity = str(path.expanduser().absolute())
    return _digest(identity)


def policy_path(home: Path) -> Path:
    return home / "privacy" / "observation-policy.json"


def export_root(home: Path) -> Path:
    return home / "privacy" / "observation-exports"


def export_ledger_path(home: Path) -> Path:
    return export_root(home) / "events.jsonl"


def export_proposal_path(home: Path, proposal_digest: str) -> Path:
    if not _DIGEST_RE.fullmatch(proposal_digest):
        raise ObservationPrivacyError("export proposal digest must be 64 lowercase hex chars")
    return export_root(home) / "proposals" / f"{proposal_digest}.json"


def _safe_private_path(home: Path, path: Path) -> bool:
    """Return false for any symlink or lexical escape under the KB home."""
    root = home.expanduser().absolute()
    target = path.expanduser().absolute()
    if not target.is_relative_to(root):
        return False
    current = root
    if current.is_symlink():
        return False
    for part in target.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


@contextmanager
def _privacy_control_lock(home: Path, *, timeout: float = 3.0) -> Iterator[None]:
    lock_path = home / "privacy" / ".observation-control.lock"
    if not _safe_private_path(home, lock_path):
        raise ObservationPrivacyError("observation privacy control lock path is unsafe")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with lock_path.open("a+", encoding="utf-8") as handle:
        while True:
            try:
                lock_exclusive_nonblocking(handle)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ObservationPrivacyError("observation privacy control is busy")
                time.sleep(0.01)
        try:
            yield
        finally:
            unlock(handle)


def _serialized_privacy_control(function):
    @wraps(function)
    def wrapped(home: Path, *args, **kwargs):
        with _privacy_control_lock(home):
            return function(home, *args, **kwargs)

    return wrapped


def _default_policy() -> dict[str, Any]:
    return {
        "schema": POLICY_SCHEMA,
        "mode": "local",
        "source": "default",
        "healthy": True,
        "error": None,
        "updatedAt": None,
    }


def _disabled_policy(error: str) -> dict[str, Any]:
    return {
        "schema": POLICY_SCHEMA,
        "mode": "disabled",
        "source": "invalid",
        "healthy": False,
        "error": error,
        "updatedAt": None,
    }


def load_policy(home: Path) -> dict[str, Any]:
    """Load the local policy; malformed policy fails closed as disabled."""
    path = policy_path(home)
    if not path.exists() and not path.is_symlink():
        return _default_policy()
    if not _safe_private_path(home, path):
        return _disabled_policy("unsafe_policy_path")
    try:
        if not path.is_file() or path.stat().st_size > MAX_POLICY_BYTES:
            return _disabled_policy("invalid_policy_file")
        value = json.loads(path.read_text(encoding="utf-8", errors="strict"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _disabled_policy("unreadable_policy")
    if not isinstance(value, dict) or value.get("schema") != POLICY_SCHEMA:
        return _disabled_policy("unsupported_policy_schema")
    mode = str(value.get("mode") or "")
    if mode not in MODES:
        return _disabled_policy("unsupported_privacy_mode")
    updated_at = value.get("updatedAt")
    if updated_at is not None and not isinstance(updated_at, str):
        return _disabled_policy("invalid_policy_timestamp")
    return {
        "schema": POLICY_SCHEMA,
        "mode": mode,
        "source": "configured",
        "healthy": True,
        "error": None,
        "updatedAt": updated_at,
    }


def privacy_envelope(policy: Mapping[str, Any]) -> dict[str, Any]:
    mode = str(policy.get("mode") or "disabled")
    envelope = {
        "schema": POLICY_SCHEMA,
        "mode": mode,
        "policySource": str(policy.get("source") or "invalid"),
        "policyHealthy": policy.get("healthy") is True,
        "policyError": policy.get("error"),
        "observationEnabled": mode != "disabled" and policy.get("healthy") is True,
        "portableExportEnabled": mode == "approved-export" and policy.get("healthy") is True,
        "portableExportRequiresExplicitProposal": True,
        "authoritativeLogsAffected": False,
    }
    if isinstance(policy.get("cleanup"), dict):
        envelope["cleanup"] = dict(policy["cleanup"])
    return envelope


def _atomic_private_write(path: Path, payload: bytes, *, replace: bool) -> None:
    if os.name == "nt":
        import windows_secure_store as store

        parent = store.ensure_private_directory(path.parent)
        try:
            try:
                parent.publish(path.name, payload, replace=replace)
            except FileExistsError as error:
                raise ObservationPrivacyError(
                    f"refusing to overwrite existing file: {path}"
                ) from error
        finally:
            parent.close()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            try:
                os.link(temporary, path)
            except FileExistsError as error:
                raise ObservationPrivacyError(
                    f"refusing to overwrite existing file: {path}"
                ) from error
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


@_serialized_privacy_control
def set_mode(home: Path, mode: str) -> dict[str, Any]:
    """Persist a privacy mode choice. Enabling export never writes an export file."""
    if mode not in MODES:
        raise ObservationPrivacyError(f"privacy mode must be one of {sorted(MODES)}")
    path = policy_path(home)
    if not _safe_private_path(home, path):
        raise ObservationPrivacyError("privacy policy path is unsafe")
    payload = {
        "schema": POLICY_SCHEMA,
        "mode": mode,
        "updatedAt": _now(),
    }
    _atomic_private_write(path, _canonical(payload) + b"\n", replace=True)
    policy = load_policy(home)
    if mode == "disabled":
        policy["cleanup"] = _purge_derived_observation_data(home)
    return policy


def _normal_query(
    *,
    workspaces: Sequence[Path],
    domains: Sequence[str],
    providers: Sequence[str],
    correlations: Mapping[str, str],
    limit: int | None,
) -> dict[str, Any]:
    return {
        "workspaces": [str(path.expanduser().absolute()) for path in workspaces],
        "domains": sorted(set(domains)),
        "providers": sorted(set(providers)),
        "correlations": dict(sorted(correlations.items())),
        "limit": limit,
    }


def _load_proposal_file(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file() or path.stat().st_size > MAX_PROPOSAL_BYTES:
            raise ObservationPrivacyError("export proposal file is missing or oversized")
        value = json.loads(path.read_text(encoding="utf-8", errors="strict"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ObservationPrivacyError(
            f"cannot read export proposal: {type(error).__name__}"
        ) from error
    if not isinstance(value, dict) or value.get("schema") != PROPOSAL_SCHEMA:
        raise ObservationPrivacyError("unsupported export proposal schema")
    digest = str(value.get("proposalDigest") or "")
    material = dict(value)
    material.pop("proposalDigest", None)
    if not _DIGEST_RE.fullmatch(digest) or _digest(_canonical(material)) != digest:
        raise ObservationPrivacyError("export proposal digest does not match its content")
    return value


def load_export_proposal(home: Path, proposal_digest: str) -> dict[str, Any]:
    path = export_proposal_path(home, proposal_digest)
    if not _safe_private_path(home, path):
        raise ObservationPrivacyError("export proposal path is unsafe")
    value = _load_proposal_file(path)
    if value["proposalDigest"] != proposal_digest:
        raise ObservationPrivacyError("export proposal filename/content mismatch")
    return value


@_serialized_privacy_control
def prepare_export(
    home: Path,
    contract_path: Path | None = None,
    *,
    output: Path,
    snapshot: Mapping[str, Any],
    workspaces: Sequence[Path] = (),
    domains: Sequence[str] = (),
    providers: Sequence[str] = (),
    correlations: Mapping[str, str] | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Freeze a readable, cut-bound proposal without creating export data."""
    policy = load_policy(home)
    if policy["healthy"] is not True or policy["mode"] != "approved-export":
        raise ObservationPrivacyError("portable export requires approved-export privacy mode")
    if snapshot.get("privacy", {}).get("mode") != "approved-export":
        raise ObservationPrivacyError("snapshot was not collected under approved-export mode")
    source_revision = str(snapshot.get("sourceRevision") or "")
    as_of_seq = snapshot.get("asOfSeq")
    events = snapshot.get("events")
    summary = snapshot.get("summary")
    if (
        not _DIGEST_RE.fullmatch(source_revision)
        or isinstance(as_of_seq, bool)
        or not isinstance(as_of_seq, int)
        or not isinstance(events, list)
        or not isinstance(summary, dict)
    ):
        raise ObservationPrivacyError("snapshot is incomplete and cannot be exported")
    if not events:
        raise ObservationPrivacyError(
            "no matching observation events; no export proposal was created"
        )
    requested_destination = output.expanduser().absolute()
    if requested_destination.exists() or requested_destination.is_symlink():
        raise ObservationPrivacyError("export destination already exists")
    if not requested_destination.parent.is_dir():
        raise ObservationPrivacyError("export destination parent does not exist")
    try:
        destination = (
            requested_destination.parent.resolve(strict=True)
            / requested_destination.name
        )
    except OSError as error:
        raise ObservationPrivacyError("export destination parent is unreadable") from error
    scope_ref = contract_path or (home / "advisory" / "export-scope")
    material: dict[str, Any] = {
        "schema": PROPOSAL_SCHEMA,
        "createdAt": _now(),
        "scopeSha256": _scope_digest(scope_ref),
        "stateVersion": snapshot.get("stateVersion"),
        "asOfSeq": as_of_seq,
        "sourceRevision": source_revision,
        "matchedEvents": int(summary.get("events_total") or 0),
        "returnedEvents": len(events),
        "query": _normal_query(
            workspaces=workspaces,
            domains=domains,
            providers=providers,
            correlations=correlations or {},
            limit=limit,
        ),
        "destination": str(destination),
        "destinationSha256": _digest(str(destination)),
        "redactedProjectionOnly": True,
        "networkTransmissionAuthorized": False,
        "authorizationMode": "agent-confirmation",
        "humanApprovalObserved": False,
        "frozenSnapshot": {
            "stateVersion": snapshot.get("stateVersion"),
            "asOfSeq": as_of_seq,
            "sourceRevision": source_revision,
            "generatedAt": snapshot.get("generated_at"),
            "summary": summary,
            "events": events,
        },
    }
    proposal_digest = _digest(_canonical(material))
    proposal = {**material, "proposalDigest": proposal_digest}
    path = export_proposal_path(home, proposal_digest)
    if not _safe_private_path(home, path):
        raise ObservationPrivacyError("export proposal path is unsafe")
    encoded_proposal = _canonical(proposal) + b"\n"
    if len(encoded_proposal) > MAX_PROPOSAL_BYTES:
        raise ObservationPrivacyError("export proposal exceeds the local 64 MiB limit")
    _atomic_private_write(path, encoded_proposal, replace=False)
    return {
        "schema": "sulde-observation-export-decision-card-v1",
        "proposalDigest": proposal_digest,
        "requestId": "",
        "privacyMode": "approved-export",
        "scope": {
            "workspaceCount": len(workspaces),
            "domains": list(material["query"]["domains"]),
            "providers": list(material["query"]["providers"]),
            "correlationKeys": sorted(material["query"]["correlations"]),
            "limit": limit,
        },
        "dataCut": {
            "stateVersion": material["stateVersion"],
            "asOfSeq": as_of_seq,
            "sourceRevision": source_revision,
            "matchedEvents": material["matchedEvents"],
            "returnedEvents": material["returnedEvents"],
        },
        "destination": str(destination),
        "contains": "统一事件观察器已经脱敏的派生事件与汇总",
        "excludes": "权威原始日志、原始提示词、原始工具结果、隐藏思维与任何网络发送授权",
        "oneShot": True,
        "decisionSurface": {
            "type": "agent-options-card",
            "choices": ["继续本次操作", "取消本次操作"],
            "humanApprovalObserved": False,
            "reuseExistingScope": True,
            "preferred": "native-host-confirmation",
            "fallback": "conversation",
        },
    }


def _remove_proposal_payload(home: Path, proposal_digest: str) -> str:
    try:
        path = export_proposal_path(home, proposal_digest)
        if not _safe_private_path(home, path):
            return "unsafe_path_retained"
        path.unlink()
        return "deleted"
    except FileNotFoundError:
        return "already_absent"
    except OSError:
        return "delete_failed"


def _purge_derived_observation_data(home: Path) -> dict[str, Any]:
    """Delete only rebuildable cache/proposal payloads when observation is disabled."""
    removed = 0
    failed = 0
    caches = [home / "projections" / "event-observer-v1.json"]
    directories = [home / "projections" / "event-summary-v1"]
    queries = home / "projections" / "event-query-v1"
    try:
        if queries.exists() or queries.is_symlink():
            if not _safe_private_path(home, queries) or not queries.is_dir():
                failed += 1
            else:
                directories.extend(queries / str(slot) for slot in range(8))
    except OSError:
        failed += 1
    for directory in directories:
        try:
            if directory.exists() or directory.is_symlink():
                if not _safe_private_path(home, directory) or not directory.is_dir():
                    failed += 1
                else:
                    caches.extend(
                        path
                        for path in directory.iterdir()
                        if re.fullmatch(r"[0-9a-f]{64}\.json", path.name)
                    )
        except OSError:
            failed += 1
    for cache in caches:
        try:
            if cache.exists() or cache.is_symlink():
                if _safe_private_path(home, cache) and cache.is_file():
                    cache.unlink()
                    removed += 1
                else:
                    failed += 1
        except OSError:
            failed += 1
    proposals = export_root(home) / "proposals"
    if proposals.exists() or proposals.is_symlink():
        if not proposals.is_dir() or not _safe_private_path(home, proposals):
            failed += 1
        else:
            for path in sorted(proposals.glob("*.json")):
                if not _safe_private_path(home, path) or not path.is_file():
                    failed += 1
                    continue
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    failed += 1
    return {
        "status": "completed" if failed == 0 else "incomplete",
        "derivedFilesRemoved": removed,
        "derivedFilesFailed": failed,
        "authoritativeLogsRemoved": 0,
        "externalExportsRemoved": 0,
    }


@contextmanager
def _ledger_lock(home: Path, *, timeout: float = 3.0) -> Iterator[None]:
    path = export_ledger_path(home)
    lock_path = path.with_name(f".{path.name}.lock")
    if not _safe_private_path(home, lock_path):
        raise ObservationPrivacyError("export ledger lock path is unsafe")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with lock_path.open("a+", encoding="utf-8") as handle:
        while True:
            try:
                lock_exclusive_nonblocking(handle)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ObservationPrivacyError("export ledger lock is busy")
                time.sleep(0.01)
        try:
            yield
        finally:
            unlock(handle)


def _read_ledger(home: Path) -> list[dict[str, Any]]:
    path = export_ledger_path(home)
    if not path.is_file():
        return []
    if not _safe_private_path(home, path):
        raise ObservationPrivacyError("export ledger path is unsafe")
    try:
        payload = path.read_bytes()
        if payload and not payload.endswith(b"\n"):
            raise ObservationPrivacyError("export ledger has an incomplete tail")
        rows = [json.loads(line) for line in payload.decode("utf-8").splitlines()]
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ObservationPrivacyError(
            f"cannot replay export ledger: {type(error).__name__}"
        ) from error
    for sequence, row in enumerate(rows, 1):
        if (
            not isinstance(row, dict)
            or row.get("schema") != LEDGER_EVENT_SCHEMA
            or row.get("sequence") != sequence
            or row.get("state") not in {"reserved", "completed", "failed"}
            or not _DIGEST_RE.fullmatch(str(row.get("proposalDigest") or ""))
        ):
            raise ObservationPrivacyError("export ledger contains an invalid row")
    return rows


def _append_ledger_locked(
    home: Path,
    rows: list[dict[str, Any]],
    spec: Mapping[str, Any],
) -> dict[str, Any]:
    path = export_ledger_path(home)
    row = {
        "schema": LEDGER_EVENT_SCHEMA,
        "sequence": len(rows) + 1,
        "at": _now(),
        **dict(spec),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        if os.name != "nt":
            os.fchmod(handle.fileno(), 0o600)
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    rows.append(row)
    return row


def _export_payload(proposal: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = proposal.get("frozenSnapshot")
    if not isinstance(snapshot, dict):
        raise ObservationPrivacyError("export proposal has no frozen snapshot")
    events = snapshot.get("events")
    summary = snapshot.get("summary")
    if not isinstance(events, list) or not isinstance(summary, dict):
        raise ObservationPrivacyError("export snapshot has no event data")
    public_query = dict(proposal["query"])
    public_query["workspaces"] = [
        "sha256:" + _digest(value)[:24] for value in public_query["workspaces"]
    ]
    public_query["correlations"] = {
        key: "sha256:" + _digest(value)[:24]
        for key, value in public_query["correlations"].items()
    }
    return {
        "schema": EXPORT_SCHEMA,
        "exportedAt": _now(),
        "proposalDigest": proposal["proposalDigest"],
        "stateVersion": snapshot["stateVersion"],
        "asOfSeq": snapshot["asOfSeq"],
        "sourceRevision": snapshot["sourceRevision"],
        "query": public_query,
        "summary": summary,
        "events": events,
        "privacy": {
            "mode": "approved-export",
            "redactedProjectionOnly": True,
            "oneShotProposalConsumed": True,
            "confirmationProtocol": "agent-options-card",
            "humanApprovalObserved": False,
            "networkTransmissionAuthorized": False,
            "authoritativeLogsAffected": False,
        },
    }


@_serialized_privacy_control
def export_approved(
    home: Path,
    contract_path: Path | None,
    proposal_digest: str,
) -> dict[str, Any]:
    """Consume one frozen proposal and atomically publish one redacted file."""
    del contract_path
    policy = load_policy(home)
    if policy["healthy"] is not True or policy["mode"] != "approved-export":
        raise ObservationPrivacyError("privacy mode no longer permits portable export")
    try:
        proposal = load_export_proposal(home, proposal_digest)
    except ObservationPrivacyError as error:
        with _ledger_lock(home):
            rows = _read_ledger(home)
        if any(row["proposalDigest"] == proposal_digest for row in rows):
            raise ObservationPrivacyError(
                "one-shot export proposal was already consumed"
            ) from error
        raise
    snapshot = proposal.get("frozenSnapshot")
    if not isinstance(snapshot, dict):
        raise ObservationPrivacyError("export proposal has no frozen snapshot")
    if (
        snapshot.get("stateVersion") != proposal["stateVersion"]
        or snapshot.get("asOfSeq") != proposal["asOfSeq"]
        or snapshot.get("sourceRevision") != proposal["sourceRevision"]
    ):
        raise ObservationPrivacyError("frozen export snapshot does not match its proposal")
    events = snapshot.get("events")
    summary = snapshot.get("summary")
    if (
        not isinstance(events, list)
        or not isinstance(summary, dict)
        or len(events) != proposal["returnedEvents"]
        or int(summary.get("events_total") or 0) != proposal["matchedEvents"]
    ):
        raise ObservationPrivacyError("export rows no longer match the approved data cut")
    destination = Path(str(proposal["destination"])).expanduser().absolute()
    if _digest(str(destination)) != proposal["destinationSha256"]:
        raise ObservationPrivacyError("export destination binding is invalid")
    try:
        if destination.parent.resolve(strict=True) != destination.parent:
            raise ObservationPrivacyError("export destination parent changed after proposal")
    except OSError as error:
        raise ObservationPrivacyError(
            "export destination parent is no longer available"
        ) from error
    payload = _canonical(_export_payload(proposal)) + b"\n"

    with _ledger_lock(home):
        rows = _read_ledger(home)
        if any(row["proposalDigest"] == proposal_digest for row in rows):
            raise ObservationPrivacyError("one-shot export proposal was already consumed")
        _append_ledger_locked(
            home,
            rows,
            {
                "proposalDigest": proposal_digest,
                "state": "reserved",
                "destinationSha256": proposal["destinationSha256"],
                "payloadSha256": _digest(payload),
                "confirmationProtocol": "agent-options-card",
            },
        )
    try:
        _atomic_private_write(destination, payload, replace=False)
    except (OSError, ObservationPrivacyError) as error:
        with _ledger_lock(home):
            rows = _read_ledger(home)
            _append_ledger_locked(
                home,
                rows,
                {
                    "proposalDigest": proposal_digest,
                    "state": "failed",
                    "destinationSha256": proposal["destinationSha256"],
                    "error": type(error).__name__,
                },
            )
        _remove_proposal_payload(home, proposal_digest)
        raise ObservationPrivacyError(
            f"export write failed after proposal was consumed: {type(error).__name__}"
        ) from error
    with _ledger_lock(home):
        rows = _read_ledger(home)
        _append_ledger_locked(
            home,
            rows,
            {
                "proposalDigest": proposal_digest,
                "state": "completed",
                "destinationSha256": proposal["destinationSha256"],
                "payloadSha256": _digest(payload),
            },
        )
    proposal_cleanup = _remove_proposal_payload(home, proposal_digest)
    return {
        "schema": "sulde-observation-export-result-v1",
        "status": "completed",
        "proposalDigest": proposal_digest,
        "destination": str(destination),
        "bytes": len(payload),
        "payloadSha256": _digest(payload),
        "events": len(events),
        "networkTransmissionAuthorized": False,
        "proposalCleanup": proposal_cleanup,
    }


def prepare_advisory_export(
    home: Path,
    contract_path: Path | None = None,
    **kwargs,
) -> dict[str, Any]:
    """Prepare a redacted export proposal for explicit confirmation."""
    return prepare_export(home, contract_path, **kwargs)


def export_advisory(
    home: Path,
    contract_path: Path | None,
    proposal_digest: str,
) -> dict[str, Any]:
    """Execute a frozen one-shot redacted export proposal."""
    return export_approved(home, contract_path, proposal_digest)
