"""PostgreSQL originals, publication and history; use the existing KB contract."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

if __package__:
    from . import storage, document_store as store, embedding_space
    from .common import MODEL_NAME, SCHEMA_VERSION, chunks_for
else:
    import storage
    import embedding_space
    import document_store as store
    from common import MODEL_NAME, SCHEMA_VERSION, chunks_for


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def import_digest(payload) -> str:
    return store.import_digest(payload)

def _op(connection, key):
    row = connection.execute("SELECT * FROM knowledge.operations WHERE op_key=%s", (key,)).fetchone()
    if not row:
        return {"state": "not_found", "op_key": key}
    result = json.loads(row["result_json"]) if row["result_json"] else None
    return {"state": row["state"], "op_key": key, "import_digest": row["import_digest"], "result": result}


def op_status(target, op_key: str) -> dict:
    connection = storage.connect_pg(target, readonly=True)
    try:
        return {"database": target.database(), **_op(connection, op_key)}
    finally:
        connection.close()


def _load(connection) -> dict:
    originals = {}
    for row in connection.execute("SELECT * FROM knowledge.knowledge_documents ORDER BY doc_id"):
        item = store.original(row["source_path"], row["content"], row["origin"], row["source_ref"], row["revision"])
        if item.document.sha256 != row["sha256"] or item.document.doc_id != row["doc_id"]:
            raise store.StoreError("knowledge original identity/digest mismatch")
        originals[row["doc_id"]] = item
    return originals


def read_snapshot(target=None):
    connection = storage.connect_pg(target, readonly=True)
    try:
        # One consistent read transaction, including originals and its version.
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        version = int(connection.execute("SELECT value FROM knowledge.meta WHERE key='knowledge_revision'").fetchone()["value"])
        return version, _load(connection)
    finally:
        connection.close()


def read_document(target, doc_id: str, revision: int | None = None) -> dict:
    if revision is not None and (type(revision) is not int or revision < 1):
        raise store.StoreError("invalid document revision")
    connection = storage.connect_pg(target, readonly=True)
    try:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        current = connection.execute("SELECT * FROM knowledge.knowledge_documents WHERE doc_id=%s", (doc_id,)).fetchone()
        if not current:
            raise store.StoreError("knowledge document not found")
        row = current if revision is None else connection.execute(
            "SELECT * FROM knowledge.knowledge_revisions WHERE doc_id=%s AND revision=%s", (doc_id, revision)).fetchone()
        if not row:
            raise store.StoreError("knowledge revision not found")
        item = store.original(row["source_path"], row["content"], row["origin"], row["source_ref"], row["revision"])
        if item.document.sha256 != row["sha256"]:
            raise store.StoreError("knowledge revision digest mismatch")
        return {"doc_id": doc_id, "title": item.document.title, "container": item.document.container,
                "platform": item.document.platform, "source_path": row["source_path"],
                "content": row["content"], "sha256": row["sha256"], "revision": row["revision"],
                "source_ref": row["source_ref"], "current_revision": current["revision"],
                "is_current": row["revision"] == current["revision"], "authority": "knowledge_database",
                **target.describe()}
    finally:
        connection.close()


def prepare_publication(target, *, work_key: str, qualification: dict, revision: int = 1,
                        owner: str | None = None) -> dict:
    if not work_key or len(work_key) > 256 or type(revision) is not int or revision < 1:
        raise store.StoreError("invalid publication identity")
    if qualification.get("status") != "qualified":
        raise store.StoreError("publication requires qualified source review")
    qhash = digest(qualification)
    owner = owner or uuid.uuid4().hex
    connection = storage.connect_pg(target)
    try:
        with connection.transaction():
            connection.execute("INSERT INTO curation.publish_jobs(work_key,qualification_revision,qualification_sha256,owner) "
                               "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING", (work_key, revision, qhash, owner))
            row = connection.execute("SELECT * FROM curation.publish_jobs WHERE work_key=%s FOR UPDATE", (work_key,)).fetchone()
            if row["qualification_revision"] != revision or row["qualification_sha256"] != qhash:
                raise store.StoreError("qualification revision conflict")
            if row["status"] == "cancelled":
                raise store.StoreError("publication was explicitly cancelled")
            if row["status"] != "committed":
                if row["owner"] != owner and row["lease_until"] > datetime.now(timezone.utc):
                    raise store.StoreError("publication is owned by an active worker")
                connection.execute("UPDATE curation.publish_jobs SET owner=%s,lease_until=now()+interval '5 minutes' WHERE work_key=%s", (owner, work_key))
            return {"work_key": work_key, "qualification_revision": revision,
                    "qualification_sha256": qhash, "owner": owner}
    finally:
        connection.close()


def _check_binding(connection, binding):
    if binding is None:
        return
    row = connection.execute("SELECT * FROM curation.publish_jobs WHERE work_key=%s FOR UPDATE", (binding.get("work_key"),)).fetchone()
    if not row or row["status"] != "qualified" or row["lease_until"] <= datetime.now(timezone.utc):
        raise store.StoreError("publication qualification unavailable or expired")
    if any(row[k] != binding.get(k) for k in ("owner", "qualification_revision", "qualification_sha256")):
        raise store.StoreError("stale publication worker or qualification revision")


def reserve_number(target, reservation_key: str, draft_digest: str) -> str:
    connection = storage.connect_pg(target)
    try:
        with connection.transaction():
            connection.execute("SELECT pg_advisory_xact_lock(713047181)")
            old = connection.execute("SELECT * FROM knowledge.reservations WHERE reservation_key=%s", (reservation_key,)).fetchone()
            if old:
                if old["draft_digest"] != draft_digest:
                    raise store.StoreError("reservation identity reused with different content")
                return old["doc_id"]
            existing = [int(r["doc_id"][3:]) for r in connection.execute(
                "SELECT doc_id FROM knowledge.knowledge_documents WHERE doc_id ~ '^ap-[0-9]+$' UNION SELECT doc_id FROM knowledge.reservations")]
            while True:
                number = connection.execute("SELECT nextval('knowledge.anti_pattern_number') AS number").fetchone()["number"]
                if number > max(existing, default=0):
                    break
                connection.execute("SELECT setval('knowledge.anti_pattern_number',%s)", (max(existing),))
            identity = f"ap-{number:04d}"
            connection.execute("INSERT INTO knowledge.reservations VALUES (%s,%s,%s,now())", (reservation_key, draft_digest, identity))
            return identity
    finally:
        connection.close()


def ingest(root: Path, payload, *, target=None, dry_run=False, op_key=None,
           work_binding=None, embedding_model=None, embedding_factory=None,
           failpoint=None) -> dict:
    import numpy as np
    target = target or storage.resolve()
    package_hash = import_digest(payload)
    if op_key is not None and (not isinstance(op_key, str) or not 1 <= len(op_key) <= 128):
        raise store.StoreError("invalid operation identity")
    connection = storage.connect_pg(target)
    try:
        if op_key:
            previous = _op(connection, op_key)
            if previous["state"] == "committed":
                if previous["import_digest"] != package_hash:
                    raise store.StoreError("operation identity reused with different content")
                return {**previous["result"], "already_committed": True, "applied_this_call": False}
        expected_version = int(connection.execute("SELECT value FROM knowledge.meta WHERE key='knowledge_revision'").fetchone()["value"])
        existing = _load(connection)
        try:
            originals = store.apply_import(existing, payload)
        except store.StoreError:
            # The preflight read may race a complete publication and a later
            # legal revision. A historical receipt outranks today's old CAS.
            connection.rollback()
            previous = _op(connection, op_key) if op_key else {"state": "not_found"}
            if previous["state"] == "committed":
                if previous["import_digest"] != package_hash:
                    raise store.StoreError("operation identity reused with different content")
                return {**previous["result"], "already_committed": True, "applied_this_call": False}
            raise
        wanted = [store.original(e["source_path"], e["content"], "curated", e["source_ref"]).document.doc_id for e in payload["documents"]]
        changed = [key for key in wanted if key not in existing or existing[key].document.sha256 != originals[key].document.sha256]
        counts = {"inserted": sum(key not in existing for key in changed),
                  "updated": sum(key in existing for key in changed), "unchanged": len(wanted)-len(changed)}
        plan = {**target.describe(), "schema": "sulde-kb-ingest-result-v1", "counts": counts,
                "documents": [{"doc_id": key, "sha256": originals[key].document.sha256,
                               "revision": originals[key].revision,
                               "action": "unchanged" if key not in changed else "updated" if key in existing else "inserted"}
                              for key in wanted], "dry_run": dry_run, "op_key": op_key,
                "knowledge_revision": expected_version + bool(changed)}
        connection.rollback()  # End only this function's preparation snapshot.
        if dry_run:
            return {**plan, "knowledge_revision": expected_version, "commit_status": "not_started"}
        pending = [(key, chunk) for key in changed for chunk in chunks_for(originals[key].document)]
        vectors = []
        model_id = "unknown"
        if pending:
            if embedding_model is None:
                if embedding_factory is not None:
                    embedding_model = embedding_factory(model_name=MODEL_NAME, cache_dir=str(target.home / "fastembed_cache"), local_files_only=True)
                else:
                    if __package__:
                        from .memory import _model
                    else:
                        from memory import _model
                    embedding_model = _model()
            model_id = embedding_space.identity(embedding_model)
            vectors = [np.asarray(v, dtype=np.float32) for v in embedding_model.embed([c.text for _, c in pending])]
            if len(vectors) != len(pending) or any(v.ndim != 1 or not v.size or not np.isfinite(v).all() for v in vectors):
                raise store.StoreError("invalid embedding result")
            if len({v.size for v in vectors}) != 1:
                raise store.StoreError("mixed embedding dimensions")
        with connection.transaction():
            if op_key:
                connection.execute("INSERT INTO knowledge.operations(op_key,import_digest,state) VALUES (%s,%s,'prepared') ON CONFLICT DO NOTHING", (op_key, package_hash))
                current_op = connection.execute("SELECT * FROM knowledge.operations WHERE op_key=%s FOR UPDATE", (op_key,)).fetchone()
                if current_op["import_digest"] != package_hash:
                    raise store.StoreError("operation identity reused with different content")
                if current_op["state"] == "committed":
                    return {**json.loads(current_op["result_json"]), "already_committed": True, "applied_this_call": False}
            _check_binding(connection, work_binding)
            current_version = int(connection.execute("SELECT value FROM knowledge.meta WHERE key='knowledge_revision' FOR UPDATE").fetchone()["value"])
            if current_version != expected_version:
                raise store.StoreError("knowledge changed concurrently; re-read before semantic merge")
            active_spaces = {r["model_id"] for r in connection.execute("SELECT DISTINCT model_id FROM knowledge.vectors")}
            if vectors and active_spaces and active_spaces != {model_id}:
                raise store.StoreError("embedding model identity differs from active store; use explicit index rebuild")
            previous_dimensions = {r["dim"] for r in connection.execute("SELECT DISTINCT dim FROM knowledge.vectors")}
            if vectors and previous_dimensions and previous_dimensions != {vectors[0].size}:
                raise store.StoreError("embedding space dimension differs from active store")
            reservations=(work_binding or {}).get("reservations",{})
            for identity in set(originals)-set(existing):
                row=connection.execute("SELECT * FROM knowledge.reservations WHERE doc_id=%s",(identity,)).fetchone()
                if row and reservations.get(identity)!={"reservation_key":row["reservation_key"],"draft_digest":row["draft_digest"]}:
                    raise store.StoreError("document identity reserved by another publication")
            now = datetime.now(timezone.utc).isoformat()
            for key in changed:
                item = originals[key]
                vals = (key, item.revision, item.document.path.as_posix(), item.document.sha256,
                        item.content, item.origin, item.source_ref, now)
                connection.execute("INSERT INTO knowledge.knowledge_revisions VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", vals)
                connection.execute("INSERT INTO knowledge.knowledge_documents(doc_id,revision,source_path,sha256,content,origin,source_ref,updated_at) "
                                   "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(doc_id) DO UPDATE SET "
                                   "revision=excluded.revision,sha256=excluded.sha256,content=excluded.content,origin=excluded.origin,source_ref=excluded.source_ref,updated_at=excluded.updated_at", vals)
                connection.execute("DELETE FROM knowledge.chunks WHERE doc_id=%s", (key,))
                connection.execute("INSERT INTO knowledge.manifest VALUES (%s,%s) ON CONFLICT(path) DO UPDATE SET sha256=excluded.sha256", (item.document.path.as_posix(), item.document.sha256))
            for (_, chunk), vector in zip(pending, vectors):
                if __package__:
                    from .memory import segmented
                else:
                    from memory import segmented
                text = segmented(chunk.text)
                connection.execute("INSERT INTO knowledge.chunks VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,to_tsvector('simple',%s))",
                                   (chunk.chunk_id, chunk.doc_id, chunk.title, chunk.section, chunk.role, chunk.container,
                                    chunk.platform, chunk.problem_type, chunk.evidence_status, chunk.source_path, chunk.text, text, text))
                connection.execute("INSERT INTO knowledge.vectors VALUES (%s,%s,%s,%s::vector,%s,%s)",
                                   (chunk.chunk_id, int(vector.size), vector.tobytes(), json.dumps(vector.tolist()) if model_id != "unknown" else None, model_id, originals[chunk.doc_id].document.sha256))
            if failpoint:
                failpoint(connection)
            connection.execute("DELETE FROM knowledge.edges")
            for key, original in originals.items():
                for other in original.document.related:
                    if other in originals:
                        connection.execute("INSERT INTO knowledge.edges VALUES (%s,%s,'related')", (key, other))
            metadata = {"knowledge_revision": str(plan["knowledge_revision"]), "schema_version": SCHEMA_VERSION,
                        "model": MODEL_NAME, "knowledge_fingerprint": store.fingerprint(originals),
                        "knowledge_indexed_revision": str(plan["knowledge_revision"])}
            if pending:
                metadata["embedding_space"] = model_id
            for key, value in metadata.items():
                connection.execute("INSERT INTO knowledge.meta VALUES (%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            result = {**plan, "commit_status": "committed", "already_committed": False, "applied_this_call": True,
                      "import_digest": package_hash, "retained_package_conflicts": [], "missing_related": 0}
            if op_key:
                connection.execute("UPDATE knowledge.operations SET state='committed',result_json=%s WHERE op_key=%s", (json.dumps(result, ensure_ascii=False), op_key))
            if work_binding:
                connection.execute("UPDATE curation.publish_jobs SET status='committed',result_json=%s WHERE work_key=%s",
                                   (json.dumps(result, ensure_ascii=False), work_binding["work_key"]))
        return result
    finally:
        connection.close()


def verify_import(target, payload):
    connection = storage.connect_pg(target, readonly=True)
    try:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        originals = _load(connection)
        desired = store.apply_import(originals, payload)
        paths = {entry["source_path"] for entry in payload["documents"]}
        rows, index_ok = [], True
        for key, item in desired.items():
            if item.document.path.as_posix() not in paths:
                continue
            current = originals.get(key)
            history = connection.execute("SELECT * FROM knowledge.knowledge_revisions WHERE doc_id=%s AND revision=%s", (key, current.revision)).fetchone() if current else None
            ok = (current is not None and current.document.sha256 == item.document.sha256 and history is not None
                  and history["sha256"] == item.document.sha256 and history["content"] == item.content)
            rows.append({"doc_id": key, "sha256": item.document.sha256, "revision": current.revision if ok else None,
                         "original": "verified" if ok else "not_imported"})
            actual = connection.execute("SELECT chunk_id,section,role,text,source_path FROM knowledge.chunks WHERE doc_id=%s ORDER BY chunk_id", (key,)).fetchall()
            expected = [{"chunk_id": c.chunk_id, "section": c.section, "role": c.role, "text": c.text, "source_path": c.source_path}
                        for c in sorted(chunks_for(item.document), key=lambda c: c.chunk_id)]
            manifest = connection.execute("SELECT sha256 FROM knowledge.manifest WHERE path=%s", (item.document.path.as_posix(),)).fetchone()
            index_ok = index_ok and bool(actual) and actual == expected and manifest is not None and manifest["sha256"] == item.document.sha256
            for c in actual:
                index_ok = index_ok and connection.execute("SELECT 1 FROM knowledge.vectors WHERE chunk_id=%s", (c["chunk_id"],)).fetchone() is not None
        metadata = {r["key"]: r["value"] for r in connection.execute("SELECT * FROM knowledge.meta")}
        index_ok = index_ok and metadata.get("knowledge_indexed_revision") == metadata.get("knowledge_revision") and metadata.get("knowledge_fingerprint") == store.fingerprint(originals)
        originals_ok = bool(rows) and all(r["original"] == "verified" for r in rows)
        return {"schema": "sulde-knowledge-import-result-v1", "documents": rows,
                "status": "complete" if originals_ok and index_ok else "index_incomplete" if originals_ok else "not_imported",
                "originals": "verified" if originals_ok else "not_imported", "index": "verified" if originals_ok and index_ok else "unverified",
                "index_scope": "revision_manifest_exact_chunks_vector_and_fts_presence_not_retrieval_quality",
                "knowledge_revision": int(metadata["knowledge_revision"]), "persisted": False,
                "knowledge_write_performed": False, "business_authority": False}
    finally:
        connection.close()


def search(query, *, target=None, limit=5, container=None, platform=None, purpose="recall", embedding_model=None):
    import numpy as np
    if __package__:
        from .search_contract import PURPOSE_ROLES, applicability_for, rerank_near_ties
        from .common import DEFAULT_WEIGHTS
        from .search import normalize
    else:
        from search_contract import PURPOSE_ROLES, applicability_for, rerank_near_ties
        from common import DEFAULT_WEIGHTS
        from search import normalize
    target = target or storage.resolve()
    connection = storage.connect_pg(target, readonly=True)
    try:
        where, params = [], []
        if container:
            where.append("c.container=%s"); params.append(container)
        if platform:
            where.append("c.platform IN (%s,'cross','none')"); params.append(platform)
        roles = PURPOSE_ROLES.get(purpose)
        if roles:
            where.append("(c.role=ANY(%s) AND (c.role!='general' OR c.evidence_status=''))"); params.append(list(roles))
        clause = " AND ".join(where) or "true"
        if __package__:
            from .memory import segmented, _model
        else:
            from memory import segmented, _model
        terms = " OR ".join('"'+word.replace('"', ' ')+'"' for word in segmented(query).split())
        lexical = {}
        if terms:
            lexical = {r["chunk_id"]: float(r["score"]) for r in connection.execute(
                f"SELECT c.chunk_id,ts_rank_cd(c.search,websearch_to_tsquery('simple',%s)) AS score FROM knowledge.chunks c "
                f"WHERE ({clause}) AND c.search@@websearch_to_tsquery('simple',%s) ORDER BY score DESC,c.chunk_id LIMIT 100", [terms, *params, terms])}
        model = embedding_model
        mode = "lexical_degraded"
        vector_rank = []
        if connection.execute("SELECT 1 FROM knowledge.vectors LIMIT 1").fetchone():
            try:
                model = model or _model()
                query_model_id = embedding_space.identity(model)
                if query_model_id == "unknown":
                    raise ValueError("embedding identity unavailable")
                vector = np.asarray(next(model.query_embed(query)), dtype=np.float32)
                vector_rank = connection.execute(
                    f"SELECT c.chunk_id,v.embedding <=> %s::vector AS distance FROM knowledge.vectors v "
                    f"JOIN knowledge.chunks c USING(chunk_id) JOIN knowledge.knowledge_documents d ON d.doc_id=c.doc_id WHERE ({clause}) AND v.model_id=%s AND v.dim=%s AND v.source_hash=d.sha256 "
                    "ORDER BY distance,c.chunk_id LIMIT 100", [json.dumps(vector.tolist()), *params, query_model_id, int(vector.size)]).fetchall()
                mode = "hybrid" if vector_rank else "lexical_degraded"
            except (FileNotFoundError, ImportError, ValueError):
                pass
        vector_scores = {r["chunk_id"]: 1-float(r["distance"]) for r in vector_rank if r["distance"] is not None}
        lexical_norm, vector_norm = normalize(lexical), normalize(vector_scores)
        weights = DEFAULT_WEIGHTS
        scores = {key: weights["bm25"]*lexical_norm.get(key,0)+weights["vector"]*vector_norm.get(key,0)
                  for key in set(lexical_norm)|set(vector_norm)}
        ranked = rerank_near_ties((key, value, vector_scores.get(key,-1)) for key,value in scores.items())
        out, seen = [], set()
        for key, score, hybrid_score, cosine in ranked:
            row = connection.execute("SELECT * FROM knowledge.chunks WHERE chunk_id=%s", (key,)).fetchone()
            if row["doc_id"] in seen:
                continue
            seen.add(row["doc_id"])
            out.append({"doc_id": row["doc_id"], "title": row["title"], "source_path": row["source_path"],
                        "container": row["container"], "platform": row["platform"], "role": row["role"],
                        "applicability": applicability_for(row["role"], row["evidence_status"]), "problem_type": row["problem_type"],
                        "evidence_status": row["evidence_status"] or "legacy", "score": round(score,6), "hybrid_score": round(hybrid_score,6),
                        "cosine": round(cosine,6), "excerpt": " ".join(row["text"].split())[:120], "tier": "T1.5", "retrieval_mode": mode})
            if len(out) >= max(0,limit):
                break
        return out
    finally:
        connection.close()


def related(target, doc_id, limit=10):
    connection = storage.connect_pg(target, readonly=True)
    try:
        return [dict(r) for r in connection.execute(
            "SELECT DISTINCT d.doc_id,c.title,d.source_path,e.rel,CASE WHEN e.src_doc_id=%s THEN 'out' ELSE 'in' END AS direction "
            "FROM knowledge.edges e JOIN knowledge.knowledge_documents d ON d.doc_id=CASE WHEN e.src_doc_id=%s THEN e.dst_doc_id ELSE e.src_doc_id END "
            "JOIN knowledge.chunks c ON c.doc_id=d.doc_id WHERE e.src_doc_id=%s OR e.dst_doc_id=%s ORDER BY d.doc_id LIMIT %s",
            (doc_id,doc_id,doc_id,doc_id,limit))]
    finally:
        connection.close()


# Domain adapters are separate from originals/publication transaction ownership.
if __package__:
    from .pg_memory import (add_memory, embed_memory, search_memory, annotate_memory,
                            memory_associations, memory_graph, recent_memory, verify_annotation_receipt)
else:
    from pg_memory import (add_memory, embed_memory, search_memory, annotate_memory,
                           memory_associations, memory_graph, recent_memory, verify_annotation_receipt)
