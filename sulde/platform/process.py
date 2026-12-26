"""Owned subprocess trees. No PID/name discovery, permission or task policy."""

from __future__ import annotations

import errno
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time


def _execution_backend():
    existing = sys.modules.get("execution_backend")
    if existing is not None:
        return existing
    from sulde.loader import load_runtime_module

    return load_runtime_module("scripts/kb/execution_backend.py", name="execution_backend")


def _start_spec(value):
    if type(value) is not dict or set(value) != {"argv", "creationflags"}:
        raise ValueError("owned start payload invalid")
    argv, flags = value["argv"], value["creationflags"]
    if (
        type(argv) is not list
        or not argv
        or not argv[0]
        or any(type(item) is not str or "\0" in item for item in argv)
    ):
        raise ValueError("exact Windows argv required")
    # Only console behaviour may cross the gate; never job escape, suspended
    # start or debug/security flags. Current owners use NO_WINDOW/NEW_GROUP.
    if type(flags) is not int or flags < 0 or flags & ~0x08000218:
        raise ValueError("unsupported owned process creation flags")
    return argv, flags


def spawn_owned(command, **options):
    if os.name != "nt":
        return subprocess.Popen(command, **options)
    return _spawn_windows(command, **options)


def _spawn_windows(command, *, startup_timeout=10, **options):
    if (
        type(startup_timeout) not in (int, float)
        or not math.isfinite(startup_timeout)
        or not 0 < startup_timeout <= 30
    ):
        raise ValueError("bounded startup timeout required")
    import msvcrt

    backend = _execution_backend()
    _windows_job_for = backend._windows_job_for
    _close_windows_handle = backend._close_windows_handle

    spec = {
        "argv": [os.fspath(value) for value in command],
        "creationflags": options.get("creationflags", 0),
    }
    argv, _ = _start_spec(spec)
    if len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 >= 32767:
        error = OSError(errno.E2BIG, "Windows command line limit")
        error.winerror = 206
        raise error
    payload = json.dumps(spec, ensure_ascii=True).encode("ascii")
    if len(payload) > 262144:
        raise ValueError("owned command payload exceeds bound")
    if options.get("close_fds") is False:
        raise ValueError("owned process requires explicit handle inheritance")
    read_fd, write_fd = os.pipe()
    process, job, writer = None, None, None
    sent, errors = threading.Event(), []
    try:
        handle = msvcrt.get_osfhandle(read_fd)
        original = options.get("startupinfo")
        startup = subprocess.STARTUPINFO(
            **(
                {
                    name: getattr(original, name)
                    for name in ("dwFlags", "hStdInput", "hStdOutput", "hStdError", "wShowWindow")
                }
                if original is not None
                else {}
            )
        )
        startup.lpAttributeList = dict(getattr(original, "lpAttributeList", None) or {})
        startup.lpAttributeList["handle_list"] = [
            *startup.lpAttributeList.get("handle_list", []),
            handle,
        ]
        options.update(startupinfo=startup, close_fds=True)
        os.set_handle_inheritable(handle, True)
        try:
            bootstrap = getattr(sys, "_base_executable", None) or sys.executable
            process = subprocess.Popen(
                [bootstrap, "-I", "-S", "-B", str(Path(__file__).absolute()), "--owned-gate", str(handle)],
                **options,
            )
        finally:
            os.set_handle_inheritable(handle, False)
        os.close(read_fd)
        read_fd = -1
        job = _windows_job_for(process)
        if job is None:
            raise OSError(
                errno.ENOTSUP,
                "Windows process job could not be assigned before target start",
            )
        sender_fd, write_fd = write_fd, -1

        def deliver():
            try:
                view = memoryview(payload)
                while view:
                    count = os.write(sender_fd, view)
                    if count <= 0:
                        raise OSError(errno.EPIPE, "owned process start was not delivered")
                    view = view[count:]
            except BaseException as error:
                errors.append(error)
            finally:
                os.close(sender_fd)
                sent.set()

        writer = threading.Thread(target=deliver, daemon=True)
        try:
            writer.start()
        except BaseException:
            os.close(sender_fd)
            writer = None
            raise
        if not sent.wait(startup_timeout):
            raise OSError(errno.ETIMEDOUT, "owned process startup delivery timed out")
        writer.join(timeout=1)
        if writer.is_alive():
            raise OSError(errno.EIO, "owned startup sender cleanup unconfirmed")
        if errors:
            raise errors[0]
        process._sulde_windows_job = job
        process._sulde_job_owned = True
        job = None
        return process
    except BaseException:
        if job is not None:
            _close_windows_handle(job)
        if process is not None:
            process.kill()
            process.wait(timeout=5)
        if writer is not None and not sent.wait(5):
            raise OSError(errno.EIO, "owned startup sender cleanup unconfirmed")
        if writer is not None:
            writer.join(timeout=1)
            if writer.is_alive():
                raise OSError(errno.EIO, "owned startup sender cleanup unconfirmed")
        raise
    finally:
        if read_fd >= 0:
            os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def take_windows_job(process):
    """Transfer this object's job to an existing RunHandle; never find by PID."""
    if getattr(process, "_sulde_job_owned", False) is not True:
        return None
    job = getattr(process, "_sulde_windows_job", None)
    process._sulde_windows_job = None
    return job


