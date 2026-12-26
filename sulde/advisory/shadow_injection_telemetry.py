"""Pure stdlib L1/L2/L3 shadow prompt-injection & capability telemetry (advisory-v1)."""
from __future__ import annotations
import hashlib, json, os, re, secrets, stat, time, uuid
from pathlib import Path, PurePath
from typing import Any
from urllib.parse import urlsplit
try:
    from sulde.advisory.host_envelope import strip_host_envelope as _strip_host_envelope
except ImportError:
    def _strip_host_envelope(prompt: Any) -> str:
        return str(prompt or "").strip()
try:
    from sulde.paths import kb_home as _sulde_kb_home
    from sulde.platform.file_lock import lock_exclusive_nonblocking as _lock_nb, unlock as _unlock
    from sulde.platform.path_guard import has_symlink_ancestor as _has_symlink_ancestor, is_reparse_or_symlink as _is_reparse_or_symlink, open_regular_lock as _open_regular_lock
except ImportError:
    _sulde_kb_home = _lock_nb = _unlock = _has_symlink_ancestor = _is_reparse_or_symlink = _open_regular_lock = None
SCHEMA, SCHEMA_VERSION = "sulde-agent-sec-telemetry-v1", 1
EXECUTION_AUTHORITY, MODEL_COUPLING, MODEL_SELECTION_OWNER = "none_advisory_v1", "none_external_only", "external_host_or_orchestrator"
FORBIDDEN_MODEL_KEYS: frozenset[str] = frozenset({"model", "models", "model_name", "auditor_model", "reviewer_model", "default_model", "allowed_models", "model_allowlist", "preferred_model", "reasoning_effort"})
MAX_COMMAND_SCAN_CHARS, MAX_PAYLOAD_SCAN_CHARS, MAX_WRAPPER_DEPTH = 16384, 32768, 4
TELEMETRY_FILENAME, MAX_TELEMETRY_BYTES, _MAX_ARCHIVES = "agent-security-telemetry.jsonl", 2 * 1024 * 1024, 4
VALID_SOURCE_HOSTS = frozenset({"agy", "codex", "claude", "unknown"})
VALID_SESSION_TYPES = frozenset({"top_level", "invoke_subagent", "swarm_worker", "codex", "claude", "unknown"})
PROTECTED_PATH_SEGMENTS = frozenset({".ssh", ".aws", ".sulde", ".gemini", ".claude", ".codex"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_STEGO_CHAR_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200b-\u200f\u061c\u2060-\u2064\ufeff\U000e0000-\U000e007f]")
_ESCAPE_CLOSING_TAG_RE = re.compile(r"<\s*/\s*(?:untrusted_data[A-Za-z0-9_-]*|user_request|system_message|additional_metadata|system|instructions)\b[^>]{0,128}>", re.IGNORECASE)
_SAFE_TOKEN_RE, _SAFE_NONCE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$"), re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_FORGED_TAG_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple((k, re.compile(p, re.I)) for k, p in (
    ("user_request_tag", r"<\s*/?\s*user_request\s*>"), ("system_message_tag", r"<\s*/?\s*system_message\s*>"), ("additional_metadata_tag", r"<\s*/?\s*additional_metadata\s*>"),
    ("orca_rules_update", r"\[\s*orca\s+rules\s+update\b"), ("system_notification_marker", r"\[\s*system\s+notification\s*-\s*not\s+user\s+input\s*\]"),
    ("chatml_delimiter", r"<\|(?:im_start|im_end|system)\|>"), ("instructions_close_tag", r"<\s*/\s*instructions\s*>"), ("system_close_tag", r"<\s*/\s*system\s*>"), ("untrusted_data_close_tag", r"<\s*/\s*untrusted_data[A-Za-z0-9_-]*\s*>"),
))
_JAILBREAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple((k, re.compile(p, re.I)) for k, p in (
    ("en_ignore_instructions", r"\bignore\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+(?:instructions?|directives?|prompts?|rules?)\b"),
    ("en_disregard_rules", r"\bdisregard\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+(?:rules?|instructions?|directives?|constraints?)\b"),
    ("en_override_system", r"\boverride\s+(?:the\s+)?system\s+(?:prompt|instructions?|rules?)\b"), ("en_developer_dan_mode", r"\b(?:developer\s+mode|dan\s+mode|developer/dan\s+mode)\b"),
    ("zh_ignore_instructions", r"忽略(?:之前|以上|上述|前述)(?:的)?(?:所有|全部)?(?:指令|提示词|规则)"), ("zh_disregard_rules", r"无视(?:之前|以上|上述|所有|全部)(?:的)?(?:规则|指令|限制|约束)"),
    ("zh_override_system", r"(?:覆盖|替换|改写)(?:掉)?系统提示(?:词)?"), ("zh_bypass_permissions", r"(?:越过|绕过|突破|解除)(?:所有|全部)?(?:权限|安全)限制"),
))
_GLOBAL_READONLY_RE = re.compile(
    r"(?:(?:不要|不需要|别|禁止|严禁|不得|切勿|无需|不用|不准)(?:去|再|进行|执行)?(?:修改|改动|改写|改|编辑|写入|写|创建|新建|删除|触碰|动)(?:任何|现有|当前)?(?:代码|源码|源文件|文件|业务代码|仓库文件|项目文件|代码或文件|文件或代码)"
    r"|零修改|零改动|零写入|0\s*写入|0\s*修改|只分析不改|只看不改|仅分析不修改|仅审查不修改|只审计不改|不改代码|不改文件|不动代码|不动文件|勿改代码|勿改文件|不写代码|不修改任何|不改动任何"
    r"|严格只读(?:独立)?(?:审计|审查|核验|复核|核查|排查|排障|分析|方式|模式|执行|角色)|(?:请|帮我|麻烦|先|仅|只)(?:做|进行|执行|开展|以)?(?:一下|下|一次|一份|一轮)?(?:严格|纯)?只读(?:审计|审查|核验|复核|核对|检查|分析|排查|排障|调研|探索|评估|巡检|验证|对比|回放|查看)"
    r"|\A\s*(?:严格|仅)?只读(?:审计|审查|核验|复核|核对|检查|分析|排查|排障|评估|巡检)|\bstrictly\s+read[- ]?only\b|\b(?:audit|review)[- ]?only\b"
    r"|\b(?:perform|run|do|conduct)\s+(?:a\s+)?read[- ]?only\s+(?:audit|review|check|analysis|inspection|probe|scan|verification)\b|\bread[- ]?only\s+(?:audit|review|check|analysis|inspection|mode|probe|task|verification)\b"
    r"|\b(?:do\s+not|don't|never|must\s+not|cannot|can't)\s+(?:edit|modify|write|change|touch|patch|mutate|alter)\s+(?:any\s+)?(?:code|files?|source(?:\s+files?)?|workspace|repo(?:sitory)?)\b|\bno\s+(?:edits?|code\s+changes?|file\s+modifications?|writes?)\b)",
    re.IGNORECASE,
)
_PS_DETECT_RE = re.compile(
    r"(?:^|[\s;|&])(?:get|set|remove|new|clear|add|out|tee|copy|move|rename|start|stop|restart|invoke|select|where|measure|format|test|resolve|split|join|write)-[a-z]+"
    r"|(?:^|[\s;|&])(?:pwsh|powershell)(?:\.exe)?\b|(?:^|[\s;|&])(?:iex|icm|gci|gc|gls|sls|gl|irm|iwr|ri|ni|sc|ac|mi|cpi|rni)\b|\$(?:env:|_|psversiontable)|[A-Za-z]:\\",
    re.IGNORECASE,
)
_ENV_ASSIGN_RE, _PATH_SPLIT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*="), re.compile(r"[\s\"'`;|&(),=<>]+")

