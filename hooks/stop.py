#!/usr/bin/env python3
"""Sulde advice and observation only; native host owns execution permissions."""
import importlib.util
import os
from pathlib import Path
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/kb"))


def _run_stop_mem_capture(payload: dict) -> None:
    mod_name = "_sulde_stop_mem_capture"
    capture_path = Path(__file__).resolve().parent / "lib" / "mem_capture.py"
    try:
        module = sys.modules.get(mod_name)
        if module is None:
            spec = importlib.util.spec_from_file_location(mod_name, capture_path)
            if spec is None or spec.loader is None:
                return
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(mod_name, None)
                raise
        module.run(payload)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as error:
        print(
            f"sulde: stop_mem_capture_unavailable ({type(error).__name__}); native_authority_unchanged",
            file=sys.stderr,
        )


def main():
    try:
        from guardian_advisory import read_payload, run
        payload = read_payload()
        event = str(payload.get("hook_event_name") or payload.get("hookEventName")
                    or os.environ.get("SULDE_CODEX_HOOK_EVENT") or "Stop")
        run(event, payload)
        _run_stop_mem_capture(payload)
        return 0
    except Exception as error:
        print(f"sulde: advisory_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
