"""Bounded requirement observations and task-local receipts; no business authority."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
import stat
import sys
import uuid
from contextlib import contextmanager, closing, ExitStack
from contextvars import ContextVar

from engineering_contract import EvaluationBudget, _sha, _token, canonical_bytes, digest, relative_path, task_binding
from file_lock import lock_exclusive_nonblocking, unlock
from platform_runtime import require_backend


def _load_sibling(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)

SCHEMA = "sulde-requirement-evidence-v1"
RESULT_CHECKS = frozenset({"content", "persistence", "consumption", "state_transition", "failure_recovery"})
RECEIPT_SCHEMA = "sulde-engineering-receipt-v1"
_READ_SET = ContextVar("engineering_read_set", default=None)


class _ReadLimit(ValueError):
    """A caller's size bound, not a reusable observation of source failure."""


class _BudgetExhausted(ValueError):
    """EvaluationBudget exhaustion or deadline; never a missing deliverable."""


def active_read_set(budget: EvaluationBudget):
    observed = _READ_SET.get()
    return observed if observed is not None and observed.budget is budget else None


def source_sha256(root: Path, path: str, raw: bytes) -> str:
    snapshot = _READ_SET.get()
    item = snapshot.items.get(("file", root.absolute(), path)) if snapshot is not None else None
    if item is not None and item["value"] is raw:
        return item["sha256"]
    return hashlib.sha256(raw).hexdigest()


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _file_stamp(root: Path, path: str):
    if require_backend("source_io") == "windows":
        return _load_sibling("windows_source_io").file_stamp(root, path)
    parts = relative_path(path).split("/")
    parent = _directory(root, "/".join(parts[:-1])) if len(parts) > 1 else _root_fd(root)
    try:
        return _stamp(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False))
    finally:
        os.close(parent)


class FrozenReadSet:
    """One optional composition's bytes and probes, never a persistent cache.

    Publication rechecks metadata and membership; this is optimistic observation,
    not an OS transaction. Standalone readers retain their existing rereads.
    """
    def __init__(self, budget: EvaluationBudget):
        self.budget, self.items, self.domain_name = budget, {}, "unknown"
        self.cache_hits = 0
        self.groups = set()

    def __enter__(self):
        if _READ_SET.get() is not None:
            raise ValueError("nested engineering snapshots are unsupported")
        self.token = _READ_SET.set(self)
        return self

    def __exit__(self, *exc):
        _READ_SET.reset(self.token)

    @contextmanager
    def domain(self, name):
        previous, self.domain_name = self.domain_name, name
        try:
            yield
        finally:
            self.domain_name = previous

    @contextmanager
    def group(self, name):
        """Associate nested readers with their sample without erasing clause domains."""
        previous = self.groups
        self.groups = previous | {name}
        try:
            yield
        finally:
            self.groups = previous

    @staticmethod
    def _error(error):
        return (type(error).__name__, getattr(error, "errno", None))

    def capture(self, kind, root, location, reader, check):
        if not self.budget.publishable():
            raise _BudgetExhausted("snapshot budget exhausted")
        key = (kind, root.absolute(), location)
        if key not in self.items:
            if not self.budget.reserve(targets=1):
                raise _BudgetExhausted("snapshot source limit")
            try:
                value, stamp = reader()
                error = None
            except (_ReadLimit, _BudgetExhausted):
                raise
            except (OSError, ValueError) as exc:
                value, stamp, error = None, self._error(exc), exc
            self.items[key] = {"value": value, "stamp": stamp, "error": error,
                               "sha256": (stamp if kind == "git" else hashlib.sha256(value).hexdigest())
                                         if isinstance(value, bytes) else None,
                               "check": check, "domains": set()}
        else:
            self.cache_hits += 1
        item = self.items[key]
        item["domains"].add(self.domain_name)
        item["domains"].update(self.groups)
        if item["error"] is not None:
            raise item["error"]
        return item["value"]

    def probe(self, root, args, read):
        def measured():
            raw = read()
            return raw, hashlib.sha256(raw).hexdigest()
        return self.capture("git", root, tuple(args), measured, lambda: measured()[1])

    def watch_directory(self, root, path, fd):
        if require_backend("source_io") == "windows":
            return _load_sibling("windows_source_io").watch_directory(self, root, path, fd)
        def current():
            opened = _directory(root, path) if path else _root_fd(root)
            try:
                return _stamp(os.fstat(opened))
            finally:
                os.close(opened)
        self.capture("directory", root, path, lambda: (None, _stamp(os.fstat(fd))), current)

    def finish(self):
        changed, sources = set(), []
        token = _READ_SET.set(None)
        try:
            for (kind, root, location), item in self.items.items():
                try:
                    stamp = item["check"]() if self.budget.publishable() else None
                except (OSError, ValueError) as exc:
                    stamp = self._error(exc)
                drift = stamp != item["stamp"]
                if drift:
                    changed.update(item["domains"])
                sources.append({"kind": kind, "root_key": workspace_key(root),
                    "path": location if kind != "git" else None,
                    "probe_sha256": digest(list(location)) if kind == "git" else None,
                    "sha256": item["sha256"],
                    "availability": "missing" if isinstance(item["error"], FileNotFoundError)
                                    else "unreadable" if item["error"] else "available",
                    "domains": sorted(item["domains"]), "changed": drift})
        finally:
            _READ_SET.reset(token)
        return {"schema": "sulde-engineering-read-set-v1", "status": "stale" if changed else "revalidated",
                "changed_domains": sorted(changed), "sources": sources,
                "sourceVersion": digest(sources), "cache_hits": self.cache_hits,
                "file_reads": sum(k[0] == "file" and v["error"] is None for k, v in self.items.items()),
                "consistency": "optimistic-metadata-and-membership-not-filesystem-transaction"}