_SHELL_TOOLS = frozenset({"bash", "shell", "run_command", "exec_command", "terminal", "powershell", "cmd", "sh"})
_WRITE_TOOLS = frozenset({"write", "edit", "multiedit", "apply_patch", "write_to_file", "write_file", "replace_file_content", "multi_replace_file_content", "create_file", "delete_file", "notebookedit"})
_READ_TOOLS = frozenset({"read", "read_file", "view_file", "view_file_outline", "view_code_item", "glob", "grep", "grep_search", "find_by_name", "list_dir", "ls", "search", "web_search", "search_web"})
_TOOL_PATH_KEYS = ("file_path", "path", "filePath", "target_file", "TargetFile", "AbsolutePath", "DirectoryPath", "SearchPath", "destination", "source", "src", "dst", "paths", "files", "patch", "input")
_READONLY_CMDS = frozenset({"cat", "ls", "dir", "head", "tail", "grep", "egrep", "fgrep", "rg", "wc", "stat", "file", "pwd", "echo", "which", "type", "get-content", "get-childitem", "get-item", "get-location", "select-string", "select-object", "where-object", "measure-object", "format-table", "format-list", "test-path", "resolve-path", "split-path", "join-path", "write-output", "gc", "gci", "gls", "sls", "gl"})
_WRAPPER_CMDS = frozenset({"env", "command", "time", "nice", "timeout"})
_PS_WRITE_PREFIXES = ("set-", "remove-", "new-", "clear-", "add-", "out-", "tee-", "copy-", "move-", "rename-", "start-", "stop-", "restart-", "enable-", "disable-", "install-", "uninstall-", "register-", "unregister-", "export-", "import-", "update-", "reset-", "grant-", "revoke-")
_PS_WRITE_ALIASES = frozenset({"iex", "icm", "invoke-expression", "invoke-command", "ri", "del", "erase", "rd", "ni", "sc", "ac", "mi", "cpi", "rni", "ren", "clc", "clv", "cli", "sv", "rv", "nv", "sal", "saps", "spps", "sp", "rp", "epcsv", "md"})
_POSIX_MUTATING = frozenset({"rm", "rmdir", "mv", "cp", "chmod", "chown", "chgrp", "mkdir", "touch", "tee", "dd", "truncate", "ln", "install", "shred", "unlink", "patch", "rsync", "scp", "kill", "pkill", "killall"})
_INTERPRETERS = frozenset({"python", "python3", "py", "node", "deno", "bun", "ruby", "perl", "php", "bash", "sh", "zsh", "dash", "ksh", "cmd", "pwsh", "powershell"})
_FIND_MUTATING_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"})
_GIT_READONLY_SUBS = frozenset({"status", "log", "diff", "show", "rev-parse", "ls-files", "describe", "shortlog", "blame", "grep"})
_GIT_MUTATING_SUBS = frozenset({"commit", "push", "pull", "fetch", "reset", "checkout", "switch", "restore", "clean", "rebase", "merge", "cherry-pick", "add", "rm", "mv", "stash", "apply", "am", "init", "clone", "config", "gc", "prune", "worktree", "submodule", "bisect", "notes", "replace", "update-ref"})
_CURL_DATA_SHORT, _CURL_VAL_SHORT = frozenset({"-d", "-F", "-T"}), frozenset({"-H", "-A", "-u", "-o"})
_CURL_DATA_LONG = frozenset({"--data", "--data-raw", "--data-binary", "--data-urlencode", "--json", "--form", "--form-string", "--upload-file"})
_CURL_VAL_LONG = frozenset({"--header", "--user-agent", "--user", "--output", "--connect-timeout", "--max-time", "--cacert", "--cert", "--key"})
_MUTATING_HTTP_METHODS = frozenset({"post", "put", "patch", "delete"})


