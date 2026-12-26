"""Authoritative knowledge originals; package files are seed inputs, not owners.

All functions taking a connection participate in their caller's transaction.
No hidden index rebuild, filesystem write, or external model call occurs here.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import sqlite3

try:
    from sulde.loader import load_runtime_module as _load_runtime_module
except ImportError:
    if __package__:
        from . import storage as _storage_bootstrap  # noqa: F401
    else:
        import storage as _storage_bootstrap  # noqa: F401
    from sulde.loader import load_runtime_module as _load_runtime_module

if __package__:
    from .common import Document, db_path, parse_document_bytes, chunks_for
    from . import storage
    from .corpus_manifest import canonical_document_bytes, document_sha256, normalize_manifest_path
    from .sedimentation_schema import validate_document
else:
    from common import Document, db_path, parse_document_bytes, chunks_for
    import storage
    from corpus_manifest import canonical_document_bytes, document_sha256, normalize_manifest_path
    from sedimentation_schema import validate_document


class StoreError(ValueError):
    pass


def import_digest(payload) -> str:
    if not isinstance(payload, dict) or payload.get("schema") != "sulde-knowledge-import-v1":
        raise StoreError("invalid import schema")
    docs = payload.get("documents")
    if not isinstance(docs, list) or not 1 <= len(docs) <= 100 or not all(isinstance(d, dict) for d in docs):
        raise StoreError("invalid import batch")
    value = {"schema": payload["schema"], "documents": sorted(docs, key=lambda d: d.get("source_path", ""))}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def ensure_operations(connection):
    connection.execute("CREATE TABLE IF NOT EXISTS knowledge_operations(op_key TEXT PRIMARY KEY,import_digest TEXT NOT NULL,state TEXT NOT NULL,result_json TEXT)")


def op_from_connection(connection, op_key):
    table = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_operations'").fetchone()
    row = connection.execute("SELECT * FROM knowledge_operations WHERE op_key=?", (op_key,)).fetchone() if table else None
    if row is None:
        return {"state": "not_found", "op_key": op_key}
    return {"state": row["state"], "op_key": op_key, "import_digest": row["import_digest"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None}


def reserve_number(database: Path, reservation_key: str, draft_digest: str) -> str:
    if (not isinstance(reservation_key,str) or not 1 <= len(reservation_key) <= 256
            or not isinstance(draft_digest,str) or not re.fullmatch(r"[0-9a-f]{64}",draft_digest)):
        raise StoreError("invalid reservation identity")
    target=storage.resolve(database.parent)
    if target.backend=="postgres":
        return _pg().reserve_number(target,reservation_key,draft_digest)
    with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=rw",uri=True)) as connection:
        connection.row_factory=sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TABLE IF NOT EXISTS knowledge_reservations(reservation_key TEXT PRIMARY KEY,draft_digest TEXT NOT NULL,doc_id TEXT NOT NULL UNIQUE,created_at TEXT NOT NULL)")
            old=connection.execute("SELECT * FROM knowledge_reservations WHERE reservation_key=?",(reservation_key,)).fetchone()
            if old:
                if old["draft_digest"]!=draft_digest:
                    raise StoreError("reservation identity reused with different content")
                connection.rollback()
                return old["doc_id"]
            identities=[r[0] for r in connection.execute("SELECT doc_id FROM knowledge_documents UNION SELECT doc_id FROM knowledge_reservations")]
            number=1+max((int(i[3:]) for i in identities if re.fullmatch(r"ap-[0-9]+",i)),default=0)
            identity=f"ap-{number:04d}"
            connection.execute("INSERT INTO knowledge_reservations VALUES (?,?,?,?)",(reservation_key,draft_digest,identity,datetime.now(timezone.utc).isoformat()))
            connection.commit()
            return identity
        except Exception:
            connection.rollback()
            raise


def check_reservations(connection, identities, binding):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_reservations'").fetchone():
        return
    reservations=(binding or {}).get("reservations",{})
    for identity in identities:
        row=connection.execute("SELECT * FROM knowledge_reservations WHERE doc_id=?",(identity,)).fetchone()
        if row and reservations.get(identity)!={"reservation_key":row["reservation_key"],"draft_digest":row["draft_digest"]}:
            raise StoreError("document identity reserved by another publication")


def _pg():
    if __package__:
        from . import pg_store
    else:
        import pg_store
    return pg_store


def op_status(database: Path, op_key: str) -> dict:
    if not isinstance(op_key, str) or not 1 <= len(op_key) <= 128:
        raise StoreError("invalid operation identity")
    target = storage.resolve(database.parent)
    if target.backend == "postgres":
        return _pg().op_status(target, op_key)
    if not database.exists():
        return {"state": "not_found", "op_key": op_key}
    with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return op_from_connection(connection, op_key)


@lru_cache(maxsize=1)
def metadata_contract():
    return vars(_load_runtime_module("scripts/kb/lint-frontmatter.py"))


@dataclass(frozen=True)
class Original:
    document: Document
    content: str
    origin: str
    source_ref: str
    revision: int = 1


def create_store(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS knowledge_documents (
            doc_id TEXT PRIMARY KEY, source_path TEXT NOT NULL UNIQUE,
            sha256 TEXT NOT NULL, content TEXT NOT NULL,
            origin TEXT NOT NULL, source_ref TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK(revision > 0), updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS knowledge_revisions (
            doc_id TEXT NOT NULL, revision INTEGER NOT NULL,
            source_path TEXT NOT NULL, sha256 TEXT NOT NULL, content TEXT NOT NULL,
            origin TEXT NOT NULL, source_ref TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY(doc_id, revision)
        );
    """)


