#!/usr/bin/env python3
"""sulde-cc SessionStart entrypoint.

Injects CLAUDE.md head + optional baseline / health output as
`additionalContext` so the session starts with current project state.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE / "lib"))
sys.path.insert(0, str(_HERE.parent / "scripts" / "kb"))

from guardian_advisory import GUIDANCE_COMPACT, select_guidance, read_payload, emit_context, observe
from context_packer import P0, P2, pack_with_base, unwrap_hook_json_lines, valid_payload_cwd
from sulde_common import configure_utf8_stdio, load_config

configure_utf8_stdio()


def _emit_session_brief(payload: dict[str, object]) -> None:
    """Emit an independent block so brief failures cannot affect other hooks."""
    try:
        import session_brief

        cwd = payload.get("cwd")
        brief = session_brief.build(cwd if isinstance(cwd, str) else os.getcwd())
        if brief:
            output = {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": brief,
                }
            }
            print(json.dumps(output, ensure_ascii=False))
    except Exception:
        pass


def optional_context(payload):
    import kb_stale_session
    import kb_freshness
    import mem_recall
    import claude_md_inject
    mem_recall.prewarm()
    kb_stale_session.run(payload)
    kb_freshness.run(payload)
    _emit_session_brief(payload)
    try:
        import yaml
    except ImportError:
        return 0
    config = load_config(valid_payload_cwd(payload))
    if config is None or not config.enabled:
        return 0
    claude_md_inject.run(config, payload)
    return 0


def _needs_windows_baseline_subprocess(cwd: str | None) -> bool:
    if os.name != "nt":
        return False
    try:
        config = load_config(cwd)
    except Exception:
        return False
    if config is None or not config.enabled or not isinstance(config.raw, dict):
        return False
    baseline = config.raw.get("session_baseline")
    return isinstance(baseline, dict) and bool(baseline)


def _run_optional_context_inprocess(payload, valid_cwd):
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
        rc = optional_context(payload)
        returncode = 0 if rc in (None, 0) else 1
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
    if sys.argv[1:] == ["--optional-context"]:
        return optional_context(read_payload())
    context = GUIDANCE_COMPACT
    notice = None
    try:
        payload = read_payload()
        context = select_guidance("SessionStart", payload)
        observe(payload, "SessionStart")
        try:
            from task_issue_delivery import prepare
            notice = prepare("SessionStart", payload)
            context = "\n".join(part for part in (notice["context"], context) if part)
        except Exception as error:
            print(f"sulde: task_issue_observation_unavailable ({type(error).__name__}); action_not_retried", file=sys.stderr)
        child_cwd = valid_payload_cwd(payload)
        if os.environ.get("SULDE_HOOK_SUBPROCESS_FALLBACK") == "1" or _needs_windows_baseline_subprocess(child_cwd):
            result = subprocess.run([sys.executable, "-B", __file__, "--optional-context"],
                input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
                errors="replace", cwd=child_cwd, timeout=2)
        else:
            result = _run_optional_context_inprocess(payload, child_cwd)
        if result.stderr:
            sys.stderr.write(result.stderr)
        if result.returncode == 0:
            extra = unwrap_hook_json_lines(result.stdout)
            if extra:
                context = pack_with_base(context, extra, 8192, base_priority=P0, extra_priority=P2)
        else:
            print("sulde: optional_session_context_unavailable", file=sys.stderr)
    except Exception:
        print("sulde: optional_session_context_unavailable", file=sys.stderr)
    try:
        sent = emit_context("SessionStart", context)
    except (OSError, ValueError):
        if notice:
            from task_issue_delivery import finish
            finish(notice, send_failed="context_write_unconfirmed")
        return 0
    if sent and notice:
        from task_issue_delivery import finish
        finish(notice)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
