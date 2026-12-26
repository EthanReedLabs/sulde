#!/usr/bin/env python3
"""Record redacted Agent retrospectives without writing the factual KB."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Iterable

try:
    from sulde.loader import load_module as _load_module
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock


SCHEMA = "sulde-agent-experience-v1"
RESULT_SCHEMA = "sulde-agent-experience-v2"
RECALL_SCHEMA = "sulde-agent-experience-recall-v1"
CANDIDATE_SCHEMA = "sulde-experience-sedimentation-candidates-v1"
OUTCOMES = frozenset({"verified", "inconclusive", "unresolved"})
_REQUIRED = {
    "schema", "experience_id", "task_id_sha256", "run_id_sha256",
    "project_id_sha256", "session_id_sha256", "task_instance_id_sha256",
    "problem_type", "symptom", "handling", "outcome", "result",
    "evidence", "source_summary", "occurred_at",
}
_ABSOLUTE_PATH = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:(?:/[A-Za-z0-9_.@+~ -]+)+|[A-Za-z]:[\\/][^\s]+)"
)
_SECRET = re.compile(
    r"(?i)\b(?:api[_-]?key|access[_-]?token|authorization|password|secret)\b\s*[:=]\s*[^\s,;]+"
)
_TOKEN = re.compile(r"[A-Za-z0-9_\-]{2,}")
_PROCESS_LOCK = threading.Lock()


class ExperienceError(ValueError):
    """An experience record violates the redacted contract."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical(value: Any) -> str:
    try:
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError, OverflowError) as error:
        raise ExperienceError(f"experience is not lossless JSON: {error}") from error


def _digest(value: Any) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8", errors="replace")).hexdigest()


def sanitize_summary(value: Any, *, maximum: int = 1_000) -> str:
    """Keep a bounded summary while removing paths and credential-shaped text."""
    rendered = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))
    rendered = _ABSOLUTE_PATH.sub("<redacted-path>", rendered)
    rendered = _SECRET.sub("<redacted-secret>", rendered)
    rendered = re.sub(r"\s+", " ", rendered).strip()
    return rendered[:maximum]


