#!/usr/bin/env python3
"""Build or incrementally refresh the local T1.5 knowledge index."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from pathlib import Path

import jieba
import numpy as np
try:
    from fastembed import TextEmbedding
except ImportError:
    TextEmbedding = None

if __package__:
    from .common import (
        DEFAULT_WEIGHTS,
        MODEL_NAME,
        SCHEMA_VERSION,
        Chunk,
        Document,
        chunks_for,
        configure_utf8_stdio,
        connect,
        corpus_fingerprint,
        create_schema,
        db_path,
        git_head,
        repo_root,
        tracked_documents,
    )
    from . import document_store as store, storage
else:
    from common import (
        DEFAULT_WEIGHTS,
        MODEL_NAME,
        SCHEMA_VERSION,
        Chunk,
        Document,
        chunks_for,
        configure_utf8_stdio,
        connect,
        corpus_fingerprint,
        create_schema,
        db_path,
        git_head,
        repo_root,
        tracked_documents,
    )
    import document_store as store
    import storage



def segmented(text: str) -> str:
    return " ".join(token.strip() for token in jieba.cut_for_search(text) if token.strip())


def delete_path(connection: sqlite3.Connection, source_path: str) -> None:
    rows = connection.execute(
        "SELECT rowid, chunk_id FROM chunks WHERE source_path = ?", (source_path,)
    ).fetchall()
    for row in rows:
        connection.execute("DELETE FROM chunks_fts WHERE rowid = ?", (row["rowid"],))
        connection.execute("DELETE FROM vectors WHERE chunk_id = ?", (row["chunk_id"],))
    connection.execute("DELETE FROM chunks WHERE source_path = ?", (source_path,))


def insert_chunks(
    connection: sqlite3.Connection, chunks: list[Chunk], embeddings: list[np.ndarray]
) -> None:
    for chunk, embedding in zip(chunks, embeddings):
        cursor = connection.execute(
            """
            INSERT INTO chunks(
                chunk_id, doc_id, title, section, role, container, platform,
                problem_type, evidence_status, source_path, text
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chunk.chunk_id,
                chunk.doc_id,
                chunk.title,
                chunk.section,
                chunk.role,
                chunk.container,
                chunk.platform,
                chunk.problem_type,
                chunk.evidence_status,
                chunk.source_path,
                chunk.text,
            ),
        )
        connection.execute(
            "INSERT INTO chunks_fts(rowid, seg_text) VALUES (?, ?)",
            (cursor.lastrowid, segmented(chunk.text)),
        )
        vector = np.asarray(embedding, dtype=np.float32)
        connection.execute(
            "INSERT INTO vectors(chunk_id, dim, emb) VALUES (?, ?, ?)",
            (chunk.chunk_id, int(vector.size), vector.tobytes()),
        )


def rebuild_edges(
    connection: sqlite3.Connection, documents: list[Document]
) -> tuple[int, int]:
    """Rebuild deterministic frontmatter edges and count dangling targets."""
    known_doc_ids = {document.doc_id for document in documents}
    edges: set[tuple[str, str, str]] = set()
    missing = 0
    for document in documents:
        for target in document.related:
            if target not in known_doc_ids:
                missing += 1
                continue
            edges.add((document.doc_id, target, "related"))
    connection.execute("DELETE FROM edges")
    connection.executemany(
        "INSERT INTO edges(src_doc_id, dst_doc_id, rel) VALUES (?, ?, ?)",
        sorted(edges),
    )
    return len(edges), missing


def build_index(root: Path, *, payload: object = None, path: Path | None = None,
                full: bool = False, dry_run: bool = False,
                require_existing: bool = False, op_key: str | None = None,
                work_binding: dict | None = None) -> dict:
    """Shared CLI/MCP transaction; never print, retry, or infer authorization.

    MCP uses require_existing: no package seeding, schema migration, directory
    creation, or caller-selected database. The service supplies its own path.
    """
    path = (path if path is not None else db_path()).resolve()
    target = storage.resolve(path.parent)
    if target.backend == "postgres":
        if __package__:
            from . import pg_store
        else:
            import pg_store
        if payload is None:
            raise store.StoreError("PostgreSQL rebuild requires explicit import or migration; no package seeding")
        return pg_store.ingest(root, payload, target=target, dry_run=dry_run, op_key=op_key,
                               work_binding=work_binding, embedding_factory=TextEmbedding)
    package_hash = store.import_digest(payload) if op_key else None
    if op_key and not dry_run:
        old = store.op_status(path, op_key)
        if old["state"] == "committed":
            if old["import_digest"] != package_hash:
                raise store.StoreError("operation identity reused with different content")
            return {**old["result"], "already_committed": True, "applied_this_call": False}

    if dry_run:
        connection = connect(Path(":memory:"))
    elif require_existing:
        connection = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = connect(path)
    try:
        if dry_run and (require_existing or path.exists()):
            source = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            try:
                source.backup(connection)
            finally:
                source.close()
        return _build_index(connection, root.resolve(), path, payload=payload,
                            full=full, dry_run=dry_run, require_existing=require_existing,
                            op_key=op_key, package_hash=package_hash, work_binding=work_binding)
    except Exception:
        connection.rollback()
        if op_key and not dry_run:
            previous = store.op_from_connection(connection, op_key)
            if previous["state"] == "committed":
                if previous["import_digest"] != package_hash:
                    raise store.StoreError("operation identity reused with different content")
                return {**previous["result"], "already_committed": True, "applied_this_call": False}
        raise
    finally:
        connection.close()


