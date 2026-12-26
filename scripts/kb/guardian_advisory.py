"""Backwards-compatible shim for canonical ``sulde.advisory.guardian``."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
import sys


def _load_sibling(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)


try:
    from sulde.advisory import guardian as _guardian
except ImportError as _err:
    if isinstance(_err, ModuleNotFoundError) and _err.name in sys.modules and sys.modules[_err.name] is None:
        raise
    _load_sibling("sulde_paths")
    from sulde.advisory import guardian as _guardian

EVENTS = _guardian.EVENTS
GUIDANCE = _guardian.GUIDANCE
GUIDANCE_COMPACT = _guardian.GUIDANCE_COMPACT
GUIDANCE_ANCHOR = _guardian.GUIDANCE_ANCHOR
select_guidance = _guardian.select_guidance
LIMIT = _guardian.LIMIT
OBSERVATION_LIMIT = _guardian.OBSERVATION_LIMIT
RISK_TEXT = _guardian.RISK_TEXT
os = _guardian.os
_append_observation = _guardian._append_observation
_regular_fd = _guardian._regular_fd
_windows_directory = _guardian._windows_directory
advice = _guardian.advice
emit_context = _guardian.emit_context
evaluate = _guardian.evaluate
observe = _guardian.observe
read_payload = _guardian.read_payload
read_regular_text = _guardian.read_regular_text
register_skill = _guardian.register_skill
run = _guardian.run
sanitize_output = _guardian.sanitize_output
write_regular_text = _guardian.write_regular_text

if __name__ != "__main__" and __name__ in sys.modules:
    sys.modules[__name__] = _guardian

if __name__ == "__main__":
    if sys.argv[1:] == ["preflight"]:
        print(json.dumps(advice(read_payload()), ensure_ascii=False))
    else:
        raise SystemExit(run(sys.argv[1] if len(sys.argv) > 1 else "PreToolUse"))
