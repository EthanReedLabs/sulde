"""Codex Hook transport and observations, independent of contract administration."""

from __future__ import annotations

import importlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import traceback


class CodexHookBridgeError(RuntimeError):
    """The configured Hook adapter could not be verified."""


def _load_sibling(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)


def _resolve_codex_hook(event: str, home: Path) -> tuple[Path, Path]:
    contract = _load_sibling("launcher_contract")

    runtime = Path(__file__).resolve().parents[2]
    try:
        return runtime, contract.resolve_codex_hook_adapter(home, runtime, event)
    except contract.LauncherContractError as error:
        raise CodexHookBridgeError(f"Codex hook runtime bridge refused: {error}") from error


_CANONICAL_CODEX_EVENTS = {
    "session-start": "SessionStart",
    "user-prompt-submit": "UserPromptSubmit",
    "pre-tool-use": "PreToolUse",
    "permission-request": "PermissionRequest",
    "post-tool-use": "PostToolUse",
    "stop": "Stop",
}
_VALID_CANONICAL_EVENTS = frozenset(_CANONICAL_CODEX_EVENTS.values())


def _probe_codex_hook(event: str, home: Path) -> int:
    runtime, adapter = _resolve_codex_hook(event, home)
    print(
        json.dumps(
            {
                "healthy": True,
                "event": event,
                "runtime": str(runtime),
                "adapter": str(adapter),
                "platform": "windows" if os.name == "nt" else "posix",
                "python_executable": sys.executable,
                "dont_write_bytecode": bool(sys.dont_write_bytecode),
                "adapter_exists": adapter.is_file(),
                "in_process_observer_supported": (adapter.parent / "_hook_observer.py").is_file(),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def _write_subprocess_bytes(stream_name: str, value: object) -> None:
    if not value:
        return
    stream = getattr(sys, stream_name)
    if isinstance(value, bytes):
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            buffer.write(value)
            buffer.flush()
            return
        value = value.decode("utf-8", errors="replace")
    stream.write(str(value))
    stream.flush()


def _extract_failure_context(raw_payload: bytes) -> tuple[str, str, str]:
    payload_dict: dict[str, object] = {}
    if raw_payload:
        try:
            parsed = json.loads(raw_payload.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                payload_dict = parsed
        except (ValueError, TypeError):
            payload_dict = {}
    session_id = str(
        payload_dict.get("session_id")
        or payload_dict.get("sessionId")
        or os.environ.get("CODEX_THREAD_ID")
        or ""
    )
    workspace = str(payload_dict.get("cwd") or payload_dict.get("workspace_root") or "")
    call_id = str(
        payload_dict.get("tool_use_id")
        or payload_dict.get("toolUseId")
        or payload_dict.get("call_id")
        or payload_dict.get("callId")
        or ""
    )
    return session_id, workspace, call_id


def _report_codex_pre_tool_failure(
    raw_payload: bytes,
    home: Path,
    detail: str,
    *,
    event: str | None = None,
    error_kind: str = "unavailable",
    exit_code: int | None = None,
) -> None:
    print(f"sulde: advisory_unavailable ({detail}); native_authority_unchanged", file=sys.stderr)
    if not event or event not in _VALID_CANONICAL_EVENTS:
        return
    try:
        session_id, workspace, call_id = _extract_failure_context(raw_payload)
        _load_sibling("host_capabilities").record_hook_failure(
            provider="codex",
            hook_event=event,
            stage="bridge",
            error_kind=error_kind or "unavailable",
            session_id=session_id,
            workspace=workspace,
            call_id=call_id,
            exit_code=exit_code,
            home=home,
        )
    except Exception as error:
        print(
            f"sulde: hook_failure_receipt_unavailable ({type(error).__name__}); native_authority_unchanged",
            file=sys.stderr,
        )


def _run_codex_adapter_in_process(
    adapter: Path,
    *,
    environment: dict[str, str],
    input_bytes: bytes,
) -> subprocess.CompletedProcess[bytes]:
    """Execute the sealed adapter without another Python process."""
    old_argv = sys.argv
    old_stdin, old_stdout, old_stderr = sys.stdin, sys.stdout, sys.stderr
    old_path = list(sys.path)
    old_environment = os.environ.copy()
    stdin_bytes = io.BytesIO(input_bytes)
    stdout_bytes = io.BytesIO()
    stderr_bytes = io.BytesIO()
    sys.stdin = io.TextIOWrapper(stdin_bytes, encoding="utf-8", errors="replace")
    sys.stdout = io.TextIOWrapper(stdout_bytes, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(stderr_bytes, encoding="utf-8", errors="replace")
    sys.argv = [str(adapter)]
    sys.path.insert(0, str(adapter.parent))
    os.environ.clear()
    os.environ.update(environment)
    os.environ["SULDE_CODEX_IN_PROCESS_HOOK"] = "1"
    returncode = 0
    try:
        runpy.run_path(str(adapter), run_name="__main__")
    except SystemExit as error:
        returncode = error.code if isinstance(error.code, int) else (0 if error.code is None else 1)
    except BaseException:
        traceback.print_exc(file=sys.stderr)
        returncode = 1
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        stdout = stdout_bytes.getvalue()
        stderr = stderr_bytes.getvalue()
        if environment.get("SULDE_BRIDGE_OWNS_OBSERVATION") == "1":
            try:
                from _hook_observer import observe_adapter
                observe_adapter(adapter, input_bytes, returncode, stdout, stderr)
                sys.stderr.flush()
                stderr = stderr_bytes.getvalue()
            except Exception:
                stderr += b"sulde: hook_observer_delivery_unavailable; action_not_retried\n"
        os.environ.clear()
        os.environ.update(old_environment)
        sys.path[:] = old_path
        sys.argv = old_argv
        sys.stdin, sys.stdout, sys.stderr = old_stdin, old_stdout, old_stderr
    return subprocess.CompletedProcess([sys.executable, str(adapter)], returncode, stdout, stderr)


def _dispatch_codex_hook(event: str, home: Path) -> int:
    """Resolve sealed bytes and pass advice only. No task-state admission chain."""
    sanitize_output = _load_sibling("guardian_advisory").sanitize_output
    canonical_event = _CANONICAL_CODEX_EVENTS.get(event)
    raw = b""
    try:
        runtime, adapter = _resolve_codex_hook(event, home)
        environment = dict(os.environ, SULDE_ACTIVE_RUNTIME_ROOT=str(runtime),
                           SULDE_HOOK_RUNTIME_REBOUND="1", PYTHONDONTWRITEBYTECODE="1")
        if event == "permission-request":
            environment["SULDE_CODEX_HOOK_EVENT"] = "PermissionRequest"
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        raw = stream.read(2 * 1024 * 1024 + 1)
        if isinstance(raw, str):
            raw = raw.encode("utf-8", errors="replace")
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("payload_limit")
        completed = _run_codex_adapter_in_process(adapter, environment=environment, input_bytes=raw)
        _write_subprocess_bytes("stderr", completed.stderr)
        if completed.returncode == 0:
            output = sanitize_output(completed.stdout, _CANONICAL_CODEX_EVENTS[event])
            if output:
                print(output)
        else:
            _report_codex_pre_tool_failure(
                raw,
                home,
                f"adapter exit {completed.returncode}",
                event=canonical_event,
                error_kind="adapter_nonzero_exit",
                exit_code=completed.returncode,
            )
    except Exception as error:
        safe_raw = raw if isinstance(raw, bytes) and len(raw) <= 2 * 1024 * 1024 else b""
        _report_codex_pre_tool_failure(
            safe_raw,
            home,
            type(error).__name__,
            event=canonical_event,
            error_kind=type(error).__name__,
        )
    return 0
