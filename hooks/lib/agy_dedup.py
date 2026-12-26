"""Bounded per-conversation fingerprint dedup and read-only precision filter for AGY hooks."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import time
from typing import Any

from sulde.advisory.agent_security_hint import evaluate_agent_security_hint
from sulde.advisory.context_packer import ContextSegment, P1, P2, pack_segments
from sulde.advisory.problem_triage import TRIAGE_HEADER, classify_prompt
from sulde.loader import load_module as _load_module
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.path_guard import (
    has_symlink_ancestor,
    is_reparse_or_symlink,
    open_regular_lock,
    read_bounded_regular_bytes,
)

_prompt_noise = _load_module(Path(__file__).resolve().with_name("prompt_noise.py"), name="prompt_noise")
try:
    from sulde.advisory.host_envelope import strip_host_envelope
except (ImportError, ModuleNotFoundError):
    strip_host_envelope = _prompt_noise.strip_host_envelope
_mem_recall_filter = _load_module(
    Path(__file__).resolve().with_name("mem_recall_filter.py"),
    name="_sulde_hook_mem_recall_filter",
)

STATE_SCHEMA = "sulde-agy-hook-state-v1"
MAX_STATE_FILES = 128
STATE_TTL_SECONDS = 7 * 24 * 60 * 60
MAX_STATE_BYTES = 16 * 1024
LOCK_RETRY_DEADLINE_SECONDS = 0.2
MAX_EDIT_TARGETS_PER_TURN = 32
DEFAULT_PRE_INVOCATION_RECALL_MAX_CHARS = _mem_recall_filter.DEFAULT_PRE_INVOCATION_RECALL_MAX_CHARS
compute_recall_budget = _mem_recall_filter.compute_recall_budget

_TIER_RANK: dict[str, int] = {"": 0, "anchor": 1, "compact": 2, "full": 3}

_EXPLICIT_DIAG_RE = re.compile(
    r"(?:"
    r"诊断|排查|排障|调试"
    r"|定位(?:一下|下)?(?:根因|原因|故障|问题|bug|报错|失败)"
    r"|分析(?:一下|下)?(?:这次|此次|本次|该|当前)?(?:故障|根因|报错|崩溃|泄漏|回归)"
    r"|为什么.{0,30}(?:失败|报错|崩溃|挂了|卡住|超时|不生效|没触发|异常|不工作)"
    r"|\b(?:debug|debugging|diagnos\w*|troubleshoot\w*|root[\s-]?cause|regression|"
    r"investigate\s+(?:the\s+)?(?:bug|failure|crash|error|regression))\b"
    r")",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PromptIntent:
    """Precision classification for AGY PreInvocation prompt and toolCall."""

    is_read_only: bool
    has_edit_tool: bool
    edit_target: str
    allow_diagnosis: bool
    allow_reuse: bool
    allow_triage: bool = False


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24] if text else ""


def make_turn_key(payload: dict[str, Any]) -> str:
    anchor_step = payload.get("turn_anchor_step")
    prompt = strip_host_envelope(payload.get("prompt"))
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    if anchor_step is not None and not isinstance(anchor_step, bool):
        return f"anchor:{anchor_step}:{prompt_sha}"
    return f"prompt:{prompt_sha}"


def classify_prompt_intent(payload: dict[str, Any]) -> PromptIntent:
    """Distinguish pure read-only queries from edit/fix/implement/debug/reuse turns."""
    tool_name = str(payload.get("tool_name") or "").strip().lower()
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    prompt = strip_host_envelope(payload.get("prompt"))[:8192]
    reuse_intent = _prompt_noise.classify_prompt_reuse_intent(prompt, tool_name=tool_name)
    has_edit_tool = reuse_intent.has_edit_tool
    edit_target = (
        str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
        if has_edit_tool
        else ""
    )
    cleaned = _prompt_noise.strip_negated_mutations(prompt)
    has_diag = bool(_EXPLICIT_DIAG_RE.search(cleaned))
    triage_assessment = classify_prompt(prompt, tool_name=tool_name)
    allow_reuse = reuse_intent.allow_reuse
    allow_diagnosis = has_edit_tool or reuse_intent.has_mutation_intent or has_diag
    is_read_only = (not allow_reuse) and (not allow_diagnosis)
    return PromptIntent(
        is_read_only=is_read_only,
        has_edit_tool=has_edit_tool,
        edit_target=edit_target,
        allow_diagnosis=allow_diagnosis,
        allow_reuse=allow_reuse,
        allow_triage=triage_assessment.should_emit,
    )


def pack_pre_invocation_recall(
    lines: list[str],
    *,
    max_chars: int = DEFAULT_PRE_INVOCATION_RECALL_MAX_CHARS,
) -> list[str]:
    """Pack PreInvocation recall lines within max_chars while preserving truncation markers."""
    segments = [
        ContextSegment(text=ln, priority=P2)
        for ln in lines
        if isinstance(ln, str) and ln
    ]
    if not segments:
        return []
    packed = pack_segments(segments, max_chars)
    return [packed] if packed else []


def state_dir(home: Path) -> Path:
    return home / "runtime" / "agy-hook-state"


def _conv_slug(conv_id: str) -> str:
    return hashlib.sha256((conv_id or "anonymous").encode("utf-8")).hexdigest()[:24]


def state_path(conv_id: str, home: Path) -> Path:
    return state_dir(home) / f"{_conv_slug(conv_id)}.json"


def _empty_state() -> dict[str, Any]:
    return {
        "schema": STATE_SCHEMA,
        "updated_at": 0.0,
        "pre_invocation_seen": False,
        "advisory_fp": "",
        "advisory_tier": "",
        "goal_fp": "",
        "risk_fp": "",
        "session_triage_fp": "",
        "session_agent_sec_fp": "",
        "turn_key": "",
        "turn_diag_fp": "",
        "turn_triage_fp": "",
        "turn_reuse_fp": "",
        "turn_reuse_checked": False,
        "turn_edit_targets": [],
        "turn_recall_key": "",
    }


def _atomic_write_json(path: Path, data: dict[str, Any], *, stop_at: Path) -> None:
    if has_symlink_ancestor(path, stop_at=stop_at) or is_reparse_or_symlink(path.parent):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_reparse_or_symlink(path) or is_reparse_or_symlink(path.parent):
        return
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@contextmanager
def _state_lock(conv_id: str, home: Path):
    sdir = state_dir(home)
    if has_symlink_ancestor(sdir, stop_at=home):
        raise OSError("unsafe_state_dir_path")
    sdir.mkdir(parents=True, exist_ok=True)
    lock_path = sdir / f"{_conv_slug(conv_id)}.lock"
    if has_symlink_ancestor(lock_path, stop_at=home):
        raise OSError("unsafe_state_lock_path")
    deadline = time.monotonic() + LOCK_RETRY_DEADLINE_SECONDS
    with open_regular_lock(lock_path, stop_at=home) as handle:
        while True:
            try:
                lock_exclusive_nonblocking(handle)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(random.uniform(0.005, 0.02))
        try:
            yield
        finally:
            unlock(handle)


def _read_state_unlocked(path: Path, *, stop_at: Path) -> dict[str, Any]:
    state = _empty_state()
    try:
        if not path.is_file() or is_reparse_or_symlink(path) or has_symlink_ancestor(path, stop_at=stop_at):
            return state
        raw = read_bounded_regular_bytes(path, limit=MAX_STATE_BYTES, stop_at=stop_at)
        loaded = json.loads(raw.decode("utf-8"))
        if isinstance(loaded, dict):
            state.update({k: loaded[k] for k in state if k in loaded})
    except (OSError, ValueError, TypeError):
        return _empty_state()
    if not isinstance(state.get("turn_edit_targets"), list):
        state["turn_edit_targets"] = []
    return state


def load_state_snapshot(conv_id: str, home: Path) -> dict[str, Any]:
    return _read_state_unlocked(state_path(conv_id, home), stop_at=home)


def prune_state_files(
    sdir: Path,
    *,
    now: float | None = None,
    max_files: int = MAX_STATE_FILES,
    ttl_seconds: float = STATE_TTL_SECONDS,
) -> int:
    """Enforce TTL and max file count on bounded conversation state directory."""
    if not sdir.is_dir() or is_reparse_or_symlink(sdir):
        return 0
    current = time.time() if now is None else now
    cutoff = current - ttl_seconds
    entries: list[tuple[float, Path]] = []
    removed = 0
    try:
        for path in sdir.glob("*.json"):
            if is_reparse_or_symlink(path) or not path.is_file():
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                if _unlink_state_pair(path):
                    removed += 1
            else:
                entries.append((mtime, path))
    except OSError:
        return removed
    if len(entries) > max_files:
        entries.sort(key=lambda item: (item[0], item[1].name))
        for _mtime, old_path in entries[: len(entries) - max_files]:
            if _unlink_state_pair(old_path):
                removed += 1
    return removed


def _unlink_state_pair(json_path: Path) -> bool:
    try:
        json_path.unlink(missing_ok=True)
    except OSError:
        return False
    lock_file = json_path.with_suffix(".lock")
    if lock_file.exists() and not is_reparse_or_symlink(lock_file):
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass
    return True


def record_session_start(
    conv_id: str,
    home: Path,
    *,
    guidance: str = "",
    guidance_tier: str = "",
) -> None:
    """Reset per-conversation dedup state on SessionStart."""
    path = state_path(conv_id, home)
    state = _empty_state()
    state["updated_at"] = time.time()
    state["advisory_fp"] = fingerprint(f"{guidance_tier}:{guidance}") if guidance else ""
    state["advisory_tier"] = guidance_tier
    try:
        with _state_lock(conv_id, home):
            _atomic_write_json(path, state, stop_at=home)
            prune_state_files(state_dir(home))
    except (OSError, BlockingIOError):
        return


def claim_turn_recall(conv_id: str, home: Path, turn_key: str) -> bool:
    """Atomically claim one-shot auto recall for this conversation turn."""
    if not turn_key:
        return False
    path = state_path(conv_id, home)
    try:
        with _state_lock(conv_id, home):
            state = _read_state_unlocked(path, stop_at=home)
            if state.get("turn_recall_key") == turn_key:
                return False
            state["turn_recall_key"] = turn_key
            state["updated_at"] = time.time()
            _atomic_write_json(path, state, stop_at=home)
            prune_state_files(state_dir(home))
            return True
    except (OSError, BlockingIOError):
        return False


def _classify_raw_block(block: str) -> str:
    if block.startswith("[Sulde 问题提示"):
        return "issues"
    if block.startswith("[Sulde 风险提示"):
        return "risk"
    if block.startswith(("[Sulde advisory-v1]", "[Sulde 主动确认协议")):
        return "guidance"
    if block.startswith("[Sulde 目标对齐]"):
        return "goal"
    if block.startswith("[Sulde 主动诊断"):
        return "diagnosis"
    if block.startswith((TRIAGE_HEADER, "[Sulde 问题定性分诊")):
        return "triage"
    if block.startswith(("[Sulde 主动复用辅助", "[Sulde 结构提示")):
        return "reuse"
    return "other"


def extract_segments(evaluated: dict[str, Any]) -> dict[str, str]:
    """Read structured guardian segments or parse fallback context from mocked callers."""
    structured = evaluated.get("segments")
    if isinstance(structured, dict):
        return {
            "issues": str(structured.get("issues") or ""),
            "guidance": str(structured.get("guidance") or ""),
            "guidance_tier": str(structured.get("guidance_tier") or ""),
            "guidance_reason": str(structured.get("guidance_reason") or ""),
            "risk": str(structured.get("risk") or ""),
            "checkpoint": str(structured.get("checkpoint") or ""),
            "goal": str(structured.get("goal") or ""),
            "diagnosis": str(structured.get("diagnosis") or ""),
            "triage": str(structured.get("triage") or ""),
            "reuse": str(structured.get("reuse") or ""),
            "other": "",
        }
    buckets: dict[str, list[str]] = {
        "issues": [], "guidance": [], "risk": [], "checkpoint": [],
        "goal": [], "diagnosis": [], "triage": [], "reuse": [], "other": [],
    }
    active_key = "other"
    for line in str(evaluated.get("context") or "").splitlines():
        if not line.strip():
            continue
        if line.startswith("[Sulde "):
            active_key = _classify_raw_block(line)
        buckets[active_key].append(line)
    guidance = "\n".join(buckets["guidance"])
    tier = "compact" if guidance.startswith("[Sulde 主动确认协议") else ("anchor" if guidance else "")
    return {
        "issues": "\n".join(buckets["issues"]),
        "guidance": guidance,
        "guidance_tier": tier,
        "guidance_reason": "",
        "risk": "\n".join(buckets["risk"]),
        "checkpoint": "\n".join(buckets["checkpoint"]),
        "goal": "\n".join(buckets["goal"]),
        "diagnosis": "\n".join(buckets["diagnosis"]),
        "triage": "\n".join(buckets["triage"]),
        "reuse": "\n".join(buckets["reuse"]),
        "other": "\n".join(buckets["other"]),
    }


def _apply_dedup_rules(
    state: dict[str, Any],
    segments: dict[str, str],
    intent: PromptIntent,
    turn_key: str,
    *,
    evaluated_reuse: bool,
    payload: dict[str, Any] | None = None,
) -> list[tuple[int, str]]:
    same_turn = bool(state.get("turn_key")) and state.get("turn_key") == turn_key
    if not same_turn:
        state["turn_key"] = turn_key
        state["turn_diag_fp"] = ""
        state["turn_triage_fp"] = ""
        state["turn_reuse_fp"] = ""
        state["turn_reuse_checked"] = False
        state["turn_edit_targets"] = []

    emitted: list[tuple[int, str]] = []
    if segments["issues"]:
        emitted.append((P1, segments["issues"]))

    risk_text = segments["risk"]
    risk_fp = fingerprint(risk_text)
    risk_changed = bool(risk_fp) and risk_fp != str(state.get("risk_fp") or "")
    state["risk_fp"] = risk_fp

    first_pre = not bool(state.get("pre_invocation_seen"))
    reason = segments["guidance_reason"]
    refresh_event = reason in {"compacted", "periodic_refresh"}

    guidance = segments["guidance"]
    tier = segments["guidance_tier"]
    adv_fp = fingerprint(f"{tier}:{guidance}") if guidance else ""
    prev_tier = str(state.get("advisory_tier") or "")
    prev_fp = str(state.get("advisory_fp") or "")
    is_tier_downgrade = (
        _TIER_RANK.get(tier, 0) > 0
        and _TIER_RANK.get(prev_tier, 0) > 0
        and _TIER_RANK[tier] < _TIER_RANK[prev_tier]
    )
    force_emit_guidance = first_pre or refresh_event or risk_changed
    if guidance and (force_emit_guidance or (not is_tier_downgrade and adv_fp != prev_fp)):
        emitted.append((P1, guidance))
        state["advisory_fp"] = adv_fp
        state["advisory_tier"] = tier

    if risk_text:
        emitted.append((P1, risk_text))

    if segments["checkpoint"]:
        emitted.append((P1, segments["checkpoint"]))

    goal_text = segments["goal"]
    goal_fp = fingerprint(goal_text)
    if goal_text and (first_pre or refresh_event or goal_fp != str(state.get("goal_fp") or "")):
        emitted.append((P1, goal_text))
        state["goal_fp"] = goal_fp

    diag_text = segments["diagnosis"]
    if diag_text and intent.allow_diagnosis and not state.get("turn_diag_fp"):
        emitted.append((P1, diag_text))
        state["turn_diag_fp"] = fingerprint(diag_text)

    triage_text = segments["triage"]
    triage_fp = fingerprint(triage_text)
    if triage_text and intent.allow_triage and (not state.get("turn_triage_fp") or refresh_event):
        if triage_fp != str(state.get("session_triage_fp") or "") or refresh_event:
            emitted.append((P1, triage_text))
            state["session_triage_fp"] = triage_fp
        state["turn_triage_fp"] = triage_fp

    reuse_text = segments["reuse"]
    if intent.allow_reuse:
        targets = [str(item) for item in state.get("turn_edit_targets") or [] if isinstance(item, str)]
        is_new_target = bool(intent.edit_target) and intent.edit_target not in targets
        if reuse_text and (not state.get("turn_reuse_fp") or is_new_target):
            emitted.append((P1, reuse_text))
            state["turn_reuse_fp"] = fingerprint(reuse_text)
            if intent.edit_target and intent.edit_target not in targets:
                targets = (targets + [intent.edit_target])[-MAX_EDIT_TARGETS_PER_TURN:]
                state["turn_edit_targets"] = targets
        if evaluated_reuse:
            state["turn_reuse_checked"] = True

    if payload is not None and (not state.get("session_agent_sec_fp") or refresh_event):
        try:
            sec_hint, _sec_meta = evaluate_agent_security_hint(payload)
            if sec_hint:
                emitted.append((P2, sec_hint))
                state["session_agent_sec_fp"] = fingerprint(sec_hint)
        except Exception as error:
            print(
                f"sulde: agent_security_hint_unavailable ({type(error).__name__}); native_authority_unchanged",
                file=sys.stderr,
            )

    if segments["other"]:
        emitted.append((P1, segments["other"]))

    state["pre_invocation_seen"] = True
    state["updated_at"] = time.time()
    return emitted


def filter_pre_invocation(
    conv_id: str,
    home: Path,
    *,
    evaluated: dict[str, Any],
    intent: PromptIntent,
    turn_key: str,
    evaluated_reuse: bool = True,
) -> list[tuple[int, str]]:
    """Apply same-session fingerprint dedup and read-only suppression atomically."""
    segments = extract_segments(evaluated)
    raw_payload = evaluated.get("payload") if isinstance(evaluated, dict) else None
    payload = raw_payload if isinstance(raw_payload, dict) else None
    path = state_path(conv_id, home)
    try:
        with _state_lock(conv_id, home):
            state = _read_state_unlocked(path, stop_at=home)
            emitted = _apply_dedup_rules(
                state, segments, intent, turn_key, evaluated_reuse=evaluated_reuse, payload=payload
            )
            _atomic_write_json(path, state, stop_at=home)
            prune_state_files(state_dir(home))
            return emitted
    except (OSError, BlockingIOError):
        return _apply_dedup_rules(
            _empty_state(), segments, intent, turn_key, evaluated_reuse=evaluated_reuse, payload=payload
        )
