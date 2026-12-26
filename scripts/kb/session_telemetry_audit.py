#!/usr/bin/env python3
"""Cross-platform, strictly read-only multi-session telemetry audit CLI for Sulde."""

from __future__ import annotations

import argparse, importlib.util, json, os, re, sqlite3, stat, sys, time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

SCHEMA_VERSION, EMPTY_PROMPT_SHA = "sulde-session-telemetry-audit-v1", "e3b0c44298fc1c14"
HOOK_STATE_CAP, HOOK_STATE_TTL_DAYS, FILE_ATTR_REPARSE = 128, 7, 0x0400
MAX_WALK_DEPTH, MAX_WALK_FILES, MAX_READ_BYTES, HEAD_SLICE_BYTES = 6, 2000, 2 * 1024 * 1024, 512 * 1024
FORBIDDEN_VETO_KEYS = frozenset({"permissionDecision", "permissionDecisionReason", "updatedInput", "continue", "stopReason"})
RAW_PROMPT_KEYS = frozenset({"prompt", "lastUserInput", "raw_prompt", "user_prompt", "message_text"})
VALID_SOURCE_HOSTS = frozenset({"agy", "codex", "claude", "unknown"})
VALID_SESSION_TYPES = frozenset({"top_level", "invoke_subagent", "swarm_worker", "codex", "claude", "unknown"})
TAG_MARKERS = {"triage": ("[Sulde 问题定性分诊",), "diagnosis": ("[Sulde 主动诊断",), "reuse": ("[Sulde 主动复用辅助",), "advisory_v1": ("[Sulde 主动确认协议", "[Sulde advisory-v1]"), "goal_align": ("[Sulde 目标对齐",), "post_hint": ("[Sulde 问题提示",)}
AGY_HOOK_RE = re.compile(r"injected by a (SessionStart|PreInvocation|PostInvocation|Stop|UserPromptSubmit) hook:", re.I)
READONLY_RE = re.compile(r"只读|不要修改|不要改|不修改|仅分析|只分析|read[- ]?only|do not edit|don't edit|no edits?", re.I)
_FB_RO_LOCK_RE = re.compile(r"(?:(?:不要|不需要|别|禁止|严禁|不得|切勿|无需|不用)(?:去|再)?(?:修改|改动|改写|改|编辑|写入|写|创建|删除|触碰|动)(?:任何|现有|当前)?(?:代码|源码|源文件|文件|业务代码|仓库文件|项目文件)|零修改|零改动|零写入|只分析不改|只看不改|仅分析不修改|仅审查不修改|不改代码|不改文件|严格只读|(?:请|帮我|先|仅|只)?(?:做|进行|执行)?(?:一下|一次|一份)?(?:严格|纯)?只读(?:审计|审查|核验|复核|核对|检查|分析|排查|排障|调研|探索|评估|巡检|验证|对比|查看)|\b(?:strictly\s+)?read[- ]?only\s+(?:audit|review|check|analysis|inspection|mode|probe|task|verification)\b|\b(?:audit|review)[- ]?only\b|\bno\s+(?:edits?|code\s+changes?|writes?)\b|\b(?:do\s+not|don't|never)\s+(?:edit|modify|write)\s+(?:any\s+)?(?:code|files?|workspace|repo(?:sitory)?)\b)", re.I)
_FB_NEG_RE = re.compile(r"(?:(?:不要|别|禁止|严禁|不得|无需|不用|切勿|没有|未)(?:去|再)?(?:修改|改动|改|编辑|写入|动|修复|重构|删除|更新|创建|新增|添加|触碰)(?:任何)?(?:代码|文件|配置|分支|线上|生产|主干|插件|main|dev)?|(?:修复|改造|重构|升级|改进|优化|迁移|开发)(?:方案|建议|计划|路线图|评估|报告|结论|风险|影响|对比|清单)|(?:代码|源码)(?:审查|审计|走查|分析|阅读|质量|结构|逻辑)|(?:实现|设计)(?:原理|逻辑|方式|细节|机制|现状|路径)|\b(?:do\s+not|don't|without|never|avoid)\s+(?:edit|modify|change|write|fix|refactor|delete|update|patch)\w*\b|\bcode\s+(?:review|audit|analysis)\b|\b(?:fix|refactor|upgrade)\s+(?:plan|proposal|roadmap|report|review)\b)", re.I)
_FB_MUT_RE = re.compile(r"(?:修复|修改|改动|改一下|改写|编辑|编写|重写|写入|实现|重构|新增|添加|补充|补全|创建|新建|删除|移除|替换|升级|迁移|拆分|合并|补齐|接入|集成|改造|开发|\b(?:fix|implement|refactor|edit|write|create|add|modify|update|patch|change|replace|delete|remove|migrate|wire|build)\w*\b)", re.I)
CUE_TRIAGE_RE = re.compile(r"problem-triage\.md|问题定性|问题归类|7\s*类|七类|滚动发版|跨服务协议|可观测性|contract_drift|observability_blindspot|consistency_resilience|platform_delivery", re.I)
CUE_DIAG_RE = re.compile(r"engineering_query|engineering_entry\.py|diagnostic_chain", re.I)
CUE_ADVISORY_RE = re.compile(r"ask_question|授权|确认|boundary|只读|read-only", re.I)
READ_TOOL_RE = re.compile(r"\b(?:read_file|view_file|grep_search|find_by_name|Read|Grep|Glob)\b")
EDIT_TOOL_RE = re.compile(r"\b(?:edit_file|write_file|replace_file_content|Edit|Write|apply_patch)\b")
HOME_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]+Users[\\/]+[^\\/\"'\s<>]+|/(?:Users|home)/[^/\"'\s<>]+)")
SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"), re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{12,}", re.I), re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), re.compile(r"(?i)(?:api[_-]?key|access[_-]?token|secret|password|passwd)\s*[:=]\s*['\"]?[^\s'\",;]{6,}"),
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-.\s]?)?1[3-9]\d{9}(?!\d)|(?<!\d)(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
WORKSPACE_HINT_RE = re.compile(r"(?:(?:Active Workspaces?:\s*-\s*|Command Working Directory:\s*)([^\r\n]+)|[A-Za-z]:[\\/]+(?:GitHub|Projects|code|work)[\\/]+([^\\/\"'\s\],;]+)|/(?:GitHub|Projects|code|work)/([^/\"'\s\],;]+))")


def _load_prompt_noise_readonly():
    cached = sys.modules.get("_sulde_audit_prompt_noise")
    if cached is not None:
        fn = getattr(cached, "is_readonly_or_audit_prompt", None)
        if callable(fn):
            return fn
    parents = Path(__file__).resolve().parents
    if len(parents) < 3:
        return None
    mod_path = parents[2] / "hooks" / "lib" / "prompt_noise.py"
    if not mod_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_sulde_audit_prompt_noise", mod_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_sulde_audit_prompt_noise"] = mod
        spec.loader.exec_module(mod)
        fn = getattr(mod, "is_readonly_or_audit_prompt", None)
        return fn if callable(fn) else None
    except (ImportError, OSError, ValueError, TypeError):
        sys.modules.pop("_sulde_audit_prompt_noise", None)
        return None


