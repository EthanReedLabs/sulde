#!/usr/bin/env python3
"""Safely install Sulde's global Claude and Codex rule blocks."""

from __future__ import annotations

import argparse
import difflib
from datetime import datetime, timezone
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from typing import Sequence


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    from sulde.platform.path_guard import has_symlink_ancestor as _has_symlink_ancestor
    from sulde.platform.path_guard import is_reparse_or_symlink as _is_reparse_or_symlink
except ImportError:
    def _is_reparse_or_symlink(path: Path) -> bool:
        try:
            return path.is_symlink()
        except OSError:
            return False

    def _has_symlink_ancestor(path: Path, *, stop_at: Path | None = None) -> bool:
        cur = path
        while True:
            if _is_reparse_or_symlink(cur):
                return True
            if stop_at is not None and cur == stop_at:
                return False
            parent = cur.parent
            if parent == cur:
                return False
            cur = parent


BEGIN_MARKER = "<!-- sulde:rules:begin -->"
END_MARKER = "<!-- sulde:rules:end -->"
BEGIN_MARKER_RE = re.compile(rb"<!-- sulde:rules:begin(?: sha256=([0-9a-f]{64}))? -->")
TASK_DISPATCH_BEGIN = "<!-- sulde:task-dispatch:begin -->"
TASK_DISPATCH_END = "<!-- sulde:task-dispatch:end -->"
TASK_DISPATCH_SPAN_RE = re.compile(
    r"<!-- sulde:task-dispatch:begin -->.*?<!-- sulde:task-dispatch:end -->",
    re.DOTALL,
)
DEFAULT_BACKUP_LIMIT = 5
AGY_MAX_BYTES = 24000
TEMPLATES = {
    "claude": Path("templates/global/claude-rules.md"),
    "codex": Path("templates/global/codex-agents-rules.md"),
    "agy": Path("templates/global/agy-agents-rules.md"),
}
SHARED_CORE_TEMPLATE = Path("templates/global/_shared-core.md")
DEFAULT_TEMPLATE_TARGETS = ("claude", "codex")
ALL_HOSTS = ("claude", "codex", "agy")
KB_LAUNCHER = Path("bin") / "kb-index"


class ConfigError(RuntimeError):
    """An expected, user-actionable configuration failure."""


def configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def absolute_path(value: str | os.PathLike[str]) -> Path:
    return Path(value).expanduser().resolve(strict=False)


def default_kb_home() -> Path:
    from sulde_paths import kb_home as canonical_kb_home

    return absolute_path(canonical_kb_home())


def quote_command_path(path: os.PathLike[str] | str, platform_name: str) -> str:
    value = str(path)
    if platform_name != "nt":
        value = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
        )
    return f'"{value}"'


def kb_cli_command(kb_home: Path, platform_name: str | None = None) -> str:
    from sulde_paths import launcher_home

    platform_name = platform_name or os.name
    launcher = launcher_home(kb_home) / KB_LAUNCHER
    if platform_name != "nt":
        return quote_command_path(launcher, platform_name)
    candidates = (
        kb_home / "venv" / "Scripts" / "python.exe",
        kb_home / "venv" / "bin" / "python",
    )
    python_path = next((path for path in candidates if path.is_file()), candidates[0])
    return (
        f"{quote_command_path(python_path, platform_name)} "
        f"{quote_command_path(launcher, platform_name)}"
    )


def has_templates(path: Path, targets: Sequence[str] | None = None) -> bool:
    wanted = DEFAULT_TEMPLATE_TARGETS if targets is None else targets
    return all((path / TEMPLATES[kind]).is_file() for kind in wanted)


def is_repo_root(path: Path) -> bool:
    return (path / "knowledge/INDEX.md").is_file()


def version_key(path: Path) -> tuple[int, ...]:
    return tuple(int(piece) if piece.isdigit() else 0 for piece in path.name.split("."))