def _build_index(connection: sqlite3.Connection, root: Path, path: Path, *,
                 payload: object, full: bool, dry_run: bool, require_existing: bool,
                 op_key=None, package_hash=None, work_binding=None) -> dict:
    started = time.monotonic()
    if require_existing:
        if not store.migrated(connection):
            raise store.StoreError("knowledge database needs explicit initialization/migration")
        schema = connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if schema is None or schema[0] != SCHEMA_VERSION:
            raise store.StoreError("knowledge index needs explicit schema rebuild")
        is_migrated = True
    else:
        create_schema(connection)
        # Check before CREATE IF NOT EXISTS can conceal a missing authoritative table.
        is_migrated = store.migrated(connection)
        store.create_store(connection)
    connection.execute("BEGIN")
    expected_version = store.version(connection)
    existing = store.load(connection)
    previous = dict(connection.execute("SELECT path, sha256 FROM manifest"))
    indexed_paths = {row[0] for row in connection.execute("SELECT DISTINCT source_path FROM chunks")}
    if not indexed_paths.issubset(previous):
        raise store.StoreError("indexed knowledge is missing source manifest entries")
    old_head = connection.execute("SELECT value FROM meta WHERE key='git_head'").fetchone()
    source_head = old_head[0] if old_head else ""
    old_fingerprint = connection.execute("SELECT value FROM meta WHERE key='corpus_fingerprint'").fetchone()
    source_fingerprint = old_fingerprint[0] if old_fingerprint else ""
    package_diagnostic = ""
    try:
        package = []
        if not require_existing:
            source_head = git_head(root) or ""
            source_fingerprint = corpus_fingerprint(root)
            package = [store.original(relative.as_posix(), (root / relative).read_text(encoding="utf-8"),
                                      "package-seed", "package:" + (source_head or source_fingerprint))
                       for relative in tracked_documents(root)]
    except (OSError, UnicodeError, ValueError) as error:
        if not is_migrated:
            raise  # Initial migration still requires every hash-exact original.
        package = []  # A migrated database does not depend on package originals.
        package_diagnostic = "package comparison unavailable: " + type(error).__name__
    originals, conflicts = store.seed(existing, package, previous, migrated=is_migrated)
    imported = []
    if payload is not None:
        originals = store.apply_import(originals, payload)
        by_path = {item.document.path.as_posix(): item for item in originals.values()}
        for entry in payload["documents"]:
            item = by_path[entry["source_path"]]
            doc = item.document
            old = existing.get(doc.doc_id)
            action = "inserted" if old is None else (
                "unchanged" if old.document.sha256 == doc.sha256 else "updated")
            imported.append({"doc_id": doc.doc_id, "source_path": doc.path.as_posix(),
                             "sha256": doc.sha256, "revision": item.revision, "action": action})
    documents = [item.document for item in originals.values()]
    current = {document.path.as_posix(): document for document in documents}
    if set(previous) - set(current):
        raise store.StoreError("rebuild would delete authoritative knowledge")
    previous_schema_row = connection.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()
    schema_changed = (
        previous_schema_row is None or previous_schema_row["value"] != SCHEMA_VERSION
    )
    has_existing_chunks = connection.execute(
        "SELECT 1 FROM chunks LIMIT 1"
    ).fetchone() is not None

    # Existing v2 chunks must be regenerated into semantic v3 roles even when
    # source hashes did not change.  A newly initialized/empty database has no
    # stale chunks to migrate, so a missing meta row alone must not force model
    # loading (bootstrap and diagnostics legitimately preseed only a manifest).
    force_full = full or (schema_changed and has_existing_chunks)
    if force_full:
        changed_paths = sorted(current)
        deleted_paths = []  # --full resets derived indexes, never knowledge documents.
    else:
        changed_paths = sorted(
            path for path, document in current.items() if previous.get(path) != document.sha256
        )
        deleted_paths = sorted(set(previous) - set(current))
    connection.rollback()  # Release the read snapshot before expensive embeddings.
    plan = {"database": str(path), "documents": len(documents),
            "changed_paths": changed_paths, "deleted_paths": deleted_paths,
            "retained_package_conflicts": conflicts, "knowledge_revision": expected_version,
            "package_diagnostic": package_diagnostic, "dry_run": dry_run,
            "imports": imported,
            "counts": {action: sum(row["action"] == action for row in imported)
                       for action in ("inserted", "updated", "unchanged")}}
    if deleted_paths and not force_full:
        raise store.StoreError("rebuild would delete authoritative knowledge")
    if dry_run:
        return {**plan, "commit_status": "not_started"}

    pending_chunks: list[Chunk] = []
    for source_path in changed_paths:
        pending_chunks.extend(chunks_for(current[source_path]))

    embeddings: list[np.ndarray] = []
    if pending_chunks:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        cache = path.parent / "fastembed_cache"
        if TextEmbedding is None:
            raise store.StoreError("local embedding runtime unavailable; no automatic download")
        model = TextEmbedding(model_name=MODEL_NAME, cache_dir=str(cache), local_files_only=True)
        embeddings = list(model.embed([chunk.text for chunk in pending_chunks]))
    if len(embeddings) != len(pending_chunks):
        raise store.StoreError("embedding count does not match planned chunks")
    if any(np.asarray(v).ndim != 1 or not np.asarray(v).size or not np.isfinite(v).all() for v in embeddings):
        raise store.StoreError("invalid embedding")
    dimensions = {np.asarray(v).size for v in embeddings}
    if not force_full:
        dimensions.update(row[0] for row in connection.execute("SELECT DISTINCT dim FROM vectors"))
    if len(dimensions) > 1:
        raise store.StoreError("mixed embedding dimensions")

    # Prepare result material before COMMIT; no fallible parsing after a write.
    chunk_count = sum(len(chunks_for(doc)) for doc in documents)
    try:
        connection.execute("BEGIN IMMEDIATE")
        if op_key:
            store.ensure_operations(connection)
            prior = store.op_from_connection(connection, op_key)
            if prior["state"] == "committed":
                if prior["import_digest"] != package_hash:
                    raise store.StoreError("operation identity reused with different content")
                connection.rollback()
                return {**prior["result"], "already_committed": True, "applied_this_call": False}
        store.check_reservations(connection, set(originals)-set(existing), work_binding)
        new_version = store.persist(connection, expected_version, originals)
        if force_full:
            connection.execute("DELETE FROM chunks_fts")
            connection.execute("DELETE FROM vectors")
            connection.execute("DELETE FROM chunks")
            connection.execute("DELETE FROM manifest")
        else:
            for source_path in deleted_paths:
                delete_path(connection, source_path)
                connection.execute("DELETE FROM manifest WHERE path = ?", (source_path,))
            for source_path in changed_paths:
                delete_path(connection, source_path)
        insert_chunks(connection, pending_chunks, embeddings)
        for source_path in changed_paths:
            connection.execute(
                "INSERT OR REPLACE INTO manifest(path, sha256) VALUES (?, ?)",
                (source_path, current[source_path].sha256),
            )
        edge_count, missing_related = rebuild_edges(connection, documents)
        metadata = {
            "git_head": source_head,
            "corpus_fingerprint": source_fingerprint,
            "model": MODEL_NAME,
            "schema_version": SCHEMA_VERSION,
            "weights": json.dumps(DEFAULT_WEIGHTS, sort_keys=True),
            "knowledge_fingerprint": store.fingerprint(originals),
            "knowledge_indexed_revision": str(new_version),
        }
        connection.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", metadata.items()
        )
        result = {**plan, "knowledge_revision": new_version, "commit_status": "committed",
                  "chunks": chunk_count, "edges": edge_count, "missing_related": missing_related,
                  "elapsed": time.monotonic() - started, "op_key": op_key,
                  "import_digest": package_hash, "already_committed": False, "applied_this_call": True}
        if op_key:
            connection.execute("INSERT INTO knowledge_operations VALUES (?,?,?,?)",
                               (op_key, package_hash, "committed", json.dumps(result, ensure_ascii=False)))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return result


