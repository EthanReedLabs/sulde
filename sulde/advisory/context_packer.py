"""Non-silent priority-tiered context packer for Sulde hooks and advisory output.

Priority tiers (lower numeric value = higher priority):
  P0 (0): CANON / anti-injection invariants (never silently dropped)
  P1 (1): Active task issues / real-time advisory notices
  P2 (2): Project / session workspace context
  P3 (3): Historical KB / memory recall & optional extras

Any truncation appends a visible ``[sulde-truncated: dropped=<n> chars=<m>]``
marker so neither the user nor the model ever receives a silent mid-stream cut.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Sequence

P0 = 0
P1 = 1
P2 = 2
P3 = 3


@dataclass(frozen=True)
class ContextSegment:
    """One prioritized text block to pack within a character budget."""

    text: str
    priority: int = P2
    label: str = ""


def _marker(dropped_segments: int, dropped_chars: int) -> str:
    return f"[sulde-truncated: dropped={dropped_segments} chars={dropped_chars}]"


def pack_segments(
    segments: Sequence[ContextSegment],
    max_chars: int,
    *,
    separator: str = "\n",
) -> str:
    """Pack prioritized segments into at most ``max_chars`` with explicit markers."""
    if max_chars <= 0:
        return ""
    valid = [
        (index, seg)
        for index, seg in enumerate(segments)
        if isinstance(seg.text, str) and seg.text
    ]
    if not valid:
        return ""

    ordered = sorted(valid, key=lambda pair: (pair[1].priority, pair[0]))
    total_raw = separator.join(seg.text for _, seg in ordered)
    if len(total_raw) <= max_chars:
        return total_raw

    kept: list[str] = []
    used = 0
    dropped_segments = 0
    dropped_chars = 0
    worst_marker_len = len(_marker(len(ordered), len(total_raw))) + len(separator)

    for idx, (_, seg) in enumerate(ordered):
        text = seg.text
        sep_len = len(separator) if kept else 0
        remaining_items = len(ordered) - idx - 1
        available = max_chars - used - sep_len

        if len(text) <= available and (
            remaining_items == 0 or len(text) <= available - worst_marker_len
        ):
            kept.append(text)
            used += sep_len + len(text)
            continue

        rest_text = separator.join(item.text for _, item in ordered[idx:])
        if len(rest_text) <= available:
            kept.append(text)
            used += sep_len + len(text)
            continue

        budget_for_slice = max_chars - used - sep_len - worst_marker_len
        if seg.priority == P0 and budget_for_slice > 0:
            snippet = text[:budget_for_slice].rstrip()
            if snippet:
                kept.append(snippet)
                used += sep_len + len(snippet)
                dropped_chars += len(text) - len(snippet)
                dropped_segments += 1
                continue
        if budget_for_slice >= 64:
            snippet = text[:budget_for_slice].rstrip()
            if snippet:
                kept.append(snippet)
                used += sep_len + len(snippet)
                dropped_chars += len(text) - len(snippet)
                dropped_segments += 1
                continue
        dropped_segments += 1
        dropped_chars += len(text)

    if dropped_segments == 0 and dropped_chars == 0:
        return separator.join(kept)

    marker = _marker(dropped_segments, dropped_chars)
    body = separator.join(kept)
    if not body:
        return marker[:max_chars]
    sep_len = len(separator)
    if len(body) + sep_len + len(marker) > max_chars:
        trim_to = max(0, max_chars - sep_len - len(marker))
        extra_dropped = len(body) - trim_to
        body = body[:trim_to].rstrip()
        marker = _marker(dropped_segments, dropped_chars + extra_dropped)
        if len(body) + sep_len + len(marker) > max_chars:
            body = body[: max(0, max_chars - sep_len - len(marker))].rstrip()
    return f"{body}{separator}{marker}" if body else marker[:max_chars]


def pack_text(text: str, max_chars: int, *, priority: int = P2) -> str:
    """Bounded single-string helper with explicit truncation marker."""
    if not text or max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    return pack_segments([ContextSegment(text=text, priority=priority)], max_chars)


def pack_with_base(
    base: str,
    extra: str,
    max_chars: int,
    *,
    base_priority: int = P0,
    extra_priority: int = P2,
    separator: str = "\n",
) -> str:
    """Combine a higher-priority base block with optional extra output."""
    segments: list[ContextSegment] = []
    if base:
        segments.append(ContextSegment(text=base, priority=base_priority))
    if extra:
        segments.append(ContextSegment(text=extra, priority=extra_priority))
    return pack_segments(segments, max_chars, separator=separator)


def unwrap_hook_json_lines(raw_stdout: str) -> str:
    """Extract readable context from optional-context stdout without double-JSON nesting."""
    if not raw_stdout:
        return ""
    parts: list[str] = []
    for line in raw_stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
            except ValueError:
                parts.append(line)
                continue
            if isinstance(obj, dict):
                hook_out = obj.get("hookSpecificOutput")
                if isinstance(hook_out, dict) and isinstance(hook_out.get("additionalContext"), str):
                    text = hook_out["additionalContext"].strip()
                    if text:
                        parts.append(text)
                    continue
        parts.append(line)
    return "\n".join(parts)


def valid_payload_cwd(payload: object) -> str | None:
    """Return a validated existing directory path from a hook payload, or None."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("cwd") or payload.get("working_directory")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        candidate = Path(raw.strip()).expanduser()
        if candidate.is_dir():
            return str(candidate.resolve())
    except OSError:
        return None
    return None
