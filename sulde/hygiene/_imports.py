"""Dual-mode static import extractor: over_approx (reachability) and precise (layers/cycles/deps)."""

from __future__ import annotations

import ast, re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from sulde.hygiene._cache import ParsedFileCache, normalize_rel, parse_ast_safe

PY_REF_RE = re.compile(r"([A-Za-z0-9_./-]+\.py)\b")
_TS_IMP_RE = re.compile(r"""(?:from\s+|import\s*\(\s*|require\s*\(\s*|import\s+)['"]([^'"]+)['"]""")
_GO_STR_RE, _GO_MOD_RE = re.compile(r'"([^"]+)"'), re.compile(r"(?m)^\s*module\s+(\S+)")
_GO_IMP_RE = re.compile(r'(?m)^\s*import\s+(?:\(([^)]*)\)|(?:[A-Za-z0-9_.]+\s+)?"([^"]+)")')
_DART_IMP_RE, _DART_NAME_RE = re.compile(r"""(?m)^\s*(?:import|export|part)\s+['"]([^'"]+)['"]"""), re.compile(r"(?m)^\s*name\s*:\s*([A-Za-z0-9_]+)")
_RUST_USE_RE, _TS_EXTS = re.compile(r"(?m)^\s*(?:pub\s+)?(?:use|extern\s+crate)\s+([A-Za-z0-9_]+)"), (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
DEFAULT_DYNAMIC_WRAPPERS: dict[str, str] = {"load_runtime_module": "{arg}", "_optional_script": "scripts/kb/{arg}.py", "_load_sibling": "{caller_dir}/{arg}.py", "import_module": "@module"}


@dataclass(frozen=True)
class UnresolvedDynamicCall:
    path: str
    line: int
    callee: str
    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "line": self.line, "callee": self.callee}


@dataclass(frozen=True)
class ImportGraph:
    mode: str
    edges: dict[str, tuple[str, ...]]
    unresolved_dynamic_calls: tuple[UnresolvedDynamicCall, ...] = ()
    external_imports: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class ModuleIndex:
    by_dotted: dict[str, str]
    by_stem: dict[str, set[str]]
    by_name: dict[str, set[str]]
    by_rel: set[str]
    by_dir_stem: dict[tuple[str, str], str]
    go_module: str = ""
    dart_package: str = ""
    go_pkg_files: dict[str, tuple[str, ...]] = field(default_factory=dict)


def build_module_index(root: Path, rel_paths: Iterable[str]) -> ModuleIndex:
    by_dotted, by_stem, by_name, by_rel, dir_stems, go_pkgs = {}, {}, {}, set(), {}, {}
    for raw in sorted(set(rel_paths)):
        rel, p = normalize_rel(raw), PurePosixPath(normalize_rel(raw))
        by_rel.add(rel)
        by_name.setdefault(p.name, set()).add(rel)
        if rel.endswith(".py"):
            if dotted := (rel[:-12] if rel.endswith("/__init__.py") else rel[:-3]).replace("/", "."):
                by_dotted[dotted] = rel
            if p.stem != "__init__":
                by_stem.setdefault(p.stem, set()).add(rel)
                dir_stems.setdefault((p.parent.as_posix(), p.stem), []).append(rel)
        elif rel.endswith(".go") and not rel.endswith("_test.go"):
            go_pkgs.setdefault(p.parent.as_posix(), []).append(rel)
    go_mod = m.group(1).rstrip("/") if (gm := root / "go.mod").is_file() and (m := _GO_MOD_RE.search(gm.read_text(encoding="utf-8", errors="replace"))) else ""
    dart_pkg = m.group(1) if (ps := root / "pubspec.yaml").is_file() and (m := _DART_NAME_RE.search(ps.read_text(encoding="utf-8", errors="replace"))) else ""
    return ModuleIndex(by_dotted, by_stem, by_name, by_rel, {k: v[0] for k, v in dir_stems.items() if len(v) == 1}, go_mod, dart_pkg, {k: tuple(sorted(v)) for k, v in go_pkgs.items()})


def extract_py_refs_over_approx(rel_path: str, text: str, tree: ast.Module | None = None) -> tuple[set[str], set[str]]:
    modules, filenames, pkg = set(), set(), list(PurePosixPath(rel_path).parent.parts)
    if tree is None and (tree := parse_ast_safe(text, rel_path)) is None:
        return modules, set(PY_REF_RE.findall(text))
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            modules.update(x for a in n.names for x in (a.name, a.name.split(".")[-1]))
        elif isinstance(n, ast.ImportFrom):
            base, prefix = n.module or "", (".".join(pkg[: max(0, len(pkg) - (n.level - 1))]) if n.level else "")
            if full := (f"{prefix}.{base}".strip(".") if (prefix and base) else (prefix or base)):
                modules.update({full, full.split(".")[-1]})
            modules.update(x for a in n.names if a.name != "*" for x in (f"{full}.{a.name}".strip("."), a.name))
        elif isinstance(n, ast.Call):
            fn = n.func.attr if isinstance(n.func, ast.Attribute) else (n.func.id if isinstance(n.func, ast.Name) else "")
            if fn in {"import_module", "component"} and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str) and (arg := n.args[0].value.lstrip(".")):
                modules.update({arg, arg.split(".")[-1]})
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            filenames.update(x for hit in PY_REF_RE.findall(n.value) for x in (hit, Path(hit).name))
            if "." in n.value and " " not in n.value and "/" not in n.value and len(n.value) < 120 and (clean := n.value.lstrip(".")):
                modules.update({clean, clean.split(".")[-1]})
    return modules, filenames


