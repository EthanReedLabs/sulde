"""AST + lexical structural anti-bloat scanner, ratchet baseline, and fast edit hook helper."""

from __future__ import annotations

import ast, json, os, re, tempfile
from dataclasses import dataclass, replace
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Iterable

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, config_from_mapping, is_reparse_or_symlink
from sulde.hygiene._cache import ALL_CODE_EXTS, NON_PYTHON_EXTS, ParsedFileCache, normalize_rel, parse_ast_safe, strip_brace_code

BASELINE_SCHEMA = "sulde-hygiene-baseline-v1"
LEGACY_STRUCTURE_KINDS = frozenset({"file_too_long", "function_too_long", "nesting_too_deep", "duplicate_helper", "forbidden_stitching"})
BYPASS_RATCHET_KINDS = frozenset({"migration_banned_ref", "test_assertion_weakened"})
_NESTING_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try) + ((ast.Match,) if hasattr(ast, "Match") else ())
_BRACE_FN_RE = re.compile(r"^\s*(?:export\s+)?(?:public|private|protected|internal|async|suspend|override|static|\s)*(?:function|fun|func|fn)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\(")


@dataclass(frozen=True)
class StaleBaselineEntry:
    key: str; kind: str; path: str; symbol: str; baseline_metric: int; current_metric: int; reason: str
    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "kind": self.kind, "path": self.path, "symbol": self.symbol, "baseline_metric": self.baseline_metric, "current_metric": self.current_metric, "reason": self.reason}

@dataclass(frozen=True)
class RatchetResult:
    passed: bool; new_violations: tuple[Finding, ...]; regressed_violations: tuple[tuple[Finding, int], ...]; grandfathered: tuple[Finding, ...]; improved: tuple[tuple[Finding, int], ...]; unbaselined: tuple[Finding, ...] = (); stale_entries: tuple[StaleBaselineEntry, ...] = (); stale_findings: tuple[Finding, ...] = ()
    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "new_violations": [i.to_dict() for i in self.new_violations], "regressed_violations": [{**i.to_dict(), "baseline_metric": old} for i, old in self.regressed_violations], "grandfathered_count": len(self.grandfathered), "improved_count": len(self.improved), "unbaselined": [i.to_dict() for i in self.unbaselined], "unbaselined_count": len(self.unbaselined), "stale_entries": [e.to_dict() for e in self.stale_entries], "stale_count": len(self.stale_entries), "stale_removed_count": sum(1 for e in self.stale_entries if e.reason == "removed"), "stale_reduced_count": sum(1 for e in self.stale_entries if e.reason == "reduced")}


def _sf(kind: str, path: str, symbol: str, metric: int, limit: int, msg: str, line: int = 1) -> Finding:
    return Finding("structure", kind, path, symbol, metric, limit, msg, line=line)


def _coerce_config(config: HygieneConfig | dict[str, Any] | None) -> HygieneConfig:
    return config if isinstance(config, HygieneConfig) else config_from_mapping(config)


def _matches_owner(rel: str, owner: str) -> bool:
    norm, mod = rel.replace("\\", "/"), owner.replace(".", "/")
    return norm in {owner, f"{mod}.py", f"{mod}/__init__.py"} or norm.endswith(f"/{mod}.py")


def _max_nesting(stmts: list[ast.stmt], depth: int = 0) -> int:
    best = depth
    for node in stmts:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) or not isinstance(node, _NESTING_NODES):
            continue
        nxt, best = depth + 1, max(best, depth + 1)
        branches = [getattr(node, a) for a in ("body", "orelse", "finalbody") if isinstance(getattr(node, a, None), list)] + [x.body for a in ("handlers", "cases") for x in (getattr(node, a, ()) or ()) if isinstance(x.body, list)]
        for ch in branches:
            best = max(best, _max_nesting(ch, depth if (isinstance(node, ast.If) and ch is node.orelse and len(ch) == 1 and isinstance(ch[0], ast.If)) else nxt))
    return best