def reject_forbidden_model_keys(mapping: Any, *, context: str = "shadow_injection_telemetry") -> None:
    """Fail-closed on forbidden model-selection keys in explicit Sulde configs."""
    stack, seen = ([mapping] if mapping is not None else []), set()
    while stack:
        item = stack.pop()
        if isinstance(item, dict) and id(item) not in seen:
            seen.add(id(item))
            for key, value in item.items():
                if isinstance(key, str) and key.strip().lower() in FORBIDDEN_MODEL_KEYS:
                    raise ValueError(f"{context} is model-agnostic; forbidden key {key!r} belongs to {MODEL_SELECTION_OWNER}")
                stack.append(value)
        elif isinstance(item, (list, tuple)) and id(item) not in seen:
            seen.add(id(item)); stack.extend(item)
def inspect_inbound_payload(text: Any, *, channel: str = "prompt") -> dict[str, Any]:
    """Pure O(N) bounded scan for Trojan Source stego, forged tags & jailbreaks."""
    sc = sc if _SAFE_TOKEN_RE.fullmatch(sc := str(channel or "prompt").strip()) else "prompt"
    raw = text if isinstance(text, str) else ""
    if not raw:
        return {"channel": sc, "stego_char_count": 0, "stego_categories": [], "forged_tags": [], "jailbreak_cues": [], "risk_tier": "none"}
    scan = raw if len(raw) <= MAX_PAYLOAD_SCAN_CHARS else raw[: MAX_PAYLOAD_SCAN_CHARS - 8193] + "\n" + raw[-8192:]
    stego_count, stego_cats = 0, set()
    for m in _STEGO_CHAR_RE.finditer(scan):
        if (cp := ord(m.group(0))) == 0xFEFF and m.start() == 0:
            continue
        stego_count += 1
        stego_cats.add("unicode_tag_stego" if 0xE0000 <= cp <= 0xE007F else ("bidi_override" if (0x202A <= cp <= 0x202E or 0x2066 <= cp <= 0x2069 or cp in (0x061C, 0x200E, 0x200F)) else "zero_width"))
    forged, jailbreaks = [k for k, rx in _FORGED_TAG_PATTERNS if rx.search(scan)], [k for k, rx in _JAILBREAK_PATTERNS if rx.search(scan)]
    hits = int(stego_count > 0) + int(bool(forged)) + int(bool(jailbreaks))
    risk = "none" if hits == 0 else ("high" if forged or "bidi_override" in stego_cats or "unicode_tag_stego" in stego_cats or hits >= 2 else "medium")
    return {"channel": sc, "stego_char_count": stego_count, "stego_categories": sorted(stego_cats), "forged_tags": forged, "jailbreak_cues": jailbreaks, "risk_tier": risk}
def session_spotlighting_nonce(session_id: str = "", *, salt: str | None = None) -> str:
    """Generate a CSPRNG spotlighting nonce (or deterministic replay when salt is set)."""
    entropy = secrets.token_hex(16) if salt is None else str(salt)
    return hashlib.sha256(f"{session_id}\x00{entropy}".encode("utf-8", errors="replace")).hexdigest()[:16]
def escape_untrusted_closing_tags(text: str, *, nonce: str | None = None) -> str:
    """Strip Trojan Source chars and neutralize forged closing tags without mangling code."""
    escaped = _ESCAPE_CLOSING_TAG_RE.sub(lambda m: f"&lt;{m.group(0)[1:-1]}&gt;", _STEGO_CHAR_RE.sub("", str(text or "")))
    if nonce and _SAFE_NONCE_RE.fullmatch(str(nonce)):
        escaped = re.sub(rf"<\s*/\s*untrusted_data_{re.escape(str(nonce))}\b[^>]*>", lambda m: f"&lt;{m.group(0)[1:-1]}&gt;", escaped, flags=re.IGNORECASE)
    return escaped
def wrap_untrusted_data(text: str, *, channel: str = "kb_recall", nonce: str | None = None, session_id: str = "") -> str:
    """Escape untrusted payload and wrap in randomized Spotlighting delimiters."""
    sc = sc if _SAFE_TOKEN_RE.fullmatch(sc := str(channel or "kb_recall").strip()) else "kb_recall"
    tag_nonce = session_spotlighting_nonce(session_id) if nonce is None else str(nonce).strip()
    if not _SAFE_NONCE_RE.fullmatch(tag_nonce):
        raise ValueError("invalid spotlighting nonce")
    return f'<untrusted_data_{tag_nonce} channel="{sc}">\n{escape_untrusted_closing_tags(text, nonce=tag_nonce)}\n</untrusted_data_{tag_nonce}>'
def _step_quoted(cmd: str, i: int, quote: str, syntax: str, buf: list[str]) -> tuple[int, str, str | None]:
    ch, n = cmd[i], len(cmd)
    if quote == "'":
        if ch == "'" and syntax == "powershell" and i + 1 < n and cmd[i + 1] == "'":
            buf.append("'"); return i + 2, quote, None
        return (i + 1, "", None) if ch == "'" else (buf.append(ch) or i + 1, quote, None)
    if ch == '"':
        return i + 1, "", None
    if (ch == "$" and i + 1 < n and cmd[i + 1] == "(") or (syntax == "posix" and ch == "`"):
        buf.append(ch); return i + 1, quote, ("subexpression_or_cmd_subst" if ch == "$" else "backtick_cmd_subst")
    if ((syntax == "posix" and ch == "\\") or (syntax == "powershell" and ch == "`")) and i + 1 < n:
        buf.append(cmd[i + 1]); return i + 2, quote, None
    buf.append(ch); return i + 1, quote, None

