"""Explicit, isolated SQLite→PostgreSQL migration and sealed logical backups.

No profile switch, model call, shell credential transport or implicit fallback.
SQLite snapshots are individually consistent; they are not a cross-file atomic
snapshot. The caller must drain identified writers before a final delta.
"""
from __future__ import annotations

import base64
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

try:
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
    from sulde.storage import routing as storage
except ImportError:
    import storage as _storage_bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
    from sulde.storage import routing as storage

ROOT = Path(__file__).resolve().parents[2]
IDENT = re.compile(r"^[a-z][a-z0-9_]*$")
TABLES = {
    "memory": {
        name: "memory." + name for name in (
            "mem_entries", "mem_entry_sources", "mem_vectors", "mem_capture_state",
            "mem_entities", "mem_edges", "mem_annotation_receipts", "mem_corrections")
    } | {name: "curation." + name for name in ("distill_meta", "distill_jobs", "distill_coverage",
                                                "qualifications", "qualification_budget")},
    "knowledge": {name: "knowledge." + name for name in (
        "knowledge_documents", "knowledge_revisions", "chunks", "vectors", "edges", "manifest", "meta",
        "operations", "reservations")} | {"knowledge_operations": "knowledge.operations",
                                           "knowledge_reservations": "knowledge.reservations"},
}
ORDER = list(dict.fromkeys(target for group in TABLES.values() for target in group.values()))
INTERNAL = {"curation.migration_runs", "curation.migration_rows", "curation.migration_source_map"}
ALLOWED = set(ORDER) | INTERNAL | {"curation.publish_jobs", "curation.store_meta"}


class MigrationError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(code + (": " + detail if detail else ""))


def encoded(value: Any) -> Any:
    if value is None or type(value) in (bool, int):
        return value
    if isinstance(value, str):
        if "\0" in value:
            raise MigrationError("nul_text")
        try:
            value.encode("utf-8", "strict")
        except UnicodeError:
            raise MigrationError("invalid_utf8") from None
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$bytes": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, datetime):
        return {"$datetime": value.isoformat()}
    if isinstance(value, date):
        return {"$date": value.isoformat()}
    if isinstance(value, Decimal):
        return {"$decimal": str(value)}
    if type(value) is float and math.isfinite(value):
        return value
    raise MigrationError("unsupported_value_type", type(value).__name__)


