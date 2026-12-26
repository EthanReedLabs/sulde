"""Silent fallback and exception-swallowing detector (Python AST + brace languages)."""

from __future__ import annotations

import argparse, ast, re
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Iterable

from sulde.hygiene import Finding, HygieneConfig, config_from_mapping
from sulde.hygiene._cache import ALL_CODE_EXTS, NON_PYTHON_EXTS, ParsedFileCache, _BRACE_STRIP_RE, normalize_rel, parse_ast_safe

FALLBACK_KINDS: tuple[str, ...] = ("silent_fallback",)
FAILURE_SIGNAL_WORDS = frozenset({"error", "errors", "err", "diagnostic", "diagnostics", "failed", "failure", "failures", "reason", "unavailable", "stale", "invalid", "inconclusive", "degraded", "fallback"})
CLEANUP_CALLS = frozenset({"close", "unlink", "remove", "kill", "killpg", "terminate", "unlock", "release", "dispose", "shutdown"})
_ALLOW_PY_RE = re.compile(r"#\s*sulde:allow-fallback\(\s*reason\s*=\s*([^)\s][^)]*)\)")
_ALLOW_BRACE_RE = re.compile(r"//\s*sulde:allow-fallback\(\s*reason\s*=\s*([^)\s][^)]*)\)")
_CATCH_RE = re.compile(r"\bcatch\b(?:\s*\([^)]*\))?\s*\{")
_BRACE_FN_RE = re.compile(r"^\s*(?:export\s+)?(?:public|private|protected|internal|async|suspend|override|static|\s)*(?:function|fun|func|fn)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\(")
_BRACE_DEFAULT_RET_RE = re.compile(r"^\s*return(?:\s+(?:null|undefined|false|0|\{\}|\[\]|\"\"|''))?\s*;?\s*$")


def register_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--fallbacks", action="store_true", help="Detect silent exception swallowing and empty fallbacks")


def _tokenize_words(name: str) -> set[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name))
    return {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]*", s)}


def _is_broad(h: ast.ExceptHandler) -> bool:
    if h.type is None:
        return True
    items = list(h.type.elts) if isinstance(h.type, ast.Tuple) else [h.type]
    return any((isinstance(x, ast.Name) and x.id in {"Exception", "BaseException"}) or (isinstance(x, ast.Attribute) and x.attr in {"Exception", "BaseException"}) for x in items)


