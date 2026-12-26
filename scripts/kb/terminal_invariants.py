#!/usr/bin/env python3
"""One success gate for managed-run advisory evidence and run-ledger cleanup truth."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from execution_backend import ExecutionBackendError, replay_run_ledger


def terminal_invariant_failures(
    guardian: Mapping[str, Any],
    run_ledger_path: Path,
) -> list[str]:
    """Return every independently provable reason a run is not publishable."""
    failures: list[str] = []
    if guardian.get("schema") != "sulde-managed-advisory-summary-v1":
        failures.append("guardian summary schema is missing or unsupported")
    else:
        if guardian.get("authorizing") is not False or guardian.get("legacy_state_consulted") is not False:
            failures.append("advisory evidence has invalid authority flags")
        if guardian.get("integrity_breaches"):
            failures.append("task control evidence changed; verification is inconclusive")

    execution = guardian.get("execution")
    if not isinstance(execution, Mapping):
        failures.append("execution RunHandle evidence is missing")
        execution = {}
    try:
        projection = replay_run_ledger(run_ledger_path)
    except ExecutionBackendError as error:
        failures.append(f"run ledger cannot be replayed: {error}")
        projection = None
    if projection is None:
        failures.append("run ledger is missing or empty")
    else:
        if not projection.terminal:
            failures.append("run ledger has no terminal cleanup fact")
        if projection.recovery_blocked:
            failures.append("run ledger contains an unresolved crash recovery")
        if not projection.publishable:
            failures.append("run ledger result and quiescence are not publishable")
        if execution.get("run_id") != projection.run_id:
            failures.append("guardian execution run id does not match the ledger")
        if projection.result is not None:
            if execution.get("returncode") != projection.result.get("returncode"):
                failures.append("guardian returncode does not match the ledger")
            if execution.get("stop_reason") != projection.result.get("stop_reason"):
                failures.append("guardian stop reason does not match the ledger")
        if projection.disposed is not None:
            if execution.get("cleanup_quiescent") != projection.disposed.get(
                "quiescent"
            ):
                failures.append("guardian quiescence does not match the ledger")
            if execution.get("cleanup_error_count") != projection.disposed.get(
                "error_count"
            ):
                failures.append("guardian cleanup error count does not match the ledger")
    return failures
