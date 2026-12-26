"""Legacy host upgrade boundary detection, symlink path comparison probe, and sandbox helper."""

from __future__ import annotations

import ast, os, re, stat
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, config_from_mapping, is_reparse_or_symlink, register_section_parser
from sulde.hygiene._cache import ParsedFileCache, classify_hygiene_path, normalize_rel, parse_ast_safe
from sulde.hygiene.scaling import run_trusted_command

UPGRADE_KINDS: tuple[str, ...] = ("symlink_unsafe_path_eq",)
_DDL_RE = re.compile(r"\b(?:CREATE\s+(?:VIRTUAL\s+)?TABLE|ALTER\s+TABLE|DROP\s+TABLE|CREATE\s+(?:UNIQUE\s+)?INDEX|RENAME\s+COLUMN|PRAGMA\s+user_version|schema_version)\b", re.I)
_PATH_VAR_RE = re.compile(r"(?:^|_)(?:path|dir|root|home|file|folder)$", re.I)
_PROSE_EXTS = frozenset({".md", ".txt"})


@dataclass(frozen=True)
class UpgradeContract:
    state_paths: tuple[str, ...] = ()
    verify_command: tuple[str, ...] = ()
    timeout_s: int = 60


def parse_upgrade_contract(raw: Any) -> UpgradeContract:
    if not raw:
        return UpgradeContract()
    if not isinstance(raw, dict):
        raise HygieneConfigError("hygiene.upgrade_contract must be a mapping")
    sp, vc, to = raw.get("state_paths") or [], raw.get("verify_command") or [], raw.get("timeout_s", 60)
    if not isinstance(sp, list) or any(not isinstance(x, str) for x in sp) or not isinstance(vc, list) or any(not isinstance(x, str) for x in vc) or isinstance(to, bool) or not isinstance(to, int) or to <= 0:
        raise HygieneConfigError("hygiene.upgrade_contract invalid")
    return UpgradeContract(tuple(sp), tuple(vc), to)


register_section_parser("upgrade_contract", parse_upgrade_contract)


def _gmatch(rel: str, pat: str) -> bool:
    norm, p = normalize_rel(rel), normalize_rel(pat).rstrip("/")
    if not p:
        return False
    return norm == p or norm.startswith(f"{p}/") or fnmatch(norm, p) or (p.startswith("**/") and fnmatch(norm, p[3:])) or PurePosixPath(norm).match(p)


def _validate_rel(raw: str) -> str:
    if "\x00" in raw:
        raise ValueError(f"unsafe relative path: {raw!r}")
    norm = normalize_rel(raw)
    parts = PurePosixPath(norm).parts
    if not norm or norm == "." or norm.startswith("/") or ".." in parts or ":" in parts[0] or (len(norm) >= 2 and norm[1] == ":"):
        raise ValueError(f"unsafe relative path: {raw!r}")
    return norm


def _has_unsafe_link(root: Path, rel: str) -> bool:
    parts = PurePosixPath(rel).parts
    return any(is_reparse_or_symlink(root.joinpath(*parts[: i + 1])) for i in range(len(parts)))


def matches_upgrade_boundary(paths: Iterable[str], *, root: Path | None = None, state_paths: Iterable[str] = (), cfg: HygieneConfig | None = None, reader: Callable[[Path, str], bytes] | None = None) -> list[str]:
    if isinstance(state_paths, (str, bytes)):
        raise ValueError("state_paths must be a sequence of patterns")
    sp_list = list(state_paths)
    if any(not isinstance(p, str) for p in sp_list):
        raise ValueError("state_paths items must be strings")
    patterns = sp_list + (list((v if isinstance(v := cfg.sections.get("upgrade_contract"), UpgradeContract) else parse_upgrade_contract(v)).state_paths) if cfg is not None else [])
    matched: list[str] = []
    for raw in paths:
        rel = _validate_rel(raw)
        if any(_gmatch(rel, pat) for pat in patterns):
            matched.append(rel)
        elif root is not None and PurePosixPath(rel).suffix.lower() not in _PROSE_EXTS:
            try:
                if reader is not None:
                    raw_bytes = reader(root, rel)
                elif _has_unsafe_link(root, rel) or not (full := root / rel).is_file() or not stat.S_ISREG((st := full.lstat()).st_mode) or st.st_size > 512 * 1024:
                    continue
                else:
                    raw_bytes = full.read_bytes()
            except OSError:
                continue
            matched.append(rel) if len(raw_bytes) <= 512 * 1024 and _DDL_RE.search(raw_bytes.decode("utf-8", errors="replace")) else None
    return sorted(set(matched))

def _is_resolved(expr: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and ((n.func.attr if isinstance(n.func, ast.Attribute) else (n.func.id if isinstance(n.func, ast.Name) else "")) in {"resolve", "realpath", "samefile"}) for n in ast.walk(expr))

