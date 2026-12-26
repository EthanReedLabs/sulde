"""Doc-vs-source truth invariant verifier (configurable rules, rule dead-refs, and Sulde profile)."""

from __future__ import annotations

import ast, re
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, config_from_mapping, load_config, walk_files
from sulde.hygiene._cache import normalize_rel, parse_ast_safe
from sulde.hygiene.migrations import _glob_match

_MCP_CONTEXT_RE = re.compile(r"(?:MCP|工具|tool)[^\n`]{0,32}`([a-z][a-z0-9_/]+)`")
_VETO_CONTRADICTIONS = (re.compile(r"拥有执行否决权"), re.compile(r"\bblocking-v1\b", re.I), re.compile(r"\benforce-deny-v1\b", re.I))
_BUILTIN_PROVIDER_RE = re.compile(r"(?:当前内置提供方为|built-in\s+providers?\s*(?:are|:))\s*([^\n。；;]+)", re.I)
_FOREIGN_PROVIDERS = ("gemini", "cursor", "windsurf", "aider", "copilot")
_DEFAULT_RULE_FILES = ("CLAUDE.md", "AGENTS.md", "GEMINI.md", ".claude/rules/**/*.md", ".agents/rules/**/*.md", "skills/**/SKILL.md")
_AGY_RULE_MAX_BYTES = 24_000
_STD_SRC_ROOTS = frozenset({"src", "lib", "app", "scripts", "hooks", "tools", "sulde", "docs", "spec", "tests", "integrations", "skills", "commands", "template", "templates", "knowledge", "config", "pkg", "cmd", "internal"})
_BACKTICK_RE = re.compile(r"`([^`\n]{2,180})`")
_PLACEHOLDER_CHARS = frozenset({"<", ">", "*", "{", "}", "?", " ", "\t", "$", "%"})


def _df(kind: str, path: str, symbol: str, msg: str, *, severity: str = "error", metric: int = 1, limit: int = 0, line: int = 1) -> Finding:
    return Finding("doc_reality", kind, path, symbol, metric, limit, msg, severity=severity, line=line)


def _ast_const_strings(path: Path, name: str) -> set[str] | None:
    if not path.is_file() or (tree := parse_ast_safe(path.read_text(encoding="utf-8", errors="replace"), str(path))) is None:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            val = node.value
            if isinstance(val, ast.Call) and isinstance(val.func, ast.Name) and val.func.id in {"frozenset", "set", "tuple", "list"} and val.args:
                val = val.args[0]
            if isinstance(val, (ast.Tuple, ast.List, ast.Set)):
                return {e.value for e in val.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    return None


def _extract_mcp_defined_tools(server_path: Path) -> set[str]:
    if (tree := parse_ast_safe(server_path.read_text(encoding="utf-8", errors="replace"), str(server_path))) is None:
        return set()
    names, fn = set(), next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "tool_definitions"), None)
    for child in (ast.walk(fn) if fn is not None else ()):
        for key, val in (zip(child.keys, child.values) if isinstance(child, ast.Dict) else ()):
            if isinstance(key, ast.Constant) and key.value == "name":
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    names.add(val.value)
                elif isinstance(val, ast.BinOp) and isinstance(val.left, ast.Constant) and val.left.value == "engineering_":
                    names.update({"engineering_query", "engineering_record"})
    return names

