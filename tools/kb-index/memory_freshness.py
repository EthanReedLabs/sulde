#!/usr/bin/env python3
"""Read-only memory freshness diagnostics, KB staleness attribution, and bounded incremental embed."""

from __future__ import annotations

import argparse
from array import array
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Mapping, Sequence

try:
    from sulde.loader import load_module as _load_module
    from sulde.paths import kb_home
    from sulde.platform import path_guard as _PATH_GUARD
    from sulde.storage import routing as storage
except ImportError:
    if __package__:
        from . import storage as _storage_bootstrap  # noqa: F401
    else:
        import storage as _storage_bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module
    from sulde.paths import kb_home
    from sulde.platform import path_guard as _PATH_GUARD
    from sulde.storage import routing as storage

_MEMORY = _load_module(Path(__file__).resolve().with_name("memory.py"), name="memory")

SCHEMA = "sulde-mem-freshness-v1"
IMBALANCE_MIN_TOTAL = 100
IMBALANCE_ASSISTANT_PCT = 85.0
BACKLOG_HIGH_THRESHOLD = 500
DEFAULT_BATCH_EMBED_THREADS = 2
MAX_EMBED_THREADS = 16
_DISABLED_ONLY_REASONS = frozenset({
    "scheduler_process_ready",
    "windows_task_disabled",
    "scheduler_probe:windows_task_disabled",
})
_FAILURE_REASONS = frozenset({
    "managed_actor_last_exit_nonzero",
    "managed_actors_missing",
    "retired_actors_loaded",
    "scheduler_probe:managed_actor_last_exit_nonzero",
    "scheduler_probe:managed_actors_missing",
    "scheduler_probe:retired_actors_loaded",
})


def resolve_embed_threads(
    raw: str | int | None = None,
    *,
    default: int = DEFAULT_BATCH_EMBED_THREADS,
    max_threads: int = MAX_EMBED_THREADS,
) -> int:
    """Resolve background batch embedding CPU thread cap, clamped to [1, max_threads]."""
    cap = max(1, int(max_threads))
    fallback = max(1, min(int(default), cap))
    value: Any = os.environ.get("SULDE_EMBED_THREADS") if raw is None else raw
    if isinstance(value, bool) or value is None:
        return fallback
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return fallback
        try:
            parsed = int(text, 10)
        except ValueError:
            return fallback
    else:
        return fallback
    if parsed <= 0:
        return fallback
    return max(1, min(parsed, cap))


@contextmanager
def _scoped_kb_home(home: Path):
    previous = os.environ.get("SULDE_KB_HOME")
    os.environ["SULDE_KB_HOME"] = str(home)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("SULDE_KB_HOME", None)
        else:
            os.environ["SULDE_KB_HOME"] = previous


def _build_freshness_payload(
    *,
    backend: str,
    total_entries: int,
    by_role: dict[str, int],
    by_source_host: dict[str, int],
    embedded_count: int,
    pending_embedding: int,
    fts_indexed_count: int,
) -> dict[str, Any]:
    pct = lambda n: round(n * 100.0 / total_entries, 1) if total_entries > 0 else 0.0
    assistant_pct = pct(by_role.get("assistant", 0))
    dominant_role = max(by_role.items(), key=lambda kv: (kv[1], kv[0]))[0] if by_role else None
    imbalanced = bool(total_entries >= IMBALANCE_MIN_TOTAL and assistant_pct > IMBALANCE_ASSISTANT_PCT)
    backlog_status = (
        "backlogged" if pending_embedding > BACKLOG_HIGH_THRESHOLD
        else ("moderate" if pending_embedding > 0 else "ready")
    )
    fts_cov = round(min(fts_indexed_count, total_entries) * 100.0 / total_entries, 1) if total_entries > 0 else 100.0
    actions: list[str] = []
    if backlog_status == "backlogged":
        actions.append("Run bounded incremental embedding: kb-index mem-embed-batch --batch-size 64 --max-items 256 --max-seconds 30")
    elif backlog_status == "moderate":
        actions.append("Optional incremental embedding: kb-index mem-embed-batch --batch-size 64 --max-items 256")
    if imbalanced:
        actions.append("Role imbalance detected (assistant > 85%): verify user-prompt capture across active hosts and compact summaries")
    if total_entries > 0 and fts_cov < 99.0:
        actions.append("FTS coverage below 99%: verify mem_fts indexing")
    return {
        "schema": SCHEMA,
        "status": "ok",
        "backend": backend,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "total_entries": total_entries,
        "by_role": dict(sorted(by_role.items())),
        "by_source_host": dict(sorted(by_source_host.items())),
        "role_balance": {
            "assistant_ratio_pct": assistant_pct,
            "user_ratio_pct": pct(by_role.get("user", 0)),
            "summary_ratio_pct": pct(by_role.get("summary", 0)),
            "imbalanced": imbalanced,
            "dominant_role": dominant_role,
        },
        "embedded_count": embedded_count,
        "pending_embedding": pending_embedding,
        "backlog_status": backlog_status,
        "fts_indexed_count": fts_indexed_count,
        "fts_coverage_pct": fts_cov,
        "recommended_actions": actions,
    }


