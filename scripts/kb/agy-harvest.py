#!/usr/bin/env python3
"""Incrementally harvest Antigravity (AGY) transcript messages into memory.db."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
try:
    from sulde.loader import load_runtime_module as _load_runtime_module
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_runtime_module as _load_runtime_module

memory = _load_runtime_module("tools/kb-index/memory.py", name="memory")
agy_transcript = _load_runtime_module("tools/kb-index/agy_transcript.py", name="agy_transcript")
ingest_hygiene = _load_runtime_module("tools/kb-index/memory_ingest_hygiene.py", name="memory_ingest_hygiene")
_mem_capture = _load_runtime_module("hooks/lib/mem_capture.py", name="mem_capture")
redact_content = _mem_capture.redact_content
source_text = _mem_capture.source_text

DEFAULT_DAYS = 7
STATE_NAME = "agy-harvest-state.json"
META_REL = Path("runtime") / "agy-session-meta.json"
TRANSCRIPT_GLOB = "**/.system_generated/logs/transcript.jsonl"


def default_agy_roots() -> list[Path]:
    configured = os.environ.get("SULDE_AGY_BRAIN_ROOT")
    if configured:
        return [Path(configured).expanduser()]
    home = Path.home()
    return [
        home / ".gemini" / "antigravity-cli" / "brain",
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-ide" / "brain",
    ]


def load_state(path: Path) -> dict[str, int]:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        k: v
        for k, v in value.items()
        if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }


def save_state(path: Path, state: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def load_session_meta(kb_dir: Path) -> dict[str, dict[str, Any]]:
    meta_path = kb_dir / META_REL
    if not meta_path.is_file() or meta_path.is_symlink():
        return {}
    try:
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def conversation_id_from_path(transcript: Path) -> str:
    # Expected layout: .../brain/<conv_id>/.system_generated/logs/transcript.jsonl
    parts = transcript.parts
    for idx, part in enumerate(parts):
        if part == ".system_generated" and idx >= 1:
            return parts[idx - 1]
    return transcript.parent.name


def harvest_file(
    connection: sqlite3.Connection,
    transcript: Path,
    *,
    start_line: int,
    session_meta: dict[str, dict[str, Any]],
    hygiene_stats: dict[str, Any] | None = None,
    batch_cache: dict[tuple[str, str], str] | None = None,
    db_cache: dict[str, list[tuple[str, str]]] | None = None,
    dedup_counter: list[int] | None = None,
) -> tuple[int, int]:
    conv_id = conversation_id_from_path(transcript)
    meta = session_meta.get(conv_id) if isinstance(session_meta.get(conv_id), dict) else {}
    project = str(meta.get("project") or "unknown")
    inserted = 0
    total_lines = 0
    if batch_cache is None:
        batch_cache = {}
    if db_cache is None:
        db_cache = {}
    with transcript.open("rb") as handle:
        offset = 0
        for line_no, raw_line in enumerate(handle, start=1):
            start_offset = offset
            offset += len(raw_line)
            total_lines = line_no
            if line_no <= start_line or not raw_line.endswith(b"\n"):
                continue
            try:
                record = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            parsed = agy_transcript.parse_agy_record(
                record,
                transcript_path=transcript,
                line_number=line_no,
                include_user=True,
            )
            if parsed is None:
                continue
            role = parsed["role"]
            hygiene = ingest_hygiene.sanitize_for_ingest(parsed["text"], role)
            ingest_hygiene.record_hygiene_stats(hygiene_stats, hygiene)
            if not hygiene["keep"]:
                continue
            text = hygiene["content"]
            if memory.is_noise_content(text, role):
                continue
            content = redact_content(text)
            is_dup, cleaned_hash = _mem_capture.is_recent_cleaned_duplicate(
                connection,
                memory,
                project=project,
                role=role,
                content=content,
                ts=parsed["timestamp"],
                batch_cache=batch_cache,
                db_cache=db_cache,
            )
            if is_dup:
                if dedup_counter is not None:
                    dedup_counter[0] += 1
                continue
            src = source_text["message_source"](
                content,
                role,
                memory.MAX_CONTENT,
                path=transcript,
                offset=start_offset,
                end_offset=offset,
                event_id=parsed["event_id"],
                scope=source_text["capture_scope"]({"cwd": meta.get("cwd", "")}, project),
            )
            if (
                memory.add_entry(
                    connection,
                    project=project,
                    session_id=conv_id,
                    source_host="agy",
                    role=role,
                    content=content,
                    ts=parsed["timestamp"],
                    source=src,
                )
                is not None
            ):
                if cleaned_hash:
                    batch_cache[(project, cleaned_hash)] = parsed["timestamp"]
                inserted += 1
    return inserted, total_lines


def harvest(
    *,
    roots: list[Path] | None = None,
    days: int = DEFAULT_DAYS,
    db_path: Path | None = None,
    state_path: Path | None = None,
    kb_dir: Path | None = None,
) -> dict[str, Any]:
    target_db = db_path or memory.memory_db_path()
    base_kb = kb_dir or target_db.parent
    target_state = state_path or (base_kb / STATE_NAME)
    state = load_state(target_state)
    session_meta = load_session_meta(base_kb)
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, days))
    scan_roots = roots if roots is not None else default_agy_roots()
    files: list[Path] = []
    for root in scan_roots:
        if not root.is_dir():
            continue
        for candidate in sorted(root.glob(TRANSCRIPT_GLOB)):
            if not candidate.is_file() or candidate.is_symlink():
                continue
            mtime = datetime.fromtimestamp(candidate.stat().st_mtime, timezone.utc)
            if days <= 0 or mtime >= cutoff:
                files.append(candidate)

    connection = memory.connect(target_db)
    inserted_total = 0
    scanned = 0
    hygiene_stats = ingest_hygiene.new_hygiene_stats()
    batch_cache: dict[tuple[str, str], str] = {}
    db_cache: dict[str, list[tuple[str, str]]] = {}
    dedup_counter = [0]
    try:
        for transcript in files:
            key = str(transcript.resolve())
            prev_lines = state.get(key, 0)
            added, line_count = harvest_file(
                connection,
                transcript,
                start_line=prev_lines,
                session_meta=session_meta,
                hygiene_stats=hygiene_stats,
                batch_cache=batch_cache,
                db_cache=db_cache,
                dedup_counter=dedup_counter,
            )
            inserted_total += added
            state[key] = max(prev_lines, line_count)
            scanned += 1
        if dedup_counter[0] > 0:
            hygiene_stats["dedup_30m_skipped"] = dedup_counter[0]
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    save_state(target_state, state)
    return {
        "schema": "sulde-agy-harvest-v1",
        "source_host": "agy",
        "files_scanned": scanned,
        "entries_inserted": inserted_total,
        "ingest_hygiene": hygiene_stats,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--root", type=Path, action="append", default=[])
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--state", type=Path, default=None)
    args = parser.parse_args(argv)
    summary = harvest(
        roots=args.root or None,
        days=args.days,
        db_path=args.db,
        state_path=args.state,
    )
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
