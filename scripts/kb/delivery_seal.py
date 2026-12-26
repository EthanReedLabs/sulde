"""Shared tri-host delivery generation seal helpers (Codex > AGY > Claude)."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

DELIVERY_GENERATION_NAME = "generation.json"
DELIVERY_GENERATION_SCHEMA = "sulde-delivery-generation-v1"
SEAL_DIRS: tuple[tuple[str, str], ...] = (
    ("codex", ".codex-plugin"),
    ("agy", ".antigravity-plugin"),
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def seal_dir_for_provider(provider: str) -> str:
    """Return the hidden seal directory name for a sealed plugin provider."""
    if provider == "agy":
        return ".antigravity-plugin"
    return ".codex-plugin"


def delivery_generation_payload(
    source_root: Path,
    *,
    error_cls: type[Exception] = ValueError,
) -> dict[str, Any] | None:
    """Load and validate a Codex or AGY delivery generation seal adjacent to runtime/."""
    root = source_root.expanduser().resolve()
    for expected_provider, seal_dir in SEAL_DIRS:
        path = root.parent / seal_dir / DELIVERY_GENERATION_NAME
        if not path.exists():
            continue
        if path.is_symlink() or not path.is_file():
            raise error_cls(f"delivery generation is unsafe: {path}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise error_cls(f"delivery generation is invalid: {path}") from error
        version = payload.get("plugin_version") if isinstance(payload, dict) else None
        if not isinstance(payload, dict) or not isinstance(version, str) or not version:
            raise error_cls("delivery generation has no plugin version")
        expected = {
            "schema": DELIVERY_GENERATION_SCHEMA,
            "schema_version": 1,
            "provider": expected_provider,
        }
        for key, value in expected.items():
            if payload.get(key) != value:
                raise error_cls(f"delivery generation mismatch: {key}")
        tree_sha256 = payload.get("runtime_tree_sha256")
        generation = payload.get("generation")
        if not isinstance(tree_sha256, str) or not _SHA256_RE.fullmatch(tree_sha256):
            raise error_cls("delivery generation has an invalid runtime digest")
        if generation != f"{version}:{tree_sha256}":
            raise error_cls("delivery generation mismatch: generation")
        return payload
    return None