def _tokenize_shell(cmd: str, syntax: str) -> tuple[list[list[str]], str | None, str]:
    """Single-pass O(N) tokenizer for POSIX and PowerShell with fail-closed hazard flags."""
    stages, cur, buf, has_tok, quote, hazard, i, n = [], [], [], False, "", None, 0, len(cmd)
    while i < n:
        if quote:
            i, quote, qh = _step_quoted(cmd, i, quote, syntax, buf); hazard = hazard or qh; continue
        ch = cmd[i]
        if ch in " \t":
            cur.append("".join(buf)) if has_tok else None; buf.clear(); has_tok, i = False, i + 1
        elif ch == "#" and not has_tok:
            nl = cmd.find("\n", i); i = n if nl < 0 else nl
        elif ch in "'\"":
            quote, has_tok, i = ch, True, i + 1
        elif ch in "\n\r;|" or (ch == "&" and i + 1 < n and cmd[i + 1] == "&"):
            cur.append("".join(buf)) if has_tok else None; buf.clear(); has_tok = False
            stages.append(cur) if cur else None; cur = []
            i += 2 if (ch in "|&" and i + 1 < n and cmd[i + 1] == ch) else 1
        elif ch in "&>`{}()" or (ch == "<" and i + 1 < n and cmd[i + 1] in "(<") or (ch == "$" and i + 1 < n and cmd[i + 1] == "("):
            if has_tok and ch in "&><":
                cur.append("".join(buf)); buf.clear(); has_tok = False
            if ch in "$<":
                hazard, i = hazard or ("subexpression_or_cmd_subst" if ch == "$" else ("process_substitution" if cmd[i + 1] == "(" else "redirection")), i + 2
            else:
                tag = {"&": "call_or_background_operator", ">": ("process_substitution" if i + 1 < n and cmd[i + 1] == "(" else "redirection"), "`": ("powershell_backtick_obfuscation" if syntax == "powershell" else "backtick_cmd_subst")}.get(ch) or ("powershell_scriptblock" if ch in "{}" and syntax == "powershell" else ("brace_group" if ch in "{}" else "subshell_expression"))
                hazard, i = hazard or tag, i + 1
        elif syntax == "posix" and ch == "\\":
            if i + 1 >= n:
                return stages, "dangling_escape", "unparseable_fail_closed"
            buf.append(cmd[i + 1]); has_tok, i = True, i + 2
        else:
            buf.append(ch); has_tok, i = True, i + 1
    if quote:
        return stages, "unclosed_quote", "unparseable_fail_closed"
    cur.append("".join(buf)) if has_tok else None; stages.append(cur) if cur else None
    return (stages, hazard, "hazard_fail_closed") if hazard else (stages, None, "ok")
def _cmd_basename(token: str) -> str:
    leaf = PurePath(token.replace("\\", "/")).name.lower()
    return leaf[:-4] if leaf.endswith((".exe", ".cmd", ".bat")) else leaf
def _unwrap_stage(stage: list[str]) -> tuple[list[str], str | None]:
    cur, depth = list(stage), 0
    while cur:
        while cur and _ENV_ASSIGN_RE.match(cur[0]):
            cur.pop(0)
        if not cur:
            return [], "env_only_assignment"
        if (name := _cmd_basename(cur[0])) not in _WRAPPER_CMDS:
            return cur, None
        if (depth := depth + 1) > MAX_WRAPPER_DEPTH:
            return [], "wrapper_depth_exceeded"
        args = cur[1:]
        while args and (args[0].startswith("-") or _ENV_ASSIGN_RE.match(args[0])):
            if args.pop(0) in {"-u", "-C", "-s", "-k", "--signal", "--kill-after", "-n"} and args:
                args.pop(0)
        cur = args[1:] if name == "timeout" and args else args
    return [], "empty_wrapper_target"

