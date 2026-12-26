"""Noise-gated T1.5 KB recall for the UserPromptSubmit hook."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any


def _load_local(mod_name: str, path: Path) -> Any:
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    return module


def _load_sibling(name: str):
    return _load_local(f"_sulde_hook_{name}", Path(__file__).resolve().with_name(f"{name}.py"))


_REPO_ROOT = Path(__file__).resolve().parents[2]
try:
    from sulde.platform import path_guard as _PATH_GUARD
    from sulde.storage import routing as _STORAGE_ROUTING
except ImportError:
    _load_local("_sulde_kb_recall_storage_boot", _REPO_ROOT / "tools" / "kb-index" / "storage.py")
    from sulde.platform import path_guard as _PATH_GUARD
    from sulde.storage import routing as _STORAGE_ROUTING

try:
    kb_fts_fastpath = _load_local(
        "_sulde_kb_fts_fastpath",
        _REPO_ROOT / "tools" / "kb-index" / "kb_fts_fastpath.py",
    )
except (ImportError, OSError) as error:  # pragma: no cover - installation damage
    kb_fts_fastpath = None  # type: ignore[assignment]
    _KB_FTS_IMPORT_ERROR = f"{type(error).__name__}: {error}"
else:
    _KB_FTS_IMPORT_ERROR = ""

try:
    kb_cli = _load_sibling("kb_cli")
except (ImportError, OSError) as error:  # pragma: no cover - installation damage
    kb_cli = None  # type: ignore[assignment]
    _KB_CLI_IMPORT_ERROR = f"{type(error).__name__}: {error}"
else:
    _KB_CLI_IMPORT_ERROR = ""

prompt_noise = _load_sibling("prompt_noise")
recall_log = _load_sibling("recall_log")
session_identity = _load_sibling("session_identity")
stack_affinity = _load_sibling("stack_affinity")


SCORE_MIN = 0.55
HIGH_CONFIDENCE_SCORE = 0.65
MARGIN = 0.10
BORDERLINE_MARGIN = 0.06
MAX_INJECTED = 2
GENERAL_SCORE_MIN = 0.68
AP_GENERAL_SCORE_MIN = 0.62
GENERAL_HIGH_CONFIDENCE_SCORE = 0.78
GENERAL_MARGIN = 0.12
GENERAL_BORDERLINE_MARGIN = 0.08
STRUCTURED_AP_RANK_BONUS = 0.04
MAX_GENERAL_INJECTED = 1
SEARCH_TIMEOUT_SECONDS = 5
DEFAULT_VECTOR_BUDGET_MS = 1200
DEFAULT_DOC_COOLDOWN_SECONDS = 1800
MAX_COOLDOWN_ENTRIES = 64
FTS_FASTPATH_FETCH_LIMIT = 8


def _is_anti_pattern_doc(item: dict[str, Any]) -> bool:
    doc_id = str(item.get("doc_id") or "").strip().lower()
    container = str(item.get("container") or "").strip().lower()
    source_path = str(item.get("source_path") or "").replace("\\", "/").lower()
    return doc_id.startswith(("ap-", "ap/")) or container == "anti-patterns" or "/anti-patterns/" in f"/{source_path}"


def _is_non_ap_general(item: dict[str, Any]) -> bool:
    return str(item.get("role") or "general") == "general" and not _is_anti_pattern_doc(item)


def _min_score_for_item(item: dict[str, Any]) -> float:
    if str(item.get("role") or "general") != "general":
        return SCORE_MIN
    return AP_GENERAL_SCORE_MIN if _is_anti_pattern_doc(item) else GENERAL_SCORE_MIN


def _effective_rank_score(item: dict[str, Any]) -> float:
    return float(item.get("score", 0.0)) + (0.0 if _is_non_ap_general(item) else STRUCTURED_AP_RANK_BONUS)


def _plugin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _state_dir(_root: Path) -> Path:
    """Mirror the KB index common module without importing its dependency tree."""
    configured = os.environ.get("SULDE_KB_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".sulde" / "data" / "kb"


def _vector_budget_ms() -> int:
    raw = os.environ.get("SULDE_KB_VECTOR_BUDGET_MS", "").strip()
    if not raw:
        return DEFAULT_VECTOR_BUDGET_MS
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_VECTOR_BUDGET_MS
    return parsed if parsed >= 0 else DEFAULT_VECTOR_BUDGET_MS


def _recall_mode() -> str:
    mode = os.environ.get("SULDE_KB_RECALL_MODE", "").strip().lower()
    if mode in {"fts_only", "cli_hybrid"}:
        return mode
    return "auto"


def _doc_cooldown_seconds(override: int | None = None) -> int:
    if override is not None:
        return max(0, int(override))
    raw = os.environ.get("SULDE_KB_COOLDOWN_SECONDS", "").strip()
    if not raw:
        return DEFAULT_DOC_COOLDOWN_SECONDS
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_DOC_COOLDOWN_SECONDS
    return max(0, parsed)


def _can_use_local_sqlite_fts(state_home: Path) -> bool:
    if kb_fts_fastpath is None:
        return False
    db_path = state_home / "kb.db"
    if _PATH_GUARD.is_reparse_or_symlink(state_home) or _PATH_GUARD.is_reparse_or_symlink(db_path):
        return False
    if not db_path.is_file():
        return False
    try:
        target = _STORAGE_ROUTING.resolve(state_home)
    except (OSError, ValueError, RuntimeError):
        return False
    return target.backend == "sqlite"


def _append_bounds_detail(
    detail: str, prompt: str, effective_prompt: str, search_query: str
) -> str:
    if len(search_query) != len(effective_prompt):
        bounds = f"prompt_chars={len(prompt)} search_chars={len(search_query)}"
        return f"{detail}; {bounds}" if detail else bounds
    return detail


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def _write_json(path: Path, value: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        temporary.replace(path)
    except OSError:
        return


def _detect_platform(
    root: Path, cwd_value: Any, *, state_home: Path | None = None
) -> tuple[str, str | None]:
    cwd = str(cwd_value or "")
    if not cwd:
        return cwd, None
    resolved_home = state_home if state_home is not None else _state_dir(root)
    cache_path = resolved_home / "platform-cache.json"
    cache = _read_json(cache_path, {})
    if isinstance(cache, dict) and cache.get(cwd) in {
        "android",
        "ios",
        "flutter",
        "harmonyos",
        None,
    }:
        if cwd in cache:
            return cwd, cache[cwd]

    platform: str | None = None
    project = Path(cwd)
    try:
        if (project / "build.gradle").is_file() or (project / "build.gradle.kts").is_file():
            platform = "android"
        elif (project / "Podfile").is_file() or any(project.glob("*.xcodeproj")):
            platform = "ios"
        elif (project / "pubspec.yaml").is_file():
            platform = "flutter"
        elif (project / "module.json5").is_file():
            platform = "harmonyos"
    except OSError:
        platform = None
    if not isinstance(cache, dict):
        cache = {}
    cache[cwd] = platform
    _write_json(cache_path, cache)
    return cwd, platform


def _session_path(
    root: Path,
    session_id: str,
    *,
    state_home: Path | None = None,
) -> Path | None:
    if not session_id:
        return None
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id)[:100]
    if not safe or safe in {".", ".."}:
        safe = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    resolved_home = state_home if state_home is not None else _state_dir(root)
    return resolved_home / "session-recall" / f"{safe}.json"


def _read_session_state(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    value = _read_json(path, {})
    return value if isinstance(value, dict) else {}


def _seen_doc_ids(
    path: Path | None,
    *,
    now_ts: float | None = None,
    cooldown_seconds: int = DEFAULT_DOC_COOLDOWN_SECONDS,
) -> set[str]:
    state = _read_session_state(path)
    return _suppressed_doc_ids_from_state(state, now_ts=now_ts, cooldown_seconds=cooldown_seconds)


def _suppressed_doc_ids_from_state(
    state: dict[str, Any],
    *,
    now_ts: float | None = None,
    cooldown_seconds: int = DEFAULT_DOC_COOLDOWN_SECONDS,
) -> set[str]:
    current = time.time() if now_ts is None else float(now_ts)
    cooldowns_raw = state.get("kb_cooldowns")
    cooldowns = cooldowns_raw if isinstance(cooldowns_raw, dict) else {}
    suppressed: set[str] = set()
    for doc_id, ts_val in cooldowns.items():
        if not isinstance(doc_id, str) or not doc_id:
            continue
        if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool):
            age = current - float(ts_val)
            if 0.0 <= age < float(cooldown_seconds):
                suppressed.add(doc_id)
    injected_raw = state.get("injected")
    if "kb_cooldowns" not in state and isinstance(injected_raw, list):
        for item in injected_raw:
            if isinstance(item, str) and item and not item.startswith("mem:"):
                suppressed.add(item)
    return suppressed


def _record_injected_docs(
    path: Path | None,
    state: dict[str, Any],
    injected: list[str],
    *,
    now_ts: float,
    cooldown_seconds: int,
) -> None:
    if path is None or not injected:
        return
    updated = dict(state)
    existing_injected = updated.get("injected")
    mem_injected = {
        item for item in existing_injected if isinstance(item, str) and item.startswith("mem:")
    } if isinstance(existing_injected, list) else set()

    cooldowns_raw = updated.get("kb_cooldowns")
    cooldowns: dict[str, float] = {}
    if isinstance(cooldowns_raw, dict):
        for k, v in cooldowns_raw.items():
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
                if 0.0 <= (now_ts - float(v)) < float(cooldown_seconds):
                    cooldowns[k] = float(v)
    for doc_id in injected:
        cooldowns[doc_id] = float(now_ts)
    if len(cooldowns) > MAX_COOLDOWN_ENTRIES:
        ordered = sorted(cooldowns.items(), key=lambda kv: kv[1])
        cooldowns = dict(ordered[-MAX_COOLDOWN_ENTRIES:])
    updated["kb_cooldowns"] = cooldowns
    updated["injected"] = sorted(mem_injected | set(cooldowns.keys()))
    _write_json(path, updated)


def _log(
    root: Path,
    cwd: str,
    prompt: str,
    platform: str | None,
    scores: list[float],
    injected: list[str],
    cli_status: str = "ok",
    cli_detail: str = "",
    *,
    state_home: Path | None = None,
    source_host: str | None = None,
    drop_reason: str | None = None,
    session_id: str | None = None,
    elapsed_ms: int | None = None,
) -> None:
    recall_log.append_kb_recall(
        state_home if state_home is not None else _state_dir(root),
        cwd=cwd,
        query=prompt,
        platform=platform,
        top_scores=scores,
        injected=injected,
        cli_status=cli_status,
        cli_detail=cli_detail,
        source_host=source_host,
        drop_reason=drop_reason,
        session_id=session_id,
        elapsed_ms=elapsed_ms,
    )


def _resolve_identity(payload: dict[str, Any]) -> tuple[str | None, str]:
    return session_identity.resolve_payload_session_identity(payload)


def _select_candidates_with_reason(
    results: list[Any],
    seen: set[str],
    *,
    cwd: str | None = None,
    prompt: str = "",
    detected_platform: str | None = None,
) -> tuple[list[float], list[dict[str, Any]], str | None]:
    valid = [item for item in results if isinstance(item, dict)]
    valid.sort(key=lambda item: float(item.get("score", 0.0)), reverse=True)
    scores = [round(float(item.get("score", 0.0)), 6) for item in valid[:5]]
    if not valid:
        return scores, [], "no_candidates"
    # A route-negative sample is an explicit boundary, not advice.  If it is the
    # strongest match, suppress this turn instead of silently injecting a weaker
    # positive candidate.  Inconclusive knowledge remains searchable but cannot
    # become automatic guidance.
    top_applicability = str(valid[0].get("applicability") or "apply")
    top_evidence = str(valid[0].get("evidence_status") or "legacy")
    if top_applicability != "apply":
        reason = (
            "inconclusive_only"
            if top_applicability == "inconclusive" or top_evidence == "inconclusive"
            else "route_negative_boundary"
        )
        return scores, [], reason
    eligible = [
        item
        for item in valid
        if str(item.get("applicability") or "apply") == "apply"
        and str(item.get("evidence_status") or "legacy") != "inconclusive"
    ]
    if not eligible:
        return scores, [], "inconclusive_only"
    over_threshold = [
        item for item in eligible if float(item.get("score", 0.0)) >= _min_score_for_item(item)
    ]
    if not over_threshold:
        return scores, [], "below_threshold"
    over_threshold.sort(
        key=lambda item: (_effective_rank_score(item), float(item.get("score", 0.0))),
        reverse=True,
    )
    over_threshold, cross_dropped = stack_affinity.filter_cross_stack_candidates(
        over_threshold,
        cwd=cwd,
        prompt=prompt,
        detected_platform=detected_platform,
        exclude_unknown_platform_kb=(detected_platform is None),
    )
    if not over_threshold:
        return scores, [], "cross_stack_filtered" if cross_dropped > 0 else "below_threshold"
    top_platform = str(over_threshold[0].get("platform") or "none")
    if top_platform in {"none", "cross"}:
        competing = over_threshold
    else:
        competing = [
            item
            for item in over_threshold
            if str(item.get("platform") or "none") in {top_platform, "none", "cross"}
        ]
    selected: list[dict[str, Any]] = []
    drop_reason: str | None = None
    if len(competing) == 1:
        selected = competing[:1]
    elif len(competing) >= 2:
        top1_raw = float(competing[0]["score"])
        gap = round(_effective_rank_score(competing[0]) - _effective_rank_score(competing[1]), 6)
        if _is_non_ap_general(competing[0]):
            if top1_raw >= GENERAL_HIGH_CONFIDENCE_SCORE:
                allow_second = gap >= GENERAL_MARGIN and not _is_non_ap_general(competing[1])
                selected = competing[:MAX_INJECTED] if allow_second else competing[:1]
            elif gap >= GENERAL_BORDERLINE_MARGIN:
                selected = competing[:1]
            else:
                selected = []
                drop_reason = "margin_ambiguous"
        elif top1_raw >= HIGH_CONFIDENCE_SCORE:
            selected = competing[:MAX_INJECTED] if gap >= MARGIN else competing[:1]
        elif gap >= BORDERLINE_MARGIN:
            selected = competing[:1]
        else:
            selected = []
            drop_reason = "margin_ambiguous"

    pre_dedup_count = len(selected)
    selected = [item for item in selected if str(item.get("doc_id") or "") not in seen]
    if pre_dedup_count > 0 and not selected:
        drop_reason = "dedup_suppressed"
    elif selected:
        drop_reason = None
    return scores, selected[:MAX_INJECTED], drop_reason


def _select_candidates(
    results: list[Any], seen: set[str]
) -> tuple[list[float], list[dict[str, Any]]]:
    scores, selected, _ = _select_candidates_with_reason(results, seen)
    return scores, selected


def _run_inprocess_fts(
    state_home: Path,
    prompt: str,
    effective_prompt: str,
    search_query: str,
    platform: str | None,
    *,
    retrieval_mode: str,
    fallback_reason: str | None,
    log_status: str,
) -> tuple[list[Any] | None, str, str, str | None]:
    started = time.perf_counter()
    try:
        results = kb_fts_fastpath.search_kb_sqlite_fts(
            state_home / "kb.db",
            search_query,
            limit=FTS_FASTPATH_FETCH_LIMIT,
            platform=platform,
            purpose="route",
            retrieval_mode=retrieval_mode,
            fallback_reason=fallback_reason,
        )
    except (sqlite3.Error, OSError) as error:
        prefix = "sqlite_error" if isinstance(error, sqlite3.Error) else "os_error"
        detail = _append_bounds_detail(
            f"{prefix}:{type(error).__name__}", prompt, effective_prompt, search_query
        )
        return None, "fts_fallback_error", detail, "cli_failed"
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    parts = [f"mode={retrieval_mode}"]
    if fallback_reason is not None:
        parts.append(f"fallback_reason={fallback_reason}")
    parts.append(f"latency_ms={elapsed_ms:.1f}")
    detail = _append_bounds_detail("; ".join(parts), prompt, effective_prompt, search_query)
    return results, log_status, detail, None


def _fetch_search_results(
    root: Path,
    state_home: Path,
    prompt: str,
    effective_prompt: str,
    search_query: str,
    platform: str | None,
) -> tuple[list[Any] | None, str, str, str | None]:
    recall_mode = _recall_mode()
    if recall_mode in {"fts_only", "auto"} and _can_use_local_sqlite_fts(state_home):
        mode_tag = "fts_only" if recall_mode == "fts_only" else "fts_fastpath"
        return _run_inprocess_fts(
            state_home, prompt, effective_prompt, search_query, platform,
            retrieval_mode=mode_tag, fallback_reason=None, log_status=mode_tag,
        )
    if kb_cli is None:
        return None, "module_unavailable", _KB_CLI_IMPORT_ERROR, "cli_failed"
    arguments = [search_query, "-k", "5", "--json"]
    if recall_mode == "fts_only":
        arguments.append("--fts-only")
    else:
        arguments.extend(["--vector-budget-ms", str(_vector_budget_ms())])
    arguments.extend(["--purpose", "route"])
    if platform:
        arguments.extend(["--platform", platform])
    completed = kb_cli.run_cli(
        root, state_home, "search", arguments, timeout=SEARCH_TIMEOUT_SECONDS,
    )
    if not completed.ok:
        if completed.status in {"timeout", "unavailable"} and _can_use_local_sqlite_fts(state_home):
            fb_reason = (
                "cli_timeout_fts_fallback"
                if completed.status == "timeout"
                else "cli_unavailable_fts_fallback"
            )
            return _run_inprocess_fts(
                state_home, prompt, effective_prompt, search_query, platform,
                retrieval_mode="fts_fallback", fallback_reason=fb_reason,
                log_status="fts_fallback",
            )
        detail = _append_bounds_detail(completed.detail, prompt, effective_prompt, search_query)
        cli_drop = "cli_timeout" if completed.status == "timeout" else "cli_failed"
        return None, completed.status, detail, cli_drop
    try:
        results = json.loads(completed.stdout)
        if not isinstance(results, list):
            raise ValueError("search output is not a list")
    except (ValueError, json.JSONDecodeError) as error:
        return None, "invalid_output", f"{type(error).__name__}: {error}", "invalid_output"
    return results, "ok", "", None


def collect(
    payload: dict[str, Any],
    *,
    home: Path | None = None,
    cooldown_seconds: int | None = None,
    now_ts: float | None = None,
) -> list[str]:
    """Run noise-gated KB recall and return formatted [sulde-kb] lines."""
    t0 = time.perf_counter()
    current_ts = time.time() if now_ts is None else float(now_ts)
    effective_cooldown = _doc_cooldown_seconds(cooldown_seconds)
    root = _plugin_root()
    state_home = Path(home).expanduser() if home is not None else _state_dir(root)
    log_home = state_home if home is not None else None
    norm_session_id, source_host = _resolve_identity(payload)
    prompt = prompt_noise.strip_host_envelope(payload.get("prompt"))
    effective_prompt = prompt_noise.strip_task_slash_prefix(prompt)
    cwd, platform = (
        _detect_platform(root, payload.get("cwd"))
        if home is None
        else _detect_platform(root, payload.get("cwd"), state_home=state_home)
    )
    if (
        len(effective_prompt) < 12
        or effective_prompt.startswith("/")
        or prompt_noise.is_trivial_recall_prompt(prompt, min_chars=12)
        or prompt_noise.is_recall_noise(effective_prompt)
    ):
        _log(
            root, cwd, prompt, platform, [], [], "skipped",
            state_home=log_home, source_host=source_host,
            drop_reason="trivial_or_noise", session_id=norm_session_id,
            elapsed_ms=max(0, int(round((time.perf_counter() - t0) * 1000.0))),
        )
        return []
    if prompt_noise.should_suppress_kb_monitoring_prompt(effective_prompt):
        _log(
            root, cwd, prompt, platform, [], [], "skipped",
            state_home=log_home, source_host=source_host,
            drop_reason="readonly_suppressed", session_id=norm_session_id,
            elapsed_ms=max(0, int(round((time.perf_counter() - t0) * 1000.0))),
        )
        return []

    search_query = prompt_noise.bounded_recall_query(effective_prompt)
    results, cli_status, cli_detail, error_drop = _fetch_search_results(
        root, state_home, prompt, effective_prompt, search_query, platform,
    )
    if results is None:
        _log(
            root, cwd, prompt, platform, [], [], cli_status, cli_detail,
            state_home=log_home, source_host=source_host,
            drop_reason=error_drop, session_id=norm_session_id,
            elapsed_ms=max(0, int(round((time.perf_counter() - t0) * 1000.0))),
        )
        return []

    session_key = norm_session_id or ""
    session_path = (
        _session_path(root, session_key)
        if home is None
        else _session_path(root, session_key, state_home=state_home)
    )
    session_state = _read_session_state(session_path)
    seen = _suppressed_doc_ids_from_state(
        session_state, now_ts=current_ts, cooldown_seconds=effective_cooldown,
    )
    scores, selected, drop_reason = _select_candidates_with_reason(
        results, seen, cwd=cwd, prompt=effective_prompt, detected_platform=platform,
    )
    injected = [str(item["doc_id"]) for item in selected if item.get("doc_id")]
    if injected:
        drop_reason = None
        _record_injected_docs(
            session_path, session_state, injected,
            now_ts=current_ts, cooldown_seconds=effective_cooldown,
        )

    lines = [
        f"[sulde-kb] 可能相关的沉淀(采纳前先读原文): "
        f"{item.get('doc_id', '')} {item.get('title', '')} "
        f"[role={item.get('role', 'general')}] → {item.get('source_path', '')}"
        for item in selected
    ]
    _log(
        root, cwd, prompt, platform, scores, injected, cli_status, cli_detail,
        state_home=log_home, source_host=source_host,
        drop_reason=drop_reason, session_id=norm_session_id,
        elapsed_ms=max(0, int(round((time.perf_counter() - t0) * 1000.0))),
    )
    return lines


def run(payload: dict[str, Any]) -> None:
    for line in collect(payload):
        print(line)
