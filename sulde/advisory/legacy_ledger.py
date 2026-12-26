"""Read-only, lock-free, fault-tolerant offline inspector for legacy Sulde ledgers."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
from typing import Any, Sequence

from sulde.paths import kb_home

INSPECT_SCHEMA = "sulde-legacy-ledger-inspect-v1"
EXPORT_SCHEMA = "sulde-legacy-ledger-export-v1"
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_UNREADABLE_ROW_SAMPLES = 200
SCOPES = ("workspaces", "sessions")
LEGACY_SUFFIXES: tuple[tuple[str, str, str], ...] = (
    (".active.json", "active", "json"),
    (".interventions.jsonl", "interventions", "jsonl"),
    (".approvals.jsonl", "approvals", "jsonl"),
    (".corrections.jsonl", "corrections", "jsonl"),
)
TIMESTAMP_KEYS = (
    "ts", "timestamp", "created_at", "updated_at", "recorded_at", "decided_at",
    "opened_at", "closed_at", "resolved_at", "acknowledged_at", "generated_at", "observed_at",
)
_SCHEMA_RE = re.compile(r"^[a-z][a-z0-9._-]{1,63}$")
_ISO_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$"
)


class LegacyInspectError(RuntimeError):
    """Raised when an offline legacy inspection or export operation is rejected."""


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _opaque_id(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _match_ledger_suffix(name: str) -> tuple[str, str] | None:
    for suffix, ledger_type, fmt in LEGACY_SUFFIXES:
        if name.endswith(suffix):
            return ledger_type, fmt
    return None


def _safe_schema(record: dict[str, Any]) -> str:
    for key in ("schema", "schema_version"):
        raw = record.get(key)
        if isinstance(raw, str) and _SCHEMA_RE.fullmatch(raw):
            return raw
    return "unspecified"


def _extract_timestamps(record: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in TIMESTAMP_KEYS:
        raw = record.get(key)
        if not isinstance(raw, str) or not _ISO_TS_RE.fullmatch(raw):
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is not None and parsed.utcoffset() is not None:
            found.append(parsed.astimezone(timezone.utc).isoformat())
    return found


def _read_regular_bounded(
    path: Path, *, max_bytes: int = MAX_FILE_BYTES
) -> tuple[bytes | None, os.stat_result | None, str | None]:
    """Open and read a regular non-symlink file without blocking or exceeding max_bytes."""
    try:
        linfo = os.lstat(path)
    except OSError:
        return None, None, "stat_failed"
    if stat.S_ISLNK(linfo.st_mode):
        return None, linfo, "symlink_rejected"
    if not stat.S_ISREG(linfo.st_mode):
        return None, linfo, "not_regular_file"
    if linfo.st_size > max_bytes:
        return None, linfo, "exceeds_max_bytes"

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        return None, linfo, ("symlink_rejected" if error.errno == errno.ELOOP else "open_failed")
    try:
        finfo = os.fstat(fd)
        if not stat.S_ISREG(finfo.st_mode):
            return None, finfo, "not_regular_file"
        if finfo.st_size > max_bytes:
            return None, finfo, "exceeds_max_bytes"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, (max_bytes + 1) - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                return None, finfo, "exceeds_max_bytes"
        return b"".join(chunks), finfo, None
    except OSError:
        return None, None, "read_failed"
    finally:
        os.close(fd)


def _inspect_json_bytes(raw: bytes) -> tuple[int, dict[str, int], list[str], str | None]:
    try:
        payload = json.loads(raw.decode("utf-8", errors="strict"))
    except UnicodeDecodeError:
        return 0, {}, [], "invalid_utf8"
    except (ValueError, RecursionError):
        return 0, {}, [], "invalid_json"
    if not isinstance(payload, dict):
        return 0, {}, [], "json_root_not_object"
    return 1, {_safe_schema(payload): 1}, _extract_timestamps(payload), None


def _inspect_jsonl_bytes(
    raw: bytes, file_id: str
) -> tuple[int, dict[str, int], list[str], int, list[dict[str, Any]]]:
    records, bad_count = 0, 0
    schemas: dict[str, int] = {}
    timestamps: list[str] = []
    bad_samples: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(raw.splitlines(), start=1):
        if not raw_line.strip():
            continue
        reason: str | None = None
        payload: Any = None
        try:
            payload = json.loads(raw_line.decode("utf-8", errors="strict"))
        except UnicodeDecodeError:
            reason = "invalid_utf8"
        except (ValueError, RecursionError):
            reason = "invalid_json"
        if reason is None and not isinstance(payload, dict):
            reason = "row_not_object"
        if reason is not None:
            bad_count += 1
            if len(bad_samples) < MAX_UNREADABLE_ROW_SAMPLES:
                bad_samples.append({"file_id": file_id, "line_number": line_no, "reason": reason})
            continue
        records += 1
        schema = _safe_schema(payload)
        schemas[schema] = schemas.get(schema, 0) + 1
        timestamps.extend(_extract_timestamps(payload))
    return records, schemas, timestamps, bad_count, bad_samples


def _check_directory_no_symlink(path: Path) -> tuple[bool, str | None]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False, None
    except OSError:
        return False, "stat_failed"
    if stat.S_ISLNK(info.st_mode):
        return False, "symlink_rejected"
    return (True, None) if stat.S_ISDIR(info.st_mode) else (False, "not_directory")


def _record_unreadable(
    state: dict[str, Any], file_id: str, scope: str, ledger_type: str, reason: str, size_bytes: int | None = None
) -> None:
    state["totals"]["files_unreadable"] += 1
    entry: dict[str, Any] = {
        "file_id": file_id, "scope": scope, "ledger_type": ledger_type, "reason": reason,
    }
    if size_bytes is not None:
        entry["size_bytes"] = size_bytes
    state["unreadable_files"].append(entry)


def _scan_scope(scope_dir: Path, scope: str, max_file_bytes: int, state: dict[str, Any]) -> None:
    scope_ok, scope_err = _check_directory_no_symlink(scope_dir)
    if scope_err is not None:
        _record_unreadable(state, _opaque_id(scope), scope, "directory", scope_err)
        return
    if not scope_ok:
        return
    state["scopes"][scope]["exists"] = True
    try:
        names = sorted(os.listdir(scope_dir))
    except OSError:
        _record_unreadable(state, _opaque_id(scope), scope, "directory", "directory_unreadable")
        return
    for name in names:
        matched = _match_ledger_suffix(name)
        if matched is None:
            continue
        ledger_type, fmt = matched
        file_id = _opaque_id(f"{scope}/{name}")
        state["totals"]["files_scanned"] += 1
        state["scopes"][scope]["files_scanned"] += 1
        raw, finfo, read_err = _read_regular_bounded(scope_dir / name, max_bytes=max_file_bytes)
        if read_err is not None or raw is None or finfo is None:
            size = int(finfo.st_size) if finfo is not None and stat.S_ISREG(finfo.st_mode) else None
            _record_unreadable(state, file_id, scope, ledger_type, read_err or "read_failed", size)
            continue
        if fmt == "json":
            record_count, schemas, timestamps, json_err = _inspect_json_bytes(raw)
            if json_err is not None:
                _record_unreadable(state, file_id, scope, ledger_type, json_err, len(raw))
                continue
            bad_count, bad_samples = 0, []
        else:
            record_count, schemas, timestamps, bad_count, bad_samples = _inspect_jsonl_bytes(raw, file_id)

        state["totals"]["files_readable"] += 1
        state["totals"]["records_total"] += record_count
        state["totals"]["unreadable_rows"] += bad_count
        state["totals"]["bytes_scanned"] += len(raw)
        state["scopes"][scope]["files_readable"] += 1
        state["scopes"][scope]["records"] += record_count
        state["by_ledger_type"][ledger_type] += record_count
        for schema_name, count in schemas.items():
            state["all_schemas"][schema_name] = state["all_schemas"].get(schema_name, 0) + count
        state["all_timestamps"].extend(timestamps)
        slots = MAX_UNREADABLE_ROW_SAMPLES - len(state["unreadable_rows"])
        if slots > 0 and bad_samples:
            state["unreadable_rows"].extend(bad_samples[:slots])
        ts_sorted = sorted(timestamps)
        state["files"].append({
            "file_id": file_id, "scope": scope, "ledger_type": ledger_type, "format": fmt,
            "size_bytes": len(raw), "content_sha256": hashlib.sha256(raw).hexdigest(),
            "mtime_utc": datetime.fromtimestamp(finfo.st_mtime, tz=timezone.utc).isoformat(),
            "record_count": record_count, "unreadable_rows": bad_count,
            "schemas": dict(sorted(schemas.items())),
            "earliest_ts": ts_sorted[0] if ts_sorted else None,
            "latest_ts": ts_sorted[-1] if ts_sorted else None,
        })


def inspect_summary(home: Path, *, max_file_bytes: int = MAX_FILE_BYTES) -> dict[str, Any]:
    """Inspect legacy ledgers under $SULDE_KB_HOME/intent without locking or mutation."""
    intent_dir = Path(home) / "intent"
    state: dict[str, Any] = {
        "scopes": {s: {"exists": False, "files_scanned": 0, "files_readable": 0, "records": 0} for s in SCOPES},
        "totals": {
            "files_scanned": 0, "files_readable": 0, "files_unreadable": 0,
            "records_total": 0, "unreadable_rows": 0, "bytes_scanned": 0,
        },
        "by_ledger_type": {ledger_type: 0 for _, ledger_type, _ in LEGACY_SUFFIXES},
        "all_schemas": {}, "all_timestamps": [], "files": [], "unreadable_files": [], "unreadable_rows": [],
    }
    intent_ok, intent_err = _check_directory_no_symlink(intent_dir)
    if intent_err is not None:
        _record_unreadable(state, _opaque_id("intent"), "intent", "directory", intent_err)
    elif intent_ok:
        for scope in SCOPES:
            _scan_scope(intent_dir / scope, scope, max_file_bytes, state)
    ts_sorted = sorted(state["all_timestamps"])
    return {
        "schema": INSPECT_SCHEMA, "mode": "read_only_offline", "redacted": True,
        "inspected_at": _now_utc(), "max_file_bytes": max_file_bytes,
        "intent_dir_exists": intent_ok, "scopes": state["scopes"], "totals": state["totals"],
        "by_ledger_type": state["by_ledger_type"], "schemas": dict(sorted(state["all_schemas"].items())),
        "timestamps": {"earliest": ts_sorted[0] if ts_sorted else None, "latest": ts_sorted[-1] if ts_sorted else None},
        "files": state["files"], "unreadable_files": state["unreadable_files"],
        "unreadable_rows": state["unreadable_rows"],
        "unreadable_rows_truncated": state["totals"]["unreadable_rows"] > len(state["unreadable_rows"]),
    }


def _validate_export_target(output: Path, *, overwrite: bool) -> None:
    if output.is_symlink() or output.parent.is_symlink():
        raise LegacyInspectError("refusing symlink output path or directory")
    if output.parent.exists() and not output.parent.is_dir():
        raise LegacyInspectError("output parent is not a directory")
    try:
        existing = os.lstat(output)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(existing.st_mode):
        raise LegacyInspectError("refusing symlink output path")
    if not stat.S_ISREG(existing.st_mode):
        raise LegacyInspectError("refusing non-regular output path")
    if not overwrite:
        raise LegacyInspectError("output path already exists; pass --overwrite to replace")


def export_redacted(
    home: Path, output: Path, *, overwrite: bool = False, max_file_bytes: int = MAX_FILE_BYTES
) -> dict[str, Any]:
    """Write a strictly redacted legacy ledger summary atomically to output."""
    target = Path(output)
    _validate_export_target(target, overwrite=overwrite)
    summary = inspect_summary(home, max_file_bytes=max_file_bytes)
    payload = {
        **summary, "schema": EXPORT_SCHEMA, "redacted": True,
        "source_home_id": _opaque_id(str(Path(home).resolve())),
    }
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent.is_symlink():
        raise LegacyInspectError("refusing symlink output directory")
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        if not overwrite:
            try:
                os.link(tmp_path, target)
            except FileExistsError as error:
                raise LegacyInspectError("output path already exists; pass --overwrite to replace") from error
            os.unlink(tmp_path)
        else:
            if target.is_symlink():
                raise LegacyInspectError("refusing symlink output path")
            os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return payload


def _format_human(summary: dict[str, Any]) -> str:
    totals, ts = summary["totals"], summary["timestamps"]
    lines = [
        f"LEGACY LEDGER INSPECT: read_only_offline intent_dir={'present' if summary['intent_dir_exists'] else 'absent'}",
        f"files: scanned={totals['files_scanned']} readable={totals['files_readable']} "
        f"unreadable={totals['files_unreadable']} records={totals['records_total']} "
        f"unreadable_rows={totals['unreadable_rows']}",
        f"timestamps: earliest={ts['earliest'] or 'none'} latest={ts['latest'] or 'none'}",
    ]
    if summary["schemas"]:
        lines.append("schemas: " + ", ".join(f"{k}={v}" for k, v in summary["schemas"].items()))
    return "\n".join(lines)


def _parse_cli_args(args: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="intent-guardian legacy-inspect", description=__doc__)
    parser.add_argument("--home", type=Path, help="Override Sulde KB home directory")
    parser.add_argument("--json", action="store_true", help="Emit redacted JSON summary")
    parser.add_argument("--export", type=Path, help="Write redacted JSON summary to path")
    parser.add_argument("--overwrite", action="store_true", help="Allow replacing an existing regular export file")
    return parser.parse_args(list(args))


def cli(args: Sequence[str] | argparse.Namespace, home: Path | None = None) -> int:
    """CLI entrypoint for `intent-guardian legacy-inspect [--json] [--export <path>]`."""
    parsed = args if isinstance(args, argparse.Namespace) else _parse_cli_args(args)
    resolved_home = (getattr(parsed, "home", None) or home or kb_home()).expanduser()
    export_path = getattr(parsed, "export", None)
    try:
        payload = (
            export_redacted(resolved_home, Path(export_path), overwrite=bool(getattr(parsed, "overwrite", False)))
            if export_path is not None
            else inspect_summary(resolved_home)
        )
    except (LegacyInspectError, OSError) as error:
        print(f"LEGACY LEDGER INSPECT: ERROR: {error}", file=sys.stderr)
        return 2
    if getattr(parsed, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(_format_human(payload))
        if export_path is not None:
            print(f"exported: {export_path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return cli(sys.argv[1:] if argv is None else argv)
