"""Foreign-key-safe SQLite schema upgrade for mem_entries source_host='agy'."""

from __future__ import annotations

import sqlite3

_COPY_COLUMNS = (
    "id, project, session_id, source_host, role, content, content_hash, ts, embedded"
)


def _needs_agy_upgrade(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='mem_entries'"
    ).fetchone()
    if row is None or not row[0]:
        return False
    ddl = str(row[0])
    return "'agy'" not in ddl and '"agy"' not in ddl


def ensure_agy_source_host(connection: sqlite3.Connection) -> bool:
    """Idempotently rebuild mem_entries if its CHECK(source_host) omits 'agy'.

    Preserves primary key ``id`` (keeping ``mem_fts`` rowids and foreign keys
    in ``mem_vectors``, ``mem_entry_sources``, and ``mem_edges`` aligned),
    handles legacy column orderings, recreates all 4 indexes, verifies
    ``PRAGMA foreign_key_check``, and always restores ``PRAGMA foreign_keys=ON``
    after exiting any active transaction.
    """
    if not _needs_agy_upgrade(connection):
        return False
    if connection.in_transaction:
        connection.commit()

    connection.execute("PRAGMA foreign_keys = OFF")
    fk_state = connection.execute("PRAGMA foreign_keys").fetchone()
    if not fk_state or int(fk_state[0]) != 0:
        raise sqlite3.OperationalError("failed to disable foreign_keys for mem_entries migration")

    migrated = False
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not _needs_agy_upgrade(connection):
            connection.commit()
            return False
        connection.execute(
            """
            CREATE TABLE mem_entries_new(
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
            )
            """
        )
        connection.execute(
            f"INSERT INTO mem_entries_new({_COPY_COLUMNS}) "
            f"SELECT {_COPY_COLUMNS} FROM mem_entries"
        )
        connection.execute("DROP TABLE mem_entries")
        connection.execute("ALTER TABLE mem_entries_new RENAME TO mem_entries")
        connection.execute("CREATE INDEX IF NOT EXISTS mem_entries_project ON mem_entries(project)")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS mem_entries_session ON mem_entries(session_id, id DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS mem_entries_pending ON mem_entries(embedded, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS mem_entries_source_host ON mem_entries(source_host, id)"
        )
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            connection.rollback()
            raise sqlite3.IntegrityError(
                f"mem_entries migration failed foreign_key_check: {len(violations)} violation(s)"
            )
        connection.commit()
        migrated = True
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.execute("PRAGMA foreign_keys = ON")
    return migrated