_PROMPT_NOISE_READONLY = _load_prompt_noise_readonly()


def _load_sibling_mod(name: str):
    mod_name = f"_sulde_audit_{name}"
    if (cached := sys.modules.get(mod_name)) is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, Path(__file__).resolve().with_name(f"{name}.py"))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except (ImportError, OSError, ValueError, TypeError):
        sys.modules.pop(mod_name, None)
        return None
    return mod


try:
    import telemetry_boundary as _TELEMETRY_BOUNDARY  # type: ignore[import-not-found]
except ImportError:
    _TELEMETRY_BOUNDARY = _load_sibling_mod("telemetry_boundary")
try:
    import event_observer_fmt as _EVENT_OBSERVER_FMT  # type: ignore[import-not-found]
except ImportError:
    _EVENT_OBSERVER_FMT = _load_sibling_mod("event_observer_fmt")


def _is_readonly_prompt(text: str) -> bool:
    if _PROMPT_NOISE_READONLY is not None:
        return bool(_PROMPT_NOISE_READONLY(text))
    s = str(text or "").strip()[:8192]
    if not s or _FB_RO_LOCK_RE.search(s):
        return True
    return not bool(_FB_MUT_RE.search(_FB_NEG_RE.sub(" ", s)))


def redact_text(text: str) -> str:
    out = HOME_PATH_RE.sub("<HOME>", str(text))
    for pat in SECRET_PATTERNS:
        out = pat.sub("<REDACTED_SECRET>", out)
    return PHONE_RE.sub("<REDACTED_PHONE>", EMAIL_RE.sub("<REDACTED_EMAIL>", out))


def sanitize_project_label(raw: str) -> str:
    cleaned = redact_text(str(raw or "")).strip().rstrip("/\\")
    parts = [p for p in re.split(r"[\\/]+", cleaned) if p and p not in (".", "..", "<HOME>")]
    if not parts:
        return "home" if "<HOME>" in cleaned else "unknown"
    label = parts[-3] if (len(parts) >= 3 and parts[-2] == ".worktrees") else parts[-1]
    label = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._-]", "_", label)[:36].strip("_")
    return label or "unknown"


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        return {redact_text(str(k)): redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    return obj


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        is_junc = getattr(os.path, "isjunction", None)
        if path.is_symlink() or (callable(is_junc) and is_junc(path)):
            return True
        st = os.lstat(path)
        return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTR_REPARSE) or stat.S_ISLNK(st.st_mode)
    except OSError:
        return True


def _safe_read_head_tail(path: Path, max_bytes: int = MAX_READ_BYTES, extra_slices: tuple[tuple[int, int], ...] = ()) -> bytes | None:
    if _is_reparse_or_symlink(path):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size <= max_bytes:
            return os.read(fd, st.st_size)
        chunks = [os.read(fd, HEAD_SLICE_BYTES)]
        for off, length in extra_slices:
            if off < st.st_size:
                os.lseek(fd, off, os.SEEK_SET)
                chunks.append(os.read(fd, min(length, st.st_size - off)))
        tail_len = max(max_bytes - HEAD_SLICE_BYTES, 1)
        os.lseek(fd, max(st.st_size - tail_len, HEAD_SLICE_BYTES), os.SEEK_SET)
        chunks.append(os.read(fd, tail_len))
        return b"\n".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _iter_jsonl(path: Path, max_bytes: int = MAX_READ_BYTES, extra_slices: tuple[tuple[int, int], ...] = ()) -> Iterator[dict[str, Any]]:
    raw = _safe_read_head_tail(path, max_bytes=max_bytes, extra_slices=extra_slices)
    if not raw:
        return
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            yield rec


def _safe_read_json(path: Path, max_bytes: int = 262_144) -> Any | None:
    raw = _safe_read_head_tail(path, max_bytes=max_bytes)
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None


def _iter_files_bounded(root: Path | None, suffix: str, max_depth: int = MAX_WALK_DEPTH, max_files: int = MAX_WALK_FILES) -> list[Path]:
    if root is None or not root.exists() or _is_reparse_or_symlink(root):
        return []
    found, stack = [], [(root, 0)]
    while stack and len(found) < max_files:
        cur, depth = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for ent in entries:
            if len(found) >= max_files:
                break
            p = Path(ent.path)
            if _is_reparse_or_symlink(p):
                continue
            if ent.is_dir(follow_symlinks=False) and depth < max_depth:
                stack.append((p, depth + 1))
            elif ent.is_file(follow_symlinks=False) and p.name.endswith(suffix):
                found.append(p)
    return found


