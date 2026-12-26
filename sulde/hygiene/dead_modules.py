"""Static reachability analyzer for island and zombie production Python modules."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
import re
from typing import Any

from sulde.hygiene import Finding, HygieneConfig, config_from_mapping
from sulde.hygiene._cache import ParsedFileCache
from sulde.hygiene._imports import PY_REF_RE, build_module_index, extract_py_refs_over_approx, resolve_over_approx

_SCRIPT_TARGET_RE = re.compile(r'=\s*"([A-Za-z_][A-Za-z0-9_.]*):[A-Za-z_][A-Za-z0-9_]*"')
_DESCRIPTOR_EXTS = frozenset({".sh", ".ps1", ".json", ".toml", ".yaml", ".yml", ".plist", ".md"})


@dataclass(frozen=True)
class IslandModule:
    path: str
    status: str  # "test_only" | "unreferenced"
    referenced_by_tests: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "status": self.status, "referenced_by_tests": list(self.referenced_by_tests)}


@dataclass(frozen=True)
class DeadModuleReport:
    total_production_modules: int
    entrypoints_count: int
    reachable_count: int
    islands: tuple[IslandModule, ...]

    def to_findings(self) -> list[Finding]:
        return [
            Finding(
                "dead_modules", f"island_module_{isl.status}", isl.path, isl.status, 1, 0,
                f"{isl.path} is unreachable from production entrypoints "
                + (f"(only referenced by tests: {', '.join(isl.referenced_by_tests[:3])})" if isl.status == "test_only" else "(completely unreferenced)"),
            )
            for isl in self.islands
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_production_modules": self.total_production_modules,
            "entrypoints_count": self.entrypoints_count,
            "reachable_count": self.reachable_count,
            "islands": [item.to_dict() for item in self.islands],
        }


def _is_entry(rel: str, eps: tuple[str, ...]) -> bool:
    return any(rel == ep.rstrip("/") or rel.startswith(f"{ep.rstrip('/')}/") or fnmatch(rel, ep) for ep in eps)


def scan_dead_modules(root: Path, config: HygieneConfig | dict[str, Any] | None = None, *, cache: ParsedFileCache | None = None) -> DeadModuleReport:
    """Compute static reachability from production entrypoints using over_approx import edges."""
    cfg = config if isinstance(config, HygieneConfig) else config_from_mapping(config)
    fc = cache or ParsedFileCache(root)
    root_res, excluded, ignored = fc.root, set(cfg.exclude_dirs), set(cfg.dead_module_ignored_dirs)
    prod_files, test_files, desc_mods, desc_fnames = {}, {}, set(), set()
    pyproject = root_res / "pyproject.toml"
    if pyproject.is_file():
        desc_mods.update(_SCRIPT_TARGET_RE.findall(pyproject.read_text(encoding="utf-8", errors="replace")))

    for path in fc.walk(excluded):
        rel_p = path.relative_to(root_res)
        rel, parts, ext = rel_p.as_posix(), rel_p.parts, path.suffix.lower()
        if ext == ".py":
            text = fc.get_text(rel) or ""
            if "tests" in parts[:-1] or parts[-1].startswith("test_") or parts[-1].endswith("_test.py"):
                test_files[rel] = text
            elif not any(p in ignored for p in parts[:-1]):
                prod_files[rel] = text
        elif ext in _DESCRIPTOR_EXTS and _is_entry(rel, cfg.dead_module_entrypoints):
            for hit in PY_REF_RE.findall(fc.get_text(rel) or ""):
                desc_fnames.update({hit, Path(hit).name})

    idx = build_module_index(root_res, prod_files)
    seeds = {rel for rel in prod_files if _is_entry(rel, cfg.dead_module_entrypoints)}
    seeds |= resolve_over_approx(desc_mods, desc_fnames, idx)
    reachable, queue = set(seeds), deque(sorted(seeds))
    while queue:
        cur = queue.popleft()
        for target in resolve_over_approx(*extract_py_refs_over_approx(cur, prod_files[cur], fc.get_ast(cur)), idx):
            if target not in reachable:
                reachable.add(target)
                queue.append(target)

    for rel in list(reachable):
        for parent in Path(rel).parents:
            if (init_rel := (parent / "__init__.py").as_posix()) in prod_files:
                reachable.add(init_rel)

    test_refs: dict[str, set[str]] = {}
    for test_rel, text in test_files.items():
        for target in resolve_over_approx(*extract_py_refs_over_approx(test_rel, text, fc.get_ast(test_rel)), idx):
            test_refs.setdefault(target, set()).add(test_rel)

    islands = tuple(
        IslandModule(rel, "test_only" if test_refs.get(rel) else "unreferenced", tuple(sorted(test_refs.get(rel, ()))))
        for rel in sorted(prod_files)
        if rel not in reachable and not any(fnmatch(rel, pat) or rel == pat for pat in cfg.dead_module_allowlist)
    )
    return DeadModuleReport(len(prod_files), len(seeds), len(reachable), islands)
