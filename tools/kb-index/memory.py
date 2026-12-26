#!/usr/bin/env python3
"""Raw-first local session memory storage, embedding, and hybrid retrieval."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
    from sulde.paths import kb_home
    from sulde.storage import routing as storage
except ImportError:
    if __package__:
        from . import storage as _storage_bootstrap  # noqa: F401
    else:
        import storage as _storage_bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
    from sulde.paths import kb_home
    from sulde.storage import routing as storage

_annotation = _load_runtime_module("scripts/kb/memory_annotation.py", name="memory_annotation")
normalize_annotation = _annotation.normalize
AnnotationConflict = _annotation.AnnotationConflict
CONFLICT_EXIT_CODE = _annotation.CONFLICT_EXIT_CODE


MODEL_NAME = "BAAI/bge-small-zh-v1.5"
RERANK_MODEL_NAME = "BAAI/bge-reranker-base"
RERANK_CANDIDATES = 20
MAX_CONTENT = 4000
DEFAULT_LIMIT = 5
_MODEL_CACHE: dict[str, Any] = {}
_RERANKER_CACHE: dict[str, Any] = {}
_prompt_noise = _load_runtime_module("hooks/lib/prompt_noise.py", name="prompt_noise")
noise_category = _prompt_noise.noise_category
is_noise_content = _prompt_noise.is_noise_content
_session_identity = _load_runtime_module("hooks/lib/session_identity.py", name="session_identity")
normalize_session_identity, normalize_source_host = _session_identity.normalize_session_identity, _session_identity.normalize_source_host
_memory_source = _load_runtime_module("hooks/lib/memory_source.py", name="memory_source")
_schema_upgrade = _load_module(Path(__file__).resolve().with_name("memory_schema_upgrade.py"), name="memory_schema_upgrade")


# Text heuristics and pending audits are evidence, never projection authority.
TRUTH_STATES = {"current", "goal", "planned", "not_ready", "counterfactual", "uncertain", "unsupported", "unverified"}
TRUTH_SCHEMA = "sulde-graph-truth-v1"


def graph_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def source_truth(src: str, rel: str, dst: str, content: str | None,
                 declared: str = "unverified") -> dict[str, Any]:
    status = declared if declared in TRUTH_STATES else "unverified"
    if content is None:
        status = "unverified"
    return {"truth_status": status, "verified_current": False,
            "truth_basis": "unverified" if status in {"unverified", "uncertain"} else "source_bound_declaration"}


def source_review_hint(src: str, rel: str, dst: str, content: str | None) -> dict[str, str] | None:
    """Inconclusive lexical hints only; absence of hints is not verification."""
    if content is None:
        return {"temporal_modal": "uncertain", "predicate_object": "uncertain",
                "reason": "source unavailable; inconclusive review hint"}
    modal = bool(re.search(
        r"\b(?:not[ _/-]?ready|planned|planning|proposed|proposal|will|goal|aim|target|should|if|would|counterfactual|may|might)\b|"
        r"未就绪|未完成|未实现|目标|愿景|计划|提案|假如|假设|如果|反事实|可能", content, re.I))
    # Potential causal truncation, without literal triple equality.
    causal_tail = rel in {"导致", "causes", "caused"} and bool(re.search(
        re.escape(dst) + r"\s*(?:在|未|没有|without\b|to run\b)", content, re.I))
    if not modal and not causal_tail:
        return None
    return {"temporal_modal": "uncertain" if modal else "supported",
            "predicate_object": "uncertain" if causal_tail else "supported",
            "reason": "inconclusive modality/predicate hint; no projection authority"}


def edge_identity(edge: dict[str, Any]) -> dict[str, Any]:
    return {key: edge.get(key) for key in
            ("id", "src", "rel", "dst", "entry_id", "extracted_by", "confidence", "ts", "truth_status", "truth_source_sha256")}


def correction_candidate(edge: dict[str, Any], truth: dict[str, Any]) -> dict[str, Any]:
    payload = {"schema": "sulde-graph-correction-candidate-v1", "edge": edge,
               "source_sha256": graph_digest(edge.get("content")),
               "assessment": truth, "decision": "pending_human_review", "applied": False}
    return {**payload, "candidate_sha256": graph_digest(payload)}


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="strict")


def memory_db_path() -> Path:
    return kb_home() / "memory.db"


def capture_enabled() -> bool:
    target = storage.resolve(kb_home())
    return target.backend == "postgres" or memory_db_path().is_file()


def _pg():
    if __package__:
        from . import pg_store
        return pg_store
    return _load_module(Path(__file__).resolve().with_name("pg_store.py"), name="pg_store")


def capture_offset(connection, path: str) -> int:
    pg = storage.is_postgres(connection)
    table, mark = ("memory.mem_capture_state", "%s") if pg else ("mem_capture_state", "?")
    row = connection.execute(f"SELECT byte_offset FROM {table} WHERE transcript_path={mark}", (path,)).fetchone()
    return int(row["byte_offset"]) if row else 0


def set_capture_offset(connection, path: str, offset: int) -> None:
    if type(offset) is not int or offset < 0:
        raise ValueError("invalid capture offset")
    pg = storage.is_postgres(connection)
    table, mark = ("memory.mem_capture_state", "%s") if pg else ("mem_capture_state", "?")
    connection.execute(f"INSERT INTO {table}(transcript_path,byte_offset) VALUES ({mark},{mark}) "
                       "ON CONFLICT(transcript_path) DO UPDATE SET byte_offset=excluded.byte_offset", (path, offset))


def entries_by_id(connection, ids) -> list:
    values = sorted(set(int(value) for value in ids))
    if not values:
        return []
    if len(values) > 1000:
        raise ValueError("entry readback is bounded to 1000 identities")
    pg = storage.is_postgres(connection)
    table, mark = ("memory.mem_entries", "%s") if pg else ("mem_entries", "?")
    return connection.execute(f"SELECT * FROM {table} WHERE id IN ({','.join([mark] * len(values))}) ORDER BY id", values).fetchall()


def entry_source(connection, entry_id: int) -> dict | None:
    pg = storage.is_postgres(connection)
    table, mark = ("memory.mem_entry_sources", "%s") if pg else ("mem_entry_sources", "?")
    row = connection.execute(f"SELECT source_json FROM {table} WHERE entry_id={mark}", (entry_id,)).fetchone()
    return json.loads(row["source_json"]) if row else None


@contextmanager
def embedding_actor_lock():
    """Admit one model-loading embed writer across Hook and scheduler callers."""
    lock_path = kb_home() / "runtime" / "memory-embed.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            import fcntl

            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                acquired = False
        if acquired:
            os.ftruncate(descriptor, 0)
            os.write(descriptor, str(os.getpid()).encode("ascii"))
            os.fsync(descriptor)
        yield acquired
    finally:
        if acquired:
            if os.name == "nt":
                import msvcrt

                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def connect(
    path: Path | None = None, *, ensure_schema: bool = True
) -> sqlite3.Connection:
    target = storage.resolve(kb_home())
    if target.backend == "postgres":
        return storage.connect_pg(target)
    connection = sqlite3.connect(path or memory_db_path(), timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    if ensure_schema:
        _ensure_schema(connection)
    return connection


def connect_readonly(path: Path | None = None) -> sqlite3.Connection:
    """Never create a database, migrate a schema or modify a journal on recall."""
    selected = storage.resolve(kb_home())
    if selected.backend == "postgres":
        return storage.connect_pg(selected, readonly=True)
    target = (path or memory_db_path()).expanduser().resolve()
    connection = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=0.25)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def create_schema(connection: sqlite3.Connection) -> None:
    if storage.is_postgres(connection):
        return  # PostgreSQL initialization is explicit through storage.ensure_pg.
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS mem_entries(
            id INTEGER PRIMARY KEY,
            project TEXT NOT NULL,
            session_id TEXT NOT NULL,
            source_host TEXT NOT NULL DEFAULT 'unknown'
                CHECK(source_host IN ('claude', 'codex', 'agy', 'import', 'unknown')),
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            ts TEXT NOT NULL,
            embedded INTEGER DEFAULT 0,
            UNIQUE(session_id, content_hash)
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(seg_text);
        CREATE TABLE IF NOT EXISTS mem_vectors(
            id INTEGER PRIMARY KEY REFERENCES mem_entries(id) ON DELETE CASCADE,
            dim INTEGER NOT NULL,
            vector BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mem_capture_state(
            transcript_path TEXT PRIMARY KEY,
            byte_offset INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS mem_entry_sources(
            entry_id INTEGER PRIMARY KEY REFERENCES mem_entries(id),
            source_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mem_edges(
            id INTEGER PRIMARY KEY,
            src TEXT NOT NULL,
            rel TEXT NOT NULL,
            dst TEXT NOT NULL,
            entry_id INTEGER REFERENCES mem_entries(id) ON DELETE SET NULL,
            extracted_by TEXT NOT NULL,
            confidence REAL DEFAULT 1.0,
            ts TEXT NOT NULL,
            UNIQUE(src, rel, dst)
        );
        CREATE TABLE IF NOT EXISTS mem_entities(
            name TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            first_seen TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mem_annotation_receipts(
            request_sha256 TEXT PRIMARY KEY,
            request_json TEXT NOT NULL,
            result_json TEXT NOT NULL,
            ts TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS mem_entries_project ON mem_entries(project);
        CREATE INDEX IF NOT EXISTS mem_entries_session ON mem_entries(session_id, id DESC);
        CREATE INDEX IF NOT EXISTS mem_entries_pending ON mem_entries(embedded, id);
        CREATE INDEX IF NOT EXISTS mem_edges_src ON mem_edges(src, id);
        CREATE INDEX IF NOT EXISTS mem_edges_dst ON mem_edges(dst, id);
        CREATE INDEX IF NOT EXISTS mem_edges_entry ON mem_edges(entry_id, id);
        """
    )
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(mem_entries)")
    }
    if "source_host" not in columns:
        connection.execute(
            """ALTER TABLE mem_entries ADD COLUMN source_host TEXT NOT NULL
               DEFAULT 'unknown'
               CHECK(source_host IN ('claude', 'codex', 'agy', 'import', 'unknown'))"""
        )
    edge_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(mem_edges)")}
    if "truth_status" not in edge_columns:
        connection.execute("ALTER TABLE mem_edges ADD COLUMN truth_status TEXT NOT NULL "
                           "DEFAULT 'uncertain' CHECK(truth_status IN "
                           "('current','goal','planned','not_ready','counterfactual','uncertain','unsupported','unverified'))")
    if "truth_source_sha256" not in edge_columns:
        connection.execute("ALTER TABLE mem_edges ADD COLUMN truth_source_sha256 TEXT")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS mem_entries_source_host ON mem_entries(source_host, id)"
    )


