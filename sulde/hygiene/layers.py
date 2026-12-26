"""Architectural layer boundary checks, iterative Tarjan SCC cycle detection, and deferred import probes."""

from __future__ import annotations

import argparse, ast, hashlib
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, config_from_mapping, register_section_parser
from sulde.hygiene._cache import ALL_CODE_EXTS, ParsedFileCache, classify_hygiene_path, normalize_rel
from sulde.hygiene._imports import (
    DEFAULT_DYNAMIC_WRAPPERS, ModuleIndex, UnresolvedDynamicCall, build_import_graph, build_module_index,
    extract_precise_non_py, extract_precise_py, resolve_py_dotted, resolve_relative_import, walk_runtime_ast,
)

LAYER_KINDS: tuple[str, ...] = ("layer_violation", "circular_dependency", "deferred_import_cycle_hack")


@dataclass(frozen=True)
class LayersConfig:
    order: tuple[tuple[str, tuple[str, ...]], ...] = ()
    direction: str = "top_down"
    forbidden_edges: tuple[tuple[tuple[str, ...], tuple[str, ...], str], ...] = ()
    dynamic_import_wrappers: dict[str, str] = field(default_factory=dict)
    path_aliases: dict[str, str] = field(default_factory=dict)
    heavy_lazy_modules: tuple[str, ...] = ()


@dataclass(frozen=True)
class LayerReport:
    findings: tuple[Finding, ...]
    unresolved_dynamic_calls: tuple[UnresolvedDynamicCall, ...]
    files_scanned: int
    def to_dict(self) -> dict[str, Any]:
        return {"files_scanned": self.files_scanned, "coverage": "partial_dynamic_imports" if self.unresolved_dynamic_calls else "complete_static", "unresolved_dynamic_calls": [u.to_dict() for u in self.unresolved_dynamic_calls], "findings": [f.to_dict() for f in self.findings]}


def register_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--layers", action="store_true", help="Check layer boundaries, circular dependencies, and deferred imports")


def _as_globs(val: Any, ctx: str) -> tuple[str, ...]:
    if isinstance(val, str) or (isinstance(val, list) and all(isinstance(x, str) for x in val)):
        return (val,) if isinstance(val, str) else tuple(val)
    raise HygieneConfigError(f"hygiene.layers.{ctx} must be a string or list of strings")


def parse_layers_config(raw: Any) -> LayersConfig:
    if not raw:
        return LayersConfig()
    if not isinstance(raw, dict) or raw.get("direction", "top_down") not in {"top_down", "bottom_up"}:
        raise HygieneConfigError("hygiene.layers must be a mapping with valid direction")
    order, forb, w, a = [], [], raw.get("dynamic_import_wrappers") or {}, raw.get("path_aliases") or {}
    if not isinstance(w, dict) or not isinstance(a, dict) or any(not isinstance(k, str) or not isinstance(v, str) for d in (w, a) for k, v in d.items()):
        raise HygieneConfigError("hygiene.layers.dynamic_import_wrappers/path_aliases must map strings to strings")
    for idx, i in enumerate(raw.get("order") or []):
        if isinstance(i, str):
            order.append((i, (i,)))
        elif isinstance(i, dict) and isinstance(i.get("name"), str):
            order.append((i["name"], _as_globs(i.get("globs", i.get("paths", [i["name"]])), f"order[{idx}]")))
        else:
            raise HygieneConfigError(f"hygiene.layers.order[{idx}] invalid")
    for idx, i in enumerate(raw.get("forbidden_edges") or []):
        if not isinstance(i, dict) or "from" not in i or "to" not in i:
            raise HygieneConfigError(f"hygiene.layers.forbidden_edges[{idx}] requires 'from' and 'to'")
        forb.append((_as_globs(i["from"], f"forbidden_edges[{idx}].from"), _as_globs(i["to"], f"forbidden_edges[{idx}].to"), str(i.get("reason", ""))))
    heavy = _as_globs(raw.get("heavy_lazy_modules", []), "heavy_lazy_modules") if raw.get("heavy_lazy_modules") is not None else ()
    return LayersConfig(tuple(order), raw.get("direction", "top_down"), tuple(forb), {str(k): str(v) for k, v in w.items()}, {str(k): str(v) for k, v in a.items()}, heavy)


