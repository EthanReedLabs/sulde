"""Stateless provider stream normalization and brief summary parsing for L3 advisory runs."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from sulde.loader import load_runtime_module

_command_template = load_runtime_module(
    "scripts/kb/command_template.py", name="command_template"
)
is_read_only_command = _command_template.is_read_only_command
literal_git_resource_action = _command_template.literal_git_resource_action

EVENT_SCHEMA = "sulde-provider-event-v1"
BRIEF_SUMMARY_SCHEMA = "sulde-advisory-brief-summary-v1"

_IGNORED_TYPES = frozenset({
    "", "thread.started", "turn.started", "turn.completed", "agent_message", "reasoning",
})
_READ_TOOLS = frozenset({
    "read", "glob", "grep", "ls", "webfetch", "websearch", "todoread",
    "listmcpresourcestool", "readmcpresourcetool", "read_file", "list_dir",
    "find_by_name", "grep_search",
})
_LOCAL_WRITE_TOOLS = frozenset({
    "write", "edit", "multiedit", "notebookedit", "file_change",
    "apply_patch", "write_file", "edit_file",
})
_SHELL_TOOLS = frozenset({"bash", "exec", "exec_command", "command_execution", "command", "run_command"})
_DESTRUCTIVE_CMD = re.compile(
    r"(?:^|[;&|]\s*)(?:rm\s+-[a-zA-Z]*[rf]|git\s+(?:reset\s+--hard|push\s+[^\n]*--force|clean\s+-[a-zA-Z]*f)|mkfs\b|dd\s+if=|shutdown\b|reboot\b)",
    re.I,
)
_EXTERNAL_CMD = re.compile(
    r"(?:^|[;&|]\s*)(?:git\s+push\b|curl\b|wget\b|ssh\b|scp\b|rsync\b|gh\s+(?:pr|issue|release)\b|npm\s+publish\b|twine\s+upload\b)",
    re.I,
)
_MCP_READ = re.compile(
    r"^(?:get|list|read|search|query|find|show|describe|status|inspect|fetch|check|view|recall)(?:[_-]|$)",
    re.I,
)
_MCP_DESTRUCTIVE = re.compile(
    r"^(?:delete|remove|drop|destroy|purge|truncate|revoke)(?:[_-]|$)", re.I
)
_SECRET_KEY = re.compile(
    r"(?:token|secret|password|passwd|api[_-]?key|authorization|cookie|credential)", re.I
)


def _arguments_digest(tool_input: dict[str, Any]) -> str:
    scrubbed = {
        str(k): "[redacted]" if _SECRET_KEY.search(str(k)) else v
        for k, v in tool_input.items()
    }
    raw = json.dumps(scrubbed, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def _classify_tool(
    tool_name: str, tool_input: dict[str, Any], server_name: str = ""
) -> tuple[str, str, str, str, str, str]:
    lowered = tool_name.strip().lower()
    if server_name or lowered.startswith("mcp__"):
        parts = tool_name.split("__", 2)
        server = server_name or (parts[1] if len(parts) >= 3 else "unknown")
        action = parts[2] if len(parts) >= 3 and not server_name else tool_name
        target = str(
            next(
                (tool_input.get(k) for k in ("target", "path", "id", "uri", "url") if tool_input.get(k)),
                "",
            )
        )
        effect = (
            "destructive"
            if _MCP_DESTRUCTIVE.match(action)
            else ("read" if _MCP_READ.match(action) else "external_write")
        )
        return "mcp", server, action, f"mcp:{server}:{action}", target, effect
    if lowered == "skill":
        target = str(
            tool_input.get("skill") or tool_input.get("name") or tool_input.get("path") or "unknown"
        )
        return "skill", "", "skill", f"skill:{target}", target, "read"
    if lowered in _SHELL_TOOLS:
        cmd = str(tool_input.get("command") or tool_input.get("cmd") or tool_input.get("CommandLine") or "").strip()
        if _DESTRUCTIVE_CMD.search(cmd):
            effect = "destructive"
        elif cmd and (
            is_read_only_command(cmd)
            or (literal_git_resource_action(cmd) or {}).get("effect") == "read"
        ):
            effect = "read"
        elif _EXTERNAL_CMD.search(cmd):
            effect = "external_write"
        else:
            effect = "unknown"
        return "tool", "", tool_name, f"tool:{lowered}", cmd[:300], effect
    target = str(
        next(
            (tool_input.get(k) for k in ("file_path", "path", "Path", "target", "url", "pattern") if tool_input.get(k)),
            "",
        )
    )
    effect = (
        "read"
        if lowered in _READ_TOOLS
        else ("local_write" if lowered in _LOCAL_WRITE_TOOLS else "unknown")
    )
    return "tool", "", tool_name, f"tool:{lowered or 'unknown'}", target, effect


def normalize_hook_event(
    payload: dict[str, Any], *, phase: str = "started", provider: str | None = None
) -> dict[str, Any]:
    """Normalize a provider/hook tool event dict into a pure advisory observation record."""
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "unknown")
    raw_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    server_name = str(payload.get("server_name") or payload.get("server") or "")
    kind, server, action, capability, target, effect = _classify_tool(
        tool_name, raw_input, server_name
    )
    digest = _arguments_digest(raw_input)
    event_id = hashlib.sha256(
        f"{kind}\0{server}\0{action}\0{target}\0{digest}".encode("utf-8")
    ).hexdigest()[:24]
    event: dict[str, Any] = {
        "schema": EVENT_SCHEMA,
        "event_id": event_id,
        "at": datetime.now(timezone.utc).isoformat(),
        "phase": phase,
        "provider": provider or str(payload.get("client") or payload.get("provider") or "unknown"),
        "observation_source": str(payload.get("observation_source") or "provider_stream"),
        "session_id": str(payload.get("session_id") or payload.get("sessionId") or ""),
        "kind": kind, "server": server, "action": action, "tool_name": tool_name,
        "capability": capability, "target": target, "effect": effect,
        "arguments_digest": digest, "success": payload.get("success"),
    }
    call_id = (
        payload.get("call_id")
        or payload.get("callId")
        or payload.get("tool_use_id")
        or payload.get("toolUseId")
    )
    if call_id:
        event["call_id"] = str(call_id)
    return event


def _normalize_single_record(record: dict[str, Any], *, provider: str) -> dict[str, Any] | None:
    phase = "completed" if str(record.get("type") or "").endswith("completed") else "started"
    item = record.get("item") if isinstance(record.get("item"), dict) else record
    item_type = str(item.get("type") or record.get("type") or "")
    if item_type in _IGNORED_TYPES:
        return None
    payload: dict[str, Any] = {"client": provider, "observation_source": "provider_stream"}
    if item_type in {"command_execution", "command"}:
        payload.update({
            "tool_name": "command_execution",
            "tool_input": {"command": str(item.get("command") or "")},
        })
    elif "mcp" in item_type:
        payload.update({
            "tool_name": str(item.get("tool") or item.get("name") or item_type),
            "server_name": str(item.get("server") or item.get("server_name") or "unknown"),
            "tool_input": item.get("arguments") or item.get("input") or {},
        })
    elif "skill" in item_type:
        payload.update({
            "tool_name": "Skill",
            "tool_input": {
                "skill": item.get("skill") or item.get("name") or "unknown",
                "path": item.get("path") or "",
            },
        })
    elif item_type in {"tool_call", "function_call"}:
        payload.update({
            "tool_name": str(item.get("name") or "unknown"),
            "tool_input": item.get("arguments") or item.get("input") or {},
        })
    else:
        return None
    payload["success"] = item.get("status") not in {"failed", "error"}
    payload["call_id"] = item.get("id") or record.get("id")
    return normalize_hook_event(payload, phase=phase, provider=provider)


def _normalize_agy_step_update(rec: dict[str, Any]) -> list[dict[str, Any]]:
    step = rec.get("step_update")
    if not isinstance(step, dict) or step.get("step_type") != "tool":
        return []
    tool_info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
    state = str(step.get("state") or "").strip().upper()
    phase = "completed" if state in {"DONE", "ERROR", "FAILED"} else "started"
    params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
    step_idx = step.get("step_index")
    failed = (
        state in {"ERROR", "FAILED"}
        or tool_info.get("is_error") is True
        or bool(tool_info.get("error"))
    )
    return [
        normalize_hook_event(
            {
                "client": "agy",
                "observation_source": "provider_stream",
                "session_id": str(step.get("conversation_id") or rec.get("conversation_id") or ""),
                "tool_name": str(step.get("tool_name") or tool_info.get("name") or "unknown"),
                "tool_input": params,
                "call_id": f"step:{step_idx}" if step_idx is not None else None,
                "success": not failed,
            },
            phase=phase,
            provider="agy",
        )
    ]


def normalize_provider_events(
    provider_or_record: str | dict[str, Any] | None = None,
    record: dict[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> list[dict[str, Any]]:
    """Return observable tool events from one Claude/Codex/AGY JSON stream record."""
    if isinstance(provider_or_record, dict):
        rec = provider_or_record
        prov = provider or str(rec.get("client") or rec.get("provider") or "unknown")
    else:
        prov = provider if provider is not None else str(provider_or_record or "unknown")
        rec = record
    if not isinstance(rec, dict):
        return []
    if prov == "agy" and rec.get("event") == "step_update":
        return _normalize_agy_step_update(rec)
    if prov in {"claude", "agy"} and rec.get("type") == "assistant":
        content = (
            (rec.get("message") or {}).get("content")
            if isinstance(rec.get("message"), dict)
            else []
        )
        return [
            normalize_hook_event(
                {
                    "client": prov, "observation_source": "provider_stream",
                    "tool_name": str(b.get("name") or "unknown"),
                    "tool_input": b.get("input") if isinstance(b.get("input"), dict) else {},
                    "call_id": b.get("id"),
                },
                phase="started",
                provider=prov,
            )
            for b in (content if isinstance(content, list) else [])
            if isinstance(b, dict) and b.get("type") == "tool_use"
        ]
    item = rec.get("item") if isinstance(rec.get("item"), dict) else rec
    if str(item.get("type") or rec.get("type") or "") in {"file_change", "file_changes"}:
        phase = "completed" if str(rec.get("type") or "").endswith("completed") else "started"
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        return [
            normalize_hook_event(
                {
                    "client": prov, "tool_name": "file_change",
                    "tool_input": {"target": str(c["path"])},
                    "success": item.get("status") not in {"failed", "error"},
                    "call_id": item.get("id") or rec.get("id"),
                },
                phase=phase,
                provider=prov,
            )
            for c in changes
            if isinstance(c, dict) and c.get("path")
        ]
    event = _normalize_single_record(rec, provider=prov)
    return [event] if event else []


def _section(markdown: str, heading: str) -> str:
    match = re.search(
        rf"^##\s+{re.escape(heading)}[^\n]*\n(.*?)(?=^##\s+|\Z)",
        markdown,
        re.MULTILINE | re.DOTALL,
    )
    return match.group(1).strip() if match else ""


def extract_brief_summary(
    brief_path: Path,
    workspace: Path,
    *,
    slug: str | None = None,
    brief_text: str | None = None,
) -> dict[str, Any]:
    """Parse a task brief into a lightweight, authority-free advisory summary dict."""
    brief_file = Path(brief_path)
    text = (
        brief_text
        if brief_text is not None
        else (brief_file.read_text(encoding="utf-8") if brief_file.is_file() else "")
    )
    task_slug = slug or brief_file.stem or "task"
    goal = (
        _section(text, "目标")
        or next((ln.strip("# ") for ln in text.splitlines() if ln.strip()), task_slug)
    )[:2000]
    criteria = [
        line[:500]
        for raw in _section(text, "完成标准").splitlines()
        if (line := re.sub(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|[✅❌]\s*)", "", raw).strip())
        and not line.startswith("<")
    ] or ["任务终态报告通过 Sulde 独立验收"]
    scope = _section(text, "范围")
    match = re.search(r"涉及路径\s*[:：]\s*(.+)", scope)
    allowed = (
        [i.strip(" `") for i in re.split(r"[,，、]", match.group(1)) if i.strip(" `")]
        if match and "<" not in match.group(1)
        else []
    )
    forbidden = re.search(r"禁止改动\s*[:：]\s*(.+)", scope)
    rejected = (
        [i.strip() for i in re.split(r"[;；]", forbidden.group(1)) if i.strip()]
        if forbidden
        else []
    )
    resolved_ws = str(Path(workspace).expanduser().resolve())
    return {
        "schema": BRIEF_SUMMARY_SCHEMA,
        "intent_id": f"l3:{task_slug}",
        "slug": task_slug,
        "goal": goal,
        "objective": goal,
        "workspace": resolved_ws,
        "workspace_root": resolved_ws,
        "brief_path": str(brief_file),
        "mode": "advisory",
        "authorizing": False,
        "revision": 1,
        "task_epoch": hashlib.sha256(
            f"l3:{task_slug}\0{resolved_ws}\0{goal}\0{text}".encode("utf-8", errors="replace")
        ).hexdigest()[:16],
        "acceptance_criteria": criteria,
        "constraints": {"allowed_paths": allowed, "reject": rejected},
    }