def _parse_ts(val: Any) -> float | None:
    if isinstance(val, (int, float)):
        num = float(val)
        return num / 1e9 if num > 1e14 else (num / 1e3 if num > 1e11 else num)
    if isinstance(val, str) and val.strip():
        try:
            return datetime.fromisoformat(val.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _stats(values: list[int | float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": 0.0, "median": 0.0, "p95": 0.0, "max": 0}
    s = sorted(values)
    n = len(s)
    mid = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0
    p95 = s[min(n - 1, max(0, int((n - 1) * 0.95)))]
    return {"count": n, "mean": round(sum(s) / n, 1), "median": round(float(mid), 1), "p95": round(float(p95), 1), "max": s[-1]}


def _classify_tags(text: str) -> set[str]:
    return {name for name, needles in TAG_MARKERS.items() if any(n in text for n in needles)}


def _stringify(val: Any, limit: int = 4000) -> str:
    if isinstance(val, str):
        return val[:limit]
    if isinstance(val, list):
        return " ".join(_stringify(x, limit) for x in val[:16])[:limit]
    return str(val.get("text") or val.get("content") or val.get("name") or "")[:limit] if isinstance(val, dict) else ""


def _recent_mtime(path: Path, cutoff_ts: float) -> float | None:
    try:
        mt = path.stat().st_mtime
        return mt if mt >= cutoff_ts else None
    except OSError:
        return None


def _new_session(host: str, stype: str, conv_id: str, project: str, mtime: float) -> dict[str, Any]:
    return {"host": host, "session_type": stype, "conv_prefix": re.sub(r"[^A-Za-z0-9_-]", "", conv_id)[:8] or "unknown", "project": sanitize_project_label(project), "mtime": round(mtime, 1), "hooks": Counter(), "pre_chars": [], "triage_triggers": 0, "same_turn_repeats": 0, "repeat_by_tag": {}, "compact_anchor_bounces": 0, "readonly_reuse_fp": 0, "injected_tags": set(), "adhered_tags": set(), "subagent_blindspot": False, "sidechain_events": 0}


def _record_pre(text: str, s: dict[str, Any], turn: dict[str, Any]) -> None:
    tags = _classify_tags(text)
    tier = "compact" if "[Sulde 主动确认协议" in text else ("anchor" if "[Sulde advisory-v1]" in text else "")
    s["pre_chars"].append(len(text))
    s["triage_triggers"] += int("triage" in tags)
    s["injected_tags"].update(tags)
    rep = tags & turn["tags"]
    if rep:
        s["same_turn_repeats"] += 1
        for t in rep:
            s["repeat_by_tag"][t] = s["repeat_by_tag"].get(t, 0) + 1
    s["compact_anchor_bounces"] += int(turn["last_tier"] == "compact" and tier == "anchor")
    s["readonly_reuse_fp"] += int("reuse" in tags and turn["read_only"])
    turn["tags"].update(tags)
    if tier:
        turn["last_tier"] = tier


def _check_adherence(text: str, active: set[str], adhered: set[str], st: dict[str, bool]) -> None:
    if "triage" in active and CUE_TRIAGE_RE.search(text):
        adhered.add("triage")
    if "diagnosis" in active and CUE_DIAG_RE.search(text):
        adhered.add("diagnosis")
    if "advisory_v1" in active and CUE_ADVISORY_RE.search(text):
        adhered.add("advisory_v1")
    if "reuse" in active:
        if READ_TOOL_RE.search(text) and not st["edited"]:
            adhered.add("reuse")
        if EDIT_TOOL_RE.search(text):
            st["edited"] = True


def _scan_agy(tp: Path, conv_id: str, meta_map: dict[str, str], cutoff_ts: float) -> dict[str, Any] | None:
    mtime = _recent_mtime(tp, cutoff_ts)
    if mtime is None:
        return None
    s = _new_session("agy", "top_level", conv_id, meta_map.get(conv_id, ""), mtime)
    turn, adh, flags, seen = {"tags": set(), "last_tier": "", "read_only": False}, {"edited": False}, {"user": False, "swarm": False, "sub": False}, False
    for rec in _iter_jsonl(tp):
        seen = True
        rtype, src, txt = str(rec.get("type", "")), str(rec.get("source", "")), _stringify(rec.get("content", ""), 8000)
        if s["project"] == "unknown" and txt and (m_ws := WORKSPACE_HINT_RE.search(txt)):
            s["project"] = sanitize_project_label(next(g for g in m_ws.groups() if g))
        if rtype == "USER_INPUT":
            flags["user"] = True
            turn = {"tags": set(), "last_tier": "", "read_only": _is_readonly_prompt(txt)}
        elif rtype == "SYSTEM_MESSAGE" and src == "SYSTEM":
            flags["swarm"] = flags["swarm"] or any(k in txt for k in ("<swarm_worker>", "swarm message board", "[swarm]"))
            if "[Message]" in txt and "sender=" in txt:
                flags["sub"] = True
                turn = {"tags": set(), "last_tier": "", "read_only": _is_readonly_prompt(txt)}
        elif src == "SYSTEM_SDK":
            m_hk = AGY_HOOK_RE.search(txt)
            ev = m_hk.group(1) if m_hk else ("PreInvocation" if _classify_tags(txt) else "")
            if ev:
                s["hooks"][ev] += 1
            if ev in ("PreInvocation", "UserPromptSubmit"):
                _record_pre(txt, s, turn)
            elif ev == "SessionStart":
                s["injected_tags"].update(_classify_tags(txt))
        elif rtype in ("PLANNER_RESPONSE", "GENERIC") and s["injected_tags"]:
            blob = txt or (_stringify(rec.get("thinking", ""), 2000) + " " + _stringify(rec.get("tool_calls", []), 2000))
            _check_adherence(blob, s["injected_tags"], s["adhered_tags"], adh)
    if not seen:
        return None
    s["session_type"] = "top_level" if flags["user"] else ("swarm_worker" if flags["swarm"] else ("invoke_subagent" if flags["sub"] else "top_level"))
    s["subagent_blindspot"] = bool(s["session_type"] == "invoke_subagent" and s["hooks"]["PreInvocation"] > 0 and not ({"triage", "diagnosis", "reuse"} & s["injected_tags"]))
    return s


def _scan_codex(fp: Path, cutoff_ts: float) -> dict[str, Any] | None:
    mtime = _recent_mtime(fp, cutoff_ts)
    if mtime is None:
        return None
    s = _new_session("codex", "codex", fp.stem[-8:], "unknown", mtime)
    turn, adh, seen = {"tags": set(), "last_tier": "", "read_only": False}, {"edited": False}, False
    for rec in _iter_jsonl(fp, extra_slices=((3_145_728, 1_572_864),)):
        seen = True
        rtype = str(rec.get("type", ""))
        if rtype == "world_state":
            continue
        pay = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        if rtype == "session_meta":
            s["project"] = sanitize_project_label(str(pay.get("cwd", "")))
            if sid := str(pay.get("session_id") or pay.get("id") or ""):
                s["conv_prefix"] = re.sub(r"[^A-Za-z0-9_-]", "", sid)[:8] or s["conv_prefix"]
            s["sidechain_events"] += int(bool(pay.get("parent_thread_id")))
        elif rtype == "response_item":
            ptype, role = str(pay.get("type", "")), str(pay.get("role", ""))
            txt = _stringify(pay.get("content") or pay.get("name") or pay.get("arguments"), 6000)
            if ptype == "message" and role == "user" and not _classify_tags(txt):
                turn = {"tags": set(), "last_tier": "", "read_only": _is_readonly_prompt(txt)}
            elif ptype == "message" and role in ("developer", "system", "user") and _classify_tags(txt):
                ev = "SessionStart" if "SessionStart" in txt else "UserPromptSubmit"
                s["hooks"][ev] += 1
                _record_pre(txt, s, turn)
            elif ptype in ("message", "function_call", "custom_tool_call") and s["injected_tags"]:
                _check_adherence(txt, s["injected_tags"], s["adhered_tags"], adh)
        elif rtype == "event_msg" and (ev := str(pay.get("hook_event_name") or pay.get("event_name") or "")) in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"):
            s["hooks"][ev] += 1
    return s if seen else None


def _scan_claude(fp: Path, cutoff_ts: float) -> dict[str, Any] | None:
    mtime = _recent_mtime(fp, cutoff_ts)
    if mtime is None:
        return None
    s = _new_session("claude", "claude", fp.stem, fp.parent.name, mtime)
    turn, adh, seen = {"tags": set(), "last_tier": "", "read_only": False}, {"edited": False}, False
    for rec in _iter_jsonl(fp, extra_slices=((3_145_728, 1_572_864),)):
        seen = True
        if rec.get("cwd"):
            s["project"] = sanitize_project_label(str(rec["cwd"]))
        s["sidechain_events"] += int(bool(rec.get("isSidechain")))
        rtype = str(rec.get("type", ""))
        if rtype == "attachment" and isinstance(rec.get("attachment"), dict):
            att = rec["attachment"]
            ev = str(att.get("hookEvent") or att.get("event") or "")
            if ev in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
                s["hooks"][ev] += 1
            txt = _stringify(att.get("additionalContext") or att.get("content") or att.get("stdout") or "", 6000)
            if _classify_tags(txt):
                if ev == "UserPromptSubmit":
                    _record_pre(txt, s, turn)
                else:
                    s["injected_tags"].update(_classify_tags(txt))
                    s["pre_chars"].append(len(txt))
        elif rtype == "user":
            turn = {"tags": set(), "last_tier": "", "read_only": _is_readonly_prompt(_stringify(rec.get("message", {}), 2000))}
        elif rtype == "assistant" and s["injected_tags"]:
            _check_adherence(_stringify(rec.get("message", {}), 4000), s["injected_tags"], s["adhered_tags"], adh)
    return s if seen else None


def _open_sqlite_readonly(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists() or _is_reparse_or_symlink(db_path):
        return None
    norm = quote(str(db_path.resolve()).replace("\\", "/"))
    for suffix in ("?mode=ro&immutable=1", "?mode=ro"):
        try:
            con = sqlite3.connect(f"file:{norm}{suffix}", uri=True, timeout=2.0)
            con.execute("PRAGMA query_only=ON")
            return con
        except sqlite3.Error:
            continue
    return None


def _audit_memory_db(kb_dir: Path, cutoff_ts: float) -> dict[str, Any]:
    res: dict[str, Any] = {"exists": False, "total_entries": 0, "within_window_entries": 0, "by_source_host": {}, "by_role": {}, "top_projects": [], "embedded_count": 0, "graph_entities": 0, "graph_edges": 0}
    con = _open_sqlite_readonly(kb_dir / "memory.db")
    if con is None:
        return res
    res["exists"] = True
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "mem_entries" in tables:
            res["total_entries"] = int(con.execute("SELECT COUNT(*) FROM mem_entries").fetchone()[0])
            res["by_source_host"] = {str(k or "unknown"): int(v) for k, v in con.execute("SELECT source_host, COUNT(*) FROM mem_entries GROUP BY source_host").fetchall()}
            res["by_role"] = {str(k or "unknown"): int(v) for k, v in con.execute("SELECT role, COUNT(*) FROM mem_entries GROUP BY role").fetchall()}
            cols = {r[1] for r in con.execute("PRAGMA table_info('mem_entries')").fetchall()}
            res["embedded_count"] = int(con.execute("SELECT COUNT(*) FROM mem_entries WHERE embedded = 1").fetchone()[0]) if "embedded" in cols else 0
            if "ts" in cols:
                cut_iso = datetime.fromtimestamp(cutoff_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                res["within_window_entries"] = int(con.execute("SELECT COUNT(*) FROM mem_entries WHERE ts >= ?", (cut_iso,)).fetchone()[0])
            proj_c: Counter[str] = Counter()
            for proj, cnt in con.execute("SELECT project, COUNT(*) FROM mem_entries GROUP BY project").fetchall():
                proj_c[sanitize_project_label(str(proj or ""))] += int(cnt)
            res["top_projects"] = [{"project": k, "count": v} for k, v in proj_c.most_common(12)]
        for tbl, key in (("mem_entities", "graph_entities"), ("mem_edges", "graph_edges")):
            if tbl in tables:
                res[key] = int(con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
    except sqlite3.Error as exc:
        res["error"] = redact_text(str(exc))[:160]
    finally:
        con.close()
    return res


def _audit_recall_and_adoption(kb_dir: Path, cutoff_ts: float) -> tuple[dict[str, Any], dict[str, Any]]:
    by_src, by_host, by_cli, by_drop = Counter(), Counter(), Counter(), Counter()
    tot, win, hit, scored_only, empty = 0, 0, 0, 0, 0
    for d in _iter_jsonl(kb_dir / "recall-log.jsonl"):
        tot += 1
        ts = _parse_ts(d.get("ts"))
        if ts is not None and ts < cutoff_ts:
            continue
        win += 1
        by_src[str(d.get("source") or "unknown")] += 1
        by_host[str(d.get("source_host") or d.get("platform") or "unknown")] += 1
        by_cli[str(d.get("cli_status") or "unset")] += 1
        inj = d.get("injected")
        if inj and inj != [] and inj != "[]":
            hit += 1
        else:
            empty += 1
            scored_only += int(bool(d.get("top_scores")))
            by_drop[str(d.get("drop_reason") or "").strip() or "legacy_unset"] += 1
    eligible = max(0, win - by_cli.get("skipped", 0))
    rec_out = {
        "total": tot, "within_window": win, "by_source": dict(by_src), "by_source_host": dict(by_host),
        "cli_status": dict(by_cli), "by_drop_reason": dict(by_drop), "hit_count": hit, "empty_count": empty,
        "scored_but_uninjected_count": scored_only, "eligible_count": eligible,
        "hit_rate_pct": round(100.0 * hit / win, 1) if win else 0.0,
        "eligible_hit_rate_pct": round(100.0 * hit / eligible, 1) if eligible else 0.0,
    }
    st_c, sk_c, ah_host, a_tot, a_win, ad_cnt, na_cnt = Counter(), Counter(), Counter(), 0, 0, 0, 0
    for d in _iter_jsonl(kb_dir / "mem-adoption-health.jsonl"):
        a_tot += 1
        ts = _parse_ts(d.get("ts"))
        if ts is not None and ts < cutoff_ts:
            continue
        a_win += 1
        st_c[str(d.get("status") or "unknown")] += 1
        ah_host[str(d.get("source_host") or "unknown")] += 1
        if d.get("skip_reason"):
            sk_c[str(d.get("skip_reason"))] += 1
        v_ad, v_na = d.get("adopted_count"), d.get("not_adopted_count")
        if isinstance(v_ad, int) and not isinstance(v_ad, bool) and v_ad >= 0:
            ad_cnt += v_ad
        if isinstance(v_na, int) and not isinstance(v_na, bool) and v_na >= 0:
            na_cnt += v_na
    alog_path = kb_dir / "mem-adoption-log.jsonl"
    alog_exists = alog_path.is_file() and not _is_reparse_or_symlink(alog_path)
    al_tot, al_win, al_ad, al_ig = 0, 0, 0, 0
    if alog_exists:
        for d in _iter_jsonl(alog_path):
            al_tot += 1
            ts = _parse_ts(d.get("ts"))
            if ts is not None and ts < cutoff_ts:
                continue
            al_win += 1
            v, av = str(d.get("verdict") or "").strip().lower(), str(d.get("adoption_verdict") or "").strip().lower()
            if v == "adopted" or av == "adopted":
                al_ad += 1
            elif v == "ignored" or av == "not_adopted":
                al_ig += 1
    al_dec = al_ad + al_ig
    adopt_out = {
        "total": a_tot, "within_window": a_win, "by_status": dict(st_c), "by_skip_reason": dict(sk_c),
        "by_source_host": dict(ah_host), "classified_count": st_c.get("classified", 0),
        "adopted_count": ad_cnt, "not_adopted_count": na_cnt,
        "adoption_log": {
            "exists": alog_exists, "total": al_tot, "within_window": al_win,
            "adopted": al_ad, "ignored": al_ig,
            "observable_adoption_rate_pct": round(100.0 * al_ad / al_dec, 1) if al_dec else 0.0,
            "observable_boundary": "Adoption verdicts measure surface lexical/entity overlap in subsequent assistant transcripts and cannot prove internal model reasoning or silent compliance.",
        },
    }
    return rec_out, adopt_out


def _audit_prompt_turns(kb_dir: Path) -> dict[str, Any]:
    pt_dir = kb_dir / "advisory" / "prompt-turns"
    pt_dir = pt_dir if pt_dir.exists() else kb_dir / "prompt-turns"
    turns, buckets = [], []
    for fp in _iter_files_bounded(pt_dir, ".json", max_depth=1, max_files=1000):
        d = _safe_read_json(fp, max_bytes=16_384)
        if not isinstance(d, dict):
            continue
        if isinstance(d.get("turns"), (int, float)):
            turns.append(int(d["turns"]))
        if isinstance(d.get("bucket"), (int, float)):
            buckets.append(int(d["bucket"]))
    return {"files": len(turns), "turns": _stats(turns), "bucket": _stats(buckets), "high_churn_ge_100": sum(1 for t in turns if t >= 100)}


def _scan_forbidden(obj: Any, target_keys: frozenset[str], nonempty: bool = False) -> int:
    hits, stack = 0, [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                hits += int(k in target_keys and (not nonempty or (isinstance(v, str) and bool(v.strip()))))
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(x for x in cur if isinstance(x, (dict, list)))
    return hits


def _scan_obs_files(files: list[Path], cutoff_ts: float) -> dict[str, Any]:
    ev_c, sc_c, host_c, st_c = Counter(), Counter(), Counter(), Counter()
    host_ev: dict[str, Counter[str]] = defaultdict(Counter)
    tot, win, veto, leak, attr, legacy = 0, 0, 0, 0, 0, 0
    for fp in files:
        for d in _iter_jsonl(fp):
            tot += 1
            ts = _parse_ts(d.get("time_ns") or d.get("ts") or d.get("at"))
            win += int(ts is None or ts >= cutoff_ts)
            ev = str(d.get("event") or d.get("hook_event") or "unknown")
            ev_c[ev] += 1
            sc_c[str(d.get("schema") or "unset")] += 1
            raw_host = d.get("source_host")
            norm_host = raw_host.strip().lower() if isinstance(raw_host, str) else ""
            if norm_host in VALID_SOURCE_HOSTS:
                attr += 1
                host_c[norm_host] += 1
                host_ev[norm_host][ev] += 1
            else:
                legacy += 1
            raw_st = d.get("session_type")
            norm_st = raw_st.strip().lower() if isinstance(raw_st, str) else ""
            if norm_st in VALID_SESSION_TYPES:
                st_c[norm_st] += 1
            veto += _scan_forbidden(d, FORBIDDEN_VETO_KEYS)
            leak += _scan_forbidden(d, RAW_PROMPT_KEYS, nonempty=True)
    return {
        "file_count": len(files),
        "total_records": tot,
        "within_window": win,
        "by_event": dict(ev_c),
        "schema_counts": dict(sc_c),
        "by_source_host": dict(sorted(host_c.items())),
        "by_session_type": dict(sorted(st_c.items())),
        "by_host_event": {h: dict(sorted(c.items())) for h, c in sorted(host_ev.items())},
        "attributed_records": attr,
        "legacy_unattributed_records": legacy,
        "attribution_coverage_pct": round(100.0 * attr / tot, 1) if tot else 0.0,
        "forbidden_veto_key_hits": veto,
        "raw_prompt_leak_hits": leak,
    }


def _audit_health(kb_dir: Path, cutoff_ts: float, now_ts: float) -> dict[str, Any]:
    ahs_dir = kb_dir / "runtime" / "agy-hook-state"
    ahs_dir = ahs_dir if ahs_dir.exists() else kb_dir / "agy-hook-state"
    ahs_files = _iter_files_bounded(ahs_dir, ".json", max_depth=1, max_files=500)
    empty_sha, expired, tiers, ttl_cut = 0, 0, Counter(), now_ts - HOOK_STATE_TTL_DAYS * 86400
    for fp in ahs_files:
        d = _safe_read_json(fp, max_bytes=32_768)
        if not isinstance(d, dict):
            continue
        empty_sha += int(EMPTY_PROMPT_SHA in str(d.get("turn_key", "")) or str(d.get("prompt_sha", "")) == EMPTY_PROMPT_SHA)
        upd = _parse_ts(d.get("updated_at"))
        expired += int(upd is not None and upd < ttl_cut)
        tiers[str(d.get("advisory_tier") or "unset")] += 1
    ahs_n = len(ahs_files)
    ahs_info = {"count": ahs_n, "cap": HOOK_STATE_CAP, "utilization_pct": round(100.0 * ahs_n / HOOK_STATE_CAP, 1), "over_cap": ahs_n > HOOK_STATE_CAP, "expired_count": expired, "empty_prompt_sha_count": empty_sha, "empty_prompt_sha_rate_pct": round(100.0 * empty_sha / ahs_n, 1) if ahs_n else 0.0, "by_tier": dict(tiers)}
    obs_files = [p for p in _iter_files_bounded(kb_dir / "advisory", ".jsonl", max_depth=1, max_files=64) if p.name.startswith("observations")]
    if (kb_dir / "observations.jsonl").is_file() and (kb_dir / "observations.jsonl") not in obs_files:
        obs_files.append(kb_dir / "observations.jsonl")
    obs_info = _scan_obs_files(obs_files, cutoff_ts)
    hdo_files = [p for p in (kb_dir / "host-delivery-observations.jsonl", kb_dir / "advisory" / "host-delivery-observations.jsonl", kb_dir / "hook-observer" / "host-delivery-observations.jsonl") if p.is_file() and not _is_reparse_or_symlink(p)]
    hdo_info = {**_scan_obs_files(hdo_files, cutoff_ts), "found": bool(hdo_files)}
    hf_files = _iter_files_bounded(kb_dir / "runtime" / "hook-failures", ".json", max_depth=1, max_files=300)
    hf_err, hf_ev, hf_prov = Counter(), Counter(), Counter()
    for fp in hf_files:
        if isinstance(d := _safe_read_json(fp, max_bytes=16_384), dict):
            hf_err[str(d.get("error_kind") or "unknown")] += 1
            hf_ev[str(d.get("hook_event") or "unknown")] += 1
            hf_prov[str(d.get("provider") or "unknown")] += 1
    stderr_sigs: Counter[str] = Counter()
    stderr_logs = [p for p in _iter_files_bounded(kb_dir, ".log", max_depth=1, max_files=30) if "stderr" in p.name]
    for lf in stderr_logs:
        raw = _safe_read_head_tail(lf, max_bytes=65_536)
        for ln in (raw.decode("utf-8", errors="replace").splitlines()[-80:] if raw else ()):
            s = redact_text(ln.strip())
            if s and any(k in s.lower() for k in ("error", "traceback", "exception", "failed", "timeout", "warn")):
                stderr_sigs[s[:100]] += 1
    veto_tot = obs_info["forbidden_veto_key_hits"] + hdo_info["forbidden_veto_key_hits"]
    leak_tot = obs_info["raw_prompt_leak_hits"] + hdo_info["raw_prompt_leak_hits"]
    delivery_sli = {
        "source": "advisory/observations.jsonl",
        "total_observations": obs_info["total_records"],
        "within_window": obs_info["within_window"],
        "attributed_observations": obs_info["attributed_records"],
        "legacy_unattributed": obs_info["legacy_unattributed_records"],
        "attribution_coverage_pct": obs_info["attribution_coverage_pct"],
        "by_host": obs_info["by_source_host"],
        "by_session_type": obs_info["by_session_type"],
        "by_host_event": obs_info["by_host_event"],
    }
    if _EVENT_OBSERVER_FMT is not None:
        delivery_sli["host_capability_boundaries"] = _EVENT_OBSERVER_FMT.host_capability_boundary_summary(delivery_sli)
    return {"observations": obs_info, "host_delivery_observations": hdo_info, "host_delivery_sli": delivery_sli, "agy_hook_state": ahs_info, "hook_failures": {"count": len(hf_files), "by_error_kind": dict(hf_err), "by_hook_event": dict(hf_ev), "by_provider": dict(hf_prov)}, "stderr_logs": {"files_checked": len(stderr_logs), "top_error_signatures": [{"sig": k, "count": v} for k, v in stderr_sigs.most_common(8)]}, "privacy_compliance": {"veto_keys_zero": veto_tot == 0, "veto_key_hits": veto_tot, "raw_prompt_leaks_zero": leak_tot == 0, "raw_prompt_leak_hits": leak_tot}}


def _aggregate_sessions(sessions: list[dict[str, Any]], ahs: dict[str, Any], pt: dict[str, Any], *, home_dir: Path | None = None, workspace_root: Path | None = None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in sessions:
        by_type[s["session_type"]].append(s)
    cov_types: dict[str, Any] = {}
    for st in ("top_level", "invoke_subagent", "swarm_worker", "codex", "claude"):
        grp, hc = by_type.get(st, []), Counter()
        for x in grp:
            hc.update(x["hooks"])
        n, cov, tri_s = len(grp), sum(1 for x in grp if sum(x["hooks"].values()) > 0), sum(1 for x in grp if x["triage_triggers"] > 0)
        cov_types[st] = {"sessions": n, "hook_covered_sessions": cov, "coverage_rate_pct": round(100.0 * cov / n, 1) if n else 0.0, "hook_counts": dict(hc), "triage_sessions": tri_s, "triage_triggers": sum(x["triage_triggers"] for x in grp), "triage_rate_pct": round(100.0 * tri_s / n, 1) if n else 0.0}
    sub_g, swm_g = by_type.get("invoke_subagent", []), by_type.get("swarm_worker", [])
    sub_bs = sum(1 for x in sub_g if x["subagent_blindspot"])
    dim1 = {"total_sessions_scanned": len(sessions), "by_session_type": cov_types, "subagent_blind_spot": {"invoke_subagent_sessions": len(sub_g), "transcript_blindspot_sessions": sub_bs, "transcript_blindspot_rate_pct": round(100.0 * sub_bs / len(sub_g), 1) if sub_g else 0.0, "agy_hook_state_empty_prompt_sha": ahs["empty_prompt_sha_count"], "agy_hook_state_total": ahs["count"], "agy_hook_state_empty_rate_pct": ahs["empty_prompt_sha_rate_pct"], "swarm_worker_sessions": len(swm_g), "swarm_worker_hook_covered": cov_types["swarm_worker"]["hook_covered_sessions"]}}
    if _TELEMETRY_BOUNDARY is not None:
        dim1.update(_TELEMETRY_BOUNDARY.build_swarm_boundary_summary(cov_types, home_dir=home_dir, workspace_root=workspace_root))
    all_chars, rep_tag = [c for x in sessions for c in x["pre_chars"]], Counter()
    for x in sessions:
        rep_tag.update(x["repeat_by_tag"])
    pre_s, rep_s = sum(1 for x in sessions if x["pre_chars"]), sum(1 for x in sessions if x["same_turn_repeats"] > 0)
    dim2 = {"same_turn_repeat_sessions": rep_s, "same_turn_repeat_events": sum(x["same_turn_repeats"] for x in sessions), "same_turn_repeat_rate_pct": round(100.0 * rep_s / pre_s, 1) if pre_s else 0.0, "repeat_by_tag": dict(rep_tag), "compact_anchor_bounces": sum(x["compact_anchor_bounces"] for x in sessions), "compact_anchor_bounce_sessions": sum(1 for x in sessions if x["compact_anchor_bounces"] > 0), "pre_invocation_chars": _stats(all_chars), "pre_invocation_est_tokens": _stats([c // 4 for c in all_chars]), "readonly_reuse_fp_events": sum(x["readonly_reuse_fp"] for x in sessions), "readonly_reuse_fp_sessions": sum(1 for x in sessions if x["readonly_reuse_fp"] > 0), "prompt_turns_churn": pt}
    adh_out = {}
    for tag in ("triage", "diagnosis", "reuse", "advisory_v1"):
        deliv = sum(1 for x in sessions if tag in x["injected_tags"])
        adh = sum(1 for x in sessions if tag in x["injected_tags"] and tag in x["adhered_tags"])
        adh_out[tag] = {"delivered_sessions": deliv, "observable_adhered_sessions": adh, "silent_ignore_sessions": deliv - adh, "adherence_cue_rate_pct": round(100.0 * adh / deliv, 1) if deliv else 0.0}
    dim3 = {"observable_boundary": "Transcript proxy cues observe surface follow-through artifacts only (tool calls, spec keywords, read-before-edit) and cannot prove internal model reasoning or silent compliance.", "by_injection_type": adh_out}
    proj_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in sessions:
        proj_map[s["project"]].append(s)
    groups = [
        {"project": p, "sessions": len(g), "by_type": dict(Counter(x["session_type"] for x in g)), "hook_events": sum(sum(x["hooks"].values()) for x in g), "triage_triggers": sum(x["triage_triggers"] for x in g), "same_turn_repeats": sum(x["same_turn_repeats"] for x in g), "sample_sessions": [f"{x['conv_prefix']}:{x['session_type']}" for x in sorted(g, key=lambda r: -r["mtime"])[:6]]}
        for p, g in sorted(proj_map.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:15]
    ]
    return dim1, dim2, dim3, groups


def _collect_agy_transcripts(brain_dir: Path | None, limit: int) -> list[tuple[Path, str]]:
    if not brain_dir or not brain_dir.exists() or _is_reparse_or_symlink(brain_dir):
        return []
    cands: list[tuple[float, Path, str]] = []
    try:
        entries = list(os.scandir(brain_dir))
    except OSError:
        return []
    for ent in entries:
        p = Path(ent.path)
        if not ent.is_dir(follow_symlinks=False) or _is_reparse_or_symlink(p):
            continue
        tp = p / ".system_generated" / "logs" / "transcript.jsonl"
        if tp.is_file() and not _is_reparse_or_symlink(tp):
            cands.append((tp.stat().st_mtime, tp, ent.name))
    return [(tp, cid) for _, tp, cid in sorted(cands, reverse=True)[:limit]]


def run_audit(days: int, brain_dir: Path | None, codex_dir: Path | None, claude_dir: Path | None, kb_dir: Path | None, limit: int, *, home_dir: Path | None = None, workspace_root: Path | None = None) -> dict[str, Any]:
    now_ts = time.time()
    cutoff_ts = now_ts - max(days, 1) * 86400
    kb_eff = kb_dir if (kb_dir and kb_dir.exists()) else Path("__missing__")
    meta_raw = _safe_read_json(kb_eff / "runtime" / "agy-session-meta.json", max_bytes=262_144)
    meta_map = {k: sanitize_project_label(str(v.get("project") or v.get("cwd") or "")) for k, v in meta_raw.items() if isinstance(v, dict)} if isinstance(meta_raw, dict) else {}
    sessions: list[dict[str, Any]] = []
    for tp, cid in _collect_agy_transcripts(brain_dir, limit):
        if rec := _scan_agy(tp, cid, meta_map, cutoff_ts):
            sessions.append(rec)
    for fp in sorted(_iter_files_bounded(codex_dir, ".jsonl", max_depth=5, max_files=limit * 2), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)[:limit]:
        if rec := _scan_codex(fp, cutoff_ts):
            sessions.append(rec)
    for fp in sorted(_iter_files_bounded(claude_dir, ".jsonl", max_depth=4, max_files=limit * 2), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)[:limit]:
        if rec := _scan_claude(fp, cutoff_ts):
            sessions.append(rec)
    mem_db = _audit_memory_db(kb_eff, cutoff_ts)
    recall, adopt = _audit_recall_and_adoption(kb_eff, cutoff_ts)
    pt_info = _audit_prompt_turns(kb_eff)
    dim5 = _audit_health(kb_eff, cutoff_ts, now_ts)
    dim1, dim2, dim3, groups = _aggregate_sessions(sessions, dim5["agy_hook_state"], pt_info, home_dir=home_dir, workspace_root=workspace_root)
    return redact_obj({
        "schema": SCHEMA_VERSION, "generated_at": datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_days": days, "limit_per_host": limit, "active_project_groups": groups,
        "dimensions": {"1_hook_coverage": dim1, "2_precision_dedup_overhead": dim2, "3_delivery_adherence": dim3, "4_memory_and_recall": {"memory_db": mem_db, "recall_log": recall, "mem_adoption_health": adopt}, "5_health_errors_privacy": dim5},
    })


def render_markdown(report: dict[str, Any]) -> str:
    d = report["dimensions"]
    d1, d2, d3, d4, d5 = d["1_hook_coverage"], d["2_precision_dedup_overhead"], d["3_delivery_adherence"], d["4_memory_and_recall"], d["5_health_errors_privacy"]
    bs, mdb, rl, ma = d1["subagent_blind_spot"], d4["memory_db"], d4["recall_log"], d4["mem_adoption_health"]
    hc, swb, al = d1.get("hook_capable_coverage") or {}, d1.get("swarm_worker_boundary") or {}, ma.get("adoption_log") or {}
    hcb = (d5.get("host_delivery_sli") or {}).get("host_capability_boundaries") or {}
    lines = [
        f"# Sulde Multi-Session Telemetry Audit Baseline (`{report['window_days']}d`)",
        f"- **Schema**: `{report['schema']}` | **Generated**: `{report['generated_at']}` | **Sessions Scanned**: `{d1['total_sessions_scanned']}`",
        "", "## 1. Hook Coverage & Blind Spots", "| Session Type | Sessions | Hook Covered | Coverage % | Triage Sessions | Triage Triggers | Hook Counts |", "|---|---:|---:|---:|---:|---:|---|",
        *[f"| `{st}` | {v['sessions']} | {v['hook_covered_sessions']} | {v['coverage_rate_pct']}% | {v['triage_sessions']} | {v['triage_triggers']} | `{json.dumps(v['hook_counts'], ensure_ascii=False)}` |" for st, v in d1["by_session_type"].items()],
        f"- **Subagent Blind Spot**: transcript `{bs['transcript_blindspot_sessions']}/{bs['invoke_subagent_sessions']}` (`{bs['transcript_blindspot_rate_pct']}%`); `agy-hook-state` empty-prompt SHA `{bs['agy_hook_state_empty_prompt_sha']}/{bs['agy_hook_state_total']}` (`{bs['agy_hook_state_empty_rate_pct']}%`); `/swarm` covered `{bs['swarm_worker_hook_covered']}/{bs['swarm_worker_sessions']}`.",
        f"- **Hook-Capable Coverage (Excl. `/swarm`)**: `{hc.get('hook_covered_sessions', 0)}/{hc.get('sessions', 0)}` (`{hc.get('coverage_rate_pct', 0.0)}%`) | **Swarm Zero-Hook Host Boundary**: `{swb.get('sessions', 0)}/{swb.get('agy_total_sessions', 0)}` AGY (`{swb.get('share_of_agy_pct', 0.0)}%`), alarm_suppressed=`{swb.get('alarm_suppressed_by_host_boundary', True)}`, fallback=`{(swb.get('static_rules_fallback') or {}).get('fallback_mode', 'static_rules_and_coordinator_gate')}`.",
        "", "## 2. Precision, Dedup & Context Overhead",
        f"- **Same-Turn Repeats**: `{d2['same_turn_repeat_events']}` events / `{d2['same_turn_repeat_sessions']}` sessions (`{d2['same_turn_repeat_rate_pct']}%`), by tag `{json.dumps(d2['repeat_by_tag'])}`.",
        f"- **Compact -> Anchor Bounces**: `{d2['compact_anchor_bounces']}` across `{d2['compact_anchor_bounce_sessions']}` sessions | **Read-Only Reuse FP**: `{d2['readonly_reuse_fp_events']}` / `{d2['readonly_reuse_fp_sessions']}` sessions.",
        f"- **PreInvocation Size**: chars `{d2['pre_invocation_chars']}` | est tokens `{d2['pre_invocation_est_tokens']}`.",
        f"- **Prompt-Turns Churn**: `{d2['prompt_turns_churn']['files']}` files, turns `{d2['prompt_turns_churn']['turns']}`, bucket `{d2['prompt_turns_churn']['bucket']}`, high-churn (>=100): `{d2['prompt_turns_churn']['high_churn_ge_100']}`.",
        "", "## 3. Delivery vs Actual Adherence", f"> **Observable Boundary**: {d3['observable_boundary']}",
        "| Injection Type | Delivered Sessions | Observable Adhered | Silent Ignore | Cue Rate % |", "|---|---:|---:|---:|---:|",
        *[f"| `{t}` | {v['delivered_sessions']} | {v['observable_adhered_sessions']} | {v['silent_ignore_sessions']} | {v['adherence_cue_rate_pct']}% |" for t, v in d3["by_injection_type"].items()],
        "", "## 4. Memory Capture & Recall Quality",
        f"- **memory.db**: total `{mdb['total_entries']}` (window `{mdb['within_window_entries']}`, embedded `{mdb['embedded_count']}`), hosts `{mdb['by_source_host']}`, roles `{mdb['by_role']}`, graph entities `{mdb['graph_entities']}` / edges `{mdb['graph_edges']}`.",
        f"- **Top Projects (redacted)**: `{mdb['top_projects'][:8]}`.",
        f"- **recall-log.jsonl**: total `{rl['total']}` (window `{rl['within_window']}`, eligible `{rl.get('eligible_count', rl['within_window'])}`), hit `{rl['hit_count']}` / empty `{rl['empty_count']}` (scored-but-uninjected `{rl['scored_but_uninjected_count']}`, hit rate `{rl['hit_rate_pct']}%`, eligible hit rate `{rl.get('eligible_hit_rate_pct', 0.0)}%`), by_source `{rl['by_source']}`, by_host `{rl['by_source_host']}`, by_drop_reason `{rl.get('by_drop_reason', {})}`.",
        f"- **mem-adoption-health.jsonl**: total `{ma['total']}` (window `{ma['within_window']}`), status `{ma['by_status']}`, skip_reason `{ma['by_skip_reason']}`, by_host `{ma.get('by_source_host', {})}`, classified `{ma.get('classified_count', 0)}` (adopted `{ma.get('adopted_count', 0)}`, not_adopted `{ma.get('not_adopted_count', 0)}`).",
        f"- **mem-adoption-log.jsonl**: exists=`{al.get('exists', False)}`, total `{al.get('total', 0)}` (adopted `{al.get('adopted', 0)}`, ignored `{al.get('ignored', 0)}`, observable rate `{al.get('observable_adoption_rate_pct', 0.0)}%`).",
        "", "## 5. Health, Errors, Latency & Privacy Compliance",
        f"- **observations.jsonl**: `{d5['observations']['total_records']}` records across `{d5['observations']['file_count']}` files (window `{d5['observations']['within_window']}`), events `{d5['observations']['by_event']}`.",
        f"- **Unified Host Delivery SLI (`observations.jsonl`)**: attributed `{(d5.get('host_delivery_sli') or {}).get('attributed_observations', 0)}/{(d5.get('host_delivery_sli') or {}).get('total_observations', 0)}` (`{(d5.get('host_delivery_sli') or {}).get('attribution_coverage_pct', 0.0)}%`, legacy `{(d5.get('host_delivery_sli') or {}).get('legacy_unattributed', 0)}`), by_host `{(d5.get('host_delivery_sli') or {}).get('by_host', {})}`, by_session_type `{(d5.get('host_delivery_sli') or {}).get('by_session_type', {})}`.",
        f"- **Host Capability Boundaries**: hook_capable_obs=`{hcb.get('hook_capable_observations', 0)}`, swarm_worker_zero_hook_boundary=`{(hcb.get('agy_swarm_worker_boundary') or {}).get('zero_hook_host_boundary', True)}`.",
        f"- **host-delivery-observations.jsonl**: found=`{d5['host_delivery_observations']['found']}`, records `{d5['host_delivery_observations']['total_records']}`.",
        f"- **agy-hook-state**: `{d5['agy_hook_state']['count']}/{d5['agy_hook_state']['cap']}` (`{d5['agy_hook_state']['utilization_pct']}%`, expired `{d5['agy_hook_state']['expired_count']}`, tiers `{d5['agy_hook_state']['by_tier']}`).",
        f"- **hook-failures**: `{d5['hook_failures']['count']}` (`{d5['hook_failures']['by_error_kind']}`) | **stderr logs**: `{d5['stderr_logs']['files_checked']}`.",
        f"- **Privacy & Veto Contract**: veto_keys_zero=`{d5['privacy_compliance']['veto_keys_zero']}` (hits=`{d5['privacy_compliance']['veto_key_hits']}`), raw_prompt_leaks_zero=`{d5['privacy_compliance']['raw_prompt_leaks_zero']}` (hits=`{d5['privacy_compliance']['raw_prompt_leak_hits']}`).",
        "", "## Active Multi-Session Project Groups (Redacted)", "| Project | Sessions | Types | Hooks | Triage | Repeats | Sample Sessions |", "|---|---:|---|---:|---:|---:|---|",
        *[f"| `{g['project']}` | {g['sessions']} | `{g['by_type']}` | {g['hook_events']} | {g['triage_triggers']} | {g['same_turn_repeats']} | `{', '.join(g['sample_sessions'])}` |" for g in report["active_project_groups"]],
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Strictly read-only Sulde multi-session telemetry audit CLI.")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--format", choices=("json", "md"), default="md")
    for flag in ("--brain-dir", "--codex-dir", "--claude-dir", "--kb-home", "--json-out", "--md-out"):
        ap.add_argument(flag, type=Path, default=None)
    args = ap.parse_args(argv)
    report = run_audit(args.days, args.brain_dir, args.codex_dir, args.claude_dir, args.kb_home, args.limit)
    json_text, md_text = json.dumps(report, ensure_ascii=False, indent=2) + "\n", render_markdown(report)
    for out_path, payload in ((args.json_out, json_text), (args.md_out, md_text)):
        if out_path:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(payload, encoding="utf-8")
    if not args.json_out and not args.md_out:
        sys.stdout.write(json_text if args.format == "json" else md_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