def _check_sulde_profile(root: Path) -> list[Finding]:
    if not (readme := root / "README.md").is_file():
        return []
    findings, readme_text = [], readme.read_text(encoding="utf-8", errors="replace")
    if (providers := _ast_const_strings(root / "scripts/kb/runtime_provider.py", "PROVIDERS")) is not None:
        plow = {p.lower() for p in providers}
        findings.extend(_df("provider_doc_mismatch", "README.md", p, f"Built-in provider '{p}' missing from README.md") for p in sorted(providers) if p.lower() not in readme_text.lower())
        for m in _BUILTIN_PROVIDER_RE.finditer(readme_text):
            findings.extend(_df("provider_doc_contradiction", "README.md", c, f"README.md claims '{c}' as built-in provider, contradicting PROVIDERS={sorted(providers)}") for c in _FOREIGN_PROVIDERS if c not in plow and re.search(rf"\b{c}\b", m.group(1).lower()))
    adv_src = root / "sulde/advisory/guardian.py" if (root / "sulde/advisory/guardian.py").is_file() else root / "scripts/kb/guardian_advisory.py"
    if adv_src.is_file():
        findings.append(_df("hook_protocol_missing", adv_src.relative_to(root).as_posix(), "advisory-v1", f"{adv_src.name} missing active protocol 'advisory-v1'")) if "advisory-v1" not in adv_src.read_text(encoding="utf-8", errors="replace") else None
        for doc_rel in ("README.md", "docs/dual-runtime-contract.md"):
            if (doc_path := root / doc_rel).is_file():
                doc_text = doc_path.read_text(encoding="utf-8", errors="replace")
                findings.extend(_df("hook_protocol_contradiction", doc_rel, rx.pattern, f"{doc_rel} contradicts active advisory-v1 non-veto protocol ({rx.pattern})") for rx in _VETO_CONTRADICTIONS if rx.search(doc_text))
    if (declared := _ast_const_strings(mcp_src := root / "tools/kb-mcp/server.py", "TOOL_NAMES")) is not None:
        defined = _extract_mcp_defined_tools(mcp_src)
        findings.extend(_df("mcp_tool_undefined", "tools/kb-mcp/server.py", n, f"MCP TOOL_NAMES includes '{n}' missing from tool_definitions()") for n in sorted(declared - defined))
        findings.extend(_df("mcp_tool_undeclared", "tools/kb-mcp/server.py", n, f"tool_definitions() defines '{n}' missing from TOOL_NAMES") for n in sorted(defined - declared))
        for doc_rel in ("README.md", "docs/dual-runtime-contract.md", "docs/kb-retrieval-contract.md", "docs/event-observability.md"):
            if (doc_path := root / doc_rel).is_file():
                findings.extend(_df("mcp_doc_ghost_tool", doc_rel, tok, f"{doc_rel} references MCP tool '{tok}' not in TOOL_NAMES") for m in _MCP_CONTEXT_RE.finditer(doc_path.read_text(encoding="utf-8", errors="replace")) for tok in m.group(1).split("/") if "_" in tok and tok.startswith(("kb_", "memory_", "engineering_", "event_")) and tok not in declared)
    return findings

def _check_custom_rules(root: Path, rules: tuple[dict[str, Any], ...]) -> list[Finding]:
    findings: list[Finding] = []
    for idx, rule in enumerate(rules):
        if not (doc_rel := str(rule.get("doc", ""))) or not (doc_path := root / doc_rel).is_file():
            findings.append(_df("doc_missing", doc_rel or f"rule[{idx}]", "doc", f"Doc-reality target does not exist: {doc_rel}"))
            continue
        text = doc_path.read_text(encoding="utf-8", errors="replace")
        findings.extend(_df("doc_missing_invariant", doc_rel, str(n), f"{doc_rel} missing required invariant: {n!r}") for n in (rule.get("must_contain") or ()) if str(n) not in text)
        findings.extend(_df("doc_forbidden_claim", doc_rel, str(f), f"{doc_rel} contains contradicted claim matching {f!r}") for f in (rule.get("must_not_contain") or ()) if re.search(str(f), text))
    return findings


def _rule_opts(cfg: HygieneConfig) -> tuple[tuple[str, ...], int, int, bool, tuple[str, ...]]:
    s = cfg.sections
    rf, ml, mt, chk, ign = s.get("rule_files"), s.get("max_rule_lines", 180), s.get("max_total_rule_lines", 600), s.get("check_rule_dead_refs", True), s.get("rule_ref_ignore_patterns", [])
    if (rf is not None and (not isinstance(rf, list) or any(not isinstance(x, str) for x in rf))) or isinstance(ml, bool) or not isinstance(ml, int) or ml < 0 or isinstance(mt, bool) or not isinstance(mt, int) or mt < 0 or not isinstance(chk, bool) or not isinstance(ign, list) or any(not isinstance(x, str) for x in ign):
        raise HygieneConfigError("hygiene rule doc options invalid")
    globs = tuple(rf) if rf is not None else _DEFAULT_RULE_FILES
    for pat in globs:
        np = pat.replace("\\", "/")
        if not np or Path(pat).is_absolute() or np.startswith("/") or re.match(r"^[A-Za-z]:", np) or ".." in PurePosixPath(np).parts:
            raise HygieneConfigError(f"hygiene.rule_files must be repo-relative without '..': {pat!r}")
    for p in ign:
        if p.startswith("re:"):
            try:
                re.compile(p[3:])
            except re.error as err:
                raise HygieneConfigError(f"invalid hygiene.rule_ref_ignore_patterns regex {p!r}: {err}") from err
    return globs, ml, mt, chk, tuple(ign)


