"""Durable distillation coverage and results in the selected memory store.

The scan cursor means persisted work, never completed distillation. Source rows
and extraction results remain private; Markdown is only an idempotent projection.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
import uuid

try:
    from sulde.loader import load_module as _load_module
    from sulde.storage import routing as _storage_routing
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module
    from sulde.storage import routing as _storage_routing


RULE_VERSION = "distill-v2"
GENERATOR_VERSION = "1"
MAX_ATTEMPTS = 3
LEASE_SECONDS = 720


class StateError(RuntimeError):
    pass


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def source(row: dict[str, Any]) -> dict[str, Any]:
    text = str(row["content"])
    return {
        "id": int(row["id"]),
        "content_hash": str(row.get("content_hash") or hashlib.sha256(text.encode()).hexdigest()),
        "body_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "role": str(row.get("role") or "unknown"),
        "ts": str(row.get("ts") or "unknown"),
    }


def scope(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(row.get(key) or "unknown") for key in
                 ("project", "session_id", "source_host", "task_id", "task_version"))


def clusters(rows: list[dict[str, Any]], max_entries: int, max_chars: int) -> list[list[dict[str, Any]]]:
    """Group by known source identity before applying bounded model windows."""
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in sorted(rows, key=lambda value: int(value["id"])):
        groups.setdefault(scope(row), []).append(row)
    windows = []
    for group in groups.values():
        window: list[dict[str, Any]] = []
        chars = 0
        for row in group:
            length = len(str(row["content"]))
            if length > max_chars:
                if window:
                    windows.append(window)
                    window, chars = [], 0
                windows.append([row])
                continue
            if window and (len(window) >= max_entries or chars + length > max_chars):
                windows.append(window)
                window, chars = [], 0
            window.append(row)
            chars += length
        if window:
            windows.append(window)
    return windows


class Store:
    """Short write transactions; no model, subprocess or network work in a lock."""

    def __init__(self, home: Path, *, initialize: bool = True, target=None):
        self.home = Path(home)
        path = Path(__file__).resolve().parents[2] / "tools/kb-index/storage.py"
        self.storage = _storage_routing if path.is_file() else None
        self.target = target if target is not None else (self.storage.resolve(home=self.home) if self.storage else None)
        self.pg = self.target is not None and self.target.backend == "postgres"
        self.prefix = "curation." if self.pg else ""
        if initialize:
            self.ensure()

    def connect(self, *, readonly: bool = False):
        if self.pg:
            return self.storage.connect_pg(self.target, readonly=readonly)
        path = self.home / "memory.db"
        if not path.is_file():
            raise StateError("memory database unavailable; no empty replacement created")
        connection = sqlite3.connect(path.resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rw"),
                                     uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        if readonly:
            connection.execute("PRAGMA query_only=ON")
        return connection

    def sql(self, query: str) -> str:
        # Only this module's fixed parameterized statements use placeholders.
        return query.replace("?", "%s") if self.pg else query

    @contextmanager
    def write(self):
        connection = self.connect()
        try:
            if self.pg:
                with connection.transaction():
                    yield connection
            else:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    yield connection
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        finally:
            connection.close()

    def ensure(self) -> None:
        # Ordinary writers need data privileges, not repeated schema ownership.
        existing = self.connect(readonly=True)
        try:
            for name in ("distill_meta", "distill_jobs", "distill_coverage"):
                existing.execute(f"SELECT 1 FROM {self.prefix}{name} LIMIT 0")
            return
        except Exception as error:
            if self.pg:
                missing = getattr(error, "sqlstate", None) in {"42P01", "3F000"}
            else:
                missing = isinstance(error, sqlite3.OperationalError) and "no such table" in str(error)
            if not missing:
                raise
        finally:
            existing.close()
        with self.write() as c:
            self.initialize_on(c)

    def initialize_on(self, c) -> None:
        """Explicit initialization inside a caller-owned write transaction."""
        if self.pg:
            c.execute("CREATE SCHEMA IF NOT EXISTS curation")
        for statement in (
            """CREATE TABLE IF NOT EXISTS {p}distill_meta(
                key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS {p}distill_jobs(
                work_key TEXT PRIMARY KEY, scope_json TEXT NOT NULL,
                sources_json TEXT NOT NULL, rule_version TEXT NOT NULL,
                generator_version TEXT NOT NULL, status TEXT NOT NULL,
                lane TEXT NOT NULL DEFAULT 'recent',
                first_id BIGINT NOT NULL, lease_token TEXT,
                lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                retry_after DOUBLE PRECISION NOT NULL DEFAULT 0,
                result_json TEXT, delivery_json TEXT NOT NULL DEFAULT '{}',
                error_code TEXT, created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS {p}distill_coverage(
                entry_id BIGINT NOT NULL, rule_version TEXT NOT NULL,
                generator_version TEXT NOT NULL,
                content_hash TEXT NOT NULL, body_sha256 TEXT NOT NULL,
                work_key TEXT NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY(entry_id, rule_version, generator_version))""",
        ):
            # The empty JSON object is not a format substitution.
            c.execute(statement.replace("{p}", self.prefix))

    def _meta(self, c, key: str) -> str | None:
        row = c.execute(self.sql(f"SELECT value FROM {self.prefix}distill_meta WHERE key=?"), (key,)).fetchone()
        return str(row["value"]) if row else None

    def _set_meta(self, c, key: str, value: str) -> None:
        c.execute(self.sql(f"INSERT INTO {self.prefix}distill_meta(key,value) VALUES (?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value"), (key, value))

    def initialize_cursor(self, legacy_last_id: int) -> int:
        """Legacy coverage is unknown; bootstrap only its known scan boundary."""
        with self.write() as c:
            inserted = c.execute(self.sql(
                f"INSERT INTO {self.prefix}distill_meta(key,value) VALUES ('scan_id',?) ON CONFLICT DO NOTHING"),
                (str(legacy_last_id),))
            if inserted.rowcount == 1:
                self._set_meta(c, "legacy_coverage_unknown_through", str(legacy_last_id))
            return int(self._meta(c, "scan_id"))

    def enqueue_rows(self, rows: list[dict[str, Any]], *, scan_to: int | None = None,
                     max_entries: int = 300, max_chars: int = 40_000, lane: str = "recent",
                     skipped: tuple[int, int] | None = None) -> list[str]:
        now = time.time()
        with self.write() as c:
            new = []
            for row in rows:
                ref = source(row)
                known = c.execute(self.sql(f"SELECT content_hash,body_sha256 FROM {self.prefix}distill_coverage "
                                           "WHERE entry_id=? AND rule_version=? AND generator_version=?"),
                                  (ref["id"], RULE_VERSION, GENERATOR_VERSION)).fetchone()
                if known:
                    if known["content_hash"] != ref["content_hash"] or known["body_sha256"] != ref["body_sha256"]:
                        raise StateError(f"source changed: entry {ref['id']}")
                    continue
                new.append(row)
            keys = []
            for group in clusters(new, max_entries, max_chars):
                refs = [source(row) for row in group]
                identity = {"scope": scope(group[0]), "sources": refs,
                            "rule": RULE_VERSION, "generator": GENERATOR_VERSION}
                key = digest(identity)
                status = "deferred" if any(len(str(row["content"])) > max_chars for row in group) else "queued"
                c.execute(self.sql(f"INSERT INTO {self.prefix}distill_jobs "
                                   "(work_key,scope_json,sources_json,rule_version,generator_version,status,lane,first_id,error_code,created_at,updated_at) "
                                   "VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(work_key) DO NOTHING"),
                          (key, canonical(identity["scope"]), canonical(refs), RULE_VERSION,
                           GENERATOR_VERSION, status, lane, refs[0]["id"],
                           "source_exceeds_window" if status == "deferred" else None, now, now))
                for ref in refs:
                    c.execute(self.sql(f"INSERT INTO {self.prefix}distill_coverage "
                                       "(entry_id,rule_version,generator_version,content_hash,body_sha256,work_key,status) "
                                       "VALUES (?,?,?,?,?,?,?)"),
                              (ref["id"], RULE_VERSION, GENERATOR_VERSION, ref["content_hash"], ref["body_sha256"], key, status))
                keys.append(key)
            if skipped is not None:
                self._register_range(c, skipped[0], skipped[1])
            if scan_to is not None:
                previous = int(self._meta(c, "scan_id") or "0")
                if scan_to < previous:
                    raise StateError("scan cursor cannot regress")
                self._set_meta(c, "scan_id", str(scan_to))
            return keys

    def _register_range(self, c, start: int, end: int) -> str:
        if type(start) is not int or type(end) is not int or not 0 <= start <= end:
            raise StateError("invalid backfill range")
        key = "backfill:" + digest([start, end, RULE_VERSION, GENERATOR_VERSION])
        if self._meta(c, key) is None:
            self._set_meta(c, key, canonical({"cursor": start, "end": end, "created_at": time.time(),
                                               "rule_version": RULE_VERSION, "generator_version": GENERATOR_VERSION}))
        return key

    def register_range(self, start: int, end: int, *, validate=None) -> str:
        # Maintenance callers may bind the target inside this transaction.
        # The optional check also works without changing ordinary worker calls.
        with self.write() as c:
            if validate is not None:
                validate(c)
            return self._register_range(c, start, end)

    def preferred_lane(self) -> str:
        c = self.connect(readonly=True)
        try:
            return self._meta(c, "next_lane") or "recent"
        finally:
            c.close()

    def ranges(self, *, include_complete: bool = False) -> list[tuple[str, int, int]]:
        c = self.connect(readonly=True)
        try:
            rows = c.execute(f"SELECT key,value FROM {self.prefix}distill_meta WHERE key LIKE 'backfill:%'").fetchall()
            rows = sorted(rows, key=lambda row: (json.loads(row["value"]).get("created_at", 0), row["key"]))
            result = []
            for row in rows:
                value = json.loads(row["value"])
                if value.get("rule_version") != RULE_VERSION or value.get("generator_version") != GENERATOR_VERSION:
                    continue
                if include_complete or int(value["cursor"]) < int(value["end"]):
                    result.append((row["key"], int(value["cursor"]), int(value["end"])))
            return result
        finally:
            c.close()

    def advance_range(self, key: str, cursor: int, end: int) -> None:
        # Call only after enqueue_rows committed. A crash between these writes
        # re-scans metadata but existing coverage prevents duplicate work.
        with self.write() as c:
            previous = json.loads(self._meta(c, key) or "{}")
            if not previous or int(previous["end"]) != end or not int(previous["cursor"]) <= cursor <= end:
                raise StateError("backfill cursor conflict")
            self._set_meta(c, key, canonical({**previous, "cursor": cursor, "end": end}))

    def claim(self, *, now: float | None = None, lease_seconds: float = LEASE_SECONDS,
              lane: str | None = None) -> dict[str, Any] | None:
        now = time.time() if now is None else now
        with self.write() as c:
            query = (f"SELECT * FROM {self.prefix}distill_jobs WHERE rule_version=? AND generator_version=? AND attempts<? "
                     "AND ((status IN ('queued','failed') AND retry_after<=?) "
                     "OR (status='processing' AND lease_until<=?))")
            parameters: list[Any] = [RULE_VERSION, GENERATOR_VERSION, MAX_ATTEMPTS, now, now]
            if lane is not None:
                query += " AND lane=?"
                parameters.append(lane)
            query += " ORDER BY first_id,work_key LIMIT 1"
            if self.pg:
                query += " FOR UPDATE SKIP LOCKED"
            row = c.execute(self.sql(query), parameters).fetchone()
            if row is None:
                return None
            job = dict(row)
            token = uuid.uuid4().hex
            c.execute(self.sql(f"UPDATE {self.prefix}distill_jobs SET status='processing',lease_token=?,"
                               "lease_until=?,attempts=attempts+1,updated_at=? WHERE work_key=?"),
                      (token, now + lease_seconds, now, job["work_key"]))
            return {**job, "lease_token": token, "lease_until": now + lease_seconds,
                    "attempts": int(job["attempts"]) + 1,
                    "sources": json.loads(job["sources_json"])}

    def finish(self, key: str, token: str, result: dict[str, Any], *, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.write() as c:
            update = c.execute(self.sql(f"UPDATE {self.prefix}distill_jobs SET status='processed',result_json=?,"
                                        "lease_token=NULL,lease_until=0,error_code=NULL,updated_at=? "
                                        "WHERE work_key=? AND status='processing' AND lease_token=? AND lease_until>?"),
                               (canonical(result), now, key, token, now))
            if update.rowcount != 1:
                raise StateError("stale distillation lease")
            c.execute(self.sql(f"UPDATE {self.prefix}distill_coverage SET status='processed' WHERE work_key=?"), (key,))
            row = c.execute(self.sql(f"SELECT lane FROM {self.prefix}distill_jobs WHERE work_key=?"), (key,)).fetchone()
            self._set_meta(c, "next_lane", "backfill" if row["lane"] == "recent" else "recent")

    def fail(self, key: str, token: str, error_code: str, *, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.write() as c:
            c.execute(self.sql(f"UPDATE {self.prefix}distill_jobs SET status='failed',lease_token=NULL,lease_until=0,"
                               "retry_after=?,error_code=?,updated_at=? WHERE work_key=? AND lease_token=? AND status='processing'"),
                      (now + 300, error_code[:100], now, key, token))

    def completed(self, *, limit: int = 100, include_delivered: bool = False) -> list[dict[str, Any]]:
        c = self.connect(readonly=True)
        try:
            parameters = [limit] if include_delivered else ['%"markdown":"done"%', limit]
            return [{**dict(row), "result": json.loads(row["result_json"]),
                     "delivery": json.loads(row["delivery_json"])} for row in c.execute(
                self.sql(f"SELECT * FROM {self.prefix}distill_jobs WHERE status='processed' "
                         + ("" if include_delivered else "AND delivery_json NOT LIKE ? ")
                         + "ORDER BY first_id,work_key LIMIT ?"), parameters)]
        finally:
            c.close()

    def get(self, work_key: str) -> dict[str, Any] | None:
        """Machine-readable provenance bridge for qualified candidate consumers."""
        c = self.connect(readonly=True)
        try:
            row = c.execute(self.sql(f"SELECT * FROM {self.prefix}distill_jobs WHERE work_key=?"), (work_key,)).fetchone()
            if row is None:
                return None
            return {**dict(row), "scope": json.loads(row["scope_json"]),
                    "sources": json.loads(row["sources_json"]),
                    "result": json.loads(row["result_json"]) if row["result_json"] else None,
                    "delivery": json.loads(row["delivery_json"])}
        finally:
            c.close()

    def delivery(self, key: str, *, expected: dict[str, Any] | None = None, **changes: Any) -> bool:
        with self.write() as c:
            query = f"SELECT delivery_json FROM {self.prefix}distill_jobs WHERE work_key=?"
            row = c.execute(self.sql(query + (" FOR UPDATE" if self.pg else "")), (key,)).fetchone()
            if row is None:
                raise StateError("unknown distillation work")
            current = json.loads(row["delivery_json"])
            if expected is not None and current != expected:
                return False
            value = {**current, **changes}
            updated = c.execute(self.sql(f"UPDATE {self.prefix}distill_jobs SET delivery_json=? WHERE work_key=? AND delivery_json=?"),
                                (canonical(value), key, row["delivery_json"]))
            return updated.rowcount == 1

    def summary(self, *, include_stages: bool = False) -> dict[str, Any]:
        c = self.connect(readonly=True)
        try:
            # Read one snapshot, so a concurrent finish cannot make scan and
            # processed counts appear to describe different moments.
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" if self.pg else "BEGIN")
            scan = int(self._meta(c, "scan_id") or 0)
            legacy = int(self._meta(c, "legacy_coverage_unknown_through") or 0)
            counts = {row["status"]: int(row["n"]) for row in c.execute(
                self.sql(f"SELECT status,COUNT(*) AS n FROM {self.prefix}distill_coverage WHERE rule_version=? AND generator_version=? GROUP BY status"),
                (RULE_VERSION, GENERATOR_VERSION))}
            jobs = {row["status"]: int(row["n"]) for row in c.execute(
                self.sql(f"SELECT status,COUNT(*) AS n FROM {self.prefix}distill_jobs WHERE rule_version=? AND generator_version=? GROUP BY status"),
                (RULE_VERSION, GENERATOR_VERSION))}
            ranges = [json.loads(row["value"]) for row in c.execute(
                f"SELECT value FROM {self.prefix}distill_meta WHERE key LIKE 'backfill:%'")]
            pending_ranges = sum(int(value["cursor"]) < int(value["end"]) for value in ranges
                                 if value.get("rule_version") == RULE_VERSION
                                 and value.get("generator_version") == GENERATOR_VERSION)
            # A frontier is an ID boundary, never an ID-difference row count.
            table = "memory.mem_entries" if self.pg else "mem_entries"
            boundary = c.execute(self.sql(
                f"SELECT MIN(m.id) AS id FROM {table} m LEFT JOIN {self.prefix}distill_coverage d "
                "ON d.entry_id=m.id AND d.rule_version=? AND d.generator_version=? WHERE m.id>? AND m.id<=? "
                "AND m.role IN ('user','assistant','summary') AND (d.status IS NULL OR d.status<>'processed')"),
                (RULE_VERSION, GENERATOR_VERSION, legacy, scan)).fetchone()["id"]
            query = f"SELECT MAX(id) AS id FROM {table} WHERE id>? AND id<=? AND role IN ('user','assistant','summary')"
            parameters = [legacy, scan]
            if boundary is not None:
                query += " AND id<?"
                parameters.append(int(boundary))
            frontier = c.execute(self.sql(query), parameters).fetchone()["id"]
            result = {"scan_id": scan, "processed_id": int(frontier) if frontier is not None else legacy,
                    "legacy_coverage_unknown_through": legacy,
                    "coverage": counts, "jobs": jobs, "pending_ranges": pending_ranges,
                    "tracked_coverage_complete": boundary is None and not pending_ranges and not any(
                        key != "processed" and count for key, count in counts.items()),
                    "coverage_scope": "registered_sources_only; legacy and pending ranges are not processed"}
            if include_stages:
                review = _load_module(Path(__file__).with_name("distill_review.py"), name="distill_review")
                result["stages"] = review.stages(self, c, RULE_VERSION, GENERATOR_VERSION)
            return result
        finally:
            c.close()
