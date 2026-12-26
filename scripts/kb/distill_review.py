"""Read-only distillation diagnostics. Counts never grant fact/publication status."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

try:
    from sulde.loader import load_module as _load_module
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module


def stages(store, connection, rule_version, generator_version):
    """Consume the queue's existing transaction, not a second database snapshot."""
    graph = dict.fromkeys(("committed", "rejected", "unknown", "started", "pending"), 0)
    candidate = {"durable_lessons": 0, "delivery_recorded_jobs": 0, "pending_jobs": 0,
                 "meaning": "delivery metadata only; not file verification or knowledge articles"}
    extraction, problems, maintenance = {}, [], []
    for row in connection.execute(store.sql(
            f"SELECT work_key,status,result_json,delivery_json FROM {store.prefix}distill_jobs "
            "WHERE rule_version=? AND generator_version=?"),
            (rule_version, generator_version)):
        extraction[row["status"]] = extraction.get(row["status"], 0) + 1
        if row["status"] not in {"queued", "processing", "processed", "failed", "deferred"}:
            problems.append({"work_key": row["work_key"], "reason": "invalid_extraction_state"})
        if row["status"] != "processed":
            continue
        try:
            result, delivery = json.loads(row["result_json"]), json.loads(row["delivery_json"])
            if (not isinstance(result, dict) or any(not isinstance(result.get(k), list)
                    for k in ("entities", "edges", "lessons")) or not isinstance(delivery, dict)):
                raise ValueError("invalid result or delivery")
            state = delivery.get("graph", "pending")
            if state not in graph or delivery.get("markdown") not in (None, "done"):
                raise ValueError("invalid delivery state")
        except (ValueError, TypeError):
            problems.append({"work_key": row["work_key"], "reason": "invalid_result_or_delivery"})
            maintenance.append(row["work_key"])
            continue
        graph[state] += 1
        if state in {"rejected", "unknown", "started"}:
            maintenance.append(row["work_key"])
        candidate["durable_lessons"] += len(result["lessons"])
        candidate["delivery_recorded_jobs" if delivery.get("markdown") == "done" else "pending_jobs"] += 1
    if store.pg:
        tables = {r["name"] for r in connection.execute(
            "SELECT table_name AS name FROM information_schema.tables WHERE table_schema='curation'")}
    else:
        tables = {r["name"] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    present = tables & {"qualifications", "qualification_budget"}
    qualification = {"status": "uninitialized", "results": {}, "scope": "all_recorded_versions",
                     "meaning": "qualification is not publication"}
    if present == {"qualifications", "qualification_budget"}:
        try:
            connection.execute(f"SELECT budget_key,calls FROM {store.prefix}qualification_budget LIMIT 0")
            qualification.update(status="initialized", results={r["status"]: int(r["n"]) for r in
                connection.execute(f"SELECT status,COUNT(*) AS n FROM {store.prefix}qualifications GROUP BY status")})
        except Exception as error:
            qualification.update(status="unavailable", error=type(error).__name__)
    elif present:
        qualification["status"] = "partial_schema"
    return {"status": "degraded" if problems or qualification["status"] in {"partial_schema", "unavailable"} else "readable",
            "extraction": extraction,
            "graph": {"delivery_records": graph, "receipt_verification": "not_performed",
                      "maintenance_work_keys": sorted(maintenance)},
            "candidate_projection": candidate, "qualification": qualification, "problems": problems,
            "maintenance_required": bool(maintenance) or qualification["status"] in {"partial_schema", "unavailable"},
            "final_completion": "not_established"}

def graph_plan(store, work_key):
    """Bind one durable request to raw sources and rejection; never rewrite it."""
    runtime = vars(_load_module(Path(__file__).with_name("distill_state.py"), name="distill_state"))
    annotation = vars(_load_module(Path(__file__).with_name("memory_annotation.py"), name="memory_annotation"))
    worker = vars(_load_module(Path(__file__).with_name("auto-distill.py")))
    c = store.connect(readonly=True)
    try:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" if store.pg else "BEGIN")
        row = c.execute(store.sql(f"SELECT * FROM {store.prefix}distill_jobs WHERE work_key=?"), (work_key,)).fetchone()
        if row is None or row["status"] != "processed":
            raise ValueError("processed work required")
        refs, scope = json.loads(row["sources_json"]), json.loads(row["scope_json"])
        identity = {"scope": scope, "sources": refs, "rule": row["rule_version"], "generator": row["generator_version"]}
        if runtime["digest"](identity) != work_key or not refs:
            raise ValueError("work identity mismatch")
        table = "memory.mem_entries" if store.pg else "mem_entries"
        rows = [dict(r) for r in c.execute(store.sql(
            f"SELECT * FROM {table} WHERE id IN ({','.join('?' for _ in refs)}) ORDER BY id"),
            [r["id"] for r in refs])]
        rows = worker["source_metadata"](c, store, rows)
        if ([runtime["source"](r) for r in rows] != refs
                or any(list(runtime["scope"](r)) != scope for r in rows)):
            raise ValueError("source binding changed")
        result, delivery = json.loads(row["result_json"]), json.loads(row["delivery_json"])
        request = annotation["normalize"]({"entities": result["entities"], "edges": result["edges"], "extracted_by": "import"})
        source_ids = {ref["id"] for ref in refs}
        if any(edge["entry_id"] is not None and edge["entry_id"] not in source_ids for edge in request["edges"]):
            raise ValueError("annotation references a source outside this work")
        request_digest = annotation["digest"](request)
        conflicts = []
        entity_table = "memory.mem_entities" if store.pg else "mem_entities"
        for item in request["entities"]:
            existing = c.execute(store.sql(f"SELECT type FROM {entity_table} WHERE name=?"), (item["name"],)).fetchone()
            if existing and existing["type"] != item["type"]:
                conflicts.append({"name_sha256": hashlib.sha256(item["name"].encode()).hexdigest(),
                                  "current_type": existing["type"], "proposed_type": item["type"],
                                  "source_entry_ids": sorted({e["entry_id"] for e in request["edges"]
                                      if e["entry_id"] is not None and item["name"] in (e["src"], e["dst"])})})
    finally:
        c.close()
    rejected, malformed = [], 0
    path = store.home / "distill-rejected.jsonl"
    if path.is_file():
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    value = json.loads(line)
                    normalized = annotation["normalize"]({"entities": value["entities"], "edges": value["edges"], "extracted_by": "import"})
                    if annotation["digest"](normalized) == request_digest:
                        rejected.append(hashlib.sha256(line.encode()).hexdigest())
                except (ValueError, TypeError, KeyError):
                    malformed += 1
    return {"schema": "sulde-distill-graph-plan-v1", "status": "needs_evidence", "work_key": work_key,
            "result_sha256": runtime["digest"](result), "request_sha256": request_digest,
            "graph_delivery": delivery.get("graph", "pending"), "source_binding": "matched",
            "source_entry_ids": [r["id"] for r in refs], "type_conflicts": conflicts,
            "rejection_line_sha256": rejected, "rejection_binding": "normalized_request; old producer has no work_key",
            "malformed_rejection_lines": malformed,
            "correction_interface": "mem-correct relates source entries; it does not rewrite entity types",
            "next_action": "review original sources to distinguish classification error from identity collision; entity semantic repair requires a separately reviewed change",
            "applied": False, "receipt_verification": "not_performed"}
