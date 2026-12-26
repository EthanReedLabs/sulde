#!/usr/bin/env python3
"""Sulde advice and observation only; native host owns execution permissions."""
import os
from pathlib import Path
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/kb"))


def main():
    try:
        from guardian_advisory import read_payload, run
        payload = read_payload()
        event = str(payload.get("hook_event_name") or payload.get("hookEventName")
                    or os.environ.get("SULDE_CODEX_HOOK_EVENT") or "PreToolUse")
        return run(event, payload)
    except Exception as error:
        print(f"sulde: advisory_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
