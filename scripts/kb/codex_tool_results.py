"""Decode bounded, native Codex results after the caller's negative filter.

Pure decoding only: no transcript reads, issue writes or execution decisions.
The caller validates file ownership, path, size and read stability beforehand.
"""
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import unquote

from codex_cli_contract import AUDITED_ROLLOUT_VERSIONS


def _exit_code(output):
    if not isinstance(output, str):
        return None
    match = re.match(r"\AChunk ID: [0-9a-f]+\nWall time: [0-9]+(?:\.[0-9]+)? seconds\n"
                     r"Process exited with code (-?[0-9]{1,10})\n"
                     r"(?:Original token count: [0-9]+\n)?Output:\n", output[:1024])
    return int(match.group(1)) if match else None


def _local_directory(value):
    """Validate a native location, without resolving or granting path access."""
    if not isinstance(value, str) or not value:
        return False
    try:
        path = unquote(value[7:], errors="strict") if value.startswith("file:///") else value
        local = Path(path)
        return ("\0" not in path and local.is_absolute()
                and (value == path or local.as_uri() == value))
    except ValueError:
        return False


def decode(header, raw, payload, *, limit):
    result = {"failures": [], "coverage": "unconfirmed"}
    session, turn = payload["session_id"], payload["turn_id"]
    meta = json.loads(header)
    if (meta.get("type") != "session_meta" or meta["payload"].get("id") != session
            or not isinstance(meta["payload"].get("cli_version"), str)
            or meta["payload"].get("cli_version") not in AUDITED_ROLLOUT_VERSIONS):
        return result
    calls, outputs, completed, duplicates = {}, {}, {}, set()
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return result
    workspace_matches = None
    result["coverage"] = "bounded_tail"
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b"\n"):
            result["coverage"] = "partial"
            continue
        try:
            row = json.loads(line)
            item = row.get("payload")
            if not isinstance(item, dict):
                raise ValueError("invalid_native_row")
        except (ValueError, TypeError, AttributeError):
            result["coverage"] = "partial"
            continue
        if row.get("type") == "turn_context" and item.get("turn_id") == turn:
            workspace_matches = workspace_matches is not False and item.get("cwd") == cwd
        metadata = row.get("metadata", {})
        if not isinstance(metadata, dict):
            result["coverage"] = "partial"
            continue
        if (row.get("type") == "event_msg" and item.get("type") == "item_completed"
                and item.get("thread_id") == session and item.get("turn_id") == turn):
            command = item.get("item")
            if not isinstance(command, dict) or command.get("type") != "CommandExecution":
                continue
            # This is a host event, not the Agent-selected text returned by exec.
            # Only the native unified-exec startup shape was audited here.
            call, code = command.get("id"), command.get("exit_code")
            start, end = item.get("started_at_ms"), item.get("completed_at_ms")
            if (metadata.get("client_authored") is True
                    or not isinstance(call, str) or not call or len(call) > 256):
                result["coverage"] = "partial"
                continue
            if (type(row.get("ordinal")) is not int or row["ordinal"] < 0
                    or type(start) is not int or type(end) is not int or not 0 <= start <= end
                    or not _local_directory(command.get("cwd"))
                    or command.get("source") != "unified_exec_startup"
                    or type(code) is not int or not -(2**31) <= code < 2**31
                    or command.get("status") != ("failed" if code else "completed")):
                # An unsupported projection is not a contradictory result.
                # A separately validated direct envelope may still supply it.
                result["coverage"] = "partial"
                continue
            if call in completed:
                duplicates.add(call)
            completed[call] = (code, line)
            continue
        if row.get("type") != "response_item" or metadata.get("client_authored") is not False:
            continue
        context = item.get("internal_chat_message_metadata_passthrough", {})
        if not isinstance(context, dict):
            result["coverage"] = "partial"
            continue
        if context.get("turn_id") != turn:
            continue
        if item.get("type") in {"custom_tool_call", "custom_tool_call_output"}:
            # Independent command completions can be used, but a wrapper may
            # contain other unobserved operations. Never infer its full outcome.
            result["coverage"] = "partial"
            continue
        call = item.get("call_id")
        if not isinstance(call, str) or not call or len(call) > 256:
            continue
        kind = item.get("type")
        if kind == "function_call":
            if call in calls:
                duplicates.add(call)
            calls[call] = item.get("name")
        elif kind == "function_call_output":
            if call in outputs:
                duplicates.add(call)
            outputs[call] = (item.get("output"), line)
    # Long turns can move their context record outside the bounded tail.
    # The original workspace remains a same-workspace anchor; a switched
    # workspace requires its current turn_context in the window.
    if workspace_matches is None:
        workspace_matches = meta["payload"].get("cwd") == payload.get("cwd")
    # Thread/turn context owns attribution. Command cwd is only its execution
    # location, which may be a subdirectory or another explicit workdir.
    if not workspace_matches:
        result["coverage"] = "unconfirmed"
        return result
    for call, (output, line) in outputs.items():
        if call in duplicates or call not in calls:
            result["coverage"] = "partial"
            continue
        if calls[call] not in {"exec_command", "write_stdin"}:
            continue
        code = _exit_code(output)
        if code is None:
            result["coverage"] = "partial"
            continue
        if call in completed and completed[call][0] != code:
            duplicates.add(call)
        else:
            completed.setdefault(call, (code, line))
    for call, (code, line) in completed.items():
        if call in duplicates:
            result["coverage"] = "partial"
            continue
        if code:
            # The same completion can appear in both native projections at
            # different callbacks. Bind evidence to the validated fact, not to
            # whichever serialization happens to remain in the bounded tail.
            fact = json.dumps([session, turn, cwd, call, code], ensure_ascii=False,
                              separators=(",", ":")).encode()
            result["failures"].append({"call_id": call, "turn_id": turn, "exit_code": code,
                "sha256": hashlib.sha256(fact).hexdigest(),
                "record_id": hashlib.sha256(call.encode()).hexdigest()})
    if len(result["failures"]) > limit:
        result["coverage"] = "partial"
        result["failures"] = result["failures"][-limit:]
    return result
