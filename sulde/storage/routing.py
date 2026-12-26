"""Explicit storage routing. Discovery and SQLite use never load a PG driver."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import stat

from sulde.loader import load_runtime_module, repo_root
from sulde.paths import kb_home


class StorageError(RuntimeError):
    pass


@dataclass(frozen=True)
class Target:
    backend: str
    home: Path
    store_id: str
    routing_epoch: int = 0
    dsn: str = field(default="", repr=False, compare=False)
    config_path: Path | None = field(default=None, repr=False, compare=False)

    def database(self, domain: str = "knowledge") -> str:
        if domain not in {"memory", "knowledge", "curation"}:
            raise StorageError("invalid storage domain")
        if self.backend == "postgres":
            return f"postgres:{self.store_id}:{domain}"
        return str(self.home / ("kb.db" if domain == "knowledge" else "memory.db"))

    def describe(self) -> dict:
        return {
            "backend": self.backend,
            "store_id": self.store_id,
            "routing_epoch": self.routing_epoch,
            "schema_version": 1,
            "database": self.database(),
            "automatic_fallback": False,
        }


def _expected(target: Target) -> Target:
    expected = os.environ.get("SULDE_STORAGE_EXPECTED")
    if expected:
        try:
            wanted = json.loads(expected)
        except ValueError as error:
            raise StorageError("invalid request storage binding") from error
        actual = request_identity(target)
        if wanted != actual:
            raise StorageError("request storage target changed; automatic fallback refused")
    return target


def request_identity(target: Target) -> list:
    return [
        target.backend,
        target.store_id,
        target.routing_epoch,
        hashlib.sha256(target.dsn.encode()).hexdigest(),
    ]


def resolve(home: Path | None = None, *, config_path: Path | None = None) -> Target:
    home = (home or kb_home()).expanduser().resolve()
    configured = (
        str(config_path) if config_path is not None else os.environ.get("SULDE_STORAGE_CONFIG")
    )
    path = Path(configured).expanduser() if configured else home / "storage.json"
    if not path.exists():
        if configured:
            raise StorageError("explicit storage configuration is missing")
        return _expected(
            Target(
                "sqlite",
                home,
                "sqlite-" + hashlib.sha256(str(home).encode()).hexdigest()[:20],
            )
        )
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16_384:
        raise StorageError("storage configuration must be bounded regular data")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise StorageError("invalid storage configuration") from error
    if (
        not isinstance(data, dict)
        or set(data) - {"schema", "backend", "store_id", "routing_epoch", "dsn", "dsn_env"}
        or data.get("schema") != "sulde-storage-v1"
    ):
        raise StorageError("invalid storage configuration schema")
    backend = data.get("backend")
    store_id, epoch = data.get("store_id"), data.get("routing_epoch", 0)
    if (
        backend not in {"sqlite", "postgres"}
        or not isinstance(store_id, str)
        or not store_id
        or len(store_id) > 128
        or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_."
            for c in store_id
        )
        or type(epoch) is not int
        or epoch < 0
    ):
        raise StorageError("invalid storage identity")
    dsn = ""
    if backend == "postgres":
        if "dsn" in data and "dsn_env" in data:
            raise StorageError("configure one PostgreSQL credential source")
        if "dsn" in data:
            if os.name != "nt" and stat.S_IMODE(path.stat().st_mode) & 0o077:
                raise StorageError("credential configuration must be private")
            dsn = data["dsn"]
        else:
            name = data.get("dsn_env", "SULDE_PG_DSN")
            if not isinstance(name, str) or not name or not name.replace("_", "").isalnum():
                raise StorageError("invalid PostgreSQL credential variable")
            dsn = os.environ.get(name, "")
        if not isinstance(dsn, str) or not dsn.strip() or len(dsn) > 8192 or "\0" in dsn:
            raise StorageError("PostgreSQL credentials unavailable")
    return _expected(Target(backend, home, store_id, epoch, dsn, path.resolve()))


def assert_current(target: Target) -> None:
    """Do not let a retained writer continue after a routing change."""
    if target.config_path is None:
        return
    current = resolve(target.home, config_path=target.config_path)
    if (current.backend, current.store_id, current.routing_epoch, current.dsn) != (
        target.backend,
        target.store_id,
        target.routing_epoch,
        target.dsn,
    ):
        raise StorageError("storage routing changed; open the current target before writing")


def connect_pg(target: Target | None = None, *, readonly: bool = False, verify: bool = True):
    target = target or resolve()
    if target.backend != "postgres":
        raise StorageError("PostgreSQL target required")
    assert_current(target)
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as error:
        raise StorageError(
            "PostgreSQL driver unavailable; install the optional storage dependency"
        ) from error
    try:

        class Connection(psycopg.Connection):
            def __exit__(self, exc_type, exc_value, traceback):
                if exc_type is None:
                    self.commit()
                else:
                    self.rollback()
                return False

            def execute(self, query, params=None, **kwargs):
                if not self.read_only:
                    assert_current(target)
                return super().execute(query, params, **kwargs)

        connection = Connection.connect(target.dsn, row_factory=dict_row, connect_timeout=5)
        connection.read_only = readonly
        connection._sulde_target = target
        if verify:
            row = connection.execute(
                "SELECT value FROM curation.store_meta WHERE key='store_id'"
            ).fetchone()
            if row is None or row["value"] != target.store_id:
                raise StorageError("PostgreSQL store identity differs from configured target")
            epoch = connection.execute(
                "SELECT value FROM curation.store_meta WHERE key='routing_epoch'"
            ).fetchone()
            if epoch and epoch["value"] != str(target.routing_epoch):
                raise StorageError("PostgreSQL routing epoch differs from configured target")
            connection.rollback()
        return connection
    except Exception as error:
        if "connection" in locals():
            connection.close()
        if isinstance(error, StorageError):
            raise
        raise StorageError(
            f"PostgreSQL connection unavailable ({type(error).__name__})"
        ) from error


def is_postgres(connection) -> bool:
    return getattr(connection, "_sulde_target", None) is not None


def ensure_pg(target: Target | None = None) -> dict:
    """Explicit initializer only. Ordinary readers never migrate a database."""
    target = target or resolve()
    connection = connect_pg(target, verify=False)
    try:
        with connection:
            sql = (repo_root() / "tools" / "kb-index" / "postgres.sql").read_text(encoding="utf-8")
            connection.execute(sql)
            row = connection.execute(
                "SELECT value FROM curation.store_meta WHERE key='store_id' FOR UPDATE"
            ).fetchone()
            if row and row["value"] != target.store_id:
                raise StorageError("refusing to adopt another PostgreSQL store")
            connection.execute(
                "INSERT INTO curation.store_meta(key,value) VALUES ('store_id',%s) ON CONFLICT DO NOTHING",
                (target.store_id,),
            )
            connection.execute(
                "INSERT INTO curation.store_meta VALUES ('routing_epoch',%s) ON CONFLICT DO NOTHING",
                (str(target.routing_epoch),),
            )
        return target.describe()
    finally:
        connection.close()


def main() -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Explicit Sulde storage and isolated migration tools"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("show")
    commands.add_parser("init")
    snapshot = commands.add_parser("snapshot")
    snapshot.add_argument("bundle", type=Path)
    snapshot.add_argument("--source-id", required=True)
    snapshot.add_argument("--memory", type=Path)
    snapshot.add_argument("--knowledge", type=Path)
    for name in ("preflight", "backup", "restore"):
        commands.add_parser(name).add_argument("bundle", type=Path)
    migrate = commands.add_parser("migrate")
    migrate.add_argument("bundle", type=Path)
    migrate.add_argument("--run-id", required=True)
    migrate.add_argument("--dry-run", action="store_true")
    migrate.add_argument("--final", action="store_true")
    migrate.add_argument("--writers-drained", action="store_true")
    args = parser.parse_args()
    try:
        target = resolve()
        if args.command == "show":
            result = target.describe()
        elif args.command == "init":
            if target.backend != "postgres":
                raise StorageError("use mem-init/build for existing SQLite initialization")
            result = ensure_pg(target)
        else:
            migration = load_runtime_module("tools/kb-index/storage_migrate.py")
            if args.command == "snapshot":
                sources = {
                    key: value
                    for key, value in (("memory", args.memory), ("knowledge", args.knowledge))
                    if value is not None
                }
                result = migration.snapshot_sqlite(
                    sources, args.bundle, source_store_id=args.source_id
                )
            elif args.command == "preflight":
                result = migration.preflight(args.bundle)
            elif args.command == "backup":
                result = migration.backup_postgres(target, args.bundle)
            elif args.command == "restore":
                result = migration.restore_postgres(args.bundle, target)
            else:
                result = migration.migrate(
                    args.bundle,
                    target,
                    run_id=args.run_id,
                    dry_run=args.dry_run,
                    final=args.final,
                    writers_drained=args.writers_drained,
                )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as error:
        detail = str(error) if isinstance(error, (StorageError, ValueError)) else type(error).__name__
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "error_type": type(error).__name__,
                    "detail": detail,
                    "automatic_fallback": False,
                }
            ),
            file=sys.stderr,
        )
        return 2
