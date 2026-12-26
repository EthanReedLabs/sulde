"""Read-only Windows scheduler authority and reversible reconciliation planning.

An XML snapshot is rollback material, not permission to register or start tasks.
This module deliberately owns no mutation API. Production reconciliation stays
closed until the task runner and parent transaction can consume this contract.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import xml.etree.ElementTree as ET

DESIRED_LABELS = ("Sulde-Codex-Harvest", "Sulde-Daily-Distill", "Sulde-Memory-Embed")
RETIRED_LABELS = frozenset({"Sulde-Claude-Harvest", "Sulde-Claude-Distill", "Sulde-Status-Refresh"})
SCHEMA = "sulde-windows-scheduler-snapshot-v1"
_NAMESPACE = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
_FIELDS = {"name", "path", "enabled", "state", "xml"}
_INVENTORY = r'''
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$rows = @(Get-ScheduledTask -ErrorAction Stop | Where-Object { $_.TaskName -like 'Sulde-*' } | ForEach-Object {
    [ordered]@{
        name = [string]$_.TaskName
        path = [string]$_.TaskPath
        enabled = [bool]$_.Settings.Enabled
        state = [string]$_.State
        xml = [string](Export-ScheduledTask -TaskName $_.TaskName -TaskPath $_.TaskPath -ErrorAction Stop)
        security_descriptor = [string]$service.GetFolder($_.TaskPath).GetTask($_.TaskName).GetSecurityDescriptor(7)
    }
})
ConvertTo-Json -InputObject $rows -Depth 8 -Compress
'''


class SchedulerError(ValueError):
    pass


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                      ensure_ascii=True).encode("utf-8")).hexdigest()


def snapshot(rows: object) -> dict:
    if type(rows) is not list or len(rows) > len(DESIRED_LABELS) + len(RETIRED_LABELS):
        raise SchedulerError("Windows scheduler inventory is malformed or oversized")
    names = set()
    validated = []
    for row in rows:
        if type(row) is not dict or set(row) not in (_FIELDS, _FIELDS | {"security_descriptor"}):
            raise SchedulerError("Windows scheduler task fields are malformed")
        if "security_descriptor" in row and (type(row["security_descriptor"]) is not str
                or not row["security_descriptor"] or len(row["security_descriptor"]) > 65536):
            raise SchedulerError("Windows scheduler security descriptor is invalid")
        name = row["name"]
        if (type(name) is not str or name not in {*DESIRED_LABELS, *RETIRED_LABELS}
                or name in names or row["path"] != "\\"):
            raise SchedulerError("unknown, nested or duplicate Sulde task blocks reconciliation")
        if (type(row["enabled"]) is not bool or row["state"] not in {"Ready", "Disabled", "Running", "Queued"}
                or type(row["xml"]) is not str or len(row["xml"]) > 1024 * 1024):
            raise SchedulerError("Windows scheduler state is malformed")
        raw = row["xml"]
        if "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
            raise SchedulerError("Windows task XML declarations are unsupported")
        try:
            root = ET.fromstring(raw)
        except (ET.ParseError, ValueError) as error:
            raise SchedulerError("Windows task XML is invalid") from error
        enabled = root.findtext(f"{_NAMESPACE}Settings/{_NAMESPACE}Enabled")
        if root.tag != _NAMESPACE + "Task" or enabled not in {"true", "false"}:
            raise SchedulerError("Windows task XML identity or enabled state is missing")
        if (enabled == "true") != row["enabled"]:
            raise SchedulerError("Windows task enabled readback differs from XML")
        names.add(name)
        validated.append(dict(row))
    validated.sort(key=lambda row: row["name"])
    payload = {"schema": SCHEMA, "tasks": validated,
               "disabled_labels": [row["name"] for row in validated if not row["enabled"]]}
    return {**payload, "snapshot_sha256": _digest(payload)}


def validate_snapshot(value: object) -> dict:
    if type(value) is not dict or set(value) != {"schema", "tasks", "disabled_labels", "snapshot_sha256"}:
        raise SchedulerError("Windows scheduler snapshot fields differ")
    checked = snapshot(value["tasks"])
    if checked != value:
        raise SchedulerError("Windows scheduler snapshot digest or metadata differs")
    return checked


def read_inventory(runner) -> dict:
    # An explicit system executable avoids Store aliases and shell profiles.
    system_root = Path(os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or 'C' ':/Windows')
    powershell = system_root / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = runner([str(powershell), "-NoProfile", "-NonInteractive", "-Command", _INVENTORY],
                    check=False, timeout=30)
    if result.returncode != 0:
        raise SchedulerError("cannot read Windows scheduler inventory: " + result.stderr.strip()[-500:])
    if len(result.stdout) > 8 * 1024 * 1024:
        raise SchedulerError("Windows scheduler inventory exceeds bound")
    try:
        rows = json.loads(result.stdout.lstrip("\ufeff"))
    except (ValueError, UnicodeError) as error:
        raise SchedulerError("Windows scheduler inventory is not JSON") from error
    return snapshot(rows)


def verify_prestate(expected: dict, observed: dict) -> None:
    if validate_snapshot(expected) != validate_snapshot(observed):
        raise SchedulerError("Windows scheduler prestate changed; no mutation is authorized")


def reconciliation_plan(before: dict) -> dict:
    before = validate_snapshot(before)
    if any(row["state"] in {"Running", "Queued"} for row in before["tasks"]):
        raise SchedulerError("active Windows scheduler writer blocks the generation switch")
    previous = {row["name"]: row for row in before["tasks"]}
    enabled = [name for name in DESIRED_LABELS if previous.get(name, {}).get("enabled") is True]
    return {
        "schema": "sulde-windows-scheduler-plan-v1",
        "prestate_sha256": before["snapshot_sha256"],
        "desired_labels": list(DESIRED_LABELS),
        "enabled_labels": enabled,
        "disabled_labels": sorted(set(DESIRED_LABELS) - set(enabled)),
        "retire_labels": sorted(set(previous) & RETIRED_LABELS),
        "rollback_snapshot": before,
        "termination_authority": False,
        "new_task_activation_authority": False,
        "mutation_ready": False,
    }
