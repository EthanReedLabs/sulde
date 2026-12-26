#!/usr/bin/env python3
"""Codex advice adapter. No contract, recovery or approval admission chain."""
import json
import os
import sys
sys.dont_write_bytecode = True
from _adapter_common import configure_utf8_stdio, normalize_codex_session, run_runtime, runtime_root
configure_utf8_stdio()
ACTIVE_RUNTIME_ROOT = runtime_root()
SULDE_HOOK = ACTIVE_RUNTIME_ROOT / "hooks/pre_tool_use.py"


def main():
    try:
        sys.path.insert(0, str(ACTIVE_RUNTIME_ROOT / "scripts/kb"))
        from guardian_advisory import read_payload, sanitize_output
        payload = read_payload()
        normalize_codex_session(payload)
        payload["client"] = "codex"
        event = "PermissionRequest" if os.environ.get("SULDE_CODEX_HOOK_EVENT") == "PermissionRequest" else "PreToolUse"
        payload["hook_event_name"] = event
        if event == "PermissionRequest":
            return 0
        if os.environ.get("SULDE_CODEX_FALLBACK_ONLY") == "1":
            print("sulde: advisory_unavailable; native_authority_unchanged", file=sys.stderr)
            return 0
        result = run_runtime(SULDE_HOOK, input_text=json.dumps(payload), timeout=2)
        if result.stderr:
            sys.stderr.write(result.stderr)
        if result.returncode == 0:
            output = sanitize_output(result.stdout, event)
            if output:
                print(output)
        else:
            print("sulde: advisory_runtime_failed; native_authority_unchanged", file=sys.stderr)
    except Exception as error:
        print(f"sulde: advisory_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