def _extract_candidate_refs(lines: list[str], valid_roots: set[str], ignores: tuple[str, ...]) -> list[tuple[int, str]]:
    refs, in_fence = [], False
    for idx, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in _BACKTICK_RE.finditer(line):
            raw = re.sub(r":\d+(?::\d+)?$", "", m.group(1).strip().replace("\\", "/").split("#", 1)[0]).rstrip("/")
            if raw and "://" not in raw and not raw.startswith(("/", "~", ".", "-")) and ".." not in raw and "/" in raw and not any(c in raw for c in _PLACEHOLDER_CHARS) and raw.split("/", 1)[0] in valid_roots and not any((re.search(p[3:], raw) if p.startswith("re:") else fnmatch(raw, p)) for p in ignores):
                refs.append((idx, raw))
    return refs


def _resolve_rule_paths(root: Path, rule_globs: tuple[str, ...], excluded: set[str]) -> list[Path]:
    rule_paths, walked = {}, {}
    for pat in rule_globs:
        np = normalize_rel(pat)
        if "**" in np:
            pre = []
            for part in PurePosixPath(np).parts[:-1]:
                if any(c in part for c in "*?["):
                    break
                pre.append(part)
            base = root.joinpath(*pre) if pre else root
            if (set(pre) & excluded) or not base.is_dir() or base.is_symlink():
                continue
            cands = [p for p in walked.setdefault(base, walk_files(base, excluded)) if _glob_match(p.relative_to(root).as_posix(), np)]
        else:
            cands = [p for p in sorted(root.glob(np)) if not p.is_symlink() and p.is_file() and not (set(p.relative_to(root).parts[:-1]) & excluded)]
        rule_paths.update({p: None for p in cands})
    return sorted(rule_paths, key=lambda p: p.relative_to(root).as_posix())


def _check_rule_hygiene(root: Path, cfg: HygieneConfig) -> list[Finding]:
    rule_globs, max_lines, max_total, check_dead, ignores = _rule_opts(cfg)
    excluded = set(cfg.exclude_dirs)
    if not (rule_paths := _resolve_rule_paths(root, rule_globs, excluded)):
        return []
    valid_roots = {p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink() and p.name not in excluded} | _STD_SRC_ROOTS
    findings, total_lines = [], 0
    for path in rule_paths:
        rel, raw = path.relative_to(root).as_posix(), path.read_bytes()
        lines = raw.decode("utf-8", errors="replace").splitlines()
        total_lines += (n := len(lines))
        if max_lines > 0 and n > max_lines:
            findings.append(_df("rule_file_bloated", rel, "<file>", f"{rel} has {n} lines (rule budget {max_lines})", severity="warning", metric=n, limit=max_lines))
        if (path.name in {"AGENTS.md", "GEMINI.md"} or rel.startswith(".agents/rules/")) and len(raw) > _AGY_RULE_MAX_BYTES:
            findings.append(_df("rule_file_too_large", rel, "<bytes>", f"{rel} is {len(raw)} bytes (AGY rule limit {_AGY_RULE_MAX_BYTES})", severity="warning", metric=len(raw), limit=_AGY_RULE_MAX_BYTES))
        if check_dead:
            reported: set[str] = set()
            for ln, cand in _extract_candidate_refs(lines, valid_roots, ignores):
                if cand not in reported and not (root / cand).exists():
                    reported.add(cand)
                    findings.append(_df("stale_rule_ref", rel, cand, f"{rel}:{ln} references missing path '{cand}'", severity="warning", line=ln))
    if max_total > 0 and total_lines > max_total:
        findings.append(_df("rule_file_bloated", "<rules>", "<total>", f"Total rule docs have {total_lines} lines (budget {max_total})", severity="warning", metric=total_lines, limit=max_total))
    return findings


def scan_doc_reality(root: Path, config: HygieneConfig | dict[str, Any] | None = None) -> list[Finding]:
    """Verify configured rules, rule dead-refs/size budgets, and built-in Sulde truth invariants."""
    root_res = root.resolve()
    cfg = load_config(root_res) if config is None else (config if isinstance(config, HygieneConfig) else config_from_mapping(config))
    findings = _check_custom_rules(root_res, cfg.doc_reality_rules)
    findings.extend(_check_rule_hygiene(root_res, cfg))
    if (root_res / "scripts/kb/runtime_provider.py").is_file() or (root_res / "tools/kb-mcp/server.py").is_file():
        findings.extend(_check_sulde_profile(root_res))
    return findings
