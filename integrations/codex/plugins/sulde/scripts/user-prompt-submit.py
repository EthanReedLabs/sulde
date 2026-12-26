#!/usr/bin/env python3
"""Adapt the existing Sulde UserPromptSubmit output to the Codex hook schema."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import re
import subprocess
from types import SimpleNamespace
from typing import Any

import importlib.util
from _adapter_common import (
    configure_utf8_stdio,
    confirmation_guidance,
    normalize_codex_session,
    run_runtime,
    runtime_root,
)

def _load_context_packer():
    path = runtime_root() / "sulde" / "advisory" / "context_packer.py"
    spec = importlib.util.spec_from_file_location("sulde_codex_context_packer", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod

_packer = _load_context_packer()
P0, P2, pack_with_base = _packer.P0, _packer.P2, _packer.pack_with_base


configure_utf8_stdio()

SULDE_HOOK = runtime_root() / "hooks" / "user_prompt_submit.py"


def _payload() -> dict[str, Any]:
    try:
        value = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    normalize_codex_session(value)
    if "transcript_path" not in value and value.get("transcriptPath"):
        value["transcript_path"] = value["transcriptPath"]
    # The Codex adapter is the authoritative host boundary.  Do not rely on a
    # client field being present (or correctly labelled) in the hook payload.
    value["client"] = "codex"
    value["sulde_observation_source"] = os.environ.get(
        "SULDE_HOOK_OBSERVATION_SOURCE",
        "live_host_hook",
    )
    return value


def _guidance_prefixes(selected_context: str) -> tuple[str, ...]:
    candidates: list[str] = []
    if selected_context:
        candidates.append(selected_context)
    try:
        from guardian_advisory import GUIDANCE, GUIDANCE_ANCHOR, GUIDANCE_COMPACT
        candidates.extend((GUIDANCE, GUIDANCE_COMPACT, GUIDANCE_ANCHOR))
    except ImportError:
        try:
            from sulde.advisory.guardian import GUIDANCE, GUIDANCE_ANCHOR, GUIDANCE_COMPACT
            candidates.extend((GUIDANCE, GUIDANCE_COMPACT, GUIDANCE_ANCHOR))
        except ImportError:
            pass
    normalized: set[str] = set()
    for item in candidates:
        if isinstance(item, str) and item.strip():
            text = item.replace("\r\n", "\n")
            normalized.add(text)
            normalized.add(text.strip())
    return tuple(sorted(normalized, key=len, reverse=True))


def _strip_guidance_prefixes(raw_out: str, selected_context: str) -> str:
    text = raw_out.replace("\r\n", "\n")
    prefixes = _guidance_prefixes(selected_context)
    changed = True
    while changed:
        changed = False
        trimmed = text.lstrip("\n")
        for prefix in prefixes:
            if trimmed.startswith(prefix):
                rest = trimmed[len(prefix):]
                if not rest or rest.startswith("\n"):
                    text = rest.lstrip("\n")
                    changed = True
                    break
    lines = [
        ln for ln in text.splitlines()
        if not ln.startswith(("[Sulde advisory-v1]", "[Sulde 主动确认协议 / advisory-v1]"))
    ]
    return "\n".join(lines).strip()


def _decode_partial_output(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw if isinstance(raw, str) else ""


def main() -> int:
    payload = _payload()
    context = confirmation_guidance("UserPromptSubmit", payload)
    child_payload = {**payload, "_sulde_guidance_preselected": True}
    try:
        completed = run_runtime(SULDE_HOOK, input_text=json.dumps(child_payload, ensure_ascii=False), timeout=5)
        if completed.stderr:
            sys.stderr.write(completed.stderr)
        if completed.returncode == 0 and completed.stdout.strip():
            extra = _strip_guidance_prefixes(completed.stdout, context)
            if extra:
                context = pack_with_base(context, extra, 8192, base_priority=P0, extra_priority=P2)
        elif completed.returncode:
            print("sulde: prompt_advice_unavailable; native_authority_unchanged", file=sys.stderr)
    except subprocess.TimeoutExpired as error:
        partial = _decode_partial_output(error.stdout)
        if partial.strip():
            extra = _strip_guidance_prefixes(partial, context)
            if extra:
                context = pack_with_base(context, extra, 8192, base_priority=P0, extra_priority=P2)
        print("sulde: prompt_advice_unavailable (TimeoutExpired); native_authority_unchanged", file=sys.stderr)
    except Exception as error:
        print(f"sulde: prompt_advice_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
          "additionalContext": context}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
