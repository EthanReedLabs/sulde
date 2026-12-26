"""Hook-layer edit hygiene target extraction, Codex patch merge, and incremental delta evaluation."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import textwrap
from typing import Any

from sulde.advisory.hygiene_metrics import record_edit_adoption
from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, load_config
from sulde.hygiene._cache import ParsedFileCache, classify_hygiene_path, normalize_rel
from sulde.hygiene.deps import ManifestDeps, _DEPRECATED, inspect_manifest_diff, inspect_manifest_overlaps, parse_manifest
from sulde.hygiene.fallbacks import inspect_fallbacks_text
from sulde.hygiene.layers import inspect_layers_text
from sulde.hygiene.migrations import inspect_migrations_text, matches_any_migration_target
from sulde.hygiene.scaling import inspect_scaling_text
from sulde.hygiene.structure import BYPASS_RATCHET_KINDS, _inspect_text
from sulde.hygiene.test_integrity import compare_test_summaries, inspect_test_diff, inspect_test_file, summarize_test_file
from sulde.hygiene.upgrade import inspect_symlink_path_eq
from sulde.platform.path_guard import read_bounded_regular_bytes, safe_relative_under

HYGIENE_HEADER = "[Sulde 结构提示；仅建议，不改变权限]"
HYGIENE_MAX_CHARS = 262_144
_HYGIENE_CATEGORIES = frozenset({"code", "test", "manifest", "rule"})


def _patch_input(args: Any) -> str:
    if isinstance(args, dict) and "command" in args:
        value = args["command"]
        lines = value.strip().splitlines() if isinstance(value, str) else []
        if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
            return ""
        return "\n".join(lines)
    value = args.get("patch", args.get("input", "")) if isinstance(args, dict) else args
    return value if isinstance(value, str) else ""


def _safe_rel(value: str, root: Path) -> str | None:
    resolved = safe_relative_under(value, root)
    return None if resolved is None else resolved[0]


def _parse_codex_patch_sections(patch: str) -> dict[str, tuple[str, list[str], str | None]]:
    """Return {dest_path: (op, body_lines, src_path)} where op is 'add' or 'update'."""
    sections: dict[str, tuple[str, list[str], str | None]] = {}
    current: str | None = None
    for line in patch[:HYGIENE_MAX_CHARS].splitlines():
        if line in {"*** Begin Patch", "*** End Patch"}:
            continue
        header = re.fullmatch(r"\*\*\* (Add File|Update File|Delete File|Move to): (.+)", line)
        if header:
            kind, target = header[1], header[2].strip()
            if kind == "Delete File":
                current = None
            elif kind == "Move to" and current and current in sections:
                op, body, src = sections.pop(current)
                current = target
                sections[current] = (op, body, src)
            else:
                current = target
                sections.setdefault(current, ("add" if kind == "Add File" else "update", [], None if kind == "Add File" else target))
            continue
        if current is not None:
            sections[current][1].append(line)
    return sections


def merge_codex_patch(before_text: str, patch_text: str, rel_path: str) -> str | None:
    """Reconstruct full post-patch text for `rel_path` when Codex apply_patch hunks match cleanly."""
    norm_target = normalize_rel(rel_path)
    sections = _parse_codex_patch_sections(patch_text)
    matched = next((val for raw_p, val in sections.items() if normalize_rel(raw_p) == norm_target), None)
    if matched is None:
        return None
    op, body, _src = matched
    if op == "add":
        return "\n".join(line[1:] for line in body if line.startswith("+"))
    src_lines = before_text.splitlines()
    hunks: list[list[str]] = []
    cur: list[str] = []
    for line in body:
        if line.startswith("@@"):
            if cur:
                hunks.append(cur)
                cur = []
        elif line.startswith((" ", "+", "-")):
            cur.append(line)
    if cur:
        hunks.append(cur)
    if not hunks:
        return None
    result = list(src_lines)
    cursor = 0
    for hunk in hunks:
        old_chunk = [ln[1:] for ln in hunk if ln[0] in {" ", "-"}]
        new_chunk = [ln[1:] for ln in hunk if ln[0] in {" ", "+"}]
        if not old_chunk:
            return None
        found = -1
        for pos in range(cursor, len(result) - len(old_chunk) + 1):
            if result[pos : pos + len(old_chunk)] == old_chunk:
                found = pos
                break
        if found < 0:
            return None
        result[found : found + len(old_chunk)] = new_chunk
        cursor = found + len(new_chunk)
    trailing = "\n" if before_text.endswith("\n") else ""
    return "\n".join(result) + trailing


def hygiene_targets(payload: dict[str, Any], root: Path, cfg: HygieneConfig | None = None) -> list[str]:
    """Extract hygiene-eligible targets (code, tests, manifests, rules, migration globs)."""
    tool = str(payload.get("tool_name") or payload.get("toolName") or "").split(".")[-1].lower()
    args = payload.get("tool_input", payload.get("toolInput", {}))
    raw_paths: list[str] = []
    if tool in {"write", "edit", "multiedit"} and isinstance(args, dict):
        fp = args.get("file_path") or args.get("path")
        if isinstance(fp, str):
            raw_paths = [fp]
    elif tool == "apply_patch":
        patch = _patch_input(args)
        if patch:
            raw_paths = list(_parse_codex_patch_sections(patch))
    if not raw_paths:
        return []
    if cfg is None:
        try:
            cfg = load_config(root)
        except (HygieneConfigError, OSError, ValueError):
            cfg = HygieneConfig()
    out: list[str] = []
    for raw in raw_paths[:16]:
        rel = _safe_rel(raw, root)
        if not rel:
            continue
        if classify_hygiene_path(rel) in _HYGIENE_CATEGORIES or matches_any_migration_target(rel, cfg):
            out.append(rel)
    return sorted(set(out))[:8]


def _read_disk_text(root: Path, rel: str) -> str | None:
    checked = safe_relative_under(rel, root)
    if checked is None:
        return None
    _, full = checked
    try:
        raw = read_bounded_regular_bytes(full, limit=HYGIENE_MAX_CHARS, stop_at=root)
        return raw.decode("utf-8", errors="replace")[:HYGIENE_MAX_CHARS]
    except OSError:
        return None


def _mkey(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _inspect_complete(root: Path, rel: str, content: str, cfg: HygieneConfig) -> list[Finding]:
    cache = ParsedFileCache(root, overrides={rel: content})
    findings = _inspect_text(rel, content, cfg, cache)
    findings.extend(inspect_fallbacks_text(rel, content, cfg, cache))
    findings.extend(inspect_test_file(rel, content, cfg, cache))
    findings.extend(inspect_migrations_text(rel, content, cfg, cache))
    findings.extend(inspect_scaling_text(rel, content, cfg, cache))
    findings.extend(inspect_symlink_path_eq(rel, content, cache))
    findings.extend(inspect_layers_text(root, rel, content, cfg, cache))
    return findings


def _inspect_snippet(root: Path, rel: str, content: str, cfg: HygieneConfig) -> tuple[list[Finding], list[Finding]]:
    """Return (advisory_findings, metric_trackable_findings) without leaking dedented symbols into metrics."""
    cache = ParsedFileCache(root, overrides={rel: content})
    direct = _inspect_text(rel, content, cfg, cache)
    dedented_findings: list[Finding] = []
    if not direct and rel.endswith(".py"):
        dedented = textwrap.dedent(content)
        if dedented != content:
            dedented_findings = _inspect_text(rel, dedented, cfg)
    migration_findings = inspect_migrations_text(rel, content, cfg, cache)
    trackable = [*direct, *migration_findings]
    advisory = [*(dedented_findings or direct), *migration_findings]
    return advisory, trackable


def _filter_delta(after: list[Finding], before_metrics: dict[str, int]) -> list[Finding]:
    return [f for f in after if f.kind in BYPASS_RATCHET_KINDS or f.metric > before_metrics.get(_mkey(f.key()), before_metrics.get(f.key(), 0))]


def _apply_multiedit(existing: str | None, edits: list[Any]) -> tuple[str, bool]:
    if existing is None:
        return "\n".join(e["new_string"] for e in edits if isinstance(e, dict) and isinstance(e.get("new_string"), str))[:HYGIENE_MAX_CHARS], False
    text, all_applied, snippets = existing.replace("\r\n", "\n"), True, []
    for item in edits:
        if not isinstance(item, dict) or not isinstance(item.get("new_string"), str):
            continue
        new_n = item["new_string"].replace("\r\n", "\n")
        snippets.append(new_n)
        old_s = item.get("old_string")
        old_n = old_s.replace("\r\n", "\n") if isinstance(old_s, str) else ""
        if old_n and old_n in text:
            text = text.replace(old_n, new_n, -1 if item.get("replace_all") else 1)
        else:
            all_applied = False
    return (text if all_applied else "\n".join(snippets))[:HYGIENE_MAX_CHARS], all_applied


def _snapshot_before(root: Path, rel: str, existing: str | None, cfg: HygieneConfig) -> dict[str, Any]:
    if existing is None:
        return {"m": {}, "t": None, "d": None}
    prev = _inspect_complete(root, rel, existing, cfg)
    metrics: dict[str, int] = {}
    for f in prev:
        hk = _mkey(f.key())
        metrics[hk] = max(metrics.get(hk, 0), f.metric)
    t_raw = summarize_test_file(rel, existing, cfg)
    t_sum = {"e": t_raw["eff"], "s": t_raw["skips"], "h": 1, "f": {_mkey(k)[:8]: v for k, v in (t_raw.get("fns") or {}).items()}} if t_raw else None
    m_snap = parse_manifest(rel, existing) if classify_hygiene_path(rel) == "manifest" else None
    d_sum = {"rt": list(m_snap.runtime_deps), "dev": list(m_snap.dev_deps)} if m_snap and m_snap.parse_status == "ok" else None
    return {"m": metrics, "t": t_sum, "d": d_sum}


def _compare_manifest_snap(rel: str, before_snap: dict[str, Any] | None, after_text: str, cfg: HygieneConfig) -> list[Finding]:
    if classify_hygiene_path(rel) != "manifest":
        return []
    if before_snap is None:
        return inspect_manifest_diff(rel, None, after_text, cfg)
    after = parse_manifest(rel, after_text)
    if after is None or after.parse_status != "ok":
        return []
    prev_rt_list = list(before_snap.get("rt") or ())
    prev_rt, prev_all = set(prev_rt_list), set(prev_rt_list) | set(before_snap.get("dev") or ())
    prev_ov = {f.symbol: f.metric for f in inspect_manifest_overlaps(ManifestDeps(after.path, after.ecosystem, tuple(prev_rt_list)), cfg)}
    out = [Finding("deps", "dep_added_review", after.path, pkg, 1, 0, f"{after.path} adds runtime dependency '{pkg}'" + (f" (DEPRECATED: prefer {_DEPRECATED[pkg]})" if pkg in _DEPRECATED else "; verify stdlib alternative, exact package name, and maintenance"), "warning", 1) for pkg in sorted(set(after.runtime_deps) - prev_rt)]
    out.extend(Finding("deps", "dep_added_review", after.path, pkg, 1, 0, f"{after.path} adds deprecated dependency '{pkg}' (prefer {_DEPRECATED[pkg]})", "warning", 1) for pkg in sorted((set(after.dev_deps) - prev_all) & set(_DEPRECATED)))
    return out + [f for f in inspect_manifest_overlaps(after, cfg) if f.metric > prev_ov.get(f.symbol, 0)]


def _record_pre_snap(state: dict[str, Any] | None, call_id: str | None, snaps: dict[str, dict[str, Any]]) -> None:
    if state is None or not call_id or not snaps:
        return
    bucket = state.get("hygiene_pre")
    if not isinstance(bucket, dict):
        bucket = {}
    bucket[call_id] = snaps
    state["hygiene_pre"] = dict(list(bucket.items())[-16:])


def _format_bullets(findings: list[Finding]) -> str:
    bullets: list[str] = []
    seen: set[str] = set()
    for item in findings:
        line = f"- [{item.kind}] {item.message}"
        if line not in seen:
            seen.add(line)
            bullets.append(line)
        if len(bullets) >= 6:
            break
    if not bullets:
        return ""
    text = "\n".join([HYGIENE_HEADER, *bullets])
    return text[:900] if len(text) <= 900 else text[:865] + "\n输出已截断；未显示来源与关系仍待核验，不代表不存在。"


def _read_existing(root: Path, rel: str, scan_rows: dict[str, dict[str, Any]]) -> str | None:
    existing = scan_rows.get(rel, {}).get("text")
    return existing if isinstance(existing, str) else _read_disk_text(root, rel)


def _eval_pre(tool: str, args: Any, root: Path, focus: list[str], scan_rows: dict[str, dict[str, Any]], cfg: HygieneConfig, state: dict[str, Any] | None, call_id: str | None) -> tuple[list[Finding], list[tuple[str, list[Finding], list[Finding], str, bool]]]:
    snaps: dict[str, dict[str, Any]] = {}
    emitted: list[Finding] = []
    obs: list[tuple[str, list[Finding], list[Finding], str, bool]] = []
    if tool == "apply_patch":
        sections = _parse_codex_patch_sections(_patch_input(args))
        by_rel = {_safe_rel(raw_p, root): val for raw_p, val in sections.items()}
        for path in focus:
            entry = by_rel.get(path)
            src_rel = (_safe_rel(entry[2], root) if (entry and entry[2]) else None) or path
            existing = _read_existing(root, src_rel, scan_rows)
            snaps[path] = _snapshot_before(root, path, existing, cfg)
            if entry and entry[0] == "add":
                content = "\n".join(ln[1:] for ln in entry[1] if ln.startswith("+"))[:HYGIENE_MAX_CHARS]
                if content:
                    active = _inspect_complete(root, path, content, cfg)
                    file_emitted = list(active)
                    if classify_hygiene_path(path) == "manifest":
                        file_emitted.extend(inspect_manifest_diff(path, existing, content, cfg))
                    emitted.extend(file_emitted)
                    obs.append((path, file_emitted, active, content, True))
        _record_pre_snap(state, call_id, snaps)
        return emitted, obs
    if not isinstance(args, dict):
        return [], []
    for path in focus:
        existing = _read_existing(root, path, scan_rows)
        snap = _snapshot_before(root, path, existing, cfg)
        snaps[path] = snap
        content, is_complete = "", False
        if tool == "write" and isinstance(args.get("content"), str):
            content, is_complete = args["content"][:HYGIENE_MAX_CHARS], True
        elif tool == "edit" and isinstance(args.get("new_string"), str):
            old_s, new_s = args.get("old_string"), args["new_string"]
            ex_n = existing.replace("\r\n", "\n") if isinstance(existing, str) else None
            old_n = old_s.replace("\r\n", "\n") if isinstance(old_s, str) else ""
            if ex_n is not None and old_n and old_n in ex_n:
                content, is_complete = ex_n.replace(old_n, new_s.replace("\r\n", "\n"), -1 if args.get("replace_all") else 1)[:HYGIENE_MAX_CHARS], True
            else:
                content, is_complete = new_s[:HYGIENE_MAX_CHARS], False
        elif tool == "multiedit" and isinstance(args.get("edits"), list):
            content, is_complete = _apply_multiedit(existing, args["edits"])
        if not content:
            continue
        if is_complete:
            active = _inspect_complete(root, path, content, cfg)
            file_emitted = _filter_delta(active, snap["m"])
            if isinstance(existing, str):
                file_emitted.extend(inspect_test_diff(path, existing, content, cfg, is_complete_pair=True))
            if classify_hygiene_path(path) == "manifest":
                file_emitted.extend(inspect_manifest_diff(path, existing, content, cfg))
            emitted.extend(file_emitted)
            obs.append((path, file_emitted, active, content, True))
        else:
            file_emitted, metric_emitted = _inspect_snippet(root, path, content, cfg)
            emitted.extend(file_emitted)
            obs.append((path, metric_emitted, [], content, False))
    _record_pre_snap(state, call_id, snaps)
    return emitted, obs


def _eval_post(tool: str, args: Any, root: Path, focus: list[str], scan_rows: dict[str, dict[str, Any]], cfg: HygieneConfig, state: dict[str, Any] | None, call_id: str | None) -> tuple[list[Finding], list[tuple[str, list[Finding], list[Finding], str, bool]]]:
    pre_bucket = state.get("hygiene_pre") if isinstance(state, dict) else None
    pre_snap = pre_bucket.pop(call_id, None) if isinstance(pre_bucket, dict) and call_id else None
    patch_ops = {_safe_rel(p, root): val[0] for p, val in _parse_codex_patch_sections(_patch_input(args)).items()} if tool == "apply_patch" else {}
    emitted: list[Finding] = []
    obs: list[tuple[str, list[Finding], list[Finding], str, bool]] = []
    for path in focus:
        if not (content := _read_existing(root, path, scan_rows)):
            continue
        after = _inspect_complete(root, path, content, cfg)
        file_emitted: list[Finding] = []
        if isinstance(pre_snap, dict) and path in pre_snap:
            file_emitted.extend(_filter_delta(after, pre_snap[path].get("m") or {}))
            file_emitted.extend(compare_test_summaries(path, pre_snap[path].get("t"), content, cfg))
            file_emitted.extend(_compare_manifest_snap(path, pre_snap[path].get("d"), content, cfg))
        elif (tool == "apply_patch" and patch_ops.get(path) == "add") or (state is None and tool == "write"):
            file_emitted.extend(after)
            if classify_hygiene_path(path) == "manifest":
                file_emitted.extend(inspect_manifest_diff(path, None, content, cfg))
        else:
            file_emitted.extend(f for f in after if f.kind in BYPASS_RATCHET_KINDS)
        emitted.extend(file_emitted)
        obs.append((path, file_emitted, after, content, True))
    return emitted, obs


def evaluate_edit_hygiene(
    event: str,
    payload: dict[str, Any],
    root: Path,
    focus: list[str],
    scan_rows: dict[str, dict[str, Any]],
    state: dict[str, Any] | None = None,
    call_id: str | None = None,
) -> str:
    """Evaluate edit-boundary hygiene for Claude (Pre+Post) and Codex apply_patch (Post full-file)."""
    if event not in {"PreToolUse", "PostToolUse"} or not focus:
        return ""
    try:
        cfg = load_config(root)
    except (HygieneConfigError, OSError, ValueError):
        cfg = HygieneConfig()
    tool = str(payload.get("tool_name") or payload.get("toolName") or "").split(".")[-1].lower()
    args = payload.get("tool_input", payload.get("toolInput", {}))
    fn = _eval_pre if event == "PreToolUse" else _eval_post
    findings, obs = fn(tool, args, root, focus, scan_rows, cfg, state, call_id)
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
    if session_id and obs:
        for rel_path, file_emitted, active, after_text, complete_active in obs:
            try:
                record_edit_adoption(
                    session_id,
                    rel_path,
                    emitted=file_emitted,
                    active=active,
                    after_text=after_text,
                    event_source=event,
                    call_id=call_id,
                    complete_active=complete_active,
                )
            except (OSError, ValueError, TypeError):
                continue
    return _format_bullets(findings)
