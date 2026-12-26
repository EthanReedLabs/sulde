"""Canonical SQLite and PostgreSQL storage routing helpers."""

from __future__ import annotations

from sulde.storage import routing as storage
from sulde.storage.routing import (
    StorageError,
    Target,
    assert_current,
    connect_pg,
    ensure_pg,
    is_postgres,
    main,
    request_identity,
    resolve,
)

__all__ = [
    "StorageError",
    "Target",
    "assert_current",
    "connect_pg",
    "ensure_pg",
    "is_postgres",
    "main",
    "request_identity",
    "resolve",
    "storage",
]
