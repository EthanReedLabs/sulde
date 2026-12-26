"""Swarm worker S1 brief generator (<= 400 chars, pure stdlib, advisory-v1)."""

from __future__ import annotations

import argparse, hashlib, importlib.util, json, re, sys
from pathlib import Path, PurePosixPath
from typing import Any


def _load_mod(name: str, rel_path: str):
    if name in sys.modules:
        return sys.modules[name]
    target = Path(__file__).resolve().parents[2] / rel_path
    spec = importlib.util.spec_from_file_location(name, target)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {name}: {target}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


try:
    from sulde.advisory import dispatch_toggle as _dispatch_toggle
    from sulde.advisory import verification_taxonomy as _taxonomy
    from sulde.platform import path_guard as _path_guard
except ImportError:
    _dispatch_toggle = _load_mod("sulde.advisory.dispatch_toggle", "sulde/advisory/dispatch_toggle.py")
    _taxonomy = _load_mod("sulde.advisory.verification_taxonomy", "sulde/advisory/verification_taxonomy.py")
    _path_guard = _load_mod("sulde.platform.path_guard", "sulde/platform/path_guard.py")

SCHEMA = "sulde-worker-brief-v1"
MAX_SNIPPET_CHARS, MIN_SNIPPET_CHARS, MAX_LESSONS_BYTES = 400, 120, 256 * 1024
DEFAULT_LESSONS_REL = ".sulde/lessons.md"
MODEL_SELECTION_OWNER = _taxonomy.MODEL_SELECTION_OWNER
_ALLOWED_PARAMS = frozenset({"paths", "stack", "problem_classes", "lessons_path", "max_chars"})
_CIRCLED_TO_INT = {"①": 1, "②": 2, "③": 3, "④": 4, "⑤": 5, "⑥": 6, "⑦": 7}
_INT_TO_CIRCLED = {v: k for k, v in _CIRCLED_TO_INT.items()}
_CLASS_KEYS = {
    1: "point_defect", 2: "architecture_topology", 3: "contract_drift", 4: "consistency_resilience",
    5: "platform_delivery", 6: "observability_blindspot", 7: "cross_cutting_baseline",
}
_KEY_TO_CLASS = {v: k for k, v in _CLASS_KEYS.items()}
_EXT_TAGS: dict[str, tuple[str, ...]] = {
    ".py": ("python",), ".ts": ("typescript", "ts"), ".tsx": ("typescript", "tsx", "react", "ui"),
    ".js": ("javascript", "js"), ".jsx": ("javascript", "jsx", "react", "ui"),
    ".sql": ("sqlite", "sql", "db"), ".sqlite": ("sqlite", "db"), ".sqlite3": ("sqlite", "db"),
    ".db": ("sqlite", "db"), ".go": ("go",), ".rs": ("rust",), ".java": ("java",), ".kt": ("kotlin",),
    ".sh": ("shell", "bash"), ".ps1": ("powershell", "windows"),
    ".yaml": ("yaml", "config"), ".yml": ("yaml", "config"), ".json": ("json", "config"), ".md": ("docs", "markdown"),
}
_GENERIC_TAGS = frozenset({"all", "global", "general", "universal", "always", "s1", "v1", "v2"})
_S1_CHECKLIST = ("V1: 静态编译/Schema/路径与LF/零模型名", "V2: 单测正反例与边界不变量", "禁止双边假Mock充V3（S2统一实跑V3-V7）")
_FOOTER = "S1自检: V1静态/Schema/LF + V2单测正反例; 禁止双边假Mock充V3"
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*$")
_TAG_LINE_RE = re.compile(r"^\s*tags?\s*:\s*(.+?)\s*$", re.IGNORECASE)
_BRACKET_TAGS_RE = re.compile(r"\[([^\[\]]{1,80})\]")
_PAREN_TAGS_RE = re.compile(r"\(\s*tags?\s*:\s*([^()]{1,80})\)", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,31}|[\u4e00-\u9fff]{2,8}|[①②③④⑤⑥⑦]")


def _has_ctrl(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)

def _split_tags(raw: str) -> set[str]:
    return {tok.strip().lower() for tok in re.split(r"[,|/;\s]+", raw) if tok.strip()}

def _extract_tokens(text: str) -> set[str]:
    tokens = {m.group(0).lower() for m in _TOKEN_RE.finditer(text)}
    return tokens | {p for t in tokens if "-" in t or "_" in t for p in re.split(r"[-_]+", t) if len(p) >= 2}

def _validate_rel_path(value: Any) -> str:
    if type(value) is not str or not value or len(value) > 1024 or "\\" in value or ":" in value or value.startswith("/") or _has_ctrl(value) or any(p in ("", ".", "..") for p in value.split("/")):
        raise ValueError("path is not canonical relative POSIX")
    return value


