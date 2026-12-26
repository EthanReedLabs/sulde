"""Independent sulde-mem recall channel for UserPromptSubmit."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _load_local(name: str, path: Path):
    try:
        from sulde.loader import load_module
    except ImportError:
        _loader_spec = importlib.util.spec_from_file_location(
            "sulde.loader", Path(__file__).resolve().parents[2] / "sulde" / "loader.py"
        )
        assert _loader_spec is not None and _loader_spec.loader is not None
        _loader_mod = importlib.util.module_from_spec(_loader_spec)
        _loader_spec.loader.exec_module(_loader_mod)
        load_module = _loader_mod.load_module
    return load_module(path, name=name)


# 词面/向量两路对 top1 意见不合时融合分到不了 1.0——0.55 会刮掉此类真命中
# (golden gm-06 实证:正确条目 top1 仅 0.547);内容门+口头禅门+跨项目绝对门仍在
SCORE_MIN = 0.50
# bge-reranker-base 输出未归一化 logit；0 是模型的相关/不相关决策边界。
# 与混合 score 不同，它是绝对相关性证据，不随本轮候选集的 min-max 分布漂移。
RERANK_SCORE_MIN = 0.0
# 2026-08-08 翻案:概率性跨项目门(0.75+余弦0.68)三次实证泄漏而收益零兑现,
# 改为项目组硬隔离——同组(recall-groups.json)按同项目对待,组外一律不注入
# 低于该长度的提示词(口头禅:继续/提交/好的)不值得召回
MIN_PROMPT_CHARS = 6
# 低于该长度的历史条目(本身就是口头禅)不值得注入
MIN_CONTENT_CHARS = 20
MAX_INJECTED = 2
SEARCH_TIMEOUT_SECONDS = 5
SESSION_STATE_MAX_AGE_DAYS = 30
_HERE = Path(__file__).resolve().parent
kb_cli = _load_local("_sulde_hook_kb_cli", _HERE / "kb_cli.py")
prompt_noise = _load_local("_sulde_hook_prompt_noise", _HERE / "prompt_noise.py")
session_identity = _load_local("_sulde_hook_session_identity", _HERE / "session_identity.py")
project_name = _load_local("_sulde_hook_project_identity", _HERE / "project_identity.py").project_name
recall_log = _load_local("_sulde_hook_recall_log", _HERE / "recall_log.py")
source_text = _load_local("_sulde_hook_memory_source", _HERE / "memory_source.py")
mem_recall_ipc = _load_local("_sulde_hook_mem_recall_ipc", _HERE / "mem_recall_ipc.py")
mem_recall_filter = _load_local("_sulde_hook_mem_recall_filter", _HERE / "mem_recall_filter.py")


def _root() -> Path:
    return Path(__file__).resolve().parents[2]


try:
    from sulde.platform import path_guard as _PATH_GUARD
except ImportError:
    _PATH_GUARD = _load_local("_sulde_path_guard", _root() / "sulde" / "platform" / "path_guard.py")


def _home() -> Path:
    try:
        from sulde.paths import kb_home
    except ImportError:
        return _load_local("_sulde_paths", _root() / "sulde" / "paths.py").kb_home()
    return kb_home()


@lru_cache(maxsize=1)
def _storage_runtime():
    try:
        from sulde.storage import routing
        return routing
    except ImportError:
        return _load_local("_sulde_storage", _root() / "tools" / "kb-index" / "storage.py")


def _memory_enabled(home: Path) -> bool:
    try:
        target = _storage_runtime().resolve(home)
        return target.backend == "postgres" or (home / "memory.db").is_file()
    except Exception as error:
        _trace(f"memory target unavailable: {type(error).__name__}", home=home)
        return False


def _log(
    prompt: str,
    cwd: str,
    scores: list[float],
    injected: list[int],
    session_id: str,
    source_host: str,
    *,
    home: Path | None = None,
    drop_reason: str | None = None,
    elapsed_ms: int | None = None,
) -> None:
    recall_log.append_mem_recall(
        home if home is not None else _home(),
        cwd=cwd,
        query=prompt,
        top_scores=scores,
        injected=injected,
        session_id=session_id,
        channel=source_host,
        source_host=source_host,
        drop_reason=drop_reason,
        elapsed_ms=elapsed_ms,
    )


def _project_group(project: str, *, home: Path | None = None) -> frozenset[str]:
    """项目所属互通组;无配置或未入组时自成一组(硬隔离默认)。"""
    resolved_home = home if home is not None else _home()
    try:
        config = json.loads((resolved_home / "recall-groups.json").read_text(encoding="utf-8"))
        for group in config.get("groups", []):
            if isinstance(group, list) and project in group:
                members = {item.strip() for item in group if isinstance(item, str) and item.strip()}
                return frozenset(members) if project in members else frozenset({project})
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return frozenset({project})


def _session_path(session_id: str, *, home: Path | None = None) -> Path | None:
    if not session_id:
        return None
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id)[:100]
    resolved_home = home if home is not None else _home()
    return resolved_home / "session-recall" / f"{safe}.json"


def _read_seen(path: Path | None) -> tuple[dict[str, Any], set[str]]:
    if path is None:
        return {}, set()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    injected = value.get("injected")
    seen = {item for item in injected if isinstance(item, str)} if isinstance(injected, list) else set()
    return value, seen


def _write_seen(path: Path | None, value: dict[str, Any], seen: set[str]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        value["injected"] = sorted(seen)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        pass


def _trace(message: str, *, home: Path | None = None) -> None:
    """Leave a best-effort diagnostic without making SessionStart fatal."""
    record = f"{datetime.now(timezone.utc).isoformat()} [sulde-mem] {message}\n"
    try:
        resolved_home = home if home is not None else _home()
        path = resolved_home / "mem-recall.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(record)
    except (OSError, ValueError):
        try:
            sys.stderr.write(record)
        except (OSError, ValueError):
            pass


def prewarm(limit: int = 100) -> None:
    """Start a bounded, non-blocking SessionStart embedding batch."""
    try:
        cutoff = time.time() - SESSION_STATE_MAX_AGE_DAYS * 24 * 60 * 60
        for state_file in (_home() / "session-recall").glob("*.json"):
            try:
                if state_file.stat().st_mtime < cutoff:
                    state_file.unlink()
            except OSError:
                pass
    except OSError:
        pass
    home = _home()
    if not _memory_enabled(home):
        return
    started = kb_cli.spawn_cli(
        _root(),
        home,
        "mem-embed",
        ["--limit", str(limit)],
        timeout=SEARCH_TIMEOUT_SECONDS,
        log_path=home / "mem-recall.log",
    )
    if not started.started:
        _trace(f"embedding launch failed ({started.status})")


@lru_cache(maxsize=1)
def _memory_runtime():
    return _load_local("memory", _root() / "tools/kb-index/memory.py")


def _memory_association_reader():
    return _memory_runtime().memory_associations


def _associations(
    database: Path, entry_id: Any, project: str, content: str, limit: int = 2
) -> list[str]:
    connection = None
    try:
        numeric_id = int(entry_id)
        target = _storage_runtime().resolve(database.parent)
        if target.backend == "postgres":
            connection = _memory_runtime().connect_readonly(None)
        else:
            if not database.is_file() or _PATH_GUARD.is_reparse_or_symlink(database):
                return []
            connection = sqlite3.connect(
                database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
        return _memory_association_reader()(connection, numeric_id, project, limit=limit)
    except Exception as error:
        _trace(f"memory associations unavailable: {type(error).__name__}", home=database.parent)
        return []
    finally:
        if connection is not None:
            connection.close()


_MAINLINE_BRANCHES = frozenset({"main", "master", "dev", "develop"})
_TOMBSTONE_RE = re.compile(
    r"删除|移除|删掉|废弃|下线|替换|迁出|改为|\b(?:deprecated|removed|replaced|deleted|retired|migrated)\b",
    re.I,
)
_REF_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:py|ts|tsx|js|jsx|kt|swift|dart|go|rs|java|md|yaml|yml|json|sh|ps1|toml))\b"
)


def _current_branch(cwd: Path) -> tuple[str | None, Path | None]:
    """O(1) branch & repo_root detection via .git/HEAD without launching a git subprocess."""
    try:
        cur = cwd.resolve()
        for parent in (cur, *cur.parents):
            dot_git = parent / ".git"
            if dot_git.is_dir():
                head_file = dot_git / "HEAD"
            elif dot_git.is_file():
                line = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if not line.startswith("gitdir:"):
                    return None, None
                raw_dir = line.split(":", 1)[1].strip()
                git_dir = Path(raw_dir) if Path(raw_dir).is_absolute() else (parent / raw_dir).resolve()
                head_file = git_dir / "HEAD"
            else:
                continue
            head = head_file.read_text(encoding="utf-8", errors="replace").strip()
            if head.startswith("ref: refs/heads/"):
                branch = head[len("ref: refs/heads/"):].strip()
                return (branch or "<detached>"), parent
            return "<detached>", parent
    except OSError:
        return None, None
    return None, None


def _extract_memory_paths(content: str) -> list[str]:
    paths: list[str] = []
    for match in _REF_PATH_RE.finditer(content[:4096]):
        raw = match.group(1)
        if ".." in raw or "://" in content[max(0, match.start() - 5) : match.start()]:
            continue
        cand = raw
        while cand.startswith("./"):
            cand = cand[2:]
        if not cand or cand.startswith("/") or cand in paths:
            continue
        paths.append(cand)
        if len(paths) >= 6:
            break
    return paths


def _load_stale_cache(project: str, *, home: Path | None = None) -> dict[str, list[str]]:
    if not project:
        return {}
    try:
        key = hashlib.sha256(project.encode("utf-8")).hexdigest()[:16]
        resolved_home = home if home is not None else _home()
        pg = _PATH_GUARD
        cache_dir = resolved_home / "stale-cache"
        path = cache_dir / f"{key}.json"
        if (
            pg.is_reparse_or_symlink(resolved_home)
            or pg.is_reparse_or_symlink(cache_dir)
            or pg.is_reparse_or_symlink(path)
            or not path.is_file()
            or path.stat().st_size > 2 * 1024 * 1024
        ):
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data.get("stale_entries") if isinstance(data, dict) else None
        return entries if isinstance(entries, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_relative_ref(raw: str) -> bool:
    if not isinstance(raw, str) or not raw.strip() or raw.startswith(("/", "\\")):
        return False
    return not (len(raw) >= 2 and raw[0].isascii() and raw[0].isalpha() and raw[1] == ":")


def check_item_staleness(
    item: dict[str, Any],
    project: str,
    cwd: str | Path | None,
    *,
    branch: str | None = None,
    repo_root: Path | None = None,
    stale_cache: dict[str, list[str]] | None = None,
) -> tuple[float, str | None]:
    """Return (weight_multiplier, optional_label) respecting all 3 safety gates (P1-5)."""
    # Gate 1: strict same-project only (never judge recall-group sibling memories against current cwd)
    if not project or item.get("project") != project or not cwd:
        return 1.0, None
    content = str(item.get("content") or "")
    # Gate 3: tombstone/deletion/migration records are high-value anti-resurrection memories; NEVER downgrade
    if _TOMBSTONE_RE.search(content):
        refs = _extract_memory_paths(content)
        if refs:
            return 1.0, "历史变更记录"
        return 1.0, None
    cwd_path = Path(cwd)
    detected_branch, detected_root = (None, None)
    if branch is None or repo_root is None:
        detected_branch, detected_root = _current_branch(cwd_path)
    active_branch = branch if branch is not None else detected_branch
    base_root = repo_root if repo_root is not None else (detected_root or cwd_path)
    pg = _PATH_GUARD
    base_res = base_root.resolve()
    cwd_res = cwd_path.resolve()

    def _safe_exists_status(raw_rel: str, *, require_relative: bool = False) -> tuple[str | None, bool]:
        if require_relative and not _is_relative_ref(raw_rel):
            return None, False
        checked = pg.safe_relative_under(raw_rel, base_root)
        if checked is None:
            return None, False
        rel_norm, target = checked
        if target.exists() and not pg.is_reparse_or_symlink(target):
            return rel_norm, True
        if base_res != cwd_res:
            checked_cwd = pg.safe_relative_under(rel_norm, cwd_path)
            if checked_cwd is None:
                return None, False
            _, cwd_target = checked_cwd
            if cwd_target.exists() and not pg.is_reparse_or_symlink(cwd_target):
                return rel_norm, True
        return rel_norm, False

    missing: list[str] = []
    for raw_p in _extract_memory_paths(content):
        rel_norm, found = _safe_exists_status(raw_p)
        if rel_norm is not None and not found:
            missing.append(rel_norm)
    if not missing and stale_cache:
        cached = stale_cache.get(str(item.get("id", "")))
        if isinstance(cached, list):
            for raw_p in cached:
                if not isinstance(raw_p, str):
                    continue
                rel_norm, found = _safe_exists_status(raw_p, require_relative=True)
                if rel_norm is not None and not found:
                    missing.append(rel_norm)
    if not missing:
        return 1.0, None
    # Gate 2: mainline branch awareness — only downgrade on explicit mainline branches; non-git/feature/detached keep weight
    if active_branch in _MAINLINE_BRANCHES:
        return 0.5, f"失效预警: 引用路径 {missing[0]} 当前不存在，采纳前请回源核实"
    if active_branch is None:
        return 1.0, ""
    if active_branch == "<detached>":
        return 1.0, f"分支路径提示: {missing[0]} 在当前分离头(detached HEAD)不存在，请核对目标分支"
    return 1.0, f"分支路径提示: {missing[0]} 在当前特性分支不存在，请核对目标分支"


def _select_recall_items_with_reason(
    prompt: str,
    project: str,
    results: list[Any],
    seen: set[str] | None = None,
    *,
    cwd: str | Path | None = None,
    home: Path | None = None,
    session_id: str = "",
    source_host: str = "unknown",
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Apply the production recall gate and return (injectable items, drop_reason)."""
    stripped_prompt = mem_recall_filter.strip_orchestration_envelope(prompt)
    effective_prompt = prompt_noise.strip_task_slash_prefix(stripped_prompt)
    if (
        len(effective_prompt) < MIN_PROMPT_CHARS
        or effective_prompt.startswith("/")
        or prompt_noise.is_trivial_recall_prompt(stripped_prompt, min_chars=MIN_PROMPT_CHARS)
        or prompt_noise.is_recall_noise(effective_prompt)
    ):
        return [], "trivial_or_noise"
    if prompt_noise.should_suppress_kb_monitoring_prompt(effective_prompt):
        return [], "readonly_suppressed"
    seen_ids = seen or set()
    valid = [item for item in results if isinstance(item, dict)]
    if not valid:
        return [], "no_candidates"

    if project:
        group = _project_group(project) if home is None else _project_group(project, home=home)
    else:
        group = None

    # 组硬隔离(2026-08-08):组外记忆一律不注入,组内按同项目分数线
    in_group = [item for item in valid if group is None or item.get("project") in group]
    if not in_group:
        return [], "project_group_isolated"

    current_items = [
        item
        for item in in_group
        if not (
            isinstance(item.get("currentness"), dict)
            and item["currentness"].get("applicable")
            and item["currentness"].get("currentness") in {"superseded", "retracted"}
        )
    ]
    if not current_items:
        return [], "superseded_or_retracted"

    long_enough = [
        item
        for item in current_items
        if len(" ".join(str(item.get("content") or "").split())) >= MIN_CONTENT_CHARS
    ]
    if not long_enough:
        return [], "content_too_short"

    def _passes_threshold(item: dict[str, Any]) -> bool:
        rerank_score = item.get("rerank_score")
        if rerank_score is not None:
            return float(rerank_score) >= RERANK_SCORE_MIN
        return float(item.get("score", 0.0)) >= SCORE_MIN

    scored = [item for item in long_enough if _passes_threshold(item)]
    if not scored:
        return [], "below_threshold"

    non_echo, echo_dropped = mem_recall_filter.filter_self_echo_candidates(effective_prompt, scored)
    if not non_echo:
        return [], "trivial_or_noise" if echo_dropped > 0 else "below_threshold"

    active_filtered, _recent_dropped = mem_recall_filter.filter_same_session_recent_candidates(
        non_echo, session_id, source_host=source_host, now=now,
    )
    if not active_filtered:
        return [], "dedup_suppressed"

    eligible = [item for item in active_filtered if f"mem:{item.get('id')}" not in seen_ids]
    if not eligible:
        return [], "dedup_suppressed"

    branch, repo_root = _current_branch(Path(cwd)) if cwd else (None, None)
    stale_cache = (
        (_load_stale_cache(project) if home is None else _load_stale_cache(project, home=home))
        if cwd and project
        else {}
    )

    def _effective_weight(item: dict[str, Any]) -> float:
        base = float(source_text.recall_value(item)["weight"])
        mult, _ = check_item_staleness(
            item, project, cwd, branch=branch, repo_root=repo_root, stale_cache=stale_cache,
        )
        rank_mult = mem_recall_filter.compute_memory_rank_multiplier(
            item, project=project, cwd=cwd, now=now,
        )
        return round(base * mult * rank_mult, 6)

    # Preserve source statements; only derived selection priority changes.
    eligible.sort(key=_effective_weight, reverse=True)
    return eligible[:MAX_INJECTED], None


