#!/usr/bin/env python3
"""Plan a backfill registration or graph review, without running a worker.

Range registration can consume an existing installed runtime; no upgrade is
required. Applying only registers metadata. A later worker may process it and
incur usage under that worker's configuration and authorization.
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
from pathlib import Path

try:
    from sulde.loader import load_module as _load_module
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module


def open_store(root, home):
    runtime = vars(_load_module(Path(root) / "scripts/kb/distill_state.py"))
    store = runtime["Store"](Path(home).resolve(), initialize=False)
    if store.storage is None or store.target is None:
        raise ValueError("storage resolver unavailable; no fallback")
    return store, runtime


def target_identity(store):
    # Include the physical SQLite file as well as its logical routing identity.
    storage = store.storage
    current = storage.resolve(home=store.home, config_path=store.target.config_path)
    if storage.request_identity(current) != storage.request_identity(store.target):
        raise ValueError("storage target changed")
    identity = [str(store.home.resolve()), storage.request_identity(current)]
    if not store.pg:
        path = store.home / "memory.db"
        if path.is_symlink() or not path.is_file():
            raise ValueError("regular memory database required")
        info = path.stat()
        identity.append([info.st_dev, info.st_ino])
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def validate_schema(store, connection):
    # A summary only reads some columns. Check the actual worker's required
    # input/claim/finish/delivery fields too, without running those operations.
    required = {
        "distill_meta": "key,value",
        "distill_jobs": "work_key,scope_json,sources_json,rule_version,generator_version,status,lane,first_id,"
                        "lease_token,lease_until,attempts,retry_after,result_json,delivery_json,error_code,created_at,updated_at",
        "distill_coverage": "entry_id,rule_version,generator_version,content_hash,body_sha256,work_key,status",
    }
    for table, columns in required.items():
        connection.execute(f"SELECT {columns} FROM {store.prefix}{table} LIMIT 0")
    prefix = "memory." if store.pg else ""
    connection.execute(f"SELECT id,role,content,project,session_id,source_host,ts,content_hash FROM {prefix}mem_entries LIMIT 0")
    has_sources = store.pg or connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mem_entry_sources'").fetchone()
    if has_sources:
        connection.execute(f"SELECT entry_id,source_json FROM {prefix}mem_entry_sources LIMIT 0")


def range_plan(store, runtime, start, end, *, apply=False, expected_target=None):
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise ValueError("range requires integer 0 <= START < END")
    identity = target_identity(store)
    if expected_target is not None and expected_target != identity:
        raise ValueError("target does not match reviewed plan")
    if apply and expected_target is None:
        raise ValueError("apply requires the reviewed target")
    # Also establish a valid, already initialized queue before any recovery write.
    before = store.summary()
    key = "backfill:" + runtime["digest"]([start, end, runtime["RULE_VERSION"], runtime["GENERATOR_VERSION"]])
    c = store.connect(readonly=True)
    try:
        validate_schema(store, c)
        table = "memory.mem_entries" if store.pg else "mem_entries"
        count = c.execute(store.sql(f"SELECT COUNT(*) AS n FROM {table} WHERE id>? AND id<=? "
                          "AND role IN ('user','assistant','summary')"), (start, end)).fetchone()["n"]
        existing = store._meta(c, key)
    finally:
        c.close()
    if existing:
        value = json.loads(existing)
        if (type(value.get("cursor")) is not int or not start <= value["cursor"] <= end
                or value.get("end") != end or value.get("rule_version") != runtime["RULE_VERSION"]
                or value.get("generator_version") != runtime["GENERATOR_VERSION"]):
            raise ValueError("registered range is inconsistent")
    if apply:
        def validate(connection):
            if target_identity(store) != expected_target:
                raise ValueError("target changed before registration")
            validate_schema(store, connection)
        if "validate" in inspect.signature(store.register_range).parameters:
            registered = store.register_range(start, end, validate=validate)
        else:
            # Older installed API delegates to this same transaction helper.
            # Keep target validation inside its write transaction without an upgrade.
            with store.write() as connection:
                validate(connection)
                registered = store._register_range(connection, start, end)
        if registered != key:
            raise ValueError("unexpected registered identity")
        c = store.connect(readonly=True)
        try:
            existing = store._meta(c, key)
        finally:
            c.close()
    value = json.loads(existing) if existing else {"cursor": start, "end": end}
    return {"schema": "sulde-distill-range-plan-v1", "status": "registered" if apply else "planned",
            "backend": store.target.backend, "target_sha256": identity, "range": [start, end],
            "eligible_source_rows": int(count), "work_key": key, "cursor": value["cursor"],
            "scan_id_before": before["scan_id"], "processed_id_before": before["processed_id"],
            "processed_by_registration": 0, "future_worker_may_process": True,
            "future_usage": "existing worker may invoke its configured provider; authorization/budget must include later processing"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--home", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    ranges = sub.add_parser("range", help="plan by default; apply only registers metadata")
    ranges.add_argument("start", type=int)
    ranges.add_argument("end", type=int)
    ranges.add_argument("--apply", action="store_true")
    ranges.add_argument("--expect-target")
    graph = sub.add_parser("graph", help="read one source-bound diagnostic plan; never applies it")
    graph.add_argument("work_key")
    args = parser.parse_args()
    try:
        store, runtime = open_store(args.runtime_root, args.home)
        if args.command == "range":
            result = range_plan(store, runtime, args.start, args.end, apply=args.apply, expected_target=args.expect_target)
        else:
            review = _load_module(Path(__file__).with_name("distill_review.py"), name="distill_review")
            result = review.graph_plan(store, args.work_key)
    except Exception as error:
        # Never print raw paths, rejected requests, source bodies or credentials.
        applying = args.command == "range" and args.apply
        result = {"status": "unavailable", "error": type(error).__name__,
                  "recovery_applied": "unknown" if applying else False}
        if applying:
            # A failed commit acknowledgment/readback is not proof of rollback.
            result["next_action"] = "read the exact range metadata before reporting effects; do not run or replay the worker"
        print(json.dumps(result, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