def resolve_over_approx(mods: set[str], fnames: set[str], idx: ModuleIndex) -> set[str]:
    return {idx.by_dotted[m] for m in mods if m in idx.by_dotted} | {r for m in mods for r in idx.by_stem.get(m, ())} | {r for fn in fnames for cl in (normalize_rel(fn),) for r in (({cl} if cl in idx.by_rel else set()) | idx.by_name.get(Path(cl).name, set()))}


def walk_runtime_ast(node: ast.AST) -> Iterable[ast.AST]:
    stack = [node]
    while stack:
        cur = stack.pop()
        yield cur
        stack.extend(reversed(cur.orelse if isinstance(cur, ast.If) and ((isinstance(cur.test, ast.Name) and cur.test.id == "TYPE_CHECKING") or (isinstance(cur.test, ast.Attribute) and cur.test.attr == "TYPE_CHECKING")) else list(ast.iter_child_nodes(cur))))


def resolve_py_dotted(name: str, caller_dir: str, idx: ModuleIndex) -> str | None:
    return idx.by_dotted[name] if name in idx.by_dotted else (idx.by_dir_stem.get((caller_dir, name)) if "." not in name else None)


def resolve_relative_import(caller: str, level: int, mod: str, names: list[str], idx: ModuleIndex) -> set[str]:
    pkg = list(PurePosixPath(caller).parent.parts)
    if level > len(pkg):
        return set()
    base_parts = pkg[: len(pkg) - (level - 1)]
    prefix, base_dir = ".".join(base_parts), "/".join(base_parts) or "."
    full = f"{prefix}.{mod}".strip(".") if (prefix and mod) else (prefix or mod)
    hits = {idx.by_dotted[full]} if full in idx.by_dotted else set()
    for name in names:
        if name != "*" and (cand := f"{full}.{name}".strip(".")) in idx.by_dotted:
            hits.add(idx.by_dotted[cand])
        elif name != "*" and not mod and (base_dir, name) in idx.by_dir_stem:
            hits.add(idx.by_dir_stem[(base_dir, name)])
    return hits


def extract_precise_py(rel: str, tree: ast.Module | None, idx: ModuleIndex, wrappers: dict[str, str]) -> tuple[set[str], set[str], list[UnresolvedDynamicCall]]:
    targets, externals, unresolved, cdir = set(), set(), [], PurePosixPath(rel).parent.as_posix()
    nodes = list(walk_runtime_ast(tree)) if tree is not None else []
    ew = {**wrappers, **{a.asname: wrappers[a.name] for n in nodes if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names if a.asname and a.name in wrappers}}
    for n in nodes:
        if isinstance(n, ast.Import):
            for a in n.names:
                (targets.add(h) if (h := resolve_py_dotted(a.name, cdir, idx)) else externals.add(a.name.split(".")[0]) if a.name.split(".")[0] not in idx.by_dotted else None)
        elif isinstance(n, ast.ImportFrom) and n.level:
            targets.update(resolve_relative_import(rel, n.level, n.module or "", [a.name for a in n.names], idx))
        elif isinstance(n, ast.ImportFrom) and n.module:
            hits = {h for a in n.names if a.name != "*" and (h := resolve_py_dotted(f"{n.module}.{a.name}", cdir, idx))} | ({h} if (h := resolve_py_dotted(n.module, cdir, idx)) else set())
            targets.update(hits)
            if not hits and (top := n.module.split(".")[0]) not in idx.by_dotted:
                externals.add(top)
        elif isinstance(n, ast.Call):
            fn = n.func.attr if isinstance(n.func, ast.Attribute) else (n.func.id if isinstance(n.func, ast.Name) else "")
            if fn not in ew and fn != "__import__":
                continue
            if not (n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)):
                unresolved.append(UnresolvedDynamicCall(rel, getattr(n, "lineno", 1), fn))
                continue
            arg, tpl = n.args[0].value, ("@module" if fn == "__import__" else ew[fn])
            hit = (next(iter(sorted(resolve_relative_import(rel, len(arg) - len(arg.lstrip(".")), arg.lstrip("."), [], idx))), None) if arg.startswith(".") else resolve_py_dotted(arg, cdir, idx)) if tpl == "@module" else (norm if (norm := normalize_rel(tpl.replace("{arg}", arg).replace("{caller_dir}", "" if cdir == "." else cdir).lstrip("/"))) in idx.by_rel else None)
            (targets.add(hit) if hit else externals.add(arg.split(".")[0]) if tpl == "@module" and not arg.startswith(".") and arg.split(".")[0] not in idx.by_dotted else None)
    return targets - {rel}, externals, unresolved


