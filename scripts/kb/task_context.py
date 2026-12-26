"""Bounded source location with optional, disposable indexes. Never imports a project."""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager

from engineering_contract import EvaluationBudget, canonical_bytes, digest, relative_path
from file_lock import lock_exclusive_nonblocking, unlock
from pipe_readiness import pipe_read_selector
from requirement_evidence import _directory, _load_sibling, _root_fd, identity, read_bytes, workspace_key, active_read_set, source_sha256
from sulde_paths import layout

SCHEMA = "sulde-task-context-v1"
REBUILD_SCHEMA = "sulde-context-rebuild-v1"
OBJECT_FIELDS = ("schema", "generatorVersion", "sourceVersion", "entries", "membership_sha256", "configuration_sha256")
IGNORED = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
           ".ai-workspace", ".codex-agent", ".sulde", ".ua", "dist", "build", ".worktrees"}
SECRET = re.compile(r"(?i)(^\.env($|\.)|secret|credential|password|id_rsa|id_ed25519|\.(pem|key|p12)$)")
TEXT = {".py", ".json", ".md", ".txt", ".toml", ".yaml", ".yml", ".ts", ".tsx",
        ".js", ".jsx", ".mjs", ".cjs", ".kt", ".java", ".swift", ".dart", ".rs", ".go", ".sh", ".c", ".h"}
TTL = 30 * 86400
CONFIG_FILES = {"pyproject.toml", "setup.cfg", ".gitignore", "tsconfig.json", "package.json"}


def allowed(path: str) -> bool:
    relative_path(path)
    return not any(p in IGNORED or SECRET.search(p) for p in path.split("/"))


def git_read(root: Path, args: list[str], budget: EvaluationBudget) -> bytes:
    observed = active_read_set(budget)
    if observed is not None:
        return observed.probe(root, args, lambda: _git_read(root, args, budget))
    return _git_read(root, args, budget)


