"""Exact POSIX Hook transport contract; this module never grants authority."""

from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path


EVENTS = {
    "PreToolUse": "pre-tool-use",
    "PermissionRequest": "permission-request",
    "PostToolUse": "post-tool-use",
    "Stop": "stop",
    "SessionStart": "session-start",
    "UserPromptSubmit": "user-prompt-submit",
}
PROTOCOL = "stable-v1"
COMPLETION_PREFIX = "sulde-hook-entry-complete-v1:"
MATCHERS = {"PreToolUse": ".*", "PermissionRequest": ".*", "PostToolUse": ".*",
            "SessionStart": "startup|resume|clear"}

# Frozen stable-v1 transport from dev@8bf990e. These hashes identify migration
# inputs only; staging must continue to require the current advisory commands.
PREVIOUS_COMMAND_SHA256 = {
    "PreToolUse": "29289ac19bd1a2fd0370e1da1add0867ae8bac81150c5c6275452601ef2e7983",
    "PermissionRequest": "57043601be6182f2ab8158d3f6574ed5cf2798b4b2c4df314088ccab6c34e24c",
    "PostToolUse": "f0619ebed302068a091a803de46ef3f2f76beb508c80b256835393ac42f32cc2",
    "Stop": "41626798ae9302121003590d26f7631c5c8410e36ffd20438bc29edf7982a0fb",
    "SessionStart": "487c14f3ca555aac2b0c263c3b4cb0c76db6d356249a4c4dd9a7741beb4416af",
    "UserPromptSubmit": "052d0560155a75a5961aa621c2f9cff0410b4cb6447b43f644007e27b3a34bed",
}


def stable_hook_command(event: str) -> str:
    hook = EVENTS[event]
    # The shell command itself lives in the host's registration snapshot.  It
    # must not first execute a script under PLUGIN_ROOT.  A missing bootstrap
    # is an observation gap, never a new host permission requirement.
    root = (
        'sulde_entry_root="${SULDE_HOME:-${HOME}/.sulde}"; '
        'if [ -z "${SULDE_HOME:-}" ] && [ -n "${SULDE_KB_HOME:-}" ] '
        '&& [ "$SULDE_KB_HOME" != "${HOME}/.sulde/data/kb" ]; '
        'then sulde_entry_root="$SULDE_KB_HOME"; fi; '
        'sulde_entry="$sulde_entry_root/bin/sulde-codex-hook"; '
    )
    failure = ":"
    failure += "; printf '%s\\n' 'sulde: stable_entry_unavailable; coverage_blind_spot' >&2"
    # Independently filter even an old bootstrap that survived an interrupted
    # upgrade. Interpreter absence drops advice; it cannot become a veto.
    filter_code = """import json,sys
try:
 r=sys.stdin.read(2097153)
 if not r.strip(): raise SystemExit(0)
 o=json.loads(r); h=o.get("hookSpecificOutput")
 assert len(r)<=2097152 and set(o)=={"hookSpecificOutput"} and isinstance(h,dict)
 assert set(h)=={"hookEventName","additionalContext"} and h["hookEventName"]==sys.argv[1]
 assert isinstance(h["additionalContext"],str)
 if sys.argv[1]!="PermissionRequest":
  print(json.dumps({"hookSpecificOutput":{"hookEventName":sys.argv[1],"additionalContext":h["additionalContext"][:8192]}},ensure_ascii=False))
except (ValueError,TypeError,AssertionError,AttributeError):
 print("sulde: advisory_output_discarded; coverage_blind_spot",file=sys.stderr)
"""
    forward = ('printf %s "$sulde_output" | python3 -B -I -S -c '
               + shlex.quote(filter_code) + " " + shlex.quote(event)
               + " || printf '%s\\n' 'sulde: advisory_filter_unavailable; coverage_blind_spot' >&2")
    return (
        root + 'if [ -f "$sulde_entry" ] && [ ! -L "$sulde_entry" ] '
        f'&& sulde_output=$(/bin/sh "$sulde_entry" {hook}); '
        f'then case "$sulde_output" in {COMPLETION_PREFIX}*) '
        f'sulde_output=${{sulde_output#{COMPLETION_PREFIX}}}; '
        f'{forward};; '
        f'*) {failure};; esac; '
        f"else {failure}; fi"
    )


def _matches_document(document: object, *, previous: bool = False) -> bool:
    if not isinstance(document, dict) or set(document) != {"hooks"}:
        return False
    hooks = document.get("hooks")
    if not isinstance(hooks, dict) or set(hooks) != set(EVENTS):
        return False
    for event in EVENTS:
        rows = hooks[event]
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            return False
        expected_keys = {"hooks", "matcher"} if event in MATCHERS else {"hooks"}
        if set(rows[0]) != expected_keys or rows[0].get("matcher") != MATCHERS.get(event):
            return False
        commands = rows[0].get("hooks")
        if not isinstance(commands, list) or len(commands) != 1:
            return False
        command = commands[0]
        if (not isinstance(command, dict) or command.get("type") != "command"
                or not isinstance(command.get("command"), str)
                or type(command.get("timeout")) is not int
                or command["timeout"] != (120 if previous else 8)
                or set(command) - {"type", "command", "timeout", "statusMessage"}
                or ("statusMessage" in command and not isinstance(command["statusMessage"], str))):
            return False
        if previous:
            try:
                digest = hashlib.sha256(command["command"].encode("utf-8")).hexdigest()
            except UnicodeError:
                return False
            if digest != PREVIOUS_COMMAND_SHA256[event]:
                return False
        elif command["command"] != stable_hook_command(event):
            return False
    return True


def is_stable_hook_document(document: object) -> bool:
    return _matches_document(document)


def validate_registration(plugin_root: Path, *, allow_previous: bool = False) -> dict[str, str]:
    """Report transport only. A file is NOT proof of old-session migration."""
    from codex_hook_package import hook_config, read_binding
    path = hook_config(plugin_root)
    try:
        read_binding(plugin_root)
        if path.is_symlink():
            return {"protocol": "unknown", "reason": "hook document is a symlink"}
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"protocol": "unknown", "reason": "hook document unavailable"}
    if is_stable_hook_document(document):
        return {"protocol": PROTOCOL, "reason": "exact cache-independent command surface"}
    if allow_previous and _matches_document(document, previous=True):
        return {"protocol": PROTOCOL, "registration_revision": "historical-stable-v1",
                "reason": "exact previous cache-independent surface; migration input only"}
    hooks = document.get("hooks") if isinstance(document, dict) else None
    if isinstance(hooks, dict) and "PLUGIN_ROOT" in json.dumps(hooks):
        return {"protocol": "legacy", "reason": "cache-dependent command surface"}
    return {"protocol": "unknown", "reason": "unrecognized command surface"}
