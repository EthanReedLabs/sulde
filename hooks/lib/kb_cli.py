"""Shared, cross-platform launcher for the Sulde KB CLI."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
from typing import Callable, Sequence

try:
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
    from sulde.platform.path_guard import open_regular_lock
except ModuleNotFoundError:
    _kb_cli_root = Path(__file__).resolve().parents[2]
    _kb_cli_mods = []
    for _mod_name, _target in (
        ("_sulde_kb_cli_file_lock", _kb_cli_root / "sulde" / "platform" / "file_lock.py"),
        ("_sulde_kb_cli_path_guard", _kb_cli_root / "sulde" / "platform" / "path_guard.py"),
    ):
        _mod = sys.modules.get(_mod_name)
        if _mod is None:
            _spec = importlib.util.spec_from_file_location(_mod_name, _target)
            if _spec is None or _spec.loader is None:
                raise
            _mod = importlib.util.module_from_spec(_spec)
            sys.modules[_mod_name] = _mod
            _spec.loader.exec_module(_mod)
        _kb_cli_mods.append(_mod)
    lock_exclusive_nonblocking = _kb_cli_mods[0].lock_exclusive_nonblocking
    unlock = _kb_cli_mods[0].unlock
    open_regular_lock = _kb_cli_mods[1].open_regular_lock


_COMMANDS: dict[str, tuple[Path, tuple[str, ...]]] = {
    "build": (Path("tools/kb-index/build.py"), ()),
    "ingest": (Path("tools/kb-index/build.py"), ("--ingest",)),
    "get": (Path("tools/kb-index/document_store.py"), ()),
    "ingest-status": (Path("tools/kb-index/document_store.py"), ("--op-key",)),
    "storage": (Path("tools/kb-index/storage.py"), ()),
    "search": (Path("tools/kb-index/search.py"), ()),
    "related": (Path("tools/kb-index/search.py"), ("related",)),
    "fleet": (Path("scripts/kb/fleet.py"), ()),
    "mem-init": (Path("tools/kb-index/memory.py"), ("init",)),
    "mem-embed": (Path("tools/kb-index/memory.py"), ("embed-pending",)),
    "mem-search": (Path("tools/kb-index/memory.py"), ("search",)),
    "mem-annotate": (Path("tools/kb-index/memory.py"), ("annotate",)),
    "mem-correct": (Path("tools/kb-index/memory.py"), ("correct",)),
    "mem-graph": (Path("tools/kb-index/memory.py"), ("graph",)),
    "mem-recent": (Path("tools/kb-index/memory.py"), ("recent",)),
    "mem-distill-status": (Path("scripts/kb/auto-distill.py"), ("--status",)),
    "mem-prune": (Path("tools/kb-index/memory.py"), ("prune",)),
    "mem-audit-stale": (Path("tools/kb-index/mem_stale_audit.py"), ()),
    "mem-freshness": (Path("tools/kb-index/memory_freshness.py"), ("inspect",)),
    "mem-embed-batch": (Path("tools/kb-index/memory_freshness.py"), ("embed-batch",)),
}


def command_names() -> tuple[str, ...]:
    """Return public KB subcommands in their stable display order."""
    return tuple(_COMMANDS)


def independent_index_state(database: Path) -> dict | None:
    """Bounded read-only health; None means legacy package-owned indexing."""
    try:
        from sulde.storage import connect_pg, resolve
        target = resolve(database.parent)
        if target.backend == "postgres":
            with closing(connect_pg(target, readonly=True)) as connection:
                meta = {r["key"]:r["value"] for r in connection.execute("SELECT * FROM knowledge.meta")}
            revision = int(meta["knowledge_revision"])
            indexed = int(meta.get("knowledge_indexed_revision", "0"))
            return {**target.describe(), "authority": "knowledge_database", "revision": revision,
                    "indexed_revision": indexed, "stale": meta.get("schema_version") != "3" or revision != indexed}
    except Exception as error:
        return {"authority": "unknown", "stale": None, "error": type(error).__name__, "automatic_fallback": False}
    if not database.is_file():
        return None
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)) as c:
            meta = dict(c.execute("SELECT key,value FROM meta WHERE key IN "
                "('knowledge_store_schema','knowledge_revision','knowledge_indexed_revision','schema_version')"))
            tables = {row[0] for row in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('knowledge_documents','knowledge_revisions')")}
            if "knowledge_store_schema" not in meta:
                # Empty tables may remain after a failed first migration; retained
                # originals/history cannot be silently reclassified as a legacy index.
                for table in sorted(tables):
                    if c.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                        raise ValueError("knowledge originals exist without migration identity")
                return None
            if meta["knowledge_store_schema"] != "1" or tables != {"knowledge_documents", "knowledge_revisions"}:
                raise ValueError("unsupported or incomplete knowledge store schema")
        revision = int(meta["knowledge_revision"])
        indexed = int(meta["knowledge_indexed_revision"])
        return {"authority": "knowledge_database", "revision": revision, "indexed_revision": indexed,
                "stale": meta["knowledge_store_schema"] != "1" or meta.get("schema_version") != "3"
                or revision < 0 or revision != indexed}
    except (OSError, sqlite3.Error, ValueError, KeyError) as error:
        return {"authority": "unknown", "stale": None, "error": type(error).__name__}


class CliUnavailableError(RuntimeError):
    """The configured KB runtime cannot construct a command."""


@dataclass(frozen=True)
class CliResult:
    status: str
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass(frozen=True)
class SpawnResult:
    status: str

    @property
    def started(self) -> bool:
        return self.status == "started"


def resolve_venv_python(
    home: Path, *, require_executable: bool = False
) -> Path | None:
    """Return the first supported venv interpreter, optionally requiring execute access."""
    return next(
        (
            candidate
            for candidate in (
                home / "venv" / "bin" / "python",
                home / "venv" / "Scripts" / "python.exe",
            )
            if candidate.is_file()
            and (not require_executable or os.access(candidate, os.X_OK))
        ),
        None,
    )


def build_command(
    root: Path,
    home: Path,
    subcommand: str,
    arguments: Sequence[str] = (),
    *,
    python: Path | None = None,
    entry_root: Path | None = None,
) -> list[str]:
    """Resolve one public KB subcommand to its explicit Python invocation."""
    try:
        entry, prefix = _COMMANDS[subcommand]
    except KeyError as error:
        raise ValueError(f"unknown KB CLI subcommand: {subcommand}") from error
    if subcommand == "ingest-status" and arguments and arguments[0] == "--op-key":
        prefix = ()  # Both the positional form and the documented flag work.
    interpreter = python or resolve_venv_python(home)
    if interpreter is None:
        raise CliUnavailableError(
            f"venv Python not found under {home / 'venv'} "
            "(tried bin/python, Scripts/python.exe)"
        )
    entrypoint = entry_root / entry.name if entry_root is not None else root / entry
    return [
        str(interpreter),
        str(entrypoint),
        *prefix,
        *(str(argument) for argument in arguments),
    ]


def _notify(diagnostic: Callable[[str], None] | None, result: CliResult) -> None:
    if diagnostic is None or result.ok:
        return
    message = f"status={result.status}"
    if result.returncode is not None:
        message += f" exit_code={result.returncode}"
    if result.detail:
        message += f" detail={result.detail}"
    try:
        diagnostic(message)
    except (OSError, ValueError):
        return


def run_cli(
    root: Path,
    home: Path,
    subcommand: str,
    arguments: Sequence[str] = (),
    *,
    timeout: float,
    diagnostic: Callable[[str], None] | None = None,
    stdout=None,
    stderr=None,
) -> CliResult:
    """Run a KB CLI command without allowing launch failures to escape."""
    try:
        command = build_command(root, home, subcommand, arguments)
    except (CliUnavailableError, ValueError) as error:
        result = CliResult("unavailable", detail=str(error))
        _notify(diagnostic, result)
        return result

    capture_output = stdout is None and stderr is None
    try:
        environment = os.environ.copy()
        environment["SULDE_KB_HOME"] = str(home)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        completed = subprocess.run(
            command,
            cwd=root,
            env=environment,
            capture_output=capture_output,
            stdout=stdout,
            stderr=stderr,
            text=capture_output,
            encoding="utf-8" if capture_output else None,
            errors="replace" if capture_output else None,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        result = CliResult("timeout", detail=f"timeout after {error.timeout}s")
    except (OSError, ValueError) as error:
        result = CliResult(
            "launch_failed",
            detail=f"{type(error).__name__}: {error}",
        )
    else:
        result = CliResult(
            "ok" if completed.returncode == 0 else "nonzero_exit",
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
            detail=(completed.stderr or "").strip()[-500:],
        )
    _notify(diagnostic, result)
    return result


def _append_diagnostic(log_path: Path, subcommand: str, result: CliResult) -> None:
    ts = datetime.now(timezone.utc).isoformat()
    message = f"{ts} [sulde-kb-cli] command={subcommand} status={result.status}"
    if result.returncode is not None:
        message += f" exit_code={result.returncode}"
    if result.detail:
        message += f" detail={result.detail}"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as stream:
            stream.write((message + "\n").encode("utf-8", errors="replace"))
    except OSError:
        try:
            sys.stderr.write(message + "\n")
        except (OSError, ValueError):
            return


def spawn_cli(
    root: Path,
    home: Path,
    subcommand: str,
    arguments: Sequence[str] = (),
    *,
    timeout: float,
    log_path: Path,
) -> SpawnResult:
    """Start a detached, timeout-bounded CLI supervisor using the venv Python."""
    try:
        python = resolve_venv_python(home)
        if python is None:
            raise CliUnavailableError(
                f"venv Python not found under {home / 'venv'} "
                "(tried bin/python, Scripts/python.exe)"
            )
        if subcommand not in _COMMANDS:
            raise ValueError(f"unknown KB CLI subcommand: {subcommand}")
        command = [
            str(python),
            str(Path(__file__).resolve()),
            "__supervise__",
            str(root),
            str(home),
            str(log_path),
            str(timeout),
            subcommand,
            *(str(argument) for argument in arguments),
        ]
        subprocess.Popen(
            command,
            cwd=root,
            env={
                **os.environ,
                "SULDE_KB_HOME": str(home),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return SpawnResult("started")
    except (CliUnavailableError, OSError, ValueError) as error:
        result = CliResult(
            "unavailable" if isinstance(error, CliUnavailableError) else "launch_failed",
            detail=f"{type(error).__name__}: {error}",
        )
        _append_diagnostic(log_path, subcommand, result)
        return SpawnResult(result.status)


def build_lock_busy(lock_path: Path) -> bool:
    """Non-blocking probe: return True iff an active builder holds the OS lock."""
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open_regular_lock(lock_path, stop_at=lock_path.parent) as handle:
            try:
                lock_exclusive_nonblocking(handle)
            except BlockingIOError:
                return True
            unlock(handle)
            return False
    except OSError:
        return True


def _supervise(arguments: Sequence[str]) -> int:
    if len(arguments) < 5:
        return 2
    root = Path(arguments[0])
    home = Path(arguments[1])
    log_path = Path(arguments[2])
    try:
        timeout = float(arguments[3])
    except ValueError:
        return 2
    subcommand = arguments[4]
    cli_arguments = arguments[5:]
    lock_handle = None
    if subcommand == "build":
        lock_path = home / "build.lock"
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_handle = open_regular_lock(lock_path, stop_at=home)
            lock_exclusive_nonblocking(lock_handle)
            lock_handle.seek(0)
            lock_handle.truncate()
            lock_handle.write(f"{os.getpid()}\n")
            lock_handle.flush()
        except BlockingIOError:
            if lock_handle is not None:
                lock_handle.close()
            return 0
        except OSError as error:
            if lock_handle is not None:
                lock_handle.close()
            _append_diagnostic(
                log_path, subcommand, CliResult("lock_unavailable", detail=f"{type(error).__name__}: {error}")
            )
            return 1
    try:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("ab") as stream:
                result = run_cli(
                    root,
                    home,
                    subcommand,
                    cli_arguments,
                    timeout=timeout,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                )
        except OSError as error:
            result = CliResult(
                "log_unavailable",
                detail=f"{type(error).__name__}: {error}",
            )
        _append_diagnostic(log_path, subcommand, result)
        return result.returncode or (0 if result.ok else 1)
    finally:
        if lock_handle is not None:
            try:
                unlock(lock_handle)
            finally:
                lock_handle.close()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "__supervise__":
        raise SystemExit(_supervise(sys.argv[2:]))
    raise SystemExit(2)