def _ensure_schema(connection: sqlite3.Connection) -> None:
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mem_entries'"
    ).fetchone()
    columns = (
        {str(row[1]) for row in connection.execute("PRAGMA table_info(mem_entries)")}
        if table is not None
        else set()
    )
    index = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='mem_entries_source_host'"
    ).fetchone()
    edge_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(mem_edges)")}
    receipts = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mem_annotation_receipts'").fetchone()
    sources = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mem_entry_sources'").fetchone()
    if table is None or receipts is None or sources is None or "source_host" not in columns or index is None or not {"truth_status", "truth_source_sha256"}.issubset(edge_columns):
        create_schema(connection); connection.commit()
    _schema_upgrade.ensure_agy_source_host(connection)


def initialize(path: Path | None = None) -> Path:
    selected = storage.resolve(kb_home())
    if selected.backend == "postgres":
        storage.ensure_pg(selected)
        return selected.database("memory")
    target = path or memory_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    connection = connect(target)
    try:
        connection.commit()
    finally:
        connection.close()
    return target


def segmented(text: str) -> str:
    import jieba

    return " ".join(token.strip() for token in jieba.cut_for_search(text) if token.strip())


def capture_terms(text: str) -> str:
    """Cheap immediate lexical projection; the embed worker refines segmentation.

    Capture must not initialize a dictionary or model on a foreground Hook.
    ASCII/code symbols stay whole, CJK windows cover short query tokens.
    """
    terms = re.findall(r"[A-Za-z0-9_:.]+", text)
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        terms.extend(run[start:start+width] for width in range(1, min(4,len(run))+1)
                     for start in range(len(run)-width+1))
    return " ".join(dict.fromkeys(terms))


