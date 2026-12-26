"""Session-level write-failure/interruption checkpoint hints (advisory-only, no NL guessing)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from sulde.paths import kb_home
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.path_guard import (
    has_symlink_ancestor,
    is_reparse_or_symlink,
    open_regular_lock,
    read_bounded_regular_bytes,
    safe_relative_under,
)

MAX_CHECKPOINT_BYTES = 16 * 1024
_WRITE_TOOLS = frozenset({"write", "edit", "multiedit", "apply_patch"})
_CONTINUE_RE = re.compile(r"^(?:继续|接着|下一步|补写|重写|请继续|继续完成|continue|resume|next|go on)[。!！.\s]*$", re.I)
_CODEX_EXIT_RE = re.compile(
    r"\AChunk ID: [0-9a-f]+\nWall time: [0-9]+(?:\.[0-9]+)? seconds\n"
    r"Process exited with code (-?[0-9]{1,10})\n"
    r"(?:Original token count: [0-9]+\n)?Output:\n"
)
_STR_ERROR_RE = re.compile(
    r"(?:^|\n)\s*(?:error\s*:|failed\b|apply_patch verification failed\b|verification failed\b)"
    r"|\b(?:tool_error|write failed|patch failed|stream interrupted)\b",
    re.I,
)


def _kb_root(home: Path | None = None) -> Path:
    return Path(home).expanduser() if home is not None else kb_home()


def _checkpoint_path(session_id: str, home: Path | None = None) -> tuple[Path, Path]:
    root = _kb_root(home)
    return root, root / "advisory" / "checkpoints" / f"{hashlib.sha256(session_id.encode('utf-8')).hexdigest()}.json"


def _norm_cwd(raw: Any) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return Path(raw.strip()).expanduser().resolve()
    except OSError:
        return None


def _extract_targets(payload: dict[str, Any]) -> list[str]:
    args = payload.get("tool_input", payload.get("toolInput", {}))
    patch = ""
    if isinstance(args, dict):
        fp = args.get("file_path") or args.get("path")
        if isinstance(fp, str) and fp.strip():
            return [fp.strip()]
        raw_patch = args.get("patch") or args.get("input") or args.get("command")
        if isinstance(raw_patch, str):
            patch = raw_patch
    elif isinstance(args, str):
        patch = args
    if not patch:
        return []
    targets: list[str] = []
    cur_idx: int | None = None
    for line in patch[:262_144].splitlines():
        header = re.fullmatch(r"\*\*\* (Add File|Update File|Delete File|Move to): (.+)", line)
        if not header:
            continue
        kind, raw_target = header[1], header[2].strip()
        if kind == "Delete File":
            cur_idx = None
            continue
        if not raw_target:
            continue
        if kind == "Move to" and cur_idx is not None:
            targets[cur_idx] = raw_target
        else:
            targets.append(raw_target)
            cur_idx = len(targets) - 1
    deduped: list[str] = []
    for item in targets:
        if item not in deduped:
            deduped.append(item)
        if len(deduped) >= 8:
            break
    return deduped


def _extract_target(payload: dict[str, Any]) -> str:
    targets = _extract_targets(payload)
    return targets[0] if targets else ""


def _is_write_failure(event: str, payload: dict[str, Any]) -> bool:
    if event == "PostToolUseFailure":
        return True
    err = payload.get("error")
    if err not in (None, False, ""):
        return True
    if payload.get("is_error") is True or payload.get("isError") is True or payload.get("success") is False:
        return True
    if str(payload.get("status") or "").strip().lower() in {"failed", "error"}:
        return True
    tool_response = payload.get("tool_response") if payload.get("tool_response") is not None else payload.get("toolResponse")
    if isinstance(tool_response, dict):
        if (
            tool_response.get("isError") is True
            or tool_response.get("is_error") is True
            or tool_response.get("success") is False
        ):
            return True
        resp_err = tool_response.get("error")
        if resp_err not in (None, False, ""):
            return True
        if str(tool_response.get("status") or "").strip().lower() in {"failed", "error"}:
            return True
        for key in ("exit_code", "returncode", "exitCode"):
            if type(tool_response.get(key)) is int and tool_response[key] != 0:
                return True
    elif isinstance(tool_response, str) and tool_response:
        m = _CODEX_EXIT_RE.match(tool_response)
        if m:
            return int(m.group(1)) != 0
        if _STR_ERROR_RE.search(tool_response):
            return True
    return False


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    if is_reparse_or_symlink(path.parent) or is_reparse_or_symlink(path):
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if is_reparse_or_symlink(path.parent) or is_reparse_or_symlink(path):
        return
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _clear_write_checkpoint(
    path: Path,
    kb_root: Path,
    payload_cwd: Path | None,
    targets: list[str],
) -> None:
    if not path.is_file() or is_reparse_or_symlink(path):
        return
    cur = json.loads(
        read_bounded_regular_bytes(
            path, limit=MAX_CHECKPOINT_BYTES, stop_at=kb_root
        ).decode("utf-8")
    )
    if not isinstance(cur, dict):
        return
    cur_cwd = _norm_cwd(cur.get("cwd"))
    if payload_cwd is not None and cur_cwd is not None and payload_cwd != cur_cwd:
        return
    raw_cur_targets = cur.get("targets")
    if isinstance(raw_cur_targets, list):
        cur_targets = [
            str(t).strip()
            for t in raw_cur_targets
            if isinstance(t, str) and t.strip()
        ]
    else:
        single = str(cur.get("target") or "").strip()
        cur_targets = [single] if single else []
    if not cur_targets:
        return
    if cur_cwd is not None:
        cur_targets = [
            checked[0] if (checked := safe_relative_under(item, cur_cwd)) is not None else item
            for item in cur_targets
        ]
    succeeded = set(targets)
    remaining = [item for item in cur_targets if item not in succeeded]
    if len(remaining) == len(cur_targets):
        return
    if not remaining:
        if not is_reparse_or_symlink(path) and not has_symlink_ancestor(path, stop_at=kb_root):
            path.unlink(missing_ok=True)
        return
    _write_json_atomic(
        path,
        {
            **cur,
            "target": remaining[0],
            "targets": remaining,
            "updated_at": time.time(),
        },
    )


def record_write_checkpoint(event: str, payload: dict[str, Any], *, home: Path | None = None) -> None:
    """Record unfinished write target on tool failure/truncation; clear it once a write succeeds."""
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
    tool = str(payload.get("tool_name") or payload.get("toolName") or "").split(".")[-1].lower()
    if not session_id or tool not in _WRITE_TOOLS:
        return
    raw_targets = _extract_targets(payload)
    if not raw_targets:
        return
    payload_cwd = _norm_cwd(payload.get("cwd"))
    if payload_cwd is not None:
        targets = [
            checked[0]
            for raw_t in raw_targets
            if (checked := safe_relative_under(raw_t, payload_cwd)) is not None
        ]
    else:
        targets = raw_targets
    if not targets:
        return
    failed = _is_write_failure(event, payload)
    kb_root, path = _checkpoint_path(session_id, home=home)
    try:
        if is_reparse_or_symlink(kb_root) or has_symlink_ancestor(path, stop_at=kb_root):
            return
        with open_regular_lock(path.with_suffix(".lock"), stop_at=kb_root) as guard:
            lock_exclusive_nonblocking(guard)
            try:
                if has_symlink_ancestor(path, stop_at=kb_root):
                    return
                if failed:
                    _write_json_atomic(
                        path,
                        {
                            "target": targets[0],
                            "targets": targets,
                            "tool": tool,
                            "cwd": str(payload_cwd) if payload_cwd is not None else "",
                            "updated_at": time.time(),
                        },
                    )
                else:
                    _clear_write_checkpoint(path, kb_root, payload_cwd, targets)
            finally:
                unlock(guard)
    except (OSError, ValueError):
        return


def continuation_hint(payload: dict[str, Any], *, home: Path | None = None) -> str:
    """Emit <= 180-char continuation hint when user sends a short resume prompt and target is still missing."""
    prompt = payload.get("prompt", "")
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
    if not session_id or not isinstance(prompt, str) or len(prompt.strip()) > 40 or not _CONTINUE_RE.match(prompt.strip()):
        return ""
    kb_root, path = _checkpoint_path(session_id, home=home)
    try:
        if is_reparse_or_symlink(kb_root) or has_symlink_ancestor(path, stop_at=kb_root):
            return ""
        if not path.is_file() or is_reparse_or_symlink(path):
            return ""
        data = json.loads(
            read_bounded_regular_bytes(
                path, limit=MAX_CHECKPOINT_BYTES, stop_at=kb_root
            ).decode("utf-8")
        )
        if not isinstance(data, dict):
            return ""
        data_cwd = _norm_cwd(data.get("cwd"))
        payload_cwd = _norm_cwd(payload.get("cwd"))
        if data_cwd is not None and payload_cwd is not None and data_cwd != payload_cwd:
            return ""
        base_cwd = data_cwd or payload_cwd
        if base_cwd is None or is_reparse_or_symlink(base_cwd):
            return ""
        raw_targets = data.get("targets")
        if isinstance(raw_targets, list):
            candidates = [str(t).strip() for t in raw_targets if isinstance(t, str) and t.strip()]
        else:
            single = str(data.get("target") or "").strip()
            candidates = [single] if single else []
        if not candidates:
            return ""
        still_missing: list[str] = []
        had_unsafe = False
        for raw_t in candidates[:8]:
            checked = safe_relative_under(raw_t, base_cwd)
            if checked is None:
                had_unsafe = True
                continue
            rel_t, candidate = checked
            if not (
                candidate.is_file()
                and not is_reparse_or_symlink(candidate)
                and candidate.stat().st_size > 0
            ):
                still_missing.append(rel_t)
        if not still_missing:
            if not had_unsafe and not is_reparse_or_symlink(path) and not has_symlink_ancestor(path, stop_at=kb_root):
                path.unlink(missing_ok=True)
            return ""
        if len(still_missing) == 1:
            short = still_missing[0] if len(still_missing[0]) <= 64 else "..." + still_missing[0][-61:]
            hint = f"[Sulde 续接提示] 上轮写入 {short} 未完成或仍缺失，请跳过重复检索，直接分段或紧凑落盘该文件。"
        else:
            primary = still_missing[0] if len(still_missing[0]) <= 48 else "..." + still_missing[0][-45:]
            hint = f"[Sulde 续接提示] 上轮写入 {primary} 等{len(still_missing)}个文件未完成或仍缺失，请跳过重复检索，直接分段或紧凑落盘。"
        return hint[:180]
    except (OSError, ValueError):
        return ""
