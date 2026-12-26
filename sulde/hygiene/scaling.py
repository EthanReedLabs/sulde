"""Unbounded scaling static probes and command-fingerprint trusted budget runner."""

from __future__ import annotations

import argparse, ast, hashlib, json, os, re, shutil, stat, subprocess, time
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, acquire_file_lock, config_from_mapping, is_reparse_or_symlink, register_section_parser
from sulde.hygiene._cache import ALL_CODE_EXTS, ParsedFileCache, classify_hygiene_path, normalize_rel, parse_ast_safe, strip_brace_code
from sulde.paths import sulde_home
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.path_guard import open_regular_lock

SCALING_KINDS: tuple[str, ...] = ("unbounded_fs_walk", "unbounded_cache", "loop_io_n_plus_one", "unmanaged_resource", "heavy_top_level_import")
_ALLOW_RE = re.compile(r"(?:#|//)\s*sulde:allow-unbounded\s*\(\s*reason\s*=\s*([^)\s][^)]*)\)")
_TS_READDIR_RE, _TS_REC_FLAG, _FAST_ENTRIES, _TRUST_SCHEMA = re.compile(r"\breaddir(?:Sync)?\s*\("), re.compile(r"\brecursive\s*:\s*true\b"), ("hooks/**", "**/cli.py"), "sulde-trusted-commands-v1"
_HEAVY_PKGS = frozenset({"torch", "numpy", "pandas", "fastembed", "onnxruntime", "psycopg", "psycopg2", "scipy", "matplotlib", "tensorflow", "transformers", "cv2", "PIL", "sklearn", "boto3"})
_HTTP_MODS, _HTTP_METH, _SQL_METH = frozenset({"requests", "httpx", "urllib"}), frozenset({"get", "post", "put", "delete", "patch", "head", "request", "urlopen"}), frozenset({"execute", "query"})


@dataclass(frozen=True)
class ScalingConfig:
    fast_entry_globs: tuple[str, ...] = _FAST_ENTRIES
    heavy_packages: frozenset[str] = _HEAVY_PKGS


@dataclass(frozen=True)
class PerfBudget:
    id: str
    command: tuple[str, ...]
    max_ms: int
    timeout_s: int = 30


def register_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--scaling", action="store_true", help="Check unbounded scaling, caching, N+1 loop I/O, and resource leaks")


def parse_scaling_config(raw: Any) -> ScalingConfig:
    if not raw:
        return ScalingConfig()
    if not isinstance(raw, dict) or not isinstance(fg := raw.get("fast_entry_globs", list(_FAST_ENTRIES)), list) or any(not isinstance(x, str) for x in fg) or not isinstance(hp := raw.get("heavy_packages", list(_HEAVY_PKGS)), list) or any(not isinstance(x, str) for x in hp):
        raise HygieneConfigError("hygiene.scaling invalid")
    return ScalingConfig(tuple(fg), frozenset(hp))

def parse_perf_budgets(raw: Any) -> tuple[PerfBudget, ...]:
    if not raw or not isinstance(raw, list):
        if raw:
            raise HygieneConfigError("hygiene.perf_budgets must be a list")
        return ()
    out = []
    for idx, i in enumerate(raw):
        ms, to = (i.get("max_ms", 5000), i.get("timeout_s", 30)) if isinstance(i, dict) else (0, 0)
        if not isinstance(i, dict) or not isinstance(i.get("id"), str) or not isinstance(i.get("command"), list) or not i["command"] or any(not isinstance(c, str) for c in i["command"]) or isinstance(ms, bool) or not isinstance(ms, int) or ms <= 0 or isinstance(to, bool) or not isinstance(to, int) or to <= 0:
            raise HygieneConfigError(f"hygiene.perf_budgets[{idx}] invalid")
        out.append(PerfBudget(i["id"], tuple(i["command"]), ms, to))
    return tuple(out)

register_section_parser("scaling", parse_scaling_config)
register_section_parser("perf_budgets", parse_perf_budgets)

def _has_allow(lines: tuple[str, ...], ln: int) -> bool:
    return any(_ALLOW_RE.search(lines[i - 1]) for i in range(max(1, ln - 1), min(len(lines), ln) + 1))

def _cname(n: ast.Call) -> tuple[str, str]:
    if isinstance(n.func, ast.Attribute):
        v = n.func.value
        return (v.id if isinstance(v, ast.Name) else v.attr if isinstance(v, ast.Attribute) else ""), n.func.attr
    return ("", n.func.id) if isinstance(n.func, ast.Name) else ("", "")