def _walk_shallow(stmts: list[ast.stmt]) -> list[ast.AST]:
    out, stack = [], list(stmts)
    while stack:
        if not isinstance(node := stack.pop(), (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.append(node)
            stack.extend(ast.iter_child_nodes(node))
    return out


def _call_chain(expr: ast.AST) -> list[str]:
    parts, cur = [], expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    return parts + ([cur.id] if isinstance(cur, ast.Name) else [])


def _target_words(target: ast.AST) -> set[str]:
    return {w for n in ast.walk(target) for src in ([n.id] if isinstance(n, ast.Name) else [n.attr] if isinstance(n, ast.Attribute) else [n.slice.value] if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str) else ()) for w in _tokenize_words(src)}


def _is_default_lit(expr: ast.expr | None) -> bool:
    if expr is None or (isinstance(expr, ast.Constant) and expr.value in (None, "", False, 0, 0.0, b"")):
        return True
    return all(_is_default_lit(e) for e in expr.elts) if isinstance(expr, (ast.List, ast.Tuple, ast.Set)) else ((isinstance(expr, ast.Dict) and not expr.keys) or (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in {"set", "dict", "list", "tuple"} and not expr.args and not expr.keywords))


def _is_failure_struct(expr: ast.expr | None) -> bool:
    return isinstance(expr, ast.Dict) and any(isinstance(k, ast.Constant) and isinstance(k.value, str) and ((_tokenize_words(k.value) & FAILURE_SIGNAL_WORDS) or (k.value.lower() in {"ok", "passed", "success", "valid"} and isinstance(v, ast.Constant) and v.value is False) or (isinstance(v, ast.Constant) and isinstance(v.value, str) and (_tokenize_words(v.value) & FAILURE_SIGNAL_WORDS))) for k, v in zip(expr.keys, expr.values))


def _is_cleanup(try_node: ast.Try) -> bool:
    stmt = try_node.body[0] if len(try_node.body) == 1 else None
    val = (stmt.value.value if isinstance(stmt.value, ast.Await) else stmt.value) if isinstance(stmt, (ast.Expr, ast.Assign)) else None
    chain = _call_chain(val.func) if isinstance(val, ast.Call) else []
    return bool(chain) and (chain[0].lower() in CLEANUP_CALLS or bool(_tokenize_words(chain[0]) & CLEANUP_CALLS))


def _has_signal(nodes: list[ast.AST], sinks: set[str]) -> bool:
    for n in nodes:
        if isinstance(n, ast.Call):
            chain = _call_chain(n.func)
            if any(seg.lower() in sinks or (_tokenize_words(seg) & sinks) for seg in chain) or (chain and chain[0] == "print" and any(kw.arg == "file" and (_target_words(kw.value) & sinks) for kw in n.keywords)) or (isinstance(n.func, ast.Attribute) and (_target_words(n.func.value) & FAILURE_SIGNAL_WORDS)) or any(_is_failure_struct(a) for a in n.args) or any(_is_failure_struct(kw.value) for kw in n.keywords):
                return True
        elif (isinstance(n, (ast.Assign, ast.AugAssign)) and any(_target_words(t) & FAILURE_SIGNAL_WORDS for t in (n.targets if isinstance(n, ast.Assign) else [n.target]))) or (isinstance(n, ast.AnnAssign) and (_target_words(n.target) & FAILURE_SIGNAL_WORDS)) or (isinstance(n, ast.Return) and _is_failure_struct(n.value)):
            return True
    return False


def _is_silent(body: list[ast.stmt]) -> bool:
    return not body or all(isinstance(s, (ast.Pass, ast.Continue, ast.Break)) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis) for s in body) or (isinstance(body[-1], ast.Return) and _is_default_lit(body[-1].value))


def inspect_python_fallbacks(rel: str, tree: ast.Module | None, lines: tuple[str, ...], cfg: HygieneConfig) -> list[Finding]:
    if tree is None:
        return []
    sinks, hits = {s.lower() for s in cfg.fallback_log_sinks}, {}

    def visit(stmts: list[ast.stmt], scope: str) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(stmt.body, stmt.name if scope == "<module>" else f"{scope}.{stmt.name}")
                continue
            if isinstance(stmt, ast.Try):
                for h in stmt.handlers:
                    if _is_broad(h):
                        nodes, first_ln = _walk_shallow(h.body), (h.body[0].lineno if h.body else h.lineno)
                        exempt = any(_ALLOW_PY_RE.search(lines[i - 1]) for i in range(max(1, h.lineno), min(len(lines), first_ln) + 1))
                        if not exempt and not any(isinstance(n, ast.Raise) for n in nodes) and not _has_signal(nodes, sinks) and not _is_cleanup(stmt) and _is_silent(h.body):
                            hits.setdefault(scope, []).append(h.lineno)
                    visit(h.body, scope)
            for attr in ("body", "orelse", "finalbody"):
                if isinstance(child := getattr(stmt, attr, None), list):
                    visit(child, scope)
            for case in getattr(stmt, "cases", ()) or ():
                visit(case.body, scope)

    visit(tree.body, "<module>")
    return [Finding("fallbacks", "silent_fallback", rel, sym, len(lns), 0, f"{rel}:{min(lns)} {sym} has {len(lns)} silent broad except fallback(s)", line=min(lns)) for sym, lns in sorted(hits.items())]


def _extract_catch_body(cleaned: tuple[str, ...], idx: int, start_col: int) -> tuple[str, int]:
    rel_d, parts = 1, []
    for j in range(idx, len(cleaned) + 1):
        seg = cleaned[j - 1][start_col:] if j == idx else cleaned[j - 1]
        for k, ch in enumerate(seg):
            rel_d += (ch == "{") - (ch == "}")
            if rel_d == 0:
                parts.append(seg[:k])
                return "\n".join(parts).strip(), j
        parts.append(seg)
    return "\n".join(parts).strip(), len(cleaned)