def select_recall_items(
    prompt: str,
    project: str,
    results: list[Any],
    seen: set[str] | None = None,
    *,
    cwd: str | Path | None = None,
    home: Path | None = None,
    session_id: str = "",
    source_host: str = "unknown",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Apply the production recall gate and return the injectable items."""
    selected, _ = _select_recall_items_with_reason(
        prompt, project, results, seen, cwd=cwd, home=home,
        session_id=session_id, source_host=source_host, now=now,
    )
    return selected


def _item_format_context(
    item: dict[str, Any],
    *,
    database: Path,
    project: str,
    session_id: str,
    cwd: str,
    branch: str | None,
    repo_root: Path | None,
    stale_cache: dict[str, list[str]],
) -> tuple[str, list[str], str | None, bool]:
    joined = " ".join(str(item.get("content") or "").split())
    related = _associations(database, item.get("id"), project, joined[: mem_recall_filter.COMPACT_CONTENT_CHARS])
    recalled_session, _ = session_identity.normalize_session_identity(
        item.get("session_id"), item.get("source_host")
    )
    relation = "本会话陈述" if session_id and recalled_session == session_id else "历史陈述"
    low_increment = source_text.recall_value(item)["kind"] == "low_increment_process"
    _, stale_label = check_item_staleness(
        item, project, cwd or None, branch=branch, repo_root=repo_root, stale_cache=stale_cache,
    )
    return relation, related, stale_label, low_increment


def _format_recalled_item(
    item: dict[str, Any],
    *,
    database: Path,
    project: str,
    session_id: str,
    cwd: str,
    branch: str | None,
    repo_root: Path | None,
    stale_cache: dict[str, list[str]],
    content_limit: int = mem_recall_filter.COMPACT_CONTENT_CHARS,
) -> str:
    relation, related, stale_label, low_increment = _item_format_context(
        item,
        database=database,
        project=project,
        session_id=session_id,
        cwd=cwd,
        branch=branch,
        repo_root=repo_root,
        stale_cache=stale_cache,
    )
    return mem_recall_filter.format_recalled_item(
        item,
        relation=relation,
        related=related,
        stale_label=stale_label,
        low_increment=low_increment,
        content_limit=content_limit,
    )


def _format_and_fit_items(
    selected: list[dict[str, Any]],
    *,
    database: Path,
    project: str,
    session_id: str,
    cwd: str,
    branch: str | None,
    repo_root: Path | None,
    stale_cache: dict[str, list[str]],
    max_chars: int | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not selected:
        return [], []
    cached = {
        id(item): _item_format_context(
            item,
            database=database,
            project=project,
            session_id=session_id,
            cwd=cwd,
            branch=branch,
            repo_root=repo_root,
            stale_cache=stale_cache,
        )
        for item in selected
    }

    def _fmt(item: dict[str, Any], limit: int) -> str:
        relation, related, stale_label, low_increment = cached[id(item)]
        return mem_recall_filter.format_recalled_item(
            item,
            relation=relation,
            related=related,
            stale_label=stale_label,
            low_increment=low_increment,
            content_limit=limit,
        )

    return mem_recall_filter.fit_recalled_items_to_budget(selected, _fmt, max_chars=max_chars)


def _search_via_cli(
    resolved_home: Path,
    *,
    prompt: str,
    effective_prompt: str,
    search_query: str,
    project: str,
    members: list[str],
    session_id: str,
    scope: dict[str, str],
) -> tuple[list[Any], str | None]:
    arguments = [search_query, "-k", "5", "--json", "--skip-pending-embed"]
    if project:
        arguments.extend(["--project", project])
        for member in members:
            arguments.extend(["--scope-project", member])
    if session_id:
        arguments.extend(["--session-id", session_id])
    if scope.get("task_id") and scope.get("version"):
        arguments.extend(["--task-id", scope["task_id"], "--task-version", scope["version"]])
    completed = kb_cli.run_cli(
        _root(), resolved_home, "mem-search", arguments, timeout=SEARCH_TIMEOUT_SECONDS,
    )
    if completed.ok:
        try:
            parsed = json.loads(completed.stdout)
            if not isinstance(parsed, list):
                _trace("memory search returned non-list JSON; results ignored", home=resolved_home)
                return [], "invalid_output"
            return parsed, None
        except (TypeError, ValueError) as error:
            _trace(f"memory search failed: {type(error).__name__}: {error}", home=resolved_home)
            return [], "invalid_output"
    detail = completed.stderr.strip() or completed.detail
    if len(search_query) != len(effective_prompt):
        bounds = f"prompt_chars={len(prompt)} search_chars={len(search_query)}"
        detail = f"{detail}; {bounds}" if detail else bounds
    suffix = f": {detail[-500:]}" if detail else ""
    if completed.returncode is not None:
        _trace(f"memory search failed with exit code {completed.returncode}{suffix}", home=resolved_home)
    else:
        _trace(f"memory search failed ({completed.status}){suffix}", home=resolved_home)
    return [], "cli_timeout" if completed.status == "timeout" else "cli_failed"


def collect(
    payload: dict[str, Any],
    *,
    home: Path | None = None,
    max_chars: int | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Run noise-gated memory recall and return formatted [sulde-mem] lines."""
    t0 = time.perf_counter()
    prompt = str(payload.get("prompt") or "").strip()
    stripped_prompt = mem_recall_filter.strip_orchestration_envelope(prompt)
    effective_prompt = prompt_noise.strip_task_slash_prefix(stripped_prompt)
    cwd = str(payload.get("cwd") or "")
    resolved_home = Path(home).expanduser() if home is not None else _home()
    database = resolved_home / "memory.db"
    if (
        not _memory_enabled(resolved_home)
        or len(effective_prompt) < MIN_PROMPT_CHARS
        or effective_prompt.startswith("/")
        or prompt_noise.is_trivial_recall_prompt(stripped_prompt, min_chars=MIN_PROMPT_CHARS)
        or prompt_noise.is_recall_noise(effective_prompt)
    ):
        return []
    project = project_name(cwd) if cwd else ""
    norm_sid, source_host = session_identity.resolve_payload_session_identity(
        payload, default_host="claude"
    )
    session_id = norm_sid or ""
    if prompt_noise.should_suppress_kb_monitoring_prompt(effective_prompt):
        _log(
            stripped_prompt, cwd, [], [], session_id, source_host,
            home=resolved_home if home is not None else None,
            drop_reason="readonly_suppressed",
            elapsed_ms=max(0, int(round((time.perf_counter() - t0) * 1000.0))),
        )
        return []
    search_query = prompt_noise.bounded_recall_query(effective_prompt)
    members = sorted(_project_group(project) if home is None else _project_group(project, home=resolved_home)) if project else []
    scope = source_text.capture_scope(payload, project)
    recall_mode = os.environ.get("SULDE_MEM_RECALL_MODE", "auto").strip().lower()
    use_cli = recall_mode == "cli_hybrid"
    results: list[Any] = []
    cli_drop_reason: str | None = None
    if not use_cli:
        ipc_req = mem_recall_ipc.build_request(
            search_query,
            project=project,
            scope_projects=members,
            session_id=session_id,
            source_host=source_host,
            limit=20,
            exclude_recent=0,
            current_scope=scope or None,
            mode=recall_mode if recall_mode in mem_recall_ipc.VALID_MODES else "auto",
        )
        ipc_resp = mem_recall_ipc.recall(resolved_home, ipc_req)
        if ipc_resp.get("fallback_to_cli"):
            use_cli = True
        elif ipc_resp.get("ok"):
            results = ipc_resp.get("results", [])
        else:
            reason = str(ipc_resp.get("degraded_reason") or "ipc_degraded")
            _trace(f"memory fast-path degraded ({reason})", home=resolved_home)
            cli_drop_reason = "cli_timeout" if "timeout" in reason else "cli_failed"
    if use_cli:
        results, cli_drop_reason = _search_via_cli(
            resolved_home,
            prompt=stripped_prompt,
            effective_prompt=effective_prompt,
            search_query=search_query,
            project=project,
            members=members,
            session_id=session_id,
            scope=scope,
        )
    valid = [item for item in results if isinstance(item, dict)]
    scores = [round(float(item.get("score", 0.0)), 6) for item in valid[:5]]
    session_path = _session_path(session_id) if home is None else _session_path(session_id, home=resolved_home)
    state, seen = _read_seen(session_path)
    selected, select_drop_reason = _select_recall_items_with_reason(
        stripped_prompt, project, valid, seen, cwd=cwd or None,
        home=resolved_home if home is not None else None,
        session_id=session_id, source_host=source_host, now=now,
    )
    branch, repo_root = _current_branch(Path(cwd)) if cwd else (None, None)
    stale_cache = (
        (_load_stale_cache(project) if home is None else _load_stale_cache(project, home=resolved_home))
        if cwd and project
        else {}
    )
    fitted_items, lines = _format_and_fit_items(
        selected,
        database=database,
        project=project,
        session_id=session_id,
        cwd=cwd,
        branch=branch,
        repo_root=repo_root,
        stale_cache=stale_cache,
        max_chars=max_chars,
    )
    injected = [int(item["id"]) for item in fitted_items if "id" in item]
    if injected:
        drop_reason = None
    elif selected:
        drop_reason = "budget_exceeded"
    else:
        drop_reason = cli_drop_reason or select_drop_reason
    if injected:
        _write_seen(session_path, state, seen | {f"mem:{entry_id}" for entry_id in injected})
    _log(
        stripped_prompt, cwd, scores, injected, session_id, source_host,
        home=resolved_home if home is not None else None,
        drop_reason=drop_reason,
        elapsed_ms=max(0, int(round((time.perf_counter() - t0) * 1000.0))),
    )
    return lines


def run(payload: dict[str, Any]) -> None:
    for line in collect(payload):
        print(line)
