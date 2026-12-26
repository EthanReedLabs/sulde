"""PostgreSQL memory persistence; shared qualification and graph rules stay in memory.py."""
from __future__ import annotations

import hashlib
import importlib
import json
import math
from functools import lru_cache
from pathlib import Path
from datetime import datetime, timezone

try:
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
except ImportError:
    import storage as _storage_bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module

DEFAULT_MODEL_ID = "BAAI/bge-small-zh-v1.5"


def _rules():
    if __package__:
        return importlib.import_module(".memory", __package__)
    return _load_module(Path(__file__).resolve().with_name("memory.py"), name="memory")


def _current():
    if __package__:
        return importlib.import_module(".memory_current", __package__)
    return _load_module(Path(__file__).resolve().with_name("memory_current.py"), name="memory_current")


@lru_cache(maxsize=1)
def _recall_value():
    return _load_runtime_module("hooks/lib/memory_source.py", name="memory_source").recall_value


def _vector(value):
    import numpy as np
    vector = np.asarray(value, dtype=np.float32)
    if (vector.ndim != 1 or not 1 <= vector.size <= 16000
            or not np.isfinite(vector).all()):
        raise ValueError("embedding must be a bounded nonzero finite vector")
    norm = float(np.linalg.norm(vector))
    if not math.isfinite(norm) or not norm:
        raise ValueError("embedding must have a finite nonzero norm")
    return vector


def _vector_text(value):
    return json.dumps(value.tolist(), allow_nan=False, separators=(",", ":"))


def add_memory(connection, *, project, session_id, source_host, role, content,
               content_hash, ts, source=None):
    """The caller commits this entry, its source and its capture cursor together."""
    metadata = None
    if source is not None:
        metadata = json.dumps(source, ensure_ascii=False, sort_keys=True, allow_nan=False)
        if len(metadata.encode("utf-8")) > 16_384:
            raise ValueError("memory source exceeds metadata budget")
    text = _rules().capture_terms(content)
    row = connection.execute(
        "INSERT INTO memory.mem_entries(project,session_id,source_host,role,content,content_hash,ts,seg_text,search) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,to_tsvector('simple',%s)) "
        "ON CONFLICT(session_id,content_hash) DO NOTHING RETURNING id",
        (project, session_id, source_host, role, content, content_hash, ts, text, text)).fetchone()
    if row is None:
        return None
    identity = int(row["id"])
    if metadata is not None:
        connection.execute("INSERT INTO memory.mem_entry_sources(entry_id,source_json) VALUES (%s,%s)",
                           (identity, metadata))
    return identity


def embed_memory(connection, *, model, limit=None, model_id=DEFAULT_MODEL_ID):
    if (not isinstance(model_id, str) or not model_id.strip()
            or model_id.strip().lower() == "unknown" or len(model_id) > 512):
        raise ValueError("embedding model identity is required")
    query = "SELECT id,content,content_hash FROM memory.mem_entries WHERE embedded=0 ORDER BY id"
    params = []
    if limit is not None:
        query += " LIMIT %s"
        params.append(max(int(limit), 0))
    rows = connection.execute(query, params).fetchall()
    if not rows:
        return 0
    # Produce and validate the complete batch before any embedding writes.
    values = list(model.embed([row["content"] for row in rows]))
    if len(values) != len(rows):
        raise ValueError("embedding count differs from source count")
    vectors = [_vector(value) for value in values]
    if len({vector.size for vector in vectors}) != 1:
        raise ValueError("one embedding space cannot have mixed dimensions")
    if model_id == "unknown":
        raise ValueError("embedding identity unavailable")
    lexical = {row["id"]: _rules().segmented(row["content"]) for row in rows}
    inserted = 0
    with connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                           ("sulde-memory-embedding:" + model_id,))
        dimensions = connection.execute("SELECT DISTINCT dim FROM memory.mem_vectors WHERE model_id=%s",
                                        (model_id,)).fetchall()
        if any(row["dim"] != int(vectors[0].size) for row in dimensions):
            raise ValueError("embedding model identity already has another dimension")
        for row, vector in zip(rows, vectors):
            current = connection.execute("SELECT content,content_hash FROM memory.mem_entries WHERE id=%s FOR UPDATE",
                                         (row["id"],)).fetchone()
            if current is None or (current["content"], current["content_hash"]) != (row["content"], row["content_hash"]):
                raise ValueError("embedding source changed before commit")
            connection.execute(
                "INSERT INTO memory.mem_vectors(id,dim,vector,embedding,model_id,source_hash) "
                "VALUES (%s,%s,%s,%s::vector,%s,%s) ON CONFLICT(id) DO UPDATE SET "
                "dim=excluded.dim,vector=excluded.vector,embedding=excluded.embedding,"
                "model_id=excluded.model_id,source_hash=excluded.source_hash",
                (row["id"], int(vector.size), vector.tobytes(), _vector_text(vector), model_id,
                 hashlib.sha256(row["content"].encode("utf-8")).hexdigest()))
            terms = lexical[row["id"]]
            connection.execute("UPDATE memory.mem_entries SET embedded=1,seg_text=%s,search=to_tsvector('simple',%s) WHERE id=%s", (terms,terms,row["id"]))
            inserted += 1
    return inserted