def _stitching_calls(tree: ast.AST) -> dict[str, tuple[int, int]]:
    imp_run, imp_sys, counts = False, False, {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {"runpy", "sys"}:
            imp_run |= node.module == "runpy" and any(a.name == "run_path" for a in node.names)
            imp_sys |= node.module == "sys" and any(a.name == "path" for a in node.names)
        if not isinstance(node, ast.Call):
            continue
        func, pat = node.func, None
        if (isinstance(func, ast.Attribute) and func.attr == "run_path" and isinstance(func.value, ast.Name) and func.value.id == "runpy") or (imp_run and isinstance(func, ast.Name) and func.id == "run_path"):
            pat = "runpy.run_path"
        elif isinstance(func, ast.Attribute) and func.attr in {"insert", "append"} and ((isinstance(t := func.value, ast.Attribute) and t.attr == "path" and isinstance(t.value, ast.Name) and t.value.id == "sys") or (imp_sys and isinstance(t, ast.Name) and t.id == "path")):
            pat = f"sys.path.{func.attr}"
        counts.setdefault(pat, []).append(getattr(node, "lineno", 1)) if pat else None
    return {pat: (len(lines), min(lines)) for pat, lines in counts.items()}


def _inspect_python(rel: str, content: str, cfg: HygieneConfig, cache: ParsedFileCache | None = None) -> list[Finding]:
    n_lines = len(cache.get_lines(rel)) if cache is not None else len(content.splitlines())
    findings = [_sf("file_too_long", rel, "<file>", n_lines, cfg.max_file_lines, f"{rel} has {n_lines} lines (limit {cfg.max_file_lines})")] if n_lines > cfg.max_file_lines else []
    if (tree := cache.get_ast(rel) if cache is not None else parse_ast_safe(content, rel)) is None:
        return findings

    def visit(body: list[ast.stmt], prefix: str = "") -> None:
        for node in body:
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not prefix and node.name in cfg.canonical_helpers and not _matches_owner(rel, cfg.canonical_helpers[node.name]):
                findings.append(_sf("duplicate_helper", rel, node.name, 1, 0, f"Duplicate canonical helper '{node.name}' (owner: {cfg.canonical_helpers[node.name]})", node.lineno))
            qual = f"{prefix}{node.name}"
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if (span := (getattr(node, "end_lineno", node.lineno) or node.lineno) - node.lineno + 1) > cfg.max_function_lines:
                    findings.append(_sf("function_too_long", rel, qual, span, cfg.max_function_lines, f"{rel}:{node.lineno} {qual} is {span} lines (limit {cfg.max_function_lines})", node.lineno))
                if (depth := _max_nesting(node.body)) > cfg.max_nesting_depth:
                    findings.append(_sf("nesting_too_deep", rel, qual, depth, cfg.max_nesting_depth, f"{rel}:{node.lineno} {qual} nesting depth is {depth} (limit {cfg.max_nesting_depth})", node.lineno))
            visit(node.body, f"{qual}.")

    visit(tree.body)
    if not any(fnmatch(rel, p) or rel == p for p in cfg.stitching_allowlist):
        findings.extend(_sf("forbidden_stitching", rel, pat, cnt, 0, f"{rel}:{ln} uses forbidden stitching '{pat}' ({cnt}x)", ln) for pat, (cnt, ln) in sorted(_stitching_calls(tree).items()))
    return findings


def _inspect_brace_code(rel: str, content: str, cfg: HygieneConfig, cache: ParsedFileCache | None = None) -> list[Finding]:
    n_lines = len(cache.get_lines(rel)) if cache is not None else len(content.splitlines())
    findings = [_sf("file_too_long", rel, "<file>", n_lines, cfg.max_file_lines, f"{rel} has {n_lines} lines (limit {cfg.max_file_lines})")] if n_lines > cfg.max_file_lines else []
    cleaned, active, depth = (cache.get_brace_cleaned(rel) if cache is not None else strip_brace_code(content)), None, 0
    for idx, line in enumerate(cleaned, 1):
        if match := _BRACE_FN_RE.match(line):
            name = match.group(1)
            if name in cfg.canonical_helpers and not _matches_owner(rel, cfg.canonical_helpers[name]):
                findings.append(_sf("duplicate_helper", rel, name, 1, 0, f"Duplicate canonical helper '{name}' (owner: {cfg.canonical_helpers[name]})", idx))
            active = (name, idx, depth, 0) if active is None and "{" in line else active
        depth += line.count("{")
        if active is not None:
            name, start, base, max_rel = active
            max_rel, depth = max(max_rel, depth - base - 1), max(0, depth - line.count("}"))
            if depth <= base:
                if idx - start + 1 > cfg.max_function_lines:
                    findings.append(_sf("function_too_long", rel, name, idx - start + 1, cfg.max_function_lines, f"{rel}:{start} {name} is {idx - start + 1} lines (limit {cfg.max_function_lines})", start))
                if max_rel > cfg.max_nesting_depth:
                    findings.append(_sf("nesting_too_deep", rel, name, max_rel, cfg.max_nesting_depth, f"{rel}:{start} {name} nesting depth is {max_rel} (limit {cfg.max_nesting_depth})", start))
                active = None
            else:
                active = (name, start, base, max_rel)
        else:
            depth = max(0, depth - line.count("}"))
    return findings


def _inspect_text(rel: str, content: str, cfg: HygieneConfig, cache: ParsedFileCache | None = None) -> list[Finding]:
    norm, ext = normalize_rel(rel), Path(normalize_rel(rel)).suffix.lower()
    return _inspect_python(norm, content, cfg, cache) if ext == ".py" else (_inspect_brace_code(norm, content, cfg, cache) if ext in NON_PYTHON_EXTS else [])

def inspect_edit_hygiene(path: str | Path, content: str, config: HygieneConfig | dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return [item.to_dict() for item in _inspect_text(Path(path).as_posix(), content, _coerce_config(config))]

def scan_structure(root: Path, config: HygieneConfig | dict[str, Any] | None = None, files: Iterable[Path | str] | None = None, *, cache: ParsedFileCache | None = None) -> list[Finding]:
    cfg, fc = _coerce_config(config), cache or ParsedFileCache(root)
    rels = sorted({normalize_rel(Path(i).resolve().relative_to(fc.root) if Path(i).is_absolute() else i) for i in files}) if files is not None else sorted(p.relative_to(fc.root).as_posix() for p in fc.walk(set(cfg.exclude_dirs)) if p.suffix.lower() in ALL_CODE_EXTS)
    return sorted((item for rel in rels if (text := fc.get_text(rel)) is not None for item in _inspect_text(rel, text, cfg, fc)), key=lambda f: (f.path, f.line, f.kind, f.symbol))

def build_baseline(findings: Iterable[Finding], *, recorded_kinds: Iterable[str] | None = None) -> dict[str, Any]:
    entries, seen = {}, set(LEGACY_STRUCTURE_KINDS) | set(recorded_kinds or ())
    for item in sorted(findings, key=lambda f: f.key()):
        if item.kind in BYPASS_RATCHET_KINDS:
            continue
        seen.add(item.kind)
        if (prev := entries.get(item.key())) is None or item.metric > prev["metric"]:
            entries[item.key()] = {"kind": item.kind, "path": item.path, "symbol": item.symbol, "metric": item.metric}
    return {"schema": BASELINE_SCHEMA, "recorded_kinds": sorted(seen - BYPASS_RATCHET_KINDS), "entries": entries}

def load_baseline(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise HygieneConfigError(f"cannot read baseline {path}: {error}") from error
    if not isinstance(payload, dict) or payload.get("schema") != BASELINE_SCHEMA or not isinstance(payload.get("entries"), dict) or ((rk := payload.get("recorded_kinds")) is not None and (not isinstance(rk, list) or any(not isinstance(k, str) for k in rk))):
        raise HygieneConfigError(f"invalid baseline schema in {path}")
    return payload

def save_baseline(path: Path, baseline: dict[str, Any]) -> None:
    if is_reparse_or_symlink(path) or is_reparse_or_symlink(path.parent):
        raise HygieneConfigError(f"refusing symlinked baseline path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = -1
            handle.write(json.dumps(baseline, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise

def baseline_recorded_kinds(baseline: dict[str, Any]) -> set[str]:
    return set(LEGACY_STRUCTURE_KINDS) if baseline.get("recorded_kinds") is None else set(baseline["recorded_kinds"])

def prune_baseline(baseline: dict[str, Any], stale_entries: Iterable[StaleBaselineEntry]) -> tuple[dict[str, Any], int]:
    if not isinstance(raw_entries := baseline.get("entries"), dict):
        raise HygieneConfigError("baseline missing 'entries' mapping")
    entries, changed = dict(raw_entries), 0
    for entry in stale_entries:
        rec = entries.get(entry.key)
        if not isinstance(rec, dict) or isinstance(rec.get("metric"), bool) or not isinstance(rec.get("metric"), int):
            continue
        if entry.reason == "removed":
            del entries[entry.key]
            changed += 1
        elif entry.reason == "reduced" and not isinstance(entry.current_metric, bool) and isinstance(entry.current_metric, int) and 0 <= entry.current_metric < rec["metric"]:
            entries[entry.key] = {**rec, "metric": entry.current_metric}
            changed += 1
    return {**baseline, "entries": entries}, changed

def evaluate_ratchet(current: Iterable[Finding], baseline: dict[str, Any], *, strict_unbaselined: bool = False, fail_on_stale: bool = False, scoped_kinds: Iterable[str] | None = None, scoped_paths: Iterable[str] | None = None) -> RatchetResult:
    if not isinstance(entries := baseline.get("entries"), dict):
        raise HygieneConfigError("baseline missing 'entries' mapping")
    current_items = tuple(current)
    current_by_key: dict[str, Finding] = {}
    for item in current_items:
        if (prev := current_by_key.get(k := item.key())) is None or item.metric > prev.metric:
            current_by_key[k] = item
    recorded, new_v, regressed, grandfathered, improved, unbaselined = baseline_recorded_kinds(baseline), [], [], [], [], []
    for item in current_items:
        if item.kind in BYPASS_RATCHET_KINDS:
            new_v.append(item)
        elif item.kind not in recorded:
            (new_v.append(replace(item, severity="error")) if strict_unbaselined else unbaselined.append(replace(item, severity="warning")))
        elif not isinstance((rec := entries.get(item.key())), dict) or isinstance(rec.get("metric"), bool) or not isinstance(rec.get("metric"), int):
            new_v.append(item)
        elif item.metric > rec["metric"]:
            regressed.append((item, rec["metric"]))
        else:
            grandfathered.append(item)
            improved.append((item, rec["metric"])) if item.metric < rec["metric"] else None
    eff_kinds = recorded if scoped_kinds is None else (recorded & set(scoped_kinds))
    eff_paths = None if scoped_paths is None else {normalize_rel(p) for p in scoped_paths}
    stale_entries, stale_findings, stale_sev = [], [], ("error" if fail_on_stale else "warning")
    for key, rec in sorted(entries.items()):
        if not isinstance(rec, dict) or isinstance(b_metric := rec.get("metric"), bool) or not isinstance(b_metric, int):
            continue
        kind, path, symbol = rec.get("kind"), rec.get("path"), rec.get("symbol")
        if not (isinstance(kind, str) and isinstance(path, str) and isinstance(symbol, str)) or kind not in eff_kinds:
            continue
        if eff_paths is not None and normalize_rel(path) not in eff_paths:
            continue
        cur = current_by_key.get(key)
        if cur is None:
            e = StaleBaselineEntry(key, kind, path, symbol, b_metric, 0, "removed")
            msg = f"{path} {symbol} ({kind}) fixed/removed (baseline={b_metric}, current=0); run 'sulde-hygiene check --ratchet --prune-stale'"
        elif cur.metric < b_metric:
            e = StaleBaselineEntry(key, kind, path, symbol, b_metric, cur.metric, "reduced")
            msg = f"{path} {symbol} ({kind}) reduced (baseline={b_metric} -> current={cur.metric}); run 'sulde-hygiene check --ratchet --prune-stale'"
        else:
            continue
        stale_entries.append(e)
        stale_findings.append(Finding("ratchet", "stale_ratchet", path, symbol, e.current_metric, b_metric, msg, severity=stale_sev, line=1))
    passed = not any(f.severity == "error" for f in new_v) and not any(f.severity == "error" for f, _ in regressed) and not (fail_on_stale and bool(stale_entries))
    return RatchetResult(passed, tuple(new_v), tuple(regressed), tuple(grandfathered), tuple(improved), tuple(unbaselined), tuple(stale_entries), tuple(stale_findings))
