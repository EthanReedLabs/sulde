"""Opt-in, one-project discovery for the existing dry-run maintenance actor."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

from engineering_contract import EvaluationBudget, digest
from experience_maintenance import directory, write_object, engineering_maintenance
from file_lock import lock_exclusive_nonblocking, unlock
from requirement_evidence import _root_fd, read_json, workspace_key
from sulde_paths import layout

SCHEMA = "sulde-engineering-project-policy-v1"
STABLE_SCHEMA = "sulde-engineering-project-policy-v2"
NAME = "engineering-policy.json"


def _unambiguous_git():
    if any(os.environ.get(k) for k in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE")):
        raise ValueError("ambiguous project identity")


def physical(root: Path) -> list[int]:
    fd = _root_fd(root)
    try:
        info = os.fstat(fd)
        return [info.st_dev, info.st_ino]
    finally:
        os.close(fd)


def _volume_uuid(fd):
    """Descriptor-bound Darwin volume UUID; never a pathname/disk scan."""
    if sys.platform != "darwin":
        return None  # Other platforms retain the strict v1 binding.
    import ctypes as C
    import uuid
    class Attributes(C.Structure):
        _fields_ = [("count", C.c_ushort), ("reserved", C.c_ushort)] + [
            (name, C.c_uint32) for name in ("common", "volume", "directory", "file", "fork")]
    query = Attributes()
    query.count, query.volume = 5, 0x80040000  # ATTR_VOL_INFO | ATTR_VOL_UUID
    raw = C.create_string_buffer(20)
    call = C.CDLL(None, use_errno=True).fgetattrlist
    call.argtypes = [C.c_int, C.POINTER(Attributes), C.c_void_p, C.c_size_t, C.c_ulong]
    call.restype = C.c_int
    if call(fd, C.byref(query), raw, C.sizeof(raw), 0):
        code = C.get_errno()
        raise OSError(code, "volume identity unavailable")
    if int.from_bytes(raw.raw[:4], sys.byteorder) != 20 or not any(raw.raw[4:]):
        raise ValueError("invalid volume identity")
    return str(uuid.UUID(bytes=raw.raw[4:]))


def _stamp(root):
    fd = _root_fd(root)
    try:
        before = os.fstat(fd)
        volume = _volume_uuid(fd)
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError("project changed during identity read")
        return [before.st_dev, before.st_ino], volume
    finally:
        os.close(fd)


class BindingChanged(ValueError):
    pass


def _check_binding(value):
    project = Path(value["project_root"])
    if value["schema"] == SCHEMA:
        good = (physical(project) == value["project_identity"]
                and physical(project / ".git") == value["git_identity"])
    else:
        identity, volume = _stamp(project)
        git_identity, git_volume = _stamp(project / ".git")
        good = (identity[1] == value["project_identity"][1]
                and git_identity[1] == value["git_identity"][1]
                and volume == value["project_volume_uuid"]
                and git_volume == value["git_volume_uuid"])
    if not good:
        raise BindingChanged("project identity drift")


def load(home: Path) -> dict | None:
    try:
        value = read_json(directory(home, "life"), NAME,
                          EvaluationBudget(time.monotonic() + .2), max_bytes=8192)
    except FileNotFoundError:
        return None
    fields = {"schema", "enabled", "mode", "project_root", "project_key",
              "project_identity", "git_identity", "cache_root"}
    if value.get("schema") == STABLE_SCHEMA:
        fields |= {"project_volume_uuid", "git_volume_uuid"}
        if any(type(value.get(k)) is not str or not re.fullmatch(
                r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value[k])
               or not any(c != '0' and c != '-' for c in value[k])
               for k in ("project_volume_uuid", "git_volume_uuid")):
            raise ValueError("invalid durable project identity")
    if (set(value) != fields
            or value["schema"] not in {SCHEMA, STABLE_SCHEMA} or type(value["enabled"]) is not bool
            or value["mode"] != "dry_run"
            or any(type(value[k]) is not str for k in ("project_root", "project_key", "cache_root"))):
        raise ValueError("invalid maintenance policy")
    for field in ("project_identity", "git_identity"):
        if (type(value[field]) is not list or len(value[field]) != 2
                or any(type(n) is not int or n < 0 for n in value[field])):
            raise ValueError("invalid project identity")
    project = Path(value["project_root"])
    selected = layout()
    if (not project.is_absolute() or project != project.absolute() or project.resolve() != project
            or value["project_key"] != workspace_key(project / ".git")
            or Path(home).resolve() != selected.kb.resolve()
            or value["cache_root"] != str(selected.cache)):
        raise ValueError("maintenance policy binding mismatch")
    return value


def _registration(project):
    from task_context import git_read
    project = project.absolute()
    identity, volume = _stamp(project)
    git_identity, git_volume = _stamp(project / ".git")
    common = git_read(project, ["rev-parse", "--path-format=absolute", "--git-common-dir"],
                      EvaluationBudget(time.monotonic() + 1))
    if Path(os.fsdecode(common.rstrip(b"\n"))) != project / ".git":
        raise ValueError("register the canonical project checkout")
    value = {"schema": SCHEMA, "enabled": True, "mode": "dry_run",
             "project_root": str(project), "project_key": workspace_key(project / ".git"),
             "project_identity": identity, "git_identity": git_identity,
             "cache_root": str(layout().cache)}
    if volume is not None and git_volume is not None:
        value.update(schema=STABLE_SCHEMA, project_volume_uuid=volume, git_volume_uuid=git_volume)
    return value


@contextmanager
def guard(home: Path):
    parent = directory(home, "life", create=True)
    fd = os.open(parent / ".engineering-maintenance.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsafe maintenance lock")
        lock_exclusive_nonblocking(stream)
        try:
            yield parent
        finally:
            unlock(stream)


def configure(home: Path, project: Path | None = None, *, enabled: bool = True) -> dict:
    """Explicit configuration only. No cache, scheduler rewrite or retry reset."""
    if enabled and project is None:
        raise ValueError("explicit project required")
    if enabled:
        _unambiguous_git()
    selected = layout()
    if Path(home).resolve() != selected.kb.resolve():
        raise ValueError("maintenance home mismatch")
    with guard(home) as parent:
        previous = load(home)
        if not enabled:
            if previous is None:
                return {"status": "not_configured", "deletion_performed": False}
            value = {**previous, "enabled": False}
        else:
            value = _registration(project)
            if previous and previous["schema"] == SCHEMA:
                value = {key: item for key, item in value.items() if key in previous}
                value["schema"] = SCHEMA  # An enable is not an implicit migration.
            elif previous:
                _check_binding(previous)
                value.update(project_identity=previous["project_identity"], git_identity=previous["git_identity"])
            if previous and any(previous[k] != value[k] for k in value if k != "enabled"):
                raise ValueError("policy scope change requires explicit migration")
        if previous != value:
            write_object(parent / NAME, value)
        if load(home) != value:
            raise ValueError("policy readback mismatch")
    return {"status": "enabled" if enabled else "disabled", "policy_sha256": digest(value),
            "mode": "dry_run", "deletion_performed": False}


def rebind(home: Path, project: Path, *, apply=False, expected_policy_sha256=None,
           expected_candidate_sha256=None):
    """Explicit same-scope migration; planning writes nothing, apply uses CAS."""
    _unambiguous_git()
    previous = load(home)
    if previous is None or str(project.absolute()) != previous["project_root"]:
        raise ValueError("rebind requires the existing exact project scope")
    value = {**_registration(project), "enabled": previous["enabled"]}
    if any(value[k] != previous[k] for k in ("project_root", "project_key", "cache_root", "mode")):
        raise ValueError("rebind cannot expand policy scope")
    before = digest(previous)
    result = {"status": "planned", "expected_policy_sha256": before, "policy_sha256": digest(value),
              "candidate": value, "deletion_performed": False}
    if not apply:
        return result
    if expected_policy_sha256 != before or expected_candidate_sha256 != digest(value):
        raise ValueError("policy CAS conflict")
    with guard(home) as parent:
        if load(home) != previous or _registration(project) != {**value, "enabled": True}:
            raise ValueError("policy or project changed before rebind")
        if value != previous:
            backup = parent / (NAME + "." + before + ".previous.json")
            if backup.exists():
                if read_json(parent, backup.name, EvaluationBudget(time.monotonic() + .2)) != previous:
                    raise ValueError("policy backup conflict")
            else:
                write_object(backup, previous, exclusive=True)
            write_object(parent / NAME, value)
        if load(home) != value:
            raise ValueError("policy rebind readback mismatch")
        _check_binding(value)
    return {**result, "status": "rebound"}


def stores(value: dict) -> list[Path]:
    """Discover only the registered project's actual context namespace."""
    _check_binding(value)
    root = Path(value["cache_root"]) / "engineering/context-v1" / digest(value["project_key"])
    try:
        fd = _root_fd(root)
    except FileNotFoundError:
        return []
    result = []
    try:
        with os.scandir(fd) as entries:
            for index, item in enumerate(entries):
                if index >= 34:
                    raise ValueError("project store inventory capacity")
                if item.name == ".capacity.lock":
                    continue
                if (not re.fullmatch(r"(?:overlay-[a-f0-9]{64}|baseline-(?:[a-f0-9]{40}|[a-f0-9]{64}))", item.name)
                        or not item.is_dir(follow_symlinks=False)):
                    raise ValueError("unsupported project cache entry")
                store = root / item.name
                # An empty or half-published directory is not an active store.
                try:
                    parent = _root_fd(store)
                    try:
                        os.stat("current.json", dir_fd=parent, follow_symlinks=False)
                    finally:
                        os.close(parent)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    # Unknown is a queued store failure, not an unpublished
                    # store or a reason to starve every healthy sibling.
                    pass
                # Content validity belongs to the existing per-store planner.
                # One malformed pointer must consume only that store's retry
                # budget, not prevent discovery of a healthy sibling forever.
                result.append(store)
                if len(result) > 32:
                    raise ValueError("project store inventory capacity")
    finally:
        os.close(fd)
    return sorted(result)