def _normalize_classes(raw: Any) -> list[int]:
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValueError("problem_classes must be a list or tuple")
    indices: set[int] = set()
    for item in raw:
        if type(item) is int and item in _CLASS_KEYS:
            indices.add(item)
        elif type(item) is str and item.strip() in _CIRCLED_TO_INT:
            indices.add(_CIRCLED_TO_INT[item.strip()])
        elif type(item) is str and item.strip() in _KEY_TO_CLASS:
            indices.add(_KEY_TO_CLASS[item.strip()])
        else:
            raise ValueError("problem_classes entries must be 1..7, ①-⑦, or canonical class key")
    return sorted(indices)


def _normalize_stack(raw: Any) -> list[str]:
    if raw is None:
        return []
    if type(raw) is str:
        if _has_ctrl(raw):
            raise ValueError("stack cannot contain control characters")
        return sorted(_split_tags(raw))
    if isinstance(raw, bytes) or not isinstance(raw, (list, tuple)):
        raise ValueError("stack must be a string or list of strings")
    out: set[str] = set()
    for item in raw:
        if type(item) is not str or not item.strip() or _has_ctrl(item):
            raise ValueError("stack entries must be non-empty printable strings")
        out.update(_split_tags(item))
    return sorted(out)


def _infer_tags(paths: list[str], stack: list[str], classes: list[int], layers: list[str]) -> set[str]:
    tags: set[str] = set(stack) | {lid.lower() for lid in layers}
    for rel in paths:
        pure = PurePosixPath(rel)
        tags.update(_EXT_TAGS.get(pure.suffix.lower(), ()))
        for part in pure.parts:
            stem = part.rsplit(".", 1)[0] if "." in part else part
            tags.update(tok for tok in re.split(r"[^a-zA-Z0-9]+", stem.lower()) if len(tok) >= 2)
    for idx in classes:
        key = _CLASS_KEYS[idx]
        tags.update({key, f"class{idx}", f"c{idx}", _INT_TO_CIRCLED[idx], *(p for p in key.split("_") if len(p) >= 2)})
    return tags


def _parse_lessons(text: str) -> list[dict[str, Any]]:
    rules, in_fence, section_tags = [], False, set()
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped:
            continue
        if (heading := _HEADING_RE.match(raw_line)):
            h_text = heading.group(1)
            section_tags = _extract_tokens(h_text) | {t for m in _BRACKET_TAGS_RE.finditer(h_text) for t in _split_tags(m.group(1))}
            continue
        if (tag_line := _TAG_LINE_RE.match(raw_line)):
            section_tags.update(_split_tags(tag_line.group(1)))
            continue
        if not (bullet := _BULLET_RE.match(raw_line)):
            continue
        body = bullet.group(1)
        explicit = {t for rx in (_BRACKET_TAGS_RE, _PAREN_TAGS_RE) for m in rx.finditer(body) for t in _split_tags(m.group(1))}
        clean = re.sub(r"\s+", " ", _PAREN_TAGS_RE.sub("", re.sub(r"^(?:\[[^\[\]]{1,80}\]\s*)+", "", body)).strip())
        if clean:
            inherited = set() if explicit else section_tags
            tags = explicit | inherited
            rules.append({"idx": len(rules), "text": clean, "tags": tags, "explicit": explicit, "tokens": tags | _extract_tokens(clean)})
    return rules


def _read_lessons(root: Path, lessons_rel: str, *, budget: Any | None) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    checked = _path_guard.safe_relative_under(lessons_rel, root)
    if checked is None:
        raise ValueError("unsafe lessons_path outside root or via symlink")
    rel_posix, target = checked
    try:
        target.lstat()
    except FileNotFoundError:
        return [], {"path": rel_posix, "availability": "missing", "sha256": None, "rules_total": 0}, "partial"
    except OSError as exc:
        raise ValueError("unreadable lessons_path") from exc
    try:
        raw = _path_guard.read_bounded_regular_bytes(target, limit=MAX_LESSONS_BYTES, stop_at=root)
        text = raw.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError("lessons_path must be a bounded regular UTF-8 file") from exc
    if budget is not None:
        budget.reserve(paths=1, read_bytes=len(raw))
    rules = _parse_lessons(text)
    return rules, {"path": rel_posix, "availability": "available", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), "rules_total": len(rules)}, "complete"


def _select_rules(rules: list[dict[str, Any]], tags: set[str], paths: list[str]) -> list[dict[str, Any]]:
    stems = {PurePosixPath(p).stem.lower() for p in paths}
    scored = [
        {**r, "score": s}
        for r in rules
        if (s := 5 * len(r["explicit"] & tags) + 2 * len(r["tokens"] & tags) + (4 if any(len(st) >= 3 and st in r["text"].lower() for st in stems) else 0) + (1 if r["explicit"] & _GENERIC_TAGS else 0)) > 0
    ]
    return sorted(scored, key=lambda item: (-item["score"], item["idx"]))[:3]