register_section_parser("layers", parse_layers_config)


def _get_lcfg(cfg: HygieneConfig) -> LayersConfig:
    return v if isinstance(v := cfg.sections.get("layers"), LayersConfig) else parse_layers_config(v)


def _gmatch(rel: str, pat: str) -> bool:
    norm, p = normalize_rel(rel), normalize_rel(pat).rstrip("/")
    if not p:
        return False
    return norm == p or norm.startswith(f"{p}/") or fnmatch(norm, p) or (p.startswith("**/") and fnmatch(norm, p[3:])) or PurePosixPath(norm).match(p)


def _check_edges(src: str, targets: Iterable[str], lcfg: LayersConfig) -> list[Finding]:
    out = []
    src_l = next(((i, n) for i, (n, gs) in enumerate(lcfg.order) if any(_gmatch(src, g) for g in gs)), None)
    for dst in sorted(targets):
        if src_l is not None and (dst_l := next(((i, n) for i, (n, gs) in enumerate(lcfg.order) if any(_gmatch(dst, g) for g in gs)), None)) is not None and ((src_l[0] > dst_l[0]) if lcfg.direction == "top_down" else (src_l[0] < dst_l[0])):
            out.append(Finding("layers", "layer_violation", src, dst, 1, 0, f"{src} ({src_l[1]}) must not depend on {dst} ({dst_l[1]})", "error", 1))
        for fg, tg, reason in lcfg.forbidden_edges:
            if any(_gmatch(src, g) for g in fg) and any(_gmatch(dst, g) for g in tg):
                out.append(Finding("layers", "layer_violation", src, dst, 1, 0, f"{src} -> {dst} violates forbidden layer edge{f' ({reason})' if reason else ''}", "error", 1))
    return out


def tarjan_scc(edges: dict[str, tuple[str, ...]]) -> list[tuple[str, ...]]:
    """Iterative Tarjan SCC returning sorted cycles of size >= 2."""
    index, low, on_stack, stack, counter, sccs = {}, {}, set(), [], 0, []
    for start in sorted(edges):
        if start in index:
            continue
        frames, index[start], low[start], counter = [(start, 0)], counter, counter, counter + 1
        stack.append(start)
        on_stack.add(start)
        while frames:
            v, pos = frames[-1]
            if pos < len(nbrs := edges.get(v, ())):
                frames[-1], w = (v, pos + 1), nbrs[pos]
                if w not in index:
                    index[w], low[w], counter = counter, counter, counter + 1
                    stack.append(w)
                    on_stack.add(w)
                    frames.append((w, 0))
                elif w in on_stack:
                    low[v] = min(low[v], index[w])
                continue
            frames.pop()
            if frames:
                low[frames[-1][0]] = min(low[frames[-1][0]], low[v])
            if low[v] == index[v]:
                comp: list[str] = []
                while (w := stack.pop()) != v:
                    on_stack.discard(w)
                    comp.append(w)
                on_stack.discard(v)
                comp.append(v)
                if len(comp) >= 2:
                    sccs.append(tuple(sorted(comp)))
    return sorted(sccs)