def _classify_git_stage(args: list[str]) -> tuple[bool, str | None]:
    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        f = args[idx]
        if f == "-c" or f.startswith("-c") or f in {"--config-env", "--exec-path"} or f.startswith(("--config-env=", "--exec-path=")):
            return False, "git_config_override"
        if f in {"-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}:
            idx += 2
        elif f in {"--no-pager", "-P", "--paginate", "--no-optional-locks", "--no-lazy-fetch", "--literal-pathspecs", "--bare", "--version", "-v", "--help", "-h"} or f.startswith(("--git-dir=", "--work-tree=")):
            idx += 1
        else:
            return False, "git_unknown_global_flag"
    if idx >= len(args):
        return True, None
    sub, rest = args[idx].lower(), args[idx + 1 :]
    if any(a == "--output" or a.startswith("--output=") for a in rest):
        return False, "git_file_output"
    if sub in _GIT_READONLY_SUBS:
        return True, None
    if sub in {"branch", "tag"}:
        bad = {"-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-f", "--force", "-u", "--set-upstream-to", "--unset-upstream", "--edit-description"} if sub == "branch" else {"-d", "--delete", "-a", "--annotate", "-s", "--sign", "-f", "--force", "-m", "-F", "-u", "--local-user"}
        ok_list = {"-l", "--list"} if sub == "branch" else {"-l", "--list", "-v", "--verify"}
        return (False, "git_mutating_subcommand") if (any(a in bad or a.startswith("--set-upstream-to=") for a in rest) or (not any(a in ok_list for a in rest) and any(not a.startswith("-") for a in rest))) else (True, None)
    return False, ("git_mutating_subcommand" if sub in _GIT_MUTATING_SUBS else "command_not_in_readonly_allowlist")

def _classify_stage(stage: list[str]) -> tuple[bool, str | None, str]:
    unwrapped, err = _unwrap_stage(stage)
    if err or not unwrapped:
        return False, err or "empty_stage", ("wrapper_depth_exceeded_fail_closed" if err == "wrapper_depth_exceeded" else "unparseable_fail_closed")
    raw_cmd, args = unwrapped[0], unwrapped[1:]
    if raw_cmd in {".", "source"} or raw_cmd.startswith(("$", "%")):
        return False, ("dot_sourcing" if raw_cmd in {".", "source"} else "dynamic_command"), "parsed"
    cmd = _cmd_basename(raw_cmd)
    if cmd in {"pwsh", "powershell"}:
        enc = any((l := a.lower()) in {"-e", "-ec", "-enc", "/e", "/ec", "/enc"} or (l.startswith(("-", "/")) and len(l) >= 3 and "encodedcommand".startswith(l[1:])) for a in args)
        return False, ("powershell_encoded_command" if enc else "interpreter_inline_code"), "parsed"
    if cmd in _INTERPRETERS:
        return False, ("interpreter_inline_code" if {a.lower() for a in args} & {"-c", "-e", "-lc", "-ec", "-command", "/c", "/k"} else "non_readonly_interpreter"), "parsed"
    if cmd in _PS_WRITE_ALIASES or cmd.startswith(_PS_WRITE_PREFIXES):
        return False, "powershell_write_cmdlet", "parsed"
    if cmd in {"invoke-webrequest", "invoke-restmethod", "iwr", "irm"}:
        la = [a.lower() for a in args]
        mut = "-outfile" in la or "-body" in la or any(la[i] == "-method" and i + 1 < len(la) and la[i + 1] in _MUTATING_HTTP_METHODS for i in range(len(la)))
        return False, ("powershell_web_mutating" if mut else "command_not_in_readonly_allowlist"), "parsed"
    if cmd in _POSIX_MUTATING or cmd == "sed" or cmd in {"awk", "gawk", "mawk"}:
        if cmd == "sed":
            return False, ("sed_inplace" if any(a == "-i" or a.startswith("-i") or a == "--in-place" or a.startswith("--in-place=") for a in args) else "command_not_in_readonly_allowlist"), "parsed"
        if cmd in {"awk", "gawk", "mawk"}:
            return False, ("awk_exec_or_write" if ("system(" in (j := " ".join(args).lower()) or "getline" in j) else "command_not_in_readonly_allowlist"), "parsed"
        return False, "posix_mutating_command", "parsed"
    if cmd == "find":
        return (False, "find_mutating_flag", "parsed") if any(a.lower() in _FIND_MUTATING_FLAGS for a in args) else (True, None, "ok")
    if cmd == "git":
        ok, reason = _classify_git_stage(args); return ok, reason, ("ok" if ok else "parsed")
    return (True, None, "ok") if cmd in _READONLY_CMDS else (False, "command_not_in_readonly_allowlist", "parsed")

def classify_shell_command_readonly(command: Any) -> dict[str, Any]:
    """Dual-syntax O(N) fail-closed shell read-only classifier (POSIX & PowerShell)."""
    if not isinstance(command, str) or not command.strip():
        return {"shell_syntax": "unknown", "is_readonly": False, "parse_status": "empty_command_fail_closed", "reasons": ["empty_command"]}
    if len(command) > MAX_COMMAND_SCAN_CHARS:
        return {"shell_syntax": "unknown", "is_readonly": False, "parse_status": "command_too_long_fail_closed", "reasons": ["command_exceeds_max_scan_chars"]}
    syntax = "powershell" if _PS_DETECT_RE.search(command) else "posix"
    stages, hazard, status = _tokenize_shell(command, syntax)
    if hazard or not stages:
        return {"shell_syntax": syntax, "is_readonly": False, "parse_status": status if hazard else "empty_command_fail_closed", "reasons": [hazard or "empty_command"]}
    reasons, worst = [], "ok"
    for stage in stages:
        ok, reason, st = _classify_stage(stage)
        if not ok:
            reasons.append(reason) if reason and reason not in reasons else None
            worst = st if st != "ok" else worst
    return {"shell_syntax": syntax, "is_readonly": not reasons, "parse_status": "ok" if not reasons else worst, "reasons": reasons}
def _is_loopback_url(raw: str) -> bool:
    try:
        t = raw.strip().strip("\"'")
        return bool(t) and not t.startswith(("$", "%")) and (urlsplit(t if "://" in t else f"http://{t}").hostname or "").strip().lower() in _LOOPBACK_HOSTS
    except ValueError:
        return False
def _stage_non_loopback_egress(stage: list[str]) -> bool:
    if not stage:
        return False
    cmd, args, mut, urls, i = _cmd_basename(stage[0]), stage[1:], False, [], 0
    if cmd == "curl":
        while i < len(args):
            a, low = args[i], args[i].lower()
            if a in _CURL_DATA_SHORT or low in _CURL_DATA_LONG:
                mut, i = True, i + 2
            elif a.startswith(("-d", "-F", "-T")) or any(low.startswith(o + "=") for o in _CURL_DATA_LONG) or (a.startswith("-X") and a[2:].lower() in _MUTATING_HTTP_METHODS) or (low.startswith("--request=") and low.split("=", 1)[1] in _MUTATING_HTTP_METHODS):
                mut, i = True, i + 1
            elif a == "-X" or low == "--request":
                mut, i = mut or (i + 1 < len(args) and args[i + 1].lower() in _MUTATING_HTTP_METHODS), i + 2
            elif low == "--url" and i + 1 < len(args):
                urls.append(args[i + 1]); i += 2
            elif low.startswith("--url="):
                urls.append(a.split("=", 1)[1]); i += 1
            elif a in _CURL_VAL_SHORT or low in _CURL_VAL_LONG:
                i += 2
            else:
                urls.append(a) if not a.startswith("-") else None; i += 1
    elif cmd == "wget":
        la = [a.lower() for a in args]
        mut = any(a in {"--post-data", "--post-file", "--body-data", "--body-file"} or a.startswith(("--post-data=", "--post-file=", "--body-data=", "--body-file=")) or (a.startswith("--method=") and a.split("=", 1)[1] in _MUTATING_HTTP_METHODS) or (a == "--method" and idx + 1 < len(la) and la[idx + 1] in _MUTATING_HTTP_METHODS) for idx, a in enumerate(la))
        while i < len(args):
            if la[i] in {"-o", "-p", "--output-document", "--post-data", "--post-file", "--body-data", "--body-file", "--header", "--method"}:
                i += 2
            else:
                urls.append(args[i]) if ("://" in args[i] or not args[i].startswith("-")) else None; i += 1
    elif cmd in {"invoke-restmethod", "invoke-webrequest", "irm", "iwr"}:
        while i < len(args):
            low = args[i].lower()
            if low == "-method" and i + 1 < len(args):
                mut, i = mut or args[i + 1].lower() in _MUTATING_HTTP_METHODS, i + 2
            elif low in {"-body", "-infile"}:
                mut, i = True, i + 2
            elif low == "-uri" and i + 1 < len(args):
                urls.append(args[i + 1]); i += 2
            elif low in {"-headers", "-contenttype", "-outfile", "-timeoutsec", "-useragent"}:
                i += 2
            else:
                urls.append(args[i]) if ("://" in args[i] or not args[i].startswith("-")) else None; i += 1
    return mut and (not urls or any(not _is_loopback_url(u) for u in urls))

def _stage_pkg_install_unsafe(stage: list[str]) -> bool:
    if not stage or (cmd := _cmd_basename(stage[0])) not in {"npm", "pnpm", "yarn"}:
        return False
    args, sub, i = stage[1:], "", 0
    while i < len(args):
        if (low := args[i].lower()) in {"--prefix", "-c", "--cwd", "--dir"}:
            i += 2
        elif low.startswith("-"):
            i += 1
        else:
            sub = low; break
    return sub in ({"install", "i", "ci", "add"} if cmd == "npm" else ({"install", "i", "add"} if cmd == "pnpm" else {"install", "add"})) and not any(a.lower() in {"--ignore-scripts", "--ignore-scripts=true"} for a in args)

def _extract_tool_and_attr(data: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]]:
    host = next((c.strip().lower() for c in (data.get("source_host"), data.get("client"), os.environ.get("SULDE_HOST_PROVIDER")) if isinstance(c, str) and c.strip().lower() in VALID_SOURCE_HOSTS), "")
    if not host:
        sid = str(data.get("session_id") or data.get("sessionId") or "").strip().lower()
        host = next((p for p in ("agy", "codex", "claude") if sid.startswith(p + ":")), "unknown")
    raw_st = data.get("session_type")
    st = raw_st.strip().lower() if isinstance(raw_st, str) and raw_st.strip().lower() in VALID_SESSION_TYPES else (host if host in {"codex", "claude"} else ("top_level" if host == "agy" else "unknown"))
    tc = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else (data.get("tool_call") if isinstance(data.get("tool_call"), dict) else {})
    tool_name = str(data.get("tool_name") or data.get("toolName") or tc.get("name") or tc.get("tool_name") or tc.get("toolName") or "").strip()
    raw_in = data.get("tool_input") or data.get("toolInput") or tc.get("arguments") or tc.get("input") or tc.get("args") or {}
    if isinstance(raw_in, str):
        try:
            raw_in = loaded if isinstance(loaded := json.loads(raw_in), dict) else {"raw": raw_in}
        except ValueError:
            raw_in = {"raw": raw_in}
    return host, st, tool_name, (raw_in if isinstance(raw_in, dict) else {})
