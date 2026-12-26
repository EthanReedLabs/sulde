"""3-round rework circuit breaker (advisory-only, lock-safe, zero scripts/kb reverse imports)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from sulde.paths import kb_home
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.path_guard import (
    has_symlink_ancestor,
    is_reparse_or_symlink,
    open_regular_lock,
    read_bounded_regular_bytes,
)

MAX_STATE_BYTES = 16 * 1024
COOLDOWN_TURNS = 2
_CODEX_EXIT_RE = re.compile(
    r"\AChunk ID: [0-9a-f]+\nWall time: [0-9]+(?:\.[0-9]+)? seconds\n"
    r"Process exited with code (-?[0-9]{1,10})\n"
    r"(?:Original token count: [0-9]+\n)?Output:\n"
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_READONLY_BINS = frozenset({"rg", "grep", "egrep", "fgrep", "ls", "dir", "cat", "find", "wc", "head", "tail", "pwd", "echo", "which", "where", "type", "stat", "file"})
_READONLY_GIT = frozenset({"status", "diff", "log", "show", "branch", "rev-parse", "ls-files", "cat-file", "describe", "tag", "worktree"})
_VERIFY_BINS = frozenset({"pytest", "vitest", "jest", "mypy", "ruff", "tsc", "eslint", "gradle", "gradlew", "xcodebuild", "sulde-hygiene"})
_WRITE_TOOLS = frozenset({"edit", "multiedit", "write", "apply_patch"})
_SHELL_TOOLS = frozenset({"bash", "shell", "exec_command", "run_command"})
_SHELL_WRAPPERS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})


def _split_command_tokens(cmd: str) -> list[str]:
    """Quote-aware cross-platform tokenizer preserving Windows backslashes."""
    tokens: list[str] = []
    buf: list[str] = []
    quote = ""
    in_token = False
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                buf.append(ch)
            i += 1
            continue
        if quote == '"':
            if ch == "\\":
                j = i
                while j < n and cmd[j] == "\\":
                    j += 1
                slashes = j - i
                if j < n and cmd[j] == '"':
                    buf.extend("\\" * (slashes // 2))
                    if slashes % 2 == 1:
                        buf.append('"')
                    else:
                        quote = ""
                    i = j + 1
                else:
                    buf.extend("\\" * slashes)
                    i = j
                continue
            if ch == '"':
                quote = ""
            else:
                buf.append(ch)
            i += 1
            continue
        if ch.isspace():
            if in_token:
                tokens.append("".join(buf))
                buf.clear()
                in_token = False
            i += 1
            continue
        in_token = True
        if ch in {"'", '"'}:
            quote = ch
        else:
            buf.append(ch)
        i += 1
    if in_token:
        tokens.append("".join(buf))
    return tokens


def _split_unquoted_ops(cmd: str) -> list[tuple[str, str]]:
    """Split *cmd* on unquoted ``&&``, ``||``, ``;``, and ``|`` operators."""
    parts: list[tuple[str, str]] = []
    in_s = in_d = False
    start = i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_s:
            if ch == "'":
                in_s = False
            i += 1
            continue
        if in_d:
            if ch == "\\" and i + 1 < n and cmd[i + 1] in {'"', "\\"}:
                i += 2
                continue
            if ch == '"':
                in_d = False
            i += 1
            continue
        if ch == "'":
            in_s = True
        elif ch == '"':
            in_d = True
        elif ch in {"&", "|"} and i + 1 < n and cmd[i + 1] == ch:
            parts.append((cmd[start:i].strip(), ch * 2))
            i += 2
            start = i
            continue
        elif ch in {";", "|"}:
            parts.append((cmd[start:i].strip(), ch))
            i += 1
            start = i
            continue
        i += 1
    tail = cmd[start:].strip()
    if tail or parts:
        parts.append((tail, ""))
    return parts


def _split_first_unquoted_op(cmd: str) -> tuple[str, str, str]:
    in_s = in_d = False
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if in_s:
            if ch == "'":
                in_s = False
        elif in_d:
            if ch == "\\" and i + 1 < n and cmd[i + 1] in {'"', "\\"}:
                i += 2
                continue
            if ch == '"':
                in_d = False
        elif ch == "'":
            in_s = True
        elif ch == '"':
            in_d = True
        elif ch in {"&", "|"} and i + 1 < n and cmd[i + 1] == ch:
            return cmd[:i].strip(), ch * 2, cmd[i + 2 :].strip()
        elif ch in {";", "|"}:
            return cmd[:i].strip(), ch, cmd[i + 1 :].strip()
        i += 1
    return cmd.strip(), "", ""


def _set_pipefail_state(seg: str) -> bool | None:
    tokens = _split_command_tokens(seg)
    if not tokens or tokens[0] != "set":
        return None
    state: bool | None = None
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith(("-", "+")) and not tok.startswith(("--", "++")) and tok.endswith("o") and i + 1 < len(tokens):
            if tokens[i + 1] == "pipefail":
                state = tok.startswith("-")
            i += 2
            continue
        i += 1
    return state


def _scope_has_unprotected_pipe(cmd: str, *, inherited_pipefail: bool = False) -> bool:
    pipefail = inherited_pipefail
    in_pipe = False
    for seg, op in _split_unquoted_ops(cmd):
        if op == "|":
            if not pipefail:
                return True
            in_pipe = True
            continue
        if in_pipe:
            in_pipe = False
            continue
        delta = _set_pipefail_state(seg)
        if delta is not None:
            pipefail = delta
    return False


def _is_preamble_segment(seg: str) -> bool:
    tokens = _split_command_tokens(seg)
    if not tokens:
        return False
    head = tokens[0]
    if head in {"cd", "export", "unset"}:
        return True
    if head in {".", "source"} and len(tokens) >= 2:
        return True
    if head == "set" and len(tokens) >= 2 and tokens[1].startswith(("+", "-")):
        return True
    return len(tokens) == 1 and bool(_ENV_ASSIGN_RE.match(head))


def _strip_env_prefix(tokens: list[str]) -> list[str]:
    out = list(tokens)
    while out and _ENV_ASSIGN_RE.match(out[0]):
        out.pop(0)
    if out and out[0] in {"env", "time", "nohup"}:
        out.pop(0)
        while out and (out[0].startswith("-") or _ENV_ASSIGN_RE.match(out[0])):
            out.pop(0)
    return out


def _unwrap_shell_wrapper(segment: str) -> tuple[str, bool] | None:
    tokens = _strip_env_prefix(_split_command_tokens(segment))
    if not tokens:
        return None
    exe = tokens[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if exe.endswith(".exe"):
        exe = exe[:-4]
    if exe not in _SHELL_WRAPPERS:
        return None
    idx = 1
    inner_pipefail = False
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in {"--", "++"} or not tok.startswith(("-", "+")):
            break
        if not tok.startswith(("--", "++")) and tok.endswith("o") and "c" not in tok[1:]:
            if idx + 1 >= len(tokens):
                return None
            if tokens[idx + 1] == "pipefail":
                inner_pipefail = tok.startswith("-")
            idx += 2
            continue
        if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
            if idx + 1 < len(tokens):
                return tokens[idx + 1].strip(), inner_pipefail
            return None
        idx += 1
    return None


def normalize_shell_command(raw_cmd: str) -> tuple[str, list[str], bool]:
    """Strip cd/preamble/env/subshell wrappers and return (primary_cmd, tokens, has_unprotected_pipe)."""
    cmd = raw_cmd.strip()
    unprotected_pipe = _scope_has_unprotected_pipe(cmd)
    for _ in range(8):
        first, op, rest = _split_first_unquoted_op(cmd)
        if op in {";", "&&"} and rest and _is_preamble_segment(first):
            cmd = rest
            continue
        unwrapped = _unwrap_shell_wrapper(first)
        if unwrapped is not None:
            inner_cmd, inner_pipefail = unwrapped
            cmd = inner_cmd
            unprotected_pipe = unprotected_pipe or _scope_has_unprotected_pipe(
                cmd, inherited_pipefail=inner_pipefail
            )
            continue
        break
    first_seg, _, _ = _split_first_unquoted_op(cmd)
    tokens = _strip_env_prefix(_split_command_tokens(first_seg))
    return " ".join(tokens[:4]), tokens, unprotected_pipe


def _basename_lower(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1].lower()


def classify_command(tokens: list[str]) -> tuple[str, str]:
    """Classify command tokens into ('readonly' | 'verify' | 'other', cmd_sig)."""
    if not tokens:
        return "other", ""
    head = _basename_lower(tokens[0])
    if head.endswith(".exe"):
        head = head[:-4]
    if head in _READONLY_BINS:
        return "readonly", head
    if head == "git":
        sub = next((t for t in tokens[1:] if not t.startswith("-")), "")
        return ("readonly", f"git {sub}") if sub in _READONLY_GIT else ("other", f"git {sub}")
    if head in _VERIFY_BINS:
        return "verify", " ".join([head, *tokens[1:3]])
    if head in {"python", "python3", "py"}:
        if "-m" in tokens[1:4]:
            idx = tokens.index("-m")
            mod = tokens[idx + 1] if idx + 1 < len(tokens) else ""
            if mod in {"pytest", "unittest", "mypy", "ruff", "sulde.hygiene.cli"} or mod.startswith("unittest"):
                return "verify", f"python -m {mod}"
        if any("run-isolated-tests" in t or "test_" in t or "dryrun" in t for t in tokens[1:5]):
            return "verify", f"python {tokens[1].replace('\\', '/').rsplit('/', 1)[-1]}"
    if head in {"npm", "pnpm", "yarn", "bun"} and len(tokens) >= 2 and tokens[1] in {"test", "lint", "typecheck", "check", "run"}:
        return "verify", " ".join(tokens[:3])
    if head in {"go", "cargo", "swift", "flutter"} and len(tokens) >= 2 and tokens[1] in {"test", "check", "clippy", "vet", "analyze"}:
        return "verify", f"{head} {tokens[1]}"
    return "other", " ".join(tokens[:2])


def _extract_exit_code(event: str, payload: dict[str, Any]) -> int | None:
    if event == "PostToolUseFailure":
        resp = payload.get("tool_response", payload.get("toolResponse"))
        if isinstance(resp, dict):
            for k in ("exit_code", "returncode", "exitCode"):
                if type(resp.get(k)) is int:
                    return resp[k]
        return 1
    for container in (payload, payload.get("tool_response"), payload.get("toolResponse")):
        if isinstance(container, dict):
            for k in ("exit_code", "returncode", "exitCode"):
                if type(container.get(k)) is int:
                    return container[k]
            if container.get("isError") is True or container.get("is_error") is True:
                return 1
            status = container.get("status")
            if status == "failed":
                return 1
        elif isinstance(container, str):
            m = _CODEX_EXIT_RE.match(container)
            if m:
                return int(m.group(1))
    return None


def extract_command_outcome(event: str, payload: dict[str, Any]) -> str:
    """Return 'passed' | 'failed' | 'unknown' with pipe-masking protection."""
    args = payload.get("tool_input", payload.get("toolInput", {}))
    raw_cmd = args.get("command") or args.get("cmd") or "" if isinstance(args, dict) else ""
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        return "unknown"
    _, _, unprotected_pipe = normalize_shell_command(raw_cmd)
    code = _extract_exit_code(event, payload)
    if code is None:
        return "unknown"
    if code != 0:
        return "failed"
    return "unknown" if unprotected_pipe else "passed"


def _write_targets(payload: dict[str, Any]) -> list[str]:
    tool = str(payload.get("tool_name") or payload.get("toolName") or "").split(".")[-1].lower()
    args = payload.get("tool_input", payload.get("toolInput", {}))
    if tool in {"edit", "multiedit", "write"} and isinstance(args, dict):
        fp = args.get("file_path") or args.get("path")
        return [str(fp).strip().replace("\\", "/")] if isinstance(fp, str) and fp.strip() else []
    if tool == "apply_patch":
        patch = (
            (args.get("command") or args.get("patch") or args.get("input") or "")
            if isinstance(args, dict)
            else (args if isinstance(args, str) else "")
        )
        if isinstance(patch, str):
            return sorted({
                m.strip().replace("\\", "/")
                for m in re.findall(r"^\*\*\* (?:Add File|Update File|Move to): (.+)$", patch, re.M)
                if m.strip()
            })[:8]
    return []


def _kb_root(home: Path | None = None) -> Path:
    return Path(home).expanduser() if home is not None else kb_home()


def _state_path(session_id: str, home: Path | None = None) -> tuple[Path, Path]:
    root = _kb_root(home)
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return root, root / "advisory" / "rework" / f"{digest}.json"


def _read_state_json(path: Path, *, stop_at: Path | None = None) -> dict[str, Any]:
    try:
        if path.is_file() and not is_reparse_or_symlink(path):
            raw = read_bounded_regular_bytes(path, limit=MAX_STATE_BYTES, stop_at=stop_at)
            loaded = json.loads(raw.decode("utf-8"))
            return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}
    return {}


def _atomic_write_json(path: Path, state: dict[str, Any]) -> None:
    if is_reparse_or_symlink(path.parent) or is_reparse_or_symlink(path):
        return
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_STATE_BYTES:
        return
    fd, tmp = tempfile.mkstemp(prefix=".rework-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _update_state_locked(path: Path, updater, *, stop_at: Path | None = None) -> str:
    try:
        if stop_at is not None and (is_reparse_or_symlink(stop_at) or has_symlink_ancestor(path, stop_at=stop_at)):
            return ""
        if is_reparse_or_symlink(path.parent) or is_reparse_or_symlink(path):
            return ""
        with open_regular_lock(path.with_suffix(".lock"), stop_at=stop_at) as guard:
            lock_exclusive_nonblocking(guard)
            try:
                if (stop_at is not None and has_symlink_ancestor(path, stop_at=stop_at)) or is_reparse_or_symlink(path.parent) or is_reparse_or_symlink(path):
                    return ""
                state = _read_state_json(path, stop_at=stop_at)
                advice_text, changed = updater(state)
                if changed:
                    _atomic_write_json(path, state)
                return advice_text
            finally:
                unlock(guard)
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        return ""


def _safe_int(value: Any, default: int) -> int:
    return value if type(value) is int else default


def observe_tool_event(event: str, payload: dict[str, Any], *, home: Path | None = None) -> str:
    """Update rework tracker on PostToolUse/PostToolUseFailure and return advisory hint (<=220 chars) if tripped."""
    if event not in {"PostToolUse", "PostToolUseFailure"} or not isinstance(payload, dict):
        return ""
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
    if not session_id:
        return ""
    tool = str(payload.get("tool_name") or payload.get("toolName") or "").split(".")[-1].lower()
    is_write = tool in _WRITE_TOOLS
    is_shell = tool in _SHELL_TOOLS
    if not is_write and not is_shell:
        return ""
    args = payload.get("tool_input", payload.get("toolInput", {}))
    raw_cmd = args.get("command") or args.get("cmd") or "" if isinstance(args, dict) else ""
    if is_shell:
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            return ""
        _, tokens, _ = normalize_shell_command(raw_cmd)
        kind, cmd_sig = classify_command(tokens)
        if kind != "verify":
            return ""
        outcome = extract_command_outcome(event, payload)
        if outcome == "unknown":
            return ""
    else:
        written = _write_targets(payload)
        if not written:
            return ""
        cmd_sig, outcome = "", ""

    def _apply(state: dict[str, Any]) -> tuple[str, bool]:
        turn = _safe_int(state.get("turn"), 0) + 1
        state["turn"] = turn
        state["updated_at"] = int(time.time())
        raw_active = state.get("active_files")
        active = [item for item in raw_active if isinstance(item, str) and item] if isinstance(raw_active, list) else []
        edit_streak = max(0, _safe_int(state.get("edit_streak"), 0))
        raw_streaks = state.get("fail_streaks")
        streaks = (
            {k: v for k, v in raw_streaks.items() if isinstance(k, str) and type(v) is int and v > 0}
            if isinstance(raw_streaks, dict)
            else {}
        )
        last_alert = _safe_int(state.get("last_alert_turn"), -10)

        if is_write:
            new_set = sorted(set(written))
            if active and (set(new_set) <= set(active) or set(active) <= set(new_set)):
                edit_streak += 1
                active = sorted(set(active) | set(new_set))[:4]
            else:
                edit_streak = 1
                active = new_set[:4]
            state["active_files"], state["edit_streak"] = active, edit_streak
        else:
            if outcome == "failed":
                streaks[cmd_sig] = int(streaks.get(cmd_sig, 0)) + 1
            elif outcome == "passed":
                streaks.pop(cmd_sig, None)
                edit_streak = 0
                active = []
                state["edit_streak"], state["active_files"] = 0, []
            state["fail_streaks"] = dict(list(streaks.items())[-8:])

        max_fail = max(streaks.values(), default=0)
        tripped = (edit_streak >= 3 and max_fail >= 3 and 0 < len(active) <= 2) or (max_fail >= 4)
        if tripped and (turn - last_alert) > COOLDOWN_TURNS:
            state["last_alert_turn"] = turn
            hint = (
                f"[Sulde 返工熔断提示；仅建议，不改变权限] 检测到同焦点连续修改({edit_streak}次)且验证连续失败({max_fail}次)。"
                "建议暂停微调，回读真实调用链/夹具/首个失败前提并换排查思路，勿盲目重跑或降低断言。"
            )
            return hint[:220], True
        return "", True

    kb_root, state_file = _state_path(session_id, home=home)
    return _update_state_locked(state_file, _apply, stop_at=kb_root)
