"""Fast raw UserPromptSubmit capture for sulde-mem (no embedding)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any


def _load_local(name: str, path: Path):
    try:
        from sulde.loader import load_module
    except ImportError:
        _loader_spec = importlib.util.spec_from_file_location(
            "sulde.loader", Path(__file__).resolve().parents[2] / "sulde" / "loader.py"
        )
        assert _loader_spec is not None and _loader_spec.loader is not None
        _loader_mod = importlib.util.module_from_spec(_loader_spec)
        _loader_spec.loader.exec_module(_loader_mod)
        load_module = _loader_mod.load_module
    return load_module(path, name=name)


_HERE = Path(__file__).resolve().parent
_recall_log = _load_local("_sulde_hook_recall_log", _HERE / "recall_log.py")
classify_recall_source = _recall_log.classify_recall_source
mem_recall_opportunity_key = _recall_log.mem_recall_opportunity_key
RECALL_LOG_FILENAME = _recall_log.LOG_FILENAME
_session_identity = _load_local("_sulde_hook_session_identity", _HERE / "session_identity.py")
normalize_session_identity = _session_identity.normalize_session_identity
infer_source_host = _session_identity.infer_source_host
project_name = _load_local("_sulde_hook_project_identity", _HERE / "project_identity.py").project_name
_source_mod = _load_local("_sulde_hook_memory_source", _HERE / "memory_source.py")
source_text = vars(_source_mod)
_transcript_locator = _load_local("_sulde_hook_transcript_locator", _HERE / "transcript_locator.py")
normalize_cwd_key = _transcript_locator.normalize_cwd_key
resolve_transcript_path = _transcript_locator.resolve_transcript_path
parse_codex_record = _transcript_locator.parse_codex_record
_noise_category = _load_local("_sulde_hook_prompt_noise", _HERE / "prompt_noise.py").noise_category
_agy_transcript = _load_local("_sulde_hook_agy_transcript", _HERE.parents[1] / "tools" / "kb-index" / "agy_transcript.py")
_ingest_hygiene = _load_local("_sulde_hook_memory_ingest_hygiene", _HERE.parents[1] / "tools" / "kb-index" / "memory_ingest_hygiene.py")
try:
    from sulde.platform import path_guard as _PATH_GUARD
except ImportError:
    _PATH_GUARD = _load_local("_sulde_path_guard", _HERE.parents[1] / "sulde" / "platform" / "path_guard.py")

MAX_SCAN_BYTES = 2 * 1024 * 1024
MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_OVERSIZED_DRAIN_BYTES = 16 * 1024 * 1024
MAX_SCAN_RECORDS = 256
MAX_LINE_COUNT_PREFIX_BYTES = 64 * 1024 * 1024
MAX_SKIPPED_LOCATORS = 16
DEDUP_MIN_CHARS = _ingest_hygiene.DEDUP_MIN_CHARS
DEDUP_WINDOW_SECONDS = _ingest_hygiene.DEDUP_WINDOW_SECONDS
_WORLD_STATE_HEAD_RE = re.compile(rb'"type"\s*:\s*"world_state"')


SYSTEM_PREFIXES = (
    "<task-notification",
    "<system-reminder",
    "[task-notification]",
    "[system reminder]",
    "task-notification:",
)
ADOPTION_WINDOW = timedelta(minutes=30)
MIN_ADOPTION_FRAGMENT_CHARS = 12
ANSWER_TOKEN_RE = re.compile(
    r"(?:答案(?:是|为)|(?<![=!<>])(?:=>|->|=|→))\s*"
    r"[`'\"“”‘’]*([A-Za-z_][A-Za-z0-9_.:/+\-]*|\d+(?:\.\d+)?|[\u4e00-\u9fff]{2,20})",
    re.IGNORECASE,
)
ENGLISH_ENTITY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.+\-]{2,}")
HAN_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
ENTITY_STOPWORDS = {
    "about", "after", "before", "could", "from", "have", "into", "memory",
    "need", "problem", "question", "recall", "should", "sulde", "system",
    "that", "their", "there", "these", "they", "this", "those", "with",
}
ANSWER_STOPWORDS = ENTITY_STOPWORDS | {
    "false", "none", "null", "true", "unknown", "不是", "问题", "回答",
    "答案", "系统", "记忆", "需要", "召回",
}
HAN_GENERIC_TERMS = (
    "问题", "需要", "系统", "记忆", "召回", "这个", "那个", "一个", "已经",
    "没有", "可以", "进行", "处理", "内容", "结果", "方式", "功能", "如果",
    "因为", "所以", "然后", "以及", "是否", "什么", "怎么", "如何", "必须",
    "应该", "我们", "你们", "他们",
)


@lru_cache(maxsize=1)
def load_secret_module():
    path = Path(__file__).resolve().parents[2] / "scripts" / "kb" / "mem-secret-scan.py"
    spec = importlib.util.spec_from_file_location("sulde_mem_secret_scan", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load secret scanner: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def redact_content(content: str) -> str:
    """Redact known secret forms and report only the matched pattern names."""
    scanner = load_secret_module()
    matched = [name for name, pattern in scanner.PATTERNS if pattern.search(content)]
    if not matched:
        return content
    print(f"sulde-mem: redacted secret pattern={','.join(matched)}", file=sys.stderr)
    return scanner.redact_text(content)


@lru_cache(maxsize=1)
def _memory_module():
    return _load_local(
        "memory",
        Path(__file__).resolve().parents[2] / "tools/kb-index/memory.py",
    )


def _text_content(content: Any) -> str:
    return source_text["text_content"](content)


def _message_text(record: dict[str, Any], role: str | None = None) -> str:
    message = record.get("message")
    if not isinstance(message, dict) or not source_text["visible_message"](record, message):
        return ""
    if role and message.get("role") != role:
        return ""
    return _text_content(message.get("content"))


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                value = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(value, dict):
                rows.append(value)
    return rows


def _append_health_event(home: Path, event: dict[str, Any]) -> None:
    """Best-effort observability without storing prompt or response bodies."""
    record = {"ts": datetime.now(timezone.utc).isoformat(), **event}
    try:
        path = home / "mem-adoption-health.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError as error:
        print(f"sulde-mem: adoption health write failed error={type(error).__name__}", file=sys.stderr)


def _health_source_host(recall: dict[str, Any] | None, session_id: str, source_host: str = "unknown") -> str:
    for cand in ((recall or {}).get("source_host"), source_host, (recall or {}).get("channel"), normalize_session_identity(session_id, "unknown")[1]):
        if (val := str(cand or "").strip().lower()) in {"claude", "codex", "agy"}:
            return val
    return "unknown"


def _sessions_match(recall_row: dict[str, Any], session_id: str, source_host: str) -> tuple[bool, bool]:
    recall_session = recall_row.get("session_id")
    if not isinstance(recall_session, str) or not recall_session.strip():
        return True, False
    recall_host = recall_row.get("source_host") or recall_row.get("channel") or "unknown"
    norm_target, target_host = normalize_session_identity(session_id, source_host)
    norm_recall, rec_host = normalize_session_identity(recall_session, recall_host)
    if norm_target == norm_recall:
        return True, True
    if target_host == "unknown" and rec_host != "unknown":
        return (m := normalize_session_identity(session_id, rec_host)[0] == norm_recall), m
    if rec_host == "unknown" and target_host != "unknown":
        return (m := norm_target == normalize_session_identity(recall_session, target_host)[0]), m
    return False, False


def _cwds_compatible(recall_cwd: str, cwd: str, *, strict_session: bool) -> bool:
    if not recall_cwd or not cwd:
        return True
    norm_recall, norm_cur = normalize_cwd_key(recall_cwd), normalize_cwd_key(cwd)
    if norm_recall == norm_cur:
        return True
    if not strict_session:
        return False
    base_r, base_c = norm_recall.split("/.worktrees/", 1)[0], norm_cur.split("/.worktrees/", 1)[0]
    return bool(base_r) and base_r == base_c


def _classified_opportunities(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    try:
        rows = _read_jsonl(path)
    except OSError:
        return set()
    return {
        str(row["opportunity_id"]) if row.get("opportunity_id") else f"legacy:{row['recall_ts']}"
        for row in rows if row.get("opportunity_id") or row.get("recall_ts")
    }


def _has_valid_injected(row: dict[str, Any]) -> bool:
    return isinstance(inj := row.get("injected"), list) and any(isinstance(v, int) and not isinstance(v, bool) for v in inj)


def _latest_recall(
    path: Path, *, assistant_ts: str, session_id: str, cwd: str,
    source_host: str = "unknown", adoption_log_path: Path | None = None,
) -> dict[str, Any] | None:
    if (assistant_time := _parse_timestamp(assistant_ts)) is None:
        return None
    try:
        rows = _read_jsonl(path)
    except OSError:
        return None
    candidates: list[tuple[datetime, int, str, dict[str, Any]]] = []
    for idx, row in enumerate(rows):
        recall_time = _parse_timestamp(row.get("ts"))
        if recall_time is None or recall_time > assistant_time or assistant_time - recall_time > ADOPTION_WINDOW:
            continue
        matched, strict_session = _sessions_match(row, session_id, source_host)
        if not matched or not _cwds_compatible(str(row.get("cwd") or ""), cwd, strict_session=strict_session):
            continue
        if classify_recall_source(row) == "mem" and (opp_key := mem_recall_opportunity_key(row)) is not None:
            candidates.append((recall_time, idx, opp_key, row))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    if any(_has_valid_injected(row) for _, _, _, row in candidates):
        classified = _classified_opportunities(adoption_log_path or (path.parent / "mem-adoption-log.jsonl"))
        if (preferred := next((row for _, _, opp_key, row in candidates if _has_valid_injected(row) and opp_key not in classified), None)) is not None:
            return preferred
    return candidates[0][3]


def _contains_fragment(assistant_text: str, entry_content: str) -> bool:
    n = MIN_ADOPTION_FRAGMENT_CHARS
    if len(assistant_text) < n or len(entry_content) < n:
        return False
    frags = {assistant_text[i : i + n] for i in range(len(assistant_text) - n + 1)}
    return any(entry_content[i : i + n] in frags for i in range(len(entry_content) - n + 1))


def _answer_tokens(entry_content: str) -> set[str]:
    tokens: set[str] = set()
    for match in ANSWER_TOKEN_RE.finditer(entry_content):
        token = match.group(1).strip("`'\"“”‘’.,，。:：;；!?！？()（）[]【】")
        if len(token) >= 2 and token.lower() not in ANSWER_STOPWORDS:
            tokens.add(token)
    return tokens


def _contains_token(text: str, token: str) -> bool:
    if token.isascii():
        return bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", text, re.IGNORECASE))
    return token in text


def _significant_han(token: str) -> bool:
    remainder = token
    for generic in HAN_GENERIC_TERMS:
        remainder = remainder.replace(generic, "")
    return len(remainder) >= 3 and len(set(remainder)) > 1


def _han_ngrams(text: str) -> set[str]:
    tokens: set[str] = set()
    for run in HAN_RUN_RE.findall(text):
        for size in range(3, min(len(run), 12) + 1):
            tokens.update(run[index : index + size] for index in range(len(run) - size + 1))
    return tokens


def _shared_entities(entry_content: str, assistant_text: str) -> set[str]:
    entry_en = {t.lower() for t in ENGLISH_ENTITY_RE.findall(entry_content)}
    asst_en = {t.lower() for t in ENGLISH_ENTITY_RE.findall(assistant_text)}
    shared = {t for t in entry_en & asst_en if t not in ENTITY_STOPWORDS}
    candidates = sorted(
        (t for t in _han_ngrams(entry_content) & _han_ngrams(assistant_text) if _significant_han(t)),
        key=lambda t: (-len(t), t),
    )
    accepted: list[str] = []
    occ_e: list[tuple[int, int]] = []
    occ_a: list[tuple[int, int]] = []
    for token in candidates:
        if any(token in existing for existing in accepted):
            continue
        es, as_ = entry_content.find(token), assistant_text.find(token)
        er, ar = (es, es + len(token)), (as_, as_ + len(token))
        if any(er[0] < end and start < er[1] for start, end in occ_e) or any(ar[0] < end and start < ar[1] for start, end in occ_a):
            continue
        accepted.append(token)
        occ_e.append(er)
        occ_a.append(ar)
    shared.update(accepted)
    return shared


def _adoption_match(assistant_text: str, entry: sqlite3.Row) -> str | None:
    content = str(entry["content"])
    if _contains_fragment(assistant_text, content) or any(isinstance(v, str) and bool(v) and v in assistant_text for v in (entry["ts"], entry["project"])):
        return "exact_span"
    if any(_contains_token(assistant_text, token) for token in _answer_tokens(content)):
        return "answer_token"
    return "entity_overlap" if len(_shared_entities(content, assistant_text)) >= 3 else None


def _is_adopted(assistant_text: str, entry: sqlite3.Row) -> bool:
    return _adoption_match(assistant_text, entry) is not None


def detect_adoptions(
    connection: sqlite3.Connection, *, home: Path, assistant_text: str, assistant_ts: str,
    session_id: str, cwd: str, source_host: str = "unknown", write: bool = True,
) -> list[dict[str, Any]]:
    """Classify the latest eligible mem injection for one assistant response."""
    recall = _latest_recall(home / RECALL_LOG_FILENAME, assistant_ts=assistant_ts, session_id=session_id, cwd=cwd, source_host=source_host, adoption_log_path=home / "mem-adoption-log.jsonl")
    if recall is None:
        _append_health_event(home, {"status": "skipped", "skip_reason": "no_latest_recall", "session_id": session_id, "source_host": _health_source_host(None, session_id, source_host)})
        return []
    return _classify_recall(connection, home=home, recall=recall, assistant_text=assistant_text, session_id=session_id, source_host=source_host, write=write)


def _classify_recall(
    connection: sqlite3.Connection, *, home: Path, recall: dict[str, Any],
    assistant_text: str, session_id: str, write: bool, source_host: str = "unknown",
) -> list[dict[str, Any]]:
    effective_host, injected = _health_source_host(recall, session_id, source_host), recall.get("injected")
    if not isinstance(injected, list) or not injected:
        dr = recall.get("drop_reason")
        skip_reason = "suppressed_empty" if isinstance(injected, list) and not injected and isinstance(dr, str) and dr in _recall_log.VALID_DROP_REASONS else "empty_or_invalid_injected"
        _append_health_event(home, {"opportunity_id": recall.get("opportunity_id"), "status": "skipped", "skip_reason": skip_reason, "session_id": session_id, "source_host": effective_host})
        return []
    entry_ids = [item for item in injected if isinstance(item, int) and not isinstance(item, bool)]
    if not entry_ids:
        _append_health_event(home, {"opportunity_id": recall.get("opportunity_id"), "status": "skipped", "skip_reason": "invalid_injected_ids", "session_id": session_id, "source_host": effective_host})
        return []
    entries = {int(row["id"]): row for row in _memory_module().entries_by_id(connection, entry_ids)}
    detected_at, events = datetime.now(timezone.utc).isoformat(), []
    for entry_id in entry_ids:
        matched_by = _adoption_match(assistant_text, entries[entry_id]) if entry_id in entries else None
        adopted = matched_by is not None
        events.append({
            "ts": detected_at, "session_id": session_id, "source_host": effective_host,
            "recall_ts": recall.get("ts"), "entry_id": entry_id,
            "verdict": "adopted" if adopted else "ignored",
            "adoption_verdict": "adopted" if adopted else "not_adopted",
            "matched_by": matched_by, "opportunity_id": recall.get("opportunity_id"),
            "channel": recall.get("channel", effective_host),
        })
    if write and events:
        try:
            path = home / "mem-adoption-log.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                for event in events:
                    stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError as error:
            _append_health_event(home, {"opportunity_id": recall.get("opportunity_id"), "status": "write_failed", "error": type(error).__name__, "session_id": session_id, "source_host": effective_host})
        else:
            adopted_count = sum(1 for ev in events if ev["verdict"] == "adopted")
            _append_health_event(home, {
                "opportunity_id": recall.get("opportunity_id"), "status": "classified",
                "session_id": session_id, "source_host": effective_host, "event_count": len(events),
                "adopted_count": adopted_count, "not_adopted_count": len(events) - adopted_count,
            })
    return events


def _transcript_is_unsafe(transcript: Path, kb_dir: Path) -> bool:
    if _PATH_GUARD.is_reparse_or_symlink(transcript) or _PATH_GUARD.is_reparse_or_symlink(transcript.parent):
        return True
    temp_root, home_root = Path(tempfile.gettempdir()), Path.home()
    stop_at: Path | None = None
    for root in (kb_dir, temp_root, temp_root.resolve(), home_root, home_root.resolve()):
        try:
            rel = transcript.relative_to(root)
        except ValueError:
            continue
        stop_at = root if not rel.parts else ((root / rel.parts[0]) if _PATH_GUARD.is_reparse_or_symlink(root) else root)
        break
    return _PATH_GUARD.has_symlink_ancestor(transcript, stop_at=stop_at)


def _open_regular_transcript(transcript: Path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | (0 if os.name == "nt" else os.O_NONBLOCK)
    fd = os.open(transcript, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or _PATH_GUARD.is_reparse_or_symlink(transcript):
            raise OSError("transcript is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def _drain_to_newline(stream, limit_bytes: int) -> tuple[bool, int]:
    drained = 0
    while drained < limit_bytes:
        chunk = stream.readline(min(65536, limit_bytes - drained))
        if not chunk:
            return False, drained
        drained += len(chunk)
        if chunk.endswith(b"\n"):
            return True, drained
    return False, drained


def _count_newlines_before(transcript: Path, byte_offset: int) -> int:
    if byte_offset <= 0:
        return 0
    if byte_offset > MAX_LINE_COUNT_PREFIX_BYTES:
        return -1
    count, remaining = 0, byte_offset
    try:
        with _open_regular_transcript(transcript) as stream:
            while remaining > 0:
                chunk = stream.read(min(65536, remaining))
                if not chunk:
                    break
                count += chunk.count(b"\n")
                remaining -= len(chunk)
    except OSError:
        return -1
    return count


def _record_skipped(skipped_out: list[dict[str, Any]] | None, line: int, offset: int, reason: str) -> None:
    if skipped_out is not None and len(skipped_out) < MAX_SKIPPED_LOCATORS:
        skipped_out.append({"line": line, "offset": offset, "reason": reason})


def _parse_codex_safe(record: dict[str, Any], include_user: bool, skipped: list[dict[str, Any]], line: int, start: int) -> tuple[dict[str, Any] | None, int]:
    try:
        p = record.get("payload")
        if not isinstance(p, dict) or (p.get("type") is not None and not isinstance(p.get("type"), str)):
            raise TypeError("codex payload")
        if p.get("type") == "message" and ((p.get("role") is not None and not isinstance(p.get("role"), str)) or (p.get("content") is not None and not isinstance(p.get("content"), (str, list)))):
            raise TypeError("codex message")
        return parse_codex_record(record, include_user=include_user), 0
    except (TypeError, ValueError, KeyError, AttributeError):
        _record_skipped(skipped, line, start, "record_parse_error")
        return None, 1


def _read_bounded_transcript_lines(transcript: Path, offset: int, *, skipped_out: list[dict[str, Any]] | None = None) -> tuple[list[tuple[dict[str, Any], int, int, int]], int, int]:
    records: list[tuple[dict[str, Any], int, int, int]] = []
    new_offset, parse_errors, bytes_read, batch_line, total_drained_bytes = offset, 0, 0, 0, 0
    with _open_regular_transcript(transcript) as stream:
        stream.seek(offset)
        while len(records) < MAX_SCAN_RECORDS:
            start = stream.tell()
            raw_line = stream.readline(512)
            if not raw_line:
                break
            if not raw_line.endswith(b"\n") and _WORLD_STATE_HEAD_RE.search(raw_line):
                budget = MAX_OVERSIZED_DRAIN_BYTES - total_drained_bytes - len(raw_line)
                found_nl, drained = _drain_to_newline(stream, max(0, budget))
                total_drained_bytes += len(raw_line) + drained
                if not found_nl:
                    break
                batch_line, new_offset = batch_line + 1, stream.tell()
                continue
            if not raw_line.endswith(b"\n"):
                raw_line += stream.readline(MAX_LINE_BYTES + 1 - len(raw_line))
            if len(raw_line) > MAX_LINE_BYTES and not raw_line.endswith(b"\n"):
                budget = MAX_OVERSIZED_DRAIN_BYTES - total_drained_bytes
                found_nl, drained = _drain_to_newline(stream, max(0, budget))
                total_drained_bytes += drained
                if not found_nl:
                    break
                batch_line, new_offset, parse_errors, bytes_read = batch_line + 1, stream.tell(), parse_errors + 1, bytes_read + len(raw_line)
                _record_skipped(skipped_out, batch_line, start, "oversized_line")
                if bytes_read >= MAX_SCAN_BYTES:
                    break
                continue
            # Never advance past an unfinished trailing JSONL line.
            if not raw_line.endswith(b"\n") or (bytes_read > 0 and bytes_read + len(raw_line) > MAX_SCAN_BYTES):
                break
            batch_line, new_offset, bytes_read = batch_line + 1, stream.tell(), bytes_read + len(raw_line)
            try:
                record = json.loads(raw_line.decode("utf-8"))
                if not isinstance(record, dict):
                    raise TypeError("non_dict_json")
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as err:
                parse_errors += 1
                reason = "invalid_utf8" if isinstance(err, UnicodeDecodeError) else ("non_dict_json" if isinstance(err, TypeError) else "invalid_json")
                _record_skipped(skipped_out, batch_line, start, reason)
                continue
            records.append((record, start, new_offset, batch_line))
    return records, new_offset, parse_errors


def is_recent_cleaned_duplicate(
    connection: Any, memory: Any, *, project: str, role: str, content: str, ts: str,
    batch_cache: dict[tuple[str, str], str], db_cache: dict[str, list[tuple[str, str]]] | None = None,
    window_seconds: int = DEDUP_WINDOW_SECONDS,
) -> tuple[bool, str]:
    """Check whether redacted role=='user' content (>=40 chars) duplicates a 30m post-strip entry."""
    if role != "user" or len(content) < DEDUP_MIN_CHARS:
        return False, ""
    if db_cache is not None and project in db_cache:
        recent = db_cache[project]
    else:
        is_pg = bool(getattr(memory, "storage", None) and memory.storage.is_postgres(connection))
        recent = _ingest_hygiene.index_recent_user_hashes(connection.execute(_ingest_hygiene.recent_user_entries_sql(is_pg), (project,)).fetchall())
        if db_cache is not None:
            db_cache[project] = recent
    return _ingest_hygiene.match_recent_cleaned_duplicate(
        project=project, role=role, content=content, ts=ts,
        batch_cache=batch_cache, recent_hashes=recent, window_seconds=window_seconds,
    )


def _scan_transcript(
    connection, transcript: Path, session_id: str, project: str, memory, *,
    source_host: str = "unknown", cwd: str = "", home: Path | None = None, include_user_from_transcript: bool = False,
    hygiene_stats: dict[str, Any] | None = None, batch_cache: dict[tuple[str, str], str] | None = None,
    db_cache: dict[str, list[tuple[str, str]]] | None = None, dedup_counter: list[int] | None = None,
) -> int:
    kb_dir = Path(home).expanduser().resolve() if home is not None else memory.memory_db_path().parent
    skipped_lines: list[dict[str, Any]] = []
    batch_cache = {} if batch_cache is None else batch_cache
    db_cache = {} if db_cache is None else db_cache
    try:
        if _transcript_is_unsafe(transcript, kb_dir):
            raise OSError("unsafe transcript path")
        offset = min(memory.capture_offset(connection, str(transcript)), transcript.stat().st_size)
        records, new_offset, parse_errors = _read_bounded_transcript_lines(transcript, offset, skipped_out=skipped_lines)
    except OSError as error:
        _append_health_event(kb_dir, {"status": "source_unavailable", "error": type(error).__name__, "session_id": session_id})
        return 0
    needs_prefix_lines = offset > 0 and (bool(skipped_lines) or any(_agy_transcript.is_agy_record(rec) and bool(rec.get("truncated_fields")) for rec, _, _, _ in records))
    base_line_count = _count_newlines_before(transcript, offset) if needs_prefix_lines else 0
    inserted, last_assistant = 0, None
    for record, start, end, batch_line in records:
        if _agy_transcript.is_agy_record(record):
            line_number = (base_line_count + batch_line) if (offset == 0 or (needs_prefix_lines and base_line_count >= 0)) else 0
            parsed = _agy_transcript.parse_agy_record(record, transcript_path=transcript, line_number=line_number, include_user=include_user_from_transcript)
            if parsed is None:
                continue
            role, text, timestamp, event_id = parsed["role"], parsed["text"], parsed["timestamp"], parsed["event_id"]
        elif record.get("type") == "response_item":
            parsed, rec_err = _parse_codex_safe(record, include_user_from_transcript, skipped_lines, batch_line, start)
            parse_errors += rec_err
            if parsed is None:
                continue
            role, text, timestamp, event_id = parsed["role"], parsed["text"], parsed["timestamp"], parsed["event_id"]
        else:
            message = record.get("message")
            is_summary = bool(record.get("isCompactSummary")) or (isinstance(message, dict) and bool(message.get("isCompactSummary")))
            role = "summary" if is_summary else "assistant"
            text = _message_text(record, None if is_summary else "assistant")
            if not text:
                continue
            timestamp = str(record.get("timestamp") or datetime.now(timezone.utc).isoformat())
            event_id = record.get("uuid") or record.get("id")
        hygiene = _ingest_hygiene.sanitize_for_ingest(text, role)
        _ingest_hygiene.record_hygiene_stats(hygiene_stats, hygiene)
        if not hygiene["keep"]:
            continue
        text = hygiene["content"]
        if role == "assistant" and _noise_category(text, role) not in {"notification", "system_prompt", "image_placeholder"}:
            last_assistant = (text, timestamp)
        if memory.is_noise_content(text, role):
            continue
        content = redact_content(text)
        is_dup, cleaned_hash = is_recent_cleaned_duplicate(connection, memory, project=project, role=role, content=content, ts=timestamp, batch_cache=batch_cache, db_cache=db_cache)
        if is_dup:
            if dedup_counter is not None:
                dedup_counter[0] += 1
            continue
        source = source_text["message_source"](content, role, memory.MAX_CONTENT, path=transcript, offset=start, end_offset=end, event_id=event_id, scope=source_text["capture_scope"](record, project))
        if memory.add_entry(connection, project=project, session_id=session_id, source_host=source_host, role=role, content=content, ts=timestamp, source=source) is not None:
            if cleaned_hash:
                batch_cache[(project, cleaned_hash)] = timestamp
            inserted += 1
    if last_assistant:
        detect_adoptions(connection, home=kb_dir, assistant_text=last_assistant[0], assistant_ts=last_assistant[1], session_id=session_id, cwd=cwd, source_host=source_host)
    if parse_errors:
        if offset > 0 and skipped_lines:
            base = base_line_count if needs_prefix_lines else _count_newlines_before(transcript, offset)
            for item in skipped_lines:
                item["line"] = (base + item["line"]) if base >= 0 else 0
        skipped_lines.sort(key=lambda item: (item["line"], item["offset"]))
        ev = {"status": "source_parse_error", "session_id": session_id, "source_host": _health_source_host(None, session_id, source_host), "complete_line_errors": parse_errors, **({"skipped_lines": skipped_lines} if skipped_lines else {})}
        _append_health_event(kb_dir, ev)
    # Entry inserts and this offset are committed together by the caller.
    memory.set_capture_offset(connection, str(transcript), new_offset)
    return inserted


def _open_memory_db(memory: Any, home: Path | None) -> tuple[Any | None, Path]:
    if home is None:
        database = memory.memory_db_path()
        return (memory.connect(database), database.parent) if memory.capture_enabled() else (None, database.parent)
    resolved_home = Path(home).expanduser().resolve()
    database = resolved_home / "memory.db"
    storage = getattr(memory, "storage", None)
    target = storage.resolve(resolved_home) if storage is not None else None
    if target is not None and target.backend == "postgres":
        return storage.connect_pg(target), resolved_home
    if not database.is_file() or _PATH_GUARD.is_reparse_or_symlink(database):
        return None, resolved_home
    connection = sqlite3.connect(database, timeout=1.5)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 1500")
        ensure = getattr(memory, "_ensure_schema", None)
        ensure(connection) if callable(ensure) else memory.create_schema(connection)
        return connection, resolved_home
    except Exception:
        connection.close()
        raise


def _capture_payload_prompt(
    connection: Any, *, memory: Any, payload: dict[str, Any], prompt: str,
    project: str, session_id: str, source_host: str, now: str,
    batch_cache: dict[tuple[str, str], str] | None = None, db_cache: dict[str, list[tuple[str, str]]] | None = None,
    dedup_counter: list[int] | None = None,
) -> int:
    content, cache = redact_content(prompt), ({} if batch_cache is None else batch_cache)
    is_dup, cleaned_hash = is_recent_cleaned_duplicate(connection, memory, project=project, role="user", content=content, ts=now, batch_cache=cache, db_cache=db_cache)
    if is_dup:
        if dedup_counter is not None:
            dedup_counter[0] += 1
        return 0
    source = source_text["message_source"](content, "user", memory.MAX_CONTENT, event_id=payload.get("event_id") or payload.get("prompt_id") or payload.get("request_id"), scope=source_text["capture_scope"](payload, project))
    if memory.add_entry(connection, project=project, session_id=session_id, source_host=source_host, role="user", content=content, ts=now, source=source) is not None:
        if cleaned_hash:
            cache[(project, cleaned_hash)] = now
        return 1
    return 0


def run(payload: dict[str, Any], *, home: Path | None = None, include_user_from_transcript: bool = False, hygiene_out: dict[str, Any] | None = None) -> int:
    """Capture current user prompt, prior assistant text, and compact summaries."""
    fallback_home = Path(home).expanduser().resolve() if home is not None else Path(os.environ.get("SULDE_KB_HOME") or Path.home() / ".sulde/data/kb")
    try:
        memory = _memory_module()
        hygiene_stats = _ingest_hygiene.ensure_hygiene_stats(hygiene_out)
        raw_prompt = str(payload.get("prompt") or "").strip()
        unwrapped = _agy_transcript.strip_agy_user_wrappers(raw_prompt) if "<USER_REQUEST>" in raw_prompt else raw_prompt
        prompt_hygiene = _ingest_hygiene.sanitize_for_ingest(unwrapped, "user") if unwrapped else None
        if prompt_hygiene is not None:
            _ingest_hygiene.record_hygiene_stats(hygiene_stats, prompt_hygiene)
        prompt = prompt_hygiene["content"] if (prompt_hygiene is not None and prompt_hygiene["keep"]) else ""
        capture_prompt = bool(prompt) and not prompt.lower().startswith(SYSTEM_PREFIXES) and not memory.is_noise_content(prompt, "user")
        resolved_session, source_host = _session_identity.resolve_payload_session_identity(payload, default_host="claude")
        if not (session_id := resolved_session or ""):
            return 0
        connection, kb_dir = _open_memory_db(memory, home)
        if connection is None:
            return 0
        cwd = Path(str(payload.get("cwd") or os.getcwd()))
        project, now, inserted = project_name(cwd), datetime.now(timezone.utc).isoformat(), 0
        transcript_path = resolve_transcript_path(payload, session_id, source_host)
        health_host = source_host if source_host in {"claude", "codex", "agy"} else "unknown"
        batch_cache, db_cache, dedup_counter = {}, {}, [0]
        try:
            if capture_prompt and not include_user_from_transcript:
                inserted += _capture_payload_prompt(connection, memory=memory, payload=payload, prompt=prompt, project=project, session_id=session_id, source_host=source_host, now=now, batch_cache=batch_cache, db_cache=db_cache, dedup_counter=dedup_counter)
            if transcript_path is not None:
                inserted += _scan_transcript(connection, transcript_path, session_id, project, memory, source_host=source_host, cwd=str(cwd), home=kb_dir, include_user_from_transcript=include_user_from_transcript, hygiene_stats=hygiene_stats, batch_cache=batch_cache, db_cache=db_cache, dedup_counter=dedup_counter)
            else:
                _append_health_event(kb_dir, {"status": "skipped", "skip_reason": "no_transcript", "session_id": session_id, "source_host": health_host})
            if capture_prompt and include_user_from_transcript:
                inserted += _capture_payload_prompt(connection, memory=memory, payload=payload, prompt=prompt, project=project, session_id=session_id, source_host=source_host, now=now, batch_cache=batch_cache, db_cache=db_cache, dedup_counter=dedup_counter)
            if hygiene_out is not None and dedup_counter[0] > 0:
                hygiene_out["dedup_30m_skipped"] = dedup_counter[0]
            if hygiene_out is not None and hygiene_stats["skipped_by_reason"]:
                _append_health_event(kb_dir, {"status": "ingest_hygiene", "session_id": session_id, "source_host": health_host, **hygiene_stats})
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return inserted
    except Exception as error:
        _append_health_event(fallback_home, {"status": "capture_failed", "error": type(error).__name__})
        return 0


def replay(home: Path, now: datetime | None = None) -> dict[str, int | float | str | None]:
    """Read-only best-effort replay using the nearest project assistant within thirty minutes."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff, database = now - timedelta(days=7), home / "memory.db"
    recalls = [
        row for row in _read_jsonl(home / RECALL_LOG_FILENAME)
        if (ts := _parse_timestamp(row.get("ts"))) is not None and cutoff <= ts <= now
        and classify_recall_source(row) == "mem" and mem_recall_opportunity_key(row) is not None
        and isinstance(row.get("injected"), list) and row["injected"]
    ]
    adopted = ignored = unmatched = 0
    memory = _memory_module()
    target = memory.storage.resolve(home)
    postgres = target.backend == "postgres"
    connection = (memory.storage.connect_pg(target, readonly=True) if postgres else sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2))
    try:
        if not postgres:
            connection.row_factory = sqlite3.Row
        for recall in recalls:
            recall_time, project = _parse_timestamp(recall.get("ts")), Path(str(recall.get("cwd") or "")).name
            query = ("SELECT content, ts FROM memory.mem_entries WHERE role='assistant' AND project=%s AND ts::timestamptz >= %s::timestamptz AND ts::timestamptz <= %s::timestamptz ORDER BY ts LIMIT 1" if postgres else
                     "SELECT content, ts FROM mem_entries WHERE role='assistant' AND project=? AND datetime(ts)>=datetime(?) AND datetime(ts)<=datetime(?) ORDER BY ts LIMIT 1")
            assistant = connection.execute(query, (project, recall_time.isoformat() if recall_time else "", (recall_time + ADOPTION_WINDOW).isoformat() if recall_time else "")).fetchone()
            if assistant is None:
                unmatched += len(recall["injected"])
                continue
            events = _classify_recall(connection, home=home, recall=recall, assistant_text=str(assistant["content"]), session_id="replay", write=False)
            adopted += sum(event["verdict"] == "adopted" for event in events)
            ignored += sum(event["verdict"] == "ignored" for event in events)
    finally:
        connection.close()
    total = adopted + ignored
    return {"window_days": 7, "adopted": adopted, "ignored": ignored, "unmatched": unmatched, "rate": adopted / total if total else None}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", action="store_true", help="read-only replay for the last seven days")
    parser.add_argument("--home", type=Path, help="KB home override for replay")
    args = parser.parse_args()
    if not args.replay:
        parser.error("--replay is required")
    try:
        print(json.dumps(replay(args.home or _memory_module().kb_home()), ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, sqlite3.Error, ValueError) as error:
        print(f"ERROR mem replay: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