def _fn_deferred(fn: ast.AST, rel: str, qual: str, cdir: str, idx: ModuleIndex, heavy: tuple[str, ...]) -> list[Finding]:
    out, seen, stack = [], set(), list(reversed(getattr(fn, "body", ())))
    while stack:
        if isinstance(n := stack.pop(), (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(n, ast.If) and ((isinstance(n.test, ast.Name) and n.test.id == "TYPE_CHECKING") or (isinstance(n.test, ast.Attribute) and n.test.attr == "TYPE_CHECKING")):
            stack.extend(reversed(n.orelse))
            continue
        hits = ({h for a in n.names if (h := resolve_py_dotted(a.name, cdir, idx))} if isinstance(n, ast.Import) else
                resolve_relative_import(rel, n.level, n.module or "", [a.name for a in n.names], idx) if isinstance(n, ast.ImportFrom) and n.level else
                ({h for a in n.names if a.name != "*" and (h := resolve_py_dotted(f"{n.module}.{a.name}", cdir, idx))} | ({h} if (h := resolve_py_dotted(n.module, cdir, idx)) else set())) if isinstance(n, ast.ImportFrom) and n.module else set())
        for tgt in sorted(hits - {rel} - seen):
            if not any(_gmatch(tgt, pat) for pat in heavy):
                seen.add(tgt)
                out.append(Finding("layers", "deferred_import_cycle_hack", rel, f"{qual}->{tgt}", 1, 0, f"{rel}:{n.lineno} deferred internal import of {tgt} inside {qual}()", "warning", n.lineno))
        stack.extend(reversed(list(ast.iter_child_nodes(n))))
    return out


def _deferred_imports(rel: str, tree: ast.Module | None, idx: ModuleIndex, heavy: tuple[str, ...]) -> list[Finding]:
    if tree is None or classify_hygiene_path(rel) == "test":
        return []
    cdir, out = PurePosixPath(rel).parent.as_posix(), []
    def visit(stmts: list[ast.stmt], prefix: str) -> None:
        for st in stmts:
            if isinstance(st, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}{st.name}"
                out.extend(_fn_deferred(st, rel, qual, cdir, idx, heavy) if not isinstance(st, ast.ClassDef) else ())
                visit(st.body, f"{qual}.")
    visit(tree.body, "")
    return out


def inspect_layers_text(root: Path, rel: str, content: str, cfg: HygieneConfig, cache: ParsedFileCache | None = None) -> list[Finding]:
    lcfg, norm = _get_lcfg(cfg), normalize_rel(rel)
    if (not lcfg.order and not lcfg.forbidden_edges) or classify_hygiene_path(norm) != "code":
        return []
    fc = cache or ParsedFileCache(root, overrides={norm: content})
    rels = sorted({p.relative_to(fc.root).as_posix() for p in fc.walk(set(cfg.exclude_dirs)) if p.suffix.lower() in ALL_CODE_EXTS} | {k for k in fc._overrides if PurePosixPath(k).suffix.lower() in ALL_CODE_EXTS} | {norm})
    idx = build_module_index(fc.root, rels)
    targets = extract_precise_py(norm, fc.get_ast(norm), idx, {**DEFAULT_DYNAMIC_WRAPPERS, **lcfg.dynamic_import_wrappers})[0] if norm.endswith(".py") else extract_precise_non_py(norm, fc.get_comment_stripped(norm), idx, lcfg.path_aliases)[0]
    return _check_edges(norm, targets, lcfg)


def scan_layers(root: Path, config: HygieneConfig | dict[str, Any] | None = None, *, cache: ParsedFileCache | None = None) -> LayerReport:
    cfg, fc = config if isinstance(config, HygieneConfig) else config_from_mapping(config), cache or ParsedFileCache(root)
    lcfg = _get_lcfg(cfg)
    rels = sorted(r for p in fc.walk(set(cfg.exclude_dirs)) if p.suffix.lower() in ALL_CODE_EXTS and classify_hygiene_path(r := p.relative_to(fc.root).as_posix()) == "code")
    graph = build_import_graph(fc.root, rels, fc, mode="precise", dynamic_wrappers=lcfg.dynamic_import_wrappers, path_aliases=lcfg.path_aliases)
    idx, findings = build_module_index(fc.root, rels), []
    for src, dsts in sorted(graph.edges.items()):
        findings.extend(_check_edges(src, dsts, lcfg))
    for comp in tarjan_scc(graph.edges):
        digest = hashlib.sha256("\n".join(comp).encode("utf-8")).hexdigest()[:8]
        findings.append(Finding("layers", "circular_dependency", comp[0], digest, len(comp), 0, f"Circular dependency ({len(comp)} modules): {' -> '.join(comp[:5])}{' -> ...' if len(comp) > 5 else ''}", "error", 1))
    findings.extend(f for r in rels if r.endswith(".py") for f in _deferred_imports(r, fc.get_ast(r), idx, lcfg.heavy_lazy_modules))
    return LayerReport(tuple(sorted(findings, key=lambda f: (f.path, f.line, f.kind, f.symbol))), graph.unresolved_dynamic_calls, len(rels))
