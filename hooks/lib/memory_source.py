"""Bounded provenance for public message text, never execution verification."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any


PRIVATE_CHANNELS = frozenset({"analysis", "reasoning", "thinking", "private"})
TEXT_BLOCKS = frozenset({"text", "input_text", "output_text"})


def capture_scope(payload: Any, project: str) -> dict[str, str]:
    """Only explicit task/version values; a session or a timestamp is not a task."""
    scope = payload.get("memory_scope") if isinstance(payload, dict) else None
    if scope is None and isinstance(payload, dict):
        # Same explicit adapter fields as task_issue_delivery.target_from_payload.
        task = payload.get("task_id")
        version = payload.get("task_version") or payload.get("task_epoch")
        if isinstance(task, str) and task and isinstance(version, str) and version:
            scope = {"project": project, "task_id": task, "version": version}
    if not isinstance(scope, dict):
        return {}
    if set(scope) - {"project", "task_id", "version"} or scope.get("project", project) != project:
        return {}
    if any(not isinstance(value, str) or not value.strip() or len(value) > 256 for value in scope.values()):
        return {}
    return {**scope, "project": project}


def recall_value(entry: dict[str, Any]) -> dict[str, Any]:
    """Conservative derived ranking hint; never remove raw history or user rules."""
    content = str(entry.get("content") or "").strip()
    process_only = (entry.get("role") == "assistant" and len(content) <= 160
        and not re.search(r"[`{}\n\d]|必须|禁止|不要|失败|错误|原因|约束|凭证|权限|已完成|passed|failed|must|never", content, re.I)
        and re.fullmatch(r"(?:我会先|我先|接下来(?:我会|将)?|正在)(?:检查|查看|阅读|读取|分析|整理|验证|运行测试)[^。！？!?]{0,120}[。.]?", content) is not None)
    return {"kind": "low_increment_process" if process_only else "statement",
            "weight": 0.4 if process_only else 1.0, "heuristic": process_only}


def visible_message(*records: Any) -> bool:
    """Channel filtering supplements block-type filtering in both adapters."""
    return not any(
        isinstance(record, dict)
        and str(record.get("channel") or "").lower() in PRIVATE_CHANNELS
        for record in records
    )


def text_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block["text"] for block in content
        if isinstance(block, dict) and block.get("type") in TEXT_BLOCKS
        and isinstance(block.get("text"), str)
    ).strip()


def message_source(
    text: str,
    role: str,
    maximum: int,
    *,
    path: Path | None = None,
    line: int | None = None,
    offset: int | None = None,
    end_offset: int | None = None,
    event_id: Any = None,
    stored_text: str | None = None,
    scope: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Describe already-redacted full text; private refs stay in memory only.

    A source digest proves the captured text identity, not whether the statement
    is true. Prompt events without durable references explicitly have no ref.
    """
    content = text.strip()
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    reference: dict[str, Any] = {}
    if path is not None:
        reference["path"] = str(path)
        if line is not None:
            reference["line"] = line
        if offset is not None:
            reference["offset"] = offset
        if end_offset is not None:
            reference["end_offset"] = end_offset
    ref = json.dumps(reference, ensure_ascii=False, sort_keys=True) if reference else ""
    if len(ref) > 4096:
        raise ValueError("memory source reference exceeds bound")
    supplied = str(event_id or "").strip()
    if len(supplied) > 256:
        raise ValueError("memory source event id exceeds bound")
    source_key = hashlib.sha256(ref.encode("utf-8")).hexdigest() if ref else digest
    stored = stored_text.strip()[:maximum] if stored_text is not None else content[:maximum]
    result = {
        "type": "summary" if role == "summary" else f"{role}_statement",
        "event_id": supplied or f"message:{source_key}",
        "ref": ref,
        "sha256": digest,
        "stored_sha256": hashlib.sha256(stored.encode("utf-8")).hexdigest(),
        "original_chars": len(content),
        "stored_chars": len(stored_text.strip()[:maximum]) if stored_text is not None else min(len(content), maximum),
        "truncated": len(content) > maximum,
    }
    if scope:
        result["scope"] = scope
    return result