def _git_read(root: Path, args: list[str], budget: EvaluationBudget) -> bytes:
    """Read a bounded Git response, without config aliases, optional locks or hooks."""
    if not budget.publishable():
        raise ValueError("context deadline exhausted")
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
           "GIT_NO_LAZY_FETCH": "1"}
    # Override inherited configuration only in this observer. An empty boolean
    # disables fsmonitor without naming a `false` executable on older Git.
    # Missing promisor objects must degrade locally, not start a transport;
    # GIT_NO_LAZY_FETCH=1 works across Git >= 2.27 (e.g. Ubuntu 24.04 Git 2.43
    # lacks the Git 2.46+ --no-lazy-fetch CLI flag).
    with subprocess.Popen(["git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=",
                           "-C", str(root), *args],
                          env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        output = bytearray()
        diagnostic_bytes = 0
        try:
            with closing(pipe_read_selector()) as selector:
                selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
                selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
                while selector.get_map():
                    left = budget.deadline - budget.clock()
                    ready = selector.select(max(0, min(left, .1)))
                    if left <= 0 or not ready:
                        if left <= .1:
                            raise ValueError("git observation timeout")
                        continue
                    for key, _ in ready:
                        data = os.read(key.fileobj.fileno(), 65536)
                        if not data:
                            selector.unregister(key.fileobj)
                        elif key.data == "stdout":
                            output.extend(data)
                        else:
                            diagnostic_bytes += len(data)
                        if len(output) > 262144 or diagnostic_bytes > 65536:
                            raise ValueError("git observation exceeds limit")
            if proc.wait(timeout=max(.001, budget.deadline - budget.clock())):
                raise ValueError("git observation unavailable")
            if not budget.reserve(read_bytes=len(output) + diagnostic_bytes):
                raise ValueError("git observation budget exhausted")
            return bytes(output)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def inventory(root: Path, budget: EvaluationBudget, *, suffixes: set[str] | None = None,
              preferred: tuple[str, ...] = (), max_targets: int | None = None) -> tuple[list[str], bool]:
    """Membership is itself a source; no symlink traversal, even within the root."""
    if max_targets is not None and (type(max_targets) is not int or max_targets < 0):
        raise ValueError("invalid discovery allowance")
    found, pending, complete = [], [""], True
    visited = 0
    while pending and budget.publishable() and (max_targets is None or visited < max_targets):
        prefix = pending.pop()
        if os.name == "nt":
            fd = _load_sibling("windows_source_io").Directory(root / prefix, private=False)
        else:
            fd = _directory(root, prefix) if prefix else _root_fd(root)
        try:
            observed = active_read_set(budget)
            if observed is not None:
                observed.watch_directory(root, prefix, fd)
            rows = []
            with os.scandir(fd.path if os.name == "nt" else fd) as entries:
                while max_targets is None or visited < max_targets:
                    entry = next(entries, None)
                    if entry is None:
                        break
                    if not budget.reserve(targets=1):
                        complete = False
                        break
                    visited += 1
                    path = prefix + "/" + entry.name if prefix else entry.name
                    if (not allowed(path) or entry.is_symlink() or
                            (os.name == "nt" and entry.stat(follow_symlinks=False).st_file_attributes
                             & stat.FILE_ATTRIBUTE_REPARSE_POINT)):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        rows.append((path, True))
                    elif entry.is_file(follow_symlinks=False) and (
                        Path(path).suffix in (TEXT if suffixes is None else suffixes)
                        or (suffixes is None and path in CONFIG_FILES)
                    ):
                        rows.append((path, False))
                else:
                    # A local discovery limit is partial coverage, not failure
                    # of the caller's shared observation budget.
                    complete = False
            # LIFO traversal: preferred source branches are appended last. The
            # default query ordering remains unchanged; optional edit observers
            # need not spend their bounded inventory on unrelated prose first.
            def order(row):
                path, _ = row
                return (not any(p == path or p.startswith(path + "/") or path.startswith(p + "/")
                                for p in preferred), path)
            for path, directory in sorted(rows, key=order, reverse=True):
                if directory:
                    pending.append(path)
                else:
                    found.append(path)
                    if len(found) == 200:
                        return sorted(found), False
        finally:
            fd.close() if os.name == "nt" else os.close(fd)
    return sorted(found), complete and not pending and budget.publishable()


def snapshot(root: Path, paths: list[str], budget: EvaluationBudget) -> dict:
    """Full content hashes, including absent files; a hash is not an authorization."""
    rows = {}
    for path in sorted(set(paths)):
        if not allowed(path):
            rows[path] = {"availability": "excluded"}
            continue
        try:
            raw = read_bytes(root, path, budget)
            rows[path] = {"availability": "available", "sha256": source_sha256(root, path, raw), "raw": raw}
        except FileNotFoundError:
            rows[path] = {"availability": "missing"}
        except (OSError, ValueError):
            rows[path] = {"availability": "unreadable"}
        if not budget.publishable():
            break
    return rows


def fingerprints(rows: dict) -> dict:
    return {path: {k: v for k, v in row.items() if k != "raw"} for path, row in rows.items()}


def _parse(path: str, raw: bytes, *, deadline: float | None = None) -> dict:
    result = {"definitions": [], "imports": [], "calls": [], "keys": [], "adapter": "text",
              "relations": [],
              "parse_status": "available",
              "unknown": ["text occurrences are not semantic dependencies"]}
    try:
        text = raw.decode("utf-8")
        if path.endswith(".py"):
            tree = ast.parse(text, filename=path)
            result.update(adapter="python-ast", unknown=["dynamic dispatch, aliases and cross-project targets unresolved"])
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    result["definitions"].append({"name": node.name, "line": node.lineno})
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    result["imports"].append({"module": getattr(node, "module", None),
                                              "names": [a.name for a in node.names][:10], "line": node.lineno})
                    result["relations"].extend({"kind": "import", "target": alias.name,
                        "line": node.lineno} for alias in node.names)
                elif isinstance(node, ast.Call):
                    name = node.func.id if isinstance(node.func, ast.Name) else None
                    result["calls"].append({"name": name, "line": node.lineno, "resolution": "candidate" if name else "unknown"})
                    result["relations"].append({"kind": "call", "target": name, "line": node.lineno})
                if isinstance(node, ast.ClassDef):
                    result["relations"].extend({"kind": "heritage", "target": base.id, "line": base.lineno}
                        for base in node.bases if isinstance(base, ast.Name))
        elif path.endswith(".json"):
            data = json.loads(text)
            result.update(adapter="json-keys", keys=sorted(data)[:20] if type(data) is dict else [],
                          unknown=["static keys only; runtime consumers unresolved"])
        else:
            lang = _load_sibling("reuse_languages")
            if Path(path).suffix in lang.LANGUAGES:
                syntax = lang.analyze(path, raw, deadline=deadline)
                result.update(adapter=syntax["analysis"],
                    definitions=[{"name": name, "line": line} for name, line in syntax.get("definitions", [])],
                    relations=syntax.get("relations", []),
                    unknown=["syntax candidates only; types, dynamic dispatch and cross-project targets unresolved"])
                if not syntax["analysis"].startswith("syntax:"):
                    result["unknown"] = [syntax["analysis"] + "; lexical precision only, no semantic dependencies"]
    except (UnicodeError, ValueError, SyntaxError, RecursionError, TimeoutError):
        result["parse_status"] = "unavailable"
        result["unknown"] = ["parse unavailable; bounded text locations only"]
    # An index never stores the file, prose summaries, or entire AST.
    return {key: value[:20] if isinstance(value, list) else value for key, value in result.items()}


def generator() -> str:
    from importlib import metadata
    LANGUAGES = _load_sibling("reuse_languages").LANGUAGES
    versions = {}
    for package in {"tree-sitter", *("tree-sitter-" + language for language, _, _ in LANGUAGES.values())}:
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = "unavailable"
    return digest({"python": list(sys.version_info[:2]),
        "adapter": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "languages": hashlib.sha256(Path(__file__).with_name("reuse_languages.py").read_bytes()).hexdigest(),
        "optional_parsers": versions,
        "pipe_reader": hashlib.sha256(Path(__file__).with_name("pipe_readiness.py").read_bytes()).hexdigest()})


def relations(entries: dict, generator_version: str, limit: int = 24) -> tuple[list[dict], int]:
    """Rebuild the small neighborhood from current entries, never cached endpoints.

    Syntax imports/calls are facts about a source position. Same-name endpoints
    remain candidates, including self-calls; aliases/receivers are not resolved.
    """
    definitions = {}
    for path, row in entries.items():
        for item in row["definitions"]:
            definitions.setdefault(item["name"], []).append({"path": path, "line": item["line"], "sha256": row["sha256"]})
    found, omitted = [], 0
    for path, row in entries.items():
        for item in row.get("relations", []):
            targets = definitions.get(item["target"], [])[:4] if item["kind"] != "import" else []
            for target in targets or [{"symbol": item["target"]}]:
                if len(found) >= limit:
                    omitted += 1
                    continue
                found.append({"source": {"path": path, "line": item["line"], "sha256": row["sha256"]},
                    "target": target, "kind": item["kind"], "extractor": row["adapter"],
                    "generatorVersion": generator_version,
                    "evidence": "name_candidate" if targets else "syntax", "resolved": False})
    return found, omitted


def _revision(params: dict) -> str | None:
    value = params.get("revision")
    if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{40,64}", value)):
        raise ValueError("immutable context requires a full Git commit")
    return value


def source_inventory(root: Path, params: dict, budget: EvaluationBudget, *, suffixes: set[str] | None = None,
                     preferred: tuple[str, ...] = (), max_targets: int | None = None) -> tuple[list[str], bool]:
    if max_targets is not None and (type(max_targets) is not int or max_targets < 0):
        raise ValueError("invalid discovery allowance")
    selected_suffixes = TEXT if suffixes is None else suffixes
    revision = _revision(params)
    if revision is None:
        try:
            git_read(root, ["rev-parse", "--is-inside-work-tree"], budget)
        except (OSError, ValueError, subprocess.SubprocessError):
            return inventory(root, budget, suffixes=suffixes, preferred=preferred, max_targets=max_targets)
        # Git owns its ignore semantics; no hand-written .gitignore interpreter.
        raw = git_read(root, ["ls-files", "-c", "-o", "--exclude-standard", "-z"], budget)
        entries = [p for p in raw.split(b"\0") if p]
        complete = True
        if max_targets is not None:
            complete = len(entries) <= max_targets
            entries = entries[:max_targets]
            if not budget.reserve(targets=len(entries)):
                return [], False
        paths = sorted({p.decode("utf-8") for p in entries if allowed(p.decode("utf-8"))
                        and (Path(p.decode("utf-8")).suffix in selected_suffixes or p.decode("utf-8") in CONFIG_FILES)})
        return paths[:200], complete and len(paths) <= 200
    if git_read(root, ["rev-parse", "--verify", revision + "^{commit}"], budget).decode().strip() != revision:
        raise ValueError("context revision is not the exact commit")
    names = []
    visited = 0
    for row in git_read(root, ["ls-tree", "-r", "-z", "--full-tree", revision], budget).split(b"\0"):
        if not row:
            continue
        if max_targets is not None and visited >= max_targets:
            return sorted(names), False
        if not budget.reserve(targets=1):
            return sorted(names), False
        visited += 1
        header, name = row.split(b"\t", 1)
        path = name.decode("utf-8")
        if header.split()[0] in {b"100644", b"100755"} and allowed(path):
            if Path(path).suffix in selected_suffixes or path in CONFIG_FILES:
                names.append(path)
                if len(names) >= 200:
                    return sorted(names), False
    return sorted(names), True


def source_snapshot(root: Path, params: dict, names: list[str], paths: list[str], budget: EvaluationBudget) -> dict:
    revision = _revision(params)
    if revision is None:
        return snapshot(root, paths, budget)
    rows = {}
    for path in paths:
        if not allowed(path):
            rows[path] = {"availability": "excluded"}
        elif path not in names:
            rows[path] = {"availability": "missing" if len(names) < 200 else "unknown"}
        elif budget.reserve(paths=1):
            raw = git_read(root, ["cat-file", "blob", revision + ":" + path], budget)
            rows[path] = {"availability": "available", "sha256": hashlib.sha256(raw).hexdigest(), "raw": raw}
        else:
            break
    return rows


def cache_location(root: Path, binding: dict, revision: str | None = None) -> tuple[Path, str]:
    bound = identity(binding)
    if bound["workspace_key"] != workspace_key(root):
        raise ValueError("context workspace mismatch")
    layer = "baseline-" + revision if revision else "overlay-" + bound["workspace_key"]
    return layout().cache, "engineering/context-v1/" + digest(bound["project_key"]) + "/" + layer


def _cached(root: Path, binding: dict | None, budget: EvaluationBudget, revision: str | None = None) -> tuple[dict | None, str | None]:
    if not binding:
        return None, None
    base, location = cache_location(root, binding, revision)
    try:
        pointer_raw = read_bytes(base, location + "/current.json", budget)
        pointer = json.loads(pointer_raw)
        sha = pointer["sha256"]
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("invalid pointer")
        raw = read_bytes(base, location + "/" + sha + ".detail.json", budget)
        obj = json.loads(raw)
        if source_sha256(base, location + "/" + sha + ".detail.json", raw) != sha or obj.get("schema") != SCHEMA:
            raise ValueError("invalid cached object")
        if obj.get("generatorVersion") != generator() or not 0 <= time.time() - obj["created_at"] < TTL:
            return None, source_sha256(base, location + "/current.json", pointer_raw)
        return obj, source_sha256(base, location + "/current.json", pointer_raw)
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, KeyError, TypeError):
        return None, "invalid"