def _scope(scope_projects, alias="e"):
    if scope_projects is None:
        return "", []
    if (not isinstance(scope_projects, (list, tuple)) or not scope_projects or len(scope_projects) > 32
            or any(not isinstance(project, str) or not project for project in scope_projects)):
        raise ValueError("scope_projects must contain 1..32 project identities")
    return f" AND {alias}.project = ANY(%s)", [list(scope_projects)]


def _excluded(connection, session_id, recent):
    rules = _rules()
    identity, host = rules.normalize_session_identity(session_id)
    if not identity or recent <= 0:
        return [], identity, host
    params = [identity]
    predicate = "session_id=%s"
    if host in {"codex", "claude", "agy"}:
        native = identity.split(":", 1)[1]
        predicate = "(session_id=ANY(%s) OR (session_id=%s AND source_host=%s))"
        params = [[identity, f"{host}_{native}"], native, host]
    rows = connection.execute("SELECT id FROM memory.mem_entries WHERE " + predicate + " ORDER BY id DESC LIMIT %s",
                              [*params, recent]).fetchall()
    return [int(row["id"]) for row in rows], identity, host


def search_memory(connection, query, *, project=None, limit=5, session_id=None,
                  scope_projects=None, model=None, embed_pending_entries=False,
                  model_id=DEFAULT_MODEL_ID, exclude_recent=5, current_scope=None):
    """Scope candidates before ranking; unknown embedding spaces stay lexical."""
    rules = _rules()
    scope, scope_params = _scope(scope_projects)
    if not str(query).strip() or limit <= 0:
        return []
    if connection.execute("SELECT 1 FROM memory.mem_entries e WHERE true" + scope + " LIMIT 1", scope_params).fetchone() is None:
        return []
    excluded, session_id, session_host = _excluded(connection, session_id, exclude_recent)
    try:
        with connection.transaction():
            excluded = sorted(set(excluded) | _current().exclusions(connection, scope=current_scope))
    except Exception as error:
        print(f"warning: currentness_degraded ({type(error).__name__})", file=sys.stderr)
    omitted = " AND e.id <> ALL(%s)" if excluded else ""
    filter_params = [*scope_params, *([excluded] if excluded else [])]
    tokens = rules.segmented(str(query)).split()
    phrase = " OR ".join('"' + token.replace('"', ' ') + '"' for token in tokens)
    lexical_rows = connection.execute(
        "SELECT e.id,ts_rank_cd(e.search,websearch_to_tsquery('simple',%s)) + "
        "CASE WHEN position(lower(%s) in lower(e.content))>0 THEN 1.0 ELSE 0.0 END AS rank "
        "FROM memory.mem_entries e WHERE (e.search @@ websearch_to_tsquery('simple',%s) "
        "OR position(lower(%s) in lower(e.content))>0)" + scope + omitted + " ORDER BY rank DESC,e.id DESC LIMIT 100",
        [phrase, query, phrase, query, *filter_params]).fetchall()
    lexical = {int(row["id"]): float(row["rank"]) for row in lexical_rows}
    vector_scores = {}
    mode, reason = "lexical_degraded", "embedding_model_unavailable"
    try:
        embedding_model = (model() if isinstance(model, type)
                           or (callable(model) and not hasattr(model, "query_embed")) else model)
        if embedding_model is None:
            raise FileNotFoundError("embedding factory absent")
        if embed_pending_entries:
            embed_memory(connection, model=embedding_model, model_id=model_id)
        query_vector = _vector(next(embedding_model.query_embed(query)))
        vector_rows = connection.execute(
            "SELECT v.id,1-(v.embedding <=> %s::vector) AS cosine FROM memory.mem_vectors v "
            "JOIN memory.mem_entries e ON e.id=v.id WHERE v.model_id=%s AND v.dim=%s AND v.embedding IS NOT NULL "
            "AND v.source_hash=encode(sha256(convert_to(e.content,'UTF8')),'hex')" + scope + omitted +
            " ORDER BY v.embedding <=> %s::vector,v.id DESC LIMIT 100",
            [_vector_text(query_vector), model_id, int(query_vector.size), *filter_params, _vector_text(query_vector)]).fetchall()
        vector_scores = {int(row["id"]): float(row["cosine"]) for row in vector_rows if math.isfinite(float(row["cosine"]))}
        mode, reason = ("hybrid_exact", "") if vector_scores else ("lexical_degraded", "no_compatible_vectors")
    except (FileNotFoundError, ImportError, ValueError, StopIteration, OSError) as error:
        reason = type(error).__name__
    if mode == "lexical_degraded":
        print(f"warning: lexical_degraded ({reason})", file=sys.stderr)
    lexical_norm, vector_norm = rules._normalize(lexical), rules._normalize(vector_scores)
    identities = sorted(set(lexical_norm) | set(vector_norm))
    if not identities:
        return []
    rows = connection.execute(
        "SELECT e.*,s.source_json FROM memory.mem_entries e LEFT JOIN memory.mem_entry_sources s ON s.entry_id=e.id "
        "WHERE e.id=ANY(%s)", (identities,)).fetchall()
    try:
        with connection.transaction():
            currentness = _current().read_projection(connection, identities, scope=current_scope)
    except Exception as error:
        currentness = {}
        print(f"warning: currentness_degraded ({type(error).__name__})", file=sys.stderr)
    ranked = []
    for row in rows:
        identity = int(row["id"])
        score = .5 * lexical_norm.get(identity, 0.0) + .5 * vector_norm.get(identity, 0.0)
        if row["role"] == "summary":
            score *= 1.2
        ranked.append((score, int(bool(project and row["project"] == project)), row))
    ranked.sort(key=lambda item: (item[0], item[1], int(item[2]["id"])), reverse=True)
    rerank_scores = {}
    if ranked and rules._rerank_enabled():
        candidates = ranked[:rules.RERANK_CANDIDATES]
        try:
            values = list(rules._reranker_model().rerank(query, [item[2]["content"] for item in candidates]))
            if len(values) != len(candidates):
                raise ValueError("reranker score count differs from candidates")
            for value, item in zip(values, candidates):
                value = float(value) + (math.log(1.2) if item[2]["role"] == "summary" else 0)
                if not math.isfinite(value):
                    raise ValueError("reranker returned non-finite value")
                rerank_scores[int(item[2]["id"])] = value
            candidates.sort(key=lambda item: (rerank_scores[int(item[2]["id"])], item[1], item[0], item[2]["id"]), reverse=True)
            ranked = candidates + ranked[rules.RERANK_CANDIDATES:]
        except Exception as error:
            rerank_scores.clear()
            print(f"warning: local reranker unavailable ({type(error).__name__})", file=sys.stderr)
    # Preserve existing hybrid/reranker order for ordinary statements. A purely
    # procedural narration cannot outrank a useful statement just by recency.
    ranked.sort(key=lambda item: _recall_value()(item[2])["weight"], reverse=True)
    results = []
    for score, _, row in ranked[:max(limit, 0)]:
        recalled, host = rules.normalize_session_identity(row["session_id"], row["source_host"])
        relation = "not_compared"
        if session_host in {"codex", "claude", "agy"} and host in {"codex", "claude", "agy"}:
            relation = "same_session" if recalled == session_id else "other_session"
        result = {key: row[key] for key in ("id", "project", "session_id", "source_host", "role", "content", "ts")}
        result.update(score=round(score, 6), cosine=round(vector_scores.get(int(row["id"]), 0.0), 6),
                      evidence_status="historical_statement", session_relation=relation, retrieval_mode=mode)
        if reason:
            result["retrieval_degraded_reason"] = reason
        if row["source_json"]:
            try:
                source = json.loads(row["source_json"])
                if not isinstance(source, dict):
                    raise ValueError("invalid source metadata")
                result["source"] = source
            except (ValueError, TypeError):
                result["source_status"] = "corrupt"
        result["currentness"] = currentness.get(int(row["id"]), {})
        result["recall_priority"] = _recall_value()(row)
        if rerank_scores:
            value = rerank_scores.get(int(row["id"]))
            result["rerank_score"] = None if value is None else round(value, 6)
        results.append(result)
    return results


