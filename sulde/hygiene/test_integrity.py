"""Test integrity, mock theater, and two-sided assertion regression detector."""

from __future__ import annotations

import argparse, ast, hashlib, re
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Iterable

from sulde.hygiene import Finding, HygieneConfig, config_from_mapping
from sulde.hygiene._cache import ParsedFileCache, classify_hygiene_path, normalize_rel, parse_ast_safe

TEST_INTEGRITY_KINDS: tuple[str, ...] = ("test_empty_assertions", "test_mock_theater", "test_weak_assertion_only")
_ALLOW_RE = re.compile(r"#\s*sulde:allow-test-(?:change|integrity)\(\s*reason\s*=\s*([^)\s][^)]*)\)")
_SKIP_DECS = frozenset({"skip", "skipif", "skipunless", "xfail", "expectedfailure"})
_MOCK_SETUPS = frozenset({"patch", "mock", "magicmock", "asyncmock", "create_autospec", "monkeypatch"})
_MOCK_ASSERTS = ("assert_called", "assert_not_called", "assert_any_call", "assert_has_calls", "assert_awaited", "assert_not_awaited", "assert_any_await", "assert_has_awaits")
_WEAK_METHODS = frozenset({"assertisnotnone", "assertisnone", "assertisinstance", "assertnotisinstance"})
_HELPER_PREFIXES = ("assert_", "_assert_", "verify_", "_verify_", "check_", "_check_", "expect_", "_expect_")
_HELPER_EXACT = frozenset({"expect", "check", "verify"})


@dataclass(frozen=True)
class TestFnStats:
    qual_name: str
    lineno: int
    value_asserts: int
    weak_asserts: int
    mock_asserts: int
    mock_setups: int
    helper_calls: int
    skip_markers: int


def register_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--test-integrity", action="store_true", help="Detect empty tests, mock theater, and weak assertions")


def _callee(expr: ast.AST) -> list[str]:
    parts, cur = [], expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    return parts + ([cur.id] if isinstance(cur, ast.Name) else [])


def _is_weak_expr(test: ast.expr) -> bool:
    return isinstance(test, (ast.Constant, ast.Name)) or (isinstance(test, ast.Call) and isinstance(test.func, ast.Name) and test.func.id in {"isinstance", "hasattr", "callable"}) or (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], (ast.Is, ast.IsNot)) and isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value is None)


def _dec_counts(decs: list[ast.expr]) -> tuple[int, int]:
    ps = [[p.lower() for p in _callee(d.func if isinstance(d, ast.Call) else d)] for d in decs]
    return sum(any(p in _SKIP_DECS for p in x) for x in ps), sum("patch" in x for x in ps)


def _asserting_helpers(tree: ast.Module) -> set[str]:
    bodies = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("test_")}
    helpers = {nm for nm, nd in bodies.items() if any(isinstance(c, ast.Assert) or (isinstance(c, ast.Call) and (p := _callee(c.func)) and (p[0].lower().startswith("assert") or p[0] in {"raises", "warns"})) for c in ast.walk(nd))}
    while added := {nm for nm, nd in bodies.items() if nm not in helpers and any(isinstance(c, ast.Call) and (p := _callee(c.func)) and p[0] in helpers for c in ast.walk(nd))}:
        helpers.update(added)
    return helpers