def identity(binding: dict) -> dict:
    if type(binding) is not dict or binding.get("kind") != "task":
        raise ValueError("explicit task binding required")
    normalized = task_binding(**{k: v for k, v in binding.items() if k != "kind"})
    return {k: v for k, v in normalized.items() if k not in {"caller_instance", "adapter"}}


def workspace_key(root: Path) -> str:
    return hashlib.sha256(os.fsencode(root.absolute())).hexdigest()


def _root_fd(root: Path) -> int:
    if require_backend("source_io") == "windows":
        return _load_sibling("windows_source_io").directory_fd(root)
    # Walk from the filesystem root, not through a caller-controlled symlink.
    absolute = root.absolute()
    fd = os.open(absolute.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in absolute.parts[1:]:
            if component in {".", ".."}:
                raise ValueError("noncanonical root")
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _directory(root: Path, path: str, *, create: bool = False) -> int:
    if require_backend("source_io") == "windows":
        return _load_sibling("windows_source_io").directory_fd(root, path, create=create)
    fd = _root_fd(root)
    try:
        for part in relative_path(path).split("/"):
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def open_directory(root: Path, path: str = "", *, create: bool = False, private: bool = False):
    if require_backend("source_io") == "windows":
        with closing(_load_sibling("windows_source_io").open_directory(root, path, create=create, private=private)) as d:
            yield d
        return
    fd = _directory(root, path, create=create) if path else _root_fd(root)
    try:
        yield fd
    finally:
        os.close(fd)


def read_bytes(root: Path, path: str, budget: EvaluationBudget, *, max_bytes: int | None = None) -> bytes:
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError("invalid source size limit")
    relative_path(path)
    snapshot = active_read_set(budget)
    try:
        if snapshot is None:
            return _read_bytes(root, path, budget, max_bytes=max_bytes)[0]
        raw = snapshot.capture("file", root, path,
                               lambda: _read_bytes(root, path, budget, max_bytes=max_bytes),
                               lambda: _file_stamp(root, path))
    except _ReadLimit as error:
        raise ValueError(str(error)) from None
    if max_bytes is not None and len(raw) > max_bytes:
        raise ValueError("source exceeds per-file limit")
    return raw


def _read_bytes(root: Path, path: str, budget: EvaluationBudget, *, max_bytes: int | None = None):
    if require_backend("source_io") == "windows":
        return _load_sibling("windows_source_io").read_bytes(root, path, budget,
            max_bytes=max_bytes, limit_error=_ReadLimit, budget_error=_BudgetExhausted)
    parts = relative_path(path).split("/")
    parent = _directory(root, "/".join(parts[:-1])) if len(parts) > 1 else _root_fd(root)
    fd = None
    try:
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("source is not an independent regular file")
        if max_bytes is not None and before.st_size > max_bytes:
            raise _ReadLimit("source exceeds per-file limit")
        if not budget.reserve(paths=1, references=1, read_bytes=before.st_size):
            raise _BudgetExhausted("source budget exhausted")
        chunks = bytearray()
        while len(chunks) <= before.st_size:
            chunk = os.read(fd, min(65536, before.st_size + 1 - len(chunks)))
            if not chunk:
                break
            chunks.extend(chunk)
        after = os.fstat(fd)
        current = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if _stamp(before) != _stamp(after) or _stamp(after) != _stamp(current) or len(chunks) != before.st_size:
            raise ValueError("source changed during read")
        if not budget.publishable():
            raise _BudgetExhausted("source deadline exhausted")
        return bytes(chunks), _stamp(current)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def read_json(root: Path, path: str, budget: EvaluationBudget, *, max_bytes: int | None = None) -> dict:
    return _json_object(read_bytes(root, path, budget, max_bytes=max_bytes))


def _json_object(raw: bytes) -> dict:
    value = json.loads(raw)
    if type(value) is not dict:
        raise ValueError("expected JSON object")
    canonical_bytes(value)
    return value


class _SourceReadSet:
    """Optimistic, query-wide validation; it does not lock external writers."""
    def __init__(self, budget: EvaluationBudget):
        self.budget = budget
        self.digests = {}
        self.clauses = {}
        self.limits = {}
        self.missing = {}
        self.changed = set()

    def read(self, root: Path, path: str, clause_id: str, *, max_bytes: int | None = None) -> bytes:
        shared, key = active_read_set(self.budget), (root, path)
        if shared is None:
            try:
                raw = read_bytes(root, path, self.budget, max_bytes=max_bytes)
            except FileNotFoundError:
                self.missing.setdefault(key, set()).add(clause_id)
                self.clauses.setdefault(key, set()).add(clause_id)
                if key in self.digests:
                    self.changed.add(key)
                raise
        else:
            with shared.domain("requirement:" + clause_id):
                raw = read_bytes(root, path, self.budget, max_bytes=max_bytes)
        observed = source_sha256(root, path, raw)
        if max_bytes is not None:
            self.limits[key] = min(self.limits.get(key, max_bytes), max_bytes)
        self.clauses.setdefault(key, set()).add(clause_id)
        if key in self.missing or (key in self.digests and self.digests[key] != observed):
            self.changed.add(key)
        self.digests.setdefault(key, observed)
        return raw

    def revalidate(self) -> set[str]:
        if active_read_set(self.budget) is not None:
            # The composed observer validates once, after all consumers. It must
            # retract affected assessments before publishing the assembled plan.
            return {clause for key in self.changed for clause in self.clauses[key]}
        for (root, path), expected in self.digests.items():
            try:
                raw = read_bytes(root, path, self.budget, max_bytes=self.limits.get((root, path)))
                if hashlib.sha256(raw).hexdigest() != expected:
                    self.changed.add((root, path))
            except (OSError, ValueError) as exc:
                if isinstance(exc, _BudgetExhausted):
                    raise
                self.changed.add((root, path))
        for key in self.missing:
            try:
                _file_stamp(*key)
                self.changed.add(key)
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                if isinstance(exc, _BudgetExhausted):
                    raise
                self.changed.add(key)
        return {clause for key in self.changed for clause in self.clauses[key]}


def _store(root: Path, binding: dict) -> str:
    normalized = identity(binding)
    if normalized["workspace_key"] != workspace_key(root):
        raise ValueError("workspace identity does not match explicit root")
    return ".ai-workspace/engineering/v1/" + digest(normalized)


def receipts(root: Path, binding: dict, budget: EvaluationBudget) -> list[dict]:
    path = _store(root, binding)
    win = require_backend("source_io") == "windows"
    with ExitStack() as leases:
        try:
            fd = (leases.enter_context(closing(_load_sibling("windows_source_io").open_directory(root, path, private=False)))
                  if win else _directory(root, path))
        except FileNotFoundError:
            return []
        try:
            names = []
            snapshot = active_read_set(budget)
            if snapshot is not None:
                snapshot.watch_directory(root, path, fd)
            with os.scandir(fd.path if win else fd) as entries:
                for entry in entries:
                    if not budget.reserve(targets=1):
                        raise ValueError("receipt history exceeds budget")
                    if entry.name.endswith(".json"):
                        names.append(entry.name)
            names.sort()
        finally:
            if not win:
                os.close(fd)
        rows, previous = [], None
        for number, name in enumerate(names, 1):
            if win and snapshot is None:
                # Retain the parent lease here; each leaf still validates identity/metadata/budget.
                row = _json_object(_load_sibling("windows_source_io").read_from(fd, name, budget)[0])
            else:
                row = read_json(root, path + "/" + name, budget)
            sealed = {k: v for k, v in row.items() if k != "sha256"}
            if (row.get("schema") != RECEIPT_SCHEMA or row.get("revision") != number
                    or row.get("previous_sha256") != previous or row.get("sha256") != digest(sealed)
                    or identity(row["binding"]) != identity(binding)
                    or name != f"{number:08d}-{digest(row['request_id'])}.json"):
                raise ValueError("receipt chain invalid")
            rows.append(row)
            previous = row["sha256"]
        return rows


def _validate_deliverable_spec(check: dict) -> str:
    allowed = {"kind", "path", "min_bytes", "must_start_with", "must_end_with", "must_contain"}
    if set(check) - allowed or check.get("kind") != "deliverable_file" or "path" not in check:
        raise ValueError("invalid result checks")
    path = relative_path(check["path"])
    min_b = check.get("min_bytes", 1)
    if type(min_b) is not int or min_b < 0:
        raise ValueError("invalid deliverable min_bytes")
    for k in ("must_start_with", "must_end_with"):
        if k in check and (type(check[k]) is not str or not check[k] or len(check[k]) > 512):
            raise ValueError(f"invalid deliverable {k}")
    if "must_contain" in check:
        mc = check["must_contain"]
        ok = (isinstance(mc, str) and bool(mc)) or (isinstance(mc, list) and bool(mc) and all(isinstance(s, str) and bool(s) for s in mc))
        if not ok:
            raise ValueError("invalid deliverable must_contain")
    return f"deliverable_file:{path}"


def _verify_deliverable_file(root: Path, spec: dict, version: str, read) -> dict:
    path = relative_path(spec["path"])
    label = f"deliverable_file:{path}"
    base = {"case_id": f"deliverable:{path}", "result_check": label, "requirement_version": version,
            "supersedes": [], "supersedes_reason": None, "scope_matched": True, "validity": "current"}
    try:
        raw = read(root, path)
    except (OSError, ValueError) as exc:
        if isinstance(exc, _BudgetExhausted):
            raise
        return {**base, "evidence_sha256": digest(spec), "outcome": "failed", "reason": "deliverable_missing_or_truncated"}
    text = raw.decode("utf-8", errors="replace")
    ok = len(raw) >= int(spec.get("min_bytes", 1))
    if ok and "must_start_with" in spec:
        ok = text.lstrip().startswith(spec["must_start_with"])
    if ok and "must_end_with" in spec:
        ok = text.rstrip().endswith(spec["must_end_with"])
    if ok and "must_contain" in spec:
        needles = [spec["must_contain"]] if isinstance(spec["must_contain"], str) else spec["must_contain"]
        ok = all(n in text for n in needles)
    sha = source_sha256(root, path, raw)
    if not ok:
        return {**base, "evidence_sha256": sha, "outcome": "failed", "reason": "deliverable_missing_or_truncated"}
    return {**base, "evidence_sha256": sha, "outcome": "passed", "association_basis": "deliverable-file-verified", "assertion_semantics": "not_inferred"}


def validate_definition(definition: dict) -> dict:
    identity(definition["binding"])
    clauses, associations = definition["requirements"], definition["associations"]
    if type(clauses) is not list or len(clauses) > 100 or type(associations) is not list or len(associations) > 200:
        raise ValueError("definition limits")
    seen = set()
    for clause in clauses:
        key = _token(clause["id"])
        if key in seen or type(clause["required"]) is not bool:
            raise ValueError("duplicate requirement or invalid required flag")
        seen.add(key)
        _token(clause["version"])
        for name in ("description", "scope"):
            if type(clause[name]) is not str or not 0 < len(clause[name]) <= 2048:
                raise ValueError("invalid clause text")
        relative_path(clause["source"]["path"])
        _sha(clause["source"]["sha256"])
        if "accept_case_outcome_only" in clause and type(clause["accept_case_outcome_only"]) is not bool:
            raise ValueError("invalid accept_case_outcome_only flag")
        checks = clause.get("result_checks", [])
        if type(checks) is not list:
            raise ValueError("invalid result checks")
        seen_checks = set()
        for check in checks:
            cid = check if (type(check) is str and check in RESULT_CHECKS) else (_validate_deliverable_spec(check) if type(check) is dict else None)
            if cid is None or cid in seen_checks:
                raise ValueError("invalid result checks")
            seen_checks.add(cid)
        refs = clause.get("issue_refs", [])
        if type(refs) is not list or len(refs) > 5:
            raise ValueError("invalid issue result references")
        if refs:
            for ref in refs:
                _load_sibling("task_issues").validate_result_ref(ref, binding=definition["binding"])
    for link in associations:
        if link["requirement_id"] not in seen:
            raise ValueError("association references absent clause")
        _token(link["requirement_version"])
        relative_path(link["path"])
        _sha(link["sha256"])
        if not isinstance(link["case_id"], str) or len(link["case_id"]) > 1024:
            raise ValueError("invalid case identity")
        if "assertion" in link:
            if link["assertion"].get("method") not in {"assertEqual", "assertNotEqual", "assertTrue", "assertFalse"}:
                raise ValueError("unsupported assertion observation")
            _sha(link["assertion"]["expected_sha256"])
        if "result_check" in link:
            clause = next(c for c in clauses if c["id"] == link["requirement_id"])
            if link["result_check"] not in clause.get("result_checks", []):
                raise ValueError("result check is not required by this clause")
        if type(link.get("supersedes", [])) is not list:
            raise ValueError("invalid supersedes list")
        for item in link.get("supersedes", []):
            _sha(item)
        if "supersedes_reason" in link and (type(link["supersedes_reason"]) is not str or not 0 < len(link["supersedes_reason"].strip()) <= 2048):
            raise ValueError("invalid correction reason")
    _load_sibling("goal_feedback").validate_goals(definition)
    canonical_bytes(definition)
    return definition


def record(root: Path, binding: dict, operation: str, request_id: str,
           expected_revision: int, payload: dict, budget: EvaluationBudget) -> dict:
    if operation not in {"requirements", "prepare-handoff", "goal-feedback"}:
        raise ValueError("unsupported record operation")
    _token(request_id)
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("invalid expected revision")
    if operation == "requirements":
        validate_definition(payload)
        if identity(payload["binding"]) != identity(binding):
            raise ValueError("definition belongs to another task")
    if operation == "goal-feedback":
        _load_sibling("goal_feedback").validate_feedback(payload)
    request_sha = digest({"operation": operation, "binding": identity(binding), "payload": payload})
    if not budget.publishable():
        raise ValueError("record budget exhausted")
    win = require_backend("source_io") == "windows"
    directory = (_load_sibling("windows_source_io").open_directory(root, _store(root, binding), create=True, private=True)
                 if win else _directory(root, _store(root, binding), create=True))
    lock_fd = None
    temporary = None
    try:
        lock_fd = (directory.open(".guard.lock", os.O_CREAT | os.O_RDWR) if win else
                   os.open(".guard.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory))
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode) or os.fstat(lock_fd).st_nlink != 1:
            raise ValueError("unsafe receipt lock")
        with os.fdopen(lock_fd, "r+b", closefd=False) as handle:
            lock_exclusive_nonblocking(handle)
            try:
                history = receipts(root, binding, budget)
                for row in history:
                    if row["request_id"] == request_id:
                        if row["request_sha256"] != request_sha:
                            raise ValueError("request identity conflict")
                        return row
                if expected_revision != len(history):
                    raise ValueError("revision conflict")
                if operation == "requirements":
                    prior_definitions = [r["payload"] for r in history if r["operation"] == operation]
                    for prior in prior_definitions:
                        for goal in payload.get("goals", []):
                            for old in prior.get("goals", []):
                                if (goal["id"], goal["version"]) == (old["id"], old["version"]) and goal != old:
                                    raise ValueError("changed goal needs a new version")
                    if prior_definitions:
                        previous_clauses = {r["id"]: r for r in prior_definitions[-1]["requirements"]}
                        for clause in payload["requirements"]:
                            previous = previous_clauses.get(clause["id"])
                            if previous and previous["version"] == clause["version"] and previous != clause:
                                raise ValueError("changed clause needs a new version")
                if operation == "goal-feedback":
                    _load_sibling("goal_feedback").validate_record(root, payload, history, budget)
                if operation == "prepare-handoff":
                    for prior in history:
                        if prior["operation"] == operation and any(prior["payload"]["successor"][k] == payload["successor"][k] for k in ("task_id", "slug", "output", "request_id")):
                            raise ValueError("successor identity already prepared")
                row = {"schema": RECEIPT_SCHEMA, "binding": binding, "operation": operation,
                       "request_id": request_id, "request_sha256": request_sha,
                       "revision": len(history) + 1, "previous_sha256": history[-1]["sha256"] if history else None,
                       "payload": payload, "business_authority": False}
                row["sha256"] = digest(row)
                output = canonical_bytes(row) + b"\n"
                if win:
                    return _load_sibling("windows_source_io").publish_receipt(directory, row, output, budget)
                temporary = ".pending-" + uuid.uuid4().hex
                new_fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                with os.fdopen(new_fd, "wb") as stream:
                    stream.write(output)
                    stream.flush()
                    os.fsync(stream.fileno())
                if not budget.publishable():
                    raise ValueError("record deadline exhausted")
                name = f"{row['revision']:08d}-{digest(request_id)}.json"
                os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
                temporary = None
                os.fsync(directory)
                return row
            finally:
                unlock(handle)
    finally:
        if temporary is not None:
            os.unlink(temporary, dir_fd=directory)
        if lock_fd is not None:
            os.close(lock_fd)
        directory.close() if win else os.close(directory)


def _observation(root: Path, definition: dict, link: dict, budget: EvaluationBudget, *, reader=None, accept_case_outcome_only: bool = False) -> dict:
    read = reader or (lambda root, path, **limits: read_bytes(root, path, budget, **limits))
    result = {"evidence_sha256": link["sha256"], "case_id": link["case_id"],
              "validity": "unavailable", "outcome": "unknown", "supersedes": link.get("supersedes", []),
              "requirement_version": link["requirement_version"],
              "supersedes_reason": link.get("supersedes_reason"), "scope_matched": False}
    if "result_check" in link:
        result["result_check"] = link["result_check"]
    try:
        raw = read(root, link["path"])
        if source_sha256(root, link["path"], raw) != link["sha256"]:
            return {**result, "validity": "stale", "reason": "evidence_digest_changed"}
        row = json.loads(raw)
        if not isinstance(row, dict):
            raise ValueError("invalid evidence")
        result["schema"] = row.get("schema", "unknown")
        if row.get("schema") != "sulde-test-evidence-v3":
            return {**result, "reason": "context_only_not_case_evidence"}
        if identity(row["binding"]) != identity(definition["binding"]):
            return {**result, "validity": "invalid", "reason": "task_identity_mismatch"}
        result["scope_matched"] = True
        if row.get("input_stable") is not True or row.get("complete") is not True:
            return {**result, "reason": "incomplete_execution"}
        runtime = Path(__file__).resolve().parents[2]
        collector = read(runtime, "scripts/kb/verification_plan.py")
        if source_sha256(runtime, "scripts/kb/verification_plan.py", collector) != row.get("validator_sha256"):
            return {**result, "validity": "stale", "reason": "validator_changed"}
        if row.get("adapter") == "projection-assert-v1":
            expected_paths = {"scripts/kb/" + n for n in ("sealed_projection.py", "sealed_projection_driver.py", "requirement_projection.py", "platform_runtime.py")}
            sources = row["runtime_inputs"]
            if {source["path"] for source in sources} != expected_paths or len(sources) != len(expected_paths):
                raise ValueError("sealed runtime inputs missing")
            capability = row["restricted_reuse"]
            if (capability["mode"] != "sealed-python-macos-v1" or capability["target"] != "requirement-projection-v1"
                    or capability["status"] != "available" or row["input_closure"] != capability["mode"]):
                raise ValueError("fixed projection capability mismatch")
            for source in sources:
                if source_sha256(runtime, source["path"], read(runtime, source["path"])) != source["sha256"]:
                    return {**result, "validity": "stale", "reason": "sealed_runtime_changed"}
        else:
            expected_paths = {"scripts/kb/" + name for name in ("platform_runtime.py", "process_lifecycle.py", "execution_backend.py")}
            sources = row.get("executor_inputs", [])
            if {source["path"] for source in sources} != expected_paths or len(sources) != len(expected_paths):
                raise ValueError("executor runtime inputs missing")
            for source in sources:
                if source_sha256(runtime, source["path"], read(runtime, source["path"])) != source["sha256"]:
                    return {**result, "validity": "stale", "reason": "executor_runtime_changed"}
        if not row.get("inputs"):
            return {**result, "reason": "input_coverage_unknown"}
        for source in row["inputs"]:
            raw_input = read(root, source["path"])
            if source_sha256(root, source["path"], raw_input) != source["sha256"]:
                return {**result, "validity": "stale", "reason": "execution_input_changed"}
        log = read(root, row["log"]["path"])
        if source_sha256(root, row["log"]["path"], log) != row["log"]["sha256"]:
            return {**result, "validity": "invalid", "reason": "execution_log_changed"}
        case = _load_sibling("verification_plan").observed_case(row, link["case_id"], root, read)
        adapter = row.get("adapter")
        if case is None or adapter not in {"unittest", "projection-assert-v1", "junit-xml", "pytest"}:
            return {**result, "reason": "case_coverage_unknown"}
        outcome = case["outcome"]
        if outcome not in {"passed", "failed", "error", "skipped"}:
            raise ValueError("unknown case outcome")
        if row.get("exit_code") != 0 and outcome == "passed":
            return {**result, "reason": "run_not_successful"}
        linked_assertion = link.get("assertion")
        if adapter in {"junit-xml", "pytest"}:
            if not accept_case_outcome_only or linked_assertion:
                return {**result, "reason": "linked_assertion_not_observed"}
            return {**result, "validity": "current", "outcome": outcome, "assertions": [],
                    "association_basis": "declared-case-outcome-only", "assertion_semantics": "not_inferred",
                    "assertion_observation": "case_outcome_only", "run_id": row["run_id"],
                    "inputs": row["inputs"], "execution_environment": row.get("execution_environment", {"status": "unknown"})}
        assertions = [a for a in case.get("assertions", []) if linked_assertion and
                      a.get("method") == linked_assertion["method"] and a.get("expected_sha256") == linked_assertion["expected_sha256"]]
        if not assertions or any(type(a.get("passed")) is not bool for a in assertions):
            return {**result, "reason": "linked_assertion_not_observed"}
        if any(not a["passed"] for a in assertions):
            outcome = "failed"
        return {**result, "validity": "current", "outcome": outcome, "assertions": assertions,
                "association_basis": "declared-case-and-assertion", "assertion_semantics": "not_inferred",
                "run_id": row["run_id"], "inputs": row["inputs"],
                "execution_environment": row.get("execution_environment", {"status": "unknown"})}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, _BudgetExhausted):
            raise
        return {**result, "validity": "invalid", "reason": "unreadable_or_invalid_source"}


def _project_clause(root: Path, definition: dict, clause: dict, budget: EvaluationBudget, snapshot: _SourceReadSet) -> dict:
    read = lambda root, path, **limits: snapshot.read(root, path, clause["id"], **limits)
    source_current = False
    try:
        path = clause["source"]["path"]
        source_current = source_sha256(root, path, read(root, path)) == clause["source"]["sha256"]
    except (OSError, ValueError) as exc:
        if isinstance(exc, _BudgetExhausted):
            raise
    observations = []
    allow_case_only = bool(clause.get("accept_case_outcome_only", False))
    for link in definition["associations"]:
        if link["requirement_id"] != clause["id"]:
            continue
        observed = _observation(root, definition, link, budget, reader=read, accept_case_outcome_only=allow_case_only)
        if link["requirement_version"] != clause["version"] or not source_current:
            observed.update(validity="stale", reason="requirement_source_or_version_changed")
        observations.append(observed)
    for check in clause.get("result_checks", []):
        if isinstance(check, dict) and check.get("kind") == "deliverable_file":
            observed = _verify_deliverable_file(root, check, clause["version"], read)
            if not source_current:
                observed.update(validity="stale", reason="requirement_source_or_version_changed")
            observations.append(observed)
    return {"id": clause["id"], "version": clause["version"], "required": clause["required"],
            "scope": clause["scope"], "claim": clause["description"], "source": clause["source"],
            "observations": observations, **{k: clause[k] for k in ("result_checks", "issue_refs", "accept_case_outcome_only") if k in clause}}


def project(root: Path, definition: dict, budget: EvaluationBudget, *, history: list | None = None) -> dict:
    try:
        validate_definition(definition)
        _store(root, definition["binding"])
        if not budget.reserve(requirements=len(definition["requirements"])):
            raise ValueError("requirement budget exhausted")
        snapshot = _SourceReadSet(budget)
        results = [_project_clause(root, definition, c, budget, snapshot) for c in definition["requirements"]]
        gf = _load_sibling("goal_feedback")
        history = receipts(root, definition["binding"], budget) if history is None else history
        goals = gf.project(root, definition, history, budget, snapshot)
        # No separate early success publication: both evidence domains share the
        # same final source check, including mutations while the other domain reads.
        changed_clauses = snapshot.revalidate()
        for clause in results:
            observations = clause["observations"]
            if clause["id"] in changed_clauses:
                for observed in observations:
                    observed.update(validity="stale", reason="source_changed_during_query")
            clause.update(assess_clause(clause["version"], observations))
            assess_results(clause)
        if goals is not None:
            gf.retract(goals, changed_clauses)
            latest = receipts(root, definition["binding"], budget)
            if [r["sha256"] for r in latest] != [r["sha256"] for r in history]:
                raise ValueError("goal feedback changed during query")
        return {"schema": SCHEMA, "binding": definition["binding"], "requirements": results,
                "coverage": "complete" if results and all(r["assessment"] != "unverified" for r in results) else "unknown",
                "source_consistency": "changed" if changed_clauses else "optimistic-revalidated",
                "business_authority": False, **({"goal_alignment": goals} if goals is not None else {})}
    except _BudgetExhausted as err:
        raise ValueError(str(err)) from None


from requirement_projection import assess_clause, assess_observations  # Existing import API remains available.


def assess_results(clause: dict) -> dict:
    """Require each explicitly mapped business check; never infer assertion meaning.

    Existing clauses keep their original assessment. The optional check labels
    document the Agent's mapping, while the reader validates the actual case,
    assertion, inputs and result. Labels alone supply no evidence.
    """
    if "result_checks" not in clause:
        return clause
    checks = []
    for check in clause["result_checks"]:
        label = check if isinstance(check, str) else f"deliverable_file:{relative_path(check['path'])}"
        observations = [o for o in clause["observations"] if o.get("result_check") == label]
        assessed = assess_clause(clause["version"], observations)
        if not isinstance(check, str) and assessed["assessment"] == "contradicted":
            assessed["reason"] = "deliverable_missing_or_truncated"
        checks.append({"kind": label, **assessed,
                       "coverage": "deliverable_file_physical_check" if not isinstance(check, str) else "declared_case_assertion_not_semantic_verification",
                       "semantic_verification": "not_inferred"})
    clause["result_assessment"] = checks
    if any(c["assessment"] in {"contradicted", "conflicting"} for c in checks):
        clause["assessment"] = "conflicting" if any(c["assessment"] == "supported" for c in checks) else "contradicted"
    elif any(c["assessment"] != "supported" for c in checks) and clause["assessment"] == "supported":
        clause["assessment"] = "unverified"
    return clause
