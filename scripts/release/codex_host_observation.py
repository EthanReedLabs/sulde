"""Read-only identity of the managed daemon, separate from a fresh CLI probe.

This is an observation at the release boundary, never a new executable selector,
authority source or ordinary-task gate. A PID file alone is not a live identity.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess


def observe(codex_home: Path, tested_cli: dict, *, run=subprocess.run) -> dict:
    result = {"status": "unobserved", "live_hook_acceptance": "unobserved",
              "scope": "managed-daemon-only", "tested_cli": dict(tested_cli)}
    try:
        pid_file = codex_home / "app-server-daemon/daemon.pid"
        with pid_file.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("daemon identity file exceeds observation bound")
        identity = json.loads(raw)
        pid = identity.get("pid")
        if type(pid) is not int or pid <= 0:
            raise ValueError("invalid daemon PID")
        started = identity.get("processStartTime")
        if not isinstance(started, str) or len(started.split()) != 5:
            raise ValueError("daemon process start time is unavailable")
        started = " ".join(started.split())

        def process():
            found = run(["ps", "-p", str(pid), "-ww", "-o", "pid=,lstart=,command="],
                        capture_output=True, text=True, timeout=5, check=False)
            if found.returncode or not found.stdout.strip():
                raise ValueError("daemon process is unavailable")
            fields = found.stdout.strip().split(None, 6)
            if len(fields) != 7 or fields[0] != str(pid):
                raise ValueError("daemon process identity is ambiguous")
            if " ".join(fields[1:6]) != started:
                raise ValueError("daemon PID file belongs to another process lifetime")
            return fields[6]

        command = process()
        executable, separator, args = command.partition(" app-server ")
        if not separator or "--managed-daemon" not in args.split():
            raise ValueError("PID does not identify the managed app-server")
        path = Path(executable)
        releases = (codex_home / "packages/app-server-daemon/releases").resolve()
        if (not path.is_absolute() or path.name != "codex" or not path.is_file()
                or path.resolve(strict=True) != path or not path.is_relative_to(releases)):
            raise ValueError("managed daemon executable cannot be bound")
        before = path.stat()
        sha = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                sha.update(block)
        version = run([str(path), "--version"], capture_output=True, text=True,
                      timeout=5, check=False)
        if version.returncode or not version.stdout.strip().startswith("codex-cli "):
            raise ValueError("managed daemon version could not be read")
        after = path.stat()
        if (process() != command or pid_file.read_bytes() != raw
                or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
            raise ValueError("managed daemon changed during observation")
        result.update(status="identity_observed", pid=pid, process_start_time=started, executable=str(path),
                      executable_sha256=sha.hexdigest(), version=version.stdout.strip(),
                      matches_tested_cli=(str(path) == tested_cli.get("executable")
                          and sha.hexdigest() == tested_cli.get("executable_sha256")),
                      reason="process identity does not prove this session's Hook execution")
    except (OSError, ValueError, AttributeError, RuntimeError, subprocess.SubprocessError) as error:
        # Do not expose arbitrary command output or silently substitute PATH/current.
        result["reason"] = str(error) if isinstance(error, ValueError) else type(error).__name__
    return result
