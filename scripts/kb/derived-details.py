#!/usr/bin/env python3
"""Plan and quarantine explicitly declared, settled derived details only.

This dedicated store is never an authoritative ledger or a general file cleaner.
No deletion, implicit root, scheduler invocation, or production permission.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time
import uuid

SCHEMA = "derived-detail-quarantine-v1"
MAX_MANIFESTS = 4096

# v2 is intentionally separate from legacy v1 detail collection. This whitelist
# cannot be used to delete test facts, execution logs or canonical experience.
ENGINEERING_SCHEMA = "sulde-engineering-retention-v2"
ENGINEERING_KINDS = {"context_index", "requirement_rendering", "closeout_rendering",
                     "assistance_summary", "verification_index", "duplicate_rendering"}
_GENERATOR_MEMO_KEY = ("task-context-generator",)


class StaleMaintenanceCursor(ValueError):
    """A well-formed dry-run cursor names a replaced manifest inventory."""


def _read_at(root, name, maximum=8 * 1024 * 1024):
    from engineering_contract import EvaluationBudget
    from requirement_evidence import read_bytes
    return read_bytes(root, name, EvaluationBudget(time.monotonic() + 5,
        limits={"paths": 200, "snippets": 20, "read_bytes": maximum, "requirements": 100,
                "references": 200, "targets": 1000, "output_bytes": 65536}))


def _references(root):
    """Producer-owned current references. Absence/unknown coverage protects all."""
    value = json.loads(_read_at(root, "references.json"))
    if (set(value) != {"schema", "coverage", "sha256s"}
            or value["schema"] != "sulde-derived-references-v1" or value["coverage"] != "complete"
            or type(value["sha256s"]) is not list or len(value["sha256s"]) > 1000
            or any(not isinstance(s, str) or not re.fullmatch(r"[0-9a-f]{64}", s) for s in value["sha256s"])):
        raise ValueError("reference coverage unknown")
    try:
        pointer = json.loads(_read_at(root, "current.json", 65536))
        if set(pointer) != {"sha256"} or not re.fullmatch(r"[0-9a-f]{64}", pointer["sha256"]):
            raise ValueError("invalid live pointer")
        value["sha256s"] = sorted(set(value["sha256s"]) | {pointer["sha256"]})
    except FileNotFoundError:
        pass
    return value


def _write_at(fd, name, value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    temp = ".pending-" + uuid.uuid4().hex
    new = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(new, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temp, dir_fd=fd)
        except FileNotFoundError:
            pass


def _engineering_generator(memo, *, recheck=False):
    """One observation-local identity; recheck at publication/effect boundaries.

    Recipe memo keys are content digests (strings); this separate key cannot
    collide with one. Nothing survives the current plan/transition invocation.
    """
    from task_context import generator
    if recheck and _GENERATOR_MEMO_KEY not in memo:
        return None
    if _GENERATOR_MEMO_KEY not in memo:
        memo[_GENERATOR_MEMO_KEY] = generator()
    elif recheck and memo[_GENERATOR_MEMO_KEY] != generator():
        raise ValueError("unsupported_generator")
    return memo[_GENERATOR_MEMO_KEY]


def _engineering_rebuild(root, row, budget, memo):
    from task_context import retention_payload
    for key in ("sha256", "sourceVersion", "generatorVersion"):
        if type(row.get(key)) is not str or not re.fullmatch(r"[a-f0-9]{64}", row[key]):
            raise ValueError("invalid_version_or_digest")
    if row["generatorVersion"] != _engineering_generator(memo):
        raise ValueError("unsupported_generator")
    raw, obj = retention_payload(root, row.get("rebuild"), budget, memo)
    if (hashlib.sha256(raw).hexdigest() != row["sha256"]
            or obj["sourceVersion"] != row["sourceVersion"] or obj["generatorVersion"] != row["generatorVersion"]):
        raise ValueError("source_or_payload_drift")


def engineering_plan(root, *, at=None, cursor=None, source_project=None):
    """Read-only, bounded dry-run. TTL is mandatory; capacity never evicts early."""
    root = root_path(root)
    now = time.time() if at is None else at
    started = time.monotonic()
    from engineering_contract import EvaluationBudget
    budget = EvaluationBudget(started + 5)
    if type(now) not in (int, float) or not math.isfinite(now):
        raise ValueError("invalid maintenance clock")
    references = _references(root)
    names = []
    with os.scandir(root) as entries:
        for e in entries:
            if len(names) >= 1000 or time.monotonic() - started > 5:
                raise ValueError("bounded manifest inventory incomplete")
            if e.name.endswith(".meta.json"):
                names.append(e.name)
    names.sort()
    inventory_id = digest(names)
    offset = 0
    if cursor is not None:
        if (type(cursor) is not dict or set(cursor) != {"inventory_sha256", "offset"}
                or not isinstance(cursor["inventory_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", cursor["inventory_sha256"])
                or type(cursor["offset"]) is not int or not 0 <= cursor["offset"] <= 1000):
            raise ValueError("invalid maintenance cursor")
        if cursor["inventory_sha256"] != inventory_id:
            raise StaleMaintenanceCursor("stale maintenance cursor")
        offset = cursor["offset"]
        if not 0 <= offset <= len(names):
            raise ValueError("invalid cursor offset")
    selected, protected, space, reasons, memo = [], 0, 0, {}, {}
    for name in names[offset:offset + 250]:
        if time.monotonic() - started > 5:
            raise ValueError("maintenance deadline")
        try:
            raw = _read_at(root, name, 65536)
            meta = json.loads(raw)
            target = meta["file"]
            if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}\.detail\.json", target)
                    or name != target.removesuffix(".detail.json") + ".meta.json"
                    or meta.get("artifact_kind") != "context_index"
                    or not eligible_metadata(meta, meta.get("sourceVersion"), meta.get("generatorVersion"))
                    or meta["sha256"] in references["sha256s"]):
                raise ValueError("protected record")
            created = datetime.fromisoformat(meta["created_at"])
            if created.tzinfo is None or now - created.timestamp() < 30 * 86400:
                raise ValueError("TTL not reached")
            if source_project is not None:
                from engineering_maintenance_policy import source_in_project
                if not source_in_project(meta.get("rebuild"), source_project, budget, memo):
                    raise ValueError("project_scope_mismatch")
            payload = _read_at(root, target)
            if hashlib.sha256(payload).hexdigest() != meta["sha256"]:
                raise ValueError("derived content changed")
            _engineering_rebuild(root, meta, budget, memo)
            if abs(created.timestamp() - meta["rebuild"]["created_at"]) > .000001:
                raise ValueError("creation_clock_mismatch")
            selected.append({"file": target, "manifest": name, "sha256": meta["sha256"],
                             "manifest_sha256": hashlib.sha256(raw).hexdigest(),
                             "sourceVersion": meta["sourceVersion"], "generatorVersion": meta["generatorVersion"],
                             "rebuild": meta["rebuild"]})
            space += len(payload) + len(raw)
        except (ValueError, OSError, KeyError, TypeError) as error:
            protected += 1
            # Fixed diagnostic vocabulary: never include a private source path.
            reason = str(error) if type(error) is ValueError else type(error).__name__
            if reason not in {"protected record", "TTL not reached", "derived content changed", "invalid_version_or_digest",
                              "unsupported_generator", "unsupported_rebuild_recipe", "invalid_rebuild_root",
                              "producer_store_mismatch", "rebuild_sources_unavailable", "rebuild_budget_exhausted",
                              "source_or_payload_drift", "creation_clock_mismatch", "project_scope_mismatch"}:
                reason = "unproven_source_or_metadata"
            reasons[reason] = reasons.get(reason, 0) + 1
    _engineering_generator(memo, recheck=True)
    if not budget.publishable():
        raise ValueError("maintenance deadline")
    next_offset = offset + 250
    body = {"schema": ENGINEERING_SCHEMA, "root_sha256": digest(str(root)), "at": now,
            "references_sha256": digest(references), "candidates": selected, "protected": protected,
            "space_bytes": space, "status": "dry_run", "protected_reasons": reasons, "cursor": cursor,
            "next_cursor": {"inventory_sha256": inventory_id, "offset": next_offset} if next_offset < len(names) else None}
    return {**body, "plan_id": digest(body)}


def engineering_transition(root, approved, action, *, at=None):
    """Reversible quarantine, explicit recovery and delayed exact-target reclaim.

    Producers updating references must use the same store guard. Every mutation
    uses opened directory descriptors; a replaced/symlink path cannot redirect it.
    """
    from requirement_evidence import _directory, _root_fd
    from file_lock import lock_exclusive_nonblocking, unlock
    root = root_path(root)
    now = time.time() if at is None else at
    if (type(now) not in (int, float) or not math.isfinite(now)
            or action not in {"quarantine", "readback", "restore", "reclaim"}
            or approved.get("schema") != ENGINEERING_SCHEMA
            or approved.get("root_sha256") != digest(str(root))
            or approved.get("plan_id") != digest({k: v for k, v in approved.items() if k != "plan_id"})):
        raise ValueError("invalid exact retention plan")
    plan_id = approved["plan_id"]
    candidates = approved.get("candidates")
    if type(candidates) is not list or len(candidates) > 250:
        raise ValueError("retention batch bound")
    for row in candidates:
        fields = {"file", "manifest", "sha256", "manifest_sha256", "sourceVersion", "generatorVersion"}
        if (type(row) is not dict or (set(row) != fields | {"rebuild"} and not (action == "restore" and set(row) == fields))
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}\.detail\.json", row["file"])
                or row["manifest"] != row["file"].removesuffix(".detail.json") + ".meta.json"
                or any(not isinstance(row[k], str) or not re.fullmatch(r"[a-f0-9]{64}", row[k]) for k in ("sha256", "manifest_sha256"))):
            raise ValueError("invalid exact retention target")
    deadline = time.monotonic() + 5
    parent = _root_fd(root)
    guard = os.open(".guard.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    destination = None
    try:
        if not stat.S_ISREG(os.fstat(guard).st_mode) or os.fstat(guard).st_nlink != 1:
            raise ValueError("unsafe retention guard")
        with os.fdopen(guard, "r+b", closefd=False) as handle:
            lock_exclusive_nonblocking(handle)
            try:
                memo = {}
                if action == "quarantine":
                    if not 0 <= now - approved["at"] <= 300:
                        raise ValueError("expired maintenance plan")
                    current = engineering_plan(root, at=now, cursor=approved["cursor"])
                    if current["candidates"] != approved["candidates"] or current["references_sha256"] != approved["references_sha256"]:
                        raise ValueError("retention source or reference drift")
                    if candidates:
                        memo[_GENERATOR_MEMO_KEY] = candidates[0]["generatorVersion"]
                location = ".quarantine/" + plan_id
                destination = _directory(root, location, create=action == "quarantine")
                state_path = location + "/transaction.json"
                try:
                    txn = json.loads(_read_at(root, state_path, 65536))
                    if txn["plan_id"] != plan_id:
                        raise ValueError("transaction identity")
                except FileNotFoundError:
                    if action != "quarantine":
                        raise
                    txn = {"schema": ENGINEERING_SCHEMA, "plan_id": plan_id, "quarantined_at": now, "status": "moving"}
                    _write_at(destination, "transaction.json", txn)
                if txn["status"] in {"reclaimed", "restored"}:
                    return txn
                refs = _references(root)
                if any(r["sha256"] in refs["sha256s"] for r in approved["candidates"]) and action != "restore":
                    raise ValueError("derived detail now referenced")
                # Quarantine's fresh locked plan preceded transaction/reference
                # I/O. Do not let that interval borrow its earlier identity.
                _engineering_generator(memo, recheck=True)
                if action == "reclaim" and (txn["status"] not in {"verified", "reclaiming"}
                                             or "verified_at" not in txn or now - txn["quarantined_at"] < 7 * 86400):
                    raise ValueError("independent readback or quarantine retention missing")
                if action in {"readback", "reclaim"}:
                    from engineering_contract import EvaluationBudget
                    budget = EvaluationBudget(deadline)
                    # Complete reconstruction preflight before the first unlink.
                    # Recipes also permit safe resume after a tombstoned payload
                    # was removed; a missing payload is not reconstruction proof.
                    for row in candidates:
                        _engineering_rebuild(root, row, budget, memo)
                for row in approved["candidates"]:
                    for name, sha in ((row["file"], row["sha256"]), (row["manifest"], row["manifest_sha256"])):
                        if time.monotonic() >= deadline:
                            raise TimeoutError("retention batch deadline")
                        try:
                            raw = _read_at(root, name)
                            source_present = True
                        except FileNotFoundError:
                            try:
                                raw, source_present = _read_at(root, location + "/" + name), False
                            except FileNotFoundError:
                                if action == "reclaim" and name in txn.get("tombstones", []):
                                    continue
                                raise
                        if hashlib.sha256(raw).hexdigest() != sha:
                            raise ValueError("retention bytes changed")
                        if action == "quarantine" and source_present:
                            os.rename(name, name, src_dir_fd=parent, dst_dir_fd=destination)
                        elif action == "restore" and not source_present:
                            # No overwrite if an independent producer recreated the name.
                            try:
                                os.stat(name, dir_fd=parent, follow_symlinks=False)
                            except FileNotFoundError:
                                os.rename(name, name, src_dir_fd=destination, dst_dir_fd=parent)
                            else:
                                raise ValueError("restore destination exists")
                        elif action in {"readback", "reclaim"}:
                            if source_present:
                                raise ValueError("quarantine incomplete")
                            if action == "reclaim":
                                txn["status"] = "reclaiming"
                                txn["tombstones"] = sorted(set(txn.get("tombstones", [])) | {name})
                                _write_at(destination, "transaction.json", txn)
                                # A tombstone is not deletion proof. Preserve a
                                # fresh identity check after that state write.
                                _engineering_generator(memo, recheck=True)
                                if time.monotonic() >= deadline:
                                    raise TimeoutError("retention batch deadline")
                                os.unlink(name, dir_fd=destination)
                _engineering_generator(memo, recheck=True)
                if time.monotonic() >= deadline:
                    raise TimeoutError("retention batch deadline")
                txn["status"] = {"quarantine": "quarantined", "readback": "verified",
                                 "restore": "restored", "reclaim": "reclaimed"}[action]
                if action == "readback":
                    txn["verified_at"] = now
                _write_at(destination, "transaction.json", txn)
                os.fsync(parent)
                return txn
            finally:
                unlock(handle)
    finally:
        if destination is not None:
            os.close(destination)
        os.close(guard)
        os.close(parent)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def content(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("unsafe or oversized detail")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def root_path(root):
    root = Path(root).absolute()
    if root.is_symlink() or root.resolve() != root or not root.is_dir():
        raise ValueError("explicit canonical nonsymlink store required")
    return root


def eligible_metadata(meta, source_version, generator_version):
    return (isinstance(meta, dict) and meta.get("kind") == "derived_detail"
            and meta.get("authoritative") is False and meta.get("issue_status") == "closed"
            and meta.get("effect_status") == "settled" and meta.get("candidate_pending") is False
            and meta.get("verified_aggregate") is False and meta.get("sourceVersion") == source_version
            and meta.get("generatorVersion") == generator_version)


def plan(root, *, source_version, generator_version, ttl_seconds, capacity, at=None):
    root = root_path(root)
    if not source_version or not generator_version or not 1 <= ttl_seconds <= 366 * 86400 or not 1 <= capacity <= MAX_MANIFESTS:
        raise ValueError("versions, bounded TTL and capacity required")
    at = at or datetime.now(timezone.utc).isoformat()
    moment = datetime.fromisoformat(at)
    if moment.tzinfo is None:
        raise ValueError("aware plan timestamp required")
    current = moment.timestamp()
    eligible, protected = [], 0
    manifests = []
    for manifest in root.glob("*.meta.json"):
        manifests.append(manifest)
        if len(manifests) > MAX_MANIFESTS:
            raise ValueError("manifest scan capacity exceeded")
    for manifest in sorted(manifests):
        try:
            meta_digest = content(manifest)
            meta = json.loads(manifest.read_text(encoding="utf-8"))
            name = manifest.name.removesuffix(".meta.json")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name):
                raise ValueError("unsafe name")
            if not eligible_metadata(meta, source_version, generator_version):
                raise ValueError("protected or unbound detail")
            target = root / (name + ".detail.json")
            file_digest = content(target)
            if file_digest != meta["sha256"]:
                raise ValueError("detail drift")
            created = datetime.fromisoformat(meta["created_at"])
            if created.tzinfo is None or created.timestamp() > current:
                raise ValueError("invalid timestamp")
            eligible.append({"file": target.name, "manifest": manifest.name, "sha256": file_digest,
                             "manifest_sha256": meta_digest, "created_at": meta["created_at"]})
        except (OSError, ValueError, KeyError, TypeError):
            protected += 1
    eligible.sort(key=lambda row: (row["created_at"], row["file"]))
    excess = max(0, len(eligible) - capacity)
    selected = [row for i, row in enumerate(eligible)
                if i < excess or current - datetime.fromisoformat(row["created_at"]).timestamp() >= ttl_seconds]
    result = {"schema": SCHEMA, "root": str(root), "sourceVersion": source_version,
              "generatorVersion": generator_version, "ttl_seconds": ttl_seconds, "capacity": capacity,
              "at": at, "candidates": selected, "protected": protected, "status": "dry_run"}
    return {**result, "plan_id": digest(result)}


def validate_plan(root, approved):
    root = root_path(root)
    fields = {"schema", "root", "sourceVersion", "generatorVersion", "ttl_seconds", "capacity",
              "at", "candidates", "protected", "status", "plan_id"}
    if not isinstance(approved, dict) or set(approved) != fields:
        raise ValueError("complete reviewed plan required")
    body = {key: value for key, value in approved.items() if key != "plan_id"}
    if (approved["schema"] != SCHEMA or approved["status"] != "dry_run" or approved["root"] != str(root)
            or approved["plan_id"] != digest(body) or not isinstance(approved["candidates"], list)
            or len(approved["candidates"]) > MAX_MANIFESTS):
        raise ValueError("plan identity or root drift")
    seen = set()
    for row in approved["candidates"]:
        if not isinstance(row, dict) or set(row) != {"file", "manifest", "sha256", "manifest_sha256", "created_at"}:
            raise ValueError("invalid detail binding")
        name = row.get("file")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}\.detail\.json", name):
            raise ValueError("invalid detail path")
        if name in seen or row["manifest"] != name.removesuffix(".detail.json") + ".meta.json":
            raise ValueError("duplicate or mismatched detail")
        seen.add(name)
        if any(not isinstance(row[key], str) or not re.fullmatch(r"[a-f0-9]{64}", row[key])
               for key in ("sha256", "manifest_sha256")):
            raise ValueError("invalid detail digest")
    return root


def readback(root, approved):
    root = validate_plan(root, approved)
    destination = root / ".quarantine" / approved["plan_id"]
    if destination.parent.is_symlink() or destination.is_symlink():
        raise ValueError("unsafe quarantine")
    checked = 0
    for row in approved["candidates"]:
        for name, expected in ((row["file"], row["sha256"]), (row["manifest"], row["manifest_sha256"])):
            if (root / name).exists() or content(destination / name) != expected:
                raise ValueError("quarantine independent readback failed")
            checked += 1
        meta = json.loads((destination / row["manifest"]).read_text(encoding="utf-8"))
        if not eligible_metadata(meta, approved["sourceVersion"], approved["generatorVersion"]):
            raise ValueError("protected detail cannot satisfy quarantine readback")
    return {"schema": SCHEMA, "status": "verified", "plan_id": approved["plan_id"], "files_checked": checked, "deletion_performed": False}


def quarantine(root, approved):
    # Recompute every eligibility fact; plan bytes confer no authority.
    root = validate_plan(root, approved)
    current = plan(root, source_version=approved["sourceVersion"], generator_version=approved["generatorVersion"],
                   ttl_seconds=approved["ttl_seconds"], capacity=approved["capacity"], at=approved["at"])
    if current != approved:
        raise ValueError("dry-run drift; review a new plan")
    root = root_path(root)
    area = root / ".quarantine"
    if area.is_symlink():
        raise ValueError("unsafe quarantine")
    area.mkdir(exist_ok=True, mode=0o700)
    destination = area / approved["plan_id"]
    destination.mkdir(mode=0o700)
    for row in approved["candidates"]:
        # Recheck immediately before each reversible move.
        for name, expected in ((row["file"], row["sha256"]), (row["manifest"], row["manifest_sha256"])):
            if content(root / name) != expected:
                raise ValueError("detail changed before quarantine")
            os.rename(root / name, destination / name)
    return readback(root, approved)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source-version")
    parser.add_argument("--generator-version")
    parser.add_argument("--ttl-seconds", type=int, default=30 * 86400)
    parser.add_argument("--capacity", type=int, default=250)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--quarantine-plan", type=Path)
    group.add_argument("--readback-plan", type=Path)
    args = parser.parse_args()
    if args.quarantine_plan or args.readback_plan:
        approved = json.loads((args.quarantine_plan or args.readback_plan).read_text(encoding="utf-8"))
        result = (quarantine if args.quarantine_plan else readback)(args.root, approved)
    else:
        result = plan(args.root, source_version=args.source_version, generator_version=args.generator_version,
                      ttl_seconds=args.ttl_seconds, capacity=args.capacity)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