def main() -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=repo_root())
    parser.add_argument("--full", action="store_true", help="rebuild derived indexes, retaining all originals")
    parser.add_argument("--ingest", type=Path, help="reviewed sulde-knowledge-import-v1 JSON; updates require old digest")
    parser.add_argument("--dry-run", action="store_true", help="validate inputs and print plan without modifying the target")
    parser.add_argument("--op-key", help="stable publication identity")
    args = parser.parse_args()
    payload = json.loads(args.ingest.read_text(encoding="utf-8")) if args.ingest else None
    if args.ingest and payload is None:
        raise store.StoreError("invalid knowledge import schema")
    result = build_index(args.repo_root, payload=payload, full=args.full, dry_run=args.dry_run, op_key=args.op_key)
    if args.dry_run or result.get("backend") == "postgres" or args.op_key:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    print(
        f"build complete: docs={result['documents']} chunks={result['chunks']} "
        f"changed={len(result['changed_paths'])} deleted={len(result['deleted_paths'])} "
        f"edges={result['edges']} missing_related={result['missing_related']} transaction_commit={result['database']} "
        f"retained_package_conflicts={len(result['retained_package_conflicts'])} knowledge_revision={result['knowledge_revision']} "
        f"package_diagnostic={result['package_diagnostic']!r} "
        f"elapsed={result['elapsed']:.2f}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
