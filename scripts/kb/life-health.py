#!/usr/bin/env python3
"""Inspect independent problems; explicit aggregation and local verification."""
import argparse
import json
from pathlib import Path
import sqlite3
from life_health import (
    advance_watermark, aggregate, observer, problem_status,
    queue_plan, sync_preflight, transport_summary, verify_problem,
)
from sulde_paths import kb_home


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=kb_home())
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--status", action="store_true")
    actions.add_argument("--aggregate", action="store_true")
    actions.add_argument("--queue-plan", action="store_true")
    actions.add_argument("--sync-preflight", action="store_true")
    actions.add_argument("--advance-watermark", action="store_true")
    actions.add_argument("--verify", metavar="FINGERPRINT")
    parser.add_argument("--include-historical", action="store_true")
    parser.add_argument("--watermark-at")
    parser.add_argument("--watermark-reason", default="operator_historical_baseline")
    parser.add_argument("--repair-commit")
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.verify:
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not args.repair_commit or not args.source_root:
            parser.error("verification requires repair commit and source root")
        result = verify_problem(args.home, args.verify, command=command, repair_commit=args.repair_commit, source_root=args.source_root)
    elif args.advance_watermark:
        try:
            result = advance_watermark(args.home, at=args.watermark_at, reason=args.watermark_reason)
        except (OSError, sqlite3.Error, ValueError) as error:
            result = {"status": "unavailable", "reason": type(error).__name__, "execution_authority": False}
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 1
    elif args.aggregate:
        try:
            result = aggregate(args.home, details=False)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
            # A failed consumer is not successful empty collection. Retained
            # queue/archive facts remain available for the next scheduled run.
            result = {"status": "unavailable", "observer_status": "unavailable",
                      "reason": type(error).__name__, "business_replayed": False}
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return int(result.get("observer_status") == "unavailable" or result.get("status") == "unavailable")
    elif args.status:
        result = problem_status(args.home, include_historical=args.include_historical)
        recorder = observer()
        result["transport"] = transport_summary(recorder.read_rows(args.home), recorder.CAPACITY)
    else:
        action = queue_plan if args.queue_plan else sync_preflight
        result = action(args.home)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