def _is_path_expr(expr: ast.AST) -> bool:
    return bool(_PATH_VAR_RE.search(expr.id)) if isinstance(expr, ast.Name) else (_is_path_expr(expr.args[0]) if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "str" and expr.args else isinstance(expr, ast.Attribute) and bool(_PATH_VAR_RE.search(expr.attr)))

def inspect_symlink_path_eq(rel: str, content: str, cache: ParsedFileCache | None = None) -> list[Finding]:
    if not (norm := normalize_rel(rel)).endswith(".py") or classify_hygiene_path(norm) != "code" or (tree := cache.get_ast(norm) if cache is not None else parse_ast_safe(content, norm)) is None:
        return []
    hits: dict[tuple[str, str], list[int]] = {}
    def visit(stmts: list[ast.stmt], scope: str) -> None:
        stack = list(reversed(stmts))
        while stack:
            if isinstance(n := stack.pop(), (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(n.body, n.name if scope == "<module>" else f"{scope}.{n.name}")
                continue
            if isinstance(n, ast.Compare) and len(n.ops) == 1 and isinstance(n.ops[0], (ast.Eq, ast.NotEq)) and _is_path_expr(n.left) and _is_path_expr(n.comparators[0]) and not (_is_resolved(n.left) and _is_resolved(n.comparators[0])):
                hits.setdefault((scope, "cmp"), []).append(n.lineno)
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "startswith" and n.args and _is_path_expr(n.func.value) and _is_path_expr(n.args[0]) and not (_is_resolved(n.func.value) and _is_resolved(n.args[0])):
                hits.setdefault((scope, "prefix"), []).append(n.lineno)
            stack.extend(reversed(list(ast.iter_child_nodes(n))))
    visit(tree.body, "<module>")
    return [Finding("upgrade", "symlink_unsafe_path_eq", norm, f"{sc}:{tag}", len(lns), 0, f"{norm}:{min(lns)} {sc} compares paths without .resolve()/realpath()", "warning", min(lns)) for (sc, tag), lns in sorted(hits.items())]

def scan_upgrade(root: Path, config: HygieneConfig | dict[str, Any] | None = None, files: Iterable[Path | str] | None = None, *, cache: ParsedFileCache | None = None) -> list[Finding]:
    cfg, fc = config if isinstance(config, HygieneConfig) else config_from_mapping(config), cache or ParsedFileCache(root)
    rels = sorted({normalize_rel(Path(f).resolve().relative_to(fc.root) if Path(f).is_absolute() else f) for f in files}) if files is not None else sorted(p.relative_to(fc.root).as_posix() for p in fc.walk(set(cfg.exclude_dirs)) if p.suffix.lower() == ".py")
    return sorted((i for r in rels if (t := fc.get_text(r)) is not None for i in inspect_symlink_path_eq(r, t, fc)), key=lambda f: (f.path, f.line, f.kind, f.symbol))

def run_upgrade_verify(root: Path, cfg: HygieneConfig, *, trust_config: bool = False, save_trust: bool = False, home: Path | None = None) -> list[dict[str, Any]]:
    uc = v if isinstance(v := cfg.sections.get("upgrade_contract"), UpgradeContract) else parse_upgrade_contract(v)
    return [run_trusted_command(root, "upgrade_verify", "default", uc.verify_command, trust_config=trust_config, save_trust=save_trust, timeout_s=uc.timeout_s, home=home)] if uc.verify_command else [{"id": "default", "kind": "upgrade_verify", "ok": False, "error": "verify_command_not_configured"}]

def prepare_legacy_host_sandbox(snapshot_dir: Path, *, symlink_home: bool = True, full_rotated_logs: int = 8) -> dict[str, Any]:
    base = Path(snapshot_dir).resolve()
    real_home, logs_dir, link_path, symlink_created = base / "real-sulde-home", base / "real-sulde-home" / "advisory", base / "symlink-home", False
    logs_dir.mkdir(parents=True, exist_ok=True)
    [(logs_dir / f"observations.{i:02d}.jsonl").write_text(f'{{"seq":{i},"legacy":true}}\n', encoding="utf-8") for i in range(full_rotated_logs)]
    (real_home / "legacy-state.json").write_text('{"schema_version":1}\n', encoding="utf-8")
    if symlink_home:
        link_path.unlink() if (link_path.is_symlink() or link_path.is_file()) else None
        try:
            os.symlink(real_home, link_path, target_is_directory=True)
            symlink_created = True
        except OSError:
            symlink_created = False
    return {"real_home": real_home, "home": link_path if symlink_created else real_home, "symlink_created": symlink_created, "rotated_logs": full_rotated_logs}