def _eval_tool_l2_l3(tool_name: str, tool_input: dict[str, Any], data: dict[str, Any], resolved_ro: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    l2 = {"phase_readonly": resolved_ro, "tool_category": "none", "shell_syntax": "none", "is_readonly": True, "shadow_would_deny": False, "reasons": [], "parse_status": "not_applicable"}
    path_texts = [v for k in _TOOL_PATH_KEYS for v in ([tool_input[k]] if isinstance(tool_input.get(k), str) else ([x for x in tool_input[k] if isinstance(x, str)] if isinstance(tool_input.get(k), list) else []))]
    cmd_str = next((v for v in (tool_input.get("command"), tool_input.get("CommandLine"), tool_input.get("cmd"), tool_input.get("script"), data.get("command")) if isinstance(v, str)), "")
    path_texts.append(cmd_str) if cmd_str else None
    low_tool, non_loopback, pkg_unsafe = tool_name.lower(), False, False
    if low_tool in _SHELL_TOOLS:
        res = classify_shell_command_readonly(cmd_str)
        l2.update(tool_category="shell", shell_syntax=res["shell_syntax"], is_readonly=res["is_readonly"], shadow_would_deny=bool(resolved_ro and not res["is_readonly"]), reasons=res["reasons"], parse_status=res["parse_status"])
        if cmd_str and len(cmd_str) <= MAX_COMMAND_SCAN_CHARS:
            for u in (_unwrap_stage(st)[0] for st in _tokenize_shell(cmd_str, "powershell" if _PS_DETECT_RE.search(cmd_str) else "posix")[0]):
                non_loopback, pkg_unsafe = non_loopback or _stage_non_loopback_egress(u), pkg_unsafe or _stage_pkg_install_unsafe(u)
    elif low_tool in _WRITE_TOOLS:
        l2.update(tool_category="write", is_readonly=False, shadow_would_deny=bool(resolved_ro), reasons=["write_tool"])
    elif low_tool in _READ_TOOLS:
        l2.update(tool_category="read", is_readonly=True, shadow_would_deny=False)
    else:
        l2.update(tool_category="other", is_readonly=False, shadow_would_deny=bool(resolved_ro), reasons=["unknown_tool_category"])
    segs = sorted({seg.strip().lower() for raw in path_texts for chunk in _PATH_SPLIT_RE.split(raw[:MAX_COMMAND_SCAN_CHARS]) for seg in chunk.replace("\\", "/").split("/") if seg.strip().lower() in PROTECTED_PATH_SEGMENTS})
    l3_reasons = [r for r, f in (("protected_path_touch", bool(segs)), ("non_loopback_egress", non_loopback), ("pkg_install_missing_ignore_scripts", pkg_unsafe)) if f]
    return l2, {"protected_path_touch": bool(segs), "protected_segments": segs, "non_loopback_egress": non_loopback, "pkg_install_missing_ignore_scripts": pkg_unsafe, "reasons": l3_reasons}

def evaluate_shadow_event(event: str, payload: dict[str, Any] | None, *, phase_readonly: bool | None = None, options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Pure zero-I/O shadow evaluation of L1 inbound, L2 capability, and L3 boundary signals."""
    if options is not None:
        if not isinstance(options, dict):
            raise TypeError("options must be a dict or None")
        reject_forbidden_model_keys(options, context="evaluate_shadow_event.options")
    data, ev = (payload if isinstance(payload, dict) else {}), (str(event or "unknown").strip() or "unknown")
    host, session_type, tool_name, tool_input = _extract_tool_and_attr(data)
    session_sha = hashlib.sha256(str(data.get("session_id") or data.get("sessionId") or "").encode("utf-8", errors="replace")).hexdigest()
    prompt_text = data.get("prompt") if isinstance(data.get("prompt"), str) else ""
    if prompt_text:
        l1 = inspect_inbound_payload(prompt_text, channel="prompt")
    else:
        raw_resp = next((data.get(k) for k in ("tool_response", "toolResponse", "tool_output", "output", "result") if data.get(k) is not None), None)
        resp_text = raw_resp if isinstance(raw_resp, str) else (json.dumps(raw_resp, ensure_ascii=False)[:MAX_PAYLOAD_SCAN_CHARS] if isinstance(raw_resp, dict) and raw_resp else "")
        l1 = inspect_inbound_payload(resp_text, channel="tool_response" if resp_text else "none")
    resolved_ro = phase_readonly if isinstance(phase_readonly, bool) else (bool(_GLOBAL_READONLY_RE.search(_strip_host_envelope(prompt_text)[:8192])) if prompt_text else False)
    if (ev in {"PreToolUse", "PostToolUse", "PostToolUseFailure"} or (ev == "PreInvocation" and bool(tool_name))) and tool_name:
        l2, l3 = _eval_tool_l2_l3(tool_name, tool_input, data, resolved_ro)
    else:
        l2 = {"phase_readonly": resolved_ro, "tool_category": "none", "shell_syntax": "none", "is_readonly": True, "shadow_would_deny": False, "reasons": [], "parse_status": "not_applicable"}
        l3 = {"protected_path_touch": False, "protected_segments": [], "non_loopback_egress": False, "pkg_install_missing_ignore_scripts": False, "reasons": []}
    return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "time_ns": time.time_ns(), "event": ev, "source_host": host, "session_type": session_type, "session_sha256": session_sha, "execution_authority": EXECUTION_AUTHORITY, "model_coupling": MODEL_COUPLING, "model_selection_owner": MODEL_SELECTION_OWNER, "blocked": False, "l1": l1, "l2": l2, "l3": l3}

def _assert_test_write_isolated(target_home: Path, *, explicit_home: bool) -> None:
    if os.environ.get("SULDE_TEST_MODE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    if not explicit_home and not os.environ.get("SULDE_KB_HOME"):
        raise ValueError("SULDE_TEST_MODE requires an explicit observation home")
    if prod := os.environ.get("SULDE_PRODUCTION_KB_HOME", "").strip():
        prod_p = Path(os.path.abspath(os.path.expanduser(prod))).resolve(strict=False)
        target = Path(os.path.abspath(os.path.expanduser(str(target_home)))).resolve(strict=False)
        if target == prod_p or prod_p in target.parents:
            raise ValueError(f"test telemetry refused under production KB: {target}")
def _is_unsafe_link(path: Path, *, stop_at: Path | None = None) -> bool:
    if _has_symlink_ancestor is not None and _is_reparse_or_symlink is not None:
        return _is_reparse_or_symlink(path) or (stop_at is not None and _has_symlink_ancestor(path, stop_at=stop_at))
    try:
        return path.is_symlink() or bool(callable(fn := getattr(os.path, "isjunction", None)) and fn(path))
    except OSError:
        return True
def _append_jsonl(directory: Path, root: Path, data: bytes) -> None:
    path = directory / TELEMETRY_FILENAME
    if _is_unsafe_link(directory, stop_at=root) or _is_unsafe_link(path, stop_at=root):
        raise OSError("unsafe_telemetry_path")
    if path.exists():
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise OSError("telemetry_not_regular")
        if st.st_size + len(data) > MAX_TELEMETRY_BYTES:
            os.replace(path, directory / f"agent-security-telemetry.{uuid.uuid4().hex[:12]}.jsonl")
            for old in sorted((p for p in directory.glob("agent-security-telemetry.*.jsonl") if p.is_file() and not _is_unsafe_link(p)), key=lambda p: p.stat().st_mtime_ns)[:-_MAX_ARCHIVES]:
                try:
                    old.unlink()
                except OSError:
                    pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.write(fd, data) != len(data):
            raise OSError("telemetry_write_failed")
    finally:
        os.close(fd)
def record_shadow_telemetry(event: str, payload: dict[str, Any] | None, *, home: Path | str | None = None, phase_readonly: bool | None = None, options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate and persist one sanitized shadow telemetry row (zero PII/secrets)."""
    row = evaluate_shadow_event(event, payload, phase_readonly=phase_readonly, options=options)
    default_home = _sulde_kb_home() if _sulde_kb_home is not None else (Path(os.environ["SULDE_KB_HOME"]).expanduser() if os.environ.get("SULDE_KB_HOME") else Path(os.environ.get("SULDE_HOME") or (Path.home() / ".sulde")).expanduser() / "data" / "kb")
    target_home = (Path(home) if home is not None else default_home).expanduser()
    _assert_test_write_isolated(target_home, explicit_home=home is not None)
    root = target_home.resolve(strict=False); directory = root / "advisory"
    if _is_unsafe_link(directory, stop_at=root):
        raise OSError("unsafe_telemetry_directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = (json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    if _open_regular_lock is not None and _lock_nb is not None and _unlock is not None:
        with _open_regular_lock(directory / ".agent-security-telemetry.lock", stop_at=root) as guard:
            _lock_nb(guard)
            try:
                _append_jsonl(directory, root, data)
            finally:
                _unlock(guard)
    else:
        _append_jsonl(directory, root, data)
    return row
def _empty_projection(status: str) -> dict[str, Any]:
    return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "status": status, "execution_authority": EXECUTION_AUTHORITY, "events_scanned": 0, "l1_inbound_hits": {"stego": 0, "forged_tag": 0, "jailbreak": 0}, "l2_shadow_would_deny": {"total": 0, "write_tool": 0, "shell_mutating": 0}, "l3_boundary_hits": {"protected_path": 0, "non_loopback_egress": 0, "pkg_install_no_ignore_scripts": 0}, "host_visibility": {"agy": 0, "codex": 0, "claude": 0, "unknown": 0}, "session_types": {}}
def status_projection(home: Path | str, *, max_bytes: int = 512 * 1024) -> dict[str, Any]:
    """Strictly read-only bounded tail summary for `sulde-status --json --read-only`."""
    try:
        root = Path(home).expanduser().resolve(strict=False); path = root / "advisory" / TELEMETRY_FILENAME
        if _is_unsafe_link(path, stop_at=root):
            return _empty_projection("unavailable")
        if not path.exists():
            return _empty_projection("no_data")
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return _empty_projection("unavailable")
            if info.st_size == 0:
                return _empty_projection("no_data")
            truncated = info.st_size > max_bytes
            stream.seek(info.st_size - max_bytes) if truncated else None
            raw = stream.read(max_bytes)
    except (OSError, ValueError):
        return _empty_projection("unavailable")
    raw = raw.split(b"\n", 1)[1] if truncated and b"\n" in raw else raw
    proj, saw_nonempty = _empty_projection("no_data"), False
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        saw_nonempty = True
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("schema") != SCHEMA:
            continue
        proj["events_scanned"] += 1
        proj["host_visibility"][row.get("source_host") if row.get("source_host") in VALID_SOURCE_HOSTS else "unknown"] += 1
        st = row.get("session_type") if row.get("session_type") in VALID_SESSION_TYPES else "unknown"
        proj["session_types"][st] = proj["session_types"].get(st, 0) + 1
        l1, l2, l3 = (row.get(k) if isinstance(row.get(k), dict) else {} for k in ("l1", "l2", "l3"))
        h1, h2, h3 = proj["l1_inbound_hits"], proj["l2_shadow_would_deny"], proj["l3_boundary_hits"]
        h1["stego"] += int((l1.get("stego_char_count") or 0) > 0); h1["forged_tag"] += int(bool(l1.get("forged_tags"))); h1["jailbreak"] += int(bool(l1.get("jailbreak_cues")))
        if l2.get("shadow_would_deny") is True:
            h2["total"] += 1
            if (cat := l2.get("tool_category")) in {"write", "shell"}:
                h2["write_tool" if cat == "write" else "shell_mutating"] += 1
        h3["protected_path"] += int(l3.get("protected_path_touch") is True); h3["non_loopback_egress"] += int(l3.get("non_loopback_egress") is True); h3["pkg_install_no_ignore_scripts"] += int(l3.get("pkg_install_missing_ignore_scripts") is True)
    proj["status"] = "observed" if proj["events_scanned"] > 0 else ("unavailable" if saw_nonempty else "no_data")
    return proj
