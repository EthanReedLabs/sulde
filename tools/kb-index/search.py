#!/usr/bin/env python3
"""Search the local T1.5 hybrid knowledge index."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
from typing import Any

if __package__:
    from .common import (
        DEFAULT_WEIGHTS,
        MODEL_NAME,
        configure_utf8_stdio,
        connect,
        db_path,
        repo_root,
    )
    from . import kb_fts_fastpath
    from .search_contract import (
        PURPOSE_ROLES,
        applicability_for,
        filter_clause,
        rerank_near_ties,
    )
    from . import storage
else:
    from common import (
        DEFAULT_WEIGHTS,
        MODEL_NAME,
        configure_utf8_stdio,
        connect,
        db_path,
        repo_root,
    )
    import kb_fts_fastpath
    from search_contract import (
        PURPOSE_ROLES,
        applicability_for,
        filter_clause,
        rerank_near_ties,
    )
    import storage


VALID_MODES = frozenset({"auto", "hybrid", "fts_only"})
_TEXT_EMBEDDING_UNSET = object()
TextEmbedding: Any = _TEXT_EMBEDDING_UNSET
_MODEL_CACHE: dict[tuple[str, str], Any] = {}
_VECTOR_LOCK = threading.Lock()


def _load_jieba() -> Any | None:
    try:
        import jieba
    except ImportError:
        return None
    return jieba


def _load_numpy() -> Any:
    import numpy as np
    return np


def _resolve_text_embedding() -> Any:
    if TextEmbedding is not _TEXT_EMBEDDING_UNSET:
        return TextEmbedding
    try:
        from fastembed import TextEmbedding as fastembed_cls
    except ImportError:
        return None
    return fastembed_cls


def _search_model(model_name: str) -> Any:
    cache = db_path().parent / "fastembed_cache"
    key = (model_name, str(cache.resolve()))
    cached = _MODEL_CACHE.get(key)
    if cached is not None:
        return cached
    factory = _resolve_text_embedding()
    if factory is None:
        raise FileNotFoundError("local embedding runtime unavailable")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    try:
        cached = factory(model_name=model_name, cache_dir=str(cache), local_files_only=True)
    except ValueError as error:
        raise FileNotFoundError("local embedding model unavailable; no automatic download") from error
    _MODEL_CACHE[key] = cached
    return cached


def segmented_query(query: str) -> str:
    jieba_mod = _load_jieba()
    if jieba_mod is None:
        return kb_fts_fastpath.build_kb_fts_match_query(
            kb_fts_fastpath.build_kb_fts_terms(query)
        )
    tokens = [token.strip() for token in jieba_mod.cut_for_search(query) if token.strip()]
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def normalize(scores: dict[str, float]) -> dict[str, float]:
    if not scores:
        return {}
    low, high = min(scores.values()), max(scores.values())
    if high - low <= 1e-12:
        return {key: 1.0 for key in scores}
    return {key: (value - low) / (high - low) for key, value in scores.items()}


def _resolve_search_mode(mode: str) -> str:
    if mode not in VALID_MODES:
        raise ValueError(f"unsupported search mode: {mode}")
    if mode != "auto":
        return mode
    env_mode = os.environ.get("SULDE_KB_SEARCH_MODE", "").strip().lower()
    return env_mode if env_mode in VALID_MODES else "auto"


def _resolve_vector_budget_ms(vector_budget_ms: int | None) -> int | None:
    if vector_budget_ms is not None:
        if isinstance(vector_budget_ms, bool) or not isinstance(vector_budget_ms, int) or vector_budget_ms < 0:
            raise ValueError("vector_budget_ms must be a non-negative integer")
        return vector_budget_ms
    raw = os.environ.get("SULDE_KB_VECTOR_BUDGET_MS", "").strip()
    if not raw:
        return None
    try:
        parsed = int(raw)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _record_metadata(
    metadata_out: dict[str, Any] | None,
    *,
    mode: str,
    fallback_reason: str | None,
    vector_budget_ms: int | None,
    vector_elapsed_ms: float,
    started: float,
) -> None:
    if metadata_out is None:
        return
    metadata_out.update(
        {
            "mode": mode,
            "fallback_reason": fallback_reason,
            "vector_budget_ms": vector_budget_ms,
            "vector_elapsed_ms": round(max(0.0, vector_elapsed_ms), 3),
            "total_elapsed_ms": round(max(0.0, (time.perf_counter() - started) * 1000.0), 3),
        }
    )


def _score_vector_rows(
    query: str,
    vector_rows: list[tuple[str, int, bytes]],
    model_name: str,
    embedding_model: Any | None,
) -> dict[str, float]:
    np_mod = _load_numpy()
    model = embedding_model or _search_model(model_name)
    query_vector = np_mod.asarray(next(model.query_embed(query)), dtype=np_mod.float32)
    query_norm = float(np_mod.linalg.norm(query_vector))
    vector_scores: dict[str, float] = {}
    for chunk_id, dim, emb_bytes in vector_rows:
        vector = np_mod.frombuffer(emb_bytes, dtype=np_mod.float32, count=dim)
        denominator = query_norm * float(np_mod.linalg.norm(vector))
        vector_scores[chunk_id] = (
            float(np_mod.dot(query_vector, vector) / denominator) if denominator else 0.0
        )
    return vector_scores


def _run_vector_search(
    query: str,
    vector_rows: list[tuple[str, int, bytes]],
    model_name: str,
    *,
    embedding_model: Any | None,
    budget_ms: int | None,
) -> tuple[dict[str, float] | None, str | None, float]:
    if not vector_rows:
        return None, "embedding_unavailable", 0.0
    if budget_ms == 0:
        return None, "vector_budget_exceeded", 0.0
    if not _VECTOR_LOCK.acquire(blocking=False):
        return None, "vector_busy", 0.0
    started = time.perf_counter()
    if budget_ms is None:
        try:
            scores = _score_vector_rows(query, vector_rows, model_name, embedding_model)
            return scores, None, (time.perf_counter() - started) * 1000.0
        except (FileNotFoundError, ImportError) as error:
            print(f"warning: lexical_degraded ({type(error).__name__})", file=sys.stderr)
            return None, "embedding_unavailable", (time.perf_counter() - started) * 1000.0
        finally:
            _VECTOR_LOCK.release()

    done = threading.Event()
    holder: dict[str, Any] = {}

    def _worker() -> None:
        try:
            holder["scores"] = _score_vector_rows(query, vector_rows, model_name, embedding_model)
        except (FileNotFoundError, ImportError) as error:
            holder["unavailable"] = error
        except Exception as error:
            holder["error"] = error
        finally:
            _VECTOR_LOCK.release()
            done.set()

    thread = threading.Thread(target=_worker, name="sulde-kb-vector", daemon=True)
    try:
        thread.start()
    except BaseException:
        _VECTOR_LOCK.release()
        raise
    finished = done.wait(timeout=budget_ms / 1000.0)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if not finished:
        return None, "vector_budget_exceeded", elapsed_ms
    if "unavailable" in holder:
        err = holder["unavailable"]
        print(f"warning: lexical_degraded ({type(err).__name__})", file=sys.stderr)
        return None, "embedding_unavailable", elapsed_ms
    if "error" in holder:
        raise holder["error"]
    return holder.get("scores", {}), None, elapsed_ms


def _query_lexical_scores(
    database: sqlite3.Connection, query: str, clause: str, parameters: list[str]
) -> dict[str, float]:
    match_query = segmented_query(query)
    if not match_query:
        return {}
    rows = database.execute(
        f"""
        SELECT c.chunk_id, bm25(chunks_fts) AS rank
        FROM chunks_fts
        JOIN chunks c ON c.rowid = chunks_fts.rowid
        WHERE chunks_fts MATCH ? {clause}
        ORDER BY rank LIMIT 50
        """,
        [match_query, *parameters],
    ).fetchall()
    return {row["chunk_id"]: -float(row["rank"]) for row in rows}


def _fuse_hybrid_results(
    database: sqlite3.Connection,
    lexical: dict[str, float],
    vector_scores: dict[str, float],
    limit: int,
) -> list[dict[str, object]]:
    lexical_norm = normalize(lexical)
    vector_top = dict(sorted(vector_scores.items(), key=lambda item: item[1], reverse=True)[:50])
    vector_norm = normalize(vector_top)
    weights_row = database.execute("SELECT value FROM meta WHERE key = 'weights'").fetchone()
    weights = json.loads(weights_row["value"]) if weights_row else DEFAULT_WEIGHTS
    candidates = set(lexical_norm) | set(vector_norm)
    fused = {
        chunk_id: weights["bm25"] * lexical_norm.get(chunk_id, 0.0)
        + weights["vector"] * vector_norm.get(chunk_id, 0.0)
        for chunk_id in candidates
    }
    final_order = rerank_near_ties(
        (chunk_id, float(score), float(vector_scores.get(chunk_id, -1.0)))
        for chunk_id, score in fused.items()
    )
    results: list[dict[str, object]] = []
    seen_docs: set[str] = set()
    for chunk_id, score, hybrid_score, cosine in final_order:
        row = database.execute("SELECT * FROM chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
        if row is None or row["doc_id"] in seen_docs:
            continue
        seen_docs.add(row["doc_id"])
        results.append(
            {
                "doc_id": row["doc_id"],
                "title": row["title"],
                "source_path": row["source_path"],
                "container": row["container"],
                "platform": row["platform"],
                "role": row["role"],
                "applicability": applicability_for(row["role"], row["evidence_status"]),
                "problem_type": row["problem_type"],
                "evidence_status": row["evidence_status"] or "legacy",
                "score": round(float(score), 6),
                "hybrid_score": round(float(hybrid_score), 6),
                "cosine": round(float(cosine), 6),
                "excerpt": " ".join(row["text"].split())[:120],
                "tier": "T1.5",
                "retrieval_mode": "hybrid",
            }
        )
        if len(results) >= max(limit, 0):
            break
    return results


def related_results(doc_id: str, limit: int) -> list[dict[str, str]]:
    path = db_path()
    target = storage.resolve(path.parent)
    if target.backend == "postgres":
        if __package__:
            from . import pg_store
        else:
            import pg_store
        return pg_store.related(target, doc_id, limit)
    if not path.exists():
        raise FileNotFoundError("KB index database not found; run kb-index build first")
    connection = connect(path)
    try:
        rows = connection.execute(
            """
            WITH documents AS (
                SELECT doc_id, MIN(title) AS title, MIN(source_path) AS source_path
                FROM chunks
                GROUP BY doc_id
            )
            SELECT d.doc_id, d.title, d.source_path, e.rel, 'out' AS direction
            FROM edges e JOIN documents d ON d.doc_id = e.dst_doc_id
            WHERE e.src_doc_id = ?
            UNION
            SELECT d.doc_id, d.title, d.source_path, e.rel, 'in' AS direction
            FROM edges e JOIN documents d ON d.doc_id = e.src_doc_id
            WHERE e.dst_doc_id = ?
            ORDER BY doc_id, direction
            LIMIT ?
            """,
            (doc_id, doc_id, max(limit, 0)),
        ).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


def related_main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Query one-hop KB relationships.")
    parser.add_argument("doc_id")
    parser.add_argument("-k", type=int, default=10)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(arguments)
    try:
        results = related_results(args.doc_id, args.k)
    except (FileNotFoundError, sqlite3.Error, storage.StorageError) as error:
        print(str(error), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print("direction\trel\tdoc_id\ttitle\tsource_path")
        for item in results:
            print(
                f"{item['direction']}\t{item['rel']}\t{item['doc_id']}\t"
                f"{item['title']}\t{item['source_path']}"
            )
    return 0


def search_results(
    query: str,
    *,
    limit: int = 5,
    container: str | None = None,
    platform: str | None = None,
    purpose: str = "recall",
    connection: sqlite3.Connection | None = None,
    embedding_model: Any | None = None,
    vector_budget_ms: int | None = None,
    mode: str = "auto",
    metadata_out: dict[str, Any] | None = None,
) -> list[dict[str, object]]:
    started = time.perf_counter()
    path = db_path()
    target = storage.resolve(path.parent)
    if target.backend == "postgres":
        if __package__:
            from . import pg_store
        else:
            import pg_store
        return pg_store.search(
            query, target=target, limit=limit, container=container,
            platform=platform, purpose=purpose, embedding_model=embedding_model,
        )
    effective_mode = _resolve_search_mode(mode)
    effective_budget_ms = _resolve_vector_budget_ms(vector_budget_ms)
    if connection is None and not path.exists():
        raise FileNotFoundError("KB index database not found; run kb-index build first")

    if effective_mode == "fts_only":
        results = kb_fts_fastpath.search_kb_sqlite_fts(
            path, query, limit=limit, container=container, platform=platform,
            purpose=purpose, connection=connection, retrieval_mode="fts_only",
        )
        _record_metadata(
            metadata_out, mode="fts_only", fallback_reason=None,
            vector_budget_ms=effective_budget_ms, vector_elapsed_ms=0.0, started=started,
        )
        return results

    own_connection = connection is None
    database = connection or connect(path)
    try:
        clause, parameters = filter_clause(container, platform, purpose)
        raw_vector_rows = database.execute(
            f"""
            SELECT c.chunk_id, v.dim, v.emb
            FROM vectors v JOIN chunks c ON c.chunk_id = v.chunk_id
            WHERE 1 = 1 {clause}
            """,
            parameters,
        ).fetchall()
        vector_rows = [
            (str(row["chunk_id"]), int(row["dim"]), bytes(row["emb"]))
            for row in raw_vector_rows
        ]
        model_name_row = database.execute("SELECT value FROM meta WHERE key = 'model'").fetchone()
        model_name = str(model_name_row["value"]) if model_name_row else MODEL_NAME
        vector_scores, fallback_reason, vector_elapsed_ms = _run_vector_search(
            query, vector_rows, model_name,
            embedding_model=embedding_model, budget_ms=effective_budget_ms,
        )
        if fallback_reason is not None or vector_scores is None:
            results = kb_fts_fastpath.search_kb_sqlite_fts(
                path, query, limit=limit, container=container, platform=platform,
                purpose=purpose, connection=database,
                retrieval_mode="fts_fallback", fallback_reason=fallback_reason,
            )
            _record_metadata(
                metadata_out, mode="fts_fallback", fallback_reason=fallback_reason,
                vector_budget_ms=effective_budget_ms,
                vector_elapsed_ms=vector_elapsed_ms, started=started,
            )
            return results

        lexical = _query_lexical_scores(database, query, clause, parameters)
        results = _fuse_hybrid_results(database, lexical, vector_scores, limit)
        _record_metadata(
            metadata_out, mode="hybrid", fallback_reason=None,
            vector_budget_ms=effective_budget_ms,
            vector_elapsed_ms=vector_elapsed_ms, started=started,
        )
        return results
    finally:
        if own_connection:
            database.close()


def main() -> int:
    configure_utf8_stdio()
    if len(sys.argv) > 1 and sys.argv[1] == "related":
        return related_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("-k", type=int, default=5)
    parser.add_argument("--container")
    parser.add_argument("--platform")
    parser.add_argument(
        "--purpose",
        choices=tuple(PURPOSE_ROLES),
        default="recall",
        help=(
            "route uses explicit apply/skip examples; recall includes broader diagnostic "
            "context; solution favors action/outcome sections"
        ),
    )
    parser.add_argument("--vector-budget-ms", type=int, default=None)
    parser.add_argument("--fts-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        results = search_results(
            args.query,
            limit=args.k,
            container=args.container,
            platform=args.platform,
            purpose=args.purpose,
            vector_budget_ms=args.vector_budget_ms,
            mode="fts_only" if args.fts_only else "auto",
        )
    except (FileNotFoundError, sqlite3.Error, storage.StorageError, ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print("score\tdoc_id\tplatform\ttitle")
        for item in results:
            print(
                f"{item['score']:.6f}\t{item['doc_id']}\t{item['platform']}\t{item['title']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
