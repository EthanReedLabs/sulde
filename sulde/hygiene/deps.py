"""Multi-stack dependency sprawl, deprecated additions, overlap, and runtime ghost-package detector."""

from __future__ import annotations

import argparse, json, re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, config_from_mapping, register_section_parser
from sulde.hygiene._cache import ALL_CODE_EXTS, ParsedFileCache, normalize_rel
from sulde.hygiene._imports import build_import_graph

DEP_KINDS: tuple[str, ...] = ("dep_added_review", "overlapping_dependency", "ghost_dependency")
_DEPRECATED = {"six": "Python 3 stdlib", "distutils": "setuptools/packaging", "pkg-resources": "importlib.metadata/resources", "moment": "Intl.DateTimeFormat or dayjs", "request": "native fetch or undici", "nose": "unittest/pytest"}
_OVERLAPS: dict[str, tuple[str, ...]] = {"python_http": ("requests", "httpx", "aiohttp"), "js_date": ("moment", "dayjs", "date-fns", "luxon"), "js_http": ("axios", "got", "superagent", "node-fetch", "ky"), "python_yaml": ("pyyaml", "ruamel.yaml", "ruamel-yaml"), "python_cli": ("click", "typer", "fire"), "js_state": ("redux", "zustand", "mobx", "recoil", "jotai")}
_PKG_IMPORTS: dict[str, tuple[str, ...]] = {"pyyaml": ("yaml",), "ruamel.yaml": ("ruamel",), "pillow": ("PIL",), "beautifulsoup4": ("bs4",), "scikit-learn": ("sklearn",), "python-dotenv": ("dotenv",), "python-dateutil": ("dateutil",), "opencv-python": ("cv2",), "opencv-python-headless": ("cv2",), "pyjwt": ("jwt",), "pycryptodome": ("Crypto",), "attrs": ("attr", "attrs"), "grpcio": ("grpc",), "protobuf": ("google",), "psycopg2-binary": ("psycopg2",), "pymupdf": ("fitz",), "pydantic-settings": ("pydantic_settings",), "typing-extensions": ("typing_extensions",)}
_PEP508_RE, _TOML_STR_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)"), re.compile(r'"([^"\\]*(?:\\.[^"\\]*)*)"|\'([^\']*)\'')
_TOML_CLEAN_RE = re.compile(r'"""(?:\\.|[^\\])*?"""|\'\'\'.*?\'\'\'|("(?:\\.|[^"\\\n])*"|\'[^\'\n]*\')|#[^\n]*', re.S)
_REQ_DEV_RE = re.compile(r"(?:^|[-_.])(?:dev|test|tests|lint|doc|docs)(?:[-_.]|$)")


@dataclass(frozen=True)
class DepsConfig:
    overlap_groups: dict[str, tuple[str, ...]] = field(default_factory=lambda: dict(_OVERLAPS))
    package_import_map: dict[str, tuple[str, ...]] = field(default_factory=lambda: dict(_PKG_IMPORTS))
    ignore_ghost_packages: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ManifestDeps:
    path: str
    ecosystem: str
    runtime_deps: tuple[str, ...]
    dev_deps: tuple[str, ...] = ()
    parse_status: str = "ok"


@dataclass(frozen=True)
class DepsReport:
    findings: tuple[Finding, ...]
    manifests: tuple[dict[str, Any], ...]
    coverage: str
    def to_dict(self) -> dict[str, Any]:
        return {"coverage": self.coverage, "manifests": list(self.manifests), "findings": [f.to_dict() for f in self.findings]}


def register_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--deps", action="store_true", help="Check dependency overlap and unused runtime ghost dependencies")