def _unavailable_freshness(backend: str, reason: str) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "status": "unavailable",
        "backend": backend,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
        "total_entries": 0,
        "by_role": {},
        "by_source_host": {},
        "role_balance": {
            "assistant_ratio_pct": 0.0,
            "user_ratio_pct": 0.0,
            "summary_ratio_pct": 0.0,
            "imbalanced": False,
            "dominant_role": None,
        },
        "embedded_count": 0,
        "pending_embedding": 0,
        "backlog_status": "unavailable",
        "fts_indexed_count": 0,
        "fts_coverage_pct": 0.0,
        "recommended_actions": [],
    }


def _inspect_postgres(target: Any) -> dict[str, Any]:
    with closing(storage.connect_pg(target, readonly=True)) as conn:
        agg = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN embedded = 1 THEN 1 ELSE 0 END), 0) AS embedded_count, "
            "COALESCE(SUM(CASE WHEN embedded = 0 THEN 1 ELSE 0 END), 0) AS pending_embedding, "
            "COALESCE(SUM(CASE WHEN seg_text <> '' OR search IS NOT NULL THEN 1 ELSE 0 END), 0) AS fts_count "
            "FROM memory.mem_entries"
        ).fetchone()
        role_rows = conn.execute("SELECT role, COUNT(*) AS cnt FROM memory.mem_entries GROUP BY role").fetchall()
        host_rows = conn.execute("SELECT source_host, COUNT(*) AS cnt FROM memory.mem_entries GROUP BY source_host").fetchall()
    return _build_freshness_payload(
        backend="postgres",
        total_entries=int(agg["total"]),
        by_role={str(r["role"]): int(r["cnt"]) for r in role_rows},
        by_source_host={str(r["source_host"]): int(r["cnt"]) for r in host_rows},
        embedded_count=int(agg["embedded_count"]),
        pending_embedding=int(agg["pending_embedding"]),
        fts_indexed_count=int(agg["fts_count"]),
    )


def _inspect_sqlite(resolved_home: Path) -> dict[str, Any]:
    db_path = resolved_home / "memory.db"
    if _PATH_GUARD.is_reparse_or_symlink(resolved_home) or _PATH_GUARD.is_reparse_or_symlink(db_path):
        return _unavailable_freshness("sqlite", "unsafe_symlink_path")
    if not db_path.is_file():
        return _unavailable_freshness("sqlite", "database_missing")
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
        conn.execute("PRAGMA query_only = ON")
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('mem_entries', 'mem_fts')")}
        if "mem_entries" not in tables:
            return _unavailable_freshness("sqlite", "schema_missing")
        agg = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN embedded = 1 THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN embedded = 0 THEN 1 ELSE 0 END), 0) FROM mem_entries"
        ).fetchone()
        total, embedded_cnt, pending_cnt = int(agg[0]), int(agg[1]), int(agg[2])
        by_role = {str(r[0]): int(r[1]) for r in conn.execute("SELECT role, COUNT(*) FROM mem_entries GROUP BY role")}
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(mem_entries)")}
        if "source_host" in cols:
            by_host = {str(r[0]): int(r[1]) for r in conn.execute("SELECT source_host, COUNT(*) FROM mem_entries GROUP BY source_host")}
        else:
            by_host = {"unknown": total} if total else {}
        fts_cnt = int(conn.execute("SELECT COUNT(*) FROM mem_fts").fetchone()[0]) if "mem_fts" in tables else 0
    return _build_freshness_payload(
        backend="sqlite",
        total_entries=total,
        by_role=by_role,
        by_source_host=by_host,
        embedded_count=embedded_cnt,
        pending_embedding=pending_cnt,
        fts_indexed_count=fts_cnt,
    )