def finish_windows_job(job, *, timeout=5):
    import ctypes as C
    from ctypes import wintypes as W

    _close_windows_handle = _execution_backend()._close_windows_handle

    class Accounting(C.Structure):
        _fields_ = [
            (name, C.c_longlong) for name in ("user", "kernel", "period_user", "period_kernel")
        ] + [
            (name, W.DWORD) for name in ("faults", "total", "active", "terminated")
        ]

    kernel = C.WinDLL("kernel32", use_last_error=True)
    query, terminate = kernel.QueryInformationJobObject, kernel.TerminateJobObject
    query.argtypes, query.restype = [W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p], W.BOOL
    terminate.argtypes, terminate.restype = [W.HANDLE, W.UINT], W.BOOL
    deadline, requested = time.monotonic() + timeout, False
    try:
        while True:
            accounting = Accounting()
            if not query(W.HANDLE(job), 1, C.byref(accounting), C.sizeof(accounting), None):
                raise C.WinError(C.get_last_error())
            if accounting.active == 0:
                return
            if not requested:
                if not terminate(W.HANDLE(job), 1):
                    raise C.WinError(C.get_last_error())
                requested = True
            if time.monotonic() >= deadline:
                raise OSError(errno.ETIMEDOUT, "owned process tree did not become quiescent")
            time.sleep(0.01)
    finally:
        if not _close_windows_handle(job):
            raise OSError(errno.EIO, "owned job close unconfirmed")


def dispose_owned(process):
    job = take_windows_job(process)
    if job is not None:
        finish_windows_job(job)
        process.wait(timeout=5)


def stop_owned(process):
    if getattr(process, "_sulde_job_owned", False) is True:
        dispose_owned(process)
        return process.wait(timeout=5)
    if os.name == "nt":
        raise OSError(errno.ENOTSUP, "Windows process has no owned tree")
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return process.wait(timeout=5)


def _child(handle):
    import msvcrt

    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(262145)
    if len(raw) > 262144:
        raise ValueError("owned start payload exceeds bound")
    argv, flags = _start_spec(json.loads(raw))
    with subprocess.Popen(argv, stdin=0, stdout=1, stderr=2, creationflags=flags) as process:
        return process.wait()


if __name__ == "__main__":
    if os.name != "nt" or len(sys.argv) != 3 or sys.argv[1] != "--owned-gate":
        raise SystemExit("explicit Windows owned-start handle required")
    raise SystemExit(_child(int(sys.argv[2])))