def root_candidates() -> list[Path]:
    override = os.environ.get("SULDE_PLUGIN_ROOT")
    candidates: list[Path] = []
    if override:
        candidates.append(absolute_path(override))
    candidates.append(Path(__file__).resolve().parents[2])
    cache = Path.home() / ".claude/plugins/cache/sulde/sulde-cc"
    try:
        if cache.is_dir():
            candidates.extend(sorted(cache.iterdir(), key=version_key, reverse=True))
    except OSError:
        pass
    return candidates


def resolve_repo_root() -> Path | None:
    for candidate in root_candidates():
        if is_repo_root(candidate):
            return candidate
    return None


def template_root(targets: Sequence[str] | None = None) -> Path:
    for candidate in root_candidates():
        if has_templates(candidate, targets):
            return candidate
    raise ConfigError("could not locate canonical templates in a Sulde plugin source")


def _dispatch_toggle():
    local = Path(__file__).resolve().parents[2] / "sulde/advisory/dispatch_toggle.py"
    if local.is_file():
        if (mod := sys.modules.get("_sulde_local_dispatch_toggle")) is not None:
            return mod
        spec = importlib.util.spec_from_file_location("_sulde_local_dispatch_toggle", local)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            spec.loader.exec_module(mod)
            return mod
    return importlib.import_module("sulde.advisory.dispatch_toggle")


def _apply_task_dispatch_markers(text: str, *, enabled: bool) -> str:
    if enabled:
        return text.replace(TASK_DISPATCH_BEGIN, "").replace(TASK_DISPATCH_END, "")
    return re.sub(r"\n{3,}", "\n\n", TASK_DISPATCH_SPAN_RE.sub("", text))


def _check_task_dispatch_markers(text: str) -> bool:
    pos, count = 0, 0
    while True:
        b, e = text.find(TASK_DISPATCH_BEGIN, pos), text.find(TASK_DISPATCH_END, pos)
        if b == -1 and e == -1:
            return count >= 1
        if b == -1 or e == -1 or e < b:
            return False
        next_b = text.find(TASK_DISPATCH_BEGIN, b + len(TASK_DISPATCH_BEGIN))
        if next_b != -1 and next_b < e:
            return False
        count, pos = count + 1, e + len(TASK_DISPATCH_END)


def render_template(
    kind: str, templates_root: Path, repo_root: Path | None, kb_home: Path, *, task_dispatch: bool = True
) -> tuple[str, bool]:
    path = templates_root / TEMPLATES[kind]
    try:
        canonical = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"template is not valid UTF-8: {path}: {exc}") from exc
    rendered = _apply_task_dispatch_markers(canonical, enabled=task_dispatch)
    rendered = rendered.replace("{KB_CLI}", kb_cli_command(kb_home))
    rendered = rendered.replace("{TASK_AUTHORING}", str(templates_root / "spec/task-authoring.md"))
    rendered = rendered.replace("{KB_HOME}", str(kb_home))
    from sulde_paths import launcher_home

    rendered = rendered.replace("{SULDE_BIN}", str(launcher_home(kb_home) / "bin"))
    if repo_root is not None:
        rendered = rendered.replace("{REPO_ROOT}", str(repo_root))
    return rendered.rstrip("\n"), repo_root is not None


def _block_body_sha256(body: bytes) -> str:
    return hashlib.sha256(body.replace(b"\r\n", b"\n")).hexdigest()


def desired_block(rendered: str) -> bytes:
    body = rendered.replace("\r\n", "\n").encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    return f"<!-- sulde:rules:begin sha256={digest} -->\n{rendered}\n{END_MARKER}\n".encode("utf-8")


def read_target(path: Path) -> bytes | None:
    if _is_reparse_or_symlink(path) or _has_symlink_ancestor(path, stop_at=path.parent):
        raise ConfigError(f"refusing symlink or reparse target path: {path}")
    if not path.exists():
        return None
    if not path.is_file():
        raise ConfigError(f"target path is not a file: {path}")
    return path.read_bytes()


