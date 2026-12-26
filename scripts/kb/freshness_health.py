"""Bridge between sulde-status.py and R7 memory/KB freshness diagnostics."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from sulde.loader import load_module as _load_module

_MEM_FRESHNESS = _load_module(
    Path(__file__).resolve().parents[2] / "tools" / "kb-index" / "memory_freshness.py",
    name="memory_freshness",
)


def inspect_memory_freshness(home: Path) -> dict[str, Any]:
    try:
        return _MEM_FRESHNESS.inspect_memory_freshness(home)
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        return {
            "schema": _MEM_FRESHNESS.SCHEMA,
            "status": "unavailable",
            "reason": f"bridge_error:{type(error).__name__}",
        }


def enrich_status(
    home: Path,
    status: Mapping[str, Any],
    *,
    memory_freshness: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return read-only additive R7 freshness fields for sulde-status JSON."""
    kb_freshness = _MEM_FRESHNESS.inspect_kb_freshness(
        status.get("kb_index_stale"),
        status.get("scheduler_health"),
        runtime_disabled_labels=status.get("runtime_disabled_labels"),
    )
    mem_freshness = (
        memory_freshness
        if memory_freshness is not None
        else inspect_memory_freshness(home)
    )
    return {
        "kb_freshness": kb_freshness,
        "memory_freshness": mem_freshness,
    }