def inspect_memory_freshness(home: Path | None = None) -> dict[str, Any]:
    """Read-only inspection of memory role balance, embedding backlog, and FTS coverage."""
    resolved_home = Path(home).expanduser().resolve() if home is not None else kb_home()
    try:
        target = storage.resolve(resolved_home)
    except (OSError, ValueError, RuntimeError) as error:
        return _unavailable_freshness("unknown", f"storage_routing:{type(error).__name__}")
    try:
        return _inspect_postgres(target) if target.backend == "postgres" else _inspect_sqlite(resolved_home)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        return _unavailable_freshness(target.backend, f"inspect_failed:{type(error).__name__}")


def _count_pending(conn: Any, is_pg: bool) -> int:
    table = "memory.mem_entries" if is_pg else "mem_entries"
    row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table} WHERE embedded = 0").fetchone()
    if row is None:
        return 0
    return int(row["cnt"] if isinstance(row, Mapping) or hasattr(row, "keys") else row[0])


def _embed_one_batch_stdlib(conn: Any, limit: int, *, model: Any) -> int:
    rows = conn.execute(
        "SELECT id, content FROM mem_entries WHERE embedded = 0 ORDER BY id LIMIT ?",
        (max(limit, 0),),
    ).fetchall()
    if not rows:
        return 0
    embeddings = list(model.embed([str(row["content"]) for row in rows]))
    ids = [(int(row["id"]),) for row in rows]
    fts_rows = [(int(row["id"]), _MEMORY.capture_terms(str(row["content"]))) for row in rows]
    vec_rows = []
    for row, emb in zip(rows, embeddings):
        buf = array("f", (float(v) for v in emb))
        vec_rows.append((int(row["id"]), len(buf), buf.tobytes()))
    with conn:
        conn.executemany("DELETE FROM mem_fts WHERE rowid = ?", ids)
        conn.executemany("INSERT INTO mem_fts(rowid, seg_text) VALUES (?, ?)", fts_rows)
        conn.executemany("INSERT OR REPLACE INTO mem_vectors(id, dim, vector) VALUES (?, ?, ?)", vec_rows)
        conn.executemany("UPDATE mem_entries SET embedded = 1 WHERE id = ?", ids)
    return len(vec_rows)


def _embed_one_batch(
    conn: Any,
    limit: int,
    *,
    model: Any | None,
    threads: int | None = None,
) -> int:
    c_threads = resolve_embed_threads(threads)
    if model is None:
        os.environ.setdefault("OMP_NUM_THREADS", str(c_threads))
    try:
        return int(_MEMORY.embed_pending(conn, limit=limit, model=model, threads=c_threads))
    except ModuleNotFoundError:
        if model is None or storage.is_postgres(conn):
            raise
        return _embed_one_batch_stdlib(conn, limit, model=model)


def _embed_receipt(
    *,
    status: str,
    backend: str,
    actor_busy: bool,
    embedded: int,
    batches_completed: int,
    pending_before: int | None,
    remaining_pending: int | None,
    batch_size: int,
    max_items: int,
    max_seconds: float,
    yield_seconds: float = 0.05,
    embed_threads: int = DEFAULT_BATCH_EMBED_THREADS,
    stop_reason: str,
    interrupted: bool,
    started: float,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA, "status": status, "backend": backend, "actor_busy": actor_busy,
        "embedded": embedded, "batches_completed": batches_completed,
        "pending_before": pending_before, "remaining_pending": remaining_pending,
        "batch_size": batch_size, "max_items": max_items, "max_seconds": max_seconds,
        "yield_seconds": yield_seconds, "embed_threads": embed_threads,
        "stop_reason": stop_reason, "interrupted": interrupted,
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
    }


