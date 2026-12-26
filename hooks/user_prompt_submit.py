#!/usr/bin/env python3
"""sulde-cc UserPromptSubmit entrypoint.

Ordinary reminder failures degrade visibly without blocking. Legacy
control-shaped text is never authority; factual attestations and pause requests
are no longer interpreted as an extra admission protocol.
"""

from __future__ import annotations

import importlib
import io
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

_HERE = Path(__file__).resolve().parent
for _path in (str(_HERE.parent / "scripts" / "kb"), str(_HERE / "lib"), str(_HERE.parent)):
    sys.path.insert(0, _path)

import subprocess
from guardian_advisory import GUIDANCE_ANCHOR, select_guidance, read_payload, observe
from context_packer import P3, pack_text, valid_payload_cwd
from human_control import parse_human_control
from sulde.advisory.agent_security_hint import evaluate_agent_security_hint
import sulde_common
import prompt_noise

sulde_common.configure_utf8_stdio()


def _sanitized_payload(payload):
    if not isinstance(payload, dict) or "prompt" not in payload:
        return payload
    clean = dict(payload)
    clean["prompt"] = prompt_noise.strip_host_envelope(payload.get("prompt"))
    return clean


def optional_context(payload):
    clean_payload = _sanitized_payload(payload)
    prompt = str(clean_payload.get("prompt") or "")
    # Control text is a user instruction, not material for automatic memory
    # capture or recall. This privacy classification grants no authority.
    if parse_human_control(prompt) is not None:
        return
    import mem_capture
    mem_capture.run(clean_payload)
    effective_prompt = prompt_noise.strip_task_slash_prefix(prompt)
    if not (
        prompt_noise.is_trivial_recall_prompt(prompt, min_chars=6)
        or prompt_noise.is_recall_noise(effective_prompt)
    ):
        import kb_recall
        import mem_recall
        kb_recall.run(clean_payload)
        mem_recall.run(clean_payload)
    try:
        import yaml
    except ImportError:
        return
    import skill_trigger
    import perf_gate
    config = sulde_common.silent_exit_if_no_config(valid_payload_cwd(clean_payload))
    skill_trigger.run(config, clean_payload)
    perf_gate.run(config, clean_payload)


def _attach_missing_session_id(payload):
    if not isinstance(payload, dict) or str(payload.get("session_id") or "").strip():
        return
    import session_identity
    resolved_sid, _ = session_identity.resolve_payload_session_identity(
        payload, default_host="claude"
    )
    if resolved_sid:
        payload["session_id"] = resolved_sid


def _run_optional_context_inprocess(child_payload, valid_cwd):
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
        optional_context(child_payload)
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
        payload = read_payload()
        if isinstance(payload, dict):
            if not payload.get("client"):
                payload["client"] = "claude"
            _attach_missing_session_id(payload)
        optional_context(payload)
        return 0
    printed_guidance = False
    preselected = False
    try:
        payload = read_payload()
        if isinstance(payload, dict) and not payload.get("client"):
            payload["client"] = "claude"
        preselected = bool(payload.get("_sulde_guidance_preselected"))
        clean_payload = _sanitized_payload(payload)
        if isinstance(clean_payload, dict) and prompt_noise.is_short_approval_or_continuation(
            clean_payload.get("prompt")
        ):
            observe(payload, "UserPromptSubmit")
            return 0
        guidance = select_guidance("UserPromptSubmit", payload)
        if guidance:
            print(guidance, flush=True)
            printed_guidance = True
        observe(payload, "UserPromptSubmit")
        try:
            from workspace_closeout import pending_hint
            resource_hint = pending_hint(payload)
            if resource_hint:
                print(resource_hint, flush=True)
        except Exception as error:
            print(f"sulde: workspace_observation_unavailable ({type(error).__name__}); task_continues", file=sys.stderr)
        try:
            from sulde.advisory.checkpoint_hint import continuation_hint
            ckpt_hint = continuation_hint(payload)
            if ckpt_hint:
                print(ckpt_hint, flush=True)
        except (ImportError, OSError, ValueError):
            pass
        try:
            from task_issue_delivery import prepare, finish
            notice = prepare("UserPromptSubmit", payload)
            if notice["context"]:
                try:
                    print(notice["context"], flush=True)
                except (OSError, ValueError):
                    finish(notice, send_failed="context_write_unconfirmed")
                    raise
                finish(notice)
        except Exception as error:
            print(f"sulde: task_issue_delivery_unconfirmed ({type(error).__name__}); action_not_retried", file=sys.stderr)
        try:
            from execution_method import diagnostic_hint
            hint = diagnostic_hint(clean_payload.get("prompt", ""), interactive=True)
            if hint:
                print(hint, flush=True)
        except Exception as error:
            print(f"sulde: diagnostic_hint_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
        try:
            triage_hint, _triage_assessment = importlib.import_module(
                "sulde.advisory.problem_triage"
            ).evaluate_triage_hint(clean_payload)
            if triage_hint:
                print(triage_hint, flush=True)
        except Exception as error:
            print(f"sulde: problem_triage_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
        try:
            prompt_text = str(clean_payload.get("prompt") or "") if isinstance(clean_payload, dict) else ""
            if parse_human_control(prompt_text) is None:
                sec_hint, _sec_meta = evaluate_agent_security_hint(clean_payload)
                if sec_hint:
                    print(sec_hint, flush=True)
        except Exception as error:
            print(f"sulde: agent_security_hint_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
        # Independent of memory/YAML availability. Coding prompts receive
        # source references before the Agent constructs its first patch.
        try:
            from reuse_advice import optional_context as reuse_context
            reuse = reuse_context("UserPromptSubmit", clean_payload)
            if reuse:
                print(reuse, flush=True)
        except Exception as error:
            print(f"sulde: reuse_advice_unavailable ({type(error).__name__})", file=sys.stderr)
        import json
        child_payload = dict(clean_payload) if isinstance(clean_payload, dict) else {}
        _attach_missing_session_id(child_payload)
        child_cwd = valid_payload_cwd(payload)
        if os.environ.get("SULDE_HOOK_SUBPROCESS_FALLBACK") == "1":
            result = subprocess.run([sys.executable, "-B", __file__, "--optional-context"],
                input=json.dumps(child_payload), capture_output=True, text=True, encoding="utf-8",
                errors="replace", cwd=child_cwd, timeout=2)
        else:
            result = _run_optional_context_inprocess(child_payload, child_cwd)
        if result.stderr:
            sys.stderr.write(result.stderr)
        if result.returncode == 0 and result.stdout:
            print(pack_text(result.stdout, 4096, priority=P3))
        elif result.returncode:
            print("sulde: optional_prompt_context_unavailable", file=sys.stderr)
    except Exception:
        if not printed_guidance and not preselected:
            print(GUIDANCE_ANCHOR, flush=True)
        print("sulde: optional_prompt_context_unavailable", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
