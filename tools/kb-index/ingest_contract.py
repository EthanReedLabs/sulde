"""Bounded inline MCP input; stdlib-only so discovery needs no KB/model runtime."""
from __future__ import annotations

import json
from pathlib import PurePosixPath
import re

MAX_FRAME_BYTES = 8 * 1024 * 1024


def input_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "documents": {"type": "array", "minItems": 1, "maxItems": 100, "items": {
                "type": "object", "properties": {
                    "source_path": {"type": "string", "minLength": 1, "maxLength": 4096,
                                    "description": "知识的相对逻辑路径，如 knowledge/tech-docs/example.md；不是要读取的文件"},
                    "content": {"type": "string", "minLength": 1, "maxLength": 1_000_000,
                                "description": "完整 Markdown，含 frontmatter 与 v2 四类样本；UTF-8 不超过 1,000,000 字节"},
                    "source_ref": {"type": "string", "minLength": 1, "maxLength": 2000,
                                   "description": "可核查的证据、来源和审阅版本"},
                    "expected_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$",
                                        "description": "修改已有知识必须提供 kb_get 返回的旧摘要；新增省略"},
                }, "required": ["source_path", "content", "source_ref"], "additionalProperties": False,
            }},
            "op_key": {"type": "string", "minLength": 1, "maxLength": 128,
                       "description": "稳定发布身份；同key同包回读历史结果，异包冲突"},
            "dry_run": {"type": "boolean", "default": False,
                        "description": "仅验证和预览，不写数据库、不计算嵌入；预览不预留后续写入版本"},
        },
        "required": ["documents"], "additionalProperties": False,
    }


def normalize_arguments(arguments: object) -> tuple[dict, bool]:
    if not isinstance(arguments, dict) or set(arguments) - {"documents", "dry_run", "op_key"}:
        raise ValueError("kb_ingest accepts only documents and dry_run")
    key = arguments.get("op_key")
    if key is not None and (not isinstance(key, str) or not 1 <= len(key) <= 128 or any(ord(c) < 32 for c in key)):
        raise ValueError("op_key must be a bounded stable identity")
    dry_run = arguments.get("dry_run", False)
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be a boolean")
    documents = arguments.get("documents")
    if not isinstance(documents, list) or not 1 <= len(documents) <= 100:
        raise ValueError("documents must contain 1..100 entries")
    for entry in documents:
        if not isinstance(entry, dict) or set(entry) - {"source_path", "content", "source_ref", "expected_sha256"}:
            raise ValueError("invalid document fields")
        for name, limit in (("source_path", 4096), ("content", 1_000_000), ("source_ref", 2000)):
            value = entry.get(name)
            if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
                raise ValueError("invalid or oversized " + name)
            size = len(value.encode("utf-8"))  # Also reject lone surrogates in direct calls.
            if name == "content" and size > limit:
                raise ValueError("content exceeds 1,000,000 UTF-8 bytes")
        path = PurePosixPath(entry["source_path"])
        if (path.is_absolute() or ".." in path.parts or "\\" in entry["source_path"]
                or path.as_posix() != entry["source_path"] or not path.parts
                or path.parts[0] != "knowledge" or path.suffix != ".md"):
            raise ValueError("source_path must be a relative knowledge/*.md identity")
        if "expected_sha256" in entry and (not isinstance(entry["expected_sha256"], str)
                or re.fullmatch(r"[0-9a-f]{64}", entry["expected_sha256"]) is None):
            raise ValueError("expected_sha256 must be a lowercase SHA-256 digest")
    if len(json.dumps(arguments, ensure_ascii=False).encode("utf-8")) > MAX_FRAME_BYTES:
        raise ValueError("kb_ingest request exceeds 8 MiB; split into smaller batches")
    return {"schema": "sulde-knowledge-import-v1", "documents": documents}, dry_run