def _run_embed_loop(
    conn: Any,
    *,
    batch_size: int,
    max_items: int,
    max_seconds: float,
    yield_seconds: float = 0.05,
    model: Any | None,
    threads: int | None = None,
) -> tuple[int, int, str, bool]:
    embedded_total, batches_done, interrupted = 0, 0, False
    stop_reason = "max_items_reached" if max_items == 0 else "drained"
    c_yield = max(0.0, min(float(yield_seconds), 5.0))
    c_threads = resolve_embed_threads(threads)
    if model is None:
        os.environ.setdefault("OMP_NUM_THREADS", str(c_threads))
    deadline = time.monotonic() + max_seconds
    while embedded_total < max_items:
        if time.monotonic() >= deadline:
            return embedded_total, batches_done, "time_budget_reached", False
        take = min(batch_size, max_items - embedded_total)
        batch_started = time.monotonic()
        try:
            done = _embed_one_batch(conn, take, model=model, threads=c_threads)
        except KeyboardInterrupt:
            return embedded_total, batches_done, "interrupted", True
        if done <= 0:
            return embedded_total, batches_done, "drained", False
        embedded_total += done
        batches_done += 1
        if embedded_total >= max_items:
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
    return embedded_total, batches_done, stop_reason, interrupted


def embed_pending_bounded(
    home: Path | None = None,
    *,
    batch_size: int = 64,
    max_items: int = 256,
    max_seconds: float = 30.0,
    yield_seconds: float = 0.05,
    model: Any | None = None,
    threads: int | None = None,
) -> dict[str, Any]:
    """Run lock-guarded, time/count-bounded, interruptible, idempotent incremental embedding."""
    started = time.perf_counter()
    c_batch = max(1, min(int(batch_size), 256))
    c_max = max(0, min(int(max_items), 10000))
    c_secs = max(0.5, min(float(max_seconds), 3600.0))
    c_yield = max(0.0, min(float(yield_seconds), 5.0))
    c_threads = resolve_embed_threads(threads)
    resolved_home = Path(home).expanduser().resolve() if home is not None else kb_home()
    target = storage.resolve(resolved_home)
    is_pg = target.backend == "postgres"
    db_path = resolved_home / "memory.db"
    if not is_pg and (_PATH_GUARD.is_reparse_or_symlink(resolved_home) or _PATH_GUARD.is_reparse_or_symlink(db_path) or not db_path.is_file()):
        return _embed_receipt(
            status="unavailable", backend="sqlite", actor_busy=False, embedded=0,
            batches_completed=0, pending_before=0, remaining_pending=0,
            batch_size=c_batch, max_items=c_max, max_seconds=c_secs, yield_seconds=c_yield,
            embed_threads=c_threads, stop_reason="database_unavailable", interrupted=False, started=started,
        )
    with _scoped_kb_home(resolved_home), _MEMORY.embedding_actor_lock() as acquired:
        if not acquired:
            return _embed_receipt(
                status="actor_busy", backend=target.backend, actor_busy=True, embedded=0,
                batches_completed=0, pending_before=None, remaining_pending=None,
                batch_size=c_batch, max_items=c_max, max_seconds=c_secs, yield_seconds=c_yield,
                embed_threads=c_threads, stop_reason="actor_busy", interrupted=False, started=started,
            )
        if model is None:
            os.environ.setdefault("OMP_NUM_THREADS", str(c_threads))
        conn = storage.connect_pg(target) if is_pg else _MEMORY.connect(db_path)
        try:
            pending_before = _count_pending(conn, is_pg)
            embedded_total, batches_done, stop_reason, interrupted = _run_embed_loop(
                conn, batch_size=c_batch, max_items=c_max, max_seconds=c_secs,
                yield_seconds=c_yield, model=model, threads=c_threads,
            )
            remaining = _count_pending(conn, is_pg)
        finally:
            conn.close()
    return _embed_receipt(
        status="interrupted" if interrupted else "ok", backend=target.backend, actor_busy=False,
        embedded=embedded_total, batches_completed=batches_done, pending_before=pending_before,
        remaining_pending=remaining, batch_size=c_batch, max_items=c_max, max_seconds=c_secs,
        yield_seconds=c_yield, embed_threads=c_threads, stop_reason=stop_reason, interrupted=interrupted, started=started,
    )