def _timestamp(value: Any) -> str:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError) as error:
        raise ExperienceError("occurred_at is not ISO-8601") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ExperienceError("occurred_at must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def evidence_item(kind: str, summary: str, material: Any) -> dict[str, str]:
    label = sanitize_summary(kind, maximum=64).lower().replace(" ", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", label):
        raise ExperienceError("evidence kind is invalid")
    return {
        "kind": label,
        "summary": sanitize_summary(summary, maximum=300),
        "sha256": hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest(),
    }


def build_record(
    *,
    task_id: str,
    run_id: str,
    project_id: str,
    session_id: str,
    task_instance_id: str,
    problem_type: str,
    symptom: str,
    handling: str,
    outcome: str,
    result: str,
    evidence: Iterable[dict[str, Any]] = (),
    source_summary: str,
    occurred_at: str | None = None,
    recommended_tests: Iterable[str] = (),
    affected_components: Iterable[str] = (),
    policy_dispute: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if outcome not in OUTCOMES:
        raise ExperienceError(f"invalid experience outcome: {outcome}")
    timestamp = _timestamp(occurred_at or _now().isoformat())
    safe_evidence: list[dict[str, str]] = []
    for item in evidence:
        if not isinstance(item, dict):
            raise ExperienceError("evidence entries must be objects")
        digest = str(item.get("sha256") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ExperienceError("evidence sha256 is invalid")
        safe_evidence.append(
            {
                "kind": sanitize_summary(item.get("kind"), maximum=64),
                "summary": sanitize_summary(item.get("summary"), maximum=300),
                "sha256": digest,
            }
        )
    material = {
        "task": _digest(task_id),
        "run": _digest(run_id),
        "project": _digest(project_id),
        "session": _digest(session_id),
        "instance": _digest(task_instance_id),
        "problem_type": sanitize_summary(problem_type, maximum=80),
        "occurred_at": timestamp,
    }
    record = {
        "schema": SCHEMA,
        "experience_id": hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest(),
        "task_id_sha256": _digest(task_id),
        "run_id_sha256": _digest(run_id),
        "project_id_sha256": _digest(project_id),
        "session_id_sha256": _digest(session_id),
        "task_instance_id_sha256": _digest(task_instance_id),
        "problem_type": sanitize_summary(problem_type or "none", maximum=80),
        "symptom": sanitize_summary(symptom or "no issue observed"),
        "handling": sanitize_summary(handling or "no corrective action required"),
        "outcome": outcome,
        "result": sanitize_summary(result),
        "evidence": safe_evidence,
        "source_summary": sanitize_summary(source_summary, maximum=300),
        "occurred_at": timestamp,
        "recommended_tests": sorted(
            {
                sanitize_summary(value, maximum=160)
                for value in recommended_tests
                if sanitize_summary(value, maximum=160)
            }
        ),
        "affected_components": sorted(
            {
                sanitize_summary(value, maximum=160)
                for value in affected_components
                if sanitize_summary(value, maximum=160)
            }
        ),
        "knowledge_boundary": "candidate_only_single_writer_required",
    }
    if policy_dispute is not None:
        record["policy_dispute"] = policy_dispute
    validate_record(record)
    return record


def _validate_policy_dispute(value: dict[str, Any]) -> None:
    metadata = value.get("policy_dispute")
    if (
        value.get("problem_type") != "guardian_policy_dispute"
        or not isinstance(metadata, dict)
        or not str(metadata.get("schema") or "").strip()
        or value.get("knowledge_boundary") != "candidate_only_single_writer_required"
    ):
        raise ValueError("invalid audit-only policy dispute")


def validate_record(value: Any) -> None:
    optional = {"recommended_tests", "affected_components", "knowledge_boundary", "policy_dispute"}
    if isinstance(value, dict) and value.get("schema") == RESULT_SCHEMA:
        optional.add("result_link")
    if not isinstance(value, dict) or set(value) - optional != _REQUIRED:
        raise ExperienceError("experience fields do not match the versioned contract")
    if value.get("schema") not in {SCHEMA, RESULT_SCHEMA} or value.get("outcome") not in OUTCOMES:
        raise ExperienceError("experience schema or outcome is invalid")
    if value["schema"] == RESULT_SCHEMA and "result_link" not in value:
        raise ExperienceError("v2 experience needs its result link")
    if "policy_dispute" in value or value.get("problem_type") == "guardian_policy_dispute":
        try:
            _validate_policy_dispute(value)
        except (TypeError, KeyError, ValueError) as error:
            raise ExperienceError("invalid audit-only policy dispute") from error
    for key in (
        "experience_id", "task_id_sha256", "run_id_sha256", "project_id_sha256",
        "session_id_sha256", "task_instance_id_sha256",
    ):
        if not re.fullmatch(r"[0-9a-f]{64}", str(value.get(key) or "")):
            raise ExperienceError(f"{key} must be sha256")
    _timestamp(value.get("occurred_at"))
    for key in ("problem_type", "symptom", "handling", "result", "source_summary"):
        text = str(value.get(key) or "")
        if not text or _ABSOLUTE_PATH.search(text) or _SECRET.search(text):
            raise ExperienceError(f"{key} is empty or contains sensitive text")
    for key in ("recommended_tests", "affected_components"):
        values = value.get(key, [])
        if (not isinstance(values, list) or len(values) > 64
                or any(not isinstance(item, str) or not item or len(item) > 160
                       or sanitize_summary(item, maximum=160) != item for item in values)):
            raise ExperienceError(f"{key} must contain bounded redacted labels")
    if value.get("knowledge_boundary", "candidate_only_single_writer_required") != "candidate_only_single_writer_required":
        raise ExperienceError("experience cannot grant knowledge write authority")
    evidence = value.get("evidence")
    if not isinstance(evidence, list):
        raise ExperienceError("evidence must be a list")
    for item in evidence:
        if (
            not isinstance(item, dict)
            or set(item) != {"kind", "summary", "sha256"}
            or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", str(item.get("kind") or ""))
            or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("sha256") or ""))
            or _ABSOLUTE_PATH.search(str(item.get("summary") or ""))
            or _SECRET.search(str(item.get("summary") or ""))
        ):
            raise ExperienceError("evidence item is invalid")
    if "result_link" in value:
        _validate_result_link(value["result_link"])
        binding = value["result_link"]["binding"]
        if value["task_id_sha256"] != _digest(binding["task_id"]):
            raise ExperienceError("experience result task identity mismatch")
        if value["session_id_sha256"] != _digest(binding["caller_instance"]):
            raise ExperienceError("experience result session identity mismatch")


def _validate_result_link(link):
    from engineering_contract import _sha, relative_path
    from requirement_evidence import identity
    if (type(link) is not dict or set(link) != {"schema", "binding", "source_sha256", "actions", "recalled", "adoption", "supersedes", "semantic_verification"}
            or link["schema"] != "sulde-experience-result-link-v1"
            or link["semantic_verification"] != "not_inferred"
            or link["adoption"] not in {"reported_adopted", "reported_not_adopted", "unobserved"}
            or type(link["actions"]) is not list or len(link["actions"]) > 5
            or type(link["recalled"]) is not list or len(link["recalled"]) > 20):
        raise ExperienceError("invalid experience result link")
    identity(link["binding"])
    _sha(link["source_sha256"])
    for ref in link["actions"]:
        if type(ref) is not dict or set(ref) != {"path", "sha256"}:
            raise ExperienceError("invalid action reference")
        relative_path(ref["path"])
        _sha(ref["sha256"])
    for ref in link["recalled"]:
        _sha(ref)
    if link["supersedes"] is not None:
        _sha(link["supersedes"])


def build_result_record(*, root, requirement_view, actions=(), recalled=(), adoption="unobserved", supersedes=None, **context):
    """Associate recall/adoption/action with current cases; never rewrite history."""
    from engineering_contract import EvaluationBudget, digest
    from requirement_evidence import read_bytes, source_sha256, workspace_key
    if "outcome" in context:
        raise ExperienceError("result outcome is derived, not caller verified")
    if requirement_view.get("schema") != "sulde-requirement-evidence-v1":
        raise ExperienceError("current requirements required")
    binding = requirement_view["binding"]
    if (workspace_key(Path(root)) != binding["workspace_key"]
            or context.get("task_id") != binding["task_id"]):
        raise ExperienceError("experience result belongs to another task")
    if context.get("session_id") != binding["caller_instance"]:
        raise ExperienceError("experience result belongs to another caller instance")
    link = {"schema": "sulde-experience-result-link-v1", "binding": binding,
            "source_sha256": digest(requirement_view), "actions": list(actions),
            "recalled": list(recalled), "adoption": adoption, "supersedes": supersedes,
            "semantic_verification": "not_inferred"}
    _validate_result_link(link)
    budget = EvaluationBudget(time.monotonic() + .5)
    for ref in actions:
        if source_sha256(Path(root), ref["path"], read_bytes(Path(root), ref["path"], budget)) != ref["sha256"]:
            raise ExperienceError("action evidence changed")
    for clause in requirement_view["requirements"]:
        if any(ref["target"]["session_key"] != _digest(context.get("session_id")) for ref in clause.get("issue_refs", [])):
            raise ExperienceError("experience result belongs to another session")
    outcome = _result_outcome(requirement_view, link)
    row = build_record(**context, outcome=outcome)
    row["schema"] = RESULT_SCHEMA
    row["result_link"] = link
    validate_record(row)
    if not _result_current(row, root):
        raise ExperienceError("persisted current requirement evidence required")
    return row


def _result_outcome(view, link):
    clauses = [c for c in view["requirements"] if c["required"]]
    failed = any(c["assessment"] in {"contradicted", "conflicting"} for c in clauses)
    supported = bool(clauses) and all(c["assessment"] == "supported" and any(
        o.get("validity") == "current" and o.get("outcome") == "passed" and o.get("assertions")
        for o in c.get("observations", [])) for c in clauses)
    return "unresolved" if failed else "verified" if supported and link["actions"] and link["adoption"] == "reported_adopted" else "inconclusive"


def _result_current(row, root):
    """Linked results need current source readback; absent root stays unknown."""
    if "result_link" not in row:
        return True  # Legacy attribution is unchanged, not upgraded by this API.
    if root is None:
        return False
    from engineering_contract import EvaluationBudget, digest
    from requirement_evidence import FrozenReadSet, project, receipts, read_bytes, source_sha256
    link = row["result_link"]
    try:
        if row["session_id_sha256"] != _digest(link["binding"]["caller_instance"]):
            return False
        budget = EvaluationBudget(time.monotonic() + .5)
        with FrozenReadSet(budget) as snapshot:
            history = receipts(Path(root), link["binding"], budget)
            definition = next((r["payload"] for r in reversed(history) if r["operation"] == "requirements"), None)
            if definition is None:
                return False
            view = project(Path(root), definition, budget, history=history)
            if (digest(view) != link["source_sha256"] or _result_outcome(view, link) != row["outcome"]
                    or not any(_digest(o.get("run_id")) == row["run_id_sha256"] for c in view["requirements"]
                               for o in c.get("observations", []) if o.get("validity") == "current"
                               and o.get("evidence_sha256") not in c.get("superseded", []))):
                return False
            actions_current = all(source_sha256(Path(root), ref["path"], read_bytes(Path(root), ref["path"], budget)) == ref["sha256"] for ref in link["actions"])
            return actions_current and not snapshot.finish()["changed_domains"]
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _superseded(records, root, reference):
    """A later current correction affects its own task/version/session only."""
    by_id = {r["experience_id"]: r for r in records}
    result = set()
    for row in records:
        link = row.get("result_link", {})
        old = by_id.get(link.get("supersedes"))
        if (old is not None and old["experience_id"] != row["experience_id"]
                and old.get("result_link", {}).get("binding") == link.get("binding")
                and all(old[k] == row[k] for k in ("task_id_sha256", "project_id_sha256", "session_id_sha256"))
                and _timestamp(old["occurred_at"]) < _timestamp(row["occurred_at"]) <= _timestamp(reference)
                and _result_current(row, root)):
            result.add(old["experience_id"])
    return result


def store_path(home: Path) -> Path:
    return home / "experience" / "agent.jsonl"


def load_records(home: Path) -> list[dict[str, Any]]:
    path = store_path(home)
    if path.is_symlink() or path.parent.is_symlink():
        raise ExperienceError("experience store must not be a symlink")
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise ExperienceError(f"cannot read experience store: {type(error).__name__}") from error
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            validate_record(row)
        except (json.JSONDecodeError, ExperienceError) as error:
            raise ExperienceError(f"invalid experience store: {error}") from error
        records.append(row)
    return records


def _atomic_records(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(_canonical(row) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def record(home: Path, value: dict[str, Any]) -> dict[str, Any]:
    """Append idempotently under a process/file lock and verify by read-back."""
    return record_many(home, [value])[0]


@lru_cache(maxsize=1)
def _windows_directory():
    # Keep this leaf CLI independently loadable, without an installed launcher
    # or a caller-provided sibling import path.
    return _load_module(Path(__file__).with_name("windows_secure_store.py"), name="windows_secure_store").Directory


def _flush_directory(path: Path) -> None:
    if os.name == "nt":
        # Experience is advisory data, not an authority journal. Retain native
        # ancestor/identity checks for the flush without imposing or repairing
        # a new private-DACL contract on an existing experience directory.
        directory = _windows_directory()(path, private=False)
        try:
            directory.flush()
        finally:
            directory.close()
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def record_many(home: Path, values: list[dict[str, Any]], *, maximum_bytes: int | None = None) -> list[dict[str, Any]]:
    """Maintenance batch: one canonical-store read/rewrite, never a hot-path scan."""
    if not isinstance(values, list) or not 1 <= len(values) <= 250:
        raise ExperienceError("experience batches require 1..250 records")
    for value in values:
        validate_record(value)
    path = store_path(home)
    if path.is_symlink() or path.parent.is_symlink():
        raise ExperienceError("experience store must not be a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    if lock_path.is_symlink():
        raise ExperienceError("experience lock must not be a symlink")
    with _PROCESS_LOCK:
        handle = lock_path.open("a+", encoding="utf-8")
        try:
            for _attempt in range(100):
                try:
                    lock_exclusive_nonblocking(handle)
                    break
                except BlockingIOError:
                    time.sleep(0.01)
            else:
                raise ExperienceError("experience store lock is busy")
            if maximum_bytes is not None and path.exists() and path.stat().st_size > maximum_bytes:
                raise ExperienceError("experience history exceeds bounded maintenance capacity")
            rows = load_records(home)
            indexed = {row["experience_id"]: row for row in rows}
            additions = []
            for value in values:
                existing = indexed.get(value["experience_id"])
                if existing is not None and existing != value:
                    raise ExperienceError("experience idempotency collision")
                if existing is None:
                    additions.append(value)
                    indexed[value["experience_id"]] = value
            if additions:
                if maximum_bytes is not None and sum(len(_canonical(row).encode("utf-8")) + 1 for row in [*rows, *additions]) > maximum_bytes:
                    raise ExperienceError("experience merge would exceed maintenance capacity")
                _atomic_records(path, [*rows, *additions])
                persisted = {row["experience_id"]: row for row in load_records(home)}
                if any(persisted.get(value["experience_id"]) != value for value in values):
                    raise ExperienceError("experience read-back verification failed")
            # Maintenance may acknowledge transport only after the canonical
            # directory entry is durable, including an idempotent retry after
            # a previous writer's fsync failure.
            _flush_directory(path.parent)
            return values
        finally:
            try:
                unlock(handle)
            except OSError:
                pass
            handle.close()


def _tokens(value: str) -> set[str]:
    return {token.casefold() for token in _TOKEN.findall(value)}


def recall(
    home: Path,
    *,
    problem_type: str,
    symptom: str,
    affected_components: Iterable[str] = (),
    now: str | None = None,
    ttl_seconds: int | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Verified experience may select strategy; weaker states remain advisory.

    ``ttl_seconds`` bounds how long a verified row stays authoritative (B5):
    expired verified rows are excluded from strategy and reported separately,
    so stale experience cannot silently drive later tasks.  ``now`` is an
    ISO-8601 override for tests; omission uses the wall clock.
    """
    wanted = _tokens(" ".join([problem_type, symptom, *affected_components]))
    matches: list[tuple[int, dict[str, Any]]] = []
    expired_verified = 0
    future_verified = 0
    stale_results = 0
    if ttl_seconds is not None and (type(ttl_seconds) is not int or ttl_seconds < 0):
        raise ExperienceError("recall TTL must be a nonnegative integer")
    reference = datetime.fromisoformat(_timestamp(now if now is not None else _now().isoformat()).replace("Z", "+00:00"))
    try:
        from datetime import timedelta
        cutoff = reference - timedelta(seconds=ttl_seconds) if ttl_seconds is not None else None
    except OverflowError as error:
        raise ExperienceError("recall TTL exceeds timestamp range") from error
    records = load_records(home)
    # Corrections remain separate rows, and cannot suppress another task/session.
    superseded = _superseded(records, root, reference.isoformat())
    for row in records:
        if row["experience_id"] in superseded:
            continue
        haystack = _tokens(
            " ".join(
                [
                    str(row.get("problem_type") or ""),
                    str(row.get("symptom") or ""),
                    *[str(value) for value in row.get("affected_components", [])],
                ]
            )
        )
        score = len(wanted & haystack)
        if score:
            matches.append((score, row))
    matches.sort(key=lambda item: (-item[0], str(item[1].get("occurred_at") or "")))
    fresh_matches: list[tuple[int, dict[str, Any]]] = []
    for score, row in matches:
        if not _result_current(row, root):
            stale_results += 1
            continue
        if row["outcome"] != "verified":
            fresh_matches.append((score, row))
            continue
        occurred = datetime.fromisoformat(_timestamp(row["occurred_at"]).replace("Z", "+00:00"))
        if occurred > reference:
            future_verified += 1
            continue
        if cutoff is not None and occurred < cutoff:
            expired_verified += 1
            continue
        fresh_matches.append((score, row))
    matches = fresh_matches
    verified = [row for _score, row in matches if row["outcome"] == "verified"]
    inconclusive = [row for _score, row in matches if row["outcome"] == "inconclusive"]
    unresolved = [row for _score, row in matches if row["outcome"] == "unresolved"]
    return {
        "schema": RECALL_SCHEMA,
        "strategy": {
            "source": "verified_experience" if verified else "default",
            "recommended_tests": sorted(
                {test for row in verified for test in row.get("recommended_tests", [])}
            ),
            "experience_ids": [row["experience_id"] for row in verified],
        },
        "diagnostic_hints": [
            {
                "experience_id": row["experience_id"],
                "problem_type": row["problem_type"],
                "symptom": row["symptom"],
            }
            for row in inconclusive
        ],
        "unresolved_retained": len(unresolved),
        "expired_verified_excluded": expired_verified,
        "future_verified_excluded": future_verified,
        "stale_result_links_excluded": stale_results,
        "matched": len(matches),
    }


def sedimentation_candidates(home: Path, *, root: Path | None = None) -> dict[str, Any]:
    """Return candidates only; this module has no knowledge writer."""
    records = load_records(home)
    superseded = _superseded(records, root, _now().isoformat())
    rows = [
        {
            "experience_id": row["experience_id"],
            "problem_type": row["problem_type"],
            "symptom": row["symptom"],
            "handling": row["handling"],
            "result": row["result"],
            "evidence_sha256": hashlib.sha256(_canonical(row["evidence"]).encode("utf-8")).hexdigest(),
            "source_summary": row["source_summary"],
        }
        for row in records
        if row["outcome"] == "verified" and row["experience_id"] not in superseded and _result_current(row, root)
    ]
    return {
        "schema": CANDIDATE_SCHEMA,
        "knowledge_write_performed": False,
        "single_writer_required": True,
        "candidates": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("list", "candidates", "record-result"))
    parser.add_argument("--home", type=Path, default=Path.home() / ".sulde/data/kb")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--input-file", type=Path)
    args = parser.parse_args()
    if args.action == "record-result":
        try:
            from engineering_contract import EvaluationBudget
            from requirement_evidence import receipts, project
            if args.root is None or args.input_file is None:
                parser.error("record-result needs --root and --input-file")
            with args.input_file.open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                raise ExperienceError("result input exceeds byte bound")
            supplied = json.loads(raw)
            if (type(supplied) is not dict or set(supplied) - {"binding", "actions", "recalled", "adoption", "supersedes", "context"}
                    or type(supplied.get("context")) is not dict or not supplied["context"].get("occurred_at")):
                raise ExperienceError("bounded result fields and existing occurrence time required")
            budget = EvaluationBudget(time.monotonic() + 1)
            history = receipts(args.root, supplied["binding"], budget)
            definition = next((r["payload"] for r in reversed(history) if r["operation"] == "requirements"), None)
            if definition is None:
                raise ExperienceError("persisted requirements required")
            row = build_result_record(root=args.root, requirement_view=project(args.root, definition, budget, history=history),
                **{k: v for k, v in supplied.items() if k not in {"binding", "context"}}, **supplied["context"])
            print(json.dumps(record(args.home.expanduser(), row), ensure_ascii=False, sort_keys=True))
            return 0
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(json.dumps({"schema": "sulde-experience-result-error-v1", "status": "unavailable",
                "reason": type(error).__name__, "persisted": "unknown",
                "recovery": "list-existing-experience-before-any-authorized-retry", "business_authority": False}))
            return 2
    payload: Any = (
        load_records(args.home.expanduser())
        if args.action == "list"
        else sedimentation_candidates(args.home.expanduser(), root=args.root)
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