def _graph(root: Path, params: dict, rows: dict, budget: EvaluationBudget) -> dict:
    if not params.get("graph"):
        return {"status": "absent", "edges": []}
    # Understand 1.0.0 uses a separate content-hash map. Project title is NOT identity.
    try:
        graph = json.loads(read_bytes(root, relative_path(params["graph"]), budget))
        marks = json.loads(read_bytes(root, relative_path(params["fingerprints"]), budget))
        if (graph["version"] != "1.0.0" or marks["version"] != "1.0.0"
                or graph["project"]["gitCommitHash"] != params["baseline"]
                or marks["gitCommitHash"] != params["baseline"]):
            raise ValueError("unrecognized or differently bound graph")
        ids = {n["id"]: n["filePath"] for n in graph["nodes"] if n.get("filePath") in rows
               and marks["files"].get(n["filePath"], {}).get("contentHash") == rows[n["filePath"]].get("sha256")}
        edges = [{"source": ids[e["source"]], "target": ids[e["target"]], "assessment": "inference",
                  "source_sha256": rows[ids[e["source"]]]["sha256"],
                  "target_sha256": rows[ids[e["target"]]]["sha256"], "extractor": "understand:1.0.0"}
                 for e in graph["edges"] if e.get("source") in ids and e.get("target") in ids][:20]
        return {"status": "partial", "edges": edges, "summary_authority": "none", "baseline": params["baseline"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "unavailable", "edges": []}


def query(root: Path, params: dict, budget: EvaluationBudget) -> dict:
    binding = params.get("binding")
    revision = _revision(params)
    if binding:
        cache_location(root, binding, revision)
    requested = params.get("paths", [])
    symbols = params.get("symbols", [])
    if (type(requested) is not list or len(requested) > 200 or type(symbols) is not list
            or len(symbols) > 20 or any(type(s) is not str or not s or len(s) > 120 for s in symbols)):
        raise ValueError("invalid context query")
    explicit = sorted({relative_path(p) for p in requested})
    # Reserve room for rereading the same sources before returning. Shared budget
    # includes identities, optional graph and cache, not 200 paths per subsystem.
    maximum = max(0, (budget.remaining["paths"] - 6) // 3)
    # Explicit current sources are observed before optional discovery. Each
    # membership pass has a local cap, leaving the original shared allowance
    # available for source revalidation and refresh's later CAS check.
    rows = snapshot(root, explicit[:maximum], budget) if explicit and revision is None else {}
    allowance = budget.remaining["targets"] // 3
    def discover():
        try:
            return source_inventory(root, params, budget, preferred=tuple(explicit), max_targets=allowance)
        except (OSError, ValueError, subprocess.SubprocessError):
            return [], False
    names, complete = discover()
    selected = list(dict.fromkeys(explicit + sorted(set(names) & CONFIG_FILES))) if explicit else names
    omitted = max(0, len(selected) - maximum)
    deferred = selected[maximum:]
    selected = selected[:maximum]
    cached, _ = _cached(root, binding, budget, revision)
    rows.update(source_snapshot(root, params, names, [p for p in selected if p not in rows], budget))
    config_sha = digest({p: fingerprints(rows).get(p, {"availability": "missing"}) for p in sorted(CONFIG_FILES)})
    indexes, reused, snippets = {}, [], []
    for path, row in rows.items():
        if row["availability"] != "available":
            continue
        previous = (cached or {}).get("entries", {}).get(path)
        if previous and previous.get("sha256") == row["sha256"] and cached.get("configuration_sha256") == config_sha:
            indexes[path] = previous
            reused.append(path)
        else:
            indexes[path] = {"sha256": row["sha256"], **_parse(path, row["raw"], deadline=budget.deadline)}
        for line, value in enumerate(row["raw"].decode("utf-8", errors="replace").splitlines(), 1):
            if symbols and any(s in value for s in symbols) and len(snippets) < 20:
                if budget.reserve(snippets=1):
                    snippets.append({"path": path, "line": line, "text": value[:240], "assessment": "text_candidate"})
    graph = _graph(root, params, rows, budget)
    diff = {"status": "not_requested", "changed_paths": [], "attribution": "unknown"}
    if params.get("baseline"):
        try:
            baseline = params["baseline"]
            if not isinstance(baseline, str) or not re.fullmatch(r"[a-f0-9]{40,64}", baseline):
                raise ValueError("full baseline commit required")
            raw = git_read(root, ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", baseline, "--"], budget)
            raw += b"\0" + git_read(root, ["ls-files", "--others", "--exclude-standard", "-z"], budget)
            changed = sorted({p.decode("utf-8") for p in raw.split(b"\0") if p and allowed(p.decode("utf-8"))})
            diff = {"status": "observed" if len(changed) <= 200 else "partial", "changed_paths": changed[:200],
                    "comparison": "baseline_to_workspace", "attribution": "unknown"}
        except (OSError, ValueError, subprocess.SubprocessError):
            diff = {"status": "unavailable", "changed_paths": [], "attribution": "unknown"}
    current = fingerprints(source_snapshot(root, params, names, selected, budget))
    stale = [p for p in rows if current.get(p) != fingerprints(rows)[p]]
    if stale:
        for p in stale:
            indexes.pop(p, None)
        snippets = [s for s in snippets if s["path"] not in stale]
        graph = {"status": "stale", "edges": []}
    current_names, current_complete = discover()
    membership = digest(current_names)
    if current_names != names:
        graph = {"status": "stale", "edges": []}
        complete = False
    # Leave room for the shared envelope rather than discarding all locations on
    # a large but valid source set. Truncation is explicit, never semantic closure.
    output_omitted = 0
    while len(canonical_bytes(indexes, max_bytes=8 * 1024 * 1024)) > 24000:
        indexes.pop(next(reversed(indexes)))
        output_omitted += 1
    generator_version = generator()
    valid = budget.publishable()
    if not valid:
        graph = {"status": "unavailable", "edges": []}
    edges, omitted_edges = relations(indexes, generator_version) if valid else ([], 0)
    unknowns = ["Aliases, dynamic dispatch, asynchronous callbacks, reflection and cross-service targets require source/behavior review."]
    if not complete or not current_complete or omitted or output_omitted:
        unknowns.append("Discovery/display is incomplete; retained source candidates do not prove complete callers or stable unseen membership.")
    if not valid:
        unknowns.append(budget.reason or "observation_unavailable")
    return {"schema": SCHEMA, "status": "located" if valid else "degraded", "persisted": False,
            "coverage": "partial", "coverage_scope": "bounded source candidates, not full semantic closure",
            "generatorVersion": generator_version, "sources": current, "membership_sha256": membership,
            "configuration_sha256": config_sha, "diff": diff,
            "entries": indexes if valid else {}, "snippets": snippets if valid else [],
            "relations": edges, "omitted_relations": omitted_edges, "unknowns": unknowns,
            "continuation": {"paths": (deferred + [p for p in selected if p not in indexes])[:20],
                "unseen_membership": not (complete and current_complete),
                "action": "Narrow paths/symbols or read additional source directly; no graph rebuild required."},
            "graph": graph, "reused_paths": [p for p in reused if p not in stale] if valid else [], "stale_paths": stale,
            "inventory_complete": complete and current_complete, "omitted_paths": omitted + output_omitted,
            "max_hops": 2, "observed_hops": 1 if graph["edges"] else 0, "revision": revision,
            "sourceVersion": digest({"sources": current, "membership": membership}),
            "attribution": "observed workspace; not attributed to this caller", "business_authority": False}


@contextmanager
def _capacity_guard(base: Path, location: str):
    project = _directory(base, location.rsplit("/", 1)[0])
    try:
        fd = os.open(".capacity.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=project)
        with os.fdopen(fd, "r+b") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode) or os.fstat(stream.fileno()).st_nlink != 1:
                raise ValueError("unsafe capacity lock")
            lock_exclusive_nonblocking(stream)
            try:
                yield project
            finally:
                unlock(stream)
    finally:
        os.close(project)


def _store_size(fd: int, budget: EvaluationBudget, depth: int = 0) -> int:
    if depth > 4:
        raise ValueError("cache layout outside bounded inventory")
    size = 0
    with os.scandir(fd) as entries:
        for item in entries:
            if not budget.reserve(targets=1) or item.is_symlink():
                raise ValueError("cache capacity unknown")
            info = item.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(item.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    size += _store_size(child, budget, depth + 1)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                size += info.st_size
            else:
                raise ValueError("unknown cache entry")
    return size


def _publication(root, params, revision, result):
    from datetime import datetime, timezone
    obj = {k: result[k] for k in OBJECT_FIELDS}
    obj["created_at"] = time.time()
    raw = canonical_bytes(obj, max_bytes=8 * 1024 * 1024)
    sha = hashlib.sha256(raw).hexdigest()
    meta = {"file": sha + ".detail.json", "sha256": sha,
        "kind": "derived_detail", "artifact_kind": "context_index", "authoritative": False,
        "issue_status": "closed", "effect_status": "settled", "candidate_pending": False,
        "verified_aggregate": False, "sourceVersion": obj["sourceVersion"],
        "generatorVersion": obj["generatorVersion"],
        "rebuild": {"schema": REBUILD_SCHEMA, "root": str(root.absolute()),
            "binding": params["binding"], "revision": revision,
            "paths": sorted(result["sources"]), "created_at": obj["created_at"]},
        "created_at": datetime.fromtimestamp(obj["created_at"], timezone.utc).isoformat()}
    return raw, sha, meta


@contextmanager
def _windows_guard(directory, name):
    fd = directory.open(name, os.O_CREAT | os.O_RDWR)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsafe context lock")
        with os.fdopen(fd, "r+b", closefd=False) as stream:
            lock_exclusive_nonblocking(stream)
            try:
                directory.validate_leaf(fd, name)
                yield
            finally:
                unlock(stream)
    finally:
        os.close(fd)


def _windows_store_size(directory, budget, depth=0):
    Directory = _load_sibling("windows_secure_store").Directory
    if depth > 4:
        raise ValueError("cache layout outside bounded inventory")
    size = 0
    directory.validate()
    with os.scandir(directory.path) as entries:
        for item in entries:
            if not budget.reserve(targets=1) or item.is_symlink():
                raise ValueError("cache capacity unknown")
            info = item.stat(follow_symlinks=False)
            if getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("cache reparse entry")
            if stat.S_ISDIR(info.st_mode):
                with closing(Directory(directory.path / item.name)) as child:
                    size += _windows_store_size(child, budget, depth + 1)
            elif stat.S_ISREG(info.st_mode):
                # Windows DirEntry.stat() omits the hard-link count (zero).
                # The retained native leaf, not enumeration metadata, owns
                # the regular-file/single-link check and capacity bytes.
                fd = directory.open(item.name, os.O_RDONLY)
                try:
                    opened = os.fstat(fd)
                    if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                        raise ValueError("unknown cache entry")
                    directory.validate_leaf(fd, item.name)
                    size += opened.st_size
                finally:
                    os.close(fd)
            else:
                raise ValueError("unknown cache entry")
    directory.validate()
    return size


def _refresh_windows(root, params, budget, result, revision, base, location, expected):
    ensure_private_directory = _load_sibling("windows_secure_store").ensure_private_directory
    read_from = _load_sibling("windows_source_io").read_from
    target = base / location
    # Retain the project lease and capacity lock across every slot publication.
    with closing(ensure_private_directory(target.parent)) as project, _windows_guard(project, ".capacity.lock"):
        with closing(ensure_private_directory(target)) as parent, _windows_guard(parent, ".guard.lock"):
            _, current = _cached(root, params["binding"], budget, revision)
            if current != expected:
                return {**result, "cache_status": "conflict"}
            names, complete = source_inventory(root, params, budget)
            fresh = fingerprints(source_snapshot(root, params, names, list(result["sources"]), budget))
            if fresh != result["sources"] or not complete or digest(names) != result["membership_sha256"]:
                return {**result, "cache_status": "stale"}
            raw, sha, meta = _publication(root, params, revision, result)
            if _windows_store_size(project, budget) + len(raw) + 16384 > 64 * 1024 * 1024 or not budget.publishable():
                raise ValueError("cache capacity or deadline")
            try:
                existing, _ = read_from(parent, sha + ".detail.json", budget, max_bytes=len(raw), private=True)
            except FileNotFoundError:
                parent.publish(sha + ".detail.json", raw)
            else:
                if existing != raw:
                    raise ValueError("cache object conflict")
            parent.publish(sha + ".meta.json", canonical_bytes(meta), replace=True)
            try:
                old_refs = json.loads(read_from(parent, "references.json", budget, max_bytes=65536, private=True)[0])["sha256s"]
                if type(old_refs) is not list or any(type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value) for value in old_refs):
                    raise ValueError("invalid context references")
            except FileNotFoundError:
                old_refs = []
            # Protect both sides before changing the pointer; never publish a
            # pointer to partial detail/metadata, including after a crash.
            parent.publish("references.json", canonical_bytes({"schema": "sulde-derived-references-v1", "coverage": "complete",
                "sha256s": sorted(set(old_refs) | {sha})}), replace=True)
            if not budget.publishable():
                raise ValueError("late cache publication")
            parent.publish("current.json", canonical_bytes({"sha256": sha}), replace=True)
            parent.publish("references.json", canonical_bytes({"schema": "sulde-derived-references-v1", "coverage": "complete",
                "sha256s": [sha]}), replace=True)
            return {**result, "persisted": True, "cache_status": "published", "object_sha256": sha}


def retention_payload(store: Path, recipe: dict, budget: EvaluationBudget, memo: dict) -> tuple[bytes, dict]:
    """Rebuild from actual sources, never from the cache being considered for GC.

    Recipes are untrusted data. Only this built-in producer and its physical
    cache layout are supported; legacy objects without recipes remain protected.
    The memo belongs to one bounded observation, not a persistent success cache.
    """
    if (type(recipe) is not dict or set(recipe) != {"schema", "root", "binding", "revision", "paths", "created_at"}
            or recipe["schema"] != REBUILD_SCHEMA or type(recipe["root"]) is not str
            or type(recipe["created_at"]) not in (int, float) or not math.isfinite(recipe["created_at"])
            or type(recipe["paths"]) is not list or not 0 < len(recipe["paths"]) <= 200):
        raise ValueError("unsupported_rebuild_recipe")
    root = Path(recipe["root"])
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("invalid_rebuild_root")
    revision = _revision(recipe)
    base, location = cache_location(root, recipe["binding"], revision)
    if store != base / location:
        raise ValueError("producer_store_mismatch")
    paths = [relative_path(p) for p in recipe["paths"]]
    key = digest({k: v for k, v in recipe.items() if k != "created_at"})
    if key not in memo:
        # No binding: query cannot reuse the target cache as reconstruction proof.
        result = query(root, {"paths": paths, "revision": revision}, budget)
        if (result["status"] != "located" or not result["inventory_complete"] or result["omitted_paths"]
                or result["stale_paths"] or any(r["availability"] != "available" for r in result["sources"].values())
                or any(r.get("parse_status") == "unavailable" for r in result["entries"].values())):
            raise ValueError("rebuild_sources_unavailable")
        memo[key] = {k: result[k] for k in OBJECT_FIELDS}
    obj = {**memo[key], "created_at": recipe["created_at"]}
    if not budget.publishable():
        raise ValueError("rebuild_budget_exhausted")
    return canonical_bytes(obj, max_bytes=8 * 1024 * 1024), obj


def refresh(root: Path, params: dict, budget: EvaluationBudget) -> dict:
    if not params.get("binding"):
        return {"status": "ephemeral", "persisted": False, "reason": "task_mapping_missing"}
    revision = _revision(params)
    base, location = cache_location(root, params["binding"], revision)
    _, expected = _cached(root, params["binding"], budget, revision)
    result = query(root, params, budget)
    if not budget.publishable() or result["stale_paths"] or not result["inventory_complete"] or result["omitted_paths"]:
        return {**result, "cache_status": "not_published"}
    # Parse/read errors may be returned but must not become successful cached entries.
    if any(r["availability"] not in {"available", "missing", "excluded"} for r in result["sources"].values()):
        return {**result, "cache_status": "unavailable"}
    if any(row.get("parse_status") == "unavailable" for row in result["entries"].values()):
        return {**result, "cache_status": "parse_unavailable"}
    try:
        if os.name == "nt":
            return _refresh_windows(root, params, budget, result, revision, base, location, expected)
        # Every writer is optional. Query never takes this lock or creates this root.
        parent = _directory(Path(base.anchor), base.relative_to(base.anchor).as_posix() + "/" + location, create=True)
        lock = os.open(".guard.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(lock).st_mode) or os.fstat(lock).st_nlink != 1:
                raise ValueError("unsafe cache lock")
            with os.fdopen(lock, "r+b", closefd=False) as handle, _capacity_guard(base, location) as project:
                lock_exclusive_nonblocking(handle)
                try:
                    _, current = _cached(root, params["binding"], budget, revision)
                    if current != expected:
                        return {**result, "cache_status": "conflict"}
                    names, complete = source_inventory(root, params, budget)
                    fresh = fingerprints(source_snapshot(root, params, names, list(result["sources"]), budget))
                    if fresh != result["sources"] or not complete or digest(names) != result["membership_sha256"]:
                        return {**result, "cache_status": "stale"}
                    raw, sha, meta = _publication(root, params, revision, result)
                    # Capacity protects all existing objects; no opportunistic eviction.
                    # One shared project budget, across immutable baselines,
                    # overlays and quarantines. Reserve sidecar space as well.
                    if _store_size(project, budget) + len(raw) + 16384 > 64 * 1024 * 1024 or not budget.publishable():
                        raise ValueError("cache capacity or deadline")
                    try:
                        fd = os.open(sha + ".detail.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
                    except FileExistsError:
                        if read_bytes(base, location + "/" + sha + ".detail.json", budget) != raw:
                            raise ValueError("cache object conflict")
                    else:
                        with os.fdopen(fd, "wb") as stream:
                            stream.write(raw)
                            stream.flush()
                            os.fsync(stream.fileno())
                    def write_sidecar(name, value):
                        temporary = ".sidecar-" + uuid.uuid4().hex
                        target = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
                        try:
                            with os.fdopen(target, "wb") as stream:
                                stream.write(canonical_bytes(value))
                                stream.flush()
                                os.fsync(stream.fileno())
                            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                        finally:
                            try:
                                os.unlink(temporary, dir_fd=parent)
                            except FileNotFoundError:
                                pass
                    write_sidecar(sha + ".meta.json", meta)
                    try:
                        old_refs = json.loads(read_bytes(base, location + "/references.json", budget))["sha256s"]
                    except (OSError, ValueError, KeyError, TypeError):
                        old_refs = []
                    # Protect both sides before swapping the query pointer. A crash
                    # may retain an old index, but cannot expose a live one to GC.
                    write_sidecar("references.json", {"schema": "sulde-derived-references-v1", "coverage": "complete",
                        "sha256s": sorted(set(old_refs) | {sha})})
                    temp = ".pointer-" + uuid.uuid4().hex
                    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
                    try:
                        with os.fdopen(fd, "wb") as stream:
                            stream.write(canonical_bytes({"sha256": sha}))
                            stream.flush()
                            os.fsync(stream.fileno())
                        if not budget.publishable():
                            raise ValueError("late cache publication")
                        os.replace(temp, "current.json", src_dir_fd=parent, dst_dir_fd=parent)
                        write_sidecar("references.json", {"schema": "sulde-derived-references-v1", "coverage": "complete", "sha256s": [sha]})
                        os.fsync(parent)
                    finally:
                        try:
                            os.unlink(temp, dir_fd=parent)
                        except FileNotFoundError:
                            pass
                    return {**result, "persisted": True, "cache_status": "published", "object_sha256": sha}
                finally:
                    unlock(handle)
        finally:
            os.close(lock)
            os.close(parent)
    except (OSError, ValueError):
        return {**result, "cache_status": "unavailable", "persisted": False}
