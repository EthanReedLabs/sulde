"""Bridge existing captured/user and engineering receipts into source review.

Never follow paths mentioned in Assistant prose. Workspace roots come only from
the existing explicit engineering/fleet registries or caller-authorized roots.
Engineering evidence is revalidated by its actual receipt/case producer reader.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import time

from memory_review import digest


def source_roots(home: Path, explicit=()) -> list[Path]:
    values = list(explicit)
    if os.environ.get("SULDE_ENGINEERING_ROOTS"):
        declared = json.loads(os.environ["SULDE_ENGINEERING_ROOTS"])
        if not isinstance(declared, list):
            raise ValueError("engineering roots must be a list")
        values.extend(declared)
    registry = home / "fleet-projects.json"
    if registry.exists():
        if registry.is_symlink() or registry.stat().st_size > 16384:
            raise ValueError("unsafe project registry")
        registered = json.loads(registry.read_text(encoding="utf-8"))
        if not isinstance(registered, list):
            raise ValueError("invalid project registry")
        values.extend(registered)
    roots = set()
    for value in values[:32]:
        path = Path(value).expanduser()
        if path.is_absolute() and path.is_dir():
            roots.add(path.resolve())
    return sorted(roots)


def _material(home: Path, kind: str, body: str, version: str) -> dict:
    """Rebuildable private source projection, exact-hash no-clobber publication."""
    from knowledge_publish import publish_source
    raw = body.encode("utf-8")
    if len(raw) > 40000:
        raise ValueError("source projection exceeds review bound")
    checksum = hashlib.sha256(raw).hexdigest()
    path = publish_source(home, checksum, body)
    return {"source_id": "source:" + checksum, "kind": kind, "path": str(path),
            "sha256": checksum, "version": version}


def memory_sources(home: Path, job: dict, lesson: str) -> tuple[list[dict], list[dict]]:
    from distill_state import Store
    selected = [row for row in (job.get("result") or {}).get("lessons", []) if row.get("text") == lesson]
    if len(selected) != 1:
        return [], []
    ids = selected[0].get("evidence_entry_ids", [])
    if not isinstance(ids, list) or len(ids) > 32:
        return [], []
    expected = {row["id"]: row for row in job.get("sources", [])}
    store = Store(home, initialize=False)
    connection = store.connect(readonly=True)
    sources, scopes = [], []
    try:
        prefix = "memory." if store.pg else ""
        for ident in ids:
            if type(ident) is not int or ident not in expected:
                continue
            row = connection.execute(store.sql(f"SELECT e.content,e.role,s.source_json FROM {prefix}mem_entries e "
                f"LEFT JOIN {prefix}mem_entry_sources s ON s.entry_id=e.id WHERE e.id=?"), (ident,)).fetchone()
            if not row or hashlib.sha256(row["content"].encode()).hexdigest() != expected[ident]["body_sha256"]:
                continue
            metadata = json.loads(row["source_json"]) if row["source_json"] else {}
            scope = metadata.get("scope")
            if isinstance(scope, dict) and scope.get("task_id") and scope.get("version"):
                scopes.append(scope)
            source_kind = {("user", "user_statement"): "user_requirement",
                           ("assistant", "assistant_statement"): "agent_statement",
                           ("summary", "summary"): "agent_statement"}.get((row["role"], metadata.get("type")))
            if (source_kind is not None and metadata.get("sha256") == expected[ident]["body_sha256"]
                    and metadata.get("stored_sha256") == expected[ident]["body_sha256"]
                    and metadata.get("truncated") is False and metadata.get("event_id")):
                sources.append(_material(home, source_kind, row["content"],
                                         "memory:" + str(ident) + ":" + expected[ident]["body_sha256"]))
    finally:
        connection.close()
    return sources, scopes


def engineering_sources(home: Path, scopes: list[dict], roots: list[Path]) -> list[dict]:
    if not scopes or not roots:
        return []
    from engineering_contract import EvaluationBudget
    import requirement_evidence as evidence
    budget = EvaluationBudget(time.monotonic() + 0.5)
    matches = {}
    for root in roots[:16]:
        store = root / ".ai-workspace/engineering/v1"
        if not store.is_dir() or any((root / part).is_symlink() for part in (
                ".ai-workspace", ".ai-workspace/engineering", ".ai-workspace/engineering/v1")):
            continue
        for directory in sorted(store.iterdir())[:32]:
            if not budget.publishable() or directory.is_symlink() or not directory.is_dir():
                continue
            first = next(iter(sorted(directory.glob("00000001-*.json"))), None)
            if first is None:
                continue
            try:
                initial = evidence.read_json(root, first.relative_to(root).as_posix(), budget)
                binding = initial["binding"]
                if (not any((binding["task_id"], binding["task_version"]) == (scope["task_id"], scope["version"])
                            and scope.get("project") in {binding["project_key"], root.name, str(root)} for scope in scopes)
                        or binding["workspace_key"] != evidence.workspace_key(root)):
                    continue
                history = evidence.receipts(root, binding, budget)
                definition = next((row["payload"] for row in reversed(history) if row["operation"] == "requirements"), None)
                if definition is None:
                    continue
                matches[evidence.digest(evidence.identity(binding))] = (root, binding, history, definition)
            except (OSError, ValueError, KeyError, TypeError):
                continue  # Missing/stale receipts do not become fabricated proof.
    if len(matches) != 1 or not budget.publishable():
        return []  # A basename/task-id collision is not cross-project authority.
    root, binding, history, definition = next(iter(matches.values()))
    try:
        view = evidence.project(root, definition, budget, history=history)
    except (OSError, ValueError, KeyError, TypeError):
        return []
    if view.get("source_consistency") != "optimistic-revalidated":
        return []
    sources = []
    for clause in view["requirements"]:
        for observed in clause["observations"]:
            if observed.get("validity") != "current" or not observed.get("scope_matched") or not observed.get("run_id"):
                continue
            fact = {"schema": "sulde-qualified-case-source-v1", "binding": evidence.identity(binding),
                    "requirement": {key: clause[key] for key in ("id", "version", "claim", "scope")},
                    "observation": observed,
                    "proof_scope": "actual_declared_case_and_assertion_not_universal_business_success"}
            body = json.dumps(fact, ensure_ascii=False, sort_keys=True)
            sources.append(_material(home, "tool_result", body, "case:" + observed["evidence_sha256"]))
            for entry in observed.get("inputs", []):
                if Path(entry["path"]).suffix not in {".py", ".js", ".ts", ".kt", ".dart", ".swift", ".java", ".go", ".rs", ".c", ".cpp", ".cs"}:
                    continue
                sources.append({"source_id": "code:" + digest([str(root), entry["path"], entry["sha256"]]),
                                "kind": "source_code", "path": str(root / entry["path"]),
                                "sha256": entry["sha256"], "version": entry["sha256"]})
    return list({item["source_id"]: item for item in sources}.values())[:32]


def collect(home: Path, job: dict, lesson: str, *, explicit_roots=(), context="") -> dict:
    captured, scopes = memory_sources(home, job, lesson)
    managed = engineering_sources(home, scopes, source_roots(home, explicit_roots))
    sources = managed or captured
    result = {"sources": sources, "adapter": "captured-user-and-engineering-v1"}
    # Typed workflow/design candidates can use verified user norms; this never
    # upgrades an engineering result or an Assistant completion claim.
    if any(item["kind"] == "user_requirement" for item in captured) and not managed and re.search(r"\*\*问题类型\*\*[：:]\s*(?:workflow|design-decision)\b", context):
        result["claim_type"] = "user_guidance"
    return result
