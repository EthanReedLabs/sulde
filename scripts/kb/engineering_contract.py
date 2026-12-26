"""Small, I/O-free engineering view contract. Nothing here grants or denies actions."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import time
from typing import Callable

VIEW_SCHEMA = "sulde-engineering-view-v1"
QUERY_OPERATIONS = (
    "describe", "context", "requirements", "checkpoint", "assistance", "closeout",
    "verification-plan", "receipt", "diagnosis", "issues", "worker-brief",
)
RECORD_OPERATIONS = (
    "requirements", "prediction", "checkpoint", "judgment", "feedback-outcome",
    "prepare-handoff", "context-refresh", "goal-feedback", "issue", "issue-delivery", "issue-disposition",
)
DEFAULT_LIMITS = {
    "paths": 200, "snippets": 20, "read_bytes": 8 * 1024 * 1024,
    "requirements": 100, "references": 200, "targets": 1000, "output_bytes": 65536,
}


def canonical_bytes(value: object, *, max_bytes: int = 65536) -> bytes:
    """UTF-8 JSON identity, never repr(), non-string keys, NaN or infinity."""
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("invalid byte limit")

    def check(item: object, depth: int = 0) -> None:
        if depth > 32:
            raise ValueError("JSON nesting limit")
        if type(item) is dict:
            if len(item) > 1000 or any(type(key) is not str for key in item):
                raise ValueError("invalid JSON keys or item count")
            for child in item.values():
                check(child, depth + 1)
        elif type(item) is list:
            if len(item) > 1000:
                raise ValueError("JSON item limit")
            for child in item:
                check(child, depth + 1)
        elif item is not None and type(item) not in (str, int, float, bool):
            raise ValueError("not a JSON value")

    check(value)
    output = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    for chunk in encoder.iterencode(value):
        encoded = chunk.encode("utf-8")
        if len(output) + len(encoded) > max_bytes:
            raise ValueError("JSON byte limit")
        output.extend(encoded)
    return bytes(output)


def digest(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _token(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:@#-]{1,160}", value):
        raise ValueError("expected an opaque identifier, not a private path")
    return value


def _sha(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("expected full SHA-256")
    return value


def relative_path(value: str) -> str:
    """Protocol paths use canonical relative POSIX spelling on every platform.

    This checks spelling, not filesystem containment. A future reader must also
    verify real roots/symlinks before and after reading; this helper does no I/O.
    """
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("invalid relative path")
    if ("\\" in value or ":" in value or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or any(part in ("", ".", "..") for part in value.split("/"))):
        raise ValueError("path is not canonical relative POSIX")
    return value


def validate_review_checks(value: dict, *, sources: dict | None = None) -> dict:
    """Validate source-bound advice, never a diagnosis or completion verdict.

    No I/O. A caller that observed source identities can bind the projection to
    that same read set; this does not authenticate an Agent or prove semantics.
    """
    if (type(value) is not dict or set(value) != {"schema", "coverage", "omitted", "items"}
            or value["schema"] != "sulde-review-checks-v1" or value["coverage"] != "partial"
            or type(value["omitted"]) is not int or value["omitted"] < 0
            or type(value["items"]) is not list or len(value["items"]) > 6):
        raise ValueError("invalid review checks projection")
    kinds = {"effective_input", "state_precondition", "result_consumption", "recovery_release",
             "source_attribution", "ownership"}
    needed = {"consumer_result", "normal", "counterexample", "recovery", "source_context"}
    seen = set()
    for item in value["items"]:
        if (type(item) is not dict or set(item) != {"id", "kind", "sources", "consumer", "assessment", "question", "evidence_needed"}
                or type(item["kind"]) is not str or item["kind"] not in kinds
                or item["consumer"] is not None or item["assessment"] != "needs_source_review"
                or type(item["question"]) is not str or not 0 < len(item["question"]) <= 512
                or any(ord(c) < 32 or ord(c) == 127 for c in item["question"])
                or type(item["sources"]) is not list or not 1 <= len(item["sources"]) <= 2
                or type(item["evidence_needed"]) is not list or not 1 <= len(item["evidence_needed"]) <= 5
                or any(type(n) is not str or n not in needed for n in item["evidence_needed"])
                or len(set(item["evidence_needed"])) != len(item["evidence_needed"])):
            raise ValueError("invalid review check")
        refs = item["sources"]
        for ref in refs:
            if type(ref) is not dict or set(ref) != {"path", "sha256"}:
                raise ValueError("invalid review check source")
            relative_path(ref["path"])
            _sha(ref["sha256"])
            if sources is not None:
                observed = sources.get(ref["path"], {})
                if observed.get("availability") != "available" or observed.get("sha256") != ref["sha256"]:
                    raise ValueError("review check source is not current")
        if (refs != sorted(refs, key=lambda r: (r["path"], r["sha256"]))
                or len({r["path"] for r in refs}) != len(refs)
                or _sha(item["id"]) != digest({"kind": item["kind"], "sources": refs})
                or item["id"] in seen):
            raise ValueError("invalid review check identity")
        seen.add(item["id"])
    return json.loads(canonical_bytes(value, max_bytes=16384))


def source_ref(*, root_alias: str, schema: str, role: str, availability: str,
               path: str | None = None, record_id: str | None = None,
               sha256: str | None = None) -> dict:
    if (path is None) == (record_id is None):
        raise ValueError("provide exactly one path or record_id")
    if availability not in {"available", "missing", "unreadable", "unknown"}:
        raise ValueError("invalid source availability")
    if availability == "available" and sha256 is None:
        raise ValueError("available content requires its full digest")
    if availability != "available" and sha256 is not None:
        raise ValueError("unavailable content cannot claim a current digest")
    return {
        "root_alias": _token(root_alias), "schema": _token(schema), "role": _token(role),
        "availability": availability, "sha256": _sha(sha256) if sha256 is not None else None,
        **({"path": relative_path(path)} if path is not None else {"record_id": _token(record_id)}),
    }


def normalize_sources(sources: list[dict]) -> list[dict]:
    if not isinstance(sources, list) or len(sources) > DEFAULT_LIMITS["references"]:
        raise ValueError("source reference limit")
    by_location = {}
    for source in sources:
        if type(source) is not dict:
            raise ValueError("invalid source")
        try:
            normalized = source_ref(**source)
        except TypeError as error:
            raise ValueError("invalid source fields") from error
        key = (normalized["root_alias"], normalized.get("path", ""),
               normalized.get("record_id", ""), normalized["role"])
        if key in by_location and by_location[key] != normalized:
            raise ValueError("conflicting source identities")
        by_location[key] = normalized
    # Locations, not content hashes or Git object IDs, determine order.
    return [by_location[key] for key in sorted(by_location)]


def task_binding(*, project_key: str, workspace_key: str, task_id: str,
                 task_version: str, definition_sha256: str, caller_instance: str,
                 adapter: str) -> dict:
    """Explicit local identities only; no implicit same-folder continuation."""
    return {"kind": "task", "project_key": _token(project_key),
            "workspace_key": _token(workspace_key), "task_id": _token(task_id),
            "task_version": _token(task_version), "definition_sha256": _sha(definition_sha256),
            "caller_instance": _token(caller_instance), "adapter": _token(adapter)}


@dataclass
class EvaluationBudget:
    """One caller-owned budget passed between sequential optional observers.

    Deadline starts at enqueue, not when each observer starts. Exhaustion only
    suppresses this observation's publication; it never cancels a business task.
    No timer threads, locks, processes or asynchronous cancellation are created.
    """
    deadline: float
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    limits: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_LIMITS))
    reason: str | None = field(default=None, init=False)
    _remaining: dict[str, int] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.deadline) not in (int, float) or not math.isfinite(self.deadline):
            raise ValueError("invalid monotonic deadline")
        if (set(self.limits) != set(DEFAULT_LIMITS)
                or any(type(n) is not int or n < 0 for n in self.limits.values())):
            raise ValueError("invalid budget limits")
        self.limits = dict(self.limits)
        self._remaining = dict(self.limits)

    @property
    def remaining(self) -> dict[str, int]:
        return dict(self._remaining)

    def publishable(self) -> bool:
        if self.reason is None and self.clock() >= self.deadline:
            self.reason = "deadline_exhausted"
        return self.reason is None

    def reserve(self, **costs: int) -> bool:
        if any(key not in self._remaining or type(n) is not int or n < 0 for key, n in costs.items()):
            raise ValueError("invalid budget cost")
        if not self.publishable():
            return False
        if any(n > self._remaining[key] for key, n in costs.items()):
            self.reason = "capacity_exhausted"
            return False
        for key, n in costs.items():
            self._remaining[key] -= n
        return True

    def cancel(self) -> None:
        self.reason = "observation_cancelled"


def make_view(*, producer: dict, evaluation_id: str, input_sha256: str,
              sources: list[dict], payload: dict, coverage: str,
              diagnostics: list[str] | None = None, binding: dict | None = None) -> dict:
    """Construct a bounded view, not an execution result or approval receipt."""
    if set(producer) != {"id", "schema", "generatorVersion", "code_sha256"}:
        raise ValueError("invalid producer fields")
    owner = {key: _sha(value) if key == "code_sha256" else _token(value)
             for key, value in producer.items()}
    if coverage not in {"complete", "partial", "unknown"} or type(payload) is not dict:
        raise ValueError("invalid view coverage or payload")
    bound = {"kind": "ephemeral"}
    if binding is not None and binding != bound:
        if not isinstance(binding, dict) or binding.get("kind") != "task":
            raise ValueError("invalid task binding")
        try:
            bound = task_binding(**{k: v for k, v in binding.items() if k != "kind"})
        except TypeError as error:
            raise ValueError("invalid task binding fields") from error
    notes = [] if diagnostics is None else diagnostics
    if not isinstance(notes, list) or len(notes) > 20 or any(type(n) is not str or len(n) > 512 for n in notes):
        raise ValueError("invalid diagnostics")
    result = {"schema": VIEW_SCHEMA, "producer": owner, "binding": bound,
              "evaluation": {"evaluation_id": _token(evaluation_id), "input_sha256": _sha(input_sha256)},
              "sources": normalize_sources(sources), "coverage": coverage,
              "diagnostics": notes, "payload": payload}
    # A detached JSON value: callers cannot mutate an earlier view by reusing inputs.
    return json.loads(canonical_bytes(result))