def locate_block(raw: bytes, force: bool = False) -> tuple[int, int] | None:
    end = END_MARKER.encode()
    begins = [match.start() for match in BEGIN_MARKER_RE.finditer(raw)]
    ends = [match.start() for match in re.finditer(re.escape(end), raw)]
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1 or begins[0] >= ends[0]:
        if not force:
            raise ConfigError("malformed or duplicate Sulde rule markers; inspect the file or use --force")
        if not begins or not ends or begins[0] >= ends[-1]:
            raise ConfigError("cannot safely repair unmatched or reversed Sulde rule markers")
        start, end_start = begins[0], ends[-1]
    else:
        start, end_start = begins[0], ends[0]
    finish = end_start + len(end)
    if raw[finish : finish + 2] == b"\r\n":
        finish += 2
    elif raw[finish : finish + 1] == b"\n":
        finish += 1
    return start, finish


def _is_tampered_managed_block(block_bytes: bytes) -> bool:
    match = BEGIN_MARKER_RE.match(block_bytes)
    if match is None or match.group(1) is None:
        return False
    expected = match.group(1).decode("ascii")
    rest = block_bytes[match.end() :]
    if rest.startswith(b"\r\n"):
        rest = rest[2:]
    elif rest.startswith(b"\n"):
        rest = rest[1:]
    end = END_MARKER.encode()
    idx = rest.rfind(end)
    if idx < 0:
        return True
    body = rest[:idx]
    if body.endswith(b"\r\n"):
        body = body[:-2]
    elif body.endswith(b"\n"):
        body = body[:-1]
    return _block_body_sha256(body) != expected


def separator_before(raw: bytes, start: int) -> tuple[int, bytes]:
    if start == 0:
        return start, b""
    if raw[max(0, start - 2) : start] == b"\r\n":
        return start - 2, b"\r\n"
    if raw[start - 1 : start] == b"\n":
        return start - 1, b"\n"
    return start, b""


def install_content(raw: bytes | None, block: bytes, force: bool) -> bytes:
    current = raw or b""
    location = locate_block(current, force)
    if location is not None:
        start, finish = location
        return current[:start] + block + current[finish:]
    separator = b"\n" if current else b""
    return current + separator + block


def uninstall_content(raw: bytes | None, force: bool) -> bytes | None:
    if raw is None:
        return None
    location = locate_block(raw, force)
    if location is None:
        return raw
    start, finish = location
    removal_start, _ = separator_before(raw, start)
    return raw[:removal_start] + raw[finish:]


