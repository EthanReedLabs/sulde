#!/usr/bin/env python3
"""Execute one Sulde cognitive prompt through Claude Code, Codex, or Antigravity (agy)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from runtime_provider import (
    ProviderError,
    cognitive_command,
    cognitive_transport,
    select_provider,
)


WINDOWS_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("auto", "claude", "codex", "agy"))
    return parser.parse_args()


def _append_assistant_chunks(obj: dict, chunks: list[str]) -> None:
    msg = obj.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str) and content:
            chunks.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    chunks.append(block["text"])
    elif isinstance(obj.get("text"), str):
        chunks.append(obj["text"])


def _extract_result_obj_error(obj: dict) -> str | None:
    inner = obj.get("result") if isinstance(obj.get("result"), dict) else None
    for mapping in (obj, inner):
        if not isinstance(mapping, dict):
            continue
        if mapping.get("is_error") is True:
            return str(mapping.get("error") or mapping.get("result") or "stream_result_error")
        status = str(mapping.get("status") or "").strip().lower()
        if status and status not in {"success", "ok", "completed"}:
            return str(mapping.get("error") or mapping.get("result") or f"stream_result_{status}")
        finished = str(mapping.get("finished_reason") or "").strip().lower()
        if finished and (finished.startswith("error") or finished in {"error", "failed", "denied", "cancelled", "canceled"}):
            return str(mapping.get("error") or f"stream_result_{finished}")
        err = mapping.get("error")
        if err and err is not False:
            return str(err)
    return None


def _extract_stream_json_text(stdout_text: str) -> tuple[bool, str, str]:
    """Parse AGY stream-json NDJSON output into final assistant/result text."""
    result_text = ""
    assistant_chunks: list[str] = []
    seen_terminal = False
    for line in stdout_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            return False, "", "malformed_stream_json_line"
        if not isinstance(obj, dict):
            return False, "", "non_object_stream_json_line"
        kind = obj.get("event") or obj.get("type")
        if kind == "error":
            return False, "", str(obj.get("error") or "stream_error_event")
        if kind == "result":
            seen_terminal = True
            err_reason = _extract_result_obj_error(obj)
            if err_reason is not None:
                return False, "", err_reason
            inner = obj.get("result")
            if isinstance(inner, dict):
                for key in ("response", "result", "text"):
                    if isinstance(inner.get(key), str) and inner[key]:
                        result_text = inner[key]
                        break
            elif isinstance(inner, str) and inner:
                result_text = inner
            elif isinstance(obj.get("response"), str) and obj["response"]:
                result_text = obj["response"]
            elif isinstance(obj.get("text"), str) and obj["text"]:
                result_text = obj["text"]
        elif kind == "step_update":
            step = obj.get("step_update")
            if isinstance(step, dict) and step.get("step_type") == "agent_response" and isinstance(step.get("text_delta"), str):
                assistant_chunks.append(step["text_delta"])
        elif kind == "assistant":
            _append_assistant_chunks(obj, assistant_chunks)
    if not seen_terminal:
        return False, "", "missing_terminal_result"
    final_text = result_text if result_text else "".join(assistant_chunks)
    return True, final_text, ""


def _run_stream_json_bridge(
    command: list[str], prompt: str, environment: dict[str, str]
) -> int:
    frame = json.dumps(
        {"event": "user", "message": {"role": "user", "content": prompt}},
        ensure_ascii=False,
    ) + "\n"
    kwargs: dict[str, object] = {}
    if os.name == "nt":
        kwargs["creationflags"] = WINDOWS_CREATE_NO_WINDOW
    completed = subprocess.run(
        command,
        input=frame,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        check=False,
        **kwargs,
    )
    if completed.stderr:
        sys.stderr.write(completed.stderr)
    if completed.returncode != 0:
        return completed.returncode
    ok, text, reason = _extract_stream_json_text(completed.stdout)
    if not ok:
        print(f"SULDE LLM RUNTIME: FAIL: {reason}", file=sys.stderr)
        return 2
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    sys.stdout.flush()
    return 0


def main() -> int:
    args = parse_args()
    try:
        provider, executable = select_provider(args.provider)
        command = cognitive_command(provider, executable)
        environment = os.environ.copy()
        environment["SULDE_ACTIVE_PROVIDER"] = provider
        if cognitive_transport(provider) == "stream-json":
            return _run_stream_json_bridge(command, sys.stdin.read(), environment)
        if os.name == "nt":
            completed = subprocess.run(
                command,
                input=sys.stdin.read(),
                text=True,
                encoding="utf-8",
                errors="replace",
                env=environment,
                creationflags=WINDOWS_CREATE_NO_WINDOW,
            )
            return completed.returncode
        os.execvpe(command[0], command, environment)
    except (ProviderError, OSError) as error:
        print(f"SULDE LLM RUNTIME: FAIL: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