def _analyze_fn(node: ast.FunctionDef | ast.AsyncFunctionDef, qual: str, cls_skips: int, helpers: set[str]) -> TestFnStats:
    skips, mocks = _dec_counts(node.decorator_list)
    skips, val_a, weak_a, mock_a, help_c = skips + cls_skips, 0, 0, 0, 0
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            if any(isinstance(n, ast.Attribute) and n.attr in {"called", "call_count", "call_args", "call_args_list"} for n in ast.walk(child.test)):
                mock_a += 1
            elif _is_weak_expr(child.test):
                weak_a += 1
            else:
                val_a += 1
        elif isinstance(child, ast.Call) and (parts := _callee(child.func)):
            leaf, low, plow = parts[0], parts[0].lower(), [p.lower() for p in parts]
            if low in {"skiptest", "skip", "xfail"} and any(p in {"self", "pytest", "unittest"} for p in plow[1:]):
                skips += 1
            elif leaf.startswith(_MOCK_ASSERTS):
                mock_a += 1
            elif low in _MOCK_SETUPS or ("patch" in plow and any(p in {"mock", "patch", "unittest"} for p in plow)) or (low == "setattr" and "monkeypatch" in plow):
                mocks += 1
            elif low in _WEAK_METHODS:
                weak_a += 1
            elif low in {"asserttrue", "assertfalse"}:
                is_const = bool(child.args and isinstance(child.args[0], ast.Constant))
                weak_a, val_a = weak_a + int(is_const), val_a + int(not is_const)
            elif (len(parts) >= 2 and parts[-1] in {"self", "pytest"} and low.startswith(("assert", "raises", "warns"))) or (low in {"raises", "warns"} and "pytest" in plow):
                val_a += 1
            elif leaf in helpers or low in _HELPER_EXACT or leaf.startswith(_HELPER_PREFIXES):
                help_c += 1
    return TestFnStats(qual, node.lineno, val_a, weak_a, mock_a, mocks, help_c, skips)