def _walk_pruned(loop: ast.For) -> bool:
    if not isinstance(loop.target, (ast.Tuple, ast.List)) or len(loop.target.elts) != 3 or not isinstance(loop.target.elts[1], ast.Name):
        return True
    dn = loop.target.elts[1].id
    return any((isinstance(n, ast.Assign) and any(isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == dn and isinstance(t.slice, ast.Slice) for t in n.targets)) or (isinstance(n, ast.Call) and _cname(n) in {(dn, "remove"), (dn, "clear"), (dn, "pop")}) or (isinstance(n, ast.Delete) and any(isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == dn for t in n.targets)) for n in ast.walk(loop))

def _walk_scope(stmts: list[ast.stmt]) -> list[ast.AST]:
    out, stack = [], list(stmts)
    while stack:
        (out.append(n), stack.extend(ast.iter_child_nodes(n))) if not isinstance(n := stack.pop(), (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else None
    return out

def _check_caches(rel: str, tree: ast.Module, lines: tuple[str, ...]) -> list[Finding]:
    out, mod_c, grown, bounded = [], {}, set(), set()
    for s in tree.body:
        tgt, val = (s.targets[0], s.value) if isinstance(s, ast.Assign) and len(s.targets) == 1 else ((s.target, s.value) if isinstance(s, ast.AnnAssign) and s.value is not None else (None, None))
        if isinstance(tgt, ast.Name) and ((isinstance(val, ast.Dict) and not val.keys) or (isinstance(val, ast.List) and not val.elts)) and any(w in tgt.id.lower() for w in ("cache", "memo", "store", "buffer", "history")) and not _has_allow(lines, s.lineno):
            mod_c[tgt.id] = s.lineno
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in n.decorator_list:
                ln = getattr(d, "lineno", n.lineno)
                lru_none = isinstance(d, ast.Call) and _cname(d)[1] == "lru_cache" and ((d.args and isinstance(d.args[0], ast.Constant) and d.args[0].value is None) or any(k.arg == "maxsize" and isinstance(k.value, ast.Constant) and k.value.value is None for k in d.keywords))
                out.append(Finding("scaling", "unbounded_cache", rel, n.name, 1, 0, f"{rel}:{ln} {n.name} uses unbounded memoization cache", "warning", ln)) if not _has_allow(lines, ln) and (((isinstance(d, ast.Name) and d.id == "cache") or (isinstance(d, ast.Attribute) and d.attr == "cache")) or lru_none) else None
        elif isinstance(n, ast.Call) and (rc := _cname(n))[0] in mod_c:
            (grown if rc[1] in {"append", "extend", "setdefault", "update"} else bounded if rc[1] in {"pop", "popitem", "clear"} else set()).add(rc[0])
        elif isinstance(n, (ast.Assign, ast.Delete)):
            (grown if isinstance(n, ast.Assign) else bounded).update(t.value.id for t in n.targets if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in mod_c)
    return out + [Finding("scaling", "unbounded_cache", rel, nm, 1, 0, f"{rel}:{mod_c[nm]} module-level container '{nm}' grows without eviction", "warning", mod_c[nm]) for nm in sorted(grown - bounded)]

def _check_unmanaged(rel: str, fn: ast.FunctionDef | ast.AsyncFunctionDef, scope: str, lines: tuple[str, ...]) -> list[Finding]:
    nodes, hits = _walk_scope(fn.body), {}
    managed = {id(i.context_expr) for n in nodes if isinstance(n, (ast.With, ast.AsyncWith)) for i in n.items} | {id(n.value) for n in nodes if isinstance(n, ast.Return) and isinstance(n.value, ast.Call)} | {id(n.args[0]) for n in nodes if isinstance(n, ast.Call) and _cname(n)[1] == "enter_context" and n.args}
    has_wait = any(isinstance(n, ast.Call) and (a := _cname(n)[1]) in {"wait", "communicate"} and (any(k.arg == "timeout" for k in n.keywords) or (a == "wait" and len(n.args) >= 1) or (a == "communicate" and len(n.args) >= 2)) for n in nodes)
    for n in nodes:
        if isinstance(n, ast.Call) and id(n) not in managed and not _has_allow(lines, n.lineno) and (((r := _cname(n)[0]) == "subprocess" and (a := _cname(n)[1]) == "Popen" and not has_wait) or ((a := _cname(n)[1]) == "open" and r == "" and n.args)):
            hits.setdefault(a, []).append(n.lineno)
    return [Finding("scaling", "unmanaged_resource", rel, f"{scope}:{tag}", len(lns), 0, f"{rel}:{min(lns)} {scope} has unmanaged {tag}() ({len(lns)}x)", "warning", min(lns)) for tag, lns in sorted(hits.items())]

def _small_range(it: ast.AST) -> bool:
    vs = [a.value for a in it.args if isinstance(a, ast.Constant) and isinstance(a.value, int) and not isinstance(a.value, bool)] if (isinstance(it, ast.Call) and _cname(it) == ("", "range") and 1 <= len(it.args) <= 2) else []
    return (len(vs) == 1 and vs[0] <= 12) or (len(vs) == 2 and vs[1] - vs[0] <= 12)

def _loop_io_hits(loop: ast.AST, lines: tuple[str, ...], seen: set[int]) -> list[tuple[str, int]]:
    if _has_allow(lines, loop.lineno) or (isinstance(loop, (ast.For, ast.AsyncFor)) and ((isinstance(it := loop.iter, (ast.Tuple, ast.List, ast.Set)) and len(it.elts) <= 12 and all(isinstance(e, ast.Constant) for e in it.elts)) or _small_range(it) or any(w in (ast.unparse(loop.target) + " " + ast.unparse(it)).lower() for w in ("batch", "chunk")))):
        return []
    body = _walk_scope(getattr(loop, "body", []))
    has_em, out = any(isinstance(n, ast.Call) and _cname(n)[1] == "executemany" for n in body), []
    for sub in body:
        if isinstance(sub, ast.Call) and id(sub) not in seen and not _has_allow(lines, sub.lineno):
            r, a = _cname(sub)
            if (r == "subprocess" and a in {"run", "check_output", "check_call"}) or (r in _HTTP_MODS and a in _HTTP_METH) or a == "urlopen" or (not has_em and a in _SQL_METH and any(k in r.lower() for k in ("cur", "conn", "db", "sql", "sess"))):
                seen.add(id(sub))
                out.append((r or a, sub.lineno))
    return out

def _scan_ts_readdir(norm: str, cleaned: str, lines: tuple[str, ...]) -> list[Finding]:
    lns = []
    for m in _TS_READDIR_RE.finditer(cleaned):
        i, d = m.end(), 1
        while i < len(cleaned) and d > 0:
            d, i = d + (cleaned[i] == "(") - (cleaned[i] == ")"), i + 1
        lns.append(ln) if _TS_REC_FLAG.search(cleaned[m.end() : i]) and not _has_allow(lines, ln := cleaned.count("\n", 0, m.start()) + 1) else None
    return [Finding("scaling", "unbounded_fs_walk", norm, "<module>:readdir", len(lns), 0, f"{norm}:{min(lns)} unbounded recursive readdir ({len(lns)}x)", "error", min(lns))] if lns else []

def inspect_scaling_text(rel: str, content: str, cfg: HygieneConfig, cache: ParsedFileCache | None = None) -> list[Finding]:
    if classify_hygiene_path(norm := normalize_rel(rel)) != "code":
        return []
    scfg, lines = (v if isinstance(v := cfg.sections.get("scaling"), ScalingConfig) else parse_scaling_config(v)), (cache.get_lines(norm) if cache is not None else tuple(content.splitlines()))
    if not norm.endswith(".py"):
        return _scan_ts_readdir(norm, "\n".join(cache.get_brace_cleaned(norm) if cache is not None else strip_brace_code(content)), lines) if PurePosixPath(norm).suffix.lower() in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"} else []
    if (tree := cache.get_ast(norm) if cache is not None else parse_ast_safe(content, norm)) is None:
        return []
    out, fs_hits, io_hits = _check_caches(norm, tree, lines), {}, {}
    if any(fnmatch(norm, g) or (g.startswith("**/") and fnmatch(norm, g[3:])) or PurePosixPath(norm).match(g) for g in scfg.fast_entry_globs):
        for s in tree.body:
            tops = [a.name.split(".")[0] for a in s.names] if isinstance(s, ast.Import) else ([s.module.split(".")[0]] if isinstance(s, ast.ImportFrom) and s.level == 0 and s.module else [])
            out.extend(Finding("scaling", "heavy_top_level_import", norm, t, 1, 0, f"{norm}:{s.lineno} heavy top-level import '{t}' on fast startup path", "warning", s.lineno) for t in tops if t in scfg.heavy_packages)
    def visit(stmts: list[ast.stmt], scope: str) -> None:
        seen_io: set[int] = set()
        for n in _walk_scope(stmts):
            if isinstance(n, ast.Call) and not _has_allow(lines, n.lineno) and (a := _cname(n)[1]) in {"rglob", "glob"} and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str) and ((a == "rglob" and n.args[0].value == "*") or (a == "glob" and "**" in n.args[0].value)):
                fs_hits.setdefault((scope, a), []).append(n.lineno)
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.While)):
                fs_hits.setdefault((scope, "os.walk"), []).append(n.lineno) if isinstance(n, ast.For) and isinstance(n.iter, ast.Call) and _cname(n.iter) == ("os", "walk") and not _has_allow(lines, n.lineno) and not _walk_pruned(n) else None
                [io_hits.setdefault((scope, tag), []).append(ln) for tag, ln in _loop_io_hits(n, lines, seen_io)]
        for st in stmts:
            if isinstance(st, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                sub = st.name if scope == "<module>" else f"{scope}.{st.name}"
                out.extend(_check_unmanaged(norm, st, sub, lines) if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)) else ())
                visit(st.body, sub)
    visit(tree.body, "<module>")
    out.extend(Finding("scaling", "unbounded_fs_walk", norm, f"{sc}:{tag}", len(lns), 0, f"{norm}:{min(lns)} {sc} has {len(lns)} unbounded {tag} call(s)", "error", min(lns)) for (sc, tag), lns in sorted(fs_hits.items()))
    return out + [Finding("scaling", "loop_io_n_plus_one", norm, f"{sc}:{tag}", len(lns), 0, f"{norm}:{min(lns)} {sc} has {len(lns)} potential N+1 I/O call(s) via '{tag}'", "warning", min(lns)) for (sc, tag), lns in sorted(io_hits.items())]