def decoded(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$bytes"}:
            return base64.b64decode(value["$bytes"], validate=True)
        if set(value) == {"$datetime"}:
            return datetime.fromisoformat(value["$datetime"])
        if set(value) == {"$date"}:
            return date.fromisoformat(value["$date"])
        if set(value) == {"$decimal"}:
            return Decimal(value["$decimal"])
        raise MigrationError("invalid_typed_value")
    encoded(value)  # Validate scalar values before sending them to PostgreSQL.
    return value


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def row_data(row: dict) -> dict:
    return {str(key): encoded(value) for key, value in row.items()}


def file_hash(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def private_write(path: Path, value: Any) -> None:
    descriptor = path.open("x", encoding="utf-8")
    path.chmod(0o600)
    with descriptor:
        descriptor.write(canonical(value) + "\n")
        descriptor.flush()
        os.fsync(descriptor.fileno())
    if hasattr(os, "O_DIRECTORY"):
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _name(value: str) -> str:
    if not isinstance(value, str) or not IDENT.fullmatch(value):
        raise MigrationError("invalid_identifier")
    return '"' + value + '"'


def _table(value: str) -> str:
    if value not in ALLOWED:
        raise MigrationError("unsupported_target_table", value)
    return ".".join(_name(part) for part in value.split("."))


def _sqlite_inventory(path: Path) -> dict:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise MigrationError("sqlite_integrity_failed")
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise MigrationError("sqlite_foreign_key_failed")
        tables = {}
        for declaration in connection.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"):
            name = declaration["name"]
            if name.startswith("sqlite_"):
                continue
            _name(name)
            columns = [dict(row) for row in connection.execute(f"PRAGMA table_info({_name(name)})")]
            primary = [row["name"] for row in sorted(columns, key=lambda row: row["pk"]) if row["pk"]]
            derived = name.startswith(("mem_fts", "chunks_fts"))
            if not primary:
                if not derived:
                    raise MigrationError("missing_primary_key", name)
                primary = ["_rowid_"]
            entries = {}
            for row in connection.execute(f"SELECT " + ("rowid AS _rowid_,*" if primary == ["_rowid_"] else "*") + f" FROM {_name(name)}"):
                data = row_data(dict(row))
                key = canonical([data[column] for column in primary])
                entries[key] = {"sha256": digest(data)}
            tables[name] = {"columns": [row["name"] for row in columns], "primary_key": primary,
                            "derived": derived, "rows": entries, "count": len(entries),
                            "sha256": digest(entries), "ddl_sha256": digest(declaration["sql"])}
        return tables
    except sqlite3.OperationalError as error:
        if "decode" in str(error).lower() or "utf-8" in str(error).lower():
            raise MigrationError("invalid_utf8") from None
        raise MigrationError("sqlite_read_failed", type(error).__name__) from None
    finally:
        connection.close()


def snapshot_sqlite(sources: dict[str, Path], bundle_dir: Path, *, source_store_id: str) -> dict:
    """Preserve originals and seal complete per-file backup-API snapshots last."""
    if not sources or set(sources) - set(TABLES) or not isinstance(source_store_id, str) or not 1 <= len(source_store_id) <= 128:
        raise MigrationError("invalid_source_declaration")
    encoded(source_store_id)
    directory = Path(bundle_dir)
    directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    items = {}
    for domain, path in sorted(sources.items()):
        source = Path(path).resolve()
        if not source.is_file():
            raise MigrationError("source_missing", domain)
        destination = directory / f"{domain}.sqlite"
        original = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
        copy = sqlite3.connect(destination)
        try:
            original.backup(copy)
            # The sealed snapshot is standalone, including for a read-only
            # restore host that cannot manufacture WAL/SHM sidecars.
            copy.execute("PRAGMA journal_mode=DELETE")
        finally:
            copy.close()
            original.close()
        destination.chmod(0o600)
        items[domain] = {"file": destination.name, "sha256": file_hash(destination),
                         "source_identity": hashlib.sha256(str(source).encode()).hexdigest(),
                         "tables": _sqlite_inventory(destination)}
    result = {"schema": "sulde-sqlite-snapshot-v1", "source_store_id": source_store_id,
              "created_at": datetime.now(timezone.utc).isoformat(), "consistency": "per_sqlite_file_only",
              "sources": items}
    result["manifest_sha256"] = digest(result)
    private_write(directory / "sealed.json", result)
    return result


def _sealed(directory: Path, schema: str) -> dict:
    path = directory / "sealed.json"
    if path.is_symlink() or not path.is_file():
        raise MigrationError("unsealed_bundle")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        identity = value.pop("manifest_sha256", None)
        if value.get("schema") != schema or identity != digest(value):
            raise MigrationError("manifest_digest_mismatch")
    except (OSError, UnicodeError, ValueError, AttributeError) as error:
        if isinstance(error, MigrationError):
            raise
        raise MigrationError("invalid_manifest") from None
    value["manifest_sha256"] = identity
    return value


def _snapshot_rows(directory: Path, manifest: dict):
    for domain, source in manifest["sources"].items():
        if domain not in TABLES or source["file"] != f"{domain}.sqlite":
            raise MigrationError("invalid_snapshot_component")
        path = directory / source["file"]
        if not path.is_file():
            raise MigrationError("snapshot_component_missing", domain)
        if path.is_symlink() or file_hash(path) != source["sha256"]:
            raise MigrationError("snapshot_digest_mismatch", domain)
        if _sqlite_inventory(path) != source["tables"]:
            raise MigrationError("snapshot_inventory_mismatch", domain)
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            for name, table in source["tables"].items():
                if table["derived"]:
                    continue
                if name not in TABLES[domain]:
                    raise MigrationError("unsupported_source_table", domain + "." + name)
                rows = [dict(row) for row in connection.execute(f"SELECT * FROM {_name(name)}")]
                yield domain, name, TABLES[domain][name], table, rows
        finally:
            connection.close()


def _validate_rows(target_table: str, rows: list[dict]) -> None:
    for row in rows:
        row_data(row)
        # Timestamp originals are text in both stores. Unknown/naive historical
        # values remain raw and are reported as unknown by read projections.
        # They are not repaired, assigned a timezone, or silently dropped.
        if target_table in {"knowledge.knowledge_documents", "knowledge.knowledge_revisions"}:
            if __package__:
                from . import document_store
            else:
                import document_store
            item = document_store.original(row["source_path"], row["content"],row["origin"],row["source_ref"],row["revision"])
            if item.document.sha256 != row["sha256"] or item.document.doc_id != row["doc_id"]:
                raise MigrationError("knowledge_original_integrity_mismatch",target_table)
        if target_table in {"memory.mem_vectors", "knowledge.vectors"}:
            dim = row.get("dim")
            blob = row.get("vector" if target_table.startswith("memory") else "emb")
            if type(dim) is not int or not 1 <= dim <= 16000 or not isinstance(blob, bytes) or len(blob) != dim * 4:
                raise MigrationError("invalid_vector_dimension", target_table)
            import struct
            if not all(math.isfinite(value) for value in struct.unpack("<" + "f" * dim, blob)):
                raise MigrationError("invalid_vector_value", target_table)


def preflight(bundle_dir: Path) -> dict:
    """No PostgreSQL mutation; incompatible source data is never silently fixed."""
    try:
        manifest = _sealed(Path(bundle_dir), "sulde-sqlite-snapshot-v1")
        counts = {}
        for _domain, _name, target, _table_info, rows in _snapshot_rows(Path(bundle_dir), manifest):
            _validate_rows(target, rows)
            counts[target] = len(rows)
        return {"status": "ready", "counts": counts, "blockers": [],
                "manifest_sha256": manifest["manifest_sha256"], "consistency": manifest["consistency"]}
    except MigrationError as error:
        return {"status": "blocked", "blockers": [{"code": error.code}], "applied": False}


def _ensure(connection) -> None:
    connection.execute("""CREATE TABLE IF NOT EXISTS curation.migration_runs(
        run_id text PRIMARY KEY,source_store_id text NOT NULL,source_set_json text NOT NULL,
        manifest_sha256 text NOT NULL,manifest_json text NOT NULL,status text NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now())""")
    connection.execute("""CREATE TABLE IF NOT EXISTS curation.migration_rows(
        run_id text NOT NULL,source_domain text NOT NULL,source_table text NOT NULL,pk_json text NOT NULL,
        row_sha256 text NOT NULL,target_table text NOT NULL,target_columns text NOT NULL,
        target_sha256 text NOT NULL,PRIMARY KEY(run_id,source_domain,source_table,pk_json))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS curation.migration_source_map(
        legacy_store_id text NOT NULL,source_domain text NOT NULL,source_table text NOT NULL,legacy_pk_json text NOT NULL,
        target_table text NOT NULL,target_pk_json text NOT NULL,run_id text NOT NULL,
        PRIMARY KEY(legacy_store_id,source_domain,source_table,legacy_pk_json))""")


def _pg_tables(connection) -> list[str]:
    return [row["table_schema"] + "." + row["table_name"] for row in connection.execute(
        "SELECT table_schema,table_name FROM information_schema.tables WHERE table_type='BASE TABLE' "
        "AND table_schema IN ('memory','knowledge','curation') ORDER BY table_schema,table_name")]


def _columns(connection, table: str) -> dict:
    schema, name = table.split(".")
    return {row["column_name"]: dict(row) for row in connection.execute(
        "SELECT column_name,udt_name,is_nullable,column_default,is_identity FROM information_schema.columns "
        "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position", (schema, name))}


def _primary(connection, table: str) -> list[str]:
    schema, name = table.split(".")
    return [row["column_name"] for row in connection.execute(
        "SELECT k.column_name FROM information_schema.table_constraints t "
        "JOIN information_schema.key_column_usage k ON k.constraint_name=t.constraint_name "
        "AND k.constraint_schema=t.constraint_schema WHERE t.constraint_type='PRIMARY KEY' "
        "AND t.table_schema=%s AND t.table_name=%s ORDER BY k.ordinal_position", (schema, name))]


def _empty(connection) -> bool:
    defaults = {"knowledge_revision": "0", "knowledge_store_schema": "1", "schema_version": "3"}
    for name in _pg_tables(connection):
        if name == "curation.migration_runs" or name == "curation.store_meta":
            continue
        if name == "knowledge.meta":
            if any(defaults.get(row["key"]) != row["value"] for row in connection.execute("SELECT * FROM knowledge.meta")):
                return False
        elif connection.execute(f"SELECT 1 FROM {_table(name)} LIMIT 1").fetchone():
            return False
    return True


def _ensure_extra(connection, target, tables: set[str]) -> None:
    if "memory.mem_corrections" in tables:
        _load_module(Path(__file__).with_name("memory_current.py"), name="memory_current").initialize(connection)
    if any(table.startswith("curation.distill_") for table in tables):
        runtime = _load_runtime_module("scripts/kb/distill_state.py", name="distill_state")
        state = runtime.Store(target.home, initialize=False, target=target)
        if not state.pg or state.target.store_id != target.store_id:
            raise MigrationError("target_configuration_differs")
        state.initialize_on(connection)
    if tables & {"curation.qualifications", "curation.qualification_budget"}:
        runtime = _load_runtime_module("scripts/kb/sediment_state.py", name="sediment_state")
        runtime.State(target.home, target=target).initialize_on(connection)


def _target_row(table: str, row: dict) -> dict:
    result = dict(row)
    if table in {"memory.mem_vectors", "knowledge.vectors"}:
        # Original bytes remain recoverable. Unknown model provenance cannot
        # become an active pgvector space just because its dimension matches.
        result.update(model_id=str(row.get("model_id") or "unknown"), embedding=None,
                      source_hash=str(row.get("source_hash") or ""))
    if table in {"memory.mem_entries", "knowledge.chunks"}:
        if "seg_text" not in result:
            rules = _load_module(Path(__file__).with_name("memory.py"), name="memory")
            result["seg_text"] = rules.segmented(str(row["content" if table.startswith("memory") else "text"]))
    return result


def _compatible(row: dict, columns: dict, table: str) -> None:
    for name, value in row.items():
        spec = columns[name]
        if value is None:
            if spec["is_nullable"] == "NO":
                raise MigrationError("null_required_column", table + "." + name)
        elif spec["udt_name"] in {"text", "varchar", "tsvector", "vector"} and not isinstance(value, str):
            raise MigrationError("target_type_mismatch", table + "." + name)
        elif spec["udt_name"] in {"int8", "int4", "int2"}:
            bits = {"int8": 64, "int4": 32, "int2": 16}[spec["udt_name"]]
            if type(value) is not int or not -(2 ** (bits - 1)) <= value < 2 ** (bits - 1):
                raise MigrationError("target_integer_out_of_range", table + "." + name)
        elif spec["udt_name"] == "bytea" and not isinstance(value, bytes):
            raise MigrationError("target_type_mismatch", table + "." + name)


def _where(primary: list[str], key: list) -> tuple[str, list]:
    if not primary or len(primary) != len(key):
        raise MigrationError("primary_key_mismatch")
    return " AND ".join(_name(column) + "=%s" for column in primary), [decoded(value) for value in key]


def _write_row(connection, table: str, primary: list[str], row: dict) -> None:
    names = list(row)
    columns = ",".join(_name(name) for name in names)
    marks = ",".join("%s" for _ in names)
    values = [row[name] for name in names]
    if "seg_text" in row and "search" not in row and table in {"memory.mem_entries", "knowledge.chunks"}:
        columns += ',"search"'
        marks += ",to_tsvector('simple',%s)"
        values.append(row["seg_text"])
    updates = [name for name in names if name not in primary]
    conflict = "DO UPDATE SET " + ",".join(_name(name) + "=excluded." + _name(name) for name in updates) if updates else "DO NOTHING"
    connection.execute(f"INSERT INTO {_table(table)} ({columns}) VALUES ({marks}) ON CONFLICT "
                       f"({','.join(_name(name) for name in primary)}) {conflict}", values)
    if "seg_text" in row and "search" not in row and table in {"memory.mem_entries", "knowledge.chunks"}:
        where, parameters = _where(primary, [encoded(row[name]) for name in primary])
        connection.execute(f"UPDATE {_table(table)} SET search=to_tsvector('simple',seg_text) WHERE {where}", parameters)


def _reset_sequences(connection) -> None:
    for table in ("memory.mem_entries", "memory.mem_edges"):
        maximum = int(connection.execute(f"SELECT COALESCE(MAX(id),0) AS n FROM {_table(table)}").fetchone()["n"])
        sequence = connection.execute("SELECT pg_get_serial_sequence(%s,'id') AS name", (table,)).fetchone()["name"]
        if sequence:
            connection.execute("SELECT setval(%s::regclass,%s,%s)", (sequence, max(1, maximum), maximum > 0))


def migrate(bundle_dir: Path, target, *, run_id: str, dry_run: bool = False,
            final: bool = False, writers_drained: bool = False, failpoint=None) -> dict:
    """One declared source set only; same-run deltas include updates and deletes."""
    if target.backend != "postgres" or not isinstance(run_id, str) or not 1 <= len(run_id) <= 128:
        raise MigrationError("invalid_migration_target_or_run")
    encoded(run_id)
    if final and writers_drained is not True:
        raise MigrationError("writers_not_drained")
    directory = Path(bundle_dir)
    manifest = _sealed(directory, "sulde-sqlite-snapshot-v1")
    check = preflight(directory)
    if check["status"] != "ready":
        raise MigrationError(check["blockers"][0]["code"])
    groups = list(_snapshot_rows(directory, manifest))
    connection = storage.connect_pg(target, readonly=dry_run)
    try:
        with connection.transaction():
            if not dry_run:
                connection.execute("SELECT pg_advisory_xact_lock(713047182)")
                _ensure(connection)
            exists = "curation.migration_runs" in _pg_tables(connection)
            previous = connection.execute("SELECT * FROM curation.migration_runs WHERE run_id=%s", (run_id,)).fetchone() if exists else None
            source_set = canonical({domain: source["source_identity"] for domain, source in manifest["sources"].items()})
            if previous:
                if previous["source_store_id"] != manifest["source_store_id"] or previous["source_set_json"] != source_set:
                    raise MigrationError("migration_source_conflict")
            missing = sorted({group[2] for group in groups if group[2].startswith("curation.distill_")
                              or group[2].startswith("curation.qualification")
                              or group[2] == "memory.mem_corrections"} - set(_pg_tables(connection)))
            if not dry_run:
                _ensure_extra(connection, target, {group[2] for group in groups})
                # Ordinary writers do not share our migration advisory key.
                # Freeze the actual destination tables before *any* collision
                # or hash check, including absent-row inserts. Readers proceed;
                # concurrent writes serialize after this explicit migration.
                tables = sorted(set(_pg_tables(connection)) & (set(ORDER) | {"curation.publish_jobs"}))
                if tables:
                    connection.execute("LOCK TABLE " + ",".join(_table(table) for table in tables) +
                                       " IN SHARE ROW EXCLUSIVE MODE")
            if not previous and ((exists and connection.execute("SELECT 1 FROM curation.migration_runs LIMIT 1").fetchone()) or not _empty(connection)):
                raise MigrationError("nonempty_target_requires_same_run")
            if dry_run and missing:
                return {"schema": "sulde-storage-migration-v1", "run_id": run_id, "dry_run": True, "applied": False,
                        "status": "schema_initialization_required", "required_tables": missing,
                        "source_preflight": check, "target": target.describe()}
            old = { (row["source_domain"], row["source_table"], row["pk_json"]): dict(row) for row in
                    connection.execute("SELECT * FROM curation.migration_rows WHERE run_id=%s", (run_id,)) } if previous else {}
            wanted = {}
            schemas = {}
            for domain, name, table, info, rows in groups:
                columns = _columns(connection, table)
                primary = _primary(connection, table)
                if not columns or primary != info["primary_key"]:
                    raise MigrationError("target_schema_mismatch", table)
                schemas[table] = primary
                for row in rows:
                    transformed = _target_row(table, row)
                    if set(transformed) - set(columns):
                        raise MigrationError("unrepresentable_source_columns", table)
                    _compatible(transformed, columns, table)
                    missing = [name for name, spec in columns.items() if spec["is_nullable"] == "NO" and
                               spec["column_default"] is None and spec["is_identity"] != "YES" and name not in transformed and name != "search"]
                    if missing:
                        raise MigrationError("required_target_column_missing", table)
                    key = canonical([encoded(row[column]) for column in primary])
                    wanted[(domain, name, key)] = {"table": table, "primary": primary, "row": transformed,
                                                   "hash": digest(row_data(row)), "target_hash": digest(row_data(transformed))}
            for identity, item in wanted.items():
                if identity in old:
                    continue
                where, parameters = _where(item["primary"], json.loads(identity[2]))
                collision = connection.execute(f"SELECT * FROM {_table(item['table'])} WHERE {where}", parameters).fetchone()
                if collision and item["table"] != "knowledge.meta":
                    raise MigrationError("unmapped_target_collision", item["table"])
            # A target changed after the preceding copy is not overwritten by a
            # source delta. This also protects new PG writes before profile work.
            for identity, record in old.items():
                table = record["target_table"]
                primary = _primary(connection, table)
                where, parameters = _where(primary, json.loads(identity[2]))
                current = connection.execute(f"SELECT * FROM {_table(table)} WHERE {where}", parameters).fetchone()
                expected_columns = json.loads(record["target_columns"])
                projected = {key: current[key] for key in expected_columns} if current else None
                if projected is None or digest(row_data(projected)) != record["target_sha256"]:
                    raise MigrationError("target_changed_since_copy", table)
            deleted = set(old) - set(wanted)
            changed = [identity for identity, item in wanted.items() if identity not in old or old[identity]["row_sha256"] != item["hash"]]
            result = {"schema": "sulde-storage-migration-v1", "run_id": run_id, "source_store_id": manifest["source_store_id"],
                      "target": target.describe(), "manifest_sha256": manifest["manifest_sha256"],
                      "inserted": sum(identity not in old for identity in changed), "updated": sum(identity in old for identity in changed),
                      "deleted": len(deleted), "unchanged": len(wanted) - len(changed), "dry_run": dry_run,
                      "status": "final_delta" if final else "copy", "writers_drained": writers_drained if final else None,
                      "vector_policy": "unknown_or_unverified_model_bytes_retained_inactive",
                      "cross_store_consistency": "per_file_only; publication_operations_require_reconciliation",
                      "profile_switch": "not_performed", "applied": not dry_run}
            if dry_run:
                return result
            for identity in sorted(deleted, key=lambda value: ORDER.index(old[value]["target_table"]), reverse=True):
                record = old[identity]
                where, parameters = _where(_primary(connection, record["target_table"]), json.loads(identity[2]))
                connection.execute(f"DELETE FROM {_table(record['target_table'])} WHERE {where}", parameters)
                connection.execute("DELETE FROM curation.migration_rows WHERE run_id=%s AND source_domain=%s AND source_table=%s AND pk_json=%s", (run_id, *identity))
                connection.execute("DELETE FROM curation.migration_source_map WHERE legacy_store_id=%s AND source_domain=%s AND source_table=%s AND legacy_pk_json=%s", (manifest["source_store_id"], *identity))
            for identity in sorted(changed, key=lambda value: ORDER.index(wanted[value]["table"])):
                item = wanted[identity]
                _write_row(connection, item["table"], item["primary"], item["row"])
                where, parameters = _where(item["primary"], json.loads(identity[2]))
                actual = connection.execute(f"SELECT * FROM {_table(item['table'])} WHERE {where}", parameters).fetchone()
                target_hash = digest(row_data({column: actual[column] for column in item["row"]}))
                connection.execute("INSERT INTO curation.migration_rows VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                                   "ON CONFLICT(run_id,source_domain,source_table,pk_json) DO UPDATE SET row_sha256=excluded.row_sha256,"
                                   "target_table=excluded.target_table,target_columns=excluded.target_columns,target_sha256=excluded.target_sha256",
                                   (run_id, *identity, item["hash"], item["table"], canonical(list(item["row"])), target_hash))
                connection.execute("INSERT INTO curation.migration_source_map VALUES (%s,%s,%s,%s,%s,%s,%s) "
                                   "ON CONFLICT(legacy_store_id,source_domain,source_table,legacy_pk_json) DO UPDATE SET target_table=excluded.target_table,"
                                   "target_pk_json=excluded.target_pk_json,run_id=excluded.run_id",
                                   (manifest["source_store_id"], *identity, item["table"], identity[2], run_id))
            if failpoint:
                failpoint("after_delta")
            connection.execute("INSERT INTO curation.migration_runs(run_id,source_store_id,source_set_json,manifest_sha256,manifest_json,status) "
                               "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(run_id) DO UPDATE SET manifest_sha256=excluded.manifest_sha256,"
                               "manifest_json=excluded.manifest_json,status=excluded.status,updated_at=now()",
                               (run_id, manifest["source_store_id"], source_set, manifest["manifest_sha256"], canonical(manifest), result["status"]))
            _reset_sequences(connection)
        if failpoint:
            failpoint("after_commit")
        return result
    finally:
        connection.close()


def backup_postgres(target, bundle_dir: Path) -> dict:
    """Sealed logical data snapshot; not PITR, role restoration or HA proof."""
    directory = Path(bundle_dir)
    directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    connection = storage.connect_pg(target, readonly=True)
    try:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        tables = {}
        for table in _pg_tables(connection):
            _table(table)
            primary = _primary(connection, table)
            if not primary:
                raise MigrationError("backup_table_without_primary_key", table)
            rows = [row_data(dict(row)) for row in connection.execute(f"SELECT * FROM {_table(table)}")]
            rows.sort(key=lambda row: canonical([row[key] for key in primary]))
            filename = table.replace(".", "-") + ".json"
            private_write(directory / filename, rows)
            tables[table] = {"file": filename, "sha256": file_hash(directory / filename), "count": len(rows),
                             "primary_key": primary, "columns": _columns(connection, table)}
        sequences = []
        for item in connection.execute("SELECT schemaname,sequencename FROM pg_sequences WHERE schemaname IN ('memory','knowledge','curation')"):
            schema, name = item["schemaname"], item["sequencename"]
            value = connection.execute(f"SELECT last_value,is_called FROM {_name(schema)}.{_name(name)}").fetchone()
            sequences.append({"schema": schema, "name": name, **dict(value)})
        result = {"schema": "sulde-pg-backup-v1", "source_store_id": target.store_id,
                  "created_at": datetime.now(timezone.utc).isoformat(), "consistency": "single_database_repeatable_read",
                  "server_version": connection.execute("SHOW server_version").fetchone()["server_version"],
                  "extensions": [dict(row) for row in connection.execute("SELECT extname,extversion FROM pg_extension ORDER BY extname")],
                  "configuration": {row["name"]: row["setting"] for row in connection.execute(
                      "SELECT name,setting FROM pg_settings WHERE name IN ('server_encoding','TimeZone')")},
                  "roles": [row["rolname"] for row in connection.execute("SELECT rolname FROM pg_roles WHERE oid IN (SELECT relowner FROM pg_class)")],
                  "indexes": [dict(row) for row in connection.execute(
                      "SELECT schemaname,tablename,indexname,indexdef FROM pg_indexes WHERE schemaname IN ('memory','knowledge','curation') ORDER BY schemaname,indexname")],
                  "model_spaces": {table: [dict(row) for row in connection.execute(
                      f"SELECT model_id,dim,COUNT(*) AS rows,COUNT(embedding) AS active FROM {_table(table)} GROUP BY model_id,dim ORDER BY model_id,dim")]
                      for table in ("memory.mem_vectors", "knowledge.vectors")},
                  "sequence_consistency": "sequence_state_read_during_snapshot; sequences_are_not_MVCC",
                  "scope": "logical_rows_sequences; roles_extensions_and_schema_are_restore_prerequisites; no_PITR_claim",
                  "tables": tables, "sequences": sequences}
        result["manifest_sha256"] = digest(result)
        private_write(directory / "sealed.json", result)
        return result
    finally:
        connection.close()


def verify_postgres_backup(bundle_dir: Path) -> dict:
    """Read sealed files back; this is not a substitute for actual PG restore."""
    directory = Path(bundle_dir)
    manifest = _sealed(directory, "sulde-pg-backup-v1")
    counts = {}
    for table, item in manifest["tables"].items():
        _table(table)
        if item["file"] != table.replace(".", "-") + ".json":
            raise MigrationError("invalid_backup_component")
        path = directory / item["file"]
        if not path.is_file():
            raise MigrationError("backup_component_missing", table)
        if path.is_symlink() or file_hash(path) != item["sha256"]:
            raise MigrationError("backup_component_digest_mismatch", table)
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list) or len(rows) != item["count"]:
            raise MigrationError("backup_count_mismatch", table)
        keys = set()
        for row in rows:
            if not isinstance(row, dict) or set(row) != set(item["columns"]):
                raise MigrationError("backup_row_schema_mismatch", table)
            for value in row.values():
                decoded(value)
            key = canonical([row[name] for name in item["primary_key"]])
            if key in keys:
                raise MigrationError("backup_duplicate_primary_key", table)
            keys.add(key)
        counts[table] = len(rows)
    return {"status": "sealed_readback_verified", "manifest_sha256": manifest["manifest_sha256"],
            "counts": counts, "restore_verified": False}


def restore_postgres(bundle_dir: Path, target, *, failpoint=None) -> dict:
    directory = Path(bundle_dir)
    manifest = _sealed(directory, "sulde-pg-backup-v1")
    tables = manifest["tables"]
    contents = {}
    for table, item in tables.items():
        _table(table)
        if item["file"] != table.replace(".", "-") + ".json":
            raise MigrationError("invalid_backup_component")
        path = directory / item["file"]
        if not path.is_file():
            raise MigrationError("backup_component_missing", table)
        if path.is_symlink() or file_hash(path) != item["sha256"]:
            raise MigrationError("backup_component_digest_mismatch", table)
        rows = json.loads(path.read_text(encoding="utf-8"))
        if len(rows) != item["count"]:
            raise MigrationError("backup_count_mismatch", table)
        contents[table] = [{key: decoded(value) for key, value in row.items()} for row in rows]
    connection = storage.connect_pg(target)
    try:
        with connection.transaction():
            connection.execute("SELECT pg_advisory_xact_lock(713047182)")
            _ensure(connection)
            if not _empty(connection) or connection.execute("SELECT 1 FROM curation.migration_runs LIMIT 1").fetchone():
                raise MigrationError("restore_requires_empty_target")
            _ensure_extra(connection, target, set(tables))
            for table in tables:
                actual = _columns(connection, table)
                if set(actual) != set(tables[table]["columns"]):
                    raise MigrationError("restore_schema_mismatch", table)
            order = [table for table in ORDER if table in tables] + sorted(set(tables) - set(ORDER))
            for table in order:
                for row in contents[table]:
                    if table == "curation.store_meta" and row.get("key") == "store_id":
                        row["value"] = target.store_id
                    if table == "curation.store_meta" and row.get("key") == "routing_epoch":
                        row["value"] = str(target.routing_epoch)
                    _write_row(connection, table, tables[table]["primary_key"], row)
            if failpoint:
                failpoint("before_restore_commit")
            for sequence in manifest["sequences"]:
                name = _name(sequence["schema"]) + "." + _name(sequence["name"])
                connection.execute("SELECT setval(%s::regclass,%s,%s)", (name, sequence["last_value"], sequence["is_called"]))
        verification = backup_postgres(target, directory.parent / (directory.name + ".restored-" + target.store_id))
        mismatch = []
        for table, rows in contents.items():
            actual_file = directory.parent / (directory.name + ".restored-" + target.store_id) / verification["tables"][table]["file"]
            actual = json.loads(actual_file.read_text(encoding="utf-8"))
            expected = [row_data(row) for row in rows]
            expected.sort(key=lambda row: canonical([row[key] for key in tables[table]["primary_key"]]))
            if actual != expected:
                mismatch.append(table)
        if mismatch:
            raise MigrationError("restore_readback_mismatch", ",".join(mismatch))
        return {"status": "restored_verified", "source_store_id": manifest["source_store_id"],
                "target": target.describe(), "table_counts": {table: item["count"] for table, item in tables.items()},
                "manifest_sha256": manifest["manifest_sha256"], "readback_manifest_sha256": verification["manifest_sha256"],
                "store_identity": "target_identity_retained", "PITR": "not_claimed"}
    finally:
        connection.close()