def inspect_brace_fallbacks(rel: str, cleaned: tuple[str, ...], raw_lines: tuple[str, ...], cfg: HygieneConfig) -> list[Finding]:
    sinks, hits, enclosing, fn_depth, depth = {s.lower() for s in cfg.fallback_log_sinks} | {"console"}, {}, "<module>", -1, 0
    for idx, line in enumerate(cleaned, 1):
        if (m_fn := _BRACE_FN_RE.match(line)) and fn_depth < 0 and "{" in line:
            enclosing, fn_depth = m_fn.group(1), depth
        if m := _CATCH_RE.search(line):
            body_clean, end_idx = _extract_catch_body(cleaned, idx, m.end())
            raw_slice = "\n".join(raw_lines[idx - 1 : end_idx])
            has_sig = bool(_ALLOW_BRACE_RE.search(raw_slice) or re.search(r"\bthrow\b", body_clean) or (_tokenize_words(body_clean) & (sinks | FAILURE_SIGNAL_WORDS)))
            if not has_sig and (body_clean in {"", ";"} or _BRACE_DEFAULT_RET_RE.match(body_clean)):
                hits.setdefault(enclosing, []).append(idx)
        depth = max(0, depth + line.count("{") - line.count("}"))
        if fn_depth >= 0 and depth <= fn_depth:
            enclosing, fn_depth = "<module>", -1
    return [Finding("fallbacks", "silent_fallback", rel, sym, len(lns), 0, f"{rel}:{min(lns)} {sym} has {len(lns)} silent catch fallback(s)", line=min(lns)) for sym, lns in sorted(hits.items())]


def _strip_brace_keep_empty_str(content: str) -> tuple[str, ...]:
    return tuple(_BRACE_STRIP_RE.sub(lambda m: (m.group(0) if len(m.group(0)) == 2 else '"s"' + "\n" * m.group(0).count("\n")) if m.group(0)[0] in {'"', "'", "`"} else "\n" * m.group(0).count("\n"), content).splitlines())


def inspect_fallbacks_text(rel: str, content: str, cfg: HygieneConfig, cache: ParsedFileCache | None = None) -> list[Finding]:
    norm = normalize_rel(rel)
    if not cfg.enable_fallback_check or any(fnmatch(norm, pat) or norm == pat for pat in cfg.fallback_allowlist):
        return []
    ext, lines = Path(norm).suffix.lower(), cache.get_lines(norm) if cache is not None else tuple(content.splitlines())
    if ext == ".py":
        return inspect_python_fallbacks(norm, cache.get_ast(norm) if cache is not None else parse_ast_safe(content, norm), lines, cfg)
    return inspect_brace_fallbacks(norm, _strip_brace_keep_empty_str(content), lines, cfg) if ext in NON_PYTHON_EXTS else []


def scan_fallbacks(root: Path, config: HygieneConfig | dict[str, Any] | None = None, files: Iterable[Path | str] | None = None, *, cache: ParsedFileCache | None = None) -> list[Finding]:
    cfg = config if isinstance(config, HygieneConfig) else config_from_mapping(config)
    if not cfg.enable_fallback_check:
        return []
    fc = cache or ParsedFileCache(root)
    rels = sorted({normalize_rel(Path(f).resolve().relative_to(fc.root) if Path(f).is_absolute() else f) for f in files}) if files is not None else sorted(p.relative_to(fc.root).as_posix() for p in fc.walk(set(cfg.exclude_dirs)) if p.suffix.lower() in ALL_CODE_EXTS)
    return sorted((item for rel in rels if (text := fc.get_text(rel)) is not None for item in inspect_fallbacks_text(rel, text, cfg, fc)), key=lambda f: (f.path, f.line, f.kind, f.symbol))
