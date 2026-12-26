#!/usr/bin/env python3
"""Short-lived scheduled observer with bounded logs; never deletes old evidence."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import selectors
import stat
import subprocess
import sys
import time
import uuid

from file_lock import lock_exclusive_nonblocking
from pipe_readiness import pipe_read_selector
from process_lifecycle import spawn_owned, stop_owned, dispose_owned
from experience_maintenance import read_object, write_object


class LogFailure(OSError):
    def __init__(self, stage, error=None):
        super().__init__(stage)
        self.stage = stage
        self.error_type = type(error).__name__ if error else None


class Writer:
    """The only owner of the append fd; children inherit pipe ends only.

    Rotation closes our fd before rename/open. Existing external handles keep
    referring to the archived inode; this runner never supplies one to children.
    A failed reopen leaves the archive intact and stops this run's log writes.
    Archive exhaustion also stops writes; retention never unlinks old files.
    """
    def __init__(self, path, *, max_bytes=1024 * 1024, max_age=86400, max_archives=8):
        self.path = Path(path)
        self.max_bytes, self.max_age, self.max_archives = max_bytes, max_age, max_archives
        self.fd, self.rotations, self.written = -1, 0, 0
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise LogFailure("unsafe_log_path")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as error:
            raise LogFailure("log_open_failed", error) from error
        self._open()

    def _open(self):
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
            metadata = os.fstat(self.fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise LogFailure("unsafe_log_file")
            self.size, self.created = metadata.st_size, self._age(metadata)
        except OSError as error:
            self.close()
            if isinstance(error, LogFailure):
                raise
            raise LogFailure("log_open_failed", error) from error

    def _age(self, metadata):
        """Persist segment age across scheduled processes; mtime is last write."""
        path = self.path.with_name(self.path.name + ".age.json")
        try:
            try:
                state = read_object(path, maximum=512)
            except FileNotFoundError:
                state = None
            if state is not None:
                if (set(state) != {"schema", "device", "inode", "created"}
                        or state["schema"] != "sulde-observer-log-age-v1"
                        or type(state["device"]) is not int or type(state["inode"]) is not int
                        or type(state["created"]) not in (int, float)
                        or not math.isfinite(state["created"])):
                    raise ValueError("invalid log age metadata")
                if (state["device"], state["inode"]) == (metadata.st_dev, metadata.st_ino):
                    return state["created"]
            # New empty segments start now. Existing untracked data gets a
            # conservative initial age, persisted before any subsequent append.
            created = time.time() if not metadata.st_size else min(time.time(), metadata.st_mtime)
            write_object(path, {"schema": "sulde-observer-log-age-v1", "device": metadata.st_dev,
                                "inode": metadata.st_ino, "created": created})
            return created
        except (OSError, ValueError) as error:
            raise LogFailure("log_age_state_unavailable", error) from error

    def rotate(self):
        count, inspected = 0, 0
        with os.scandir(self.path.parent) as entries:
            for entry in entries:
                inspected += 1
                if inspected > 4096:
                    raise LogFailure("log_inventory_limit")
                if entry.name.startswith(self.path.name + ".") and entry.name.endswith(".log"):
                    count += 1
                    if count >= self.max_archives:
                        raise LogFailure("retention_budget_exceeded")
        previous = os.fstat(self.fd)
        try:
            os.fsync(self.fd)
            self.close()
            current = self.path.stat(follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (previous.st_dev, previous.st_ino):
                raise LogFailure("log_identity_changed")
            suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex
            os.rename(self.path, self.path.with_name(self.path.name + "." + suffix + ".log"))
        except OSError as error:
            if isinstance(error, LogFailure):
                raise
            raise LogFailure("log_rename_failed", error) from error
        self._open()
        self.rotations += 1

    def write(self, data):
        while data:
            if self.size and (self.size >= self.max_bytes or time.time() - self.created >= self.max_age):
                self.rotate()
            part = data[:max(1, self.max_bytes - self.size)]
            try:
                count = os.write(self.fd, part)
                if count <= 0:
                    raise OSError("empty log write")
            except OSError as error:
                raise LogFailure("log_write_failed", error) from error
            self.size += count
            self.written += count
            data = data[count:]

    def close(self):
        if self.fd >= 0:
            descriptor, self.fd = self.fd, -1
            os.close(descriptor)


def run(command, *, log, max_bytes=1024 * 1024, max_age=86400, max_archives=8,
        max_output_bytes=65536, timeout=45, capture_log=True):
    """Capture bounded chunks, keep child status, and always release owned pipes."""
    if (not command or any(type(n) is not int or n <= 0 for n in
            (max_bytes, max_age, max_archives, max_output_bytes))
            or not 0 < timeout <= 300):
        raise ValueError("positive log limits and bounded timeout required")
    result = {"status": "ready", "child_returncode": None, "observed_bytes": 0,
              "written_bytes": 0, "discarded_bytes": 0, "rotations": 0, "diagnostics": [],
              "deletion_performed": False, "business_replayed": False}
    writer, process = None, None
    selector = pipe_read_selector()
    try:
        # Logging failure does not prevent the already-authorized consumer.
        try:
            if capture_log:
                writer = Writer(log, max_bytes=max_bytes, max_age=max_age, max_archives=max_archives)
        except LogFailure as error:
            result["diagnostics"].append({"stage": error.stage, "error_type": error.error_type})
        process = spawn_owned(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=os.name != "nt", env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        for stream in (process.stdout, process.stderr):
            selector.register(stream, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout
        while selector.get_map():
            if time.monotonic() >= deadline:
                result["diagnostics"].append({"stage": "child_timeout", "error_type": None})
                stop_owned(process)
                result["timed_out"] = True
                break
            for key, _ in selector.select(min(.1, max(0, deadline - time.monotonic()))):
                data = os.read(key.fd, 8192)
                if not data:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                    continue
                before = result["observed_bytes"]
                result["observed_bytes"] += len(data)
                retained = data[:max(0, max_output_bytes - before)]
                if writer is not None and retained:
                    previous_written = writer.written
                    try:
                        writer.write(retained)
                    except LogFailure as error:
                        result["diagnostics"].append({"stage": error.stage, "error_type": error.error_type})
                        result["written_bytes"] += writer.written - previous_written
                        result["rotations"] = writer.rotations
                        writer.close()
                        writer = None
                    else:
                        result["written_bytes"] += len(retained)
                        result["rotations"] = writer.rotations
        if process.poll() is None:
            try:
                process.wait(timeout=max(.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                result["diagnostics"].append({"stage": "child_timeout", "error_type": None})
                stop_owned(process)
                result["timed_out"] = True
        result["child_returncode"] = process.returncode
    except OSError as error:
        result["diagnostics"].append({"stage": "child_io_failed" if process else "child_spawn_failed",
                                      "error_type": type(error).__name__})
    finally:
        if process is not None:
            if process.poll() is None:
                stop_owned(process)
            elif os.name != "nt":
                # Reap descendants still in this owned process group too.
                stop_owned(process)
            dispose_owned(process)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        selector.close()
        if writer is not None:
            writer.close()
    result["discarded_bytes"] = result["observed_bytes"] - result["written_bytes"]
    if result["diagnostics"] or result["discarded_bytes"] or result["child_returncode"]:
        result["status"] = "degraded"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--max-bytes", type=int, default=1024 * 1024)
    parser.add_argument("--max-age", type=int, default=86400)
    parser.add_argument("--max-archives", type=int, default=8)
    parser.add_argument("--max-output-bytes", type=int, default=65536)
    parser.add_argument("--timeout", type=float, default=45)
    parser.add_argument("--legacy-log", type=Path, help="read-only dry-run metadata; never moved or deleted")
    parser.add_argument("--result-file", type=Path, help="optional bounded last-run observation beside the owned log")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    legacy = None
    if args.legacy_log:
        try:
            info = args.legacy_log.stat(follow_symlinks=False)
            legacy = {"present": True, "bytes": info.st_size, "action": "preserve_in_place"}
        except FileNotFoundError:
            legacy = {"present": False, "action": "none"}
        except OSError as error:
            legacy = {"present": None, "action": "preserve_in_place", "reason": type(error).__name__}
    if args.dry_run:
        result = {"status": "dry_run", "new_log": "separate_writer_owned_destination",
                  "legacy": legacy, "deletion_performed": False, "child_started": False}
    else:
        # This lock serializes only the new destination's writer. It cannot
        # become a prerequisite for business work or ordinary Hook execution.
        lock, setup_problem = None, None
        try:
            if args.log.parent.is_symlink() or (args.legacy_log and args.log.resolve() == args.legacy_log.resolve()):
                raise OSError("unsafe or legacy log destination")
            args.log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(args.log.with_suffix(args.log.suffix + ".lock"),
                         os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            lock = os.fdopen(fd, "r+b")
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise OSError("unsafe log writer lock")
            lock_exclusive_nonblocking(lock)
        except (OSError, ValueError) as error:
            setup_problem = {"stage": "log_lock_unavailable", "error_type": type(error).__name__}
        try:
            result = run(command, log=args.log, max_bytes=args.max_bytes, max_age=args.max_age,
                         max_archives=args.max_archives, max_output_bytes=args.max_output_bytes, timeout=args.timeout,
                         capture_log=setup_problem is None)
            result["legacy"] = legacy
            if setup_problem:
                result["diagnostics"].append(setup_problem)
                result["status"] = "degraded"
        except ValueError as error:
            result = {"status": "degraded", "diagnostics": [{"stage": "runner_arguments_invalid", "error_type": type(error).__name__}],
                      "child_returncode": None, "deletion_performed": False}
        finally:
            if lock is not None:
                lock.close()
    if not args.dry_run and args.result_file:
        try:
            if (args.result_file.parent != args.log.parent or args.log.parent.is_symlink()
                    or args.result_file.suffix != ".json"
                    or args.result_file == args.log):
                raise ValueError("result must be a JSON snapshot beside the owned log")
            snapshot = {"schema": "sulde-observer-run-v1", "run_id": uuid.uuid4().hex,
                        "completed_at": datetime.now(timezone.utc).isoformat(), **result}
            if len(json.dumps(snapshot).encode("utf-8")) > 16384:
                raise ValueError("result snapshot exceeds bound")
            write_object(args.result_file, snapshot)
        except (OSError, ValueError) as error:
            result.setdefault("diagnostics", []).append({"stage": "result_snapshot_unavailable",
                                                        "error_type": type(error).__name__})
            result["status"] = "degraded"
    print(json.dumps(result, sort_keys=True))
    code = result.get("child_returncode")
    return (128 - code if code < 0 else code) if code else int(result["status"] == "degraded")


if __name__ == "__main__":
    raise SystemExit(main())
