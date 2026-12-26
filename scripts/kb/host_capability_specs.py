"""Declarative host capability specifications and AGY native hooks.json parser."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SESSION_OBSERVATION_TTL_SECONDS = 30 * 60
PROVIDER_OBSERVATION_TTL_SECONDS = 24 * 60 * 60

PROVIDERS = ("claude", "codex", "agy")
_AGY_GROUPED_EVENTS = frozenset({"PreToolUse", "PostToolUse"})


@dataclass(frozen=True)
class CapabilitySpec:
    capability_id: str
    hook_events: tuple[str, ...]
    entrypoints: tuple[str, ...]
    command_fragments: tuple[tuple[str, tuple[str, ...]], ...] = ()
    interactive_gate: bool = False
    approval_gate: bool = False
    supervision_gate: bool = False
    live_scope: str = "session"
    freshness_ttl_seconds: int | None = SESSION_OBSERVATION_TTL_SECONDS


CAPABILITIES: dict[str, tuple[CapabilitySpec, ...]] = {
    "claude": (
        CapabilitySpec(
            "session_context",
            ("SessionStart",),
            ("hooks/canon_inject.py", "hooks/session_start.py"),
            (("SessionStart", ("canon_inject.py", "session_start.py")),),
            interactive_gate=True,
            freshness_ttl_seconds=None,
        ),
        CapabilitySpec(
            "prompt_control",
            ("UserPromptSubmit",),
            ("hooks/user_prompt_submit.py",),
            (("UserPromptSubmit", ("user_prompt_submit.py",)),),
            interactive_gate=True,
        ),
        CapabilitySpec(
            "tool_guard",
            ("PreToolUse",),
            ("hooks/pre_tool_use.py",),
            (("PreToolUse", ("pre_tool_use.py",)),),
            supervision_gate=True,
        ),
        CapabilitySpec(
            "tool_result",
            ("PostToolUse", "PostToolUseFailure"),
            ("hooks/post_tool_use.py",),
            (
                ("PostToolUse", ("post_tool_use.py",)),
                ("PostToolUseFailure", ("post_tool_use.py",)),
            ),
            supervision_gate=True,
        ),
        CapabilitySpec(
            "turn_reconcile",
            ("Stop",),
            ("hooks/stop.py",),
            (("Stop", ("stop.py",)),),
            supervision_gate=True,
        ),
        CapabilitySpec(
            "mcp_initialize",
            ("MCPInitialize",),
            ("tools/kb-mcp/server.py",),
            live_scope="provider",
            freshness_ttl_seconds=PROVIDER_OBSERVATION_TTL_SECONDS,
        ),
    ),
    "codex": (
        CapabilitySpec(
            "session_context",
            ("SessionStart",),
            ("scripts/session-start.py",),
            (("SessionStart", ("session-start",)),),
            interactive_gate=True,
            freshness_ttl_seconds=None,
        ),
        CapabilitySpec(
            "prompt_control",
            ("UserPromptSubmit",),
            (
                "scripts/user-prompt-submit.py",
                "runtime/hooks/user_prompt_submit.py",
            ),
            (("UserPromptSubmit", ("user-prompt-submit",)),),
            interactive_gate=True,
        ),
        CapabilitySpec(
            "tool_guard",
            ("PreToolUse",),
            ("scripts/pre-tool-use.py", "runtime/hooks/pre_tool_use.py"),
            (("PreToolUse", ("pre-tool-use",)),),
            supervision_gate=True,
        ),
        CapabilitySpec(
            "host_approval",
            ("PermissionRequest",),
            (
                "scripts/pre-tool-use.py",
                "runtime/hooks/pre_tool_use.py",
            ),
            (("PermissionRequest", ("permission-request",)),),
            interactive_gate=True,
            approval_gate=True,
        ),
        CapabilitySpec(
            "tool_result",
            ("PostToolUse",),
            ("scripts/post-tool-use.py", "runtime/hooks/post_tool_use.py"),
            (("PostToolUse", ("post-tool-use",)),),
            supervision_gate=True,
        ),
        CapabilitySpec(
            "turn_reconcile",
            ("Stop",),
            ("scripts/stop.py", "runtime/hooks/stop.py"),
            (("Stop", (" stop",)),),
            supervision_gate=True,
        ),
        CapabilitySpec(
            "mcp_initialize",
            ("MCPInitialize",),
            ("runtime/tools/kb-mcp/server.py",),
            live_scope="provider",
            freshness_ttl_seconds=PROVIDER_OBSERVATION_TTL_SECONDS,
        ),
    ),
    "agy": (
        CapabilitySpec(
            "session_context",
            ("SessionStart",),
            ("scripts/run-hook.py", "runtime/hooks/lib/agy_adapter.py"),
            (("SessionStart", ("run-hook",)),),
            interactive_gate=True,
            freshness_ttl_seconds=None,
        ),
        CapabilitySpec(
            "prompt_control",
            ("PreInvocation", "UserPromptSubmit"),
            ("scripts/run-hook.py", "runtime/hooks/lib/agy_adapter.py"),
            (("PreInvocation", ("run-hook",)),),
            interactive_gate=True,
        ),
        CapabilitySpec(
            "tool_result",
            ("PostToolUse", "PostToolUseFailure"),
            ("scripts/run-hook.py", "runtime/hooks/lib/agy_adapter.py"),
            (("PostToolUse", ("run-hook",)),),
            supervision_gate=True,
        ),
        CapabilitySpec(
            "post_tool_delivery",
            ("PostInvocation",),
            ("scripts/run-hook.py", "runtime/hooks/lib/agy_adapter.py"),
            (("PostInvocation", ("run-hook",)),),
            supervision_gate=True,
        ),
        CapabilitySpec(
            "turn_reconcile",
            ("Stop",),
            ("scripts/run-hook.py", "runtime/hooks/lib/agy_adapter.py"),
            (("Stop", ("run-hook",)),),
            supervision_gate=True,
        ),
        CapabilitySpec(
            "mcp_initialize",
            ("MCPInitialize",),
            ("runtime/tools/kb-mcp/server.py",),
            live_scope="provider",
            freshness_ttl_seconds=PROVIDER_OBSERVATION_TTL_SECONDS,
        ),
    ),
}

ARTIFACT_METADATA: dict[str, dict[str, str]] = {
    "claude": {
        "descriptor": ".claude-plugin/plugin.json",
        "hook_config": "hooks/hooks.json",
        "contract_runtime": "scripts/kb/host_capabilities.py",
    },
    "codex": {
        "descriptor": ".codex-plugin/plugin.json",
        "hook_config": "hooks/hooks.json",
        "contract_runtime": "runtime/scripts/kb/host_capabilities.py",
    },
    "agy": {
        "descriptor": "plugin.json",
        "hook_config": "hooks.json",
        "contract_runtime": "runtime/scripts/kb/host_capabilities.py",
    },
}


def agy_hook_commands(
    hook_document: dict[str, Any],
    event: str,
    error_cls: type[Exception],
) -> list[str]:
    """Extract command hooks from an AGY top-level named-hooks map."""
    if not isinstance(hook_document, dict) or not hook_document:
        raise error_cls("agy hook configuration must be a non-empty named hooks object")
    if "hooks" in hook_document and isinstance(hook_document.get("hooks"), dict):
        raise error_cls("agy hooks.json must use a top-level named hooks map, not an outer hooks wrapper")
    matched: list[str] = []
    active_groups = 0
    for hook_name, spec in hook_document.items():
        if not isinstance(spec, dict) or spec.get("enabled") is False:
            continue
        entries = spec.get(event)
        if entries is None:
            continue
        active_groups += 1
        if not isinstance(entries, list) or not entries:
            raise error_cls(f"agy hook {hook_name}.{event} must be a non-empty array")
        if event in _AGY_GROUPED_EVENTS:
            if len(entries) != 1 or not isinstance(entries[0], dict):
                raise error_cls(f"agy grouped event {event} must declare one matcher block")
            handlers = entries[0].get("hooks")
            if not isinstance(handlers, list) or not handlers:
                raise error_cls(f"agy grouped event {event} has no executable hooks")
        else:
            handlers = entries
        for row in handlers:
            if not isinstance(row, dict):
                continue
            hook_type = row.get("type", "command")
            command = str(row.get("command") or "")
            if hook_type == "command" and command:
                matched.append(command)
    if active_groups != 1 or not matched:
        raise error_cls(f"agy {event} must have exactly one active registration path with command hooks")
    return matched