def scan_scaling(root: Path, config: HygieneConfig | dict[str, Any] | None = None, files: Iterable[Path | str] | None = None, *, cache: ParsedFileCache | None = None) -> list[Finding]:
    cfg, fc = config if isinstance(config, HygieneConfig) else config_from_mapping(config), cache or ParsedFileCache(root)
    rels = sorted({normalize_rel(Path(f).resolve().relative_to(fc.root) if Path(f).is_absolute() else f) for f in files}) if files is not None else sorted(p.relative_to(fc.root).as_posix() for p in fc.walk(set(cfg.exclude_dirs)) if p.suffix.lower() in ALL_CODE_EXTS)
    return sorted((i for r in rels if (t := fc.get_text(r)) is not None for i in inspect_scaling_text(r, t, cfg, fc)), key=lambda f: (f.path, f.line, f.kind, f.symbol))

def compute_command_digest(kind: str, item_id: str, command: Iterable[str]) -> str:
    return hashlib.sha256(json.dumps({"kind": kind, "id": item_id, "command": list(command)}, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _read_trust_file(p: Path) -> dict[str, Any]:
    try:
        st = p.lstat()
    except FileNotFoundError:
        st = None
    except OSError as err:
        raise HygieneConfigError(f"unsafe trusted-commands file {p}: {err}") from err
    if is_reparse_or_symlink(p) or (st is not None and (not stat.S_ISREG(st.st_mode) or (os.name != "nt" and (st.st_uid != os.getuid() or bool(st.st_mode & 0o077))))):
        raise HygieneConfigError(f"unsafe trusted-commands file: {p}")
    if st is None:
        return {"schema": _TRUST_SCHEMA, "entries": {}}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise HygieneConfigError(f"invalid trusted-commands file {p}: {err}") from err
    if not (isinstance(raw, dict) and raw.get("schema") == _TRUST_SCHEMA and isinstance(raw.get("entries"), dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in raw["entries"].items())):
        raise HygieneConfigError(f"invalid trusted-commands schema in {p}")
    return raw

def _write_trust_file(p: Path, data: dict[str, Any]) -> None:
    tmp = p.parent / f".{p.name}.{os.getpid()}.{time.time_ns()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600) if os.name != "nt" and hasattr(os, "fchmod") else None
            fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

def _trust_io(home: Path | None, update: tuple[str, str] | None = None) -> dict[str, Any]:
    p = (Path(home).expanduser().resolve() if home is not None else sulde_home()) / "trusted-commands.json"
    if update is None:
        return _read_trust_file(p)
    try:
        guard = open_regular_lock(p.with_suffix(".lock"))
    except OSError as err:
        raise HygieneConfigError(f"unsafe trusted-commands lock: {err}") from err
    with guard:
        if not acquire_file_lock(guard, lock_exclusive_nonblocking):
            raise HygieneConfigError(f"trusted-commands lock contended: {p.with_suffix('.lock')}")
        try:
            (data := _read_trust_file(p))["entries"][update[0]] = update[1]
            _write_trust_file(p, data)
            return data
        finally:
            unlock(guard)

def _sanitize_path(path_env: str, root_res: Path) -> str:
    safe = []
    for raw in path_env.split(os.pathsep):
        if not (cleaned := raw.strip().strip('"')) or not (cand := Path(cleaned).expanduser()).is_absolute():
            continue
        try:
            safe.append(cleaned) if cand.resolve(strict=False) != root_res else None
        except OSError:
            continue
    return os.pathsep.join(safe)

def _resolve_cmd(cmd0: str, root_res: Path, path_env: str) -> tuple[str | None, str]:
    safe_path = _sanitize_path(path_env, root_res)
    hit = shutil.which(cmd0, path=safe_path)
    if hit and not hit.startswith((".", "./", ".\\")) and Path(hit).resolve(strict=False).parent != root_res:
        return hit, safe_path
    return next((h for d in safe_path.split(os.pathsep) if d and (h := shutil.which(os.path.join(d, cmd0)))), None), safe_path

def run_trusted_command(root: Path, kind: str, item_id: str, command: tuple[str, ...], *, trust_config: bool = False, save_trust: bool = False, timeout_s: int = 30, home: Path | None = None) -> dict[str, Any]:
    root_res, digest = Path(root).resolve(), compute_command_digest(kind, item_id, command)
    key = f"{root_res.as_posix()}::{kind}::{item_id}"
    if not trust_config and _trust_io(home)["entries"].get(key) != digest:
        return {"id": item_id, "kind": kind, "ok": False, "error": "untrusted_or_modified_command", "cmd_digest": digest}
    _trust_io(home, (key, digest)) if trust_config and save_trust else None
    env = {k: v for k, v in os.environ.items() if k.upper() != "PATH"}
    if os.name == "nt":
        env["NoDefaultCurrentDirectoryInExePath"] = "1"
    raw_path, cmd0, argv, resolved = os.environ.get("PATH", os.defpath), (command[0] if command else ""), list(command), None
    env["PATH"] = raw_path
    if not cmd0:
        return {"id": item_id, "kind": kind, "ok": False, "error": "exec_error: empty command", "cmd_digest": digest}
    if "/" not in cmd0 and "\\" not in cmd0 and not os.path.splitdrive(cmd0)[0]:
        resolved, safe_path = _resolve_cmd(cmd0, root_res, raw_path)
        if resolved is None:
            return {"id": item_id, "kind": kind, "ok": False, "error": f"exec_error: command not found: {cmd0}", "cmd_digest": digest}
        env["PATH"], argv = safe_path, [resolved, *command[1:]]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(argv, executable=resolved, cwd=root_res, env=env, shell=False, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s, check=False)
    except (OSError, ValueError, subprocess.TimeoutExpired) as err:
        return {"id": item_id, "kind": kind, "ok": False, "error": f"timeout_expired ({timeout_s}s)" if isinstance(err, subprocess.TimeoutExpired) else f"exec_error: {err}", "cmd_digest": digest}
    return {"id": item_id, "kind": kind, "ok": proc.returncode == 0, "returncode": proc.returncode, "elapsed_ms": int((time.monotonic() - t0) * 1000), "cmd_digest": digest, "stderr": proc.stderr[:500]}

def run_perf_budgets(root: Path, cfg: HygieneConfig, *, trust_config: bool = False, save_trust: bool = False, home: Path | None = None) -> list[dict[str, Any]]:
    out = []
    for b in (v if isinstance(v := cfg.sections.get("perf_budgets"), tuple) else parse_perf_budgets(v)):
        r = run_trusted_command(root, "perf_budget", b.id, b.command, trust_config=trust_config, save_trust=save_trust, timeout_s=b.timeout_s, home=home)
        if r.get("ok") and r.get("elapsed_ms", 0) > b.max_ms:
            r["ok"], r["error"] = False, f"budget_exceeded ({r['elapsed_ms']}ms > {b.max_ms}ms)"
        out.append({**r, "max_ms": b.max_ms})
    return out