def segmented_query(query: str) -> str:
    import jieba

    tokens = [token.strip() for token in jieba.cut_for_search(query) if token.strip()]
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def add_entry(
    connection: sqlite3.Connection,
    *,
    project: str,
    session_id: str,
    source_host: str = "unknown",
    role: str,
    content: str,
    ts: str,
    dedupe_key: str | None = None,
    source: dict | None = None,
) -> int | None:
    """Append one raw entry and its pre-segmented FTS row; never embeds."""
    normalized = str(content).strip()[:MAX_CONTENT]
    canonical_session_id, canonical_source_host = normalize_session_identity(
        session_id, source_host
    )
    if not canonical_session_id:
        return None
    hash_input = normalized if dedupe_key is None else f"{dedupe_key}\0{normalized}"
    digest = hashlib.sha256(hash_input.encode("utf-8")).hexdigest()
    if storage.is_postgres(connection):
        return _pg().add_memory(connection, project=project or "unknown", session_id=canonical_session_id,
                                source_host=canonical_source_host, role=role, content=normalized,
                                content_hash=digest, ts=ts, source=source)
    encoded = json.dumps(source, ensure_ascii=False, sort_keys=True) if source is not None else None
    if encoded is not None and len(encoded.encode("utf-8")) > 16_384:
        raise ValueError("memory source exceeds metadata budget")
    cursor = connection.execute(
        """
        INSERT OR IGNORE INTO mem_entries(
            project, session_id, source_host, role, content, content_hash, ts, embedded
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
        """,
        (
            project or "unknown",
            canonical_session_id,
            canonical_source_host,
            role,
            normalized,
            digest,
            ts,
        ),
    )
    if cursor.rowcount != 1:
        return None
    entry_id = int(cursor.lastrowid)
    connection.execute("INSERT INTO mem_fts(rowid,seg_text) VALUES (?,?)", (entry_id, capture_terms(normalized)))
    if source is not None:
        connection.execute("INSERT INTO mem_entry_sources(entry_id,source_json) VALUES (?,?)",
                           (entry_id, encoded))
    return entry_id


def _resolve_embed_threads(raw: str | int | None = None) -> int:
    val: Any = os.environ.get("SULDE_EMBED_THREADS") if raw is None else raw
    n = val if type(val) is int else (int(val.strip()) if isinstance(val, str) and re.fullmatch(r"[+-]?[0-9]+", val.strip()) else 0)
    return max(1, min(n, 16)) if n > 0 else 2


def _model(*, allow_download: bool = False, threads: int | None = None):
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from fastembed import TextEmbedding
    # 模型缓存必须钉在持久目录——fastembed 默认落系统临时目录,会被定期清理蒸发
    cache = Path(os.environ.get("SULDE_EMBEDDING_CACHE", "") or (kb_home() / "fastembed_cache"))
    key = f"{MODEL_NAME}:{cache.resolve()}:{threads}"
    if key in _MODEL_CACHE:
        return _MODEL_CACHE[key]
    def _build(**kw: Any):
        if threads is not None:
            try:
                return TextEmbedding(**kw, threads=threads)
            except TypeError:
                pass
        return TextEmbedding(**kw)
    try:
        model = _build(model_name=MODEL_NAME, cache_dir=str(cache), local_files_only=True)
    except ValueError as error:
        if not allow_download:
            raise FileNotFoundError("offline embedding model unavailable") from error
        os.environ.pop("HF_HUB_OFFLINE", None)
        model = _build(model_name=MODEL_NAME, cache_dir=str(cache))
    _MODEL_CACHE[key] = model
    return model


def _reranker_model():
    """Load the predownloaded cross-encoder without blocking the search hot path."""
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    cache = kb_home() / "fastembed_cache"
    key = str(cache.resolve())
    if key in _RERANKER_CACHE:
        return _RERANKER_CACHE[key]
    # 兼容 fastembed 自有布局与 HF hub 布局(models--BAAI--bge-reranker-base)
    if not any(cache.glob("*bge-reranker*")):
        raise FileNotFoundError(f"reranker cache missing under: {cache}")
    model = TextCrossEncoder(
        model_name=RERANK_MODEL_NAME,
        cache_dir=str(cache),
        local_files_only=True,
    )
    _RERANKER_CACHE[key] = model
    return model


def _rerank_enabled() -> bool:
    return os.environ.get("SULDE_RERANK", "on").strip().lower() != "off"


def embed_pending(
    connection: sqlite3.Connection, *, limit: int | None = None,
    model: Any | None = None, threads: int | None = None,
) -> int:
    if model is None and threads is not None:
        os.environ.setdefault("OMP_NUM_THREADS", str(threads))
    if storage.is_postgres(connection):
        if __package__:
            from .embedding_space import identity
        else:
            identity = _load_module(Path(__file__).resolve().with_name("embedding_space.py"), name="embedding_space").identity
        selected = model or (_model(threads=threads) if threads is not None else _model())
        return _pg().embed_memory(connection, model=selected, limit=limit, model_id=identity(selected))
    import numpy as np
    sql = "SELECT id, content FROM mem_entries WHERE embedded = 0 ORDER BY id" + (" LIMIT ?" if limit is not None else "")
    rows = connection.execute(sql, [max(limit, 0)] if limit is not None else []).fetchall()
    if not rows:
        return 0
    embedding_model = model or (_model(threads=threads) if threads is not None else _model())
    embeddings = list(embedding_model.embed([row["content"] for row in rows]))
    prepared: list[tuple[int, str, int, bytes]] = []
    for row, embedding in zip(rows, embeddings):
        vector = np.asarray(embedding, dtype=np.float32)
        prepared.append((row["id"], segmented(row["content"]), int(vector.size), vector.tobytes()))
    ids = [(row_id,) for row_id, _, _, _ in prepared]
    with connection:
        connection.executemany("DELETE FROM mem_fts WHERE rowid = ?", ids)
        connection.executemany("INSERT INTO mem_fts(rowid, seg_text) VALUES (?, ?)", [(i, s) for i, s, _, _ in prepared])
        connection.executemany("INSERT OR REPLACE INTO mem_vectors(id, dim, vector) VALUES (?, ?, ?)", [(i, d, v) for i, _, d, v in prepared])
        connection.executemany("UPDATE mem_entries SET embedded = 1 WHERE id = ?", ids)
    return len(prepared)


def _normalize(scores: dict[int, float]) -> dict[int, float]:
    if not scores:
        return {}
    low, high = min(scores.values()), max(scores.values())
    if high - low <= 1e-12:
        return {key: 1.0 for key in scores}
    return {key: (value - low) / (high - low) for key, value in scores.items()}


