"""Universal anti-bloat hygiene engine for Sulde and managed projects."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import os
from pathlib import Path
import stat
import time
from typing import Any, Callable


class HygieneConfigError(ValueError):
    """Raised when a `.sulde-config.yaml` hygiene block or baseline is invalid."""


@dataclass(frozen=True)
class Finding:
    check: str
    kind: str
    path: str
    symbol: str
    metric: int
    limit: int
    message: str
    severity: str = "error"
    line: int = 1

    def key(self) -> str:
        return f"{self.kind}::{self.path}::{self.symbol}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DEFAULT_FALLBACK_LOG_SINKS: tuple[str, ...] = ("logger", "logging", "log", "stderr", "warn", "warning", "capture_exception", "trace", "metrics")


@dataclass(frozen=True)
class HygieneConfig:
    max_file_lines: int = 800
    max_function_lines: int = 150
    max_nesting_depth: int = 5
    stitching_allowlist: tuple[str, ...] = ()
    canonical_helpers: dict[str, str] = field(default_factory=dict)
    exclude_dirs: tuple[str, ...] = (
        ".git", ".worktrees", ".ai-workspace", ".codex-agent", ".sulde", ".tmp", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".tox", ".pytest_cache",
        ".next", ".nuxt", "oh_modules", "third_party", "vendor", "Pods", ".gradle", ".dart_tool", ".native", "target", "out", "DerivedData",
    )
    dead_module_entrypoints: tuple[str, ...] = ("cli.py", "main.py", "app.py", "manage.py", "wsgi.py", "asgi.py", "bin", "cmd", "scripts")
    dead_module_allowlist: tuple[str, ...] = ()
    dead_module_ignored_dirs: tuple[str, ...] = ("tests", "template", "templates", "docs")
    forbidden_extensions: tuple[str, ...] = (".log", ".blob", ".stdout", ".stderr")
    max_staged_json_kb: int = 500
    allowed_large_json: tuple[str, ...] = ()
    suspicious_dir_patterns: tuple[str, ...] = (r"(?:^|/)(?:evidence|campaign|probes|runs|artifacts)[-_]20\d{2}", r"(?:^|/)[^/]+-20\d{6}/evidence")
    workspace_bloat_dirs: tuple[str, ...] = (".ai-workspace", ".worktrees")
    max_workspace_mb: int = 500
    doc_reality_rules: tuple[dict[str, Any], ...] = ()
    baseline_file: str = ".sulde-hygiene-baseline.json"
    enable_fallback_check: bool = True
    fallback_allowlist: tuple[str, ...] = ()
    fallback_log_sinks: tuple[str, ...] = DEFAULT_FALLBACK_LOG_SINKS
    enable_test_integrity: bool = True
    max_mocks_per_test: int = 4
    test_mock_theater_severity: str = "warning"
    test_weak_only_severity: str = "warning"
    test_integrity_allowlist: tuple[str, ...] = ()
    fail_on_stale: bool = False
    enable_anti_slop: bool = True
    anti_slop_allowlist: tuple[str, ...] = ()
    migrations: tuple[dict[str, Any], ...] = ()
    sections: dict[str, Any] = field(default_factory=dict)


_SECTION_PARSERS: dict[str, Callable[[Any], Any]] = {}


def register_section_parser(name: str, parser: Callable[[Any], Any]) -> None:
    _SECTION_PARSERS[name] = parser


def config_from_mapping(raw: dict[str, Any] | None) -> HygieneConfig:
    if not raw:
        return HygieneConfig()
    if not isinstance(raw, dict):
        raise HygieneConfigError("hygiene configuration must be a mapping")
    d, kw = HygieneConfig(), {}
    for k in ("max_file_lines", "max_function_lines", "max_nesting_depth", "max_staged_json_kb", "max_workspace_mb", "max_mocks_per_test"):
        if isinstance(v := raw.get(k, getattr(d, k)), bool) or not isinstance(v, int) or v < 0:
            raise HygieneConfigError(f"hygiene.{k} must be a non-negative integer")
        kw[k] = v
    for k in ("enable_fallback_check", "enable_test_integrity", "fail_on_stale", "enable_anti_slop"):
        if not isinstance(v := raw.get(k, getattr(d, k)), bool):
            raise HygieneConfigError(f"hygiene.{k} must be a boolean")
        kw[k] = v
    for k in ("stitching_allowlist", "exclude_dirs", "dead_module_entrypoints", "dead_module_allowlist", "dead_module_ignored_dirs", "forbidden_extensions", "allowed_large_json", "suspicious_dir_patterns", "workspace_bloat_dirs", "fallback_allowlist", "fallback_log_sinks", "test_integrity_allowlist", "anti_slop_allowlist"):
        if (v := raw.get(k)) is not None and (not isinstance(v, list) or any(not isinstance(i, str) for i in v)):
            raise HygieneConfigError(f"hygiene.{k} must be a list of strings")
        kw[k] = getattr(d, k) if v is None else tuple(v)
    for k in ("test_mock_theater_severity", "test_weak_only_severity"):
        if (v := raw.get(k, getattr(d, k))) not in {"warning", "error"}:
            raise HygieneConfigError(f"hygiene.{k} must be 'warning' or 'error'")
        kw[k] = v
    if not isinstance(helpers := raw.get("canonical_helpers", {}), dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in helpers.items()):
        raise HygieneConfigError("hygiene.canonical_helpers must map symbol names to module paths")
    for list_k in ("doc_reality_rules", "migrations"):
        if not isinstance(items := raw.get(list_k, []), list) or any(not isinstance(r, dict) for r in items):
            raise HygieneConfigError(f"hygiene.{list_k} must be a list of rule mappings")
        kw[list_k] = tuple(items)
    known = set(kw) | {"canonical_helpers", "baseline_file"}
    sections = {k: (_SECTION_PARSERS[k](v) if k in _SECTION_PARSERS else v) for k, v in raw.items() if k not in known}
    kw.update(canonical_helpers=dict(helpers), baseline_file=str(raw.get("baseline_file", d.baseline_file)), sections=sections)
    return HygieneConfig(**kw)


def is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path)):
        return True
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def acquire_file_lock(guard: Any, lock_fn: Callable[[Any], None], retries: int = 8, delay: float = 0.01) -> bool:
    for i in range(retries + 1):
        try:
            lock_fn(guard)
            return True
        except BlockingIOError:
            time.sleep(delay) if i < retries else None
    return False


def load_config(root: Path) -> HygieneConfig:
    path = root / ".sulde-config.yaml"
    if is_reparse_or_symlink(path):
        raise HygieneConfigError(f"refusing symlinked config: {path}")
    if not path.is_file():
        return HygieneConfig()
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as error:
        raise HygieneConfigError(f"failed to load {path}: {error}") from error
    if data is None:
        return HygieneConfig()
    if not isinstance(data, dict):
        raise HygieneConfigError(".sulde-config.yaml root must be a YAML mapping")
    return config_from_mapping(data.get("hygiene"))


def walk_files(root: Path, excluded: set[str]) -> list[Path]:
    out: list[Path] = []
    for dirpath, dirs, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        dirs[:] = sorted(d for d in dirs if d not in excluded and not (base / d).is_symlink())
        out.extend(p for name in sorted(filenames) if not (p := base / name).is_symlink() and p.is_file())
    return out
