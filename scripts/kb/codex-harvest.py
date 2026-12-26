#!/usr/bin/env python3
"""Incrementally harvest Codex rollout messages into the local memory database."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
try:
    from sulde.loader import load_runtime_module as _load_runtime_module
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_runtime_module as _load_runtime_module

memory = _load_runtime_module("tools/kb-index/memory.py", name="memory")
ingest_hygiene = _load_runtime_module("tools/kb-index/memory_ingest_hygiene.py", name="memory_ingest_hygiene")
_mem_capture = _load_runtime_module("hooks/lib/mem_capture.py", name="mem_capture")
project_name = _mem_capture.project_name
redact_content = _mem_capture.redact_content
source_text = _mem_capture.source_text


DEFAULT_DAYS = 7
STATE_NAME = "codex-harvest-state.json"
ROLLOUT_GLOB = "**/rollout-*.jsonl"
CHUNK_BYTES = 64 * 1024
SNIFF_BYTES = 512
MAX_STREAM_LINE_BYTES = 16 * 1024 * 1024
MAX_SKIPPED_LOCATORS_PER_FILE = 16
MAX_SKIPPED_LOCATORS_TOTAL = 64
_SKIP_RECORD_TYPE_RE = re.compile(
    rb'"type"\s*:\s*"(?:world_state|event_msg|turn_context|compacted)"'
)
_RESPONSE_ITEM_RE = re.compile(rb'"type"\s*:\s*"response_item"')
_PAYLOAD_OBJECT_RE = re.compile(rb'"payload"\s*:\s*\{')
_MESSAGE_TYPE_RE = re.compile(rb'"type"\s*:\s*"message"')
_SESSION_META_RE = re.compile(rb'"type"\s*:\s*"session_meta"')
SESSION_ID_RE = re.compile(
    r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$"
)
FILENAME_TS_RE = re.compile(r"rollout-(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})-")
INJECTED_PREFIXES = (
    "<apps_instructions",
    "<codex_internal_context",
    "<developer",
    "<environment_context",
    "<permissions instructions",
    "<plugins_instructions",
    "<recommended_plugins",
    "<skill",
    "<skills_instructions",
    "<system",
    "<turn_aborted",
    "<user_shell_command",
    "# agents.md instructions",
    "# instructions",
    "instructions",
)


def load_state(path: Path) -> dict[str, int]:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        print(f"warning: ignoring invalid state file {path}: {error}", file=sys.stderr)
        return {}
    if not isinstance(value, dict):
        print(f"warning: ignoring invalid state file {path}: expected object", file=sys.stderr)
        return {}
    return {
        key: line_count
        for key, line_count in value.items()
        if isinstance(key, str)
        and isinstance(line_count, int)
        and not isinstance(line_count, bool)
        and line_count >= 0
    }


def save_state(path: Path, state: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary), str(path))
    finally:
        if temporary.exists():
            temporary.unlink()


def fallback_session_id(source: Path) -> str:
    match = SESSION_ID_RE.search(source.stem)
    return match.group(1) if match else source.stem.removeprefix("rollout-")


def fallback_timestamp(source: Path) -> str:
    match = FILENAME_TS_RE.match(source.name)
    if match:
        return datetime.strptime(match.group(1), "%Y-%m-%dT%H-%M-%S").isoformat()
    return datetime.fromtimestamp(source.stat().st_mtime, timezone.utc).isoformat()


def message_text(content: Any) -> str:
    return source_text["text_content"](content)


def is_injected(text: str) -> bool:
    normalized = text.lstrip().lower()
    return any(normalized.startswith(prefix) for prefix in INJECTED_PREFIXES)


def metadata(record: Any, source: Path) -> tuple[str, str] | None:
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    identifier = payload.get("id") or payload.get("session_id")
    session_id = str(identifier).strip() if identifier is not None else ""
    return session_id or fallback_session_id(source), project_name(payload.get("cwd"))


def _should_drop_stream_prefix(prefix: bytes, *, skipping_processed: bool) -> bool:
    head = prefix[:SNIFF_BYTES]
    if skipping_processed:
        return not _SESSION_META_RE.search(head)
    if _SKIP_RECORD_TYPE_RE.search(head):
        return True
    return bool(
        _RESPONSE_ITEM_RE.search(head)
        and _PAYLOAD_OBJECT_RE.search(head)
        and not _MESSAGE_TYPE_RE.search(head)
    )


def _append_skipped(
    skipped_out: list[dict[str, Any]] | None,
    source: Path,
    line_number: int,
    offset: int,
    reason: str,
    *,
    limit: int = MAX_SKIPPED_LOCATORS_PER_FILE,
) -> None:
    if skipped_out is not None and len(skipped_out) < limit:
        skipped_out.append({
            "file": source.name,
            "line": line_number,
            "offset": offset,
            "reason": reason,
        })


def _consume_partial_chunk(
    buf: bytearray, segment: bytes, *, skipping_processed: bool
) -> tuple[bool, bool]:
    """Buffer partial bytes or switch to O(1) drop mode until the next newline."""
    if len(buf) < SNIFF_BYTES:
        probe = bytes(buf) + segment[: SNIFF_BYTES - len(buf)]
        if len(probe) >= SNIFF_BYTES and _should_drop_stream_prefix(
            probe, skipping_processed=skipping_processed
        ):
            buf.clear()
            return True, False
    if len(buf) + len(segment) > MAX_STREAM_LINE_BYTES:
        buf.clear()
        return True, not skipping_processed
    buf.extend(segment)
    return False, False


def _validate_start_cursor(
    handle: Any, processed_lines: int, start_byte: int
) -> tuple[int, int]:
    if start_byte <= 0:
        return max(processed_lines, 0), 0
    if processed_lines <= 0:
        return 0, 0
    handle.seek(0, os.SEEK_END)
    file_size = handle.tell()
    if file_size < start_byte:
        return 0, 0
    handle.seek(start_byte - 1)
    if handle.read(1) != b"\n":
        return 0, 0
    return processed_lines, start_byte


def _read_header_metadata(
    handle: Any, source: Path, limit_bytes: int
) -> tuple[str, str, dict[str, Any]]:
    session_id = fallback_session_id(source)
    project = "unknown"
    source_scope: dict[str, Any] = {}
    if limit_bytes <= 0:
        return session_id, project, source_scope
    handle.seek(0)
    header = handle.read(min(CHUNK_BYTES, limit_bytes))
    for raw_line in header.splitlines(keepends=True):
        if not raw_line.endswith(b"\n"):
            break
        if not _SESSION_META_RE.search(raw_line):
            continue
        try:
            record = json.loads(raw_line.decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        found = metadata(record, source)
        if found is not None:
            session_id, project = found
            source_scope = source_text["capture_scope"](record.get("payload"), project)
    return session_id, project, source_scope


def _extract_entry(
    record: Any,
    source: Path,
    *,
    line_number: int,
    session_id: str,
    project: str,
    source_scope: dict[str, Any],
    fallback_ts: str,
    hygiene_stats: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(record, dict) or record.get("type") != "response_item":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "message":
        return None
    role = payload.get("role")
    if not source_text["visible_message"](record, payload):
        return None
    if role not in {"user", "assistant"}:
        return None
    content = message_text(payload.get("content"))
    if not content or is_injected(content):
        return None
    hygiene = ingest_hygiene.sanitize_for_ingest(content, str(role))
    ingest_hygiene.record_hygiene_stats(hygiene_stats, hygiene)
    if not hygiene["keep"]:
        return None
    content = hygiene["content"]
    if is_injected(content) or memory.is_noise_content(content, str(role)):
        return None
    timestamp = record.get("timestamp")
    canonical_session_id, source_host = memory.normalize_session_identity(
        session_id, "codex"
    )
    redacted = redact_content(content)
    return {
        "project": project,
        "session_id": canonical_session_id,
        "source_host": source_host,
        "role": str(role),
        # Keep the legacy producer's prefix-before-strip key. The
        # full redacted message is represented by provenance only.
        "content": redacted[: memory.MAX_CONTENT],
        "ts": str(timestamp) if timestamp else fallback_ts,
        "source": source_text["message_source"](
            redacted, str(role), memory.MAX_CONTENT, path=source,
            line=line_number, event_id=payload.get("id") or record.get("id"),
            stored_text=redacted[: memory.MAX_CONTENT],
            scope=source_scope,
        ),
    }


def _iter_complete_lines(
    handle: Any,
    *,
    start_line: int,
    start_byte: int,
    skip_until_line: int,
    stats_out: dict[str, int] | None = None,
):
    line_number = start_line
    chunk_offset = start_byte
    buf = bytearray()
    dropping = False
    dropping_oversized_error = False

    while chunk := handle.read(CHUNK_BYTES):
        pos = 0
        chunk_len = len(chunk)
        while pos < chunk_len:
            nl = chunk.find(b"\n", pos)
            if dropping:
                if nl == -1:
                    break
                pos = nl + 1
                line_number += 1
                yield line_number, chunk_offset + pos, None, dropping_oversized_error
                dropping = False
                dropping_oversized_error = False
                continue
            if nl == -1:
                dropping, dropping_oversized_error = _consume_partial_chunk(
                    buf, chunk[pos:], skipping_processed=(line_number < skip_until_line)
                )
                break
            line_bytes = bytes(buf) + chunk[pos : nl + 1] if buf else chunk[pos : nl + 1]
            if buf:
                buf.clear()
            pos = nl + 1
            line_number += 1
            yield line_number, chunk_offset + pos, line_bytes, False
        chunk_offset += chunk_len
    if stats_out is not None and (bool(buf.strip()) or dropping):
        stats_out["trailing_incomplete_lines"] = stats_out.get("trailing_incomplete_lines", 0) + 1


def _has_malformed_response_item(record: dict[str, Any]) -> bool:
    if record.get("type") != "response_item":
        return False
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return True
    ptype = payload.get("type")
    if ptype is not None and not isinstance(ptype, str):
        return True
    if ptype != "message":
        return False
    role, content = payload.get("role"), payload.get("content")
    return (role is not None and not isinstance(role, str)) or (
        content is not None and not isinstance(content, (str, list))
    )


def _consume_complete_line(
    line_bytes: bytes,
    source: Path,
    entries: list[dict[str, Any]],
    *,
    line_number: int,
    processed_lines: int,
    session_id: str,
    project: str,
    source_scope: dict[str, Any],
    fallback_ts: str,
    hygiene_stats: dict[str, Any] | None = None,
) -> tuple[str, str, dict[str, Any], str | None]:
    head = line_bytes[:SNIFF_BYTES]
    if line_number <= processed_lines:
        if not _SESSION_META_RE.search(line_bytes):
            return session_id, project, source_scope, None
    elif _SKIP_RECORD_TYPE_RE.search(head):
        return session_id, project, source_scope, None
    elif (
        _RESPONSE_ITEM_RE.search(head)
        and _PAYLOAD_OBJECT_RE.search(line_bytes)
        and not _MESSAGE_TYPE_RE.search(line_bytes)
        and line_bytes.rstrip().endswith(b"}")
    ):
        return session_id, project, source_scope, None

    try:
        record = json.loads(line_bytes.decode("utf-8"))
    except UnicodeDecodeError:
        return session_id, project, source_scope, "invalid_utf8"
    except json.JSONDecodeError:
        return session_id, project, source_scope, "invalid_json"
    if not isinstance(record, dict):
        return session_id, project, source_scope, "non_dict_json"

    try:
        found_metadata = metadata(record, source)
        if found_metadata is not None:
            session_id, project = found_metadata
            source_scope = source_text["capture_scope"](record.get("payload"), project)
    except (TypeError, ValueError, KeyError, AttributeError):
        return session_id, project, source_scope, "record_parse_error"
    if line_number <= processed_lines:
        return session_id, project, source_scope, None
    if _has_malformed_response_item(record):
        return session_id, project, source_scope, "record_parse_error"
    try:
        entry = _extract_entry(
            record, source, line_number=line_number, session_id=session_id,
            project=project, source_scope=source_scope, fallback_ts=fallback_ts,
            hygiene_stats=hygiene_stats,
        )
    except (TypeError, ValueError, KeyError, AttributeError):
        return session_id, project, source_scope, "record_parse_error"
    if entry is not None:
        entries.append(entry)
    return session_id, project, source_scope, None


def _parse_file_stream(
    source: Path,
    processed_lines: int,
    *,
    start_byte: int = 0,
    skipped_out: list[dict[str, Any]] | None = None,
    stats_out: dict[str, int] | None = None,
    hygiene_out: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int, int, int]:
    entries: list[dict[str, Any]] = []
    fallback_ts = fallback_timestamp(source)
    parse_errors = 0
    if stats_out is not None:
        stats_out.setdefault("trailing_incomplete_lines", 0)

    with source.open("rb") as handle:
        eff_lines, eff_byte = _validate_start_cursor(handle, processed_lines, start_byte)
        if eff_byte > 0:
            session_id, project, source_scope = _read_header_metadata(handle, source, eff_byte)
            handle.seek(eff_byte)
            start_line = eff_lines
        else:
            session_id, project, source_scope = fallback_session_id(source), "unknown", {}
            handle.seek(0)
            start_line = 0
        last_complete_line = start_line
        last_complete_offset = eff_byte

        for line_number, end_offset, line_bytes, oversized_err in _iter_complete_lines(
            handle,
            start_line=start_line,
            start_byte=eff_byte,
            skip_until_line=eff_lines,
            stats_out=stats_out,
        ):
            line_start_offset = last_complete_offset
            last_complete_line = line_number
            last_complete_offset = end_offset
            if line_bytes is None:
                if oversized_err:
                    parse_errors += 1
                    _append_skipped(skipped_out, source, line_number, line_start_offset, "oversized_line")
                continue
            session_id, project, source_scope, err_reason = _consume_complete_line(
                line_bytes, source, entries,
                line_number=line_number, processed_lines=eff_lines,
                session_id=session_id, project=project,
                source_scope=source_scope, fallback_ts=fallback_ts,
                hygiene_stats=hygiene_out,
            )
            if err_reason is not None:
                parse_errors += 1
                _append_skipped(skipped_out, source, line_number, line_start_offset, err_reason)

    if eff_byte == 0 and last_complete_line < eff_lines:
        if skipped_out is not None:
            skipped_out.clear()
        if stats_out is not None:
            stats_out["trailing_incomplete_lines"] = 0
        ingest_hygiene.reset_hygiene_stats(hygiene_out)
        return _parse_file_stream(
            source, 0, start_byte=0, skipped_out=skipped_out, stats_out=stats_out, hygiene_out=hygiene_out
        )
    return entries, last_complete_line, parse_errors, last_complete_offset


def parse_file(
    source: Path, processed_lines: int
) -> tuple[list[dict[str, Any]], int, int]:
    entries, last_complete_line, parse_errors, _ = _parse_file_stream(
        source, processed_lines, start_byte=0
    )
    return entries, last_complete_line, parse_errors


def rollout_files(sessions_root: Path, days: int) -> list[Path]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_timestamp = cutoff.timestamp()
    files: list[Path] = []
    if not sessions_root.is_dir():
        return files
    for candidate in sessions_root.glob(ROLLOUT_GLOB):
        try:
            if candidate.is_file() and candidate.stat().st_mtime >= cutoff_timestamp:
                files.append(candidate.resolve())
        except OSError:
            # Keep discovery tolerant; a concurrently removed file is simply absent.
            continue
    return sorted(files)


def database_connection(dry_run: bool):
    # Import lazily: SQLite capture and tool discovery do not require PG's driver.
    from sulde.storage.routing import resolve

    configured = resolve()
    if configured.backend == "postgres":
        # A PG dry-run counts parsed events only; it must not create/modify PG
        # state or silently use a local SQLite file as the selected target.
        return None if dry_run else memory.connect(ensure_schema=False)
    target = memory.memory_db_path()
    if dry_run:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        if target.is_file():
            source = memory.connect_readonly(target)
            try:
                source.backup(connection)
            finally:
                source.close()
        else:
            memory.create_schema(connection)
        return connection
    if target.is_file():
        return memory.connect(target)
    target = memory.initialize(target)
    return memory.connect(target)


def _report_skipped_lines(
    counters: dict[str, Any],
    source: Path,
    parse_errors: int,
    file_skipped: list[dict[str, Any]],
) -> None:
    if not file_skipped:
        return
    remaining = MAX_SKIPPED_LOCATORS_TOTAL - len(counters["skipped_lines"])
    if remaining > 0:
        counters["skipped_lines"].extend(file_skipped[:remaining])
    sample = ",".join(
        f"L{item['line']}@{item['offset']}:{item['reason']}"
        for item in file_skipped[:4]
    )
    print(
        f"warning: harvest skipped malformed lines file={source.name} count={parse_errors} sample={sample}",
        file=sys.stderr,
    )


def run(days: int, dry_run: bool) -> dict[str, Any]:
    sessions_root = Path.home() / ".codex" / "sessions"
    state_path = memory.kb_home() / STATE_NAME
    state = load_state(state_path)
    files = rollout_files(sessions_root, days)
    counters: dict[str, Any] = {
        "scanned_files": len(files),
        "new_entries": 0,
        "parsed_entries": 0,
        "parse_errors": 0,
        "skipped_lines_count": 0,
        "trailing_incomplete_lines": 0,
        "failed_files": 0,
        "skipped_lines": [],
        "ingest_hygiene": ingest_hygiene.new_hygiene_stats(),
    }
    connection = database_connection(dry_run)
    if connection is None:
        counters["dry_run_mode"] = "parse_only"
    try:
        for source in files:
            source_key = str(source)
            cursor_key = f"codex-lines:{source_key}"
            byte_cursor_key = f"codex-bytes:{source_key}"
            try:
                # DB cursor is authoritative. Legacy JSON is a compatibility
                # projection; a first safe rescan keeps the original entry key.
                before = memory.capture_offset(connection, cursor_key) if connection is not None else state.get(source_key, 0)
                before_bytes = memory.capture_offset(connection, byte_cursor_key) if connection is not None else 0
                file_skipped: list[dict[str, Any]] = []
                file_stats: dict[str, int] = {"trailing_incomplete_lines": 0}
                file_hygiene = ingest_hygiene.new_hygiene_stats()
                entries, processed_lines, parse_errors, processed_bytes = _parse_file_stream(
                    source,
                    before,
                    start_byte=before_bytes,
                    skipped_out=file_skipped,
                    stats_out=file_stats,
                    hygiene_out=file_hygiene,
                )
                counters["parsed_entries"] += len(entries)
                counters["parse_errors"] += parse_errors
                counters["skipped_lines_count"] += parse_errors
                counters["trailing_incomplete_lines"] += file_stats.get("trailing_incomplete_lines", 0)
                ingest_hygiene.merge_hygiene_stats(counters["ingest_hygiene"], file_hygiene)
                _report_skipped_lines(counters, source, parse_errors, file_skipped)
                if connection is None:
                    continue
                file_inserted = 0
                for entry in entries:
                    if memory.add_entry(connection, **entry) is not None:
                        file_inserted += 1
                memory.set_capture_offset(connection, cursor_key, processed_lines)
                memory.set_capture_offset(connection, byte_cursor_key, processed_bytes)
                connection.commit()
                counters["new_entries"] += file_inserted
                if not dry_run:
                    state[source_key] = processed_lines
            except Exception as error:
                if connection is not None:
                    connection.rollback()
                counters["failed_files"] += 1
                # No raw source data or provider error text goes into diagnostics.
                print(f"warning: harvest source failed error={type(error).__name__}", file=sys.stderr)
        if not dry_run:
            save_state(state_path, state)
    finally:
        if connection is not None:
            connection.close()
    return counters


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.days < 0:
        parser.error("--days must be zero or greater")
    counters = run(args.days, args.dry_run)
    print(
        " ".join(
            f"{key}={value}"
            for key, value in counters.items()
            if not isinstance(value, (list, dict, tuple, set))
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