def backup_path(path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    candidate = path.with_name(f"{path.name}.{stamp}.bak")
    suffix = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.{stamp}.{suffix}.bak")
        suffix += 1
    return candidate


def prune_generated_backups(path: Path, limit: int) -> None:
    if limit == 0:
        return
    pattern = re.compile(
        rf"^{re.escape(path.name)}\."
        r"(?P<stamp>\d{8}T\d{6}\.\d{6}Z)"
        r"(?:\.(?P<suffix>[1-9]\d*))?\.bak$"
    )
    matches: list[tuple[str, int, Path]] = []
    for candidate in path.parent.iterdir():
        match = pattern.fullmatch(candidate.name)
        if match and candidate.is_file():
            matches.append((match.group("stamp"), int(match.group("suffix") or 0), candidate))
    matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, _, candidate in matches[limit:]:
        candidate.unlink()


def atomic_write(path: Path, content: bytes, original: bytes | None, limit: int) -> Path | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    original_mode: int | None = None
    if original is not None:
        backup = backup_path(path)
        shutil.copy2(path, backup)
        original_mode = stat.S_IMODE(path.stat().st_mode)
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if original_mode is not None:
            os.chmod(temporary, original_mode)
        os.replace(temporary, path)
        prune_generated_backups(path, limit)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return backup


def diff_summary(path: Path, actual: bytes | None, wanted: bytes) -> str:
    actual_text = "" if actual is None else actual.decode("utf-8", errors="replace")
    wanted_text = wanted.decode("utf-8")
    return "".join(difflib.unified_diff(
        actual_text.splitlines(keepends=True), wanted_text.splitlines(keepends=True),
        fromfile=str(path), tofile=f"{path} (expected)", n=2,
    ))


def selected_targets(
    args: argparse.Namespace, *, include_agy_in_all: bool = False
) -> list[tuple[str, Path]]:
    defaults = {
        "claude": Path.home() / ".claude/CLAUDE.md",
        "codex": Path.home() / ".codex/AGENTS.md",
        "agy": Path.home() / ".gemini/AGENTS.md",
    }
    overrides = {"claude": args.claude_md, "codex": args.agents_md, "agy": args.agy_md}
    default_all = list(ALL_HOSTS) if include_agy_in_all else ["claude", "codex"]
    kinds = [args.target] if args.target != "all" else default_all
    return [(kind, absolute_path(overrides[kind]) if overrides[kind] else absolute_path(defaults[kind])) for kind in kinds]


def _resolve_homes(args: argparse.Namespace) -> tuple[Path, Path]:
    dt = _dispatch_toggle()
    raw_sulde = getattr(args, "sulde_home", None)
    sulde_home = absolute_path(raw_sulde) if raw_sulde else dt.resolve_sulde_home()
    if args.kb_home:
        kb = absolute_path(args.kb_home)
    elif raw_sulde and not os.environ.get("SULDE_KB_HOME"):
        kb = sulde_home / "data" / "kb"
    else:
        kb = default_kb_home()
    return sulde_home, kb


def _os_real_home() -> Path:
    if os.name == "nt":
        drive, hpath = os.environ.get("HOMEDRIVE", ""), os.environ.get("HOMEPATH", "")
        if drive and hpath:
            return Path(drive + hpath).resolve()
    else:
        try:
            import pwd
            return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        except (ImportError, KeyError, OSError):
            pass
    return Path.home().resolve()


def _assert_paths_isolated(paths: Sequence[Path]) -> None:
    if os.environ.get("SULDE_TEST_MODE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    temp_dir, real_home = Path(tempfile.gettempdir()).resolve(), _os_real_home()
    for path in paths:
        try:
            resolved = path.resolve(strict=False)
        except OSError:
            continue
        if not resolved.is_relative_to(temp_dir) and resolved.is_relative_to(real_home):
            raise ConfigError(f"SULDE_TEST_MODE=1 refuses writing under real home: {path}")


def _assert_test_isolation(args: argparse.Namespace, targets: list[tuple[str, Path]]) -> None:
    del args
    _assert_paths_isolated([path for _kind, path in targets])


def _read_json_dict(path: Path) -> dict[str, object] | None:
    if not os.path.lexists(path) or _is_reparse_or_symlink(path) or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _unique_dirs(candidates: Sequence[Path]) -> list[Path]:
    seen: set[Path] = set()
    out: list[Path] = []
    for item in candidates:
        res = item.expanduser().resolve(strict=False)
        if res not in seen and not _is_reparse_or_symlink(item) and item.is_dir():
            seen.add(res)
            out.append(item)
    return out


def _discover_codex_roots(
    explicit: str | None, kb_home: Path
) -> tuple[list[Path], Path | None, dict[str, object] | None]:
    dep_path = kb_home / "deployment-generation.json"
    dep_data = _read_json_dict(dep_path)
    if explicit:
        root = absolute_path(explicit)
        if not root.is_dir():
            raise ConfigError(f"explicit --codex-plugin-root does not exist: {root}")
        roots = [root]
        if dep_data and isinstance(dep_data.get("installed_plugin"), str) and absolute_path(str(dep_data["installed_plugin"])) == root:
            art = absolute_path(str(dep_data["artifact"])) / "plugins/sulde" if isinstance(dep_data.get("artifact"), str) else None
            if art and art.is_dir():
                roots.append(art)
            return _unique_dirs(roots), dep_path, dep_data
        return _unique_dirs(roots), None, None
    cands = [
        absolute_path(str(dep_data[k])) / ("plugins/sulde" if k == "artifact" else "")
        for k in ("installed_plugin", "artifact")
        if dep_data and isinstance(dep_data.get(k), str)
    ]
    roots = _unique_dirs(cands)
    if roots:
        return roots, dep_path if dep_data else None, dep_data
    cache = Path.home() / ".codex/plugins/cache/sulde-local/sulde"
    return (_unique_dirs([p for p in sorted(cache.iterdir(), key=version_key, reverse=True) if p.is_dir()]) if cache.is_dir() else []), None, None


def _discover_claude_roots(explicit: str | None) -> list[Path]:
    if explicit:
        root = absolute_path(explicit)
        if not root.is_dir():
            raise ConfigError(f"explicit --claude-plugin-root does not exist: {root}")
        return [root]
    cands: list[Path] = []
    pdir = Path.home() / ".claude/plugins"
    inst = _read_json_dict(pdir / "installed_plugins.json")
    if inst:
        plugins = inst.get("plugins")
        entry = plugins.get("sulde-cc@sulde") if isinstance(plugins, dict) else inst.get("sulde-cc@sulde")
        first = entry[0] if isinstance(entry, list) and entry else entry
        if isinstance(first, dict) and isinstance(first.get("installPath"), str):
            cands.append(absolute_path(first["installPath"]))
    mkt = _read_json_dict(pdir / "known_marketplaces.json")
    if mkt and isinstance(mkt.get("sulde"), dict) and isinstance(mkt["sulde"].get("installLocation"), str):
        loc = str(mkt["sulde"]["installLocation"]).strip()
        if loc:
            cands.append(absolute_path(loc))
    roots = _unique_dirs(cands)
    if roots:
        return roots
    cache = pdir / "cache/sulde/sulde-cc"
    return _unique_dirs([p for p in sorted(cache.iterdir(), key=version_key, reverse=True) if p.is_dir()]) if cache.is_dir() else []


def _discover_host_plugin(
    kind: str, args: argparse.Namespace, kb_home: Path
) -> tuple[list[Path], Path | None, dict[str, object] | None]:
    if kind == "codex":
        return _discover_codex_roots(args.codex_plugin_root, kb_home)
    if kind == "claude":
        return _discover_claude_roots(args.claude_plugin_root), None, None
    if args.agy_plugin_root:
        root = absolute_path(args.agy_plugin_root)
        if not root.is_dir():
            raise ConfigError(f"explicit --agy-plugin-root does not exist: {root}")
        return [root], None, None
    default = Path.home() / ".gemini/config/plugins/sulde"
    return ([default] if default.is_dir() else []), None, None


def _preflight_host_plugin(
    kind: str, roots: list[Path], dep_path: Path | None, dep_data: dict[str, object] | None, *, force: bool
) -> Path | None:
    if not roots:
        return None
    dt = _dispatch_toggle()
    for root in roots:
        if _is_reparse_or_symlink(root) or not root.is_dir():
            raise ConfigError(f"{kind}: unsafe or missing plugin root: {root}")
    if kind == "codex" and dep_path and dep_data:
        raw_inst, sealed_sha = dep_data.get("installed_plugin"), dep_data.get("plugin_tree_sha256")
        if isinstance(raw_inst, str) and isinstance(sealed_sha, str):
            cand = absolute_path(raw_inst)
            if any(r.resolve(strict=False) == cand for r in roots):
                try:
                    actual_sha = dt.plugin_tree_digest(cand)
                except ValueError as exc:
                    raise ConfigError(f"codex: cannot verify sealed plugin digest: {exc}") from exc
                if actual_sha != sealed_sha and not force:
                    raise ConfigError(f"codex: installed plugin digest mismatch against deployment-generation.json; use --force: {cand}")
                return cand
    return None


def _apply_host_plugin(
    roots: list[Path], sealed_root: Path | None, dep_path: Path | None, dep_data: dict[str, object] | None,
    *, enabled: bool, dry_run: bool, source_root: Path | None,
) -> dict[str, object]:
    if not roots:
        return {"status": "skipped_not_installed", "roots": []}
    if dry_run:
        return {"status": "dry_run", "roots": [str(r) for r in roots], "would_reseal": sealed_root is not None}
    dt = _dispatch_toggle()
    synced = [{"root": str(r), **dt.sync_plugin_dispatch_skills(r, enabled=enabled, source_root=source_root)} for r in roots]
    resealed_sha: str | None = None
    if sealed_root is not None and dep_path is not None and dep_data is not None:
        resealed_sha = dt.plugin_tree_digest(sealed_root)
        updated_dep = {**dep_data, "plugin_tree_sha256": resealed_sha, "task_dispatch_skills_enabled": enabled}
        atomic_write(dep_path, (json.dumps(updated_dep, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"), None, 0)
    return {"status": "synced", "roots": synced, "resealed_plugin_tree_sha256": resealed_sha}


def _preflight_rule_toggle(
    kind: str, path: Path, *, explicit_md: bool, templates_root: Path, repo_root: Path | None,
    kb_home: Path, enabled: bool, force: bool, dry_run: bool,
) -> tuple[str, bytes | None, bytes | None]:
    original = read_target(path)
    location = locate_block(original or b"", force) if original is not None else None
    if location is None and not explicit_md:
        return "skipped_no_rule_file", original, None
    rendered, _ = render_template(kind, templates_root, repo_root, kb_home, task_dispatch=enabled)
    block = desired_block(rendered)
    if original is not None and not force and location is not None and _is_tampered_managed_block(original[location[0] : location[1]]):
        if not dry_run:
            bak = backup_path(path)
            shutil.copy2(path, bak)
            raise ConfigError(f"{kind}: managed block modified manually; backup saved to {bak}; inspect or use --force")
        raise ConfigError(f"{kind}: managed block modified manually; inspect or use --force")
    updated = install_content(original, block, force)
    if kind == "agy" and len(updated) > AGY_MAX_BYTES:
        raise ConfigError(f"agy: target file exceeds {AGY_MAX_BYTES}-byte AGY rule cap ({len(updated)}B): {path}")
    if updated == original:
        return "no_change", original, updated
    return ("dry_run" if dry_run else "write"), original, updated


def _run_task_dispatch(args: argparse.Namespace) -> int:
    dt = _dispatch_toggle()
    sulde_home, kb_home = _resolve_homes(args)
    targets = selected_targets(args, include_agy_in_all=True)
    explicit_mds = {"claude": bool(args.claude_md), "codex": bool(args.agents_md), "agy": bool(args.agy_md)}
    if args.task_dispatch == "status":
        report: dict[str, object] = {"sulde_home": str(sulde_home), "kb_home": str(kb_home), "hosts": {}}
        for kind, rule_path in targets:
            roots, _, _ = _discover_host_plugin(kind, args, kb_home)
            raw_rule = read_target(rule_path)
            report["hosts"][kind] = {
                "host_feature": dt.resolve_host_dispatch_enabled(kind, sulde_home=sulde_home),
                "effective": dt.resolve_task_dispatch(host=kind, cwd=Path.cwd(), sulde_home=sulde_home),
                "plugins": [{"root": str(r), **dt.inspect_plugin_dispatch_skills(r)} for r in roots],
                "rule_file": {"path": str(rule_path), "has_managed_block": bool(raw_rule and locate_block(raw_rule, False) is not None)},
            }
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) if args.json else "\n".join(
            f"{k}: host_feature={v['host_feature']} effective={v['effective']['enabled']} (layer={v['effective']['layer']}, source={v['effective']['source']}) plugins={len(v['plugins'])}"
            for k, v in report["hosts"].items()
        ))
        return 0
    enabled = args.task_dispatch == "on"
    discovered = {kind: _discover_host_plugin(kind, args, kb_home) for kind, _ in targets}
    if not args.dry_run:
        write_paths: list[Path] = [dt.host_features_path(sulde_home=sulde_home)]
        for kind, rule_path in targets:
            roots, dep_path, _ = discovered[kind]
            write_paths.extend(roots)
            if dep_path is not None:
                write_paths.append(dep_path)
            if explicit_mds[kind] or (rule_path.is_file() and locate_block(read_target(rule_path) or b"", args.force)):
                write_paths.append(rule_path)
        _assert_paths_isolated(write_paths)
    templates_root = template_root([kind for kind, _ in targets])
    repo_root = absolute_path(args.source_root) if args.source_root else resolve_repo_root()
    planned: dict[str, tuple[Path | None, tuple[str, bytes | None, bytes | None]]] = {}
    for kind, rule_path in targets:
        roots, dep_path, dep_data = discovered[kind]
        sealed_root = _preflight_host_plugin(kind, roots, dep_path, dep_data, force=args.force)
        rule_plan = _preflight_rule_toggle(kind, rule_path, explicit_md=explicit_mds[kind], templates_root=templates_root, repo_root=repo_root, kb_home=kb_home, enabled=enabled, force=args.force, dry_run=args.dry_run)
        planned[kind] = (sealed_root, rule_plan)
    results: dict[str, object] = {"mode": args.task_dispatch, "dry_run": args.dry_run, "sulde_home": str(sulde_home), "hosts": {}}
    for kind, rule_path in targets:
        roots, dep_path, dep_data = discovered[kind]
        sealed_root, (r_status, orig, upd) = planned[kind]
        plugin_res = _apply_host_plugin(roots, sealed_root, dep_path, dep_data, enabled=enabled, dry_run=args.dry_run, source_root=repo_root)
        backup = atomic_write(rule_path, upd, orig, args.backup_limit) if (r_status == "write" and upd is not None) else None
        rule_res = {"status": "updated", "path": str(rule_path), "backup": str(backup) if backup else None} if r_status == "write" else {"status": r_status, "path": str(rule_path)}
        if not args.dry_run:
            dt.set_host_task_dispatch(kind, enabled, sulde_home=sulde_home)
        results["hosts"][kind] = {"enabled": enabled, "plugin": plugin_res, "rule": rule_res}
    print(json.dumps(results, ensure_ascii=False, indent=2, sort_keys=True) if args.json else "\n".join(
        f"{k}: task_dispatch={args.task_dispatch} plugin={v['plugin']['status']} rule={v['rule']['status']}"
        for k, v in results["hosts"].items()
    ))
    return 0


def check_templates(root: Path | None = None) -> int:
    templates_root = root or template_root(tuple(TEMPLATES))
    core_path = templates_root / SHARED_CORE_TEMPLATE
    if not core_path.is_file():
        raise ConfigError(f"missing shared core template: {core_path}")
    core = core_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    failed = False
    for kind, rel in TEMPLATES.items():
        path = templates_root / rel
        if not path.is_file():
            print(f"{kind}: missing template: {path}", file=sys.stderr)
            failed = True
            continue
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        if not text.startswith(core):
            print(f"{kind}: template drifted from _shared-core.md prefix: {path}", file=sys.stderr)
            failed = True
        if not _check_task_dispatch_markers(text):
            print(f"{kind}: unbalanced or missing task-dispatch markers: {path}", file=sys.stderr)
            failed = True
        if kind == "agy" and len(text.encode("utf-8")) > AGY_MAX_BYTES:
            print(f"agy: template exceeds {AGY_MAX_BYTES} bytes: {path}", file=sys.stderr)
            failed = True
    if not failed:
        print("templates: shared core prefix, task-dispatch markers, and AGY size budget OK")
    return 1 if failed else 0


def run(args: argparse.Namespace) -> int:
    if args.check_templates:
        return check_templates()
    if getattr(args, "task_dispatch", None):
        return _run_task_dispatch(args)
    targets = selected_targets(args)
    if not args.check and not args.dry_run:
        _assert_test_isolation(args, targets)
    # Recovery uses the existing block even when the source installation is gone.
    if not args.uninstall:
        templates_root = template_root([kind for kind, _ in targets])
        repo_root = absolute_path(args.source_root) if getattr(args, "source_root", None) else resolve_repo_root()
        sulde_home, kb = _resolve_homes(args)
        dt = _dispatch_toggle()
    failed = False
    for kind, path in targets:
        if not args.uninstall:
            override = getattr(args, "rule_task_dispatch", "auto")
            td_enabled = (
                dt.resolve_host_dispatch_enabled(kind, sulde_home=sulde_home)
                if override == "auto"
                else (override == "on")
            )
            rendered, repo_resolved = render_template(
                kind, templates_root, repo_root, kb, task_dispatch=td_enabled
            )
            if not repo_resolved and "{REPO_ROOT}" in rendered:
                print(f"warning: {kind}: REPO_ROOT unresolved; placeholder retained", file=sys.stderr)
            block = desired_block(rendered)
        original = read_target(path)
        if args.check:
            location = locate_block(original or b"", args.force)
            actual = None if location is None else (original or b"")[location[0] : location[1]]
            if actual != block:
                reason = "missing" if location is None else "drifted"
                print(f"{kind}: rule block {reason}: {path}", file=sys.stderr)
                print(diff_summary(path, actual, block), file=sys.stderr, end="")
                failed = True
            else:
                print(f"{kind}: rule block OK: {path}")
            continue
        if args.install and original is not None and not args.force:
            location = locate_block(original, False)
            if location is not None and _is_tampered_managed_block(original[location[0] : location[1]]):
                if not args.dry_run:
                    bak = backup_path(path)
                    shutil.copy2(path, bak)
                    raise ConfigError(
                        f"{kind}: managed block modified manually; backup saved to {bak}; inspect or use --force"
                    )
                raise ConfigError(
                    f"{kind}: managed block modified manually; inspect or use --force"
                )
        updated = install_content(original, block, args.force) if args.install else uninstall_content(original, args.force)
        if args.install and kind == "agy" and updated is not None:
            if len(updated) > AGY_MAX_BYTES:
                raise ConfigError(f"agy: target file exceeds {AGY_MAX_BYTES}-byte AGY rule cap ({len(updated)}B): {path}")
            if b"@[" in updated or b"@import" in updated:
                print(f"warning: agy: @import/include detected in {path}; verify expanded size <= {AGY_MAX_BYTES}B", file=sys.stderr)
        if updated == original:
            print(f"{kind}: no change: {path}")
            continue
        if args.dry_run:
            print(f"{kind}: dry-run: would write {path}")
            print(diff_summary(path, original, updated or b""), end="")
            continue
        backup = atomic_write(path, updated or b"", original, args.backup_limit)
        action = "installed" if args.install else "removed"
        note = f"; backup: {backup}" if backup else ""
        print(f"{kind}: rule block {action}: {path}{note}")
    return 1 if failed else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    for flag in ("--install", "--check", "--uninstall", "--check-templates"):
        action.add_argument(flag, action="store_true")
    action.add_argument("--task-dispatch", choices=("on", "off", "status"))
    parser.add_argument("--target", choices=("claude", "codex", "agy", "all"), default="all")
    for flag in ("--dry-run", "--force", "--json"):
        parser.add_argument(flag, action="store_true")
    for flag in ("--claude-md", "--agents-md", "--agy-md", "--kb-home", "--sulde-home",
                 "--claude-plugin-root", "--codex-plugin-root", "--agy-plugin-root", "--source-root"):
        parser.add_argument(flag)
    parser.add_argument("--rule-task-dispatch", choices=("auto", "on", "off"), default="auto")
    parser.add_argument("--backup-limit", type=int, default=DEFAULT_BACKUP_LIMIT)
    args = parser.parse_args(argv)
    read_only_action = args.check or args.check_templates or args.task_dispatch == "status"
    if args.dry_run and read_only_action:
        parser.error("--dry-run is only valid with --install, --uninstall, or --task-dispatch on|off")
    if args.force and read_only_action:
        parser.error("--force is only valid with --install, --uninstall, or --task-dispatch on|off")
    if args.backup_limit < 0:
        parser.error("--backup-limit must be non-negative")
    return args


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    try:
        return run(parse_args(argv))
    except ConfigError as exc:
        print(f"configure-global: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"configure-global: filesystem error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