def search_memory(
    query: str,
    *,
    project: str | None = None,
    limit: int = DEFAULT_LIMIT,
    session_id: str | None = None,
    exclude_recent: int = 5,
    connection: sqlite3.Connection | None = None,
    embed_pending_entries: bool = True,
    scope_projects: list[str] | None = None,
    current_scope: dict | None = None,
) -> list[dict[str, Any]]:
    """Optionally embed pending rows, then fuse BM25 and cosine scores 0.5/0.5."""
    session_id, session_host = normalize_session_identity(session_id)
    own_connection = connection is None
    db = connection or (connect() if embed_pending_entries else connect_readonly())
    try:
        if storage.is_postgres(db):
            if __package__:
                from .embedding_space import identity
            else:
                identity = _load_module(Path(__file__).resolve().with_name("embedding_space.py"), name="embedding_space").identity
            try:
                selected_model = _model()
                selected_identity = identity(selected_model)
            except (OSError, ImportError, ValueError):
                selected_model, selected_identity = None, "unknown"
            return _pg().search_memory(db, query, project=project, limit=limit, session_id=session_id,
                                       scope_projects=scope_projects, model=selected_model, model_id=selected_identity,
                                       embed_pending_entries=embed_pending_entries,
                                       current_scope=current_scope, exclude_recent=exclude_recent)
        # An empty store has no lexical or semantic candidates. Do not load or
        # download an embedding model just to return an empty result. A missing
        # or corrupt schema still raises; it is not treated as an empty store.
        if db.execute("SELECT 1 FROM mem_entries LIMIT 1").fetchone() is None:
            return []
        import numpy as np

        try:
            model = _model()
        except (FileNotFoundError, ImportError, ValueError) as error:
            model = None
            print(f"warning: lexical_degraded ({type(error).__name__})", file=sys.stderr)
        if embed_pending_entries and model is not None:
            embed_pending(db, model=model)
        if __package__:
            from . import memory_current
        else:
            memory_current = _load_module(Path(__file__).resolve().with_name("memory_current.py"), name="memory_current")
        try:
            excluded: set[int] = memory_current.exclusions(db, scope=current_scope)
        except (OSError, ValueError, TypeError, sqlite3.Error) as error:
            excluded = set()
            print(f"warning: currentness_degraded ({type(error).__name__})",file=sys.stderr)
        if session_id and exclude_recent > 0:
            predicate = "session_id = ?"
            parameters: list[Any] = [session_id]
            if session_host in _session_identity.HOSTS:
                native_id = session_id.split(":", 1)[1]
                predicate = "(session_id IN (?, ?) OR (session_id = ? AND source_host = ?))"
                parameters = [session_id, f"{session_host}_{native_id}", native_id, session_host]
            excluded.update({
                int(row["id"])
                for row in db.execute(
                    f"SELECT id FROM mem_entries WHERE {predicate} ORDER BY id DESC LIMIT ?",
                    [*parameters, exclude_recent],
                )
            })

        lexical: dict[int, float] = {}
        scope_clause, scope_parameters = "", []
        if scope_projects is not None:
            if not scope_projects or len(scope_projects) > 32 or any(not isinstance(p, str) or not p for p in scope_projects):
                raise ValueError("scope_projects must contain 1..32 project identities")
            scope_clause = " AND e.project IN (" + ",".join("?" for _ in scope_projects) + ")"
            scope_parameters = list(scope_projects)
        if excluded:
            scope_clause += " AND e.id NOT IN (" + ",".join("?" for _ in excluded) + ")"
            scope_parameters.extend(sorted(excluded))
        match_query = segmented_query(query)
        if match_query:
            rows = db.execute(
                f"""
                SELECT e.id, bm25(mem_fts) AS rank
                FROM mem_fts JOIN mem_entries e ON e.id = mem_fts.rowid
                WHERE mem_fts MATCH ? {scope_clause} ORDER BY rank LIMIT 100
                """,
                [match_query, *scope_parameters],
            ).fetchall()
            lexical = {
                int(row["id"]): -float(row["rank"])
                for row in rows
                if int(row["id"]) not in excluded
            }

        vector_rows = db.execute(
            "SELECT v.id, v.dim, v.vector FROM mem_vectors v JOIN mem_entries e ON e.id=v.id WHERE 1=1" + scope_clause,
            scope_parameters).fetchall()
        query_vector = np.asarray(next(model.query_embed(query)), dtype=np.float32) if model is not None else np.array([],dtype=np.float32)
        query_norm = float(np.linalg.norm(query_vector))
        vector_scores: dict[int, float] = {}
        for row in vector_rows if model is not None else []:
            entry_id = int(row["id"])
            if entry_id in excluded:
                continue
            vector = np.frombuffer(row["vector"], dtype=np.float32, count=row["dim"])
            denominator = query_norm * float(np.linalg.norm(vector))
            vector_scores[entry_id] = (
                float(np.dot(query_vector, vector) / denominator) if denominator else 0.0
            )

        lexical_norm = _normalize(lexical)
        vector_top = dict(
            sorted(vector_scores.items(), key=lambda item: item[1], reverse=True)[:100]
        )
        vector_norm = _normalize(vector_top)
        candidate_ids = set(lexical_norm) | set(vector_norm)
        rows_by_id: dict[int, sqlite3.Row] = {}
        if candidate_ids:
            placeholders = ",".join("?" for _ in candidate_ids)
            rows_by_id = {
                int(row["id"]): row
                for row in db.execute(
                    f"SELECT * FROM mem_entries WHERE id IN ({placeholders})",
                    list(candidate_ids),
                )
            }

        ranked: list[tuple[float, int, sqlite3.Row]] = []
        for entry_id in candidate_ids:
            row = rows_by_id.get(entry_id)
            if row is None:
                continue
            score = 0.5 * lexical_norm.get(entry_id, 0.0) + 0.5 * vector_norm.get(entry_id, 0.0)
            if row["role"] == "summary":
                score *= 1.2
            # Project affinity is a deterministic tie-break, preserving comparable scores.
            project_affinity = 1 if project and row["project"] == project else 0
            ranked.append((score, project_affinity, row))
        ranked.sort(key=lambda item: (item[0], item[1], int(item[2]["id"])), reverse=True)

        rerank_scores: dict[int, float] = {}
        if ranked and _rerank_enabled():
            candidates = ranked[:RERANK_CANDIDATES]
            try:
                reranker = _reranker_model()
                raw_scores = list(
                    reranker.rerank(query, [str(item[2]["content"]) for item in candidates])
                )
                if len(raw_scores) != len(candidates):
                    raise ValueError("reranker returned an unexpected score count")
                for raw_score, (_score, _affinity, row) in zip(raw_scores, candidates):
                    value = float(raw_score)
                    if not math.isfinite(value):
                        raise ValueError("reranker returned a non-finite score")
                    if row["role"] == "summary":
                        # Cross-encoder values are logits. Adding log(1.2) applies a
                        # 1.2x odds boost without reversing the intent for negative logits.
                        value += math.log(1.2)
                    rerank_scores[int(row["id"])] = value
                candidates.sort(
                    key=lambda item: (
                        rerank_scores[int(item[2]["id"])],
                        item[1],
                        item[0],
                        int(item[2]["id"]),
                    ),
                    reverse=True,
                )
                ranked = candidates + ranked[RERANK_CANDIDATES:]
            except Exception as error:
                rerank_scores.clear()
                print(
                    "warning: local reranker unavailable; using hybrid ranking "
                    f"({type(error).__name__})",
                    file=sys.stderr,
                )

        value_projection = _memory_source.recall_value
        ranked.sort(key=lambda item: value_projection(dict(item[2]))["weight"], reverse=True)
        results = []
        for score, _affinity, row in ranked[: max(limit, 0)]:
            recalled_session, recalled_host = normalize_session_identity(row["session_id"], row["source_host"])
            relation = "not_compared"
            if session_host in _session_identity.HOSTS and recalled_host in _session_identity.HOSTS:
                relation = "same_session" if recalled_session == session_id else "other_session"
            result = {
                "id": int(row["id"]),
                "project": row["project"],
                "session_id": row["session_id"],
                "source_host": row["source_host"],
                "role": row["role"],
                "content": row["content"],
                "ts": row["ts"],
                "score": round(float(score), 6),
                "evidence_status": "historical_statement",
                "session_relation": relation,
                # 裸余弦是绝对证据,不随候选集归一化漂移(跨项目召回门槛用)
                "cosine": round(vector_scores.get(int(row["id"]), 0.0), 6),
            }
            if rerank_scores:
                value = rerank_scores.get(int(row["id"]))
                result["rerank_score"] = None if value is None else round(value, 6)
            results.append(result)
        try:
            currentness = memory_current.read_projection(db, [row["id"] for row in results], scope=current_scope)
        except (OSError, ValueError, TypeError, sqlite3.Error) as error:
            currentness = {}
            print(f"warning: currentness_degraded ({type(error).__name__})",file=sys.stderr)
        has_sources = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mem_entry_sources'").fetchone() is not None
        for result in results:
            result["currentness"] = currentness.get(result["id"], {})
            if has_sources:
                try:
                    source = entry_source(db, result["id"])
                    if isinstance(source, dict):
                        result["source"] = source
                    elif source is not None:
                        result["source_status"] = "corrupt"
                except (ValueError, TypeError):
                    result["source_status"] = "corrupt"
            result["retrieval_mode"] = "hybrid" if model is not None else "lexical_degraded"
        return results
    finally:
        if own_connection:
            db.close()


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def annotate_memory(
    connection: sqlite3.Connection,
    payload: Any,
    *,
    extracted_by: str | None = None,
) -> dict[str, Any]:
    """Atomically add compatible assertions and a durable, replayable receipt."""
    if storage.is_postgres(connection):
        return _pg().annotate_memory(connection, payload, extracted_by=extracted_by)
    request = normalize_annotation(payload, extracted_by=extracted_by)
    request_digest = _annotation.digest(request)
    timestamp = datetime.now(timezone.utc).isoformat()
    entities_inserted = 0
    inserted = 0
    if connection.in_transaction:
        raise ValueError("annotation requires an idle connection")
    with connection:
        # Serialize the entire read/check/write transaction, not just INSERT.
        # Never commit a caller's unrelated in-flight transaction here.
        connection.execute("BEGIN IMMEDIATE")
        previous_receipt = connection.execute(
            "SELECT 1 FROM mem_annotation_receipts WHERE request_sha256=?", (request_digest,)
        ).fetchone()
        if previous_receipt is not None:
            verified = _annotation.verify_receipt(connection, request_digest)
            if verified is None:
                raise AnnotationConflict("previous annotation receipt no longer matches rows; human review required")
            return {**verified, "status": "already_present", "inserted": 0, "entities_inserted": 0,
                    "replayed": True}
        for entity in request["entities"]:
            previous = connection.execute("SELECT type FROM mem_entities WHERE name=?", (entity["name"],)).fetchone()
            if previous is not None and previous[0] != entity["type"]:
                raise AnnotationConflict("entity type conflicts; human review required")
            cursor = connection.execute(
                "INSERT OR IGNORE INTO mem_entities(name, type, first_seen) VALUES (?, ?, ?)",
                (entity["name"], entity["type"], timestamp),
            )
            entities_inserted += max(cursor.rowcount, 0)
        for edge in request["edges"]:
            source_digest = None
            if edge["entry_id"] is not None:
                source = connection.execute("SELECT content FROM mem_entries WHERE id=?", (edge["entry_id"],)).fetchone()
                if source is None:
                    raise ValueError("entry_id has no source")
                source_digest = graph_digest(source[0])
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO mem_edges(
                    src, rel, dst, entry_id, extracted_by, confidence, ts, truth_status, truth_source_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (edge["src"], edge["rel"], edge["dst"], edge["entry_id"], request["extracted_by"],
                 edge["confidence"], timestamp, edge["truth_status"], source_digest),
            )
            inserted += max(cursor.rowcount, 0)
        rows = _annotation.snapshot(connection, request)
        result = {"schema": _annotation.RECEIPT_SCHEMA, "request_sha256": request_digest,
                  "request_actor": request["extracted_by"], "rows_sha256": _annotation.digest(rows),
                  "status": "created" if inserted or entities_inserted else "already_present",
                  "inserted": inserted, "entities_inserted": entities_inserted, "replayed": False}
        connection.execute("INSERT INTO mem_annotation_receipts VALUES (?,?,?,?)",
                           (request_digest, _annotation.canonical(request), _annotation.canonical(result), timestamp))
    return result


