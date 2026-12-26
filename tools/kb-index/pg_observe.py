"""Read-only PostgreSQL projections for existing diagnostics; never initialize."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
import os

try:
    from sulde.storage import routing as _storage_routing
except ImportError:
    import storage as _storage_routing


@lru_cache(maxsize=1)
def storage_runtime():
    return _storage_routing


def configured(home: Path) -> bool:
    path = home / "storage.json"
    return bool(os.environ.get("SULDE_STORAGE_CONFIG")) or path.exists() or path.is_symlink()


def target_for(home: Path):
    return storage_runtime().resolve(home)


@contextmanager
def connection(home: Path):
    target = target_for(home)
    if target.backend != "postgres":
        raise ValueError("PostgreSQL observer requires PostgreSQL target")
    database = storage_runtime().connect_pg(target, readonly=True)
    try:
        database.execute("SET LOCAL statement_timeout = 250")
        yield target, database
    finally:
        database.close()


def identity(home: Path) -> dict:
    target = target_for(home)
    return {"storage_backend": target.backend, "storage_store_id": target.store_id,
            "storage_routing_epoch": target.routing_epoch,
            "knowledge_locator": target.database(), "memory_locator": target.database("memory")}


def knowledge(home: Path) -> dict:
    with connection(home) as (_, database):
        documents = database.execute("SELECT count(*) AS n FROM knowledge.knowledge_documents").fetchone()["n"]
        chunks = database.execute("SELECT count(*) AS n FROM knowledge.chunks").fetchone()["n"]
        edges = database.execute("SELECT count(*) AS n FROM knowledge.edges").fetchone()["n"]
        fingerprint = database.execute("SELECT value FROM knowledge.meta WHERE key='knowledge_fingerprint'").fetchone()
    return {"kb_docs": int(documents), "kb_chunks": int(chunks), "kb_edges": int(edges),
            "kb_index_fingerprint": fingerprint["value"] if fingerprint else None}


def memory(home: Path, now: datetime) -> dict:
    lower = now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    upper = lower + timedelta(days=1)
    with connection(home) as (_, database):
        counts = database.execute("""SELECT count(*) AS total,
            count(*) FILTER(WHERE embedded=0) AS pending,
            count(*) FILTER(WHERE source_host='claude' OR session_id LIKE 'claude:%%' OR left(session_id,7)='claude_') AS claude,
            count(*) FILTER(WHERE source_host='codex' OR session_id LIKE 'codex:%%' OR left(session_id,6)='codex_') AS codex,
            count(*) FILTER(WHERE source_host='agy' OR session_id LIKE 'agy:%%' OR left(session_id,4)='agy_') AS agy,
            count(*) FILTER(WHERE source_host='import') AS imported,
            count(*) FILTER(WHERE source_host='unknown' AND session_id NOT LIKE 'claude:%%' AND left(session_id,7)<>'claude_'
                AND session_id NOT LIKE 'codex:%%' AND left(session_id,6)<>'codex_'
                AND session_id NOT LIKE 'agy:%%' AND left(session_id,4)<>'agy_') AS unknown,
            count(*) FILTER(WHERE ts::timestamptz >= %s AND ts::timestamptz < %s) AS today
            FROM memory.mem_entries""", (lower, upper)).fetchone()
        latest = database.execute("SELECT ts FROM memory.mem_entries ORDER BY id DESC LIMIT 1").fetchone()
    timestamp = datetime.fromisoformat(latest["ts"].replace("Z", "+00:00")) if latest else None
    if timestamp is not None and timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return {"mem_total": int(counts["total"]), "mem_today": int(counts["today"]),
            "mem_pending_embedding": int(counts["pending"]), "mem_claude": int(counts["claude"]),
            "mem_codex": int(counts["codex"]), "mem_agy": int(counts["agy"]),
            "mem_import": int(counts["imported"]),
            "mem_unknown_source": int(counts["unknown"]),
            "mem_last_capture_ts": timestamp.isoformat() if timestamp else None,
            "mem_last_capture_age_seconds": max(0, int((now - timestamp).total_seconds())) if timestamp else None}


def increment(home: Path, since: str | None) -> dict:
    with connection(home) as (target, database):
        clause = " WHERE ts::timestamptz > %s::timestamptz" if since else ""
        arguments = (since,) if since else ()
        rows = database.execute("SELECT project,count(*) AS n FROM memory.mem_entries" + clause + " GROUP BY project ORDER BY project", arguments).fetchall()
        edges = database.execute("SELECT count(*) AS n FROM memory.mem_edges" + clause, arguments).fetchone()["n"]
        total = database.execute("SELECT count(*) AS n FROM memory.mem_entries").fetchone()["n"]
        total_edges = database.execute("SELECT count(*) AS n FROM memory.mem_edges").fetchone()["n"]
    projects = {row["project"]: int(row["n"]) for row in rows}
    return {"status": "available", "scope": "ts > since" if since else "all rows (first beat)",
            "since": since, "collected_at": datetime.now(timezone.utc).isoformat(),
            "source": target.database("memory") + ":mem_entries,mem_edges",
            "storage_backend": target.backend, "storage_store_id": target.store_id,
            "semantics": "window_increment_not_inventory", "total_entries": int(total),
            "total_edges": int(total_edges), "mem_entries": {"count": sum(projects.values()), "projects": projects},
            "mem_edges": {"count": int(edges)}}


def brief(home: Path, projects: tuple[str, str]) -> tuple:
    with connection(home) as (_, database):
        latest = database.execute("SELECT content,ts FROM memory.mem_entries WHERE project IN (%s,%s) "
                                  "AND role='assistant' ORDER BY ts::timestamptz DESC,id DESC LIMIT 1", projects).fetchone()
        edges = database.execute("SELECT g.src,g.rel,g.dst FROM memory.mem_edges g JOIN memory.mem_entries e ON e.id=g.entry_id "
                                 "WHERE e.project IN (%s,%s) ORDER BY g.ts DESC,g.id DESC LIMIT 3", projects).fetchall()
    return (latest["content"] if latest else "", latest["ts"] if latest else "",
            [(row["src"], row["rel"], row["dst"]) for row in edges])


def graph_edges(home: Path) -> list[dict]:
    with connection(home) as (_, database):
        rows = database.execute("SELECT g.id,g.src,g.rel,g.dst,g.entry_id,g.extracted_by,g.confidence,e.content,"
                                "g.ts,g.truth_status,g.truth_source_sha256 FROM memory.mem_edges g "
                                "LEFT JOIN memory.mem_entries e ON e.id=g.entry_id ORDER BY g.id").fetchall()
    return [dict(row) for row in rows]
