#!/usr/bin/env python3
"""Windows Computer Use completion adapter: native Hook stdin, bounded argv.

Only the configured empty previous-notify chain is supported. Conversation text
is not needed by this completion consumer and is never forwarded or logged.
This script makes no permission decision and never requests a continued turn.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

MAX_INPUT = 8 * 1024 * 1024
MAX_COMMAND = 30000


class NotifyError(ValueError):
    """Expected input, pinned-program or callback failure, without prompt data."""


def completion(raw: bytes) -> dict:
    if len(raw) > MAX_INPUT:
        raise NotifyError("input_too_large")
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise NotifyError("invalid_json") from None
    if not isinstance(value, dict) or value.get("hook_event_name") != "Stop":
        raise NotifyError("expected_stop_event")
    result = {"type": "agent-turn-complete"}
    for source, target in (("session_id", "thread-id"), ("turn_id", "turn-id")):
        text = value.get(source)
        if (not isinstance(text, str) or not 0 < len(text) <= 256
                or any(ord(char) < 32 for char in text)):
            raise NotifyError("invalid_" + source)
        result[target] = text
    cwd = value.get("cwd")
    if not isinstance(cwd, str) or not 0 < len(cwd) <= 4096 or "\x00" in cwd:
        raise NotifyError("invalid_cwd")
    result["cwd"] = cwd
    return result


def dispatch(raw: bytes, program: Path, digest: str, *, timeout: float = 5) -> dict:
    payload = completion(raw)
    if not program.is_absolute():
        raise NotifyError("program_not_absolute")
    try:
        before = program.lstat()
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or getattr(before, "st_file_attributes", 0) & 0x400):
            raise NotifyError("program_not_regular")
        actual = hashlib.sha256(program.read_bytes()).hexdigest()
        after = program.lstat()
    except OSError:
        raise NotifyError("program_unavailable") from None
    identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
    if actual != digest or identity(before) != identity(after):
        raise NotifyError("program_identity_changed")
    command = [str(program), "turn-ended", "--previous-notify", "[]",
               json.dumps(payload, ensure_ascii=True, separators=(",", ":"))]
    units = len(subprocess.list2cmdline(command).encode("utf-16-le")) // 2
    if units >= MAX_COMMAND:
        raise NotifyError("metadata_command_too_large")
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except subprocess.TimeoutExpired:
        raise NotifyError("callback_timeout") from None
    except OSError:
        raise NotifyError("callback_start_failed") from None
    if done.returncode:
        raise NotifyError("callback_exit_" + str(done.returncode))
    return {"session_id": payload["thread-id"], "turn_id": payload["turn-id"],
            "input_bytes": len(raw), "command_utf16_units": units,
            "program_sha256": actual, "callback_returncode": 0}


def receipt(path: Path, value: dict) -> None:
    """Optional last-result observation, never execution or permission authority."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".notify-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            json.dump(value, output, ensure_ascii=True, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args(argv)
    result = {"schema": "windows-computer-use-notify-v1",
              "at": datetime.now(timezone.utc).isoformat()}
    code = 0
    try:
        if sys.stdin is None:
            raise NotifyError("stdin_unavailable")
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        result.update(dispatch(raw, args.program, args.sha256), status="callback_completed")
    except NotifyError as error:
        result.update(status="failed", reason=str(error))
        code = 1
        if sys.stderr is not None:
            print("windows-notify: " + str(error), file=sys.stderr)
    if args.receipt:
        try:
            receipt(args.receipt, result)
        except OSError:
            if sys.stderr is not None:
                print("windows-notify: receipt_unavailable", file=sys.stderr)
    if code == 0 and sys.stdout is not None:
        print("{}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