def inspect_kb_freshness(
    kb_index_stale: bool | None,
    scheduler_health: Mapping[str, Any] | None,
    *,
    runtime_disabled_labels: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Classify KB staleness, separating intentionally disabled schedulers from refresh failures."""
    sched = scheduler_health if isinstance(scheduler_health, Mapping) else {}
    raw_probe = sched.get("process_probe")
    probe = raw_probe if isinstance(raw_probe, Mapping) else sched
    probe_disabled = [str(x) for x in probe.get("disabled_labels", []) if isinstance(x, str) and x] if isinstance(probe.get("disabled_labels"), list) else []
    fallback_disabled = [str(x) for x in (runtime_disabled_labels or ()) if isinstance(x, str) and x]
    disabled_labels = sorted(set(probe_disabled or fallback_disabled))
    raw_failed = probe.get("failed_labels")
    failed_labels = {str(k): str(v) for k, v in raw_failed.items()} if isinstance(raw_failed, Mapping) else {}
    missing_labels = sorted({str(x) for x in probe.get("missing_labels", []) if isinstance(x, str) and x}) if isinstance(probe.get("missing_labels"), list) else []
    retired_labels = sorted({str(x) for x in probe.get("retired_loaded_labels", []) if isinstance(x, str) and x}) if isinstance(probe.get("retired_loaded_labels"), list) else []
    reasons: set[str] = set()
    for container in (sched, probe):
        raw_r = container.get("reasons")
        if isinstance(raw_r, list):
            reasons.update(str(r) for r in raw_r if isinstance(r, str) and r)
    has_failure = bool(failed_labels or missing_labels or retired_labels or (reasons & _FAILURE_REASONS))
    has_disabled = bool(disabled_labels or (reasons & (_DISABLED_ONLY_REASONS - {"scheduler_process_ready"})))
    intentionally_disabled = bool(has_disabled and not has_failure)
    refresh_failed = bool(kb_index_stale is True and has_failure)
    if kb_index_stale is None:
        status = "unavailable"
    elif kb_index_stale is False:
        status = "fresh"
    elif has_failure:
        status = "stale_refresh_failed"
    elif intentionally_disabled:
        status = "stale_scheduler_intentionally_disabled"
    else:
        status = "stale_manual_refresh_needed"
    return {
        "schema": SCHEMA,
        "status": status,
        "kb_index_stale": kb_index_stale,
        "intentionally_disabled_scheduler": intentionally_disabled,
        "refresh_failed": refresh_failed,
        "disabled_labels": disabled_labels,
        "failed_labels": failed_labels,
        "missing_labels": missing_labels,
        "retired_loaded_labels": retired_labels,
        "blocks_interactive": False,
        "recommended_command": "kb-index build",
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_inspect = sub.add_parser("inspect", help="Read-only memory freshness and role-balance diagnostics")
    p_inspect.add_argument("--home", type=Path, help="KB home override")
    p_inspect.add_argument("--json", action="store_true", help="Emit JSON output")
    p_embed = sub.add_parser("embed-batch", help="Run bounded, interruptible incremental embedding")
    p_embed.add_argument("--home", type=Path, help="KB home override")
    p_embed.add_argument("--batch-size", type=int, default=64)
    p_embed.add_argument("--max-items", type=int, default=256)
    p_embed.add_argument("--max-seconds", type=float, default=30.0)
    p_embed.add_argument("--yield-seconds", type=float, default=0.05)
    p_embed.add_argument("--threads", type=int, default=None)
    p_embed.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "inspect":
        report = inspect_memory_freshness(args.home)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return 0 if report.get("status") == "ok" else 1
    receipt = embed_pending_bounded(
        args.home,
        batch_size=args.batch_size,
        max_items=args.max_items,
        max_seconds=args.max_seconds,
        yield_seconds=args.yield_seconds,
        threads=args.threads,
    )
    print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
    return 0 if receipt.get("status") in {"ok", "actor_busy", "interrupted"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