def _render_snippet(selected: list[dict[str, Any]], s2_layers: list[str], max_chars: int, availability: str) -> str:
    header = f"# S1 Brief (V1+V2 | S2:{'+'.join(s2_layers)})" if s2_layers else "# S1 Brief (V1+V2)"
    budget, lines, used = max_chars - len(header) - len(_FOOTER) - 2, [header], 0
    for item in selected:
        sep = 1 if len(lines) > 1 else 0
        avail = budget - used - sep
        if avail < 12:
            break
        cand = f"- {item['text']}"
        cand = cand[: avail - 1].rstrip() + "…" if len(cand) > avail else cand
        lines.append(cand)
        used += sep + len(cand)
    if not selected and availability == "missing" and budget >= 26:
        lines.append("- 避坑库缺失(.sulde/lessons.md)")
    lines.append(_FOOTER)
    return "\n".join(lines)


def build_worker_brief(root: Path, params: dict[str, Any], budget: Any | None = None) -> dict[str, Any]:
    """Build a bounded <=400-char S1 worker brief from .sulde/lessons.md and V1-V7 taxonomy."""
    if type(params) is not dict:
        raise ValueError("parameters must be a dict")
    _taxonomy.reject_forbidden_model_keys(params, context="worker_brief")
    if (unknown := set(params) - _ALLOWED_PARAMS):
        raise ValueError(f"unexpected parameter(s): {', '.join(sorted(unknown))}")
    root_path = Path(root)
    if not root_path.is_dir() or _path_guard.is_reparse_or_symlink(root_path):
        raise ValueError("project root must be a regular directory")
    decision = _dispatch_toggle.resolve_task_dispatch(cwd=root_path)
    if not decision["enabled"]:
        return {
            "schema": SCHEMA,
            "status": "disabled",
            "reason": "task_dispatch_disabled",
            "business_authority": False,
            "execution_authority": "none_advisory_v1",
            "model_coupling": "none_external_only",
            "model_selection_owner": MODEL_SELECTION_OWNER,
            "task_dispatch": decision,
            "re_enable": _dispatch_toggle.re_enable_hint(decision),
            "snippet": "",
            "snippet_chars": 0,
        }
    max_chars = MAX_SNIPPET_CHARS if params.get("max_chars") is None else params["max_chars"]
    if type(max_chars) is not int or not (MIN_SNIPPET_CHARS <= max_chars <= MAX_SNIPPET_CHARS):
        raise ValueError("max_chars must be an integer between 120 and 400")
    raw_paths = params.get("paths")
    if raw_paths is not None and (isinstance(raw_paths, (str, bytes)) or not isinstance(raw_paths, (list, tuple))):
        raise ValueError("paths must be a list or tuple of relative POSIX paths")
    norm_paths = sorted({_validate_rel_path(p) for p in (raw_paths or ())})
    norm_stack, norm_classes = _normalize_stack(params.get("stack")), _normalize_classes(params.get("problem_classes"))
    lessons_rel = DEFAULT_LESSONS_REL if params.get("lessons_path") is None else params["lessons_path"]
    if type(lessons_rel) is not str or not lessons_rel.strip() or _has_ctrl(lessons_rel):
        raise ValueError("lessons_path must be a non-empty printable string")
    rules, lessons_source, coverage = _read_lessons(root_path, lessons_rel, budget=budget)
    tax = _taxonomy.plan_verification_taxonomy(problem_classes=norm_classes, changed_paths=norm_paths)
    required_layers, s2_layers = list(tax["required_layers"]), list(tax["stage_plan"]["S2"]["layers"])
    inferred_tags = _infer_tags(norm_paths, norm_stack, norm_classes, required_layers)
    selected = _select_rules(rules, inferred_tags, norm_paths)
    snippet = _render_snippet(selected, s2_layers, max_chars, lessons_source["availability"])
    return {
        "schema": SCHEMA, "business_authority": False, "execution_authority": "none_advisory_v1",
        "model_coupling": "none_external_only", "model_selection_owner": MODEL_SELECTION_OWNER,
        "coverage": coverage, "paths": norm_paths, "inferred_tags": sorted(inferred_tags),
        "problem_classes": [{"index": i, "key": _CLASS_KEYS[i]} for i in norm_classes],
        "lessons_source": lessons_source, "matched_rules": [{"rule": r["text"], "tags": sorted(r["tags"]), "score": r["score"]} for r in selected],
        "s1_checklist": list(_S1_CHECKLIST), "required_layers": required_layers,
        "s2_deferred_layers": s2_layers, "snippet": snippet, "snippet_chars": len(snippet), "max_chars": max_chars,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate <=400-char S1 swarm worker brief (advisory-v1).")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--input-json", default="{}")
    args = parser.parse_args(argv)
    try:
        if len(args.input_json.encode("utf-8")) > 65536:
            raise ValueError("input byte limit")
        print(json.dumps(build_worker_brief(args.root, json.loads(args.input_json)), ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError) as exc:
        print(json.dumps({"schema": SCHEMA, "status": "unavailable", "reason": type(exc).__name__, "business_authority": False, "execution_authority": "none_advisory_v1"}, ensure_ascii=False, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
