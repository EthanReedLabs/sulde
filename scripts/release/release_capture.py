#!/usr/bin/env python3
"""Freeze a Python runner and plan in a new directory, then capture one explicit run.

Adapted from the bounded release capture helpers and the activation-01 recovery.
This records commands; the runner and the existing installers own their effects.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

sys.dont_write_bytecode = True
try:
    from sulde.platform.process import dispose_owned, spawn_owned, stop_owned
except ImportError:
    import importlib.util as _iu
    _spec = _iu.spec_from_file_location("sulde.platform.process", Path(__file__).resolve().parents[2] / "sulde/platform/process.py")
    assert _spec is not None and _spec.loader is not None
    _mod = _iu.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    spawn_owned, stop_owned, dispose_owned = _mod.spawn_owned, _mod.stop_owned, _mod.dispose_owned
SCHEMA = "sulde-release-capture-v1"
TERMINAL_STATUSES = frozenset(("exited", "timed_out", "cancelled", "spawn_failed"))


class CaptureError(RuntimeError):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.report = {"status": "capture_error", "reason": reason, **details}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _directory(path):
    path = Path(path).absolute()
    if path.resolve(strict=True) != path or not path.is_dir():
        raise CaptureError("directory_is_not_canonical", path=str(path))
    return path


def _read(path):
    path = Path(path).absolute()
    if path.resolve(strict=True) != path:
        raise CaptureError("file_is_not_canonical", path=str(path))
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CaptureError("input_is_not_a_regular_file", path=str(path))
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(descriptor)


def _sync_directory(path):
    if os.name == "nt":
        from windows_secure_store import Directory
        with closing(Directory(path)) as directory:
            directory.flush()
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write(path, raw):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(path.parent)


def _output(path):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0), 0o600)
    return os.fdopen(descriptor, "wb")


def prepare(*, root, execution_id, runner, runner_sha256, plan, plan_sha256):
    """Copy only the two pinned inputs; existing attempts are never reused."""
    root = _directory(root)
    if not isinstance(execution_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", execution_id):
        raise CaptureError("invalid_execution_id")
    inputs = {}
    for kind, path, expected in (("runner", runner, runner_sha256), ("plan", plan, plan_sha256)):
        path = Path(path).absolute()
        raw = _read(path)
        if not re.fullmatch(r"[0-9a-f]{64}", str(expected)) or _sha(raw) != expected:
            raise CaptureError("input_digest_differs", input=kind, path=str(path))
        inputs[kind] = (path, raw, expected)
    names = [row[0].name.casefold() for row in inputs.values()]
    if len(set(names)) != 2 or "capture" in names or inputs["runner"][0].suffix != ".py":
        raise CaptureError("input_names_collide_or_runner_is_not_python")
    execution = root / execution_id
    try:
        execution.mkdir(mode=0o700)
        records = execution / "capture"
        records.mkdir(mode=0o700)
        manifest = {"schema": SCHEMA, "execution": str(execution), "prepared_at": _now()}
        for kind, (path, raw, expected) in inputs.items():
            _write(execution / path.name, raw)
            if _read(path) != raw or _read(execution / path.name) != raw:
                raise CaptureError("input_changed_during_copy", input=kind, execution=str(execution))
            manifest[kind] = {"name": path.name, "source": str(path), "sha256": expected}
        _write(records / "prepared.json", _encode(manifest))
        _sync_directory(root)
    except OSError as error:
        raise CaptureError("preparation_io_failed", phase="prepare", execution=str(execution),
                           errno=error.errno, prior_records_retained=True) from error
    return {"status": "prepared", "execution": str(execution),
            "runner_argv": [sys.executable, "-B", str(execution / manifest["runner"]["name"])],
            "plan": str(execution / manifest["plan"]["name"])}


def _prepared(execution):
    execution = _directory(execution)
    records = _directory(execution / "capture")
    raw = _read(records / "prepared.json")
    value = json.loads(raw)
    if (not isinstance(value, dict) or value.get("schema") != SCHEMA
            or value.get("execution") != str(execution)):
        raise CaptureError("prepared_record_differs", execution=str(execution))
    names = []
    for kind in ("runner", "plan"):
        row = value.get(kind)
        if (not isinstance(row, dict) or not isinstance(row.get("name"), str)
                or Path(row["name"]).name != row["name"] or row["name"] in ("", ".", "..")
                or not re.fullmatch(r"[0-9a-f]{64}", str(row.get("sha256")))):
            raise CaptureError("prepared_input_invalid", input=kind)
        names.append(row["name"].casefold())
        if _sha(_read(execution / row["name"])) != row["sha256"]:
            raise CaptureError("prepared_input_changed", input=kind)
    if len(set(names)) != 2 or "capture" in names:
        raise CaptureError("prepared_input_names_collide")
    return execution, records, value, _sha(raw)


def _stop(process):
    return stop_owned(process)


def execute(*, execution, argv, timeout=180, cwd=None):
    """Execute the staged runner once, without interpreting its business arguments."""
    execution, records, prepared, prepared_sha = _prepared(execution)
    cwd = _directory(cwd if cwd is not None else execution)
    if (not isinstance(argv, list) or len(argv) < 3 or len(argv) > 200
            or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in argv)
            or not Path(argv[0]).is_absolute() or Path(argv[0]).resolve(strict=True) != Path(sys.executable).resolve(strict=True)
            or argv[1:3] != ["-B", str(execution / prepared["runner"]["name"])]):
        raise CaptureError("command_must_execute_staged_runner_with_python_B", execution=str(execution))
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise CaptureError("invalid_timeout")
    if any((records / name).exists() for name in ("started.json", "stdout.txt", "stderr.txt", "result.json")):
        raise CaptureError("execution_already_recorded", execution=str(execution),
                           prior_outcome=inspect(execution)["status"])
    started = {"schema": SCHEMA, "argv": argv, "cwd": str(cwd), "started_at": _now(),
               "prepared_sha256": prepared_sha, "timeout_seconds": timeout,
               "child_environment": {"PYTHONDONTWRITEBYTECODE": "1"}}
    observed = {"phase": "record_start", "execution": str(execution), "current_invocation": "not_spawned"}
    clock = time.monotonic()
    try:
        with _output(records / "stdout.txt") as out, _output(records / "stderr.txt") as err:
            _write(records / "started.json", _encode(started))
            observed.update(phase="spawn", current_invocation="outcome_unknown")
            try:
                process = spawn_owned(argv, cwd=cwd,
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, stdout=out, stderr=err,
                    start_new_session=os.name != "nt")
            except OSError as error:
                result = {"status": "spawn_failed", "returncode": None, "exit_code": 126, "errno": error.errno}
            else:
                observed.update(phase="wait", child_pid=process.pid)
                result = None
                try:
                    code = process.wait(timeout=timeout)
                    result = {"status": "exited", "returncode": code,
                              "exit_code": code if code >= 0 else 128 - code}
                except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                    code = _stop(process)
                    cancelled = isinstance(error, KeyboardInterrupt)
                    result = {"status": "cancelled" if cancelled else "timed_out",
                              "returncode": code, "exit_code": 130 if cancelled else 124}
                finally:
                    observed.update(phase="dispose_tree", child_result=result)
                    dispose_owned(process)
            observed.update(phase="persist_result", child_result=result)
            for stream in (out, err):
                stream.flush()
                os.fsync(stream.fileno())
        result.update(schema=SCHEMA, execution=str(execution), finished_at=_now(),
                      seconds=time.monotonic() - clock, prepared_sha256=prepared_sha,
                      started_sha256=_sha(_read(records / "started.json")),
                      stdout_sha256=_sha(_read(records / "stdout.txt")),
                      stderr_sha256=_sha(_read(records / "stderr.txt")))
        _write(records / "result.json", _encode(result))
    except OSError as error:
        raise CaptureError("capture_io_failed", errno=error.errno,
                           prior_records_retained=True, **observed) from error
    return result


def _terminal_result(value):
    required = {"schema", "execution", "status", "returncode", "exit_code", "finished_at", "seconds",
                "prepared_sha256", "started_sha256", "stdout_sha256", "stderr_sha256"}
    if (not isinstance(value, dict) or not required.issubset(value) or value["schema"] != SCHEMA
            or not isinstance(value["status"], str) or value["status"] not in TERMINAL_STATUSES
            or type(value["exit_code"]) is not int or not 0 <= value["exit_code"] <= 255
            or type(value["seconds"]) not in (int, float) or not isinstance(value["finished_at"], str)):
        return False
    try:
        if value["seconds"] < 0 or not math.isfinite(value["seconds"]):
            return False
        finished = datetime.fromisoformat(value["finished_at"])
        if finished.tzinfo is None or finished.utcoffset() is None:
            return False
    except (ValueError, OverflowError):
        return False
    status, code, exit_code = value["status"], value["returncode"], value["exit_code"]
    if status == "spawn_failed":
        return (code is None and exit_code == 126
                and type(value.get("errno")) is int and value["errno"] > 0)
    if type(code) is not int:
        return False
    if status == "exited":
        return exit_code == (code if code >= 0 else 128 - code)
    return exit_code == (124 if status == "timed_out" else 130)


def inspect(execution):
    """Read existing facts; started without a valid result never authorizes replay."""
    execution, records, _value, prepared_sha = _prepared(execution)
    started_path, result_path = records / "started.json", records / "result.json"
    if not started_path.exists():
        incomplete = any((records / name).exists() for name in ("stdout.txt", "stderr.txt", "result.json"))
        return {"status": "capture_incomplete" if incomplete else "prepared", "execution": str(execution)}
    unknown = {"status": "outcome_unknown", "execution": str(execution),
               "recovery": "Read the runner's actual effects and existing recovery records before any new execution."}
    if not result_path.exists():
        return unknown
    try:
        result = json.loads(_read(result_path))
        if not _terminal_result(result):
            return {**unknown, "reason": "capture_result_invalid"}
        if (result.get("execution") != str(execution)
                or result.get("prepared_sha256") != prepared_sha
                or result.get("started_sha256") != _sha(_read(started_path))
                or any(result.get(name + "_sha256") != _sha(_read(records / (name + ".txt")))
                       for name in ("stdout", "stderr"))):
            return {**unknown, "reason": "capture_record_or_output_changed"}
        return result
    except (OSError, ValueError, CaptureError):
        return {**unknown, "reason": "capture_result_unreadable"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    prepare_parser = commands.add_parser("prepare")
    for name in ("root", "execution-id", "runner", "runner-sha256", "plan", "plan-sha256"):
        prepare_parser.add_argument("--" + name, required=True)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("--execution", required=True)
    run_parser.add_argument("--cwd")
    run_parser.add_argument("--timeout", type=float, default=180)
    run_parser.add_argument("argv", nargs=argparse.REMAINDER)
    inspect_parser = commands.add_parser("inspect")
    inspect_parser.add_argument("--execution", required=True)
    args = vars(parser.parse_args(argv))
    action = args.pop("action")
    try:
        if action == "prepare":
            result = prepare(**args)
        elif action == "inspect":
            result = inspect(args["execution"])
        else:
            if args["argv"][:1] == ["--"]:
                args["argv"] = args["argv"][1:]
            result = execute(**args)
    except (CaptureError, OSError, ValueError) as error:
        report = error.report if isinstance(error, CaptureError) else {
            "status": "capture_error", "reason": str(error), "errno": getattr(error, "errno", None)}
        print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    if action == "run" or (action == "inspect" and result["status"] in TERMINAL_STATUSES):
        return result["exit_code"]
    return 0 if result["status"] == "prepared" else 1


if __name__ == "__main__":
    raise SystemExit(main())