def graph_review_records(connection: sqlite3.Connection, kind: str = "graph-corrections") -> list[dict[str, Any]]:
    if storage.is_postgres(connection):
        home = connection._sulde_target.home
    else:
        database = next((row[2] for row in connection.execute("PRAGMA database_list") if row[1] == "main"), "")
        if not database:
            return []
        home = Path(database).parent
    records = []
    digest_key = "candidate_sha256" if kind == "graph-corrections" else "decision_sha256"
    for path in sorted((home / "governance" / kind).glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                continue
            digest = graph_digest({key: value for key, value in record.items() if key != digest_key})
            if record.get(digest_key) == digest == path.stem:
                records.append(record)
        except (OSError, ValueError, UnicodeError):
            # Broken review files cannot deny the existing relation query.
            continue
    return records


def verified_graph_decision(edge: dict[str, Any], records: list[dict[str, Any]],
                            approved_digests: tuple[str, ...]) -> dict[str, Any] | None:
    """Pins MUST come from independent human approval, never candidate files.

    Hashes establish immutability/identity, not human authorship. Explicit
    caller approval pins are the trust boundary; the default trusts none.
    Conflicting decisions require human resolution, not file ordering.
    """
    matches = []
    required = {"schema", "edge", "source_sha256", "decision", "truth_status",
                "reviewer", "reviewed_at", "decision_sha256"}
    for record in records:
        if (set(record) != required or record.get("decision_sha256") not in approved_digests
                or record.get("schema") != "sulde-graph-review-decision-v1"
                or record.get("decision") not in ("accepted", "rejected")
                or graph_digest(record.get("edge")) != graph_digest(edge_identity(edge))
                or record.get("source_sha256") != graph_digest(edge.get("content"))
                or edge.get("content") is None
                or not isinstance(record.get("reviewer"), str) or not record["reviewer"].strip()
                or not isinstance(record.get("reviewed_at"), str)
                or not isinstance(record.get("truth_status"), str)
                or record["truth_status"] not in TRUTH_STATES):
            continue
        try:
            reviewed = datetime.fromisoformat(record["reviewed_at"].replace("Z", "+00:00"))
            if reviewed.tzinfo is None or reviewed > datetime.now(timezone.utc):
                continue
        except ValueError:
            continue
        matches.append(record)
    # Rejection grants no correction; it preserves the original declaration.
    return matches[0] if len(matches) == 1 and matches[0]["decision"] == "accepted" else None


def graph_edge_truth(edge: dict[str, Any], *, decisions=(), approved_digests=()) -> dict[str, Any]:
    """One source/truth projection for explicit queries and automatic recall."""
    declared = edge.get("truth_status", "unverified")
    if edge.get("truth_source_sha256") != graph_digest(edge.get("content")):
        declared = "unverified"
    truth = source_truth(edge["src"], edge["rel"], edge["dst"], edge.get("content"), declared)
    decision = verified_graph_decision(edge, decisions, approved_digests)
    if decision is not None:
        truth.update(truth_status=decision["truth_status"], truth_basis="human_review",
                     verified_current=decision["truth_status"] == "current")
    return truth


def memory_associations(connection: sqlite3.Connection, entry_id: int, project: str, *, limit: int = 2) -> list[str]:
    """No keyless shared inference; return only source-bound current declarations.

    This automatic consumer has no independent human decision pins. A current
    declaration is consequently labelled as such, never rendered as a fact.
    """
    if storage.is_postgres(connection):
        return _pg().memory_associations(connection, entry_id, project, limit=limit)
    rows = connection.execute(
        "SELECT g.*,e.content FROM mem_edges g JOIN mem_entries e ON e.id=g.entry_id "
        "WHERE g.entry_id=? AND e.project=? ORDER BY g.id", (entry_id, project)
    )
    result = []
    for row in rows:
        edge = dict(row)
        truth = graph_edge_truth(edge)
        if truth["truth_status"] != "current":
            continue
        result.append(f"{edge['src']}-{edge['rel']}->{edge['dst']} (来源声明，未经人工核实)")
        if len(result) >= limit:
            break
    return result


def memory_graph(
    connection: sqlite3.Connection,
    entity: str,
    *,
    limit: int = 10,
    project: str | None = None,
    depth: int = 1,
    current_facts_only: bool = False,
    approved_decision_sha256: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    if storage.is_postgres(connection):
        return _pg().memory_graph(connection, entity, limit=limit, project=project, depth=depth,
                                  current_facts_only=current_facts_only,
                                  approved_decision_sha256=approved_decision_sha256)
    if not 1 <= depth <= 3:
        raise ValueError("graph depth must be between 1 and 3")
    edge_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(mem_edges)")}
    truth_column = "g.truth_status" if "truth_status" in edge_columns else "'unverified'"
    digest_column = "g.truth_source_sha256" if "truth_source_sha256" in edge_columns else "NULL"
    review_records = graph_review_records(connection)
    decisions = graph_review_records(connection, "graph-decisions")
    remaining = max(limit, 0)
    results: list[dict[str, Any]] = []
    frontier = {entity}
    visited_entities = {entity}
    visited_edges: set[int] = set()
    for hop in range(1, depth + 1):
        if not frontier or remaining <= 0:
            break
        ordered_frontier = sorted(frontier)
        placeholders = ",".join("?" for _ in ordered_frontier)
        parameters: list[Any] = [*ordered_frontier, *ordered_frontier]
        project_clause = ""
        if project:
            project_clause = " AND e.project = ?"
            parameters.append(project)
        rows = connection.execute(
            f"""
            SELECT g.id, g.src, g.rel, g.dst, g.confidence, g.extracted_by,
                   g.entry_id, g.ts, e.content, {truth_column} AS truth_status,
                   {digest_column} AS truth_source_sha256
            FROM mem_edges g
            LEFT JOIN mem_entries e ON e.id = g.entry_id
            WHERE (g.src IN ({placeholders}) OR g.dst IN ({placeholders})){project_clause}
            ORDER BY g.id
            """,
            parameters,
        ).fetchall()
        next_frontier: set[str] = set()
        for row in rows:
            edge_id = int(row["id"])
            if edge_id in visited_edges:
                continue
            visited_edges.add(edge_id)
            edge = dict(row)
            truth = graph_edge_truth(edge, decisions=decisions, approved_digests=approved_decision_sha256)
            review = next((candidate for candidate in review_records
                           if candidate.get("schema") == "sulde-graph-correction-candidate-v1"
                           and isinstance(candidate.get("edge"), dict)
                           and graph_digest(edge_identity(candidate["edge"])) == graph_digest(edge_identity(edge))
                           and candidate.get("source_sha256") == graph_digest(row["content"])
                           and candidate.get("decision") == "pending_human_review"
                           and candidate.get("applied") is False), None)
            decision = verified_graph_decision(edge, decisions, approved_decision_sha256)
            if current_facts_only and truth["truth_status"] != "current":
                continue
            result = {key: row[key] for key in ("src", "rel", "dst", "confidence", "extracted_by")}
            result.update(truth)
            result["id"] = edge_id
            result["entry_id"] = row["entry_id"]
            if review is not None:
                result["review_candidate"] = review
            hint = source_review_hint(row["src"], row["rel"], row["dst"], row["content"])
            if hint is not None:
                result["review_hint"] = hint
            if decision is not None:
                result["review_decision"] = decision
            result["hop"] = hop
            results.append(result)
            remaining -= 1
            for endpoint in (str(row["src"]), str(row["dst"])):
                if endpoint not in visited_entities:
                    visited_entities.add(endpoint)
                    next_frontier.add(endpoint)
            if remaining <= 0:
                break
        frontier = next_frontier
    return results


def prune_noise(
    connection: sqlite3.Connection, *, apply: bool = False
) -> dict[str, Any]:
    """Report or transactionally delete unreferenced stored noise."""
    if storage.is_postgres(connection):
        raise ValueError("unsupported_for_backend: PostgreSQL memory pruning; raw data retained")
    if apply:
        connection.execute("BEGIN IMMEDIATE")
    try:
        rows = connection.execute("SELECT id, role, content FROM mem_entries ORDER BY id").fetchall()
        matches: dict[str, list[sqlite3.Row]] = {"notification": [], "image_placeholder": [], "system_prompt": [], "short": []}
        for row in rows:
            # Stored summaries are durable synthesized knowledge, never prune them.
            if row["role"] == "summary":
                continue
            category = noise_category(row["content"], row["role"])
            if category is not None:
                matches[category].append(row)
        candidate_ids = [int(row["id"]) for values in matches.values() for row in values]
        protected = {
            entry_id for entry_id in candidate_ids
            if connection.execute("SELECT 1 FROM mem_edges WHERE entry_id = ? LIMIT 1", (entry_id,)).fetchone()
        }
        deletable = [entry_id for entry_id in candidate_ids if entry_id not in protected]
        deleted = {"mem_entries": 0, "mem_fts": 0, "mem_vectors": 0}
        if apply and deletable:
            deleted["mem_fts"] = sum(
                connection.execute("SELECT EXISTS(SELECT 1 FROM mem_fts WHERE rowid = ?)", (entry_id,)).fetchone()[0]
                for entry_id in deletable
            )
            deleted["mem_vectors"] = sum(
                connection.execute("SELECT EXISTS(SELECT 1 FROM mem_vectors WHERE id = ?)", (entry_id,)).fetchone()[0]
                for entry_id in deletable
            )
            connection.executemany("DELETE FROM mem_fts WHERE rowid = ?", ((i,) for i in deletable))
            connection.executemany("DELETE FROM mem_vectors WHERE id = ?", ((i,) for i in deletable))
            cursor = connection.executemany("DELETE FROM mem_entries WHERE id = ?", ((i,) for i in deletable))
            deleted["mem_entries"] = max(cursor.rowcount, 0)
        if apply:
            connection.commit()
        return {
            "mode": "apply" if apply else "dry-run",
            "counts": {category: len(values) for category, values in matches.items()},
            "candidates": len(candidate_ids), "protected": len(protected), "deletable": len(deletable),
            "samples": {
                category: [" ".join(str(row["content"]).split())[:40] for row in values[:3]]
                for category, values in matches.items()
            },
            "deleted": deleted,
        }
    except Exception:
        if apply:
            connection.rollback()
        raise


def _print_prune_report(report: dict[str, Any]) -> None:
    print(f"mode={report['mode']} candidates={report['candidates']} protected={report['protected']} deletable={report['deletable']}")
    for category, count in report["counts"].items():
        print(f"{category}={count}")
        for sample in report["samples"][category]:
            print(f"  sample={sample}")
    d = report["deleted"]
    print(f"deleted mem_entries={d['mem_entries']} mem_fts={d['mem_fts']} mem_vectors={d['mem_vectors']}")


def recent_memory(
    connection: sqlite3.Connection, *, limit: int = 10, project: str | None = None, role: str | None = None,
) -> list[dict[str, Any]]:
    if storage.is_postgres(connection):
        return _pg().recent_memory(connection, limit=limit, project=project, role=role)
    clauses: list[str] = []
    parameters: list[Any] = []
    if project:
        clauses.append("project = ?")
        parameters.append(project)
    if role:
        clauses.append("role = ?")
        parameters.append(role)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    parameters.append(max(limit, 0))
    rows = connection.execute(
        f"SELECT id, ts, role, substr(content, 1, 500) AS content FROM mem_entries{where} ORDER BY ts DESC, id DESC LIMIT ?",
        parameters,
    ).fetchall()
    return [dict(row) for row in rows]


def _load_annotation(json_value: str | None, file_path: str | None) -> Any:
    if (json_value is None) == (file_path is None):
        raise ValueError("exactly one of --json or --file is required")
    try:
        raw = json_value if json_value is not None else Path(file_path or "").read_text(encoding="utf-8")
        return json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"invalid annotation input: {error}") from error


def _print_results(results: Iterable[dict[str, Any]], as_json: bool) -> None:
    materialized = list(results)
    if as_json:
        print(json.dumps(materialized, ensure_ascii=False, indent=2))
        return
    print("score\tts\tproject\trole\tcontent")
    for item in materialized:
        content = " ".join(str(item["content"]).split())[:200]
        print(f"{item['score']:.6f}\t{item['ts']}\t{item['project']}\t{item['role']}\t{content}")


def _embed_pending_batched(
    connection: sqlite3.Connection, *, limit: int | None = None, batch_size: int = 64,
    max_seconds: float = 120.0, yield_seconds: float = 0.05, model: Any | None = None, threads: int | None = None,
) -> tuple[int, int, str, bool]:
    c_batch = max(1, min(int(batch_size), 256))
    c_secs = max(0.5, min(float(max_seconds), 3600.0))
    c_yield = max(0.0, min(float(yield_seconds), 5.0))
    c_threads = _resolve_embed_threads(threads) if model is None else None
    max_items = None if limit is None else max(0, int(limit))
    embedded_total, batches_done = 0, 0
    if max_items == 0:
        return 0, 0, "max_items_reached", False
    deadline = time.monotonic() + c_secs
    while max_items is None or embedded_total < max_items:
        if time.monotonic() >= deadline:
            return embedded_total, batches_done, "time_budget_reached", False
        take = c_batch if max_items is None else min(c_batch, max_items - embedded_total)
        batch_started = time.monotonic()
        try:
            done = embed_pending(connection, limit=take, model=model, threads=c_threads)
        except KeyboardInterrupt:
            return embedded_total, batches_done, "interrupted", True
        if done <= 0:
            return embedded_total, batches_done, "drained", False
        embedded_total += done
        batches_done += 1
        if max_items is not None and embedded_total >= max_items:
            return embedded_total, batches_done, "max_items_reached", False
        if done < take:
            return embedded_total, batches_done, "drained", False
        batch_elapsed = time.monotonic() - batch_started
        remaining = deadline - time.monotonic()
        if remaining <= c_yield or (batch_elapsed > 0.0 and remaining < c_yield + batch_elapsed):
            return embedded_total, batches_done, "time_budget_reached", False
        if c_yield > 0.0:
            try:
                time.sleep(c_yield)
            except KeyboardInterrupt:
                return embedded_total, batches_done, "interrupted", True
    return embedded_total, batches_done, "drained", False


def _run_embed_pending_cli(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    c_batch = max(1, min(int(args.batch_size), 256))
    c_secs = max(0.5, min(float(args.max_seconds), 3600.0))
    c_yield = max(0.0, min(float(args.yield_seconds), 5.0))
    c_threads = _resolve_embed_threads(getattr(args, "threads", None))
    status, actor_busy, count, batches, remaining, stop_reason, interrupted = "ok", False, 0, 0, None, "drained", False
    with embedding_actor_lock() as acquired:
        if not acquired:
            status, actor_busy, stop_reason = "actor_busy", True, "actor_busy"
        else:
            connection = connect()
            try:
                count, batches, stop_reason, interrupted = _embed_pending_batched(
                    connection, limit=args.limit, batch_size=c_batch, max_seconds=c_secs, yield_seconds=c_yield, threads=c_threads,
                )
                status = "interrupted" if interrupted else "ok"
                if args.json:
                    table = "memory.mem_entries" if storage.is_postgres(connection) else "mem_entries"
                    row = connection.execute(f"SELECT COUNT(*) AS cnt FROM {table} WHERE embedded = 0").fetchone()
                    remaining = int(row["cnt"]) if row is not None else 0
            finally:
                connection.close()
    if args.json:
        print(json.dumps({
            "status": status, "actor_busy": actor_busy, "embedded": count, "batches_completed": batches,
            "remaining_pending": remaining, "batch_size": c_batch, "max_seconds": c_secs, "yield_seconds": c_yield,
            "embed_threads": c_threads, "stop_reason": stop_reason, "interrupted": interrupted, "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }, ensure_ascii=False, sort_keys=True))
    else:
        print("embedded=0 actor=already_running" if actor_busy else f"embedded={count}")
    return 0


def main() -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("init")
    embed_parser = subparsers.add_parser("embed-pending")
    embed_parser.add_argument("--limit", type=int)
    embed_parser.add_argument("--batch-size", type=int, default=64)
    embed_parser.add_argument("--max-seconds", type=float, default=120.0)
    embed_parser.add_argument("--yield-seconds", type=float, default=0.05)
    embed_parser.add_argument("--threads", type=int, default=None)
    embed_parser.add_argument("--json", action="store_true")
    search_parser = subparsers.add_parser("search")
    search_parser.add_argument("query")
    search_parser.add_argument("-k", "--limit", type=int, default=DEFAULT_LIMIT)
    search_parser.add_argument("--project")
    search_parser.add_argument("--session-id")
    search_parser.add_argument("--scope-project", action="append", default=None)
    search_parser.add_argument("--task-id")
    search_parser.add_argument("--task-version")
    search_parser.add_argument("--json", action="store_true")
    search_parser.add_argument("--skip-pending-embed", action="store_true", help="search the current vector snapshot without writing pending embeddings")
    search_parser.add_argument("--embed-pending", action="store_true", help="explicitly update pending embeddings before search")
    annotate_parser = subparsers.add_parser("annotate")
    annotate_source = annotate_parser.add_mutually_exclusive_group(required=True)
    annotate_source.add_argument("--json")
    annotate_source.add_argument("--file")
    annotate_parser.add_argument("--extracted-by", choices=(*_session_identity.HOSTS, "import"), default=None)
    graph_parser = subparsers.add_parser("graph")
    graph_parser.add_argument("entity")
    graph_parser.add_argument("-k", "--limit", type=int, default=10)
    graph_parser.add_argument("--project")
    graph_parser.add_argument("--current-facts-only", action="store_true", help="explicit view of source-bound current declarations or approved human facts")
    graph_parser.add_argument("--review-decision-sha256", action="append", default=[], help="independently human-approved immutable decision digest; never derive from audit candidates")
    graph_parser.add_argument("--include-noncurrent", action="store_true", help="include labeled assertions and immutable review candidates")
    graph_parser.add_argument("--depth", type=int, choices=range(1, 4), default=1)
    correction = subparsers.add_parser("correct")
    correction.add_argument("--previous", required=True, type=int)
    correction.add_argument("--replacement", required=True, type=int)
    correction.add_argument("--source-sha256", required=True)
    correction.add_argument("--relation", choices=("supersedes", "retracts"), default="supersedes")
    correction.add_argument("--project", required=True)
    correction.add_argument("--task-id", required=True)
    correction.add_argument("--task-version", required=True)
    correction.add_argument("--quote", required=True)
    prune_parser = subparsers.add_parser("prune")
    prune_parser.add_argument("--noise", action="store_true", required=True)
    prune_parser.add_argument("--apply", action="store_true")
    recent_parser = subparsers.add_parser("recent")
    recent_parser.add_argument("-n", "--limit", type=int, default=10)
    recent_parser.add_argument("--project")
    recent_parser.add_argument("--role")
    args = parser.parse_args()

    if args.command == "init":
        print(f"memory schema ready: {initialize()}")
        return 0
    if not capture_enabled():
        print("memory database not found; run kb-index mem-init first", file=sys.stderr)
        return 2
    if args.command == "correct":
        if __package__:
            from . import memory_current
        else:
            memory_current = _load_module(Path(__file__).resolve().with_name("memory_current.py"), name="memory_current")
        connection = connect()
        try:
            result = memory_current.register_correction(
                connection, args.previous, args.replacement, args.source_sha256, relation=args.relation,
                scope={"project": args.project, "task_id": args.task_id, "version": args.task_version},
                evidence_quote=args.quote,
            )
            print(json.dumps(result, ensure_ascii=False))
        finally:
            connection.close()
        return 0
    if args.command == "embed-pending":
        return _run_embed_pending_cli(args)
    if args.command == "search":
        _print_results(
            search_memory(
                args.query, project=args.project, limit=args.limit, session_id=args.session_id,
                embed_pending_entries=args.embed_pending and not args.skip_pending_embed,
                scope_projects=args.scope_project,
                current_scope={"project": args.project, "task_id": args.task_id, "version": args.task_version} if args.project and args.task_id and args.task_version else None,
            ),
            args.json,
        )
        return 0
    connection = connect_readonly() if args.command == "graph" else connect()
    try:
        if args.command != "graph":
            create_schema(connection)
        if args.command == "annotate":
            try:
                result = annotate_memory(connection, _load_annotation(args.json, args.file), extracted_by=args.extracted_by)
            except AnnotationConflict as error:
                print(json.dumps({"code": getattr(error, "code", "memory_annotation_conflict"), "error": str(error)}, ensure_ascii=False), file=sys.stderr)
                return CONFLICT_EXIT_CODE
            except (ValueError, sqlite3.Error) as error:
                print(str(error), file=sys.stderr)
                return 2
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "graph":
            print(json.dumps(memory_graph(
                connection, args.entity, limit=args.limit, project=args.project, depth=args.depth,
                current_facts_only=args.current_facts_only and not args.include_noncurrent,
                approved_decision_sha256=tuple(args.review_decision_sha256),
            ), ensure_ascii=False, indent=2))
            return 0
        if args.command == "prune":
            _print_prune_report(prune_noise(connection, apply=args.apply))
            return 0
        if args.command == "recent":
            print(json.dumps(recent_memory(connection, limit=args.limit, project=args.project, role=args.role), ensure_ascii=False, indent=2))
            return 0
    finally:
        connection.close()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
