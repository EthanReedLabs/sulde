#!/usr/bin/env python3
"""Sulde advice and observation only; native host owns execution permissions."""
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/kb"))


def _run_feedback_inprocess(payload, valid_cwd):
    old_stdout, old_stderr, old_path = sys.stdout, sys.stderr, list(sys.path)
    try:
        old_cwd = os.getcwd()
    except OSError:
        old_cwd = None
    out_buf, err_buf = io.StringIO(), io.StringIO()
    returncode = 0
    try:
        sys.stdout, sys.stderr = out_buf, err_buf
        if valid_cwd:
            os.chdir(valid_cwd)
        lib_dir = str(Path(__file__).resolve().parent / "lib")
        if lib_dir not in sys.path:
            sys.path.insert(0, lib_dir)
        from kb_feedback import run as feedback
        feedback(payload)
    except SystemExit as exc:
        returncode = 0 if exc.code in (None, 0) else 1
    except Exception:
        returncode = 1
    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr
        sys.path[:] = old_path
        if old_cwd is not None:
            try:
                os.chdir(old_cwd)
            except OSError:
                pass
    return SimpleNamespace(returncode=returncode, stdout=out_buf.getvalue(), stderr=err_buf.getvalue())


def main():
    try:
        from guardian_advisory import read_payload, run
        payload = read_payload()
        if sys.argv[1:] == ["--feedback-only"]:
            sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
            from kb_feedback import run as feedback
            feedback(payload)
            return 0
        event = str(payload.get("hook_event_name") or payload.get("hookEventName")
                    or os.environ.get("SULDE_CODEX_HOOK_EVENT") or "PostToolUse")
        run(event, payload)
        # Preserve existing read-after-inject statistics independently of supervision.
        if str(payload.get("tool_name") or payload.get("toolName") or "").lower() == "read":
            try:
                cwd_val = payload.get("cwd") or payload.get("working_directory")
                cwd_clean = cwd_val.strip() if isinstance(cwd_val, str) else ""
                valid_cwd = str(Path(cwd_clean).expanduser().resolve()) if cwd_clean and Path(cwd_clean).expanduser().is_dir() else None
                if os.environ.get("SULDE_HOOK_SUBPROCESS_FALLBACK") == "1":
                    result = subprocess.run([sys.executable, "-B", __file__, "--feedback-only"],
                        input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=valid_cwd, timeout=1)
                else:
                    result = _run_feedback_inprocess(payload, valid_cwd)
                if result.returncode:
                    print("sulde: kb_feedback_unavailable; action_not_retried", file=sys.stderr)
            except Exception:
                print("sulde: kb_feedback_unavailable; action_not_retried", file=sys.stderr)
        return 0
    except Exception as error:
        print(f"sulde: advisory_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