def version(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT value FROM meta WHERE key='knowledge_revision'").fetchone()
    try:
        result = int(row[0]) if row else 0
    except (ValueError, TypeError) as error:
        raise StoreError("invalid knowledge revision") from error
    if result < 0:
        raise StoreError("invalid knowledge revision")
    return result


def migrated(connection: sqlite3.Connection) -> bool:
    """Distinguish a legacy index from a damaged authoritative store."""
    marker = connection.execute("SELECT value FROM meta WHERE key='knowledge_store_schema'").fetchone()
    tables = {r[0] for r in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('knowledge_documents','knowledge_revisions')")}
    if marker:
        if marker[0] != "1" or tables != {"knowledge_documents", "knowledge_revisions"}:
            raise StoreError("unsupported or incomplete knowledge store schema")
        return True
    for table in sorted(tables):
        if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise StoreError("knowledge originals exist without migration identity")
    return False


def original(path: str, content: str, origin: str, source_ref: str, revision: int = 1) -> Original:
    if not isinstance(path, str) or not isinstance(content, str):
        raise StoreError("source_path and content must be strings")
    if type(revision) is not int or revision < 1:
        raise StoreError("invalid document revision")
    normalized = normalize_manifest_path(path)
    relative = Path(normalized)
    if (normalized != path or relative.suffix != ".md" or len(relative.parts) < 3
            or relative.parts[0] != "knowledge"
            or relative.parts[1] not in {"anti-patterns", "platform-kb", "tech-docs", "work-model"}
            or relative.name in {"INDEX.md", "README.md"}):
        raise StoreError("invalid knowledge source path")
    data = canonical_document_bytes(content.encode("utf-8"))
    doc = parse_document_bytes(relative, data)
    return Original(doc, data.decode("utf-8"), origin, source_ref, revision)


def load(connection: sqlite3.Connection) -> dict[str, Original]:
    result = {}
    for row in connection.execute("SELECT * FROM knowledge_documents ORDER BY doc_id"):
        item = original(row["source_path"], row["content"], row["origin"], row["source_ref"], row["revision"])
        if item.document.doc_id != row["doc_id"] or item.document.sha256 != row["sha256"]:
            raise StoreError("knowledge original identity/digest mismatch")
        if row["revision"] < 1:
            raise StoreError("invalid document revision")
        result[item.document.doc_id] = item
    return result


def seed(existing: dict[str, Original], package: list[Original], previous: dict[str, str], *, migrated: bool):
    """Migrate only hash-exact originals; never reconstruct originals from chunks."""
    by_path = {item.document.path.as_posix(): item for item in package}
    if len(by_path) != len(package) or len({i.document.doc_id for i in package}) != len(package):
        raise StoreError("duplicate package identity")
    if not migrated:
        for path, digest in previous.items():
            item = by_path.get(path)
            if item is None or item.document.sha256 != digest:
                raise StoreError(f"migration requires exact original: {path}")
    result = dict(existing)
    paths = {item.document.path.as_posix(): key for key, item in result.items()}
    conflicts = []
    for item in package:
        key = item.document.doc_id
        path = item.document.path.as_posix()
        if key in result:
            old = result[key].document
            if (old.sha256, old.path) != (item.document.sha256, item.document.path):
                conflicts.append(key)
            continue
        if path in paths:
            raise StoreError(f"source path belongs to another document: {path}")
        if migrated:
            conflicts.append(key)  # New package content also needs explicit ingestion.
            continue
        result[key] = item
        paths[path] = key
    return result, conflicts


def _legacy_relation_append(before: Original | None, after: Original) -> bool:
    """A backlink is not a quality upgrade: every other line must stay intact."""
    if before is None or before.document.path != after.document.path:
        return False
    if before.content == after.content:
        return True  # Exact replay of an existing original is not new content.
    if not set(before.document.related) < set(after.document.related):
        return False

    def without_related(text):
        lines = text.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            return None
        try:
            end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
        except StopIteration:
            return None
        found = [i for i in range(1, end) if lines[i].startswith("related:")]
        if len(found) > 1:
            return None
        if not found:
            return lines
        start = found[0]
        if not re.fullmatch(r"related:\s*(?:\[.*\])?\s*", lines[start]):
            return None
        stop, comments = start + 1, []
        if not lines[start].split(":", 1)[1].strip():
            while stop < end:
                line = lines[stop]
                if not line.strip() or line.lstrip().startswith("#"):
                    comments.append(line)
                elif not re.fullmatch(r"\s*- .+", line.rstrip("\r\n")):
                    break
                stop += 1
        return lines[:start] + comments + lines[stop:]

    old, new = without_related(before.content), without_related(after.content)
    return old is not None and old == new


def apply_import(existing: dict[str, Original], payload: object) -> dict[str, Original]:
    if not isinstance(payload, dict) or payload.get("schema") != "sulde-knowledge-import-v1":
        raise StoreError("invalid knowledge import schema")
    entries = payload.get("documents")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
        raise StoreError("import must contain 1..100 documents")
    result = dict(existing)
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise StoreError("invalid document import")
        ref = entry.get("source_ref")
        if not isinstance(ref, str) or not ref.strip() or len(ref) > 2000:
            raise StoreError("import needs bounded source evidence reference")
        content = entry.get("content")
        if not isinstance(content, str) or len(content.encode("utf-8")) > 1_000_000:
            raise StoreError("invalid or oversized original")
        item = original(entry.get("source_path"), content, "curated", ref)
        doc = item.document
        validator = metadata_contract()
        fields, metadata_errors = validator["parse_frontmatter"](doc.path, content)
        expected_id, expected_container, expected_platform = validator["expected"](doc.path)
        if (metadata_errors or doc.doc_id != expected_id or doc.container != expected_container
                or (doc.path.parts[1] == "platform-kb" and doc.platform != expected_platform)):
            raise StoreError("knowledge identity/metadata does not match path")
        if (not fields.get("summary", "").strip()
                or doc.container not in {"anti-patterns", "platform-kb", "tech-docs", "case-studies", "work-model"}
                or doc.platform not in {"android", "ios", "flutter", "harmonyos", "web", "cross", "none"}):
            raise StoreError("invalid knowledge metadata")
        errors = validate_document(content, require_v2=True)
        if errors and not _legacy_relation_append(existing.get(doc.doc_id), item):
            raise StoreError("knowledge quality contract: " + "; ".join(errors))
        key = doc.doc_id
        if key in seen:
            raise StoreError("duplicate import document identity")
        seen.add(key)
        old = result.get(key)
        if old:
            if old.document.path != doc.path:
                raise StoreError("document path migration requires separate review")
            if old.document.sha256 == doc.sha256:
                continue
            if entry.get("expected_sha256") != old.document.sha256:
                raise StoreError(f"document CAS conflict: {key}")
            item = Original(doc, item.content, item.origin, ref, old.revision + 1)
        elif entry.get("expected_sha256") not in (None, ""):
            raise StoreError(f"update target missing: {key}")
        result[key] = item
    paths = [i.document.path.as_posix() for i in result.values()]
    if len(set(paths)) != len(paths):
        raise StoreError("multiple documents claim one source path")
    for key in seen:
        missing = set(result[key].document.related) - set(result)
        if missing:
            raise StoreError(f"unknown related identities for {key}: {sorted(missing)}")
    return result


def persist(connection: sqlite3.Connection, expected_version: int, originals: dict[str, Original]) -> int:
    if version(connection) != expected_version:
        raise StoreError("knowledge changed concurrently; retry from a fresh snapshot")
    current = load(connection)
    if not set(current).issubset(originals):
        raise StoreError("automatic knowledge deletion is forbidden")
    changed = 0
    now = datetime.now(timezone.utc).isoformat()
    for key, item in originals.items():
        old = current.get(key)
        if old and old.document.sha256 == item.document.sha256:
            continue
        values = (key, item.revision, item.document.path.as_posix(), item.document.sha256,
                  item.content, item.origin, item.source_ref, now)
        connection.execute("INSERT INTO knowledge_revisions VALUES (?,?,?,?,?,?,?,?)", values)
        connection.execute("""INSERT INTO knowledge_documents
            (doc_id,revision,source_path,sha256,content,origin,source_ref,updated_at)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(doc_id) DO UPDATE SET
            revision=excluded.revision,source_path=excluded.source_path,sha256=excluded.sha256,
            content=excluded.content,origin=excluded.origin,source_ref=excluded.source_ref,
            updated_at=excluded.updated_at""", values)
        changed += 1
    new_version = expected_version + bool(changed)
    connection.execute("INSERT OR REPLACE INTO meta VALUES ('knowledge_revision',?)", (str(new_version),))
    connection.execute("INSERT OR REPLACE INTO meta VALUES ('knowledge_store_schema','1')")
    return new_version


def fingerprint(originals: dict[str, Original]) -> str:
    data = [[key, value.document.sha256] for key, value in sorted(originals.items())]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def read_snapshot(database: Path) -> tuple[int, dict[str, Original]] | None:
    """One read-only transaction for review identity, content and dependencies."""
    target = storage.resolve(database.parent)
    if target.backend == "postgres":
        return _pg().read_snapshot(target)
    if not database.exists():
        return None
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        if not migrated(connection):
            return None
        return version(connection), load(connection)


def read_document(database: Path, doc_id: str, revision: int | None = None) -> dict | None:
    """Read-only, no migration; None means a genuine legacy (unmigrated) DB."""
    if revision is not None and (type(revision) is not int or revision < 1):
        raise StoreError("invalid document revision")
    target = storage.resolve(database.parent)
    if target.backend == "postgres":
        return _pg().read_document(target, doc_id, revision)

    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        if not migrated(connection):
            return None
        row = connection.execute("SELECT * FROM knowledge_documents WHERE doc_id=?", (doc_id,)).fetchone()
        if row is None:
            raise StoreError("kb_get doc_id not found: " + doc_id)
        current_revision = row["revision"]
        if revision is not None:
            row = connection.execute("SELECT * FROM knowledge_revisions WHERE doc_id=? AND revision=?", (doc_id, revision)).fetchone()
            if row is None:
                raise StoreError("knowledge revision not found")
        item = original(row["source_path"], row["content"], row["origin"], row["source_ref"], row["revision"])
        doc = item.document
        if doc.sha256 != row["sha256"] or doc.doc_id != doc_id:
            raise StoreError("knowledge original identity/digest mismatch")
        return {"doc_id": doc.doc_id, "title": doc.title, "container": doc.container,
                "platform": doc.platform, "source_path": doc.path.as_posix(),
                "content": item.content, "sha256": doc.sha256, "revision": item.revision,
                "source_ref": item.source_ref, "authority": "knowledge_database",
                "current_revision": current_revision, "is_current": item.revision == current_revision}


def verify_import(database: Path, payload: object) -> dict:
    """Read back reviewed import targets, originals/revisions and derived index.

    A review/import file proves preparation only. This observer never repairs an
    index, replays an import, commits a transaction or grants write authority.
    """
    target = storage.resolve(database.parent)
    if target.backend == "postgres":
        return _pg().verify_import(target, payload)
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        if not migrated(connection):
            raise StoreError("formal knowledge originals unavailable")
        existing = load(connection)
        desired = apply_import(existing, payload)
        paths = {entry["source_path"] for entry in payload["documents"]}
        rows = []
        for key, expected in desired.items():
            if expected.document.path.as_posix() not in paths:
                continue
            current = existing.get(key)
            original_ok = current is not None and current.document.sha256 == expected.document.sha256
            revision_ok = False
            if original_ok:
                history = connection.execute("SELECT sha256,content,source_path FROM knowledge_revisions WHERE doc_id=? AND revision=?",
                                             (key, current.revision)).fetchone()
                revision_ok = history is not None and tuple(history) == (current.document.sha256, current.content, current.document.path.as_posix())
            rows.append({"doc_id": key, "sha256": expected.document.sha256,
                         "revision": current.revision if original_ok else None,
                         "original": "verified" if original_ok and revision_ok else "not_imported"})
        originals_ok = bool(rows) and all(row["original"] == "verified" for row in rows)
        index_ok = False
        try:
            indexed = connection.execute("SELECT value FROM meta WHERE key='knowledge_indexed_revision'").fetchone()
            fingerprint_row = connection.execute("SELECT value FROM meta WHERE key='knowledge_fingerprint'").fetchone()
            index_ok = (indexed is not None and indexed[0] == str(version(connection))
                        and fingerprint_row is not None and fingerprint_row[0] == fingerprint(existing))
            for key, expected in desired.items():
                if expected.document.path.as_posix() not in paths:
                    continue
                manifest = connection.execute("SELECT sha256 FROM manifest WHERE path=?", (expected.document.path.as_posix(),)).fetchone()
                chunks = connection.execute("SELECT rowid,chunk_id,section,role,text,source_path FROM chunks WHERE doc_id=? ORDER BY chunk_id", (key,)).fetchall()
                planned = sorted(chunks_for(expected.document), key=lambda c: c.chunk_id)
                actual_chunks = [tuple(chunk)[1:] for chunk in chunks]
                expected_chunks = [(c.chunk_id, c.section, c.role, c.text, c.source_path) for c in planned]
                index_ok = (index_ok and manifest is not None and manifest[0] == expected.document.sha256
                            and bool(chunks) and actual_chunks == expected_chunks)
                for chunk in chunks:
                    index_ok = index_ok and connection.execute("SELECT 1 FROM vectors WHERE chunk_id=?", (chunk[1],)).fetchone() is not None
                    index_ok = index_ok and connection.execute("SELECT 1 FROM chunks_fts WHERE rowid=?", (chunk[0],)).fetchone() is not None
        except sqlite3.Error:
            index_ok = False
        return {"schema": "sulde-knowledge-import-result-v1", "documents": rows,
                "status": "complete" if originals_ok and index_ok else "index_incomplete" if originals_ok else "not_imported",
                "originals": "verified" if originals_ok else "not_imported",
                "index": "verified" if index_ok and originals_ok else "unverified",
                "index_scope": "revision_manifest_exact_chunks_vector_and_fts_presence_not_retrieval_quality",
                "knowledge_revision": version(connection), "persisted": False, "knowledge_write_performed": False,
                "business_authority": False, "recovery": None if originals_ok and index_ok else "inspect-originals-and-index-before-any-authorized-repair"}


def main() -> int:
    import argparse
    import sys
    parser = argparse.ArgumentParser(description="Read a full original from the formal knowledge database")
    parser.add_argument("doc_id", nargs="?")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--revision", type=int)
    parser.add_argument("--op-key")
    parser.add_argument("--verify-import", type=Path)
    args = parser.parse_args()
    try:
        if sum(map(bool, (args.doc_id, args.verify_import, args.op_key))) != 1:
            raise StoreError("choose doc_id or --verify-import")
        result = op_status(db_path(), args.op_key) if args.op_key else (verify_import(db_path(), json.loads(args.verify_import.read_text(encoding="utf-8")))
                  if args.verify_import else read_document(db_path(), args.doc_id, args.revision))
        if result is None:
            raise StoreError("legacy index has no originals; exact-source migration is required")
        print(json.dumps(result, ensure_ascii=False) if args.json or args.verify_import else result["content"])
        return 0
    except (OSError, UnicodeError, ValueError, sqlite3.Error, storage.StorageError) as error:
        print(f"kb-index get: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