def _norm_pkg(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def _pep508(spec: str) -> str | None:
    return _norm_pkg(m.group(1)) if (m := _PEP508_RE.match(spec)) else None


def parse_deps_config(raw: Any) -> DepsConfig:
    if not raw:
        return DepsConfig()
    if not isinstance(raw, dict) or not isinstance(ign := raw.get("ignore_ghost_packages") or [], list) or any(not isinstance(x, str) for x in ign):
        raise HygieneConfigError("hygiene.deps invalid")
    raw_ov, raw_pm = raw.get("overlap_groups"), raw.get("package_import_map")
    if (raw_ov is not None and not isinstance(raw_ov, dict)) or (raw_pm is not None and not isinstance(raw_pm, dict)):
        raise HygieneConfigError("hygiene.deps.overlap_groups/package_import_map must be mappings")
    overlaps, pkg_map = dict(_OVERLAPS), dict(_PKG_IMPORTS)
    for k, v in (raw_ov or {}).items():
        if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
            raise HygieneConfigError(f"hygiene.deps.overlap_groups.{k} must be a list of strings")
        overlaps[str(k)] = tuple(x.lower() for x in v)
    for k, v in (raw_pm or {}).items():
        if not (isinstance(v, str) or (isinstance(v, list) and all(isinstance(x, str) for x in v))):
            raise HygieneConfigError(f"hygiene.deps.package_import_map.{k} must be a string or list of strings")
        pkg_map[_norm_pkg(str(k))] = (v,) if isinstance(v, str) else tuple(v)
    return DepsConfig(overlaps, pkg_map, frozenset(_norm_pkg(x) for x in ign))


register_section_parser("deps", parse_deps_config)


def _load_toml(text: str) -> tuple[dict[str, Any] | None, bool]:
    try:
        import tomllib as tl
    except ImportError:
        try:
            import tomli as tl  # type: ignore[import-not-found]
        except ImportError:
            return None, False
    try:
        return (d if isinstance(d := tl.loads(text), dict) else None), True
    except ValueError:
        return None, True

def _toml_clean(text: str) -> str:
    return _TOML_CLEAN_RE.sub(lambda m: m.group(1) if m.group(1) is not None else ('""' if m.group(0)[0] in {'"', "'"} else "") + "\n" * m.group(0).count("\n"), text)

def _step_depth(no_str: str, depth: int) -> tuple[int, bool]:
    bad = "{" in no_str or "}" in no_str
    for ch in no_str:
        depth += (ch == "[") - (ch == "]")
        bad = bad or depth < 0
    return depth, bad

def _parse_pyproject(rel: str, text: str) -> ManifestDeps:
    parsed, has_lib = _load_toml(text)
    if has_lib:
        if not isinstance(parsed, dict):
            return ManifestDeps(rel, "python", (), (), "degraded")
        proj = parsed.get("project") if isinstance(parsed.get("project"), dict) else {}
        opt = proj.get("optional-dependencies") if isinstance(proj.get("optional-dependencies"), dict) else {}
        return ManifestDeps(rel, "python", tuple(sorted({p for s in (proj.get("dependencies") or []) if isinstance(s, str) and (p := _pep508(s))})), tuple(sorted({p for g in opt.values() if isinstance(g, list) for s in g if isinstance(s, str) and (p := _pep508(s))})), "ok")
    sec, col, depth, bad, buf = "", False, 0, False, []
    for ln in (r.strip() for r in _toml_clean(text).splitlines() if r.strip()):
        if ln.startswith("[") and not col:
            sec = ln.strip("[] ").lower()
        elif col or (sec == "project" and (m := re.match(r"^dependencies\s*=(.*)$", ln))):
            seg = ln if col else m.group(1).strip()
            if not col and not seg.startswith("["):
                return ManifestDeps(rel, "python", (), (), "degraded")
            depth, b = _step_depth(_TOML_STR_RE.sub("", seg), depth if col else 0)
            bad, col = bad or b, depth > 0
            buf.append(seg)
    return ManifestDeps(rel, "python", (), (), "degraded") if (col or bad or depth != 0) else ManifestDeps(rel, "python", tuple(sorted({p for m in _TOML_STR_RE.finditer("\n".join(buf)) if (p := _pep508(m.group(1) if m.group(1) is not None else m.group(2)))})), (), "ok")

def _parse_toml_pkg_manifest(norm: str, name: str, text: str) -> ManifestDeps:
    eco, (parsed, _) = ("rust" if name == "cargo.toml" else "gradle"), _load_toml(text)
    if isinstance(parsed, dict):
        rt = sorted(k.lower() for k in (parsed.get("dependencies" if eco == "rust" else "libraries") or {}) if isinstance(k, str))
        dev = sorted({k.lower() for s in ("dev-dependencies", "build-dependencies") for k in (parsed.get(s) or {}) if isinstance(k, str)}) if eco == "rust" else []
        return ManifestDeps(norm, eco, tuple(rt), tuple(dev), "ok")
    sec, brace_d, rt, dev = "", 0, [], []
    for ln in (r.strip() for r in _toml_clean(text).splitlines() if r.strip()):
        if brace_d == 0:
            if ln.startswith("["):
                sec, parts = ln.strip("[] ").lower(), ln.strip("[] ").lower().split(".")
                (rt if parts[0] == "dependencies" else dev).append(parts[1].strip().strip("\"'")) if eco == "rust" and len(parts) == 2 and parts[0] in {"dependencies", "dev-dependencies", "build-dependencies"} else None
            elif "=" in ln and ((eco == "rust" and sec in {"dependencies", "dev-dependencies", "build-dependencies"}) or (eco == "gradle" and sec == "libraries")):
                (rt if sec in {"dependencies", "libraries"} else dev).append(ln.split("=", 1)[0].strip().strip("\"'").lower())
        ns = _TOML_STR_RE.sub("", ln)
        brace_d = max(0, brace_d + ns.count("{") - ns.count("}"))
    return ManifestDeps(norm, eco, tuple(sorted(set(rt))), tuple(sorted(set(dev))), "ok")

def parse_manifest(rel: str, text: str) -> ManifestDeps | None:
    norm, name = normalize_rel(rel), PurePosixPath(rel).name.lower()
    if name == "pyproject.toml":
        return _parse_pyproject(norm, text)
    if name.startswith("requirements") and name.endswith(".txt"):
        pkgs = tuple(sorted({p for raw in text.splitlines() if (ln := raw.split("#", 1)[0].strip()) and not ln.startswith(("-", "/")) and "://" not in ln and ".whl" not in ln.lower() and "./" not in ln and "../" not in ln and not re.match(r"^[A-Za-z]:[/\\]", ln) and (p := _pep508(ln))}))
        is_dev = bool(_REQ_DEV_RE.search(PurePosixPath(name).stem))
        return ManifestDeps(norm, "python", () if is_dev else pkgs, pkgs if is_dev else (), "ok")
    if name == "package.json":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        return ManifestDeps(norm, "node", (), (), "degraded") if not isinstance(data, dict) else ManifestDeps(norm, "node", tuple(sorted(k.lower() for k in (data.get("dependencies") or {}) if isinstance(k, str))), tuple(sorted(k.lower() for s in ("devDependencies", "peerDependencies", "optionalDependencies") for k in (data.get(s) or {}) if isinstance(k, str))), "ok")
    if name in {"cargo.toml", "libs.versions.toml"}:
        return _parse_toml_pkg_manifest(norm, name, text)
    if name == "pubspec.yaml":
        sec, dep_ind, rt, dev = "", None, [], []
        for raw in text.splitlines():
            if not (cl := raw.split("#", 1)[0].rstrip()):
                continue
            if not raw.startswith(" "):
                sec, dep_ind = cl.rstrip(":").strip().lower(), None
            elif sec in {"dependencies", "dev_dependencies"} and (ind := len(cl) - len(ln := cl.strip())) >= 2:
                dep_ind = ind if dep_ind is None else dep_ind
                (rt if sec == "dependencies" else dev).append(pkg) if ind == dep_ind and re.match(r"^[A-Za-z0-9_]+\s*:", ln) and (pkg := ln.split(":", 1)[0].strip()) not in {"flutter", "sdk", "flutter_test"} else None
        return ManifestDeps(norm, "dart", tuple(sorted(set(rt))), tuple(sorted(set(dev))), "ok")
    if name == "go.mod":
        in_req, rt = False, []
        for raw in text.splitlines():
            if "// indirect" in raw or not (ln := raw.split("//", 1)[0].strip()):
                continue
            if m := re.match(r"^require\s*\((.*)$", ln):
                if ")" in (inner := m.group(1)):
                    rt.append(tok[0]) if (tok := inner.split(")", 1)[0].strip().split()) else None
                else:
                    in_req = True
                    rt.append(tok[0]) if (tok := inner.strip().split()) else None
            elif in_req and ln.startswith(")"):
                in_req = False
            elif in_req or (ln.startswith("require ") and len(ln.split()) >= 2):
                rt.append(ln.split()[0] if in_req else ln.split()[1])
        return ManifestDeps(norm, "go", tuple(sorted(set(rt))), (), "ok")
    return None


def _get_dcfg(cfg: HygieneConfig) -> DepsConfig:
    return v if isinstance(v := cfg.sections.get("deps"), DepsConfig) else parse_deps_config(v)


def inspect_manifest_overlaps(manifest: ManifestDeps, cfg: HygieneConfig) -> list[Finding]:
    dcfg, rt_set = _get_dcfg(cfg), set(manifest.runtime_deps)
    return [Finding("deps", "overlapping_dependency", manifest.path, grp, len(hits), 1, f"{manifest.path} has overlapping {grp} dependencies: {', '.join(hits)}", "warning", 1) for grp, members in sorted(dcfg.overlap_groups.items()) if len(hits := sorted(m for m in members if _norm_pkg(m) in rt_set or m in rt_set)) >= 2]


def inspect_manifest_diff(rel: str, before_text: str | None, after_text: str, cfg: HygieneConfig) -> list[Finding]:
    if (after := parse_manifest(rel, after_text)) is None or after.parse_status != "ok":
        return []
    before = parse_manifest(rel, before_text) if before_text is not None else None
    prev_rt, prev_all = (set(before.runtime_deps) if before else set()), (set(before.runtime_deps) | set(before.dev_deps) if before else set())
    prev_ov = {f.symbol: f.metric for f in inspect_manifest_overlaps(before, cfg)} if before and before.parse_status == "ok" else {}
    out = [Finding("deps", "dep_added_review", after.path, pkg, 1, 0, f"{after.path} adds runtime dependency '{pkg}'" + (f" (DEPRECATED: prefer {_DEPRECATED[pkg]})" if pkg in _DEPRECATED else "; verify stdlib alternative, exact package name, and maintenance"), "warning", 1) for pkg in sorted(set(after.runtime_deps) - prev_rt)]
    ov = [f for f in inspect_manifest_overlaps(after, cfg) if f.metric > prev_ov.get(f.symbol, 0)]
    return out + [Finding("deps", "dep_added_review", after.path, pkg, 1, 0, f"{after.path} adds deprecated dependency '{pkg}' (prefer {_DEPRECATED[pkg]})", "warning", 1) for pkg in sorted((set(after.dev_deps) - prev_all) & set(_DEPRECATED))] + ov


def scan_deps(root: Path, config: HygieneConfig | dict[str, Any] | None = None, *, cache: ParsedFileCache | None = None) -> DepsReport:
    cfg, fc = config if isinstance(config, HygieneConfig) else config_from_mapping(config), cache or ParsedFileCache(root)
    dcfg, all_paths = _get_dcfg(cfg), sorted(p.relative_to(fc.root).as_posix() for p in fc.walk(set(cfg.exclude_dirs)))
    manifests = [m for rel in all_paths if (t := fc.get_text(rel)) is not None and (m := parse_manifest(rel, t)) is not None]
    graph = build_import_graph(fc.root, [r for r in all_paths if PurePosixPath(r).suffix.lower() in ALL_CODE_EXTS], fc, mode="precise")
    imported = {ext for exts in graph.external_imports.values() for ext in exts}
    imp_low, cov, findings = {x.lower() for x in imported}, ("partial_dynamic_imports" if graph.unresolved_dynamic_calls else "complete_static"), []
    for m in manifests:
        findings.extend(inspect_manifest_overlaps(m, cfg))
        if m.parse_status != "ok" or not m.runtime_deps or m.ecosystem == "gradle":
            continue
        for pkg in m.runtime_deps:
            npkg = _norm_pkg(pkg)
            if pkg in dcfg.ignore_ghost_packages or npkg in dcfg.ignore_ghost_packages:
                continue
            mapped = dcfg.package_import_map.get(pkg) or dcfg.package_import_map.get(npkg, ())
            exp = ({pkg.replace("-", "_"), pkg.split(".")[0].replace("-", "_"), *mapped} if m.ecosystem == "python" else {pkg.replace("-", "_"), *mapped} if m.ecosystem == "rust" else {pkg, *mapped})
            used = any(i == c or i.startswith(f"{c}/") for c in exp for i in imported) if m.ecosystem == "go" else any(c in imported or c.lower() in imp_low for c in exp)
            if not used:
                findings.append(Finding("deps", "ghost_dependency", m.path, pkg, 1, 0, f"{m.path} declares runtime dependency '{pkg}' with no static import found{f' [coverage={cov}]' if cov != 'complete_static' else ''}", "warning", 1))
    return DepsReport(tuple(sorted(findings, key=lambda f: (f.path, f.kind, f.symbol))), tuple({"path": m.path, "ecosystem": m.ecosystem, "runtime_count": len(m.runtime_deps), "dev_count": len(m.dev_deps), "parse_status": m.parse_status} for m in manifests), cov)