def _resolve_ts_spec(caller: str, spec: str, idx: ModuleIndex, aliases: dict[str, str]) -> tuple[str | None, str | None]:
    mapped = next((f"{v.rstrip('/')}/{spec[len(k):]}" for k, v in aliases.items() if spec.startswith(k)), None)
    if mapped is None and spec not in {".", ".."} and not spec.startswith(("./", "../")):
        return (None, None) if spec.startswith(("node:", "/")) else (None, "/".join(spec.split("/")[:2]) if spec.startswith("@") and "/" in spec else spec.split("/")[0])
    parts: list[str] = []
    for part in normalize_rel((PurePosixPath(mapped) if mapped is not None else PurePosixPath(caller).parent / spec).as_posix()).split("/"):
        (parts.pop() if parts else None) if part == ".." else (parts.append(part) if part not in {"", "."} else None)
    clean = "/".join(parts)
    cands = [f"index{e}" for e in _TS_EXTS] if not clean else [clean, *(f"{clean}{e}" for e in _TS_EXTS), *(f"{clean}/index{e}" for e in _TS_EXTS)]
    return next((c for c in cands if c in idx.by_rel), None), None


def extract_precise_non_py(rel: str, stripped: str, idx: ModuleIndex, aliases: dict[str, str]) -> tuple[set[str], set[str]]:
    ext, targets, externals = PurePosixPath(rel).suffix.lower(), set(), set()
    if ext in _TS_EXTS:
        for spec in _TS_IMP_RE.findall(stripped):
            hit, ext_pkg = _resolve_ts_spec(rel, spec, idx, aliases)
            (targets.add(hit) if hit else externals.add(ext_pkg) if ext_pkg else None)
    elif ext == ".go":
        for blk, single in _GO_IMP_RE.findall(stripped):
            for spec in ([single] if single else _GO_STR_RE.findall(blk)):
                if idx.go_module and spec == idx.go_module:
                    targets.update(idx.go_pkg_files.get(".", ()))
                elif idx.go_module and spec.startswith(f"{idx.go_module}/"):
                    targets.update(idx.go_pkg_files.get(spec[len(idx.go_module) + 1 :], ()))
                elif "." in spec.split("/")[0]:
                    externals.add(spec)
    elif ext == ".dart":
        for spec in _DART_IMP_RE.findall(stripped):
            if spec.startswith("package:"):
                pkg, _, sub = spec[8:].partition("/")
                (targets.add(c) if pkg == idx.dart_package and (c := normalize_rel(f"lib/{sub}")) in idx.by_rel else externals.add(pkg) if pkg and pkg != idx.dart_package else None)
            elif ":" not in spec and (hit := _resolve_ts_spec(rel, spec if spec.startswith(("./", "../")) else f"./{spec}", idx, {})[0]):
                targets.add(hit)
    elif ext == ".rs":
        externals.update(c for c in _RUST_USE_RE.findall(stripped) if c not in {"crate", "self", "super", "std", "core", "alloc"})
    return targets - {rel}, externals


def build_import_graph(root: Path, rel_paths: Iterable[str], cache: ParsedFileCache, *, mode: str = "precise", dynamic_wrappers: dict[str, str] | None = None, path_aliases: dict[str, str] | None = None) -> ImportGraph:
    rels, wrappers, aliases = sorted({normalize_rel(p) for p in rel_paths}), {**DEFAULT_DYNAMIC_WRAPPERS, **(dynamic_wrappers or {})}, dict(path_aliases or {})
    idx, edges, externals, unresolved = build_module_index(root, rels), {}, {}, []
    for rel in rels:
        if (text := cache.get_text(rel)) is None:
            continue
        if rel.endswith(".py") and mode == "over_approx":
            edges[rel] = tuple(sorted(resolve_over_approx(*extract_py_refs_over_approx(rel, text, cache.get_ast(rel)), idx) - {rel}))
        elif rel.endswith(".py"):
            t, e, u = extract_precise_py(rel, cache.get_ast(rel), idx, wrappers)
            edges[rel], externals[rel] = tuple(sorted(t)), tuple(sorted(e))
            unresolved.extend(u)
        elif mode == "precise":
            t, e = extract_precise_non_py(rel, cache.get_comment_stripped(rel), idx, aliases)
            edges[rel], externals[rel] = tuple(sorted(t)), tuple(sorted(e))
    return ImportGraph(mode, edges, tuple(sorted(unresolved, key=lambda u: (u.path, u.line, u.callee))), externals)