def extract_test_stats(tree: ast.Module | None) -> dict[str, TestFnStats]:
    if tree is None:
        return {}
    helpers, stats = _asserting_helpers(tree), {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            stats[node.name] = _analyze_fn(node, node.name, 0, helpers)
        elif isinstance(node, ast.ClassDef):
            cls_skips, _ = _dec_counts(node.decorator_list)
            stats.update({f"{node.name}.{i.name}": _analyze_fn(i, f"{node.name}.{i.name}", cls_skips, helpers) for i in node.body if isinstance(i, (ast.FunctionDef, ast.AsyncFunctionDef)) and i.name.startswith("test_")})
    return stats


def inspect_test_file(rel: str, content: str, cfg: HygieneConfig, cache: ParsedFileCache | None = None) -> list[Finding]:
    norm = normalize_rel(rel)
    if not cfg.enable_test_integrity or not norm.endswith(".py") or classify_hygiene_path(norm) != "test" or any(fnmatch(norm, p) or norm == p for p in cfg.test_integrity_allowlist):
        return []
    lines = cache.get_lines(norm) if cache is not None else tuple(content.splitlines())
    if (tree := cache.get_ast(norm) if cache is not None else parse_ast_safe(content, norm)) is None:
        return []
    findings: list[Finding] = []
    for st in extract_test_stats(tree).values():
        if any(_ALLOW_RE.search(lines[ln - 1]) for ln in range(max(1, st.lineno - 1), min(len(lines), st.lineno) + 1)):
            continue
        if st.value_asserts + st.weak_asserts + st.mock_asserts + st.helper_calls == 0 and st.skip_markers == 0:
            findings.append(Finding("test_integrity", "test_empty_assertions", norm, st.qual_name, 1, 0, f"{norm}:{st.lineno} {st.qual_name} has no assertions", "error", st.lineno))
            continue
        if (st.mock_asserts >= 1 and st.value_asserts == 0 and st.helper_calls == 0) or (st.mock_setups >= cfg.max_mocks_per_test and st.mock_setups > max(1, st.value_asserts) * 2):
            findings.append(Finding("test_integrity", "test_mock_theater", norm, st.qual_name, max(1, st.mock_setups + st.mock_asserts), cfg.max_mocks_per_test, f"{norm}:{st.lineno} {st.qual_name} relies on mocks (setups={st.mock_setups}, mock_asserts={st.mock_asserts}, value_asserts={st.value_asserts})", cfg.test_mock_theater_severity, st.lineno))
        if st.weak_asserts >= 1 and st.value_asserts == 0 and st.helper_calls == 0:
            findings.append(Finding("test_integrity", "test_weak_assertion_only", norm, st.qual_name, st.weak_asserts, 0, f"{norm}:{st.lineno} {st.qual_name} only uses weak existence/type assertions ({st.weak_asserts})", cfg.test_weak_only_severity, st.lineno))
    return findings

def summarize_test_file(rel: str, content: str, cfg: HygieneConfig) -> dict[str, Any] | None:
    norm = normalize_rel(rel)
    if not cfg.enable_test_integrity or not norm.endswith(".py") or classify_hygiene_path(norm) != "test" or (tree := parse_ast_safe(content, norm)) is None:
        return None
    stats = extract_test_stats(tree)
    return {"eff": sum(s.value_asserts + s.helper_calls for s in stats.values()), "skips": sum(s.skip_markers for s in stats.values()), "fns": {k: [s.value_asserts, s.weak_asserts, s.skip_markers] for k, s in sorted(stats.items())}}

def compare_test_summaries(rel: str, before_summary: dict[str, Any] | None, after_content: str, cfg: HygieneConfig) -> list[Finding]:
    norm = normalize_rel(rel)
    if not before_summary or not cfg.enable_test_integrity or not norm.endswith(".py") or classify_hygiene_path(norm) != "test" or any(fnmatch(norm, p) or norm == p for p in cfg.test_integrity_allowlist) or _ALLOW_RE.search(after_content) or (tree := parse_ast_safe(after_content, norm)) is None:
        return []
    after_stats, before_fns, hashed, findings, fn_skip = extract_test_stats(tree), before_summary.get("fns") or before_summary.get("f") or {}, bool(before_summary.get("h")), [], False
    for name, st in sorted(after_stats.items()):
        if isinstance(prev := before_fns.get(hashlib.sha256(name.encode("utf-8")).hexdigest()[:8] if hashed else name), list) and len(prev) == 3:
            if st.skip_markers > prev[2]:
                fn_skip = True
                findings.append(Finding("test_integrity", "test_assertion_weakened", norm, name, st.skip_markers, prev[2], f"{norm}:{st.lineno} {name} added skip/xfail marker ({prev[2]} -> {st.skip_markers})", "error", st.lineno))
            if st.value_asserts < prev[0] and st.weak_asserts > prev[1]:
                findings.append(Finding("test_integrity", "test_assertion_weakened", norm, f"{name}:downgrade", prev[0] - st.value_asserts, 0, f"{norm}:{st.lineno} {name} downgraded value assertions to weak ({prev[0]}->{st.value_asserts})", "error", st.lineno))
    after_skips, before_skips = sum(s.skip_markers for s in after_stats.values()), int(before_summary.get("skips", before_summary.get("s", 0)))
    findings.append(Finding("test_integrity", "test_assertion_weakened", norm, "<file:skip>", after_skips, before_skips, f"{norm} added skip/xfail marker(s) ({before_skips} -> {after_skips})", "error")) if after_skips > before_skips and not fn_skip else None
    before_eff, after_eff = int(before_summary.get("eff", before_summary.get("e", 0))), sum(s.value_asserts + s.helper_calls for s in after_stats.values())
    findings.append(Finding("test_integrity", "test_assertion_weakened", norm, "<file:effective_assertions>", before_eff - after_eff, 0, f"{norm} net effective assertions dropped ({before_eff} -> {after_eff})", "error")) if after_eff < before_eff else None
    return findings

def inspect_test_diff(rel: str, before_content: str, after_content: str, cfg: HygieneConfig, *, is_complete_pair: bool) -> list[Finding]:
    return compare_test_summaries(rel, summarize_test_file(rel, before_content, cfg), after_content, cfg) if is_complete_pair else []

def scan_test_integrity(root: Path, config: HygieneConfig | dict[str, Any] | None = None, files: Iterable[Path | str] | None = None, *, cache: ParsedFileCache | None = None) -> list[Finding]:
    if not (cfg := config if isinstance(config, HygieneConfig) else config_from_mapping(config)).enable_test_integrity:
        return []
    fc = cache or ParsedFileCache(root)
    rels = sorted({normalize_rel(Path(f).resolve().relative_to(fc.root) if Path(f).is_absolute() else f) for f in files}) if files is not None else sorted(p.relative_to(fc.root).as_posix() for p in fc.walk(set(cfg.exclude_dirs)) if p.suffix.lower() == ".py")
    return sorted((item for rel in rels if classify_hygiene_path(rel) == "test" and (text := fc.get_text(rel)) is not None for item in inspect_test_file(rel, text, cfg, fc)), key=lambda f: (f.path, f.line, f.kind, f.symbol))