def source_in_project(recipe: dict, project: Path, budget: EvaluationBudget, memo: dict) -> bool:
    """A cache's self-declared project key does not authorize foreign source reads."""
    from task_context import git_read
    _unambiguous_git()
    if type(recipe) is not dict or type(recipe.get("root")) is not str:
        return False
    root = Path(recipe["root"])
    if not root.is_absolute() or not (root == project or project / ".worktrees" in root.parents):
        return False
    key = ("project_scope", str(root))
    if key not in memo:
        physical(root)
        common = git_read(root, ["rev-parse", "--path-format=absolute", "--git-common-dir"], budget)
        memo[key] = Path(os.fsdecode(common.rstrip(b"\n"))) == project / ".git"
    binding = recipe.get("binding")
    return bool(memo[key] and type(binding) is dict
                and binding.get("project_key") == workspace_key(project / ".git"))


def observe(home: Path, *, persist_schedule: bool = False, now: str | None = None) -> dict:
    try:
        value = load(home)
        if value is None or not value["enabled"]:
            return {"status": "not_configured" if value is None else "disabled", "deletion_performed": False}
        _unambiguous_git()
        selected = stores(value)
        if not selected:
            return {"status": "waiting_for_data", "policy_sha256": digest(value), "stores": 0,
                    "planner_called": False, "deletion_performed": False}
        if persist_schedule:
            with guard(home):
                if load(home) != value:
                    raise ValueError("policy changed before planning")
                from experience_maintenance import _engineering_maintenance
                result = _engineering_maintenance(home, selected, now, True, None,
                                                  source_project=Path(value["project_root"]))
        else:
            result = engineering_maintenance(home, selected, now=now, persist_schedule=False,
                                             source_project=Path(value["project_root"]))
        return {**result, "policy_sha256": digest(value), "stores": len(selected), "mode": "dry_run"}
    except BindingChanged:
        return {"status": "degraded", "reason": "project_identity_drift", "recovery_action": "rebind",
                "planner_called": False, "deletion_performed": False}
    except (OSError, ValueError, KeyError, TypeError, UnicodeError) as error:
        return {"status": "degraded", "reason": type(error).__name__, "deletion_performed": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("enable", "disable", "status", "run", "rebind"))
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--apply", action="store_true", help="apply a reviewed same-scope rebind plan")
    parser.add_argument("--expected-policy-sha256")
    parser.add_argument("--expected-candidate-sha256")
    args = parser.parse_args()
    home = layout().kb
    try:
        if args.action == "rebind":
            if args.project_root is None:
                raise ValueError("explicit project required")
            result = rebind(home, args.project_root, apply=args.apply,
                            expected_policy_sha256=args.expected_policy_sha256,
                            expected_candidate_sha256=args.expected_candidate_sha256)
        else:
            if args.apply or args.expected_policy_sha256 or args.expected_candidate_sha256:
                raise ValueError("rebind options require the rebind action")
            result = (configure(home, args.project_root, enabled=args.action == "enable")
                  if args.action in {"enable", "disable"} else observe(home, persist_schedule=args.action == "run"))
    except (OSError, ValueError, KeyError, TypeError, UnicodeError) as error:
        result = {"status": "degraded", "reason": type(error).__name__, "deletion_performed": False}
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["status"] == "degraded" else 0


if __name__ == "__main__":
    raise SystemExit(main())