def _annotation_snapshot(connection, request):
    """Identical snapshot value contract to memory_annotation.snapshot, with PG SQL."""
    rules = _rules()
    entities, edges = [], []
    for item in request["entities"]:
        row = connection.execute("SELECT name,type,first_seen FROM memory.mem_entities WHERE name=%s", (item["name"],)).fetchone()
        if row is None or row["type"] != item["type"]:
            raise rules.AnnotationConflict("entity type conflicts; human review required")
        entities.append([row[key] for key in ("name", "type", "first_seen")])
    fields = ("id", "src", "rel", "dst", "entry_id", "extracted_by", "confidence", "ts", "truth_status", "truth_source_sha256")
    for item in request["edges"]:
        row = connection.execute("SELECT " + ",".join(fields) + " FROM memory.mem_edges WHERE src=%s AND rel=%s AND dst=%s",
                                 (item["src"], item["rel"], item["dst"])).fetchone()
        source_digest = None
        if item["entry_id"] is not None:
            source = connection.execute("SELECT content FROM memory.mem_entries WHERE id=%s", (item["entry_id"],)).fetchone()
            if source is None:
                raise rules.AnnotationConflict("annotation source is missing")
            source_digest = rules.graph_digest(source["content"])
        if row is None or (row["entry_id"], row["confidence"], row["truth_status"], row["truth_source_sha256"]) != (
                item["entry_id"], item["confidence"], item["truth_status"], source_digest):
            raise rules.AnnotationConflict("existing assertion conflicts with source/status/confidence; human review required")
        edges.append([row[key] for key in fields])
    return {"entities": entities, "edges": edges}


def verify_annotation_receipt(connection, request_sha256):
    rules = _rules()
    row = connection.execute("SELECT request_json,result_json FROM memory.mem_annotation_receipts WHERE request_sha256=%s",
                             (request_sha256,)).fetchone()
    if row is None:
        return None
    try:
        request, result = json.loads(row["request_json"]), json.loads(row["result_json"])
        normalized = rules.normalize_annotation(rules._annotation.input_from_normalized(request))
        if request != normalized or rules.graph_digest(request) != request_sha256:
            return None
        if (result.get("schema") != rules._annotation.RECEIPT_SCHEMA or result.get("request_sha256") != request_sha256
                or result.get("status") not in {"created", "already_present"} or result.get("request_actor") != request["extracted_by"]):
            return None
        if rules.graph_digest(_annotation_snapshot(connection, request)) != result.get("rows_sha256"):
            return None
    except (ValueError, TypeError, KeyError):
        return None
    return result


def annotate_memory(connection, payload, *, extracted_by=None):
    rules = _rules()
    request = rules.normalize_annotation(payload, extracted_by=extracted_by)
    request_digest = rules.graph_digest(request)
    if int(connection.info.transaction_status) != 0:
        raise ValueError("annotation requires an idle connection")
    timestamp = datetime.now(timezone.utc).isoformat()
    entities_inserted = inserted = 0
    with connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended('sulde-memory-annotation',0))")
        previous = connection.execute("SELECT 1 FROM memory.mem_annotation_receipts WHERE request_sha256=%s", (request_digest,)).fetchone()
        if previous:
            verified = verify_annotation_receipt(connection, request_digest)
            if verified is None:
                raise rules.AnnotationConflict("previous annotation receipt no longer matches rows; human review required")
            return {**verified, "status": "already_present", "inserted": 0, "entities_inserted": 0, "replayed": True}
        for entity in request["entities"]:
            row = connection.execute("SELECT type FROM memory.mem_entities WHERE name=%s", (entity["name"],)).fetchone()
            if row and row["type"] != entity["type"]:
                raise rules.AnnotationConflict("entity type conflicts; human review required")
            cursor = connection.execute("INSERT INTO memory.mem_entities(name,type,first_seen) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                                        (entity["name"], entity["type"], timestamp))
            entities_inserted += max(cursor.rowcount, 0)
        for edge in request["edges"]:
            source_digest = None
            if edge["entry_id"] is not None:
                row = connection.execute("SELECT content FROM memory.mem_entries WHERE id=%s", (edge["entry_id"],)).fetchone()
                if row is None:
                    raise ValueError("entry_id has no source")
                source_digest = rules.graph_digest(row["content"])
            cursor = connection.execute(
                "INSERT INTO memory.mem_edges(src,rel,dst,entry_id,extracted_by,confidence,ts,truth_status,truth_source_sha256) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(src,rel,dst) DO NOTHING",
                (edge["src"], edge["rel"], edge["dst"], edge["entry_id"], request["extracted_by"], edge["confidence"],
                 timestamp, edge["truth_status"], source_digest))
            inserted += max(cursor.rowcount, 0)
        rows = _annotation_snapshot(connection, request)
        result = {"schema": rules._annotation.RECEIPT_SCHEMA, "request_sha256": request_digest,
                  "request_actor": request["extracted_by"], "rows_sha256": rules.graph_digest(rows),
                  "status": "created" if inserted or entities_inserted else "already_present",
                  "inserted": inserted, "entities_inserted": entities_inserted, "replayed": False}
        connection.execute("INSERT INTO memory.mem_annotation_receipts VALUES (%s,%s,%s,%s)",
                           (request_digest, rules._annotation.canonical(request), rules._annotation.canonical(result), timestamp))
    return result


def memory_associations(connection, entry_id, project, *, limit=2):
    if limit <= 0:
        return []
    rules = _rules()
    rows = connection.execute("SELECT g.*,e.content FROM memory.mem_edges g JOIN memory.mem_entries e ON e.id=g.entry_id "
                              "WHERE g.entry_id=%s AND e.project=%s ORDER BY g.id", (entry_id, project))
    results = []
    for row in rows:
        if rules.graph_edge_truth(dict(row))["truth_status"] == "current":
            results.append(f"{row['src']}-{row['rel']}->{row['dst']} (来源声明，未经人工核实)")
            if len(results) >= limit:
                break
    return results


def memory_graph(connection, entity, *, limit=10, project=None, depth=1, current_facts_only=False,
                 approved_decision_sha256=()):
    if not 1 <= depth <= 3:
        raise ValueError("graph depth must be between 1 and 3")
    rules = _rules()
    review_records = rules.graph_review_records(connection)
    decisions = rules.graph_review_records(connection, "graph-decisions")
    remaining = max(limit, 0)
    results, frontier, visited_entities, visited_edges = [], {entity}, {entity}, set()
    for hop in range(1, depth + 1):
        if not frontier or not remaining:
            break
        project_clause = " AND e.project=%s" if project else ""
        params = [sorted(frontier), sorted(frontier), *([project] if project else [])]
        rows = connection.execute("SELECT g.*,e.content FROM memory.mem_edges g LEFT JOIN memory.mem_entries e ON e.id=g.entry_id "
                                  "WHERE (g.src=ANY(%s) OR g.dst=ANY(%s))" + project_clause + " ORDER BY g.id", params).fetchall()
        next_frontier = set()
        for row in rows:
            if row["id"] in visited_edges:
                continue
            visited_edges.add(row["id"])
            edge = dict(row)
            truth = rules.graph_edge_truth(edge, decisions=decisions, approved_digests=approved_decision_sha256)
            if current_facts_only and truth["truth_status"] != "current":
                continue
            result = {key: row[key] for key in ("id", "src", "rel", "dst", "confidence", "extracted_by", "entry_id")}
            result.update(truth, hop=hop)
            review = next((candidate for candidate in review_records
                if candidate.get("schema") == "sulde-graph-correction-candidate-v1" and isinstance(candidate.get("edge"), dict)
                and rules.graph_digest(rules.edge_identity(candidate["edge"])) == rules.graph_digest(rules.edge_identity(edge))
                and candidate.get("source_sha256") == rules.graph_digest(row["content"])
                and candidate.get("decision") == "pending_human_review" and candidate.get("applied") is False), None)
            if review is not None:
                result["review_candidate"] = review
            hint = rules.source_review_hint(row["src"], row["rel"], row["dst"], row["content"])
            if hint:
                result["review_hint"] = hint
            decision = rules.verified_graph_decision(edge, decisions, approved_decision_sha256)
            if decision:
                result["review_decision"] = decision
            results.append(result)
            remaining -= 1
            for endpoint in (str(row["src"]), str(row["dst"])):
                if endpoint not in visited_entities:
                    visited_entities.add(endpoint)
                    next_frontier.add(endpoint)
            if not remaining:
                break
        frontier = next_frontier
    return results


def recent_memory(connection, *, limit=10, project=None, role=None):
    clauses, params = [], []
    for key, value in (("project", project), ("role", role)):
        if value:
            clauses.append(key + "=%s")
            params.append(value)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = connection.execute("SELECT id,ts,role,substr(content,1,500) AS content FROM memory.mem_entries" + where +
                              " ORDER BY ts DESC,id DESC LIMIT %s", [*params, max(limit, 0)]).fetchall()
    return [dict(row) for row in rows]
