#!/usr/bin/env python3
"""Run and verify an approved Sulde L3 task through a selected host provider."""

from __future__ import annotations

import argparse, hashlib, importlib, importlib.util, json, os, re, shlex, signal, stat, subprocess, sys, tempfile, threading, time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from types import SimpleNamespace
from typing import Any, Iterator

# This entrypoint imports installed sibling modules before it can verify the
# digest-bound native authority. Disable bytecode first so merely loading the
# verifier cannot mutate the sealed runtime and then fail its own tree check.
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

_KB_MODULE_DIRECTORY = str(Path(__file__).resolve().parent)
if _KB_MODULE_DIRECTORY not in sys.path:
    sys.path.insert(0, _KB_MODULE_DIRECTORY)
import prompt_compiler, stream_verdict

if os.name == "nt":
    import windows_agent_output as _windows_output
    import windows_agent_control as _windows_control

from codex_cli_contract import (
    NATIVE_AUTHORITY_SPEC_VERSION, AUDITED_CODEX_VERSION, CodexCliContractError,
    bound_codex_executable, canonical_codex_help_observation,
    codex_probe_environment, codex_probe_spec, successful_version_identity,
)
from audit_cursor import AuditCursorError, cursor_digest, load_cursor, save_cursor, scan_increment

from execution_backend import (
    ExecutionBackend,
    ExecutionBackendError,
    RunHandle,
    RunResult,
    recover_incomplete_run,
    replay_run_ledger,
)
from file_lock import lock_exclusive_nonblocking, unlock
from command_template import split_command_template
from managed_advisory import AdvisorySession
from provider_events import (
    extract_brief_summary,
    normalize_hook_event,
    normalize_provider_events,
)
from runtime_provider import (
    AGENT_PROVIDER_ENV,
    ProviderError,
    resolve_managed_run_provider,
    task_command,
)
from launch_description import (
    LaunchDescriptionError,
    LaunchPreflightError,
    build_launch_description,
    command_digest_for,
    launch_description_artifact,
    launch_description_identity,
    parse_launch_description_artifact,
    preflight_failure_evidence,
    preflight_launch_description,
)
from dispatch_registry import (
    DispatchConflictError,
    DispatchRegistryError,
    derive_request_id,
    lookup as lookup_dispatch_request,
    lookup_retry_op,
    open_request,
    open_retry,
    record_closed as record_dispatch_closed,
    record_launched as record_dispatch_launched,
)
import dispatch_registry
from run_concurrency import (
    RunConcurrencyError,
    acquire_run_slot,
    max_concurrent_runs,
)
import prediction_feedback
from execution_method import execution_method_prompt
from execution_backend import append_run_ledger_event
from usage_ledger import (
    UsageLedgerError,
    scan_usage_incremental,
    write_usage_report,
)
from terminal_invariants import terminal_invariant_failures


STATE_DIRECTORY = ".codex-agent"  # Stable artifact protocol; provider-neutral since WP36.
SKIP_DIRECTORIES = {
    STATE_DIRECTORY,
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
}
REPORT_CONTRACT_VERSION = "sulde-worker-report-v1"
REPORT_DIAGNOSTIC_SCHEMA = "sulde-worker-diagnostic-v1"
REPORT_SUPERSESSION_SCHEMA = "sulde-worker-diagnostic-supersession-v1"
REPORT_EVIDENCE_SOURCE_STRENGTH = {
    "worker": 1,
    "nested_host": 1,
    "coordinator": 2,
    "system": 3,
}
REPORT_CONTRACT = {
    "schema": REPORT_CONTRACT_VERSION,
    "headings": (
        "结果",
        "过程",
        "遇到的问题",
        "解决方式",
        "遗留风险与建议",
    ),
    "conditional_heading": "沉淀候选",
    "evidence_schema": (
        "✅ <说明>：`<实际命令>`，exit 0；<可观察结果>；candidate_sha256=<sha256>；"
        "execution_binding_sha256=<sha256>；environment_sha256=<sha256>；"
        "command_sha256=<sha256>；count=<整数>"
    ),
    "coordinator_evidence_fields": (
        "contract_schema",
        "headings",
        "checks",
        "command",
        "exit_code",
        "observable_result",
        "candidate_sha256",
        "execution_binding_sha256",
        "environment_sha256",
        "command_sha256",
        "count",
    ),
}
ARTIFACT_SUFFIXES = (
    "last.md",
    "events.jsonl",
    "stderr.log",
    "status",
    "baseline",
    "guardian.json",
    "run.jsonl",
    "events.cursor.json",
    "heartbeat.json",
    "heartbeat.jsonl",
    "preflight.json",
    "launch-preflight.json",
    "usage.json",
    "usage-cursor.json",
    # Note: launch.json and {slug}.dispatch.jsonl are deliberately NOT
    # archived — the current launch description must survive into the
    # pre-start drift check, and dispatch segments must span rounds.
)

_MAX_CONTROL_BYTES = 2 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GIT_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
TASK_V1_SCHEMA = "sulde-guardian-program-task-v1"
TASK_V1_FIELDS = frozenset(
    {
        "schema",
        "task_id",
        "title",
        "owner",
        "capability_tier",
        "base_commit",
        "depends_on",
        "supersedes",
        "owned_paths",
        "requirements",
        "acceptance",
        "evidence_gates",
    }
)
TASK_V1_EVIDENCE_GATES = frozenset(
    {"implemented", "task_verified", "integrated", "system_verified"}
)
EXECUTION_BINDING_SCHEMA = "sulde-guardian-execution-binding-v1"
EXECUTION_BINDING_ARTIFACT_SCHEMA = (
    "sulde-guardian-execution-binding-artifact-v1"
)
EXECUTION_BINDING_FIELDS = frozenset(
    {
        "schema",
        "task_definition_sha256",
        "brief",
        "worktree",
        "git_common_dir",
        "task_id",
        "base_commit",
        "owned_paths",
        "path_schema",
    }
)

# The shared Codex CLI contract is an audited production dependency, not a
# provider selector. In particular, PATH and SULDE_CODEX_EXE are data-only in
# a managed production run. Test fixtures continue to use SULDE_TEST_MODE, but
# can never satisfy the installed-artifact gate below.
NATIVE_AUTHORITY_SCHEMA = "sulde-installed-native-runtime-authority-v1"
PERMISSION_PROFILE_SPEC_VERSION = 4
DEPLOYMENT_GENERATION_SCHEMA = "sulde-installed-deployment-generation-v1"
DEPLOYMENT_GENERATION_NAME = "deployment-generation.json"
CODEX_INITIALIZE_MAX_ATTEMPTS = 3
DIAGNOSTIC_STREAM_TARGETS = frozenset(
    {"/dev/stdout", "/dev/stderr", "/dev/fd/1", "/dev/fd/2"}
)


class AgentRuntimeError(RuntimeError):
    """A controlled task-runner or verification failure."""


class CodexPreflightError(AgentRuntimeError):
    """A bounded preflight failure with every initialize attempt attached."""

    def __init__(self, message: str, attempts: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.initialize_attempts = [dict(row) for row in attempts]


class CodexGitLayoutError(AgentRuntimeError):
    """The repository layout cannot be represented by the Codex profile."""


def atomic_write(path: Path, content: str) -> None:
    if os.name == "nt":
        atomic_write_bytes(path, content.encode("utf-8"))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        parent_descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent_descriptor)
        finally:
            os.close(parent_descriptor)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def atomic_write_bytes(path: Path, content: bytes) -> None:
    """Atomically persist opaque control evidence without a text decode."""
    if os.name == "nt":
        import windows_secure_store as store
        parent = store.ensure_private_directory(path.parent)
        try:
            parent.publish(path.name, content, replace=True)
        finally:
            parent.close()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        parent_descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent_descriptor)
        finally:
            os.close(parent_descriptor)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _canonical_provider_final_bytes(value: Any) -> bytes:
    """Encode provider final text into the one accepted report byte shape."""
    if type(value) is not str:
        raise AgentRuntimeError("provider final message must be an exact string")
    try:
        raw = value.encode("utf-8", "strict")
    except UnicodeError as error:
        raise AgentRuntimeError("provider final message is not strict UTF-8") from error
    if raw.endswith(b"\r") or raw.endswith(b"\r\n"):
        raise AgentRuntimeError("provider final message has a CR terminal")
    if raw.endswith(b"\n\n"):
        raise AgentRuntimeError("provider final message has multiple terminal LFs")
    return raw if raw.endswith(b"\n") else raw + b"\n"


def _durable_worker_report_relative_path(owned_paths: Any) -> str:
    """Select exactly one canonical durable report from verified task scope."""
    if type(owned_paths) is not list:
        raise AgentRuntimeError("task owned_paths are unavailable for report authority")
    candidates: list[str] = []
    for value in owned_paths:
        if type(value) is not str:
            raise AgentRuntimeError("task owned_paths contain a non-string report path")
        canonical = _canonical_owned_path(value)
        if (
            canonical.startswith(
                (
                    "guardian-r2-program/reports/",
                    "guardian-program/reports/",
                    "life-program/reports/",
                )
            )
            and canonical.endswith(".md")
            and not canonical.endswith("/**")
        ):
            candidates.append(canonical)
    if len(candidates) != 1:
        raise AgentRuntimeError(
            "task must own exactly one supported program durable report"
        )
    return candidates[0]


def _read_relative_regular_file(
    root: Path,
    relative: str,
    *,
    label: str,
    snapshot: dict[str, Any] | None = None,
    pinned_descriptors: list[Any] | None = None,
) -> bytes:
    """Read a bounded repo-relative regular file without following symlinks."""
    canonical = _canonical_owned_path(relative)
    if canonical.endswith("/**"):
        raise AgentRuntimeError(f"{label} must identify one regular file")
    if os.name == "nt":
        try:
            return _windows_output.read_regular(root, canonical, maximum=_MAX_CONTROL_BYTES,
                                                snapshot=snapshot, pins=pinned_descriptors)
        except (OSError, ValueError) as error:
            raise AgentRuntimeError(f"{label} native report rejected: {error}") from error
    try:
        root_path = _lexical_absolute(root).resolve(strict=True)
    except OSError as error:
        raise AgentRuntimeError(f"{label} root cannot be resolved") from error
    parent_paths = [
        root_path.joinpath(*Path(canonical).parts[:index])
        for index in range(len(Path(canonical).parts))
    ]
    before_parents = [(path, _directory_identity(path)) for path in parent_paths]
    directory_descriptor = -1
    file_descriptor = -1
    try:
        root_metadata = root_path.lstat()
        if not stat.S_ISDIR(root_metadata.st_mode) or stat.S_ISLNK(root_metadata.st_mode):
            raise AgentRuntimeError(f"{label} root is not a real directory")
        directory_descriptor = os.open(
            root_path,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        opened_root = os.fstat(directory_descriptor)
        if (opened_root.st_dev, opened_root.st_ino) != (
            root_metadata.st_dev,
            root_metadata.st_ino,
        ):
            raise AgentRuntimeError(f"{label} root changed before open")
        if pinned_descriptors is not None:
            pinned_descriptors.append(os.dup(directory_descriptor))
        parts = Path(canonical).parts
        for part in parts[:-1]:
            next_descriptor = os.open(
                part,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory_descriptor,
            )
            os.close(directory_descriptor)
            directory_descriptor = next_descriptor
            if pinned_descriptors is not None:
                pinned_descriptors.append(os.dup(directory_descriptor))
        file_descriptor = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_descriptor,
        )
        if pinned_descriptors is not None:
            pinned_descriptors.append(os.dup(file_descriptor))
        before = os.fstat(file_descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise AgentRuntimeError(f"{label} is not a single-link regular file")
        if before.st_size > _MAX_CONTROL_BYTES:
            raise AgentRuntimeError(f"{label} exceeds the fixed byte-size bound")
        chunks: list[bytes] = []
        remaining = before.st_size
        while remaining:
            chunk = os.read(file_descriptor, min(remaining, 64 * 1024))
            if not chunk:
                raise AgentRuntimeError(f"{label} changed while being read")
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        after = os.fstat(file_descriptor)
        if (
            (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            )
            != (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            or len(raw) != before.st_size
        ):
            raise AgentRuntimeError(f"{label} changed while being read")
        linked_after = os.stat(
            parts[-1],
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
        if (linked_after.st_dev, linked_after.st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            raise AgentRuntimeError(f"{label} pathname changed while being read")
        after_parents = [
            (path, _directory_identity(path)) for path in parent_paths
        ]
        if before_parents != after_parents:
            raise AgentRuntimeError(
                f"{label} parent chain changed while being read"
            )
        if snapshot is not None:
            snapshot.update(
                identity=(tuple(before_parents), before.st_dev, before.st_ino,
                          before.st_mode, before.st_nlink),
                version=(before.st_size, before.st_mtime_ns, before.st_ctime_ns),
            )
        return raw
    except AgentRuntimeError:
        raise
    except OSError as error:
        raise AgentRuntimeError(f"{label} cannot be opened without symlink traversal") from error
    finally:
        if file_descriptor >= 0:
            os.close(file_descriptor)
        if directory_descriptor >= 0:
            os.close(directory_descriptor)


def _read_codex_output_last_message(root: Path, report: Path) -> str:
    """Read Codex's final-message file as the production output authority."""
    try:
        root_path = _lexical_absolute(root).resolve(strict=True)
        state_path = (root_path / STATE_DIRECTORY).resolve(strict=True)
        report_parent = _lexical_absolute(report).parent.resolve(strict=True)
    except OSError as error:
        raise AgentRuntimeError(
            "Codex output-last-message parent cannot be resolved"
        ) from error
    if (
        report_parent != state_path
        or report.name in {"", ".", ".."}
    ):
        raise AgentRuntimeError(
            "Codex output-last-message path is not a direct state child"
        )
    raw = _read_relative_regular_file(
        state_path,
        report.name,
        label="Codex output-last-message",
    )
    try:
        message = raw.decode("utf-8", "strict")
    except UnicodeDecodeError as error:
        raise AgentRuntimeError(
            "Codex output-last-message is not strict UTF-8"
        ) from error
    if not message:
        raise AgentRuntimeError("Codex output-last-message is empty")
    return message


def _settle_provider_result(
    handle: RunHandle,
    *,
    provider: str,
    test_mode: bool,
    root: Path,
    report: Path,
    observed_status: str,
    returncode: int,
    streamed_final_message: str,
    events: Path | None = None,
) -> tuple[Any, str]:
    """Select production Codex output authority immediately before settle."""
    final_message = streamed_final_message
    adapter_valid = True
    if provider == "adapter:cli-jsonl-v1":
        stream = getattr(handle, "adapter_stream", None)
        if stream is None:
            adapter_valid = False
            handle.adapter_result = {"protocol_valid": False, "failure": "stream_missing"}
        else:
            handle.adapter_result = stream.finish(root=root, report=report, returncode=returncode)
            adapter_valid = handle.adapter_result["protocol_valid"]
            final_message = handle.adapter_result["message"]
    if observed_status not in {"paused", "awaiting_human", "timeout"} and ((provider == "claude" and not test_mode and events is not None) or provider == "agy"):
        verdict = stream_verdict.verify_provider_stream_json(provider, events, exit_code=returncode)
        adapter_valid = adapter_valid and bool(verdict["ok"])
        if provider == "agy" and verdict["ok"] and not final_message and verdict.get("final_text"):
            final_message = str(verdict["final_text"])
    if provider == "codex" and not test_mode:
        if observed_status in {"paused", "awaiting_human", "timeout"}:
            final_message = ""
        else:
            final_message = _canonical_provider_final_bytes(
                _read_codex_output_last_message(root, report)
            ).decode("utf-8", "strict")
    result = handle.settle(
        stop_reason=("error" if not adapter_valid and observed_status not in {"paused", "awaiting_human", "timeout"}
                     else normalized_stop_reason(observed_status, returncode)),
        output=final_message,
    )
    return result, final_message


def _read_durable_worker_report(root: Path, owned_paths: Any) -> tuple[Path, bytes]:
    relative = _durable_worker_report_relative_path(owned_paths)
    raw = _read_relative_regular_file(root, relative, label="durable worker report")
    return root / relative, raw


def _persist_canonical_worker_report(root: Path, path: Path, canonical: bytes) -> bytes:
    if os.name == "nt":
        try:
            return _windows_output.publish_canonical(root, path, canonical, maximum=_MAX_CONTROL_BYTES)
        except (OSError, ValueError) as error:
            raise AgentRuntimeError(f"canonical worker report native publication failed: {error}") from error
    root_path = _lexical_absolute(root).resolve(strict=True)
    state_path = (root_path / STATE_DIRECTORY).resolve(strict=True)
    if _lexical_absolute(path).parent.resolve(strict=True) != state_path:
        raise AgentRuntimeError(
            "canonical worker report is not a direct state child"
        )
    root_descriptor = -1
    state_descriptor = -1
    temporary_descriptor = -1
    temporary_name = f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    temporary_exists = False
    try:
        root_before = root_path.lstat()
        root_descriptor = os.open(
            root_path,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        root_opened = os.fstat(root_descriptor)
        if (root_opened.st_dev, root_opened.st_ino) != (
            root_before.st_dev,
            root_before.st_ino,
        ):
            raise AgentRuntimeError(
                "canonical worker report root changed before open"
            )
        state_linked = os.stat(
            STATE_DIRECTORY,
            dir_fd=root_descriptor,
            follow_symlinks=False,
        )
        state_descriptor = os.open(
            STATE_DIRECTORY,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_descriptor,
        )
        state_opened = os.fstat(state_descriptor)
        if (state_opened.st_dev, state_opened.st_ino) != (
            state_linked.st_dev,
            state_linked.st_ino,
        ):
            raise AgentRuntimeError(
                "canonical worker report parent changed before open"
            )
        def validate_parent_path() -> None:
            root_after = root_path.lstat()
            state_after = os.stat(
                STATE_DIRECTORY,
                dir_fd=root_descriptor,
                follow_symlinks=False,
            )
            if (
                (root_after.st_dev, root_after.st_ino)
                != (root_opened.st_dev, root_opened.st_ino)
                or (state_after.st_dev, state_after.st_ino)
                != (state_opened.st_dev, state_opened.st_ino)
            ):
                raise AgentRuntimeError(
                    "canonical worker report parent chain changed"
                )
        validate_parent_path()
        temporary_descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=state_descriptor,
        )
        temporary_exists = True
        offset = 0
        while offset < len(canonical):
            written = os.write(temporary_descriptor, canonical[offset:])
            if written <= 0:
                raise AgentRuntimeError(
                    "canonical worker report temporary write became short"
                )
            offset += written
        os.fsync(temporary_descriptor)
        temporary_metadata = os.fstat(temporary_descriptor)
        validate_parent_path()
        os.rename(
            temporary_name,
            path.name,
            src_dir_fd=state_descriptor,
            dst_dir_fd=state_descriptor,
        )
        temporary_exists = False
        os.fsync(state_descriptor)
        linked = os.stat(
            path.name,
            dir_fd=state_descriptor,
            follow_symlinks=False,
        )
        if (linked.st_dev, linked.st_ino) != (
            temporary_metadata.st_dev,
            temporary_metadata.st_ino,
        ):
            raise AgentRuntimeError(
                "canonical worker report was replaced after rename"
            )
        os.close(temporary_descriptor)
        temporary_descriptor = os.open(
            path.name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=state_descriptor,
        )
        opened = os.fstat(temporary_descriptor)
        if (opened.st_dev, opened.st_ino) != (
            temporary_metadata.st_dev,
            temporary_metadata.st_ino,
        ):
            raise AgentRuntimeError(
                "canonical worker report was replaced before readback"
            )
        chunks: list[bytes] = []
        remaining = opened.st_size
        while remaining:
            block = os.read(temporary_descriptor, min(remaining, 64 * 1024))
            if not block:
                raise AgentRuntimeError(
                    "canonical worker report readback became short"
                )
            chunks.append(block)
            remaining -= len(block)
        rebound = b"".join(chunks)
        validate_parent_path()
        final_metadata = os.fstat(temporary_descriptor)
        if (
            final_metadata.st_size != opened.st_size
            or final_metadata.st_mtime_ns != opened.st_mtime_ns
            or final_metadata.st_ctime_ns != opened.st_ctime_ns
        ):
            raise AgentRuntimeError(
                "canonical worker report changed during readback"
            )
        if rebound != canonical:
            raise AgentRuntimeError(
                "canonical worker report drifted after descriptor-relative write"
            )
        return rebound
    except OSError as error:
        raise AgentRuntimeError(
            "canonical worker report cannot be written safely"
        ) from error
    finally:
        if temporary_descriptor >= 0:
            os.close(temporary_descriptor)
        if temporary_exists and state_descriptor >= 0:
            try:
                os.unlink(temporary_name, dir_fd=state_descriptor)
            except OSError:
                pass
        if state_descriptor >= 0:
            os.close(state_descriptor)
        if root_descriptor >= 0:
            os.close(root_descriptor)



def _close_canonical_worker_report_authority(
    root: Path,
    owned_paths: Any,
    provider_final_text: Any,
    last_path: Path,
) -> bytes:
    canonical = _canonical_provider_final_bytes(provider_final_text)
    relative = _durable_worker_report_relative_path(owned_paths)
    # Only final closure gets this visibility allowance. Never retry an unsafe
    # read, change file identity, or rewrite the durable authority to match.
    # Keep the original inodes alive across sleeps, preventing inode reuse
    # from disguising a replacement as the same authority.
    pins: list[Any] = []
    try:
        deadline = time.monotonic() + 0.2
        identity = None
        matched_snapshot = None
        for attempt in range(11):
            snapshot: dict[str, Any] = {}
            durable = _read_relative_regular_file(
                root, relative, label="durable worker report", snapshot=snapshot,
                pinned_descriptors=pins if identity is None else None,
            )
            if identity is None:
                identity = snapshot["identity"]
            elif snapshot["identity"] != identity:
                raise AgentRuntimeError("durable worker report changed identity during closure")
            if time.monotonic() > deadline:
                raise AgentRuntimeError(
                    "durable worker report does not equal stable canonical provider final bytes"
                )
            if matched_snapshot is not None:
                if durable != canonical or snapshot != matched_snapshot:
                    raise AgentRuntimeError("durable worker report changed during closure")
                break
            if durable == canonical:
                matched_snapshot = snapshot
            remaining = deadline - time.monotonic()
            if attempt == 10 or remaining <= 0:
                raise AgentRuntimeError(
                    "durable worker report does not equal stable canonical provider final bytes"
                )
            time.sleep(min(0.02, remaining))
        rebound = _persist_canonical_worker_report(root, last_path, canonical)
        if rebound != canonical:
            raise AgentRuntimeError("canonical report authorities diverged")
        final_snapshot: dict[str, Any] = {}
        durable_after = _read_relative_regular_file(
            root, relative, label="durable worker report", snapshot=final_snapshot,
        )
        if durable_after != canonical or final_snapshot != matched_snapshot:
            raise AgentRuntimeError("durable worker report changed during closure")
        return canonical
    finally:
        for descriptor in pins:
            if isinstance(descriptor, int):
                os.close(descriptor)
            else:
                descriptor.close()


HEARTBEAT_SCHEMA = "sulde-managed-phase-heartbeat-v1"
HEARTBEAT_FIELDS = frozenset(
    {
        "schema",
        "run_id",
        "phase_sequence",
        "phase",
        "reason",
        "observed_monotonic_ns",
        "age_ns",
        "expires_after_ns",
        "expires_monotonic_ns",
        "expired",
        "default_action",
        "terminal",
    }
)
HEARTBEAT_DEFAULT_ACTIONS = frozenset(
    {"observe", "interrupt_and_fail_closed", "none"}
)


def validate_phase_heartbeat_rows(
    rows: Any,
    *,
    now_monotonic_ns: int | None = None,
    require_live: bool = False,
) -> dict[str, Any]:
    """Validate monotonic heartbeat history and project current age/expiry."""
    if type(rows) is not list or not rows:
        raise AgentRuntimeError("phase heartbeat history is empty")
    previous_sequence = 0
    previous_monotonic = -1
    normalized: list[dict[str, Any]] = []
    for row in rows:
        if type(row) is not dict or set(row) != HEARTBEAT_FIELDS:
            raise AgentRuntimeError("phase heartbeat fields are invalid")
        sequence = row["phase_sequence"]
        observed = row["observed_monotonic_ns"]
        if type(sequence) is not int or sequence != previous_sequence + 1:
            raise AgentRuntimeError("phase heartbeat sequence repeated or regressed")
        if type(observed) is not int or observed <= previous_monotonic:
            raise AgentRuntimeError("phase heartbeat monotonic time repeated or regressed")
        if (
            row["schema"] != HEARTBEAT_SCHEMA
            or type(row["run_id"]) is not str
            or not row["run_id"]
            or type(row["phase"]) is not str
            or not row["phase"]
            or type(row["reason"]) is not str
            or type(row["terminal"]) is not bool
            or type(row["expired"]) is not bool
            or row["age_ns"] != 0
            or row["expired"] is not False
            or row["default_action"] not in HEARTBEAT_DEFAULT_ACTIONS
        ):
            raise AgentRuntimeError("phase heartbeat value is invalid")
        expires_after = row["expires_after_ns"]
        expires_at = row["expires_monotonic_ns"]
        if row["terminal"]:
            if (
                expires_after is not None
                or expires_at is not None
                or row["default_action"] != "none"
            ):
                raise AgentRuntimeError("terminal phase heartbeat must not expire")
        elif (
            type(expires_after) is not int
            or expires_after <= 0
            or type(expires_at) is not int
            or expires_at != observed + expires_after
            or row["default_action"] == "none"
        ):
            raise AgentRuntimeError("live phase heartbeat expiry is invalid")
        previous_sequence = sequence
        previous_monotonic = observed
        normalized.append(dict(row))
    current = normalized[-1]
    now = time.monotonic_ns() if now_monotonic_ns is None else now_monotonic_ns
    if type(now) is not int or now < current["observed_monotonic_ns"]:
        raise AgentRuntimeError("phase heartbeat age clock regressed")
    current["age_ns"] = now - current["observed_monotonic_ns"]
    current["expired"] = bool(
        not current["terminal"]
        and now >= int(current["expires_monotonic_ns"])
    )
    if require_live and current["expired"]:
        raise AgentRuntimeError(
            "phase heartbeat expired; apply recorded default action "
            + current["default_action"]
        )
    return current


def _task_conclusion_for_run(
    state: Path,
    slug: str,
    run_id: str,
) -> tuple[str | None, int | None]:
    """R2-01: find one run's authoritative TASK conclusion, if it exists.

    The task conclusion is the final status line the original process wrote
    (report verdict, integrity, and provider result already folded in) —
    never the provider process exit code alone.  A missing, damaged, or
    not-yet-settled conclusion returns (None, None): callers must reconcile
    instead of recomputing success from a returncode.
    """
    candidates = [
        state / f"{slug}.status",
        *sorted(state.glob(f"{slug}.round*.status")),
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not re.search(
            rf"(?:^|\s)run={re.escape(run_id)}(?:\s|$)", text
        ):
            continue
        matched = re.search(r"(?:^|\n)status=(\S+) rc=(-?\d+)", text)
        if matched is None:
            # The original run's status row is damaged: do not guess.
            return None, None
        return matched.group(1), int(matched.group(2))
    return None, None


def _append_duplicate_receipt(status_path: Path, line: str) -> None:
    """Append one duplicate-replay receipt without touching original facts."""
    receipt_path = status_path.with_name(status_path.name + ".duplicate-replay.log")
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    with receipt_path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _replay_dispatch_result(
    state: Path,
    slug: str,
    segment: dict[str, Any],
    *,
    provider: str,
    report: Path,
    status_path: Path,
    engineering_mapping: str | None = None,
    engineering_task_id: str | None = None,
) -> int:
    """Replay one closed attempt's original authoritative result.

    R2-01: provider process exit, report verdict, and permission/effect
    verification are distinct facts; the replayed conclusion is the original
    task status exactly as settled — a failed task is never rewritten into a
    success and an unresolved conclusion is reconciled, never fabricated.
    """
    run_id = segment.get("run_id")
    task_status = segment.get("task_status")
    task_returncode = segment.get("task_returncode")
    if task_status is None and run_id:
        task_status, task_returncode = _task_conclusion_for_run(
            state, slug, run_id
        )
    if task_status in (None, "", "running") or task_returncode is None:
        # Unresolved: reconcile without touching the original facts.
        receipt = (
            f"conclusion=unresolved run={run_id} provider={provider}\n"
        )
        _append_duplicate_receipt(status_path, receipt)
        print(
            f"SULDE AGENT DONE slug={slug} provider={provider} "
            f"status=awaiting_human rc=2 duplicate_of_run={run_id} "
            "(task conclusion unresolved; reconciliation required, "
            "no relaunch, no synthesized success)"
        )
        return 1
    exit_code = 0 if task_status == "success" else 1
    # R3-05: the original status file (with its `run=<id>` provenance) is
    # NEVER overwritten by a replay — the duplicate receipt goes to a
    # separate append-only log so repeated replays keep resolving the
    # original conclusion.
    receipt = (
        f"conclusion={task_status} rc={task_returncode} "
        f"duplicate_of_run={run_id} provider={provider}\n"
    )
    _append_duplicate_receipt(status_path, receipt)
    print(
        f"SULDE AGENT DONE slug={slug} provider={provider} "
        f"status={task_status} rc={task_returncode} "
        f"duplicate_of_run={run_id} (original task conclusion replayed; "
        "no new launch)"
    )
    _display_engineering_closeout(state.parent, engineering_mapping, engineering_task_id)
    return exit_code


def _display_engineering_closeout(root: Path, mapping: str | None, task_id: str | None) -> None:
    if not mapping:
        return
    try:
        from engineering_entry import managed_observation
        observation = managed_observation(root, mapping, task_id=task_id)
        print("SULDE ENGINEERING " + json.dumps(observation, ensure_ascii=False, sort_keys=True))
    except Exception as error:
        # Optional observation must never change a settled business result.
        try:
            print("SULDE ENGINEERING degraded=" + type(error).__name__, file=sys.stderr)
        except OSError:
            pass


def _generation_switch_fence_refusal(kb_home: Path, *, run_generation: str):
    """R3 followup 2: delegate to the shared admission-fence protocol."""
    from generation_fence import fence_refusal

    return fence_refusal(kb_home, run_generation=run_generation)


from managed_advisory import bounded_observation


@bounded_observation("terminal retrospective", fallback={
    "status": "degraded", "execution_authorized": False,
    "task_status_changed": False, "reason_code": "observation_unavailable",
})
def _record_terminal_retrospective(
    state: Path, *, slug: str, root: Path, task_id: str,
    guardian: AdvisorySession | None, run_ledger_path: Path, status_path: Path,
    status: str, report_passed: bool,
    summary: dict[str, Any] | None = None, test_mode: bool = False,
) -> dict[str, Any]:
    """Observe resolved task facts, never make an execution/verification decision."""
    observation: dict[str, Any] = {
        "status": "degraded", "execution_authorized": False,
        "task_status_changed": False,
    }
    try:
        from experience_maintenance import record_run_retrospective
        from sulde_paths import kb_home

        if not run_ledger_path.is_file():
            observation.update(status="non_run", reason_code="no_launched_run")
        else:
            projection = replay_run_ledger(run_ledger_path)
            result = projection.result
            if not projection.started:
                observation.update(status="non_run", reason_code="no_launched_run")
            elif result is None or guardian is None:
                observation["reason_code"] = "terminal_facts_unavailable"
            else:
                facts = summary if summary is not None else guardian.summary()
                counts = [facts[key] for key in (
                    "open_events", "pending_verifications", "effect_unknown",
                    "interventions_open", "approvals_open", "corrections_open",
                )]
                if any(type(count) is not int or count < 0 for count in counts):
                    raise ValueError("invalid terminal counts")
                issue_view = facts.get("task_issues") or {}
                issue_finding = (issue_view.get("status") == "unavailable"
                    or issue_view.get("coverage") == "partial"
                    or (bool(issue_view.get("issues")) and issue_view.get("review_coverage") != "current")
                    or (type(issue_view.get("unresolved")) is int and issue_view["unresolved"] > 0))
                # Test-mode providers never write the production experience home,
                # even when a legacy fixture forgot to isolate its environment.
                home = state / "test-kb-home" if test_mode else kb_home()
                observation = record_run_retrospective(
                    home, task_id=task_id, run_id=projection.run_id,
                    project_id=str(root), session_id=str(guardian.session_id),
                    task_instance_id=str(guardian.contract["task_epoch"]),
                    occurred_at=result.get("at"), status=status,
                    returncode=result["returncode"],
                    stop_reason=result["stop_reason"], report_passed=report_passed,
                    quiescent=bool(projection.disposed and projection.disposed.get("quiescent") is True),
                    findings_count=facts["findings"] + int(issue_finding), open_effects=sum(counts),
                    evidence_sha256={
                        "terminal": hashlib.sha256(json.dumps(
                            result, sort_keys=True, separators=(",", ":")
                        ).encode("utf-8")).hexdigest(),
                        "summary": hashlib.sha256(status_path.read_bytes()).hexdigest(),
                    },
                )
                if issue_finding:
                    observation["task_issue_observation"] = "unresolved_or_incomplete"
    except Exception as error:
        # Observation failure must not replace an already resolved task outcome.
        # Keep exception type only; messages can contain secrets/private paths.
        observation["reason_code"] = "retrospective_" + type(error).__name__
    try:
        atomic_write(state / f"{slug}.retrospective.json", json.dumps(
            observation, sort_keys=True, ensure_ascii=False
        ) + "\n")
    except (OSError, ValueError, UnicodeError) as error:
        observation = {**observation, "status": "degraded",
                       "reason_code": "receipt_" + type(error).__name__}
    try:
        print("SULDE AGENT RETROSPECTIVE: " + json.dumps(observation, sort_keys=True))
    except (OSError, ValueError) as error:
        observation = {**observation, "status": "degraded",
                       "reason_code": "observation_output_" + type(error).__name__}
    return observation


@bounded_observation("usage projection")
def _record_usage_report(
    state: Path,
    events_path: Path,
    *,
    provider: str,
    run_id: str,
    slug: str,
    intent_id: str | None,
    session_id: str | None,
    capture: dict[str, Any] | None = None,
    recovered_stop: str | None = None,
) -> dict[str, Any] | None:
    """C4/R1-05: project one run's usage report from the durable stream.

    Cursor, prefix digest, stream identity, and the accumulated report are
    persisted atomically (``{slug}.usage-cursor.json``); repeated scans
    consume only the appended tail but re-hash the consumed prefix, so
    truncation and rewrites fail closed instead of fabricating numbers.  A
    usage projection failure is a reporting gap, never an authorization or
    execution fault: the run's terminal state is unaffected.
    """
    if not events_path.is_file():
        return None
    try:
        if recovered_stop is not None:
            capture = {"state": "incomplete", "reason": "recovered_capture_unavailable"}
            try:
                previous = json.loads(_read_relative_regular_file(
                    state, f"{slug}.usage.json", label="previous usage capture"))
                if (isinstance(previous, dict) and previous.get("schema") == "sulde-usage-report-v1"
                        and previous.get("run_id") == run_id and previous.get("provider") == provider
                        and isinstance(previous.get("capture"), dict)):
                    capture = dict(previous["capture"])
            except (AgentRuntimeError, OSError, UnicodeError, ValueError):
                pass  # Missing/corrupt observation is a gap, never a new run gate.
            if recovered_stop in {"timeout", "policy_paused", "aborted"}:
                capture["local_stop"] = recovered_stop
        report, _cursor = scan_usage_incremental(
            events_path,
            state / f"{slug}.usage-cursor.json",
            provider=provider,
            run_id=run_id,
            slug=slug,
            intent_id=intent_id,
            session_id=session_id,
        )
        # The cursor preserves exactly the observed provider facts. Capture
        # completeness is a host observation, not another provider usage fact.
        if capture is not None:
            report = {**report, "capture": dict(capture),
                      "metrics": {key: dict(value) for key, value in report["metrics"].items()}}
            if capture.get("state") != "complete" or capture.get("local_stop"):
                if report["state"] != "unknown":
                    report["state"] = "lower_bound"
                for metric in report["metrics"].values():
                    if metric["state"] == "complete":
                        metric["state"] = "lower_bound"
        report["coverage_reason"] = (
            "capture_incomplete" if capture is not None and capture.get("state") != "complete"
            else "no_recognized_usage" if report["state"] == "unknown"
            else "interrupted_usage_floor" if capture is not None and capture.get("local_stop")
            else "partial_usage" if report["state"] == "lower_bound"
            else "cumulative_usage_observed"
        )
        write_usage_report(report, state / f"{slug}.usage.json")
        return report
    except (UsageLedgerError, OSError, UnicodeError) as error:
        print(
            f"SULDE USAGE: report unavailable; task result is unaffected: {error}",
            file=sys.stderr,
        )
        return None


def _refuse_stale_phase_heartbeat(
    current_path: Path,
    *,
    expected_run_id: str,
) -> None:
    """Fail closed when an unarchived heartbeat from another run is current.

    A stale non-terminal heartbeat would otherwise be silently overwritten by
    the new run's first publish, hiding the fact that some other attempt
    still considered itself live.
    """
    if not current_path.is_file():
        return
    try:
        last_row = json.loads(current_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise AgentRuntimeError(
            f"stale phase heartbeat file is unreadable; refusing to overwrite: {error}"
        ) from error
    if not isinstance(last_row, dict):
        raise AgentRuntimeError(
            "stale phase heartbeat file has no row; refusing to overwrite"
        )
    if last_row.get("run_id") == expected_run_id:
        return
    if last_row.get("terminal") is True:
        return
    raise AgentRuntimeError(
        "a non-terminal phase heartbeat from run "
        f"{last_row.get('run_id')} remains current; refusing to start "
        f"run {expected_run_id} over it"
    )


class PhaseHeartbeat:
    """Durably publish observable phases using only the monotonic clock."""

    def __init__(self, current_path: Path, history_path: Path, *, run_id: str) -> None:
        self.current_path = current_path
        self.history_path = history_path
        self.run_id = run_id
        self.sequence = 0
        self.last_monotonic_ns = -1
        self.terminal = False
        self.rows: list[dict[str, Any]] = []

    def publish(
        self,
        phase: str,
        *,
        expires_after_seconds: int = 5,
        default_action: str = "interrupt_and_fail_closed",
        reason: str = "",
        terminal: bool = False,
    ) -> dict[str, Any]:
        if self.terminal:
            raise AgentRuntimeError("phase heartbeat is already terminal")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", phase):
            raise AgentRuntimeError("phase heartbeat name is invalid")
        observed = time.monotonic_ns()
        if observed <= self.last_monotonic_ns:
            observed = self.last_monotonic_ns + 1
        self.sequence += 1
        expires_after_ns = None if terminal else expires_after_seconds * 1_000_000_000
        row = {
            "schema": HEARTBEAT_SCHEMA,
            "run_id": self.run_id,
            "phase_sequence": self.sequence,
            "phase": phase,
            "reason": str(reason)[:256],
            "observed_monotonic_ns": observed,
            "age_ns": 0,
            "expires_after_ns": expires_after_ns,
            "expires_monotonic_ns": (
                None if terminal else observed + int(expires_after_ns)
            ),
            "expired": False,
            "default_action": "none" if terminal else default_action,
            "terminal": terminal,
        }
        validate_phase_heartbeat_rows(
            [*self.rows, row], now_monotonic_ns=observed
        )
        encoded = json.dumps(
            row, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ) + "\n"
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        from guardian_advisory import write_regular_text
        write_regular_text(self.history_path, encoded, append=True)
        atomic_write(self.current_path, encoded)
        self.last_monotonic_ns = observed
        self.terminal = terminal
        self.rows.append(row)
        return row


class AdvisoryHeartbeat(PhaseHeartbeat):
    """A broken heartbeat is an observation gap, never an execution condition."""

    def __init__(self, *args, warn, **kwargs):
        super().__init__(*args, **kwargs)
        self.warn = warn
        self.unavailable = False
        from managed_advisory import ObservationWorker
        self.worker = ObservationWorker(warn, label="heartbeat")

    def publish(self, *args, **kwargs):
        self.worker.submit(lambda: self._publish(*args, **kwargs))

    def flush(self):
        return self.worker.close()

    def _publish(self, *args, **kwargs):
        if self.unavailable:
            return None
        kwargs["default_action"] = "observe"
        previous_sequence = self.sequence
        try:
            return super().publish(*args, **kwargs)
        except Exception as error:
            self.sequence = previous_sequence
            self.unavailable = True
            self.warn("heartbeat unavailable: " + type(error).__name__)
            return None


def validate_slug(slug: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", slug):
        raise AgentRuntimeError(f"invalid slug: {slug}")


def validated_root(path: Path) -> Path:
    lexical = _lexical_absolute(path)
    if lexical.is_symlink():
        raise AgentRuntimeError(f"worktree must not be a symlink: {lexical}")
    root = lexical.resolve()
    if not root.is_dir():
        raise AgentRuntimeError(f"worktree is not a directory: {root}")
    return root


def state_directory(root: Path) -> Path:
    if os.name == "nt":
        try:
            return _windows_control.state_directory(root)
        except (OSError, ValueError) as error:
            raise AgentRuntimeError("native state directory rejected: " + str(error)) from error
    state = root / STATE_DIRECTORY
    if state.is_symlink():
        raise AgentRuntimeError(f"state directory must not be a symlink: {state}")
    created = not state.exists()
    state.mkdir(mode=0o700, parents=False, exist_ok=True)
    if state.resolve() != root / STATE_DIRECTORY:
        raise AgentRuntimeError(f"state directory escaped worktree: {state}")
    metadata = state.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or (hasattr(os, "getuid") and metadata.st_uid != os.getuid())
        or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        raise AgentRuntimeError(f"state directory owner or mode is unsafe: {state}")
    if created:
        parent_descriptor = os.open(root, os.O_RDONLY)
        try:
            os.fsync(parent_descriptor)
        finally:
            os.close(parent_descriptor)
    return state


def _lexical_absolute(path: Path, *, base: Path | None = None) -> Path:
    expanded = path.expanduser()
    if not expanded.is_absolute():
        expanded = (base or Path.cwd()) / expanded
    return Path(os.path.abspath(expanded))


def _parent_chain(path: Path) -> list[Path]:
    chain: list[Path] = []
    current = path
    while True:
        chain.append(current)
        if current.parent == current:
            break
        current = current.parent
    return list(reversed(chain))


def _directory_identity(path: Path) -> tuple[int, int, int, int]:
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise AgentRuntimeError(f"control parent is not a real directory: {path}")
    return (
        metadata.st_dev,
        metadata.st_ino,
        getattr(metadata, "st_uid", -1),
        stat.S_IMODE(metadata.st_mode),
    )


def safe_control_read(
    path: Path,
    *,
    allowed_parent: Path,
    expected_sha256: str | None,
    local_static_copy: bool,
) -> tuple[bytes, str, Path]:
    """Read one direct-child control through a bound, no-follow parent dirfd."""
    if os.name == "nt":
        try:
            return _windows_control.read_control(path, allowed_parent=allowed_parent,
                expected_sha256=expected_sha256, static=local_static_copy, maximum=_MAX_CONTROL_BYTES)
        except (OSError, ValueError) as error:
            raise AgentRuntimeError("native control read rejected: " + str(error)) from error
    candidate = _lexical_absolute(path)
    parent = _lexical_absolute(allowed_parent).resolve()
    try:
        candidate_parent = candidate.parent.resolve(strict=True)
    except OSError as error:
        raise AgentRuntimeError("control parent cannot be resolved") from error
    if candidate_parent != parent or candidate.name in {"", ".", ".."}:
        raise AgentRuntimeError(
            f"control must be a direct child of {parent}: {candidate}"
        )
    candidate = parent / candidate.name
    if expected_sha256 is not None and _SHA256_RE.fullmatch(expected_sha256) is None:
        raise AgentRuntimeError("control SHA-256 binding is invalid")
    chain = _parent_chain(parent)
    before_parents = [(item, _directory_identity(item)) for item in chain]
    parent_descriptor = -1
    descriptor = -1
    try:
        parent_metadata = parent.lstat()
        if (
            hasattr(os, "getuid")
            and parent_metadata.st_uid != os.getuid()
        ) or stat.S_IMODE(parent_metadata.st_mode) & 0o022:
            raise AgentRuntimeError("control parent owner or mode is unsafe")
        parent_descriptor = os.open(
            parent,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        opened_parent = os.fstat(parent_descriptor)
        if (opened_parent.st_dev, opened_parent.st_ino) != (
            parent_metadata.st_dev,
            parent_metadata.st_ino,
        ):
            raise AgentRuntimeError("control parent changed before open")
        metadata = os.stat(
            candidate.name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
            raise AgentRuntimeError("control is not a regular file")
        if metadata.st_nlink != 1:
            raise AgentRuntimeError("control hardlink count must be one")
        if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
            raise AgentRuntimeError("control owner does not match the runtime user")
        mode = stat.S_IMODE(metadata.st_mode)
        if local_static_copy:
            if mode != 0o400:
                raise AgentRuntimeError("worktree-local control mode must be 0400")
        elif mode & 0o022:
            raise AgentRuntimeError("external control must not be group/other writable")
        if metadata.st_size <= 0 or metadata.st_size > _MAX_CONTROL_BYTES:
            raise AgentRuntimeError("control size is empty or exceeds the safety bound")
        descriptor = os.open(
            candidate.name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_descriptor,
        )
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino)
        ):
            raise AgentRuntimeError("control inode changed before open")
        payload = bytearray()
        remaining = opened.st_size
        while remaining:
            block = os.read(descriptor, min(1024 * 1024, remaining))
            if not block:
                raise AgentRuntimeError("control became short while reading")
            payload.extend(block)
            remaining -= len(block)
        closed = os.fstat(descriptor)
        if (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        ) != (
            closed.st_dev,
            closed.st_ino,
            closed.st_size,
            closed.st_mtime_ns,
            closed.st_ctime_ns,
        ):
            raise AgentRuntimeError("control changed while it was read")
        final_parent = os.fstat(parent_descriptor)
        if (final_parent.st_dev, final_parent.st_ino) != (
            opened_parent.st_dev,
            opened_parent.st_ino,
        ):
            raise AgentRuntimeError("control parent changed while it was read")
    except OSError as error:
        raise AgentRuntimeError(
            f"control cannot be read safely: {type(error).__name__}"
        ) from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if parent_descriptor >= 0:
            os.close(parent_descriptor)
    after_parents = [(item, _directory_identity(item)) for item in chain]
    if before_parents != after_parents:
        raise AgentRuntimeError("control parent chain changed while it was read")
    digest = hashlib.sha256(payload).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise AgentRuntimeError("control SHA-256 binding mismatch")
    return bytes(payload), digest, candidate


def install_static_control(
    state: Path,
    target_name: str,
    payload: bytes,
    *,
    source: Path,
) -> Path:
    """Materialize a 0400 control copy without consuming an existing one."""
    if os.name == "nt":
        try:
            return _windows_control.install_static(state, target_name, payload, maximum=_MAX_CONTROL_BYTES)
        except (OSError, ValueError) as error:
            raise AgentRuntimeError("native static control rejected: " + str(error)) from error
    target = state / target_name
    if source == target:
        return target
    if os.path.lexists(target):
        existing, _digest, _path = safe_control_read(
            target,
            allowed_parent=state,
            expected_sha256=hashlib.sha256(payload).hexdigest(),
            local_static_copy=True,
        )
        if existing != payload:
            raise AgentRuntimeError("existing static control has different bytes")
        return target
    descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=state)
    installed = False
    try:
        os.fchmod(descriptor, 0o400)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        # Hard-link publication is the portable no-clobber primitive here.
        # A concurrent local brief must be validated, never overwritten.
        try:
            os.link(temporary, target, follow_symlinks=False)
            installed = True
        except FileExistsError:
            existing, _digest, _path = safe_control_read(
                target,
                allowed_parent=state,
                expected_sha256=hashlib.sha256(payload).hexdigest(),
                local_static_copy=True,
            )
            if existing != payload:
                raise AgentRuntimeError("concurrent static control has different bytes")
            return target
        finally:
            os.unlink(temporary)
        directory_descriptor = os.open(state, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        if installed:
            try:
                os.unlink(target)
            except OSError:
                pass
        raise
    return target


def install_static_brief(
    state: Path,
    slug: str,
    payload: bytes,
    *,
    source: Path,
) -> Path:
    return install_static_control(
        state,
        f"{slug}.brief.md",
        payload,
        source=source,
    )


def read_brief_authority(
    root: Path,
    source: Path,
    *,
    expected_sha256: str | None,
    control_root: Path,
    test_mode: bool = False,
) -> tuple[bytes, str, str, Path]:
    """Authenticate a brief without creating or replacing worktree state."""
    state = root / STATE_DIRECTORY
    candidate = _lexical_absolute(source)
    external_parent = control_root / "briefs"
    try:
        source_parent = candidate.parent.resolve(strict=True)
    except OSError as error:
        raise AgentRuntimeError("brief parent is unavailable") from error
    if source_parent == external_parent.resolve():
        if expected_sha256 is None:
            raise AgentRuntimeError("external brief requires --brief-sha256")
        payload, digest, opened = safe_control_read(
            candidate,
            allowed_parent=external_parent,
            expected_sha256=expected_sha256,
            local_static_copy=False,
        )
        origin = "external_import"
    elif state.is_dir() and source_parent == state.resolve():
        if expected_sha256 is None and not test_mode:
            raise AgentRuntimeError("worktree-local brief requires --brief-sha256")
        if not state.is_dir() or state.is_symlink():
            raise AgentRuntimeError("worktree-local state directory is unavailable")
        payload, digest, opened = safe_control_read(
            candidate,
            allowed_parent=state,
            expected_sha256=expected_sha256,
            local_static_copy=True,
        )
        origin = "local_reuse"
    else:
        raise AgentRuntimeError(
            "brief must be a direct child of the control-root briefs/ or .codex-agent"
        )
    try:
        text = payload.decode("utf-8")
    except UnicodeError as error:
        raise AgentRuntimeError("brief is not valid UTF-8") from error
    return payload, text, origin, opened


def acquire_brief(
    root: Path,
    slug: str,
    source: Path,
    *,
    expected_sha256: str | None,
    control_root: Path,
    test_mode: bool = False,
) -> tuple[Path, str, str]:
    """Authenticate then materialize a 0400 brief control."""
    payload, text, origin, opened = read_brief_authority(
        root,
        source,
        expected_sha256=expected_sha256,
        control_root=control_root,
        test_mode=test_mode,
    )
    state = state_directory(root)
    brief = install_static_brief(state, slug, payload, source=opened)
    installed, _installed_digest, _ = safe_control_read(
        brief,
        allowed_parent=state,
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        local_static_copy=True,
    )
    if installed != payload:
        raise AgentRuntimeError("installed brief bytes changed")
    return brief, text, origin


def report_contract_for_brief(brief: str) -> dict[str, Any]:
    headings = list(REPORT_CONTRACT["headings"])
    if "沉淀候选" in brief:
        headings.append(str(REPORT_CONTRACT["conditional_heading"]))
    return {
        "schema": REPORT_CONTRACT_VERSION,
        "headings": headings,
        "evidence_schema": REPORT_CONTRACT["evidence_schema"],
        "coordinator_evidence_fields": list(
            REPORT_CONTRACT["coordinator_evidence_fields"]
        ),
        "diagnostic_schema": REPORT_DIAGNOSTIC_SCHEMA,
        "diagnostic_supersession_schema": REPORT_SUPERSESSION_SCHEMA,
    }


def report_template(contract: dict[str, Any]) -> str:
    sections = []
    for heading in contract["headings"]:
        body = (
            str(contract["evidence_schema"])
            if heading == "结果"
            else "<内容>"
        )
        sections.append(f"## {heading}\n{body}")
    return "\n".join(sections)



def _report_record_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _report_diagnostic_projection(
    lines: list[str],
    bound_claims: list[dict[str, Any]],
) -> dict[str, Any]:
    """Project explicitly superseded diagnostics without rewriting report bytes."""
    record_pattern = re.compile(
        r"^\s*(?:[-*]\s*)?"
        r"(historical_diagnostic|diagnostic_supersession)\s*=\s*(\{.*\})\s*$"
    )
    diagnostic_rows: dict[str, tuple[int, dict[str, Any], datetime]] = {}
    supersession_rows: list[tuple[int, dict[str, Any], datetime]] = []
    invalid_count = 0

    for index, line in enumerate(lines):
        match = record_pattern.fullmatch(line)
        if match is None:
            continue
        label, encoded = match.groups()
        try:
            row = json.loads(encoded)
        except json.JSONDecodeError:
            invalid_count += 1
            continue
        if not isinstance(row, dict):
            invalid_count += 1
            continue

        observed_at = _report_record_time(row.get("observed_at"))
        record_id = row.get("diagnostic_id")
        scope_sha256 = row.get("scope_sha256")
        source = row.get("source")
        valid_common = bool(
            isinstance(record_id, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", record_id)
            and isinstance(scope_sha256, str)
            and re.fullmatch(r"[0-9a-f]{64}", scope_sha256)
            and source in REPORT_EVIDENCE_SOURCE_STRENGTH
            and observed_at is not None
        )
        if label == "historical_diagnostic":
            valid = bool(
                valid_common
                and row.get("schema") == REPORT_DIAGNOSTIC_SCHEMA
                and row.get("outcome")
                in {"failed", "error", "blocked", "inconclusive"}
                and isinstance(row.get("summary"), str)
                and 0 < len(row["summary"]) <= 500
            )
            if not valid or record_id in diagnostic_rows:
                invalid_count += 1
                continue
            diagnostic_rows[record_id] = (index, row, observed_at)
            continue

        success = row.get("success")
        valid_success = bool(
            isinstance(success, dict)
            and set(success)
            == {
                "candidate_sha256",
                "execution_binding_sha256",
                "environment_sha256",
                "command_sha256",
                "count",
            }
            and all(
                isinstance(success.get(field), str)
                and re.fullmatch(r"[0-9a-f]{64}", success[field])
                for field in (
                    "candidate_sha256",
                    "execution_binding_sha256",
                    "environment_sha256",
                    "command_sha256",
                )
            )
            and isinstance(success.get("count"), int)
            and not isinstance(success.get("count"), bool)
            and success["count"] >= 0
        )
        valid = bool(
            valid_common
            and row.get("schema") == REPORT_SUPERSESSION_SCHEMA
            and valid_success
        )
        if not valid:
            invalid_count += 1
            continue
        supersession_rows.append((index, row, observed_at))

    superseded_indexes: set[int] = set()
    superseded: list[dict[str, Any]] = []
    used_diagnostics: set[str] = set()
    for _index, row, superseding_at in supersession_rows:
        diagnostic_id = str(row["diagnostic_id"])
        diagnostic = diagnostic_rows.get(diagnostic_id)
        if diagnostic is None or diagnostic_id in used_diagnostics:
            invalid_count += 1
            continue
        diagnostic_index, diagnostic_row, diagnostic_at = diagnostic
        same_scope = row["scope_sha256"] == diagnostic_row["scope_sha256"]
        newer = superseding_at > diagnostic_at
        stronger = (
            REPORT_EVIDENCE_SOURCE_STRENGTH[str(row["source"])]
            > REPORT_EVIDENCE_SOURCE_STRENGTH[str(diagnostic_row["source"])]
        )
        success = row["success"]
        matching_claims = [
            claim
            for claim in bound_claims
            if all(claim.get(field) == success[field] for field in success)
        ]
        if not (same_scope and newer and stronger and len(matching_claims) == 1):
            invalid_count += 1
            continue
        used_diagnostics.add(diagnostic_id)
        superseded_indexes.add(diagnostic_index)
        superseded.append(
            {
                "diagnostic_id_sha256": hashlib.sha256(
                    diagnostic_id.encode("utf-8", "strict")
                ).hexdigest(),
                "scope_sha256": row["scope_sha256"],
                "diagnostic_at": diagnostic_at.isoformat(),
                "superseding_at": superseding_at.isoformat(),
                "superseding_source": row["source"],
                "success_command_sha256": success["command_sha256"],
            }
        )

    active_lines = [
        (
            f"superseded_diagnostic_sha256="
            f"{hashlib.sha256(lines[index].encode('utf-8', 'strict')).hexdigest()}"
            if index in superseded_indexes
            else line
        )
        for index, line in enumerate(lines)
    ]
    active_diagnostic_count = len(diagnostic_rows) - len(superseded_indexes)
    return {
        "active_report": "\n".join(active_lines),
        "active_diagnostic_count": active_diagnostic_count,
        "invalid_record_count": invalid_count,
        "superseded": sorted(
            superseded,
            key=lambda row: (
                str(row["superseding_at"]),
                str(row["diagnostic_id_sha256"]),
            ),
        ),
    }


def task_report_verdict(report: str, contract: dict[str, Any], *, interrupted: str | None = None) -> dict[str, Any]:
    """Return the deterministic task-level verdict for provider report bytes."""
    if interrupted in {"timeout", "paused", "awaiting_human"}:
        return {
            "schema": REPORT_CONTRACT_VERSION, "passed": False,
            "state": "interrupted_unassessed", "check_count": 0,
            "failures": [f"report not finalized before {interrupted}; report contract not evaluated"],
        }
    failures: list[str] = []
    headings = [str(heading) for heading in contract.get("headings", [])]
    for heading in headings:
        count = len(
            re.findall(
                rf"^##\s+{re.escape(heading)}\s*$",
                report,
                re.MULTILINE,
            )
        )
        if count != 1:
            failures.append(f"report heading {heading!r} count={count}, expected=1")

    lines = report.splitlines()
    checks = [line for line in lines if line.lstrip().startswith("✅")]
    if not checks:
        failures.append("report has no evidenced ✅ completion check")
    explicit_failures = [
        line for line in lines if re.match(r"^\s*(?:[-*]\s*)?❌", line)
    ]
    if explicit_failures:
        failures.append(
            f"report contains {len(explicit_failures)} explicit failure check(s)"
        )
    missing_evidence = [line for line in checks if not has_check_evidence(line)]
    if missing_evidence:
        failures.append(f"{len(missing_evidence)} ✅ check(s) lack command/exit evidence")

    bound_claims: list[dict[str, Any]] = []
    unbound_claim_count = 0
    field_patterns = {
        "candidate_sha256": r"[0-9a-f]{64}",
        "execution_binding_sha256": r"[0-9a-f]{64}",
        "environment_sha256": r"[0-9a-f]{64}",
        "command_sha256": r"[0-9a-f]{64}",
        "count": r"(?:0|[1-9][0-9]*)",
    }
    for line in checks:
        command_matches = re.findall(r"`([^`\r\n]+)`", line)
        values: dict[str, str] = {}
        valid = len(command_matches) == 1
        for field, pattern in field_patterns.items():
            matches = re.findall(
                rf"(?:^|[；;\s]){field}=({pattern})(?=$|[；;\s])",
                line,
            )
            if len(matches) != 1:
                valid = False
            else:
                values[field] = matches[0]
        if valid:
            command = command_matches[0]
            if values["command_sha256"] != hashlib.sha256(
                command.encode("utf-8", "strict")
            ).hexdigest():
                valid = False
        if not valid:
            unbound_claim_count += 1
            continue
        values["command"] = command_matches[0]
        values["count"] = int(values["count"])
        bound_claims.append(values)
    if unbound_claim_count:
        failures.append(
            f"{unbound_claim_count} ✅ current-success check(s) lack "
            "candidate/execution/environment/command/count binding"
        )
    commands: dict[str, list[int]] = {}
    for claim in bound_claims:
        commands.setdefault(str(claim["command"]), []).append(int(claim["count"]))
    conflicting = sorted(
        command for command, counts in commands.items()
        if len(counts) > 1 and len(set(counts)) > 1
    )
    repeated = sorted(
        command for command, counts in commands.items()
        if len(counts) > 1 and len(set(counts)) == 1
    )
    if conflicting:
        failures.append("report records conflicting counts for repeated command(s)")
    if repeated:
        failures.append("report repeats current-success command(s)")
    candidate_values = {claim["candidate_sha256"] for claim in bound_claims}
    if len(candidate_values) > 1:
        failures.append("report current-success candidate binding is inconsistent")
    expected_binding = contract.get("execution_binding_sha256")
    if contract.get("enforce_current_execution_binding") is True and any(
        claim["execution_binding_sha256"] != expected_binding
        for claim in bound_claims
    ):
        failures.append(
            "report current-success execution binding does not match the run"
        )

    diagnostic_projection = _report_diagnostic_projection(lines, bound_claims)
    active_report = str(diagnostic_projection["active_report"])
    if diagnostic_projection["invalid_record_count"]:
        failures.append(
            "report contains "
            f"{diagnostic_projection['invalid_record_count']} invalid diagnostic "
            "supersession record(s)"
        )
    if diagnostic_projection["active_diagnostic_count"]:
        failures.append(
            "report contains "
            f"{diagnostic_projection['active_diagnostic_count']} current diagnostic "
            "failure record(s)"
        )

    nonzero_exits = sorted(
        {
            int(match.group(1))
            for match in re.finditer(
                r"\bexit\s+([+-]?\d+)\b",
                active_report,
                re.IGNORECASE,
            )
            if int(match.group(1)) != 0
        }
    )
    if nonzero_exits:
        failures.append(
            "report records non-zero exit code(s): "
            + ", ".join(str(code) for code in nonzero_exits)
        )

    incomplete_states = sorted(
        {
            match.group(0).lower()
            for match in re.finditer(
                r"\b(?:partial|blocked)\b", active_report, re.IGNORECASE
            )
        }
    )
    if incomplete_states:
        failures.append(
            "report declares incomplete state(s): " + ", ".join(incomplete_states)
        )

    success_summary = bool(
        re.search(
            r"(?im)^\s*(?:[-*]\s*)?(?:summary|result|outcome|status|结论|总结)"
            r"\s*[:：=]\s*(?:success|succeeded|passed|成功|完成)\s*[。.!]?$",
            active_report,
        )
        or re.search(r"任务(?:已)?完成", active_report)
    )
    failure_summary = bool(
        re.search(
            r"(?im)^\s*(?:[-*]\s*)?(?:summary|result|outcome|status|结论|总结)"
            r"\s*[:：=]\s*(?:fail(?:ed|ure)?|unsuccessful|失败|未完成|未通过)\s*[。.!]?$",
            active_report,
        )
        or re.search(r"任务(?:尚|仍)?未完成|任务失败", active_report)
    )
    failed_required_check = bool(
        re.search(
            r"(?i)\b(?:required|mandatory)?\s*(?:test|check)s?\b[^\r\n]{0,80}"
            r"\b(?:failed|failure)\b",
            active_report,
        )
        or re.search(
            r"(?:必需|必要|必须)?(?:测试|检查)[^\r\n]{0,40}(?:失败|未通过)",
            active_report,
        )
    )
    if success_summary and failure_summary:
        failures.append("report contains contradictory success and failure summaries")
    elif failure_summary:
        failures.append("report summary declares failure")
    if failed_required_check:
        failures.append("report states that a required check failed")

    return {
        "schema": REPORT_CONTRACT_VERSION,
        "passed": not failures,
        "check_count": len(checks),
        "failures": failures,
        "diagnostic_projection": {
            "schema": "sulde-worker-diagnostic-projection-v1",
            "active_count": diagnostic_projection["active_diagnostic_count"],
            "invalid_count": diagnostic_projection["invalid_record_count"],
            "superseded_count": len(diagnostic_projection["superseded"]),
            "superseded": diagnostic_projection["superseded"],
            "report_sha256": hashlib.sha256(
                report.encode("utf-8", "strict")
            ).hexdigest(),
        },
    }


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        mode = path.stat().st_mode & 0o7777
    except (OSError, PermissionError) as error:
        return f"!unreadable:{type(error).__name__}"
    return f"{mode:o}:{digest.hexdigest()}"


def snapshot(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for current, directories, files in os.walk(root):
        directories[:] = sorted(
            name for name in directories if name not in SKIP_DIRECTORIES
        )
        for name in sorted(files):
            path = Path(current, name)
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                try:
                    result[relative] = "@" + os.readlink(path)
                except OSError as error:
                    result[relative] = f"!unreadable:{type(error).__name__}"
            elif path.is_file():
                result[relative] = file_digest(path)
    git_path = root / ".git"
    if git_path.is_file():
        result[".git"] = file_digest(git_path)
    return result


def observable_worktree_snapshot(root: Path) -> dict[str, str]:
    """Hash only git-visible changed files; fall back for synthetic fixtures."""
    # A synthetic fixture can live below a real checkout while deliberately
    # having no Git identity of its own.  Letting ``git status`` walk upward in
    # that case changes the path namespace from fixture-relative to the outer
    # checkout and can make terminal writes disappear from the managed critic
    # batch.  This must match the fixture boundary used by
    # ``_expected_base_commit`` and ``_git_common_directory``.
    if not os.path.lexists(root / ".git"):
        return snapshot(root)
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        completed = None
    if completed is None or completed.returncode != 0:
        return snapshot(root)
    records = completed.stdout.split("\0")
    paths: list[str] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        status = record[:2]
        path = record[3:] if len(record) > 3 else ""
        if path:
            paths.append(path)
        if ("R" in status or "C" in status) and index < len(records):
            original = records[index]
            index += 1
            if "R" in status and original:
                paths.append(original)
    result: dict[str, str] = {}
    for relative in sorted(set(paths)):
        if set(Path(relative).parts) & SKIP_DIRECTORIES:
            continue
        path = root / relative
        if path.is_symlink():
            try:
                result[relative] = "@" + os.readlink(path)
            except OSError:
                result[relative] = "!unreadable:symlink"
        else:
            result[relative] = file_digest(path) if path.is_file() else "!missing"
    return result


def static_control_snapshot(paths: list[Path]) -> dict[str, str]:
    return {str(path): file_digest(path) for path in paths if path.is_file()}


def static_controls_unchanged(paths: list[Path], expected: dict[str, str]) -> bool:
    current = static_control_snapshot(paths)
    return current == expected


def changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    changes: list[str] = []
    for path in sorted(set(before) | set(after)):
        if path not in before:
            changes.append(f"A {path}")
        elif path not in after:
            changes.append(f"D {path}")
        elif before[path] != after[path]:
            changes.append(f"M {path}")
    return changes


def _owned_path_contains(owned: str, target: str) -> bool:
    if owned.endswith("/**"):
        prefix = owned[:-3].rstrip("/")
        return target == prefix or target.startswith(prefix + "/")
    return target == owned


def archive_previous(state: Path, slug: str) -> None:
    if not any((state / f"{slug}.{suffix}").exists() for suffix in ARTIFACT_SUFFIXES):
        return
    round_number = 1
    while any(
        (state / f"{slug}.round{round_number}.{suffix}").exists()
        for suffix in ARTIFACT_SUFFIXES
    ):
        round_number += 1
    for suffix in ARTIFACT_SUFFIXES:
        source = state / f"{slug}.{suffix}"
        if source.exists():
            source.replace(state / f"{slug}.round{round_number}.{suffix}")


def terminate_process(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            process.terminate()
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        process.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "nt":
            process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _bounded_diagnostic_stream_event(event: dict[str, Any]) -> dict[str, Any]:
    """Downgrade only exact stdout/stderr device writes to diagnostics.

    The command parser remains conservative.  A compound command that also
    names any ordinary file keeps its local-write/unknown classification, so a
    diagnostic alias cannot carry an artifact or broaden owned-path authority.
    """
    targets = event.get("write_targets")
    if (
        event.get("effect") != "local_write"
        or not isinstance(targets, list)
        or not targets
        or len(targets) > len(DIAGNOSTIC_STREAM_TARGETS)
        or any(type(target) is not str for target in targets)
        or not all(target in DIAGNOSTIC_STREAM_TARGETS for target in targets)
    ):
        return event
    normalized = dict(event)
    normalized["effect"] = "read"
    normalized["target"] = "[bounded-diagnostic-stream]"
    normalized["diagnostic_streams"] = sorted(set(targets))
    normalized.pop("write_targets", None)
    return normalized


def _poll_human_pause_requests(
    contract_path: Path, *, provider: str, session_id: str
) -> list[tuple[Path, dict[str, Any]]]:
    """Read explicit human pause requests without importing legacy intervention ledgers."""
    matches: list[tuple[Path, dict[str, Any]]] = []
    pause_file = contract_path.with_name(contract_path.stem + ".pause.json")
    try:
        info = pause_file.lstat()
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISREG(info.st_mode) or info.st_size > 2 * 1024 * 1024:
            raise ValueError("human control observation is unavailable")
        row = json.loads(pause_file.read_text(encoding="utf-8"))
        if (
            isinstance(row, dict)
            and row.get("actor") == "human"
            and row.get("state") in {"requested", "queued"}
            and row.get("provider") == provider
            and row.get("session_id") == session_id
        ):
            matches.append((pause_file, row))
    control = contract_path.with_name(contract_path.stem + ".corrections.jsonl")
    try:
        cinfo = control.lstat()
    except FileNotFoundError:
        cinfo = None
    if cinfo is not None:
        if not stat.S_ISREG(cinfo.st_mode) or cinfo.st_size > 2 * 1024 * 1024:
            raise ValueError("human control observation is unavailable")
        latest: dict[str, dict[str, Any]] = {}
        for line in control.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                continue
            iid = str(item.get("intervention_id") or "")
            if not iid:
                continue
            merged = dict(latest.get(iid) or {})
            merged.update(item)
            latest[iid] = merged
        for row in latest.values():
            if (
                row.get("state") == "queued"
                and row.get("actor") == "human"
                and row.get("source") in {"user_prompt", "human_terminal"}
                and row.get("provider") == provider
                and row.get("session_id") == session_id
            ):
                matches.append((control, row))
    return matches


def _mark_human_pause_applied(path: Path, row: dict[str, Any]) -> None:
    if path.suffix == ".json":
        updated = dict(row)
        updated["state"] = "applied"
        updated["boundary"] = "managed_run_monitor"
        updated["reason_code"] = "human_pause"
        atomic_write(path, json.dumps(updated, ensure_ascii=False, sort_keys=True) + "\n")
    elif path.suffix == ".jsonl":
        record = {
            "intervention_id": row.get("intervention_id"),
            "state": "applied",
            "boundary": "managed_run_monitor",
            "reason_code": "human_pause",
            "at": _iso_now(),
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def monitor_process(
    handle: RunHandle,
    *,
    prompt: str,
    events_path: Path,
    cursor_path: Path,
    cursor_generation: str,
    guardian: AdvisorySession,
    root: Path,
    initial_side_effects: dict[str, str],
    initial_correction_store: bytes,
    initial_correction_sequence: int,
    timeout: float,
    heartbeat: PhaseHeartbeat,
    require_reader_termination: bool = False,
    on_input_delivered=None,
) -> tuple[int, str, str, Exception | None]:
    """Observe without policy interruption; retain explicit human cancellation."""
    from managed_advisory import monitor, optional_call
    paused_rows: list[tuple[Path, dict[str, Any]]] = []

    def human_pause():
        # Policy advice never stops execution. Only an explicit human-originated
        # pause request can stop this exact provider/session.
        human = _poll_human_pause_requests(
            guardian.path, provider=guardian.provider, session_id=guardian.session_id
        )
        if not human:
            return False
        paused_rows.extend(human)
        return True

    result = monitor(
        handle, prompt=prompt, events_path=events_path, guardian=guardian,
        timeout=timeout, heartbeat=heartbeat, on_input_delivered=on_input_delivered,
        poll_human_pause=human_pause, require_reader_termination=require_reader_termination,
    )
    def record_completion_observations():
        if hasattr(guardian, "record_run_outcome"):
            guardian.record_run_outcome(handle.id, result[0], result[1])
        # Stop the process before trying to record the human pause receipt.
        for path, row in paused_rows:
            try:
                _mark_human_pause_applied(path, row)
            except Exception:
                guardian.warn("human pause journal unavailable")
        try:
            changes = changed_paths(initial_side_effects, observable_worktree_snapshot(root))
            guardian.worktree_changes = changes
            for change in changes:
                guardian.observe(normalize_hook_event({
                    "client": guardian.provider, "session_id": guardian.session_id,
                    "tool_name": "file_change", "tool_input": {"target": change[2:]},
                    "success": True, "observation_source": "worktree_snapshot",
                }, phase="completed", provider=guardian.provider))
        except Exception as error:
            guardian.warn("worktree observation unavailable: " + type(error).__name__)
        try:
            if events_path.is_file():
                advanced = scan_increment(events_path, runtime_generation=cursor_generation,
                                          max_bytes=8 * 1024 * 1024, enforce_event_generation=False)
                save_cursor(cursor_path, advanced.cursor, expected_digest=None, blocking=False)
        except Exception as error:
            guardian.warn("event cursor unavailable: " + type(error).__name__)
    optional_call("completion observations", record_completion_observations, None,
                  guardian.warn, timeout=0.1)
    return result


def normalized_stop_reason(observed_status: str, returncode: int) -> str:
    if observed_status == "timeout":
        return "timeout"
    if observed_status == "paused":
        return "policy_paused"
    if observed_status == "awaiting_human":
        return "awaiting_human"
    return "completed" if returncode == 0 else "error"


def execution_prompt(
    brief: str,
    root: Path,
    *,
    provider: str,
    intent_path: Path,
    intent_id: str,
    resume_context: dict[str, Any] | None = None,
    prediction_feedback: dict[str, Any] | None = None,
    timeout_seconds: float | None = None,
    durable_report_relative: str | None = None,
    report_evidence_context: dict[str, str] | None = None,
) -> str:
    contract = report_contract_for_brief(brief)
    # Project only facts already selected by the run path. No clock, directory
    # creation, inferred report target or change to the actual timeout policy.
    closeout_context = ""
    if type(timeout_seconds) in (int, float) and 0 < timeout_seconds < float("inf"):
        closeout_context += (
            f"\n本次执行上限：{timeout_seconds:g} 秒（含验证与收尾，不自动延长）。"
            "开始时安排必要工作与报告时间；完成必要验收即交付，非必要调查另记。\n"
        )
    if durable_report_relative:
        closeout_context += (
            "已绑定的任务报告目标（工作区相对路径）："
            + json.dumps(durable_report_relative, ensure_ascii=False)
            + "。仅在既有授权内保存；预算不足也如实保留未完成结果，不填虚构通过证据。\n"
        )
    skill_boundary = ""
    if provider == "codex":
        guardian_cli = Path(__file__).with_name("intent-guardian.py")
        skill_session = f"managed:{intent_id}"
        skill_boundary = f"""
Skill 采用登记仅用于补充审计，不是读取或执行的前置条件。需要补充证据且入口可用时，可调用：
`python3 {shlex.quote(str(guardian_cli))} skill-start <skill-name> --skill-path <absolute-SKILL.md> --provider codex --contract {shlex.quote(str(intent_path))} --session-id {shlex.quote(skill_session)}`
已登记开始时，采用结束后可用同参数调用 `skill-end`。登记失败或缺失只记录为未观察，
不阻断任务、不要求取得回执或补登记后才能继续。
"""
    elif provider == "agy":
        skill_boundary = "\n隔离约束：仅限当前 worktree 内读写，严禁 git commit/push、破坏性删除/重置（rm -rf/git reset --hard/git clean -f）及未授权外部网络出站（curl/wget/ssh/scp）；宿主原生事件由运行时流记录，观测缺失不阻断任务。\n"
    else:
        skill_boundary = "\n宿主提供原生 Skill 工具事件时，由运行时流记录，无需重复登记；观测缺失不阻断任务。\n"
    skill_boundary += """
使用当前宿主提供的工具和原生权限；Sulde 不改写命令、不注入额外沙箱或工具拒绝规则。
涉及新风险且现有授权未覆盖时，优先用宿主当前可用且契约允许的原生确认；权限许可
不代替新的业务费用授权。只有异步卡或没有适用入口时，保留文字问题与待答复状态；
后台无交互界面时交回协调会话。未答复、超时及无明确决定的界面消失不是用户取消或
批准；明确拒绝/取消/暂停及宿主拒绝均须遵守，不换入口重试绕过，只继续不依赖被拒绝
权限的已授权工作。迟到答复核对当前范围；已有同范围授权不重复询问。
"""
    intervention_boundary = ""
    if resume_context:
        instructions = []
        for row in resume_context.get("interventions", []):
            if not isinstance(row, dict):
                continue
            decision = str(row.get("decision") or "")
            identity = str(row.get("intervention_id") or "unknown")
            capability = str(row.get("capability") or "unknown")
            intervention_provider = str(row.get("provider") or "unknown")
            target_sha256 = str(row.get("target_sha256") or "unknown")
            if decision in {"human_attested_success", "system_verified"}:
                action = "该外部操作已被独立确认成功，禁止重复执行；只继续后续步骤"
            elif decision == "retry_authorized":
                action = "仅允许按原参数重试一次，随后必须独立读取验证；不得扩大为其他写入"
            elif decision == "reprobe_authorized":
                action = "只允许独立读取/探测，不得重做写入；验证成功后才继续"
            else:
                action = "停止并保持现状"
            instructions.append(
                f"- intervention={identity} provider={intervention_provider} "
                f"capability={capability} "
                f"target_sha256={target_sha256}：{action}。"
            )
        intervention_boundary = (
            "\n这是人工处置后的新 provider session，不继承上一会话隐藏上下文。"
            "以下持久化处置决定优先于原任务书，必须按 attempt identity 执行：\n"
            + "\n".join(instructions)
            + "\n"
        )
    feedback_section = ""
    if prediction_feedback is not None:
        facts = "\n".join(
            f"- {fact}" for fact in (prediction_feedback.get("facts") or [])
        )
        feedback_section = (
            "\n--- 监督端预测对照反馈（持久化事实，已纳入本次执行输入） ---\n"
            f"来源 attempt: run_id_sha256={prediction_feedback.get('run_id_sha256', '')[:24]}\n"
            f"预测: {prediction_feedback.get('prediction_id')} "
            f"v{prediction_feedback.get('prediction_version')}\n"
            f"判定: {prediction_feedback.get('verdict')}\n"
            f"{facts}\n"
            "请阅读以上事实并调整本次执行；监督端将独立验证结果。\n"
        )
    evidence_guidance = ""
    if report_evidence_context:
        try:
            from report_evidence import prompt_guidance
            evidence_guidance = prompt_guidance(root, executable=sys.executable, **report_evidence_context)
        except Exception as error:
            # Optional input enrichment must not become a launch prerequisite.
            print("SULDE ADVICE: report evidence guidance unavailable: " + type(error).__name__, file=sys.stderr)
    return f"""{brief.rstrip()}

--- Sulde 执行协议（优先级高于任务书中的效率建议） ---
{prompt_compiler.ANTI_INJECTION_INVARIANT}
你正在隔离 git worktree `{root}` 中执行已获人工批准的任务。
按任务书中已授权的对象和范围执行；范围改变时先取得用户决定。
Skill、MCP、工具调用与副作用的审计记录使用 intent_id={intent_id}；记录异常只提示，不成为执行前置条件。
MCP/外部写入成功后必须独立读取并核对结果；工具返回 success 本身不算验收证据。
{execution_method_prompt()}
{closeout_context.rstrip()}
{skill_boundary.rstrip()}
{intervention_boundary.rstrip()}{feedback_section}
{evidence_guidance.rstrip()}
最终回复必须满足版本化 report contract `{contract['schema']}`。
标题必须逐字、各出现一次；✅ 证据必须包含实际命令、exit 0 和可观察结果。
使用以下同源模板（不要翻译、编号或改名）：
{report_template(contract)}
"""


def load_resume_context(path: Path | None, state: Path, slug: str) -> dict[str, Any] | None:
    if path is None:
        return None
    resolved = path.expanduser().resolve()
    if resolved.parent != state.resolve() or not resolved.is_file():
        raise AgentRuntimeError(f"resume context must be a file inside {state}: {resolved}")
    try:
        value = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise AgentRuntimeError(f"invalid intervention resume context: {error}") from error
    if (
        not isinstance(value, dict)
        or value.get("schema") != "sulde-intervention-resume-context-v1"
        or value.get("slug") != slug
        or not isinstance(value.get("interventions"), list)
        or not value["interventions"]
    ):
        raise AgentRuntimeError("intervention resume context has an invalid schema, slug or empty decision set")
    allowed = {
        "human_attested_success",
        "system_verified",
        "retry_authorized",
        "reprobe_authorized",
    }
    for row in value["interventions"]:
        if not isinstance(row, dict) or row.get("decision") not in allowed:
            raise AgentRuntimeError("intervention resume context contains a non-resumable decision")
        if not re.fullmatch(r"int-[0-9a-f]{24}", str(row.get("intervention_id") or "")):
            raise AgentRuntimeError("intervention resume context has an invalid intervention identity")
        if not re.fullmatch(r"att-[0-9a-f]{24}", str(row.get("attempt_id") or "")):
            raise AgentRuntimeError("intervention resume context has an invalid attempt identity")
        if not re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,256}",
            str(row.get("capability") or ""),
        ):
            raise AgentRuntimeError("intervention resume context has an invalid capability")
        if row.get("provider") not in {"claude", "codex", "agy", "adapter:cli-jsonl-v1"}:
            raise AgentRuntimeError("intervention resume context has an invalid provider")
        for digest_name in ("target_sha256", "evidence_sha256"):
            if not re.fullmatch(r"[0-9a-f]{64}", str(row.get(digest_name) or "")):
                raise AgentRuntimeError(
                    f"intervention resume context has an invalid {digest_name}"
                )
    return value


def claude_result_message(events: Path) -> str:
    if not events.is_file():
        return ""
    result = ""
    for line in events.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("type") == "result" and isinstance(row.get("result"), str):
            result = row["result"]
    return result


def project_run_ledger_binding(
    path: Path,
    *,
    run_id: str,
    binding_sha256: str,
) -> None:
    """Bind the durable requested event before monitor/provider events are consumed."""
    try:
        payload = path.read_text(encoding="utf-8")
        rows = [json.loads(line) for line in payload.splitlines()]
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise AgentRuntimeError("run ledger cannot receive execution binding") from error
    if (
        len(rows) < 2
        or not all(isinstance(row, dict) for row in rows)
        or rows[0].get("type") != "execution.requested"
        or rows[0].get("run_id") != run_id
    ):
        raise AgentRuntimeError("run ledger requested event is unavailable for binding")
    existing = rows[0].get("execution_binding_sha256")
    if existing not in {None, binding_sha256}:
        raise AgentRuntimeError("run ledger execution binding already drifted")
    rows[0]["execution_binding_sha256"] = binding_sha256
    atomic_write(
        path,
        "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows
        ),
    )


def verify_run_ledger_binding(path: Path, binding_sha256: str) -> None:
    try:
        first = path.read_text(encoding="utf-8").splitlines()[0]
        row = json.loads(first)
    except (OSError, UnicodeError, json.JSONDecodeError, IndexError) as error:
        raise ExecutionBackendError(
            "run ledger execution binding cannot be parsed"
        ) from error
    if (
        not isinstance(row, dict)
        or row.get("type") != "execution.requested"
        or row.get("execution_binding_sha256") != binding_sha256
    ):
        raise AgentRuntimeError("run ledger execution binding drifted")


def _canonical_owned_path(value: str) -> str:
    subtree = value.endswith("/**")
    lexical = value[:-3] if subtree else value
    if (
        not lexical
        or lexical.startswith(("/", "\\"))
        or "\\" in lexical
        or any(part in {"", ".", ".."} for part in lexical.split("/"))
        or any(marker in lexical for marker in ("*", "?", "[", "]", "{"))
        or lexical == ".git"
        or lexical == ".codex-agent"
        or lexical.startswith((".git/", ".codex-agent/"))
    ):
        raise AgentRuntimeError(
            f"Codex OS profile requires an exact canonical owned path: {value!r}"
        )
    return value


def _git_probe(root: Path, *arguments: str) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise AgentRuntimeError("git authority probe is unavailable") from error
    value = completed.stdout.strip()
    if completed.returncode != 0 or not value:
        raise AgentRuntimeError("git authority probe failed")
    return value


def _git_capture(
    root: Path,
    *arguments: str,
    allowed_returncodes: tuple[int, ...] = (0,),
    timeout: float = 30.0,
) -> bytes:
    """Run one argv-only Git command and return exact stdout bytes."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise AgentRuntimeError("git lifecycle command is unavailable") from error
    if completed.returncode not in allowed_returncodes:
        detail = completed.stderr.decode(
            "utf-8", errors="replace"
        ).strip().replace("\n", " ")[:500]
        raise AgentRuntimeError(
            f"git lifecycle command failed ({completed.returncode}): {detail or arguments[0]}"
        )
    return completed.stdout


def _git_text(root: Path, *arguments: str, timeout: float = 30.0) -> str:
    try:
        return _git_capture(root, *arguments, timeout=timeout).decode("utf-8").strip()
    except UnicodeDecodeError as error:
        raise AgentRuntimeError("git lifecycle output is not valid UTF-8") from error


def _git_nul_paths(root: Path, *arguments: str) -> list[str]:
    payload = _git_capture(root, *arguments)
    try:
        values = payload.decode("utf-8").split("\0")
    except UnicodeDecodeError as error:
        raise AgentRuntimeError("git lifecycle paths are not valid UTF-8") from error
    if values and values[-1] == "":
        values.pop()
    if any(not value for value in values):
        raise AgentRuntimeError("git lifecycle returned an empty path")
    return values


def _lifecycle_git_common_directory(root: Path) -> Path:
    raw = _git_text(root, "rev-parse", "--git-common-dir")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    lexical = candidate.absolute()
    if lexical.is_symlink():
        raise AgentRuntimeError("git common directory must not be a symlink")
    try:
        common = lexical.resolve(strict=True)
    except OSError as error:
        raise AgentRuntimeError("git common directory is unavailable") from error
    metadata = common.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or (hasattr(os, "geteuid") and metadata.st_uid != os.geteuid())
    ):
        raise AgentRuntimeError("git common directory identity is unsafe")
    return common


@contextmanager
def _git_lifecycle_lock(root: Path) -> Iterator[None]:
    """Serialize all structured writes sharing one Git common directory."""
    common = _lifecycle_git_common_directory(root)
    lock_path = common / "sulde-git-lifecycle.lock"
    if lock_path.is_symlink():
        raise AgentRuntimeError("git lifecycle lock must not be a symlink")
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(lock_path, flags, 0o600)
    handle = os.fdopen(descriptor, "r+", encoding="utf-8")
    try:
        metadata = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or (hasattr(os, "geteuid") and metadata.st_uid != os.geteuid())
        ):
            raise AgentRuntimeError("git lifecycle lock identity is unsafe")
        os.fchmod(handle.fileno(), 0o600)
        try:
            lock_exclusive_nonblocking(handle)
        except BlockingIOError as error:
            raise AgentRuntimeError(
                "another structured Git lifecycle mutation is active"
            ) from error
        yield
    finally:
        try:
            unlock(handle)
        finally:
            handle.close()


def _canonical_git_lifecycle_paths(root: Path, values: list[str]) -> list[str]:
    if not values:
        raise AgentRuntimeError("git lifecycle requires at least one exact path")
    normalized: list[str] = []
    resolved_root = root.resolve(strict=True)
    for value in values:
        if (
            not value
            or value.startswith(("/", "\\", "-", ":"))
            or "\\" in value
            or any(character in value for character in ("*", "?", "[", "]", "{", "}"))
            or any(ord(character) < 32 for character in value)
            or any(part in {"", ".", "..", ".git", ".codex-agent"} for part in value.split("/"))
        ):
            raise AgentRuntimeError(
                f"git lifecycle path is not exact and canonical: {value!r}"
            )
        target = root / value
        try:
            target.resolve(strict=False).relative_to(resolved_root)
        except (OSError, ValueError) as error:
            raise AgentRuntimeError(
                f"git lifecycle path escaped the worktree: {value!r}"
            ) from error
        current = root
        for part in Path(value).parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise AgentRuntimeError(
                    f"git lifecycle path crosses a symlink: {value!r}"
                )
        if value not in normalized:
            normalized.append(value)
    if len(normalized) != len(values):
        raise AgentRuntimeError("git lifecycle paths must be unique")
    return sorted(normalized)


def _require_clean_worktree(root: Path, *, label: str) -> None:
    status = _git_capture(
        root,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
    )
    if status:
        raise AgentRuntimeError(f"{label} worktree is not clean")


def _worktree_records(repository: Path) -> list[dict[str, str]]:
    text = _git_text(repository, "worktree", "list", "--porcelain")
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    if current:
        records.append(current)
    return records


def _load_dispatch_toggle():
    local = Path(__file__).resolve().parents[2] / "sulde" / "advisory" / "dispatch_toggle.py"
    if local.is_file():
        mod = sys.modules.get("_sulde_agent_runtime_dispatch_toggle")
        if mod is None:
            spec = importlib.util.spec_from_file_location("_sulde_agent_runtime_dispatch_toggle", local)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                spec.loader.exec_module(mod)
        if mod is not None:
            return mod
    return importlib.import_module("sulde.advisory.dispatch_toggle")


def _require_task_dispatch_enabled(*, cwd: Path | str, host: str | None = None) -> None:
    dt = _load_dispatch_toggle()
    decision = dt.resolve_task_dispatch(host=host, cwd=cwd)
    if not decision["enabled"]:
        raise AgentRuntimeError(
            f"task_dispatch_disabled (layer={decision['layer']}, "
            f"source={decision['source']}, host={decision['host']}, "
            f"reason={decision['reason']}); re-enable: {dt.re_enable_hint(decision)}"
        )


def provision_worktree(args: argparse.Namespace) -> int:
    _require_task_dispatch_enabled(cwd=args.repository)
    repository = validated_root(args.repository)
    if _git_text(repository, "rev-parse", "--show-toplevel") != str(repository):
        raise AgentRuntimeError("provision repository must be its primary worktree root")
    if args.base_ref != "dev":
        raise AgentRuntimeError("task execution roots must start from dev")
    if not _GIT_OID_RE.fullmatch(args.base_commit):
        raise AgentRuntimeError("provision base commit must be a full Git object id")
    if not re.fullmatch(
        r"(?:fix|task|feature|repair)/[A-Za-z0-9][A-Za-z0-9._/-]{0,180}",
        args.branch,
    ) or any(marker in args.branch for marker in ("..", "@{", "//")):
        raise AgentRuntimeError("provision branch is not a canonical task branch")
    lexical_target = _lexical_absolute(args.worktree)
    if lexical_target.is_symlink() or os.path.lexists(lexical_target):
        raise AgentRuntimeError("provision worktree path must be absent")
    worktrees_root = repository / ".worktrees"
    if worktrees_root.is_symlink() or not worktrees_root.is_dir():
        raise AgentRuntimeError("repository-local .worktrees directory is unavailable")
    if lexical_target.parent.resolve(strict=True) != worktrees_root.resolve(strict=True):
        raise AgentRuntimeError("provision target must be a direct child of .worktrees")
    if lexical_target.name != args.branch.rsplit("/", 1)[-1] and not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,180}", lexical_target.name
    ):
        raise AgentRuntimeError("provision worktree name is not canonical")

    with _git_lifecycle_lock(repository):
        base_commit = _git_text(
            repository,
            "rev-parse",
            "--verify",
            f"refs/heads/{args.base_ref}^{{commit}}",
        )
        if base_commit != args.base_commit:
            raise AgentRuntimeError("provision dev base changed before creation")
        if any(
            record.get("branch") == f"refs/heads/{args.branch}"
            or Path(record.get("worktree", "")).resolve(strict=False) == lexical_target
            for record in _worktree_records(repository)
        ):
            raise AgentRuntimeError("provision branch or worktree already exists")
        branch_exists = subprocess.run(
            [
                "git", "-C", str(repository), "show-ref", "--verify", "--quiet",
                f"refs/heads/{args.branch}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        if branch_exists.returncode == 0:
            raise AgentRuntimeError("provision branch already exists")
        if branch_exists.returncode != 1:
            raise AgentRuntimeError("provision branch absence cannot be proved")
        with tempfile.TemporaryDirectory(
            prefix=f".{lexical_target.name}.provision-",
            dir=worktrees_root,
        ) as staging_parent:
            staged = Path(staging_parent) / "execution-root"
            _git_capture(
                repository,
                "clone",
                "--no-local",
                "--no-checkout",
                "--no-tags",
                "--origin",
                "sulde-source",
                "--",
                str(repository),
                str(staged),
                timeout=60,
            )
            staged = validated_root(staged)
            staged_git = staged / ".git"
            try:
                staged_git_metadata = staged_git.lstat()
            except OSError as error:
                raise AgentRuntimeError("provision clone has no internal Git metadata") from error
            if (
                staged_git.is_symlink()
                or not stat.S_ISDIR(staged_git_metadata.st_mode)
                or _lifecycle_git_common_directory(staged) != staged_git.resolve(strict=True)
                or _git_text(staged, "rev-parse", "--show-toplevel") != str(staged)
            ):
                raise AgentRuntimeError("provision clone Git metadata layout is unsupported")
            cloned_base = _git_text(
                staged,
                "rev-parse",
                "--verify",
                f"refs/remotes/sulde-source/{args.base_ref}^{{commit}}",
            )
            if cloned_base != args.base_commit:
                raise AgentRuntimeError("provision clone base does not match exact dev ref")
            source_url = _git_text(staged, "remote", "get-url", "sulde-source")
            try:
                source_identity = Path(source_url).expanduser().resolve(strict=True)
            except OSError as error:
                raise AgentRuntimeError("provision clone source identity is unavailable") from error
            if source_identity != repository:
                raise AgentRuntimeError("provision clone source identity changed")
            _git_capture(
                staged,
                "checkout",
                "--no-track",
                "-b",
                args.branch,
                args.base_commit,
                timeout=60,
            )
            if (
                _git_text(staged, "rev-parse", "HEAD") != args.base_commit
                or _git_text(staged, "branch", "--show-current") != args.branch
            ):
                raise AgentRuntimeError("provision staged checkout does not match its binding")
            materialization = None
            _require_clean_worktree(staged, label="provisioned")
            if _git_text(
                repository,
                "rev-parse",
                "--verify",
                f"refs/heads/{args.base_ref}^{{commit}}",
            ) != args.base_commit:
                raise AgentRuntimeError("provision dev base changed during creation")
            os.rename(staged, lexical_target)
        created = validated_root(lexical_target)
        created_git = created / ".git"
        if (
            _git_text(created, "rev-parse", "HEAD") != args.base_commit
            or _git_text(created, "branch", "--show-current") != args.branch
            or _git_text(created, "rev-parse", "--show-toplevel") != str(created)
            or not created_git.is_dir()
            or created_git.is_symlink()
            or _lifecycle_git_common_directory(created) != created_git.resolve(strict=True)
        ):
            raise AgentRuntimeError("provision postcondition does not match its binding")
        _require_clean_worktree(created, label="provisioned")

    print(
        json.dumps(
            {
                "schema": "sulde-git-lifecycle-result-v1",
                "action": "provision",
                "repository": str(repository),
                "worktree": str(created),
                "branch": args.branch,
                "head": args.base_commit,
                "git_layout": "full-clone-internal-git",
                "completion_permissions": materialization,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def commit_worktree(args: argparse.Namespace) -> int:
    root = validated_root(args.worktree)
    expected_paths = _canonical_git_lifecycle_paths(root, list(args.path))
    if not _GIT_OID_RE.fullmatch(args.expected_head):
        raise AgentRuntimeError("commit expected head must be a full Git object id")
    if not args.message or "\n" in args.message or len(args.message) > 200:
        raise AgentRuntimeError("commit message must be one bounded non-empty line")
    branch = _git_text(root, "branch", "--show-current")
    if branch in {"", "main", "dev"}:
        raise AgentRuntimeError("commit requires a non-release task branch")

    with _git_lifecycle_lock(root):
        if _git_text(root, "rev-parse", "HEAD") != args.expected_head:
            raise AgentRuntimeError("commit parent changed before mutation")
        staged = sorted(
            _git_nul_paths(
                root,
                "diff",
                "--cached",
                "--name-only",
                "--diff-filter=ACDMRTUXB",
                "-z",
            )
        )
        if staged != expected_paths:
            raise AgentRuntimeError("commit staged paths do not match the sealed path set")
        unstaged = _git_capture(root, "diff", "--name-only", "-z")
        untracked = _git_capture(
            root, "ls-files", "--others", "--exclude-standard", "-z"
        )
        if unstaged or untracked:
            raise AgentRuntimeError("commit worktree has unsealed unstaged or untracked changes")
        expected_tree = _git_text(root, "write-tree")
        _git_capture(
            root,
            "commit",
            "--no-gpg-sign",
            "-m",
            args.message,
            timeout=60,
        )
        new_head = _git_text(root, "rev-parse", "HEAD")
        if new_head == args.expected_head:
            raise AgentRuntimeError("commit did not advance the task branch")
        if _git_text(root, "rev-parse", f"{new_head}^1") != args.expected_head:
            raise AgentRuntimeError("commit parent postcondition changed")
        if _git_text(root, "rev-parse", f"{new_head}^{{tree}}") != expected_tree:
            raise AgentRuntimeError("commit tree does not match the sealed index")
        committed_paths = sorted(
            _git_nul_paths(
                root,
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                "-z",
                new_head,
            )
        )
        if committed_paths != expected_paths:
            raise AgentRuntimeError("commit path postcondition changed")
        _require_clean_worktree(root, label="committed")

    print(
        json.dumps(
            {
                "schema": "sulde-git-lifecycle-result-v1",
                "action": "commit",
                "worktree": str(root),
                "branch": branch,
                "parent": args.expected_head,
                "head": new_head,
                "tree": expected_tree,
                "paths": expected_paths,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def merge_worktree(args: argparse.Namespace) -> int:
    root = validated_root(args.worktree)
    expected_paths = _canonical_git_lifecycle_paths(root, list(args.path))
    if not _GIT_OID_RE.fullmatch(args.expected_target_head) or not _GIT_OID_RE.fullmatch(
        args.expected_source_head
    ):
        raise AgentRuntimeError("merge heads must be full Git object ids")
    if args.target_branch not in {"dev", "main"}:
        raise AgentRuntimeError("merge target must be dev or main")
    if args.target_branch == "main" and args.source_ref != "dev":
        raise AgentRuntimeError("main may only fast-forward from dev")
    if args.target_branch == "dev" and not re.fullmatch(
        r"(?:fix|task|feature|repair)/[A-Za-z0-9][A-Za-z0-9._/-]{0,180}",
        args.source_ref,
    ):
        raise AgentRuntimeError("dev may only fast-forward from a task branch")
    if any(marker in args.source_ref for marker in ("..", "@{", "//")):
        raise AgentRuntimeError("merge source ref is not canonical")

    with _git_lifecycle_lock(root):
        if _git_text(root, "branch", "--show-current") != args.target_branch:
            raise AgentRuntimeError("merge target branch binding changed")
        if _git_text(root, "rev-parse", "HEAD") != args.expected_target_head:
            raise AgentRuntimeError("merge target head changed before mutation")
        source_head = _git_text(
            root, "rev-parse", "--verify", f"refs/heads/{args.source_ref}^{{commit}}"
        )
        if source_head != args.expected_source_head:
            raise AgentRuntimeError("merge source head changed before mutation")
        records = _worktree_records(root)
        source_record = next(
            (
                record
                for record in records
                if record.get("branch") == f"refs/heads/{args.source_ref}"
            ),
            None,
        )
        if source_record is not None:
            _require_clean_worktree(
                validated_root(Path(source_record["worktree"])), label="source"
            )
        _require_clean_worktree(root, label="merge target")
        changed_paths = sorted(
            _git_nul_paths(
                root,
                "diff",
                "--name-only",
                "-z",
                args.expected_target_head,
                args.expected_source_head,
            )
        )
        if changed_paths != expected_paths:
            raise AgentRuntimeError("merge diff paths do not match the sealed path set")
        ancestor = subprocess.run(
            [
                "git", "-C", str(root), "merge-base", "--is-ancestor",
                args.expected_target_head, args.expected_source_head,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        if ancestor.returncode != 0:
            raise AgentRuntimeError("merge is not a fast-forward")
        _git_capture(
            root,
            "merge",
            "--ff-only",
            "--no-edit",
            args.expected_source_head,
            timeout=60,
        )
        if _git_text(root, "rev-parse", "HEAD") != args.expected_source_head:
            raise AgentRuntimeError("merge head postcondition changed")
        materialization = None
        _require_clean_worktree(root, label="merged")

    print(
        json.dumps(
            {
                "schema": "sulde-git-lifecycle-result-v1",
                "action": "merge",
                "worktree": str(root),
                "target_branch": args.target_branch,
                "source_ref": args.source_ref,
                "before": args.expected_target_head,
                "head": args.expected_source_head,
                "paths": expected_paths,
                "completion_permissions": materialization,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0



def _full_clone_control_source_matches(root: Path, control: Path) -> bool:
    try:
        root_common = Path(_git_common_directory(root, test_mode=False))
        lexical_git = root / ".git"
        internal_git = lexical_git.resolve(strict=True)
        if (
            root_common != internal_git
            or lexical_git.is_symlink()
            or not internal_git.is_dir()
        ):
            return False
        urls = [
            value.strip()
            for value in _git_probe(
                root, "remote", "get-url", "--all", "sulde-source"
            ).splitlines()
            if value.strip()
        ]
        if len(urls) != 1:
            return False
        source = Path(urls[0]).expanduser().resolve(strict=True)
        source_top = Path(
            _git_probe(source, "rev-parse", "--show-toplevel")
        ).resolve(strict=True)
        if source != source_top:
            return False
        source_common = Path(
            _git_probe(source, "rev-parse", "--git-common-dir")
        )
        if not source_common.is_absolute():
            source_common = source / source_common
        control_common = Path(
            _git_probe(control, "rev-parse", "--git-common-dir")
        )
        if not control_common.is_absolute():
            control_common = control / control_common
        return source_common.resolve(strict=True) == control_common.resolve(strict=True)
    except (AgentRuntimeError, OSError, RuntimeError):
        return False


def coordinator_control_root(
    root: Path,
    supplied: Path | None,
    *,
    test_mode: bool,
) -> Path:
    if supplied is None:
        if not test_mode:
            raise AgentRuntimeError("run requires --control-root authority")
        return root / "guardian-program"
    lexical = _lexical_absolute(supplied)
    if lexical.is_symlink():
        raise AgentRuntimeError("coordinator control root must not be a symlink")
    control = lexical if os.name == "nt" else lexical.resolve(strict=True)
    if control.name != "guardian-program":
        raise AgentRuntimeError("coordinator control root must be guardian-program/")
    if os.name == "nt":
        try:
            control = _windows_control.control_root(control)
        except (OSError, ValueError) as error:
            raise AgentRuntimeError("native coordinator control root rejected: " + str(error)) from error
    else:
        metadata = control.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or (hasattr(os, "getuid") and metadata.st_uid != os.getuid())
            or stat.S_IMODE(metadata.st_mode) & 0o022
        ):
            raise AgentRuntimeError("coordinator control root owner or mode is unsafe")
    if not test_mode:
        worktree_common = Path(_git_probe(root, "rev-parse", "--git-common-dir"))
        control_common = Path(_git_probe(control, "rev-parse", "--git-common-dir"))
        if not worktree_common.is_absolute():
            worktree_common = (root / worktree_common).resolve()
        if not control_common.is_absolute():
            control_common = (control / control_common).resolve()
        if (
            worktree_common != control_common
            and not _full_clone_control_source_matches(root, control)
        ):
            raise AgentRuntimeError(
                "control root is not authenticated by the worktree Git source"
            )
    return control


def _validate_owned_path_against_worktree(root: Path, value: str) -> None:
    subtree = value.endswith("/**")
    lexical = value[:-3] if subtree else value
    target = root / lexical
    current = root
    for part in Path(lexical).parts:
        current = current / part
        if os.path.lexists(current) and current.is_symlink():
            raise AgentRuntimeError(f"owned path parent chain contains a symlink: {value}")
    anchor = target if target.exists() else target.parent
    try:
        resolved = anchor.resolve(strict=True)
        resolved_root = root.resolve(strict=True)
    except OSError as error:
        raise AgentRuntimeError(f"owned path parent is unavailable: {value}") from error
    try:
        # macOS exposes /var as a lexical alias of /private/var.  Compare
        # both sides in the same physical identity layer; otherwise a valid
        # descendant under the host default TMPDIR is rejected as escaped.
        resolved.relative_to(resolved_root)
    except ValueError as error:
        raise AgentRuntimeError(f"owned path escaped the worktree: {value}") from error
    if target.is_symlink():
        raise AgentRuntimeError(f"owned path must not be a symlink: {value}")
    if target.is_file() and target.lstat().st_nlink != 1:
        raise AgentRuntimeError(f"owned path hardlink count must be one: {value}")
    if subtree and target.exists() and not target.is_dir():
        raise AgentRuntimeError(f"owned subtree root is not a directory: {value}")


def _expected_base_commit(root: Path, *, test_mode: bool) -> str:
    if test_mode and not os.path.lexists(root / ".git"):
        return "fixture"
    return _git_probe(root, "rev-parse", "HEAD")


def _git_common_directory(root: Path, *, test_mode: bool) -> str:
    if test_mode and not os.path.lexists(root / ".git"):
        return "test-fixture"
    common = Path(_git_probe(root, "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = root / common
    return str(common.resolve(strict=True))


def _opened_directory_identity(path: Path, *, label: str) -> dict[str, Any]:
    """Bind one canonical directory pathname to the inode opened without follow."""
    if os.name == "nt":
        try:
            return _windows_control.directory_identity(path)
        except (OSError, ValueError) as error:
            raise AgentRuntimeError(f"{label} native identity rejected: {error}") from error
    canonical = path.resolve(strict=True)
    if canonical.is_symlink():
        raise AgentRuntimeError(f"{label} must not be a symlink")
    descriptor = -1
    try:
        before = canonical.lstat()
        if not stat.S_ISDIR(before.st_mode) or stat.S_ISLNK(before.st_mode):
            raise AgentRuntimeError(f"{label} is not a real directory")
        descriptor = os.open(
            canonical,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise AgentRuntimeError(f"{label} changed before open")
        rebound = canonical.resolve(strict=True)
        after = rebound.lstat()
        if rebound != canonical or (after.st_dev, after.st_ino) != (
            opened.st_dev,
            opened.st_ino,
        ):
            raise AgentRuntimeError(f"{label} pathname identity changed")
        return {
            "path": str(canonical),
            "device": int(opened.st_dev),
            "inode": int(opened.st_ino),
        }
    except OSError as error:
        raise AgentRuntimeError(
            f"{label} identity cannot be opened safely: {type(error).__name__}"
        ) from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _worktree_identity(root: Path) -> dict[str, Any]:
    return _opened_directory_identity(root, label="worktree")


def _git_common_directory_identity(
    root: Path,
    *,
    test_mode: bool,
) -> dict[str, Any]:
    common = _git_common_directory(root, test_mode=test_mode)
    if common == "test-fixture":
        return {"path": common, "device": 0, "inode": 0}
    return _opened_directory_identity(Path(common), label="Git common-dir")


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _strict_string_list(
    value: Any,
    *,
    label: str,
    allow_empty: bool,
    item_pattern: re.Pattern[str] | None = None,
) -> list[str]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise AgentRuntimeError(f"task definition {label} is invalid")
    if any(
        not isinstance(item, str)
        or not item.strip()
        or (item_pattern is not None and item_pattern.fullmatch(item) is None)
        for item in value
    ):
        raise AgentRuntimeError(f"task definition {label} contains an invalid item")
    if len(set(value)) != len(value):
        raise AgentRuntimeError(f"task definition {label} contains duplicates")
    return list(value)


def _canonical_brief_relative_identity(value: Any) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise AgentRuntimeError("task definition brief relative identity is invalid")
    parts = value.split("/")
    if (
        len(parts) != 2
        or parts[0] != "briefs"
        or parts[1] in {"", ".", ".."}
        or any(marker in parts[1] for marker in ("/", "\\", "*", "?", "[", "]", "{"))
    ):
        raise AgentRuntimeError(
            "task definition brief must identify one direct briefs/ child"
        )
    return value


def _parse_task_definition(
    payload: bytes,
    root: Path,
    *,
    expected_task_id: str | None,
    test_mode: bool,
) -> tuple[dict[str, Any], list[str]]:
    try:
        task = json.loads(payload.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise AgentRuntimeError("task definition is invalid JSON") from error
    if not isinstance(task, dict) or task.get("schema") != TASK_V1_SCHEMA:
        raise AgentRuntimeError("task definition schema is unsupported")
    if set(task) != TASK_V1_FIELDS:
        missing = sorted(TASK_V1_FIELDS - set(task))
        extra = sorted(set(task) - TASK_V1_FIELDS)
        raise AgentRuntimeError(
            "task definition fields do not match strict task-v1"
            f" (missing={missing}, extra={extra})"
        )
    task_id = task.get("task_id")
    if not isinstance(task_id, str) or re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id
    ) is None:
        raise AgentRuntimeError("task definition task ID is invalid")
    if expected_task_id is not None and task_id != expected_task_id:
        raise AgentRuntimeError("task definition task ID does not match --task-id")
    for field in ("title", "owner"):
        value = task.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            raise AgentRuntimeError(f"task definition {field} is invalid")
    if task.get("capability_tier") not in {"light", "balanced", "deep"}:
        raise AgentRuntimeError("task definition capability_tier is invalid")
    base_commit = task.get("base_commit")
    if not isinstance(base_commit, str) or (
        base_commit != "fixture"
        and re.fullmatch(r"[0-9a-f]{40}", base_commit) is None
    ):
        raise AgentRuntimeError("task definition base commit is invalid")
    if task.get("base_commit") != _expected_base_commit(root, test_mode=test_mode):
        raise AgentRuntimeError("task definition base commit does not match worktree HEAD")
    task_id_pattern = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
    depends_on = _strict_string_list(
        task.get("depends_on"),
        label="depends_on",
        allow_empty=True,
        item_pattern=task_id_pattern,
    )
    supersedes = _strict_string_list(
        task.get("supersedes"),
        label="supersedes",
        allow_empty=True,
        item_pattern=task_id_pattern,
    )
    if task_id in depends_on or task_id in supersedes:
        raise AgentRuntimeError("task definition cannot depend on or supersede itself")
    if set(depends_on) & set(supersedes):
        raise AgentRuntimeError(
            "task definition dependency and supersession fields overlap"
        )
    task_paths = task.get("owned_paths")
    if not isinstance(task_paths, list) or not task_paths:
        raise AgentRuntimeError("task definition has no owned_paths")
    if any(not isinstance(item, str) for item in task_paths):
        raise AgentRuntimeError("task definition owned_paths contain a non-string")
    parsed = [_canonical_owned_path(item) for item in task_paths]
    if len(set(parsed)) != len(parsed):
        raise AgentRuntimeError("task definition owned_paths contain duplicates")
    for path in parsed:
        _validate_owned_path_against_worktree(root, path)
    _strict_string_list(
        task.get("requirements"),
        label="requirements",
        allow_empty=True,
    )
    _strict_string_list(
        task.get("acceptance"),
        label="acceptance",
        allow_empty=False,
    )
    evidence_gates = task.get("evidence_gates")
    if not isinstance(evidence_gates, dict) or set(evidence_gates) != (
        TASK_V1_EVIDENCE_GATES
    ):
        raise AgentRuntimeError("task definition evidence_gates are invalid")
    for gate in sorted(TASK_V1_EVIDENCE_GATES):
        _strict_string_list(
            evidence_gates.get(gate),
            label=f"evidence_gates.{gate}",
            allow_empty=False,
            item_pattern=re.compile(r"[a-z][a-z0-9_]*"),
        )
    return task, parsed


def execution_binding_envelope(
    *,
    task_payload: bytes,
    task: dict[str, Any],
    brief_relative_path: str,
    brief_sha256: str,
    root: Path,
    owned_paths: list[str],
    test_mode: bool,
) -> dict[str, Any]:
    relative = _canonical_brief_relative_identity(brief_relative_path)
    if _SHA256_RE.fullmatch(brief_sha256) is None:
        raise AgentRuntimeError("execution binding brief SHA-256 is invalid")
    return {
        "schema": EXECUTION_BINDING_SCHEMA,
        "task_definition_sha256": hashlib.sha256(task_payload).hexdigest(),
        "brief": {"relative_path": relative, "sha256": brief_sha256},
        "worktree": _worktree_identity(root),
        "git_common_dir": _git_common_directory_identity(
            root,
            test_mode=test_mode,
        ),
        "task_id": task["task_id"],
        "base_commit": task["base_commit"],
        "owned_paths": list(owned_paths),
        "path_schema": "canonical-worktree-relative-v1",
    }


def execution_binding_digest(binding: dict[str, Any]) -> str:
    if not isinstance(binding, dict) or set(binding) != EXECUTION_BINDING_FIELDS:
        raise AgentRuntimeError("execution binding envelope fields are invalid")
    return hashlib.sha256(_canonical_json_bytes(binding)).hexdigest()


def execution_binding_artifact(binding: dict[str, Any]) -> tuple[bytes, str]:
    digest = execution_binding_digest(binding)
    artifact = {
        "schema": EXECUTION_BINDING_ARTIFACT_SCHEMA,
        "binding": binding,
        "binding_sha256": digest,
    }
    return _canonical_json_bytes(artifact) + b"\n", digest


def parse_execution_binding_artifact(
    payload: bytes,
) -> tuple[dict[str, Any], str]:
    try:
        artifact = json.loads(payload.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise AgentRuntimeError("execution binding artifact is invalid JSON") from error
    if (
        not isinstance(artifact, dict)
        or set(artifact) != {"schema", "binding", "binding_sha256"}
        or artifact.get("schema") != EXECUTION_BINDING_ARTIFACT_SCHEMA
        or not isinstance(artifact.get("binding"), dict)
    ):
        raise AgentRuntimeError("execution binding artifact fields are invalid")
    binding = artifact["binding"]
    digest = execution_binding_digest(binding)
    if artifact.get("binding_sha256") != digest:
        raise AgentRuntimeError("execution binding canonical digest drifted")
    return binding, digest


def validate_execution_binding(
    payload: bytes,
    *,
    expected: dict[str, Any],
) -> str:
    binding, digest = parse_execution_binding_artifact(payload)
    if binding != expected:
        raise AgentRuntimeError("execution binding envelope drifted")
    return digest


def read_task_authority(
    args: argparse.Namespace,
    root: Path,
    control_root: Path,
    *,
    brief_origin: str,
    test_mode: bool,
) -> tuple[bytes, dict[str, Any], list[str], str, Path]:
    explicit_paths = [_canonical_owned_path(item) for item in (args.owned_path or [])]
    if args.task_definition is None:
        if not test_mode:
            raise AgentRuntimeError("run requires a digest-bound --task-definition")
        paths = explicit_paths or ["base.txt"]
        for path in paths:
            _validate_owned_path_against_worktree(root, path)
        task = {
            "schema": TASK_V1_SCHEMA,
            "task_id": args.task_id or "test-fixture",
            "title": "Test fixture task",
            "owner": "test-runtime",
            "capability_tier": "light",
            "base_commit": _expected_base_commit(root, test_mode=test_mode),
            "depends_on": [],
            "supersedes": [],
            "owned_paths": list(dict.fromkeys(paths)),
            "requirements": [],
            "acceptance": ["fixture provider completes"],
            "evidence_gates": {
                "implemented": ["task_report"],
                "task_verified": ["targeted_tests"],
                "integrated": ["integration_tests"],
                "system_verified": ["system_tests"],
            },
        }
        payload = (
            json.dumps(task, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        return payload, task, task["owned_paths"], "test-fixture", _lexical_absolute(args.brief)
    if args.task_definition_sha256 is None:
        raise AgentRuntimeError("task definition requires --task-definition-sha256")
    candidate = _lexical_absolute(args.task_definition)
    external_parent = control_root / "task-definitions"
    local_parent = root / STATE_DIRECTORY
    candidate_parent = candidate.parent.resolve(strict=True)
    if candidate_parent == external_parent.resolve(strict=True):
        local = False
        allowed_parent = external_parent
        origin = "external_import"
    elif local_parent.is_dir() and candidate_parent == local_parent.resolve(strict=True):
        local = True
        allowed_parent = local_parent
        origin = "local_reuse"
    else:
        raise AgentRuntimeError(
            "task definition must be a direct child of control-root task-definitions/ or .codex-agent"
        )
    payload, digest, opened = safe_control_read(
        candidate,
        allowed_parent=allowed_parent,
        expected_sha256=args.task_definition_sha256,
        local_static_copy=local,
    )
    if not isinstance(args.task_id, str) or not args.task_id:
        raise AgentRuntimeError("run requires --task-id authority")
    if local != (brief_origin == "local_reuse"):
        raise AgentRuntimeError("task definition and brief authority origins do not match")
    task, parsed = _parse_task_definition(
        payload,
        root,
        expected_task_id=args.task_id,
        test_mode=test_mode,
    )
    if not local and candidate.name != f"{args.task_id}.json":
        raise AgentRuntimeError("task definition filename does not match the task ID")
    if explicit_paths and explicit_paths != parsed:
        raise AgentRuntimeError("--owned-path does not match task definition")
    return payload, task, parsed, origin + ":" + digest, opened


_FULL_CLONE_ACTION = (
    "provision a full clone execution root with internal .git "
    "(for example via `agent-runtime.py provision-worktree`) and retry"
)


def _validated_profile_owned_paths(owned_paths: Any) -> list[str]:
    if not isinstance(owned_paths, list) or not owned_paths:
        raise AgentRuntimeError("invalid Codex permission profile: owned_paths must be a non-empty list")
    validated: list[str] = []
    for raw in owned_paths:
        if type(raw) is not str or not raw:
            raise AgentRuntimeError("invalid Codex permission profile: owned path must be a non-empty string")
        normalized = raw[:-3] if raw.endswith("/**") else raw
        if (
            not normalized
            or normalized.startswith("/")
            or "\\" in raw
            or any(ch in raw for ch in "\x00\r\n")
            or any(part in {"", ".", ".."} for part in normalized.split("/"))
            or any(ch in normalized for ch in "*?[]")
            or normalized == ".git"
            or normalized.startswith(".git/")
            or normalized == STATE_DIRECTORY
            or normalized.startswith(STATE_DIRECTORY + "/")
        ):
            raise AgentRuntimeError(f"invalid Codex permission profile: unsupported owned path: {raw!r}")
        validated.append(raw)
    if len(set(validated)) != len(validated):
        raise AgentRuntimeError("invalid Codex permission profile: duplicate owned path")
    return validated


def codex_permission_config(
    owned_paths: list[str],
    *,
    worktree: Path | None = None,
    git_common_dir: Path | None = None,
) -> list[str]:
    if (worktree is None) != (git_common_dir is None):
        raise CodexGitLayoutError(
            "Codex Git layout validation requires both worktree and common-dir"
        )
    if worktree is not None and git_common_dir is not None:
        validate_codex_git_layout(worktree, git_common_dir, owned_paths)
    paths = _validated_profile_owned_paths(owned_paths)
    profile_name = "sulde-owned-paths"
    workspace_rules = ['"."="read"'] + [
        json.dumps(path, ensure_ascii=False) + '="write"' for path in paths
    ]
    profile = (
        '{filesystem={":minimal"="read",":tmpdir"="deny",'
        '":slash_tmp"="deny",":workspace_roots"={'
        + ",".join(workspace_rules)
        + '}},network={enabled=false}}'
    )
    return [
        "-c",
        "default_permissions=" + json.dumps(profile_name, ensure_ascii=True),
        "-c",
        "permissions." + profile_name + "=" + profile,
    ]


def validate_codex_git_layout(
    worktree: Path,
    git_common_dir: Path,
    owned_paths: list[str],
) -> tuple[str, str]:
    """Fail closed unless paths describe one physical, non-symlink full clone."""
    lexical_worktree = str(worktree).rstrip("/")
    lexical_common = str(git_common_dir).rstrip("/")
    if not lexical_worktree.startswith("/") or not lexical_common.startswith("/"):
        raise AgentRuntimeError("invalid Codex Git layout facts: paths must be absolute")
    if lexical_common != lexical_worktree + "/.git":
        raise CodexGitLayoutError(
            "unsupported Codex Git layout: linked worktree or external Git "
            f"common-dir; {_FULL_CLONE_ACTION}"
        )
    worktree_path = Path(lexical_worktree)
    common_path = Path(lexical_common)
    try:
        worktree_metadata = worktree_path.lstat()
        common_metadata = common_path.lstat()
        resolved_worktree = worktree_path.resolve(strict=True)
        resolved_common = common_path.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise CodexGitLayoutError(
            "unsupported Codex Git layout: workspace or .git is unavailable; "
            f"{_FULL_CLONE_ACTION}"
        ) from error
    if (
        not stat.S_ISDIR(worktree_metadata.st_mode)
        or stat.S_ISLNK(worktree_metadata.st_mode)
        or not stat.S_ISDIR(common_metadata.st_mode)
        or stat.S_ISLNK(common_metadata.st_mode)
        or resolved_common.parent != resolved_worktree
    ):
        raise CodexGitLayoutError(
            "unsupported Codex Git layout: workspace or .git contains a "
            f"symlink/non-directory alias; {_FULL_CLONE_ACTION}"
        )
    for value in _validated_profile_owned_paths(owned_paths):
        lexical = value[:-3] if value.endswith("/**") else value
        target = worktree_path / lexical
        current = worktree_path
        for part in Path(lexical).parts:
            current /= part
            if os.path.lexists(current) and current.is_symlink():
                raise CodexGitLayoutError(
                    "unsupported Codex owned path layout: symlink in "
                    f"{value!r}; {_FULL_CLONE_ACTION}"
                )
        anchor = target if target.exists() else target.parent
        try:
            resolved_anchor = anchor.resolve(strict=True)
            resolved_anchor.relative_to(resolved_worktree)
        except (OSError, RuntimeError, ValueError) as error:
            raise CodexGitLayoutError(
                "unsupported Codex owned path layout: path escapes or has "
                f"an unavailable parent: {value!r}"
            ) from error
    return str(resolved_worktree), str(resolved_common)


def permission_profile_spec() -> dict[str, Any]:
    """Return the installed, versioned rule used to render task profiles."""
    return {
        "schema": "sulde-codex-permission-profile-spec-v1",
        "spec_version": PERMISSION_PROFILE_SPEC_VERSION,
        "profile_name": "sulde-owned-paths",
        "codex_parent_sandbox": "danger-full-access",
        "command_boundary": "pre-tool-use-updated-input-single-seatbelt-v1",
        "shell_startup_policy": "sealed-empty-zdotdir-v1",
        "non_command_write_tools": "deny",
        "filesystem_default_write": "deny",
        "owned_path_permission": "literal-file-write-star",
        "scratch_permission": "codex-agent-native-command-scratch-subpath",
        "network_enabled": False,
        "path_rendering": "physical-canonical-exact-owned-full-clone-v4",
        "native_destructive_boundary": "global-file-write-star-deny-v1",
    }


def permission_profile_spec_sha256() -> str:
    return hashlib.sha256(_canonical_json_bytes(permission_profile_spec())).hexdigest()


def codex_help_contract() -> dict[str, Any]:
    return {
        "schema": "sulde-codex-cli-help-contract-v1",
        "codex_version": AUDITED_CODEX_VERSION,
        "global_required": ["--config", "--strict-config"],
        "exec_required": [
            "--ignore-user-config",
            "--ignore-rules",
            "--dangerously-bypass-hook-trust",
            "--config",
            "--strict-config",
        ],
        "app_server_required": ["--config", "--strict-config", "--listen"],
        "initialize_protocol": "jsonl-stdio-v1",
    }


def codex_help_contract_sha256() -> str:
    return hashlib.sha256(_canonical_json_bytes(codex_help_contract())).hexdigest()


def _regular_file_sha256(path: Path, *, label: str) -> str:
    try:
        metadata = path.lstat()
        if path.is_symlink() or not stat.S_ISREG(metadata.st_mode):
            raise AgentRuntimeError(f"{label} is not a sealed regular file: {path}")
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        raise AgentRuntimeError(f"cannot read sealed {label}: {path}: {error}") from error


def _installed_runtime_tree_sha256(root: Path) -> str:
    if root.is_symlink() or not root.is_dir():
        raise AgentRuntimeError(f"installed runtime tree is unavailable: {root}")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise AgentRuntimeError(f"installed runtime contains a symlink: {path}")
        relative_parts = path.relative_to(root).parts
        if "__pycache__" in relative_parts or path.suffix.casefold() == ".pyc":
            raise AgentRuntimeError(f"installed runtime contains Python bytecode: {path}")
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


_NATIVE_AUTHORITY_FIELDS = {
    "schema",
    "spec_version",
    "provider",
    "production_codex_executable",
    "production_codex_resolved_executable",
    "codex_version",
    "codex_executable_sha256",
    "codex_help_contract_sha256",
    "codex_help_observation_sha256",
    "permission_profile_spec_version",
    "permission_profile_spec_sha256",
    "agent_runtime_path",
    "agent_runtime_sha256",
    "codex_cli_contract_path",
    "codex_cli_contract_sha256",
    "runtime_generation",
    "runtime_tree_sha256",
    "authority_sha256",
}


def native_authority_sha256(authority: dict[str, Any]) -> str:
    unsigned = dict(authority)
    supplied = unsigned.pop("authority_sha256", None)
    if supplied is not None and not isinstance(supplied, str):
        raise AgentRuntimeError("installed native authority digest is invalid")
    return hashlib.sha256(_canonical_json_bytes(unsigned)).hexdigest()


def load_installed_native_authority() -> dict[str, Any]:
    """Load and independently verify the only production launch authority."""
    kb_home = Path(
        os.environ.get(
            "SULDE_KB_HOME",
            str(Path.home() / ".sulde" / "data" / "kb"),
        )
    ).expanduser()
    descriptor_path = kb_home / DEPLOYMENT_GENERATION_NAME
    try:
        raw = descriptor_path.read_bytes()
        deployment = json.loads(raw.decode("utf-8", "strict"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise AgentRuntimeError(
            f"installed deployment descriptor is unavailable: {descriptor_path}: {error}"
        ) from error
    if not isinstance(deployment, dict) or (
        deployment.get("schema") != DEPLOYMENT_GENERATION_SCHEMA
        or deployment.get("schema_version") != 1
        or deployment.get("provider") != "codex"
    ):
        raise AgentRuntimeError("installed deployment descriptor envelope is invalid")
    authority = deployment.get("native_runtime_authority")
    if not isinstance(authority, dict) or set(authority) != _NATIVE_AUTHORITY_FIELDS:
        raise AgentRuntimeError("installed native runtime authority fields are invalid")
    if (
        authority.get("schema") != NATIVE_AUTHORITY_SCHEMA
        or authority.get("spec_version") != NATIVE_AUTHORITY_SPEC_VERSION
        or authority.get("provider") != "codex"
        or authority.get("codex_version") != AUDITED_CODEX_VERSION
        or authority.get("codex_help_contract_sha256")
        != codex_help_contract_sha256()
        or not isinstance(authority.get("codex_help_observation_sha256"), str)
        or _SHA256_RE.fullmatch(authority["codex_help_observation_sha256"]) is None
        or authority.get("permission_profile_spec_version")
        != PERMISSION_PROFILE_SPEC_VERSION
        or authority.get("permission_profile_spec_sha256")
        != permission_profile_spec_sha256()
        or authority.get("runtime_generation") != deployment.get("generation")
        or authority.get("runtime_tree_sha256")
        != deployment.get("runtime_tree_sha256")
        or authority.get("authority_sha256") != native_authority_sha256(authority)
        or deployment.get("native_runtime_authority_sha256")
        != authority.get("authority_sha256")
    ):
        raise AgentRuntimeError("installed native runtime authority drifted")
    runtime_root = Path(str(deployment.get("runtime_root", "")))
    current_runtime_root = Path(__file__).resolve().parents[2]
    if runtime_root != current_runtime_root:
        raise AgentRuntimeError("agent runtime is not from the installed generation")
    if _installed_runtime_tree_sha256(runtime_root) != authority["runtime_tree_sha256"]:
        raise AgentRuntimeError("installed runtime generation bytes drifted")
    expected_runtime = runtime_root / "scripts" / "kb" / "agent-runtime.py"
    expected_contract = runtime_root / "scripts" / "kb" / "codex_cli_contract.py"
    try:
        resolved_codex = bound_codex_executable(authority)
    except CodexCliContractError as error:
        raise AgentRuntimeError(str(error)) from error
    if (
        Path(authority["agent_runtime_path"]) != expected_runtime
        or Path(authority["codex_cli_contract_path"]) != expected_contract
        or _regular_file_sha256(expected_runtime, label="agent runtime")
        != authority["agent_runtime_sha256"]
        or _regular_file_sha256(expected_contract, label="Codex CLI contract")
        != authority["codex_cli_contract_sha256"]
        or authority["production_codex_resolved_executable"] != str(resolved_codex)
        or _regular_file_sha256(resolved_codex, label="Codex executable")
        != authority["codex_executable_sha256"]
    ):
        raise AgentRuntimeError(
            "installed runtime, shared contract, or Codex digest drifted"
        )
    return authority


def codex_profile_command(command: list[str], owned_paths: list[str]) -> list[str]:
    return _codex_profile_command_with_arguments(
        command,
        codex_permission_config(owned_paths),
    )


def _codex_profile_command_with_arguments(
    command: list[str],
    profile_arguments: list[str],
) -> list[str]:
    result = list(command)
    if "--sandbox" in result:
        index = result.index("--sandbox")
        del result[index : index + 2]
    result = [
        item
        for item in result
        if item not in {"--ignore-user-config", "--strict-config"}
    ]
    if any("sandbox_mode" in item for item in result):
        raise AgentRuntimeError("permission profile cannot be combined with sandbox_mode")
    if len(result) < 2 or result[1] != "exec":
        raise AgentRuntimeError("Codex task command has an unsupported CLI shape")
    result[2:2] = [
        "--ignore-user-config",
        "--strict-config",
        *profile_arguments,
    ]
    return result


def _codex_app_server_initialize(
    command: list[str],
    *,
    initialize_request: str,
    initialized_notification: str,
    cwd: Path | None,
    environment: dict[str, str],
    timeout: float = 10,
) -> subprocess.CompletedProcess[str]:
    """Perform the app-server initialize exchange without racing stdin EOF."""
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=environment,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    stdout_lines: list[str] = []
    stderr_parts: list[str] = []
    responses: Queue[str | None] = Queue()

    def read_stdout() -> None:
        try:
            for line in iter(process.stdout.readline, ""):
                stdout_lines.append(line)
                responses.put(line)
        finally:
            responses.put(None)

    def read_stderr() -> None:
        stderr_parts.append(process.stderr.read())

    stdout_reader = threading.Thread(target=read_stdout, daemon=True)
    stderr_reader = threading.Thread(target=read_stderr, daemon=True)
    stdout_reader.start()
    stderr_reader.start()
    deadline = time.monotonic() + timeout
    initialized = False
    timed_out = False
    try:
        process.stdin.write(initialize_request)
        process.stdin.flush()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                line = responses.get(timeout=min(0.1, remaining))
            except Empty:
                if process.poll() is not None:
                    break
                continue
            if line is None:
                break
            try:
                response = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(response, dict)
                and response.get("id") == 0
                and isinstance(response.get("result"), dict)
                and "error" not in response
            ):
                initialized = True
                process.stdin.write(initialized_notification)
                process.stdin.flush()
                break
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass

    remaining = max(0.0, deadline - time.monotonic())
    try:
        process.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)
    stdout_reader.join(timeout=1)
    stderr_reader.join(timeout=1)
    stdout = "".join(stdout_lines)
    stderr = "".join(stderr_parts)
    process.stdout.close()
    process.stderr.close()
    if timed_out and not initialized:
        raise subprocess.TimeoutExpired(
            command,
            timeout,
            output=stdout,
            stderr=stderr,
        )
    return subprocess.CompletedProcess(
        command,
        int(process.returncode if process.returncode is not None else -1),
        stdout,
        stderr,
    )


def _probe_codex_version_and_help(
    executable: str,
    probe_spec: Any,
    *,
    installed_authority: dict[str, Any] | None,
) -> str:
    version = subprocess.run(
        [executable, "--version"],
        input=probe_spec.stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
        env=probe_spec.environment,
    )
    # Codex may emit a non-fatal PATH-alias warning on stderr when the
    # enclosing sandbox cannot update its alias directory.  Executable
    # identity is independently digest/path bound; version identity is the
    # exact stdout contract and must not be contaminated by diagnostics.
    version_surface = successful_version_identity(
        version.returncode, version.stdout
    )
    if version_surface != AUDITED_CODEX_VERSION:
        raise AgentRuntimeError(
            f"Codex CLI version is not exactly audited {AUDITED_CODEX_VERSION}"
        )
    global_help = subprocess.run(
        [executable, "--help"],
        input=probe_spec.stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
        env=probe_spec.environment,
    )
    exec_help = subprocess.run(
        [executable, "exec", "--help"],
        input=probe_spec.stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
        env=probe_spec.environment,
    )
    app_help = subprocess.run(
        [executable, "app-server", "--help"],
        input=probe_spec.stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
        env=probe_spec.environment,
    )
    try:
        canonical_surfaces, help_observation_sha256 = (
            canonical_codex_help_observation(
                (
                    (
                        global_help.returncode,
                        global_help.stdout,
                        global_help.stderr,
                    ),
                    (exec_help.returncode, exec_help.stdout, exec_help.stderr),
                    (app_help.returncode, app_help.stdout, app_help.stderr),
                )
            )
        )
    except CodexCliContractError as error:
        message = "Codex CLI help surface cannot express the required launch"
        if installed_authority is not None:
            message = "Codex CLI help bytes drifted from installed authority"
        raise AgentRuntimeError(message) from error
    global_surface, exec_surface, app_surface = (
        surface.decode("utf-8", "strict") for surface in canonical_surfaces
    )
    if (
        "--config" not in global_surface
        or "--strict-config" not in global_surface
        or "--ignore-user-config" not in exec_surface
        or "--ignore-rules" not in exec_surface
        or "--dangerously-bypass-hook-trust" not in exec_surface
        or "--config" not in exec_surface
        or "--strict-config" not in exec_surface
        or "--config" not in app_surface
        or "--strict-config" not in app_surface
        or "--listen" not in app_surface
    ):
        raise AgentRuntimeError("Codex CLI help surface cannot express the required launch")
    if (
        installed_authority is not None
        and help_observation_sha256
        != installed_authority.get("codex_help_observation_sha256")
    ):
        raise AgentRuntimeError("Codex CLI help bytes drifted from installed authority")
    return help_observation_sha256


def _probe_codex_exec_profile(
    executable: str,
    profile_arguments: list[str],
    probe_spec: Any,
    *,
    planned_command: list[str] | None,
    worktree: Path | None,
) -> None:
    base_command = planned_command or [
        executable,
        "exec",
        "--ignore-user-config",
        "--ignore-rules",
        "--ephemeral",
        "--skip-git-repo-check",
        "--json",
        "-",
    ]
    exact_exec = _codex_profile_command_with_arguments(
        base_command,
        profile_arguments,
    )
    if exact_exec[-1] != "-":
        raise AgentRuntimeError("Codex task command has no stdin prompt boundary")
    exec_probe_command = [
        *exact_exec[:-1],
        "--dangerously-bypass-hook-trust",
        "-c",
        (
            'hooks.PreToolUse=[{matcher=".*",hooks=['
            '{type="command",command="/usr/bin/true",timeout=1}]}]'
        ),
        "--help",
    ]
    probe = subprocess.run(
        exec_probe_command,
        input=probe_spec.stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
        cwd=worktree,
        env=probe_spec.environment,
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout).strip().splitlines()[:1]
        raise AgentRuntimeError(
            "Codex rejected the exact permission profile before launch"
            + (f": {detail[0]}" if detail else "")
        )


def _probe_codex_app_server_initialize(
    executable: str,
    profile_arguments: list[str],
    *,
    worktree: Path | None,
) -> list[dict[str, Any]]:
    initialize_request = (
        json.dumps(
            {
                "method": "initialize",
                "id": 0,
                "params": {
                    "clientInfo": {
                        "name": "sulde_runtime_preflight",
                        "title": "Sulde runtime preflight",
                        "version": "1",
                    }
                },
            },
            separators=(",", ":"),
        )
        + "\n"
    )
    initialized_notification = (
        json.dumps(
            {"method": "initialized", "params": {}},
            separators=(",", ":"),
        )
        + "\n"
    )
    bootstrap_command = [
        executable,
        "app-server",
        "--strict-config",
        *profile_arguments,
        "--listen",
        "stdio://",
    ]
    initialize_attempts: list[dict[str, Any]] = []
    initialized = False
    with tempfile.TemporaryDirectory(prefix="sulde-codex-preflight-") as parent:
        for attempt in range(1, CODEX_INITIALIZE_MAX_ATTEMPTS + 1):
            codex_home = Path(parent) / f"attempt-{attempt}"
            codex_home.mkdir(mode=0o700)
            probe_environment = os.environ.copy()
            probe_environment["CODEX_HOME"] = str(codex_home)
            try:
                bootstrap = _codex_app_server_initialize(
                    bootstrap_command,
                    initialize_request=initialize_request,
                    initialized_notification=initialized_notification,
                    timeout=10,
                    cwd=worktree,
                    environment=probe_environment,
                )
                response_initialized = False
                for line in bootstrap.stdout.splitlines():
                    try:
                        response = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (
                        isinstance(response, dict)
                        and response.get("id") == 0
                        and isinstance(response.get("result"), dict)
                        and "error" not in response
                    ):
                        response_initialized = True
                        break
                initialize_attempts.append(
                    {
                        "attempt": attempt,
                        "returncode": bootstrap.returncode,
                        "initialized": response_initialized,
                        "stdout_sha256": hashlib.sha256(
                            bootstrap.stdout.encode("utf-8", "strict")
                        ).hexdigest(),
                        "stderr_sha256": hashlib.sha256(
                            bootstrap.stderr.encode("utf-8", "strict")
                        ).hexdigest(),
                    }
                )
                if bootstrap.returncode == 0 and response_initialized:
                    initialized = True
                    break
            except subprocess.TimeoutExpired:
                initialize_attempts.append(
                    {
                        "attempt": attempt,
                        "returncode": None,
                        "initialized": False,
                        "stdout_sha256": hashlib.sha256(b"").hexdigest(),
                        "stderr_sha256": hashlib.sha256(b"").hexdigest(),
                        "timeout": True,
                    }
                )
    if not initialized:
        raise CodexPreflightError(
            "Codex app-server bootstrap/IPC capability is unavailable; "
            "bounded initialize attempts="
            + json.dumps(
                initialize_attempts,
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            ),
            initialize_attempts,
        )
    return initialize_attempts


def codex_capability_preflight(
    executable: str,
    profile_arguments: list[str],
    *,
    test_mode: bool,
    planned_command: list[str] | None = None,
    worktree: Path | None = None,
    installed_authority: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Reject unsupported profile clients before the provider receives a prompt."""
    if test_mode:
        return {
            "supported": True,
            "evidence": "test-fixture-profile-construction",
            "execution_prevented": False,
        }
    if installed_authority is None:
        installed_authority = load_installed_native_authority()
    try:
        bound_executable = bound_codex_executable(installed_authority)
    except CodexCliContractError as error:
        raise AgentRuntimeError(str(error)) from error
    if executable != str(bound_executable):
        raise AgentRuntimeError(
            f"Codex executable is not the installation-bound audited {AUDITED_CODEX_VERSION} target"
        )
    try:
        probe_spec = codex_probe_spec(os.environ)
        help_observation_sha256 = _probe_codex_version_and_help(
            executable,
            probe_spec,
            installed_authority=installed_authority,
        )
        _probe_codex_exec_profile(
            executable,
            profile_arguments,
            probe_spec,
            planned_command=planned_command,
            worktree=worktree,
        )
        initialize_attempts = _probe_codex_app_server_initialize(
            executable,
            profile_arguments,
            worktree=worktree,
        )
    except subprocess.TimeoutExpired as error:
        raise AgentRuntimeError("Codex capability preflight timed out") from error
    return {
        "supported": True,
        "evidence": (
            f"{AUDITED_CODEX_VERSION.replace(' ', '-')}-real-help+strict-profile+hook-parse+"
            "app-server-initialize(exec-local-ignore-user-config;"
            "subcommand-local-strict-config-and-config-overrides)"
        ),
        "execution_prevented": False,
        "help_observation_sha256": help_observation_sha256,
        "initialize_attempts": initialize_attempts,
    }


def _persist_codex_preflight_failure(
    state: Path,
    slug: str,
    error: CodexPreflightError,
) -> dict[str, Any]:
    evidence = {
        "schema": "sulde-codex-preflight-evidence-v1",
        "supported": False,
        "provider_launch_prevented": True,
        "initialize_attempts": error.initialize_attempts,
        "failure_reason": "app_server_initialize_exhausted",
    }
    path = state / f"{slug}.preflight.json"
    encoded = (
        json.dumps(
            evidence,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    )
    atomic_write(path, encoded)
    if path.read_text(encoding="utf-8", errors="strict") != encoded:
        raise AgentRuntimeError("Codex preflight evidence readback drifted")
    return evidence


def _iso_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def build_input_delivered_callback(
    *,
    ledger_path: Path,
    run_id: str,
    provider: str,
    task_id: str,
    state_dir: Path,
    consuming_session_id: str,
    pending_feedback: dict,
    delivery_reason: str,
    consuming_run_id: str,
):
    """Wire the post-stdin-delivery callback (R3-followup 一).

    现状(D1 缺陷,注入收尾轮修复):send_failed 参数被丢弃,失败分支
    也执行成功消费确认 —— 见冻结矩阵 A1/A2。
    """

    def _on_input_delivered(send_failed: str | None = None):
        # 在 stdin 完整写入并关闭后调用。R3-closeout 修复:
        # 发送失败 → 只记录失败事实(账本+registry send_unconfirmed),
        # 不登记消费、不删工件 —— 反馈保留以待恢复/显式决定。
        append_run_ledger_event(
            ledger_path,
            run_id=run_id,
            provider=provider,
            event_type="prediction.feedback_consumed",
            payload={
                "prediction_id": pending_feedback.get("prediction_id"),
                "prediction_version": pending_feedback.get("prediction_version"),
                "verdict": pending_feedback.get("verdict"),
                "request_id": pending_feedback.get("request_id"),
                "delivery_reason": delivery_reason,
                "send_failed": send_failed,
            },
        )
        if send_failed:
            registry_path = Path(state_dir) / "prediction-feedback-consumed.json"
            registry = {"consumed": {}, "send_unconfirmed": {}}
            if registry_path.exists():
                registry = json.loads(registry_path.read_text(encoding="utf-8"))
            registry.setdefault("send_unconfirmed", {})[
                str(pending_feedback.get("request_id"))
            ] = {"send_failed": send_failed, "at": _iso_now()}
            registry_path.parent.mkdir(parents=True, exist_ok=True)
            registry_path.write_text(
                json.dumps(registry, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8")
            return
        prediction_feedback.confirm_feedback_consumed(
            state_dir=state_dir,
            task_id=task_id,
            request_id=str(pending_feedback.get("request_id")),
            consuming_run_id=consuming_run_id,
            consuming_session_id=consuming_session_id,
        )

    return _on_input_delivered


def _resolve_run_authority_and_binding(
    args: argparse.Namespace,
    root: Path,
    *,
    control_root: Path,
    test_mode: bool,
) -> dict[str, Any]:
    brief_payload, brief_text, brief_origin, brief_source = read_brief_authority(
        root,
        args.brief,
        expected_sha256=args.brief_sha256,
        control_root=control_root,
        test_mode=test_mode,
    )
    brief_authority_sha256 = hashlib.sha256(brief_payload).hexdigest()
    external_brief_relative_identity = (
        brief_source.relative_to(control_root).as_posix()
        if brief_origin == "external_import"
        else None
    )
    (
        task_payload,
        task_definition,
        owned_paths,
        task_origin,
        task_source,
    ) = read_task_authority(
        args,
        root,
        control_root,
        brief_origin=brief_origin,
        test_mode=test_mode,
    )
    binding_path = root / STATE_DIRECTORY / f"{args.slug}.task-binding.json"
    if brief_origin == "local_reuse":
        if not os.path.lexists(binding_path):
            if not test_mode or args.task_definition is not None:
                raise AgentRuntimeError(
                    "local retry requires the frozen execution binding artifact"
                )
            brief_relative_identity = f"briefs/{brief_source.name}"
            binding_payload = b""
        else:
            binding_payload, _binding_file_digest, _ = safe_control_read(
                binding_path,
                allowed_parent=root / STATE_DIRECTORY,
                expected_sha256=None,
                local_static_copy=True,
            )
            frozen_binding, _frozen_binding_digest = (
                parse_execution_binding_artifact(binding_payload)
            )
            brief_relative_identity = _canonical_brief_relative_identity(
                frozen_binding.get("brief", {}).get("relative_path")
                if isinstance(frozen_binding.get("brief"), dict)
                else None
            )
    else:
        if external_brief_relative_identity is None:
            raise AgentRuntimeError("external brief relative identity is unavailable")
        brief_relative_identity = external_brief_relative_identity
        binding_payload = b""
    binding = execution_binding_envelope(
        task_payload=task_payload,
        task=task_definition,
        brief_relative_path=brief_relative_identity,
        brief_sha256=brief_authority_sha256,
        root=root,
        owned_paths=owned_paths,
        test_mode=test_mode,
    )
    expected_binding_payload, execution_binding_sha256 = (
        execution_binding_artifact(binding)
    )
    if binding_payload:
        validate_execution_binding(binding_payload, expected=binding)
    else:
        binding_payload = expected_binding_payload
    return {
        "brief_payload": brief_payload,
        "brief_text": brief_text,
        "brief_origin": brief_origin,
        "brief_source": brief_source,
        "brief_relative_identity": brief_relative_identity,
        "task_payload": task_payload,
        "task_definition": task_definition,
        "owned_paths": owned_paths,
        "task_origin": task_origin,
        "task_source": task_source,
        "binding_path": binding_path,
        "binding_payload": binding_payload,
        "execution_binding_sha256": execution_binding_sha256,
    }


def _prepare_run_launch_description(
    args: argparse.Namespace,
    state: Path,
    *,
    provider: str,
    provider_source: str,
    executable: Any,
    test_mode: bool,
    brief_text: str,
    durable_report_relative: str | None,
    command: list[str],
    profile_arguments: list[Any],
    execution_binding_sha256: str,
    task_definition: dict[str, Any],
    engineering_delivery: Any,
    runtime_adapter: dict[str, Any] | None,
) -> tuple[dict[str, Any], str]:
    # C1: one versioned launch description, consumed identically by the
    # pre-launch checks below and by execution (its digest is embedded in the
    # run ledger's first event).  Digest-only: no argv, no prompts.
    provider_executable_evidence = (
        "resolved-native-host"
        if (provider == "codex" and not test_mode)
        else ("resolved" if executable else "")
    )
    launch_preflight_evidence: list[dict[str, str]]
    try:
        launch_preflight_evidence = preflight_launch_description(
            {
                "report_relative_path": f"{STATE_DIRECTORY}/{args.slug}.last.md",
                "report_contract": {
                    "schema": REPORT_CONTRACT_VERSION,
                    "headings": list(report_contract_for_brief(brief_text)["headings"]),
                    "evidence_schema": REPORT_CONTRACT["evidence_schema"],
                },
            },
            state_dir=state,
            provider_executable_evidence=provider_executable_evidence,
        )
    except LaunchPreflightError as error:
        atomic_write(
            state / f"{args.slug}.launch-preflight.json",
            json.dumps(
                preflight_failure_evidence(args.slug, error),
                ensure_ascii=False,
                sort_keys=True,
            )
            + "\n",
        )
        raise AgentRuntimeError(str(error)) from error
    launch_description = build_launch_description(
        provider=provider,
        provider_source=provider_source,
        effort=args.effort,
        report_relative_path=f"{STATE_DIRECTORY}/{args.slug}.last.md",
        durable_report_relative_path=durable_report_relative,
        require_durable_report=(provider == "codex" and not test_mode),
        command_sha256=command_digest_for(command),
        profile_arguments_sha256=(
            hashlib.sha256(
                "\0".join(str(value) for value in profile_arguments).encode(
                    "utf-8", errors="replace"
                )
            ).hexdigest()
            if provider == "codex"
            else None
        ),
        execution_binding_sha256=execution_binding_sha256,
        task_id=task_definition["task_id"],
        base_commit=task_definition["base_commit"],
        report_contract={
            "schema": REPORT_CONTRACT_VERSION,
            "headings": list(report_contract_for_brief(brief_text)["headings"]),
            "evidence_schema": REPORT_CONTRACT["evidence_schema"],
        },
        dependency_checks=launch_preflight_evidence,
        engineering_handoff_sha256=engineering_delivery["handoff_sha256"] if engineering_delivery else None,
        runtime_adapter=runtime_adapter["identity"] if runtime_adapter else None,
    )
    launch_payload, launch_description_sha256 = launch_description_artifact(
        launch_description
    )
    launch_description_path = state / f"{args.slug}.launch.json"
    if launch_description_path.is_file():
        # Same slug + changed launch semantics (provider, effort, brief, task,
        # binding, report contract) is an explicit conflict, not a silent new
        # launch.  A changed provider executable alone is tolerated: recovery
        # flows legitimately swap in a finisher binary.
        try:
            existing_description = parse_launch_description_artifact(
                launch_description_path.read_bytes()
            )[0]
        except LaunchDescriptionError as error:
            raise AgentRuntimeError(
                f"existing launch description is unreadable; resolve the "
                f"state conflict or use a new slug: {error}"
            ) from error
        if launch_description_identity(existing_description) != (
            launch_description_identity(launch_description)
        ):
            raise AgentRuntimeError(
                "launch description changed for this slug since the last "
                "attempt; resolve the state conflict or use a new slug"
            )
    atomic_write_bytes(launch_description_path, launch_payload)
    return launch_description, launch_description_sha256


def _resolve_run_provider_and_controls(
    args: argparse.Namespace,
    root: Path,
    authority: dict[str, Any],
    *,
    test_mode: bool,
) -> dict[str, Any]:
    brief_payload = authority["brief_payload"]
    brief_text = authority["brief_text"]
    brief_source = authority["brief_source"]
    task_payload = authority["task_payload"]
    task_definition = authority["task_definition"]
    owned_paths = authority["owned_paths"]
    task_source = authority["task_source"]
    binding_path = authority["binding_path"]
    binding_payload = authority["binding_payload"]
    execution_binding_sha256 = authority["execution_binding_sha256"]
    # C1: one managed-run provider selection path (runtime_provider), consumed
    # by the launch description below; no inline duplicate chain here.
    runtime_adapter = None
    if getattr(args, "runtime_adapter", None):
        from runtime_adapters import load_config
        runtime_adapter = load_config(args.runtime_adapter)
    requested = args.provider or (None if runtime_adapter else os.environ.get(AGENT_PROVIDER_ENV))
    provider_source = (
        "explicit"
        if args.provider or runtime_adapter
        else "environment"
        if any(
            os.environ.get(name)
            for name in (
                AGENT_PROVIDER_ENV,
                "SULDE_LLM_PROVIDER",
                "SULDE_HOST_PROVIDER",
            )
        )
        else "auto"
    )
    provider, selected_executable = resolve_managed_run_provider(
        requested,
        test_mode=test_mode,
        adapter=runtime_adapter,
    )
    executable = selected_executable
    durable_report_relative: str | None = None
    generation_fence_kb_home: Path | None = None
    if provider == "codex" and not test_mode:
        # R1-03: the finalize-time durable-report authority parse, executed
        # here before any provider interaction.  Identical path, scope, and
        # contract resolution as `_close_canonical_worker_report_authority`;
        # a task that could not be closed properly is refused pre-launch.
        durable_report_relative = _durable_worker_report_relative_path(owned_paths)
    # Sulde does not install a second permission profile or broker Hook.
    # The provider retains its native sandbox and approval surface.
    installed_authority = None
    broker_request = broker_probe_evidence = broker_launch_plan = None
    broker_frozen = broker_terminal = None
    native_zdotdir = None
    profile_arguments = []
    planned_report = root / STATE_DIRECTORY / f"{args.slug}.last.md"
    engineering_delivery = None
    if getattr(args, "engineering_handoff", None):
        try:
            from engineering_contract import EvaluationBudget
            from requirement_evidence import read_json
            from task_closeout import consume_handoff
            engineering_budget = EvaluationBudget(time.monotonic() + 0.05)
            receipt = read_json(root, args.engineering_handoff, engineering_budget)
            engineering_delivery = consume_handoff(receipt, task_id=str(task_definition["task_id"]),
                slug=args.slug, output=planned_report.relative_to(root).as_posix(), root=root, budget=engineering_budget)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print("SULDE ENGINEERING handoff unavailable=" + type(error).__name__, file=sys.stderr)
    command = task_command(
        provider, executable, worktree=root, report=planned_report, effort=args.effort,
        adapter=runtime_adapter,
    )
    state = state_directory(root)
    profile_preflight = {
        "supported": True, "evidence": "native-host-permissions",
        "execution_prevented": False,
    }
    launch_description, launch_description_sha256 = _prepare_run_launch_description(
        args,
        state,
        provider=provider,
        provider_source=provider_source,
        executable=executable,
        test_mode=test_mode,
        brief_text=brief_text,
        durable_report_relative=durable_report_relative,
        command=command,
        profile_arguments=profile_arguments,
        execution_binding_sha256=execution_binding_sha256,
        task_definition=task_definition,
        engineering_delivery=engineering_delivery,
        runtime_adapter=runtime_adapter,
    )
    brief = install_static_brief(
        state,
        args.slug,
        brief_payload,
        source=brief_source,
    )
    frozen_task = install_static_control(
        state,
        f"{args.slug}.task.json",
        task_payload,
        source=task_source,
    )
    frozen_binding = install_static_control(
        state,
        f"{args.slug}.task-binding.json",
        binding_payload,
        source=binding_path if binding_path.exists() else task_source,
    )
    worker_report_contract = report_contract_for_brief(brief_text)
    worker_report_contract["execution_binding_sha256"] = (
        execution_binding_sha256
    )
    worker_report_contract["enforce_current_execution_binding"] = (
        not test_mode
    )
    return {
        "state": state,
        "runtime_adapter": runtime_adapter,
        "provider": provider,
        "executable": executable,
        "durable_report_relative": durable_report_relative,
        "generation_fence_kb_home": generation_fence_kb_home,
        "installed_authority": installed_authority,
        "broker_request": broker_request,
        "broker_probe_evidence": broker_probe_evidence,
        "broker_launch_plan": broker_launch_plan,
        "broker_frozen": broker_frozen,
        "broker_terminal": broker_terminal,
        "native_zdotdir": native_zdotdir,
        "profile_preflight": profile_preflight,
        "engineering_delivery": engineering_delivery,
        "command": command,
        "launch_description": launch_description,
        "launch_description_sha256": launch_description_sha256,
        "brief": brief,
        "frozen_task": frozen_task,
        "frozen_binding": frozen_binding,
        "worker_report_contract": worker_report_contract,
    }


def _acquire_task_lock(root: Path, state: Path, slug: str):
    class _SlugArgs:
        pass
    args = _SlugArgs()
    args.slug = slug
    legacy_lock = state / f"{args.slug}.lock.d"
    if legacy_lock.exists():
        from managed_advisory import active_legacy_processes
        legacy_owners = active_legacy_processes(root, args.slug)
        if legacy_owners:
            raise AgentRuntimeError(f"task already running in legacy process: {legacy_owners}")
        if legacy_owners is None:
            print("SULDE ADVICE: legacy process discovery unavailable; "
                  "verify legacy executors have exited during upgrade", file=sys.stderr)
        print("SULDE ADVICE: legacy directory lock retained as history; "
              "current process lock and run ledger determine duplicate execution", file=sys.stderr)
    lock = state / f"{args.slug}.lock"
    lock_handle = lock.open("a+", encoding="utf-8")
    try:
        lock_exclusive_nonblocking(lock_handle)
    except BlockingIOError as error:
        lock_handle.close()
        raise AgentRuntimeError(f"task lock is already held: {lock}") from error
    return lock_handle


def _dispatch_ledger_projection(state: Path, slug: str, run_id: str):
    """Find a provably terminal ledger fact for one run (R1-04)."""
    for ledger_candidate in (
        state / f"{slug}.run.jsonl",
        *sorted(state.glob(f"{slug}.round*.run.jsonl")),
    ):
        if not ledger_candidate.is_file():
            continue
        try:
            candidate_projection = replay_run_ledger(ledger_candidate)
        except ExecutionBackendError:
            continue
        if (
            candidate_projection is not None
            and candidate_projection.run_id == run_id
            and candidate_projection.terminal
        ):
            return candidate_projection
    return None


def _open_or_replay_dispatch(
    args: argparse.Namespace,
    state: Path,
    *,
    dispatch_registry_path: Path,
    request_id: str,
    request_content_sha256: str,
    provider: str,
    report: Path,
    status_path: Path,
    task_definition: dict[str, Any],
) -> tuple[dict[str, Any], bool, int | None]:
    retry_created = False
    existing_segment = lookup_dispatch_request(dispatch_registry_path, request_id)
    if (
        existing_segment is not None
        and existing_segment.get("state") == "launched"
        and existing_segment.get("run_id")
    ):
        # A previous process died between settling the run and closing the
        # attempt.  The run ledger (current or archived rounds) is
        # authoritative: a provable terminal fact closes the attempt with its
        # real stop reason so the duplicate/decision paths below act on facts,
        # not on the missing close row.  An unprovable state stays non-closed
        # and the recovery path below blocks it as unknown.
        segment_run_id = existing_segment["run_id"]
        segment_projection = _dispatch_ledger_projection(state, args.slug, segment_run_id)
        segment_stop = (
            str(segment_projection.result.get("stop_reason") or "")
            if segment_projection is not None and segment_projection.result is not None
            else ""
        )
        if segment_projection is not None and segment_projection.result is not None:
            if segment_stop == "policy_paused":
                # R2-02: a policy pause is an interrupt with intent to
                # continue — the attempt stays resumable by plain
                # resubmission (applied corrections are processed on resume).
                pass
            else:
                # R3-05: persist the independently provable task conclusion
                # (from the original status facts) with the close, so every
                # later duplicate resolves without degrading anything.
                conclusion_status, conclusion_rc = _task_conclusion_for_run(
                    state, args.slug, segment_run_id
                )
                try:
                    record_dispatch_closed(
                        dispatch_registry_path,
                        request_id=request_id,
                        attempt=int(existing_segment["attempt"]),
                        run_id=segment_run_id,
                        outcome="terminal",
                        stop_reason=segment_stop or None,
                        task_status=conclusion_status,
                        returncode=conclusion_rc,
                    )
                except DispatchRegistryError as error:
                    print(
                        f"SULDE AGENT DISPATCH: registry close deferred: {error}",
                        file=sys.stderr,
                    )
            existing_segment = lookup_dispatch_request(
                dispatch_registry_path, request_id
            )
    dispatch_segment = open_request(
        dispatch_registry_path,
        request_id=request_id,
        request_sha256=request_content_sha256,
        slug=args.slug,
    )
    retry_binding = None
    if args.retry and args.retry_op:
        # R3 followup 1: locate the attempt THIS retry operation is bound to
        # first — never derive a registered operation's predecessor or
        # conclusion from the latest attempt of the chain.
        retry_binding = lookup_retry_op(
            dispatch_registry_path, args.retry_op, request_id
        )
    if args.retry and retry_binding is not None and retry_binding["state"] != "closed":
        # The operation's own attempt is still active: resume it.
        dispatch_segment = retry_binding
        retry_created = False
        print(
            "SULDE AGENT DISPATCH: retry operation "
            f"{args.retry_op} resumes its active attempt "
            f"#{dispatch_segment['attempt']} (run={dispatch_segment.get('run_id')})",
            file=sys.stderr,
        )
    elif (
        args.retry
        and retry_binding is not None
        and retry_binding["state"] == "closed"
    ):
        # The operation's own attempt has settled: replay ITS conclusion —
        # even when newer attempts or retries exist on the chain.
        return dispatch_segment, retry_created, _replay_dispatch_result(
            state,
            args.slug,
            retry_binding,
            provider=provider,
            report=report,
            status_path=status_path,
            engineering_mapping=getattr(args, "engineering_mapping", None),
            engineering_task_id=str(task_definition["task_id"]),
        )

    if not dispatch_segment.get("created") and dispatch_segment.get("state") == "closed":
        # R2-01/R2-02: an ordinary duplicate of a closed attempt replays the
        # original authoritative task conclusion (or reconciles an unresolved
        # one) and never starts a new launch.  A new attempt requires the
        # explicit --retry operation. Completed requests keep their original result.
        previous_run_id = dispatch_segment.get("run_id")
        previous_stop_reason = dispatch_segment.get("stop_reason")
        if args.retry and previous_stop_reason != "completed":
            if not args.retry_op:
                raise AgentRuntimeError(
                    "--retry requires a stable --retry-op identity so the "
                    "same retry operation always resolves to the same attempt"
                )
            # --retry is an explicit new attempt after the coordinating Agent
            # has checked effects and obtained any needed user decision. A
            # historical Sulde awaiting_human label is not an extra veto.
            retry_created = False
            retry_segment = open_retry(
                dispatch_registry_path,
                retry_op_id=args.retry_op,
                request_id=request_id,
                request_sha256=request_content_sha256,
                slug=args.slug,
                from_run_id=previous_run_id,
            )
            retry_created = bool(retry_segment.get("created"))
            # A freshly registered operation opens the newest attempt, so the
            # latest projection IS its own attempt here; repeats are resolved
            # by lookup_retry_op above and never reach this branch.
            dispatch_segment = lookup_dispatch_request(
                dispatch_registry_path, request_id
            )
            print(
                "SULDE AGENT DISPATCH: explicit retry operation "
                f"{args.retry_op} -> attempt #{dispatch_segment['attempt']} "
                f"of request {request_id} (created={retry_segment.get('created')}; "
                f"retrying run {previous_run_id}, stop={previous_stop_reason})",
                file=sys.stderr,
            )
            if not retry_segment.get("created") and dispatch_segment.get(
                "state"
            ) == "closed":
                return dispatch_segment, retry_created, _replay_dispatch_result(
                    state,
                    args.slug,
                    dispatch_segment,
                    provider=provider,
                    report=report,
                    status_path=status_path,
                    engineering_mapping=getattr(args, "engineering_mapping", None),
                    engineering_task_id=str(task_definition["task_id"]),
                )
        else:
            # R3-04: a completed request replays its original result for any
            # submission — with or without a retry operation identity —
            # because a completed request has no retry.
            return dispatch_segment, retry_created, _replay_dispatch_result(
                state,
                args.slug,
                dispatch_segment,
                provider=provider,
                report=report,
                status_path=status_path,
                engineering_mapping=getattr(args, "engineering_mapping", None),
                engineering_task_id=str(task_definition["task_id"]),
            )
    elif not dispatch_segment.get("created") and dispatch_segment.get("run_id"):
        print(
            "SULDE AGENT DISPATCH: resuming request "
            f"{request_id} attempt #{dispatch_segment['attempt']} bound to run "
            f"{dispatch_segment['run_id']}",
            file=sys.stderr,
        )
    return dispatch_segment, retry_created, None


def _recover_previous_run_ledger(
    args: argparse.Namespace,
    state: Path,
    *,
    run_ledger_path: Path,
    baseline_path: Path,
    events: Path,
    status_path: Path,
    stderr_path: Path,
    report: Path,
    dispatch_registry_path: Path,
    request_id: str,
    dispatch_segment: dict[str, Any],
    retry_created: bool,
    execution_binding_sha256: str,
    provider: str,
) -> tuple[str | None, int | None]:
    recovered_baseline: str | None = None
    if run_ledger_path.is_file():
        try:
            verify_run_ledger_binding(
                run_ledger_path,
                execution_binding_sha256,
            )
            recovered_run = recover_incomplete_run(run_ledger_path)
        except ExecutionBackendError as error:
            atomic_write(
                status_path,
                "status=awaiting_human rc=2 recovery=inconclusive "
                f"reason=invalid_run_ledger last={report}\n",
            )
            with stderr_path.open("a", encoding="utf-8") as handle:
                handle.write(f"ExecutionBackendError: {error}\n")
            print(
                f"SULDE AGENT RECOVERY BLOCKED slug={args.slug}: {error}",
                file=sys.stderr,
            )
            return None, 1
        if recovered_run is not None and not recovered_run.terminal:
            atomic_write(
                status_path,
                "status=awaiting_human rc=2 recovery=unknown "
                f"run={recovered_run.run_id} reason=process_tree_observable "
                f"last={report}\n",
            )
            print(
                "SULDE AGENT RECOVERY BLOCKED "
                f"slug={args.slug}: previous process tree remains observable",
                file=sys.stderr,
            )
            return None, 1
        if (
            recovered_run is not None
            and recovered_run.result is not None
            and recovered_run.result.get("recovered_from_crash") is True
            and baseline_path.is_file()
        ):
            recovered_baseline = baseline_path.read_text(encoding="utf-8")
        if recovered_run is not None and recovered_run.terminal:
            # The previous attempt provably ended; close its dispatch
            # attempt with the real stop reason so the duplicate/retry
            # decision acts on facts.  A resumed attempt owns the
            # recovered run; a freshly opened retry owns its predecessor.
            # A policy pause stays resumable and is never closed.
            recovered_attempt = (
                dispatch_segment["attempt"]
                if not retry_created
                else max(1, int(dispatch_segment.get("attempt", 1)) - 1)
            )
            recovered_stop = str(
                recovered_run.result.get("stop_reason") or ""
            ) or None
            if recovered_stop != "policy_paused":
                # R3-05: persist any provable task conclusion with the
                # close (crash-recovered runs have none — unknown stays
                # unknown rather than borrowing another run's result).
                conclusion_status, conclusion_rc = _task_conclusion_for_run(
                    state, args.slug, recovered_run.run_id
                )
                try:
                    record_dispatch_closed(
                        dispatch_registry_path,
                        request_id=request_id,
                        attempt=recovered_attempt,
                        run_id=recovered_run.run_id,
                        outcome="terminal",
                        stop_reason=recovered_stop,
                        task_status=conclusion_status,
                        returncode=conclusion_rc,
                    )
                except DispatchRegistryError as error:
                    print(
                        f"SULDE AGENT DISPATCH: registry close deferred: {error}",
                        file=sys.stderr,
                    )
            if (
                not retry_created
                and dispatch_segment.get("attempt") == recovered_attempt
                and recovered_run.result is not None
                and recovered_run.result.get("stop_reason") == "completed"
            ):
                # R1-04/R2-01: the registry lost its launched/closed rows
                # (crash window), but the ledger proves this request's run
                # settled — replay the original authoritative TASK
                # conclusion, never a success recomputed from the
                # provider's process exit code.
                return None, _replay_dispatch_result(
                    state,
                    args.slug,
                    {
                        "run_id": recovered_run.run_id,
                        "task_status": None,
                        "task_returncode": None,
                    },
                    provider=provider,
                    report=report,
                    status_path=status_path,
                )
            if events.is_file():
                # C4: usage already observed before a crash stays
                # readable even though the run never settled — scan
                # before the round is archived.
                _record_usage_report(
                    state,
                    events,
                    provider=str(recovered_run.provider),
                    run_id=recovered_run.run_id,
                    slug=args.slug,
                    intent_id=None,
                    session_id=None,
                    recovered_stop=recovered_stop,
                )
    return recovered_baseline, None


def _freeze_baseline_and_revalidate_controls(
    args: argparse.Namespace,
    root: Path,
    state: Path,
    *,
    recovered_baseline: str | None,
    baseline_path: Path,
    brief: Path,
    brief_text: str,
    frozen_task: Path,
    task_payload: bytes,
    frozen_binding: Path,
    binding_payload: bytes,
    brief_relative_identity: str,
    execution_binding_sha256: str,
    test_mode: bool,
) -> tuple[str, str, str, str, bytes, dict[str, Any]]:
    archive_previous(state, args.slug)
    baseline_text = (
        recovered_baseline
        if recovered_baseline is not None
        else json.dumps(snapshot(root), ensure_ascii=False, sort_keys=True) + "\n"
    )
    atomic_write(baseline_path, baseline_text)
    try:
        frozen_worktree_snapshot = json.loads(baseline_text)
    except json.JSONDecodeError as error:
        raise AgentRuntimeError("frozen worktree baseline is invalid JSON") from error
    if not isinstance(frozen_worktree_snapshot, dict) or not all(
        isinstance(path, str) and isinstance(digest, str)
        for path, digest in frozen_worktree_snapshot.items()
    ):
        raise AgentRuntimeError("frozen worktree baseline has invalid entries")
    # Local retry/reuse is revalidated after archive and immediately before
    # any provider selection or launch.
    brief_payload, brief_digest, _ = safe_control_read(
        brief,
        allowed_parent=state,
        expected_sha256=hashlib.sha256(brief_text.encode("utf-8")).hexdigest(),
        local_static_copy=True,
    )
    brief_text = brief_payload.decode("utf-8")
    checked_task, task_digest, _ = safe_control_read(
        frozen_task,
        allowed_parent=state,
        expected_sha256=hashlib.sha256(task_payload).hexdigest(),
        local_static_copy=True,
    )
    if checked_task != task_payload:
        raise AgentRuntimeError("frozen task definition bytes changed")
    checked_binding, binding_artifact_digest, _ = safe_control_read(
        frozen_binding,
        allowed_parent=state,
        expected_sha256=hashlib.sha256(binding_payload).hexdigest(),
        local_static_copy=True,
    )
    checked_task_definition, checked_owned_paths = _parse_task_definition(
        checked_task,
        root,
        expected_task_id=args.task_id,
        test_mode=test_mode,
    )
    checked_binding_envelope = execution_binding_envelope(
        task_payload=checked_task,
        task=checked_task_definition,
        brief_relative_path=brief_relative_identity,
        brief_sha256=brief_digest,
        root=root,
        owned_paths=checked_owned_paths,
        test_mode=test_mode,
    )
    if (
        validate_execution_binding(
            checked_binding,
            expected=checked_binding_envelope,
        )
        != execution_binding_sha256
    ):
        raise AgentRuntimeError("execution binding digest changed during retry")
    return (
        brief_text,
        brief_digest,
        task_digest,
        binding_artifact_digest,
        checked_task,
        checked_task_definition,
    )


def _prepare_advisory_session_and_prompt(
    args: argparse.Namespace,
    root: Path,
    state: Path,
    *,
    brief: Path,
    brief_text: str,
    owned_paths: list[str],
    execution_binding_sha256: str,
    provider: str,
    runtime_adapter: dict[str, Any] | None,
    checked_task: bytes,
    checked_task_definition: dict[str, Any],
    baseline_path: Path,
    frozen_task: Path,
    frozen_binding: Path,
    run_ledger_path: Path,
    durable_report_relative: str | None,
    engineering_delivery: Any,
    launch_description_sha256: str,
    test_mode: bool,
) -> dict[str, Any]:
    resume_context = load_resume_context(args.resume_context, state, args.slug)
    from managed_advisory import optional_call
    # Fresh, non-authorizing context. Never read or repair old approval/effect
    # ledgers merely to start a user-scoped task.
    intent_path = state / f"{args.slug}.advisory.intent.json"
    contract = extract_brief_summary(
        brief, root, slug=args.slug, brief_text=brief_text
    )
    contract["workspace_root"] = str(root)
    contract["constraints"]["allowed_paths"] = list(owned_paths)
    contract["execution_binding"] = {"schema": EXECUTION_BINDING_SCHEMA,
                                     "sha256": execution_binding_sha256}
    guardian = AdvisorySession(intent_path, contract, provider=provider,
                               normalizer=((lambda record, *, provider: []) if runtime_adapter else normalize_provider_events),
                               issue_home=state / "test-kb-home" if test_mode else None)
    try:
        atomic_write(intent_path, json.dumps(contract, ensure_ascii=False) + "\n")
    except OSError:
        guardian.warn("intent context unavailable")
    if args.intent_contract is not None:
        guardian.warn("legacy intent contract is a historical reference, not a launch prerequisite")

    if resume_context and any(
        row.get("provider") != provider
        for row in resume_context.get("interventions", [])
        if isinstance(row, dict)
    ):
        raise AgentRuntimeError(
            "selected provider does not match the adjudicated effect attempt"
        )
    guardian.provider = provider
    current_contract_version = (
        str(guardian.contract.get("intent_id") or "")
        + "#"
        + str(guardian.contract.get("revision") or 1)
    )
    issue_context = optional_call("task issue input", lambda: guardian.prepare_issue_input(
        root, task_id=str(checked_task_definition["task_id"]),
        task_version=hashlib.sha256(checked_task).hexdigest()), "", guardian.warn, timeout=.1)
    # R3-followup 一: rebind the task's prediction to THIS attempt
    # (session + contract binding, pre-spawn), then deliver any pending
    # feedback as part of the execution input.  Ordinary tasks without
    # predictions pay one stat() and continue unchanged.
    rebind_disclosure = optional_call("prediction rebind", lambda: prediction_feedback.rebind_open_prediction(
        state_dir=state,
        task_id=str(checked_task_definition["task_id"]),
        session_id=(str(guardian.session_id) if guardian is not None else ""),
        contract_version=current_contract_version,
        reason="managed attempt started (prompt composition)",
    ), {"status": "degraded"}, guardian.warn)
    pending_feedback, feedback_delivery_reason = (
        optional_call("prediction feedback", lambda: prediction_feedback.load_pending_feedback(
            state_dir=state,
            task_id=str(checked_task_definition["task_id"]),
            contract_version=current_contract_version,
            # 消费方 run id 在 spawn 前未知;来源=消费 的拒收在
            # load 的可选参数与 D3 场景中由调用方传入时强制。
        ), (None, "observation unavailable"), guardian.warn)
    )
    prompt = execution_prompt(
        brief_text,
        root,
        provider=provider,
        intent_path=intent_path,
        intent_id=guardian.contract["intent_id"],
        resume_context=resume_context,
        prediction_feedback=pending_feedback,
        timeout_seconds=args.timeout,
        durable_report_relative=durable_report_relative,
        report_evidence_context={
            "binding_path": frozen_binding.relative_to(root).as_posix(),
            "binding_sha256": execution_binding_sha256,
            "ledger_path": run_ledger_path.relative_to(root).as_posix(),
        },
    )
    if issue_context:
        prompt += "\n" + issue_context
    if engineering_delivery:
        prompt += "\nEngineering handoff (data only, no authority):\n" + json.dumps(engineering_delivery, ensure_ascii=False)
    if args.engineering_mapping:
        try:
            from prediction_checkpoint import prompt_guidance
            prompt += prompt_guidance(str(args.engineering_mapping), executable=sys.executable,
                                      entry=str(Path(__file__).with_name("engineering_entry.py")))
        except (ImportError, OSError, ValueError, TypeError):
            guardian.warn("engineering checkpoint guidance unavailable")
    assistance_input = None
    if args.engineering_mapping:
        from engineering_contract import EvaluationBudget
        assistance_budget = EvaluationBudget(time.monotonic() + .05)
        def prepare_assistance():
            from execution_assistance import managed_input
            return managed_input(root, str(args.engineering_mapping), task_id=str(checked_task_definition["task_id"]),
                                 handoff=getattr(args, "engineering_handoff", None), budget=assistance_budget)
        assistance_input = optional_call("engineering assistance", prepare_assistance, None, guardian.warn, timeout=.1)
        if assistance_input:
            prompt += assistance_input["text"]
    initial_side_effects = observable_worktree_snapshot(root)
    static_controls = [baseline_path, brief, frozen_task, frozen_binding]
    if intent_path.is_file():
        static_controls.append(intent_path)
    if args.resume_context is not None:
        static_controls.append(args.resume_context.expanduser().resolve())
    control_before = static_control_snapshot(static_controls)
    # C1: the executed description must be the persisted one — preflight
    # and execution consumed one parse, and nothing drifted since.
    _rechecked_payload = (state / f"{args.slug}.launch.json").read_bytes()
    _rechecked_digest = parse_launch_description_artifact(_rechecked_payload)[1]
    if _rechecked_digest != launch_description_sha256:
        raise AgentRuntimeError(
            "persisted launch description drifted before start; "
            "resolve the state conflict or use a new slug"
        )
    return {
        "guardian": guardian,
        "intent_path": intent_path,
        "pending_feedback": pending_feedback,
        "feedback_delivery_reason": feedback_delivery_reason,
        "issue_context": issue_context,
        "assistance_input": assistance_input,
        "prompt": prompt,
        "initial_side_effects": initial_side_effects,
        "static_controls": static_controls,
        "control_before": control_before,
    }


def _acquire_run_admission_lease(
    state: Path,
    slug: str,
    *,
    provider: str,
    test_mode: bool,
    installed_authority: dict[str, Any] | None,
    generation_fence_kb_home: Path | None,
    status_path: Path,
    report: Path,
):
    class _SlugArgs:
        pass
    args = _SlugArgs()
    args.slug = slug
    # C2: bounded launch concurrency, fail-closed.  C3: the lease records
    # this run's runtime generation so upgrade/GC decisions can respect
    # in-flight executions.
    _lease_generation = (
        str(installed_authority.get("runtime_generation"))
        if installed_authority is not None
        else os.environ.get("SULDE_RUNTIME_GENERATION")
    )
    admission_environment = (
        generation_fence_kb_home
        if (provider == "codex" and not test_mode and installed_authority is not None)
        else None
    )
    if admission_environment is not None:
        # R3 closeout A3: the shared fence lock is never held while
        # waiting for quota.  Each admission round checks the fence and
        # attempts an IMMEDIATE lease publication inside the lock; when
        # the quota is exhausted the lock is released and the wait
        # happens outside it, so other scopes keep admitting promptly.
        # The re-check on every round keeps the fence check -> lease
        # publication pair atomic.
        from generation_fence import (
            GenerationFenceError,
            admission_fence,
        )
        from run_concurrency import RunConcurrencyLimitError

        _admission_generation = _lease_generation or str(
            installed_authority.get("runtime_generation") or ""
        )
        admission_deadline = time.monotonic() + 30.0
        while True:
            try:
                with admission_fence(
                    admission_environment,
                    run_generation=_admission_generation,
                ):
                    run_lease = acquire_run_slot(
                        state,
                        max_concurrent=max_concurrent_runs(),
                        timeout_seconds=0.0,
                        label=args.slug,
                        runtime_generation=_lease_generation,
                    )
                break
            except RunConcurrencyLimitError:
                if time.monotonic() >= admission_deadline:
                    raise
                time.sleep(0.2)
            except GenerationFenceError as fence_error:
                atomic_write(
                    status_path,
                    f"status=awaiting_human rc=2 "
                    f"reason=generation_switch_in_progress last={report}\n",
                )
                raise AgentRuntimeError(str(fence_error)) from fence_error
    else:
        run_lease = acquire_run_slot(
            state,
            max_concurrent=max_concurrent_runs(),
            label=args.slug,
            runtime_generation=_lease_generation,
        )
    return run_lease


def _record_prediction_completion_observations(
    state: Path,
    root: Path,
    *,
    run_ledger_path: Path,
    run_id: str,
    provider: str,
    task_id: str,
    base_commit: str,
    guardian: AdvisorySession,
) -> None:
    from managed_advisory import optional_call
    def record_prediction_observations():
        try:
            feedback_disclosure = prediction_feedback.record_completion_feedback(
                state_dir=state,
                repo=root,
                task_id=str(task_id),
                baseline_revision=str(
                    base_commit
                ),
                run_id=run_id,
                session_id=(
                    str(guardian.session_id) if guardian is not None else ""
                ),
                provider=provider,
                intent_id=str(
                    guardian.contract.get("intent_id") or ""
                ),
                intent_revision=int(
                    guardian.contract.get("revision") or 1
                ),
                contract_version=(
                    str(guardian.contract.get("intent_id") or "")
                    + "#"
                    + str(guardian.contract.get("revision") or 1)
                ),
            )
            if feedback_disclosure.get("status") != "skipped":
                append_run_ledger_event(
                    run_ledger_path,
                    run_id=run_id,
                    provider=provider,
                    event_type="prediction.feedback",
                    payload=feedback_disclosure,
                )
        except Exception as feedback_error:  # noqa: BLE001 - degrade
            optional_call("prediction completion observation", lambda: append_run_ledger_event(
                run_ledger_path,
                run_id=run_id,
                provider=provider,
                event_type="prediction.feedback_degraded",
                payload={"error": str(feedback_error)[:300]},
            ), None, guardian.warn)
    optional_call("prediction completion", record_prediction_observations,
                  None, guardian.warn, timeout=0.1)


def _finalize_provider_handle(
    handle: Any,
    phase_heartbeat: Any,
    observed_status: str,
    stderr_handle: Any,
    exec_state: dict[str, Any],
) -> None:
    if handle.result is None and handle.process.poll() is None:
        phase_heartbeat.publish(
            "interrupt_requested",
            expires_after_seconds=5,
            default_action="interrupt_and_fail_closed",
            reason="unsettled_finalizer",
        )
        handle.interrupt("unsettled_finalizer")
    if handle.result is None and handle.process.poll() is not None:
        run_result = handle.settle(stop_reason="error")
        exec_state["run_result"] = run_result
        phase_heartbeat.publish(
            "result_persisted",
            expires_after_seconds=5,
            default_action="interrupt_and_fail_closed",
            reason=run_result.stop_reason,
        )
    if handle.result is None:
        raise ExecutionBackendError(
            "refusing to persist disposed without execution.result"
        )
    cleanup_result = handle.dispose()
    exec_state["cleanup_result"] = cleanup_result
    phase_heartbeat.publish(
        "disposed",
        expires_after_seconds=30,
        default_action="observe",
        reason=("quiescent" if cleanup_result.quiescent else "not_quiescent"),
    )
    if (
        observed_status in {"timeout", "paused", "awaiting_human"}
        and stderr_handle.tell() == 0
    ):
        stderr_handle.write(
            (
                "managed local interruption: " + observed_status + "\n"
            ).encode("utf-8", "strict")
        )
    stderr_handle.flush()
    os.fsync(stderr_handle.fileno())
    stderr_fsync_completed = True


def _build_input_delivery_observer(
    root: Path,
    state: Path,
    *,
    handle: Any,
    run_ledger_path: Path,
    provider: str,
    checked_task_definition: dict[str, Any],
    guardian: AdvisorySession,
    pending_feedback: Any,
    feedback_delivery_reason: Any,
    issue_context: str,
    assistance_input: Any,
):
    from engineering_contract import EvaluationBudget
    from managed_advisory import optional_call
    _on_input_delivered = build_input_delivered_callback(
        ledger_path=run_ledger_path,
        run_id=handle.id,
        provider=provider,
        task_id=str(checked_task_definition["task_id"]),
        state_dir=state,
        consuming_session_id=(
            str(guardian.session_id) if guardian is not None else ""
        ),
        pending_feedback=pending_feedback,
        delivery_reason=feedback_delivery_reason,
        consuming_run_id=handle.id,
    )
    prior_delivery_callback = (_on_input_delivered if pending_feedback is not None and guardian is not None else None)
    def observe_input_delivery(send_failed=None):
        # Keep the established feedback callback semantics. D06 is a
        # separate optional observer, never a run status or permission.
        try:
            if prior_delivery_callback:
                prior_delivery_callback(send_failed=send_failed)
        finally:
            if issue_context:
                optional_call("task issue delivery", lambda: guardian.confirm_issue_input(send_failed),
                              None, guardian.warn, timeout=.1)
            if assistance_input:
                delivery_budget = EvaluationBudget(time.monotonic() + .05)
                def record_assistance_delivery():
                    from execution_assistance import delivered
                    return delivered(root, assistance_input, run_id=handle.id, send_failed=send_failed,
                                     budget=delivery_budget)
                optional_call("assistance delivery", record_assistance_delivery, None, guardian.warn, timeout=.1)
    return (
        observe_input_delivery
        if prior_delivery_callback is not None or assistance_input is not None or issue_context
        else None
    )


def _execute_and_monitor_provider(
    args: argparse.Namespace,
    root: Path,
    state: Path,
    exec_state: dict[str, Any],
    *,
    launch: dict[str, Any],
    advisory: dict[str, Any],
    run_ledger_path: Path,
    dispatch_registry_path: Path,
    request_id: str,
    dispatch_segment: dict[str, Any],
    checked_task_definition: dict[str, Any],
    execution_binding_sha256: str,
    events: Path,
    events_cursor: Path,
    stderr_path: Path,
    report: Path,
    test_mode: bool,
) -> None:
    from managed_advisory import optional_call
    command = launch["command"]
    provider = launch["provider"]
    runtime_adapter = launch["runtime_adapter"]
    native_zdotdir = launch["native_zdotdir"]
    launch_description_sha256 = launch["launch_description_sha256"]
    guardian = advisory["guardian"]
    intent_path = advisory["intent_path"]
    pending_feedback = advisory["pending_feedback"]
    feedback_delivery_reason = advisory["feedback_delivery_reason"]
    issue_context = advisory["issue_context"]
    assistance_input = advisory["assistance_input"]
    prompt = advisory["prompt"]
    initial_side_effects = advisory["initial_side_effects"]
    backend = ExecutionBackend()
    initial_correction_store, initial_correction_projection = b"", {"sequence": 0}
    run_result = None
    cleanup_result = None
    returncode = 2
    final_message = ""
    monitor_terminal_error: Exception | None = None
    broker_started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    provider_pid: int | None = None
    stderr_fsync_completed = False
    with stderr_path.open("wb") as stderr_handle:
        if runtime_adapter:
            from runtime_adapters import load_config
            if load_config(args.runtime_adapter) != runtime_adapter:
                raise AgentRuntimeError("adapter changed between preflight and spawn")
        handle = backend.start(
            command,
            cwd=root,
            ledger_path=run_ledger_path,
            provider=provider,
            stdout=subprocess.PIPE,
            stderr=stderr_handle,
            environment={
                **os.environ,
                **({"ZDOTDIR": native_zdotdir} if native_zdotdir else {}),
                "SULDE_INTENT_CONTRACT": str(intent_path),
                "SULDE_GUARDIAN_STREAM_OWNER": "1",
                "SULDE_GUARDIAN_STREAM_PROVIDER": provider,
                **({"SULDE_MANAGED_REPORT_PATH": runtime_adapter["report_relative_path"]} if runtime_adapter else {}),
            },
            launch_description_sha256=launch_description_sha256,
        )
        exec_state["handle"] = handle
        provider_pid = handle.process.pid
        try:
            record_dispatch_launched(
                dispatch_registry_path,
                request_id=request_id,
                attempt=int(dispatch_segment["attempt"]),
                run_id=handle.id,
            )
        except DispatchRegistryError as error:
            # The opened row is already durable; the launched row is
            # reconstructed by the next submission's ledger replay.
            print(
                f"SULDE AGENT DISPATCH: launched row deferred: {error}",
                file=sys.stderr,
            )
        # A new run gets its own telemetry. Old heartbeat bytes remain
        # historical and never act as a launch lock.
        phase_heartbeat = AdvisoryHeartbeat(
            state / f"{args.slug}.{handle.id}.heartbeat.json",
            state / f"{args.slug}.{handle.id}.heartbeat.jsonl",
            run_id=handle.id,
            warn=guardian.warn,
        )
        exec_state["phase_heartbeat"] = phase_heartbeat
        phase_heartbeat.publish(
            "provider_starting",
            expires_after_seconds=5,
            default_action="interrupt_and_fail_closed",
        )
        try:
            # R2-03: bind the task's open prediction to THIS attempt
            # explicitly (identity only; no authority inheritance).
            run_rebind = optional_call("prediction run binding", lambda: prediction_feedback.confirm_attempt_run(
                state_dir=state,
                task_id=str(checked_task_definition["task_id"]),
                run_id=handle.id,
            ), {"status": "skipped"}, guardian.warn)
            if run_rebind.get("status") != "skipped":
                optional_call("prediction run observation", lambda: append_run_ledger_event(
                    run_ledger_path,
                    run_id=handle.id,
                    provider=provider,
                    event_type="prediction.attempt_started",
                    payload=run_rebind,
                ), None, guardian.warn)
            input_delivery_observer = _build_input_delivery_observer(
                root,
                state,
                handle=handle,
                run_ledger_path=run_ledger_path,
                provider=provider,
                checked_task_definition=checked_task_definition,
                guardian=guardian,
                pending_feedback=pending_feedback,
                feedback_delivery_reason=feedback_delivery_reason,
                issue_context=issue_context,
                assistance_input=assistance_input,
            )
            project_run_ledger_binding(
                run_ledger_path,
                run_id=handle.id,
                binding_sha256=execution_binding_sha256,
            )
            (
                returncode,
                observed_status,
                final_message,
                monitor_terminal_error,
            ) = monitor_process(
                handle,
                prompt=prompt,
                events_path=events,
                cursor_path=events_cursor,
                cursor_generation=hashlib.sha256(
                    (
                        provider
                        + "\0"
                        + str(guardian.contract.get("task_epoch") or "")
                    ).encode("utf-8")
                ).hexdigest(),
                guardian=guardian,
                root=root,
                initial_side_effects=initial_side_effects,
                initial_correction_store=initial_correction_store,
                initial_correction_sequence=int(
                    initial_correction_projection["sequence"]
                ),
                timeout=args.timeout,
                heartbeat=phase_heartbeat,
                require_reader_termination=(provider == "codex" and not test_mode),
                on_input_delivered=(
                    input_delivery_observer
                ),
            )
            exec_state["returncode"] = returncode
            exec_state["observed_status"] = observed_status
            exec_state["final_message"] = final_message
            run_result, final_message = _settle_provider_result(
                handle,
                provider=provider,
                test_mode=test_mode,
                root=root,
                report=report,
                observed_status=observed_status,
                returncode=returncode,
                streamed_final_message=final_message, events=events,
            )
            # C4: usage observed up to settle (including timeouts and
            # interruptions) is projected now, from durable stream bytes.
            exec_state["run_result"] = run_result
            exec_state["final_message"] = final_message
            usage_report = _record_usage_report(
                state,
                events,
                provider=provider,
                run_id=run_result.run_id,
                slug=args.slug,
                intent_id=str(
                    guardian.contract.get("intent_id") or ""
                ) or None,
                session_id=(
                    str(guardian.session_id) if guardian is not None else None
                ),
                capture=getattr(handle, "event_capture", None),
            )
            exec_state["usage_report"] = usage_report
            phase_heartbeat.publish(
                "result_persisted",
                expires_after_seconds=5,
                default_action="interrupt_and_fail_closed",
                reason=run_result.stop_reason,
            )
            # R1-04: production prediction-feedback consumer. Tasks
            # without a prediction store pay one stat() call; any
            # consumer failure degrades to a logged disclosure and the
            # managed chain continues.
            _record_prediction_completion_observations(
                state,
                root,
                run_ledger_path=run_ledger_path,
                run_id=run_result.run_id,
                provider=provider,
                task_id=str(checked_task_definition["task_id"]),
                base_commit=str(checked_task_definition["base_commit"]),
                guardian=guardian,
            )
            if observed_status in {"timeout", "paused", "awaiting_human"}:
                exec_state["status"] = observed_status
            if (
                monitor_terminal_error is not None
                and observed_status != "awaiting_human"
            ):
                raise monitor_terminal_error
        except Exception:
            if handle.process.poll() is None:
                phase_heartbeat.publish(
                    "interrupt_requested",
                    expires_after_seconds=5,
                    default_action="interrupt_and_fail_closed",
                    reason="monitor_error",
                )
                handle.interrupt("monitor_error")
            if handle.process.poll() is not None and handle.result is None:
                run_result = handle.settle(stop_reason="error")
                exec_state["run_result"] = run_result
                phase_heartbeat.publish(
                    "result_persisted",
                    expires_after_seconds=5,
                    default_action="interrupt_and_fail_closed",
                    reason=run_result.stop_reason,
                )
            raise
        finally:
            _finalize_provider_handle(
                handle, phase_heartbeat, observed_status, stderr_handle, exec_state
            )


def _verify_controls_and_read_report(
    root: Path,
    state: Path,
    *,
    authority: dict[str, Any],
    launch: dict[str, Any],
    advisory: dict[str, Any],
    exec_state: dict[str, Any],
    brief_digest: str,
    task_digest: str,
    binding_artifact_digest: str,
    events: Path,
    report: Path,
    test_mode: bool,
) -> tuple[bool, dict[str, Any]]:
    owned_paths = authority["owned_paths"]
    brief = launch["brief"]
    frozen_task = launch["frozen_task"]
    frozen_binding = launch["frozen_binding"]
    provider = launch["provider"]
    worker_report_contract = launch["worker_report_contract"]
    runtime_adapter = launch["runtime_adapter"]
    static_controls = advisory["static_controls"]
    control_before = advisory["control_before"]
    guardian = advisory["guardian"]
    observed_status = exec_state["observed_status"]
    final_message = exec_state["final_message"]
    handle = exec_state["handle"]
    if provider == "codex" and not test_mode and observed_status not in {"paused", "awaiting_human", "timeout"}:
        _close_canonical_worker_report_authority(root, owned_paths, final_message, report)

    integrity_breach = False
    try:
        safe_control_read(
            brief,
            allowed_parent=state,
            expected_sha256=brief_digest,
            local_static_copy=True,
        )
        safe_control_read(
            frozen_task,
            allowed_parent=state,
            expected_sha256=task_digest,
            local_static_copy=True,
        )
        safe_control_read(
            frozen_binding,
            allowed_parent=state,
            expected_sha256=binding_artifact_digest,
            local_static_copy=True,
        )
        controls_safe = True
    except AgentRuntimeError:
        controls_safe = False
    if not controls_safe or not static_controls_unchanged(static_controls, control_before):
        guardian.record_integrity_breach("frozen control or execution baseline changed")
        integrity_breach = True
    elif not guardian.integrity_ok():
        guardian.record_integrity_breach("control evidence changed")
        integrity_breach = True
    finalized = guardian.finalize_lane(critic_runner=None)
    if provider == "claude" and events.is_file():
        atomic_write(report, final_message or claude_result_message(events))
    elif provider == "agy":
        extracted = stream_verdict.resolve_agy_report_to_write(events, final_message=final_message, observed_status=observed_status)
        if extracted is not None:
            atomic_write(report, extracted)
    if provider == "codex" and not test_mode and observed_status in {"timeout", "paused"}:
        report_text = ""
    elif provider == "codex" and not test_mode:
        report_text = _read_relative_regular_file(
            report.parent,
            report.name,
            label="canonical worker report",
        ).decode("utf-8", "strict")
    else:
        report_text = (
            report.read_text(encoding="utf-8", errors="replace")
            if report.is_file()
            else ""
        )
    report_verdict = task_report_verdict(report_text, worker_report_contract,
                                        interrupted=observed_status)
    if runtime_adapter and not getattr(handle, "adapter_result", {}).get("protocol_valid"):
        report_verdict["passed"] = False
        report_verdict["failures"].append("adapter result protocol incomplete or contradictory")
    return integrity_breach, report_verdict


def _assemble_guardian_summary(
    *,
    authority: dict[str, Any],
    launch: dict[str, Any],
    advisory: dict[str, Any],
    exec_state: dict[str, Any],
    report_verdict: dict[str, Any],
    brief_text: str,
    brief_digest: str,
    task_digest: str,
    binding_artifact_digest: str,
    root: Path,
    control_root: Path,
    run_ledger_path: Path,
    events: Path,
    status_path: Path,
    test_mode: bool,
) -> tuple[dict[str, Any], list[str]]:
    guardian = advisory["guardian"]
    worker_report_contract = launch["worker_report_contract"]
    execution_binding_sha256 = authority["execution_binding_sha256"]
    frozen_binding = launch["frozen_binding"]
    installed_authority = launch["installed_authority"]
    broker_request = launch["broker_request"]
    broker_probe_evidence = launch["broker_probe_evidence"]
    broker_terminal = launch["broker_terminal"]
    brief_origin = authority["brief_origin"]
    brief_relative_identity = authority["brief_relative_identity"]
    task_origin = authority["task_origin"]
    task_definition = authority["task_definition"]
    owned_paths = authority["owned_paths"]
    profile_preflight = launch["profile_preflight"]
    runtime_adapter = launch["runtime_adapter"]
    run_result = exec_state["run_result"]
    usage_report = exec_state["usage_report"]
    handle = exec_state["handle"]
    cleanup_result = exec_state["cleanup_result"]
    phase_heartbeat = exec_state["phase_heartbeat"]
    observed_status = exec_state["observed_status"]
    summary = guardian.summary()
    summary["report_contract"] = worker_report_contract
    summary["task_report_verdict"] = report_verdict
    summary["execution_binding"] = {
        "schema": EXECUTION_BINDING_SCHEMA,
        "sha256": execution_binding_sha256,
        "artifact": frozen_binding.name,
        "artifact_sha256": binding_artifact_digest,
    }
    summary["native_broker"] = {
        "installed_authority_sha256": (
            installed_authority.get("authority_sha256")
            if installed_authority is not None
            else None
        ),
        "runtime_generation": (
            installed_authority.get("runtime_generation")
            if installed_authority is not None
            else None
        ),
        "request_sha256": (
            broker_request.get("request_sha256")
            if broker_request is not None
            else None
        ),
        "probe_receipt_sha256": (
            broker_probe_evidence.get("probe_receipt", {}).get("receipt_sha256")
            if broker_probe_evidence is not None
            else None
        ),
        "observed_denial": (
            bool(broker_probe_evidence.get("observed_denial"))
            if broker_probe_evidence is not None
            else False
        ),
        "policy_pause": (
            bool(broker_probe_evidence.get("policy_pause"))
            if broker_probe_evidence is not None
            else False
        ),
        "execution_prevented": (
            bool(broker_probe_evidence.get("execution_prevented"))
            if broker_probe_evidence is not None
            else False
        ),
        "terminal_receipt_sha256": (
            broker_terminal.get("receipt_sha256")
            if broker_terminal is not None
            else None
        ),
        "terminal_domain": (
            broker_terminal.get("termination_domain")
            if broker_terminal is not None
            else None
        ),
        "terminal_reason": (
            broker_terminal.get("termination_reason")
            if broker_terminal is not None
            else None
        ),
    }
    summary["brief"] = {
        "origin": brief_origin,
        "sha256": hashlib.sha256(brief_text.encode("utf-8")).hexdigest(),
        "relative_path": brief_relative_identity,
        "mode": "0400-static-control",
    }
    summary["task_authority"] = {
        "origin": task_origin,
        "sha256": task_digest,
        "task_id": task_definition["task_id"],
        "base_commit": task_definition["base_commit"],
        "brief_sha256": brief_digest,
        "brief_relative_path": brief_relative_identity,
        "worktree": str(root),
        "git_common_dir": _git_common_directory(root, test_mode=test_mode),
        "control_root": str(control_root),
        "owned_paths": owned_paths,
        "path_schema": "canonical-worktree-relative-v1",
        "execution_binding_sha256": execution_binding_sha256,
        "binding_artifact": frozen_binding.name,
        "mode": "0400-static-control",
    }
    summary["policy_enforcement"] = {
        "mode": "advisory",
        "profile": "provider-native",
        "profile_supported": bool(profile_preflight.get("supported")),
        "preflight_evidence": str(profile_preflight.get("evidence") or ""),
        "initialize_attempts": list(
            profile_preflight.get("initialize_attempts") or []
        ),
        "owned_paths": owned_paths,
        "network_enabled": None,
        "tmpdir": "native-host",
        "slash_tmp": "native-host",
        "observed_denial": False,
        "execution_prevented": bool(
            broker_probe_evidence.get("execution_prevented")
            if broker_probe_evidence is not None
            else profile_preflight.get("execution_prevented")
        ),
        "policy_pause": bool(
            broker_probe_evidence.get("policy_pause")
            if broker_probe_evidence is not None
            else False
        ),
    }
    summary["execution"] = {
        "run_id": run_result.run_id if run_result else None,
        "returncode": run_result.returncode if run_result else None,
        "stop_reason": run_result.stop_reason if run_result else "error",
        "output_present": run_result.output_present if run_result else False,
        "usage_report": usage_report,
        "event_capture": getattr(handle, "event_capture", None),
        "cleanup_quiescent": (
            cleanup_result.quiescent if cleanup_result else False
        ),
        "cleanup_error_count": (
            len(cleanup_result.errors) if cleanup_result else 1
        ),
        "tree_scope": cleanup_result.tree_scope if cleanup_result else "unknown",
        "phase_heartbeat": (
            validate_phase_heartbeat_rows(phase_heartbeat.rows)
            if phase_heartbeat is not None and phase_heartbeat.rows
            else None
        ),
    }
    if runtime_adapter:
        summary["runtime_adapter"] = {k: v for k, v in getattr(handle, "adapter_result", {}).items() if k != "message"}
    invariant_failures = terminal_invariant_failures(summary, run_ledger_path)
    summary["terminal_invariants"] = {
        "quiescent": not invariant_failures,
        "failure_count": len(invariant_failures),
        "failures": invariant_failures,
    }
    if observed_status in {"timeout", "paused", "awaiting_human"}:
        # This is a host-produced checkpoint, never a replacement worker
        # report, an effect verification, or permission to start again.
        summary["interrupted_closeout"] = {
            "run_id": run_result.run_id if run_result else None,
            "status": observed_status, "completion": "incomplete",
            "report_state": report_verdict["state"],
            "usage_state": usage_report["state"] if usage_report else "unknown",
            "automatic_retry": False, "authority_transferred": False,
            "evidence_refs": [events.name, run_ledger_path.name, status_path.name],
            "worktree_changes_ref": "worktree_changes",
            "remaining": ["review_preserved_worktree_and_evidence",
                          "verify_effects_before_explicit_continuation"],
        }
    return summary, invariant_failures


def _finalize_run_task_success(
    args: argparse.Namespace,
    root: Path,
    state: Path,
    *,
    started: float,
    provider: str,
    intent_path: Path,
    report: Path,
    status_path: Path,
    run_ledger_path: Path,
    dispatch_registry_path: Path,
    request_id: str,
    dispatch_segment: dict[str, Any],
    checked_task_definition: dict[str, Any],
    guardian: AdvisorySession,
    exec_state: dict[str, Any],
    integrity_breach: bool,
    report_verdict: dict[str, Any],
    summary: dict[str, Any],
    invariant_failures: list[str],
    test_mode: bool,
) -> int:
    status = exec_state["status"]
    returncode = exec_state["returncode"]
    run_result = exec_state["run_result"]
    cleanup_result = exec_state["cleanup_result"]
    phase_heartbeat = exec_state["phase_heartbeat"]
    atomic_write(
        state / f"{args.slug}.guardian.json",
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )
    prompt_compiler.write_manifest_into_guardian(
        state / f"{args.slug}.guardian.json",
        prompt_compiler.compile_managed_prompt(p0_blocks=(str(summary.get("brief", {}).get("sha256") or ""),), brief_text=str(checked_task_definition.get("task_id") or ""), repo_root=root, backend=provider)["manifest"],
    )
    if status not in {"timeout", "paused", "awaiting_human"}:
        status = (
            "success" if (
                returncode == 0
                and report_verdict["passed"]
                and not invariant_failures
                and not integrity_breach
            )
            else "failed"
        )
    duration = int(time.monotonic() - started)
    atomic_write(
        status_path,
        f"status={status} rc={returncode} duration={duration}s "
        f"sandbox=provider-native "
        f"provider={provider} guardian=advisory "
        f"observed_denial=false "
        f"execution_prevented={str(bool(summary['policy_enforcement']['execution_prevented'])).lower()} "
        f"report_verdict={'passed' if report_verdict['passed'] else 'failed'} "
        f"report_failure_count={len(report_verdict['failures'])} "
        f"run={run_result.run_id if run_result else 'unknown'} "
        f"stop={run_result.stop_reason if run_result else 'error'} "
        f"quiescent={str(bool(cleanup_result and cleanup_result.quiescent)).lower()} "
        f"intent={intent_path} last={report}\n",
    )
    if phase_heartbeat is not None and not phase_heartbeat.terminal:
        phase_heartbeat.publish(
            "run_finalized",
            reason=status,
            terminal=True,
        )
        phase_heartbeat.flush()
    print(
        f"SULDE AGENT DONE slug={args.slug} provider={provider} "
        f"status={status} rc={returncode} duration={duration}s"
    )
    if run_result is not None and status != "paused":
        # A policy pause is an interrupt with intent to continue: the
        # attempt stays resumable by plain resubmission.
        try:
            record_dispatch_closed(
                dispatch_registry_path,
                request_id=request_id,
                attempt=int(dispatch_segment["attempt"]),
                run_id=run_result.run_id,
                outcome="terminal",
                stop_reason=run_result.stop_reason,
                task_status=status,
                returncode=returncode,
            )
        except DispatchRegistryError as error:
            print(
                f"SULDE AGENT DISPATCH: registry close deferred: {error}",
                file=sys.stderr,
            )
    if not report_verdict["passed"]:
        for failure in report_verdict["failures"]:
            print(f"REPORT VERDICT: FAIL: {failure}")
    _record_terminal_retrospective(
        state, slug=args.slug, root=root,
        task_id=str(checked_task_definition["task_id"]), guardian=guardian,
        run_ledger_path=run_ledger_path, status_path=status_path,
        status=status, report_passed=report_verdict["passed"],
        summary=summary, test_mode=test_mode,
    )
    _display_engineering_closeout(root, getattr(args, "engineering_mapping", None), str(checked_task_definition["task_id"]))
    return 0 if status == "success" else 1



def _handle_run_task_failure(
    args: argparse.Namespace,
    root: Path,
    state: Path,
    *,
    error: Exception,
    started: float,
    provider: str,
    task_definition: dict[str, Any],
    worker_report_contract: dict[str, Any],
    dispatch_registry_path: Path,
    request_id: str,
    dispatch_segment: dict[str, Any],
    run_ledger_path: Path,
    events: Path,
    stderr_path: Path,
    status_path: Path,
    report: Path,
    guardian: AdvisorySession | None,
    exec_state: dict[str, Any],
    test_mode: bool,
) -> int:
    status = exec_state["status"]
    observed_status = exec_state["observed_status"]
    returncode = exec_state["returncode"]
    phase_heartbeat = exec_state["phase_heartbeat"]
    run_result = exec_state["run_result"]
    handle = exec_state["handle"]
    duration = int(time.monotonic() - started)
    preserved_status = (
        status
        if status in {"paused", "awaiting_human", "timeout"}
        else observed_status
        if observed_status in {"paused", "awaiting_human", "timeout"}
        else ""
    )
    if phase_heartbeat is not None and not phase_heartbeat.terminal:
        phase_heartbeat.publish(
            "run_finalized",
            reason=(
                f"{preserved_status}:post_terminal_{type(error).__name__}"
                if preserved_status
                else f"failed:{type(error).__name__}"
            ),
            terminal=True,
        )
    if preserved_status and guardian is not None:
        try:
            terminal_summary = guardian.summary()
            terminal_summary["report_contract"] = worker_report_contract
            terminal_summary["terminal_preservation"] = {
                "status": preserved_status,
                "reason": f"post_terminal_{type(error).__name__}",
                "error": str(error)[:2_000],
            }
            atomic_write(
                state / f"{args.slug}.guardian.json",
                json.dumps(
                    terminal_summary,
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
            )
        except (
            OSError,
            UnicodeError,
        ):
            # Status preservation is based only on the parent monitor's
            # already-observed terminal, never on provider-authored bytes.
            pass
    atomic_write(
        status_path,
        f"status={preserved_status or 'failed'} "
        f"rc={returncode if preserved_status else 2} duration={duration}s "
        f"sandbox=provider-native "
        f"provider={provider} guardian=advisory "
        f"reason={'post_terminal_' + type(error).__name__ if preserved_status else type(error).__name__} "
        f"last={report}\n",
    )
    with stderr_path.open("a", encoding="utf-8") as stderr_stream:
        stderr_stream.write(f"{type(error).__name__}: {error}\n")
    _record_terminal_retrospective(
        state, slug=args.slug, root=root, task_id=str(task_definition["task_id"]),
        guardian=guardian, run_ledger_path=run_ledger_path, status_path=status_path,
        status=preserved_status or "failed",
        report_passed=False, test_mode=test_mode,
    )
    if run_result is not None and events.is_file():
        # C4: preserve already-observed usage even on a failed run.
        _record_usage_report(
            state,
            events,
            provider=provider,
            run_id=run_result.run_id,
            slug=args.slug,
            intent_id=(
                str(guardian.contract.get("intent_id") or "") or None
            ) if guardian is not None else None,
            session_id=str(guardian.session_id) if guardian is not None else None,
            capture=getattr(handle, "event_capture", None),
        )
    if run_result is not None and status != "paused":
        # A policy pause is an interrupt with intent to continue: the
        # attempt stays resumable by plain resubmission.
        try:
            record_dispatch_closed(
                dispatch_registry_path,
                request_id=request_id,
                attempt=int(dispatch_segment["attempt"]),
                run_id=run_result.run_id,
                outcome="terminal",
                stop_reason=run_result.stop_reason,
                task_status=status,
                returncode=returncode,
            )
        except DispatchRegistryError:
            pass
    print(f"SULDE AGENT FAILED slug={args.slug}: {error}", file=sys.stderr)
    return 1


def _build_run_task_paths_and_request_id(
    args: argparse.Namespace,
    state: Path,
    *,
    provider: str,
    execution_binding_sha256: str,
    launch_description: dict[str, Any],
) -> dict[str, Any]:
    # C2: dispatch-request identity.  The per-slug lock above already
    # serializes concurrent submissions; the registry below makes the request
    # identity survive process death so a crash window cannot double-dispatch.
    request_content_sha256 = hashlib.sha256(
        _canonical_json_bytes(
            {
                "slug": args.slug,
                "provider": provider,
                "effort": args.effort,
                "execution_binding_sha256": execution_binding_sha256,
                "launch_identity_sha256": launch_description_identity(
                    launch_description
                ),
            }
        )
    ).hexdigest()
    request_id = args.request_id or derive_request_id(
        "managed-run",
        args.slug,
        request_content_sha256,
    )
    report = state / f"{args.slug}.last.md"
    events = state / f"{args.slug}.events.jsonl"
    events_cursor = state / f"{args.slug}.events.cursor.json"
    stderr_path = state / f"{args.slug}.stderr.log"
    status_path = state / f"{args.slug}.status"
    baseline_path = state / f"{args.slug}.baseline"
    run_ledger_path = state / f"{args.slug}.run.jsonl"

    retry_created = False
    dispatch_registry_path = state / f"{args.slug}.dispatch.jsonl"
    return {
        "request_content_sha256": request_content_sha256,
        "request_id": request_id,
        "report": report,
        "events": events,
        "events_cursor": events_cursor,
        "stderr_path": stderr_path,
        "status_path": status_path,
        "baseline_path": baseline_path,
        "run_ledger_path": run_ledger_path,
        "dispatch_registry_path": dispatch_registry_path,
    }


def run_task(args: argparse.Namespace) -> int:
    validate_slug(args.slug)
    root = validated_root(args.worktree)
    dt = _load_dispatch_toggle()
    raw_provider = getattr(args, "provider", None)
    early_host = raw_provider if isinstance(raw_provider, str) and raw_provider.strip().lower() in dt.VALID_HOSTS else None
    _require_task_dispatch_enabled(cwd=root, host=early_host)
    test_mode = os.environ.get("SULDE_TEST_MODE") == "1"
    control_root = coordinator_control_root(root, args.control_root, test_mode=test_mode)
    authority = _resolve_run_authority_and_binding(
        args, root, control_root=control_root, test_mode=test_mode
    )
    launch = _resolve_run_provider_and_controls(
        args, root, authority, test_mode=test_mode
    )
    state = launch["state"]
    provider = launch["provider"]
    _require_task_dispatch_enabled(cwd=root, host=provider)
    execution_binding_sha256 = authority["execution_binding_sha256"]
    task_definition = authority["task_definition"]
    lock_handle = _acquire_task_lock(root, state, args.slug)
    run_ctx = _build_run_task_paths_and_request_id(
        args, state, provider=provider,
        execution_binding_sha256=execution_binding_sha256,
        launch_description=launch["launch_description"],
    )
    request_content_sha256 = run_ctx["request_content_sha256"]
    request_id = run_ctx["request_id"]
    report = run_ctx["report"]
    events = run_ctx["events"]
    events_cursor = run_ctx["events_cursor"]
    stderr_path = run_ctx["stderr_path"]
    status_path = run_ctx["status_path"]
    baseline_path = run_ctx["baseline_path"]
    run_ledger_path = run_ctx["run_ledger_path"]
    dispatch_registry_path = run_ctx["dispatch_registry_path"]
    dispatch_segment, retry_created, replay_rc = _open_or_replay_dispatch(
        args, state, dispatch_registry_path=dispatch_registry_path,
        request_id=request_id, request_content_sha256=request_content_sha256,
        provider=provider, report=report, status_path=status_path,
        task_definition=task_definition,
    )
    if replay_rc is not None:
        return replay_rc
    started = time.monotonic()
    guardian: AdvisorySession | None = None
    run_lease = None
    exec_state: dict[str, Any] = {
        "status": "failed", "returncode": 2, "observed_status": "running",
        "phase_heartbeat": None, "run_result": None, "cleanup_result": None,
        "usage_report": None, "final_message": "", "handle": None,
    }
    try:
        recovered_baseline, early_rc = _recover_previous_run_ledger(
            args, state, run_ledger_path=run_ledger_path, baseline_path=baseline_path,
            events=events, status_path=status_path, stderr_path=stderr_path, report=report,
            dispatch_registry_path=dispatch_registry_path, request_id=request_id,
            dispatch_segment=dispatch_segment, retry_created=retry_created,
            execution_binding_sha256=execution_binding_sha256, provider=provider,
        )
        if early_rc is not None:
            return early_rc
        (
            brief_text, brief_digest, task_digest, binding_artifact_digest,
            checked_task, checked_task_definition,
        ) = _freeze_baseline_and_revalidate_controls(
            args, root, state, recovered_baseline=recovered_baseline,
            baseline_path=baseline_path, brief=launch["brief"],
            brief_text=authority["brief_text"], frozen_task=launch["frozen_task"],
            task_payload=authority["task_payload"], frozen_binding=launch["frozen_binding"],
            binding_payload=authority["binding_payload"],
            brief_relative_identity=authority["brief_relative_identity"],
            execution_binding_sha256=execution_binding_sha256, test_mode=test_mode,
        )
        advisory = _prepare_advisory_session_and_prompt(
            args, root, state, brief=launch["brief"], brief_text=brief_text,
            owned_paths=authority["owned_paths"],
            execution_binding_sha256=execution_binding_sha256,
            provider=provider, runtime_adapter=launch["runtime_adapter"],
            checked_task=checked_task, checked_task_definition=checked_task_definition,
            baseline_path=baseline_path, frozen_task=launch["frozen_task"],
            frozen_binding=launch["frozen_binding"], run_ledger_path=run_ledger_path,
            durable_report_relative=launch["durable_report_relative"],
            engineering_delivery=launch["engineering_delivery"],
            launch_description_sha256=launch["launch_description_sha256"],
            test_mode=test_mode,
        )
        guardian = advisory["guardian"]
        intent_path = advisory["intent_path"]
        run_lease = _acquire_run_admission_lease(
            state, args.slug, provider=provider, test_mode=test_mode,
            installed_authority=launch["installed_authority"],
            generation_fence_kb_home=launch["generation_fence_kb_home"],
            status_path=status_path, report=report,
        )
        _execute_and_monitor_provider(
            args, root, state, exec_state, launch=launch, advisory=advisory,
            run_ledger_path=run_ledger_path, dispatch_registry_path=dispatch_registry_path,
            request_id=request_id, dispatch_segment=dispatch_segment,
            checked_task_definition=checked_task_definition,
            execution_binding_sha256=execution_binding_sha256,
            events=events, events_cursor=events_cursor, stderr_path=stderr_path,
            report=report, test_mode=test_mode,
        )
        integrity_breach, report_verdict = _verify_controls_and_read_report(
            root, state, authority=authority, launch=launch, advisory=advisory,
            exec_state=exec_state, brief_digest=brief_digest, task_digest=task_digest,
            binding_artifact_digest=binding_artifact_digest, events=events,
            report=report, test_mode=test_mode,
        )
        summary, invariant_failures = _assemble_guardian_summary(
            authority=authority, launch=launch, advisory=advisory,
            exec_state=exec_state, report_verdict=report_verdict,
            brief_text=brief_text, brief_digest=brief_digest, task_digest=task_digest,
            binding_artifact_digest=binding_artifact_digest, root=root,
            control_root=control_root, run_ledger_path=run_ledger_path,
            events=events, status_path=status_path, test_mode=test_mode,
        )
        return _finalize_run_task_success(
            args, root, state, started=started, provider=provider,
            intent_path=intent_path, report=report, status_path=status_path,
            run_ledger_path=run_ledger_path, dispatch_registry_path=dispatch_registry_path,
            request_id=request_id, dispatch_segment=dispatch_segment,
            checked_task_definition=checked_task_definition, guardian=guardian,
            exec_state=exec_state, integrity_breach=integrity_breach,
            report_verdict=report_verdict, summary=summary,
            invariant_failures=invariant_failures, test_mode=test_mode,
        )
    except (
        AgentRuntimeError, ExecutionBackendError, ProviderError,
        AuditCursorError, LaunchDescriptionError, DispatchRegistryError,
        RunConcurrencyError, OSError, UnicodeError, subprocess.SubprocessError,
    ) as error:
        return _handle_run_task_failure(
            args, root, state, error=error, started=started, provider=provider,
            task_definition=task_definition,
            worker_report_contract=launch["worker_report_contract"],
            dispatch_registry_path=dispatch_registry_path, request_id=request_id,
            dispatch_segment=dispatch_segment, run_ledger_path=run_ledger_path,
            events=events, stderr_path=stderr_path, status_path=status_path,
            report=report, guardian=guardian, exec_state=exec_state,
            test_mode=test_mode,
        )
    finally:
        phase_heartbeat = exec_state["phase_heartbeat"]
        if phase_heartbeat is not None:
            phase_heartbeat.flush()
        if run_lease is not None:
            try:
                run_lease.release()
            except RunConcurrencyError as lease_error:
                print(
                    f"SULDE AGENT LEASE: release failed: {lease_error}",
                    file=sys.stderr,
                )
        try:
            unlock(lock_handle)
        finally:
            lock_handle.close()


def has_check_evidence(line: str) -> bool:
    if not line.lstrip().startswith("✅"):
        return False
    command = re.search(r"`[^`\r\n]+`", line)
    succeeded = re.search(r"\bexit\s+0\b", line, re.IGNORECASE)
    observable = re.search(
        r"\bexit\s+0\b\s*(?:，|,|；|;)\s*(?!<可观察结果>)(?=\S).+\S",
        line,
        re.IGNORECASE,
    )
    return command is not None and succeeded is not None and observable is not None


def verify_task(args: argparse.Namespace) -> int:
    validate_slug(args.slug)
    root = validated_root(args.worktree)
    test_mode = os.environ.get("SULDE_TEST_MODE") == "1"
    state = root / STATE_DIRECTORY
    if not state.is_dir() or state.is_symlink():
        raise AgentRuntimeError(f"state directory is unavailable: {state}")
    brief_path = state / f"{args.slug}.brief.md"
    if not os.path.lexists(brief_path):
        brief_path = state / f"{args.slug}.md"
    brief_payload, brief_digest, _ = safe_control_read(
        brief_path,
        allowed_parent=state,
        expected_sha256=args.brief_sha256,
        local_static_copy=True,
    )
    try:
        brief_text = brief_payload.decode("utf-8")
    except UnicodeError as error:
        raise AgentRuntimeError("brief is not valid UTF-8") from error
    frozen_task_path = state / f"{args.slug}.task.json"
    if not os.path.lexists(frozen_task_path):
        raise AgentRuntimeError("strict verify requires the frozen task authority artifact")
    if not test_mode and not args.task_id:
        raise AgentRuntimeError("strict verify requires --task-id authority")
    task_payload, verified_task_digest, _ = safe_control_read(
        frozen_task_path,
        allowed_parent=state,
        expected_sha256=args.task_definition_sha256,
        local_static_copy=True,
    )
    frozen_task, verified_owned_paths = _parse_task_definition(
        task_payload,
        root,
        expected_task_id=args.task_id,
        test_mode=test_mode,
    )
    frozen_binding_path = state / f"{args.slug}.task-binding.json"
    if not os.path.lexists(frozen_binding_path):
        raise AgentRuntimeError(
            "strict verify requires the frozen execution binding artifact"
        )
    binding_payload, binding_artifact_digest, _ = safe_control_read(
        frozen_binding_path,
        allowed_parent=state,
        expected_sha256=None,
        local_static_copy=True,
    )
    frozen_binding, _artifact_binding_digest = parse_execution_binding_artifact(
        binding_payload
    )
    brief_authority = frozen_binding.get("brief")
    if not isinstance(brief_authority, dict):
        raise AgentRuntimeError("execution binding brief authority is invalid")
    brief_relative_identity = _canonical_brief_relative_identity(
        brief_authority.get("relative_path")
    )
    expected_binding = execution_binding_envelope(
        task_payload=task_payload,
        task=frozen_task,
        brief_relative_path=brief_relative_identity,
        brief_sha256=brief_digest,
        root=root,
        owned_paths=verified_owned_paths,
        test_mode=test_mode,
    )
    execution_binding_sha256 = validate_execution_binding(
        binding_payload,
        expected=expected_binding,
    )
    worker_report_contract = report_contract_for_brief(brief_text)
    worker_report_contract["execution_binding_sha256"] = (
        execution_binding_sha256
    )
    worker_report_contract["enforce_current_execution_binding"] = (
        not test_mode
    )
    status_path = state / f"{args.slug}.status"
    baseline_path = state / f"{args.slug}.baseline"
    report_path = state / f"{args.slug}.last.md"
    guardian_path = state / f"{args.slug}.guardian.json"
    run_ledger_path = state / f"{args.slug}.run.jsonl"
    failures: list[str] = []

    status = (
        status_path.read_text(encoding="utf-8", errors="replace")
        if status_path.is_file()
        else ""
    )
    if not status.startswith("status=success "):
        failures.append("terminal status is missing or not success")
    try:
        guardian = json.loads(guardian_path.read_text(encoding="utf-8"))
        if not isinstance(guardian, dict):
            raise ValueError("guardian summary root is not an object")
        failures.extend(
            terminal_invariant_failures(guardian, run_ledger_path)
        )
        if guardian.get("report_contract") != worker_report_contract:
            failures.append("guardian report contract does not match the brief contract")
        task_authority = guardian.get("task_authority")
        policy = guardian.get("policy_enforcement")
        brief_evidence = guardian.get("brief")
        guardian_binding = guardian.get("execution_binding")
        if (
            not isinstance(task_authority, dict)
            or not isinstance(policy, dict)
            or not isinstance(brief_evidence, dict)
        ):
            failures.append("guardian task authority evidence is missing")
        else:
            expected_authority = {
                "sha256": verified_task_digest,
                "task_id": frozen_task["task_id"],
                "base_commit": frozen_task["base_commit"],
                "brief_sha256": brief_digest,
                "brief_relative_path": brief_relative_identity,
                "worktree": str(root),
                "git_common_dir": _git_common_directory(root, test_mode=test_mode),
                "owned_paths": verified_owned_paths,
                "path_schema": "canonical-worktree-relative-v1",
                "execution_binding_sha256": execution_binding_sha256,
                "binding_artifact": frozen_binding_path.name,
                "mode": "0400-static-control",
            }
            for key, expected in expected_authority.items():
                if task_authority.get(key) != expected:
                    failures.append(f"guardian task authority {key} drifted")
            if not isinstance(task_authority.get("control_root"), str) or not Path(
                task_authority.get("control_root") or "."
            ).is_absolute():
                failures.append("guardian task authority control_root is invalid")
            if policy.get("owned_paths") != verified_owned_paths:
                failures.append("provider policy owned_paths drifted")
            if not policy.get("owned_paths"):
                failures.append("provider policy owned_paths are empty")
            if brief_evidence.get("sha256") != brief_digest:
                failures.append("guardian brief digest drifted")
            if brief_evidence.get("relative_path") != brief_relative_identity:
                failures.append("guardian brief relative identity drifted")
            if brief_evidence.get("mode") != "0400-static-control":
                failures.append("guardian brief mode is not frozen")
            expected_guardian_binding = {
                "schema": EXECUTION_BINDING_SCHEMA,
                "sha256": execution_binding_sha256,
                "artifact": frozen_binding_path.name,
                "artifact_sha256": binding_artifact_digest,
            }
            if guardian_binding != expected_guardian_binding:
                failures.append("guardian execution binding drifted")
        if guardian.get("schema") != "sulde-managed-advisory-summary-v1":
            failures.append("guardian summary schema is not sulde-managed-advisory-summary-v1")
        try:
            verify_run_ledger_binding(
                run_ledger_path,
                execution_binding_sha256,
            )
        except (AgentRuntimeError, ExecutionBackendError) as error:
            failures.append(str(error))
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
    ) as error:
        failures.append(f"guardian summary cannot be verified: {error}")
    try:
        before = json.loads(baseline_path.read_text(encoding="utf-8"))
        if not isinstance(before, dict):
            raise ValueError("baseline root is not an object")
        changes = changed_paths(before, snapshot(root))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        failures.append(f"baseline cannot be verified: {error}")
        changes = []

    def task_allows(relative: str) -> bool:
        for owned in verified_owned_paths:
            if owned.endswith("/**"):
                base = owned[:-3]
                if relative == base or relative.startswith(base + "/"):
                    return True
            elif relative == owned:
                return True
        return False

    violations = [line for line in changes if not task_allows(line[2:])]
    if violations:
        failures.append("out-of-scope changes: " + ", ".join(violations))

    if not test_mode:
        try:
            _durable_report_path, durable_report_raw = _read_durable_worker_report(
                root,
                verified_owned_paths,
            )
            report_raw = _read_relative_regular_file(
                report_path.parent,
                report_path.name,
                label="canonical worker report",
            )
            report_text = report_raw.decode("utf-8", "strict")
            if _canonical_provider_final_bytes(report_text) != report_raw:
                failures.append("canonical worker report byte shape drifted")
            if durable_report_raw != report_raw:
                failures.append("durable worker report changed after receipt binding")
            report = report_text
        except (AgentRuntimeError, UnicodeError) as error:
            failures.append(str(error))
            report = ""
    else:
        report = (
            report_path.read_text(encoding="utf-8", errors="replace")
            if report_path.is_file()
            else ""
        )
    report_verdict = task_report_verdict(report, worker_report_contract)
    failures.extend(report_verdict["failures"])

    print("=== 终态 ===")
    print(status.strip() or "（缺失）")
    print("=== 本轮改动 ===")
    print("\n".join(changes) if changes else "（无改动）")
    print("=== 汇报正文 ===")
    print(report.rstrip() or "（缺失）")
    if failures:
        for failure in failures:
            print(f"FAIL: {failure}")
        print("=== VERIFY: FAIL ===")
        return 1
    print("=== VERIFY: PASS ===")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    run_parser = actions.add_parser("run", help="run one approved task")
    run_parser.add_argument("worktree", type=Path)
    run_parser.add_argument("slug")
    run_parser.add_argument("brief", type=Path)
    run_parser.add_argument("--brief-sha256")
    run_parser.add_argument(
        "--control-root",
        type=Path,
        help="coordinator guardian-program root containing briefs/ and task-definitions/",
    )
    run_parser.add_argument("--task-definition", type=Path)
    run_parser.add_argument("--task-definition-sha256")
    run_parser.add_argument("--task-id")
    run_parser.add_argument("--engineering-mapping", help="explicit worktree-relative observation input")
    run_parser.add_argument("--engineering-handoff", help="explicit non-authorizing successor receipt")
    run_parser.add_argument(
        "--owned-path",
        action="append",
        default=[],
        help="exact task-owned path; must match --task-definition when both are used",
    )
    run_parser.add_argument("--provider", choices=("auto", "claude", "codex", "agy", "adapter:cli-jsonl-v1"))
    run_parser.add_argument("--runtime-adapter", type=Path, help="explicit versioned CLI adapter descriptor; no host fallback")
    run_parser.add_argument("--effort", choices=("low", "medium", "high"), default="high")
    run_parser.add_argument(
        "--guardian-mode",
        choices=("off", "shadow", "enforce"),
        default=os.environ.get("SULDE_GUARDIAN_MODE", "shadow"),
    )
    run_parser.add_argument("--intent-contract", type=Path)
    run_parser.add_argument("--resume-context", type=Path)
    run_parser.add_argument(
        "--semantic-critic",
        action="store_true",
        help="opt in to extra provider calls over changed local artifacts after secret scanning",
    )
    run_parser.add_argument(
        "--request-id",
        default=None,
        help=(
            "explicit dispatch request id; resubmitting the same id with "
            "different content is rejected, the same id with identical "
            "content resumes its attempt"
        ),
    )
    run_parser.add_argument(
        "--retry",
        action="store_true",
        help=(
            "explicit retry operation: open the next linked attempt for a "
            "closed, retryable request (an ordinary duplicate never starts "
            "a new launch); requires --retry-op"
        ),
    )
    run_parser.add_argument(
        "--retry-op",
        default=None,
        help=(
            "stable retry-operation identity; the same identity always "
            "resolves to the same attempt, even when the retry itself "
            "failed or timed out"
        ),
    )
    run_parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("SULDE_AGENT_TIMEOUT", "900")),
    )
    verify_parser = actions.add_parser("verify", help="verify one task artifact set")
    verify_parser.add_argument("worktree", type=Path)
    verify_parser.add_argument("slug")
    verify_parser.add_argument("--allowed-paths", default=".*")
    verify_parser.add_argument("--brief-sha256")
    verify_parser.add_argument("--task-definition-sha256")
    verify_parser.add_argument("--task-id")

    provision_parser = actions.add_parser(
        "provision", help="create one exact repository-local task worktree"
    )
    provision_parser.add_argument("repository", type=Path)
    provision_parser.add_argument("worktree", type=Path)
    provision_parser.add_argument("--branch", required=True)
    provision_parser.add_argument("--base-ref", required=True)
    provision_parser.add_argument("--base-commit", required=True)

    commit_parser = actions.add_parser(
        "commit", help="commit one exact staged task path set"
    )
    commit_parser.add_argument("worktree", type=Path)
    commit_parser.add_argument("--expected-head", required=True)
    commit_parser.add_argument("--message", required=True)
    commit_parser.add_argument("--path", action="append", required=True)

    merge_parser = actions.add_parser(
        "merge", help="fast-forward one exact task or release ref"
    )
    merge_parser.add_argument("worktree", type=Path)
    merge_parser.add_argument("--target-branch", choices=("dev", "main"), required=True)
    merge_parser.add_argument("--source-ref", required=True)
    merge_parser.add_argument("--expected-target-head", required=True)
    merge_parser.add_argument("--expected-source-head", required=True)
    merge_parser.add_argument("--path", action="append", required=True)
    args = parser.parse_args()
    if getattr(args, "timeout", 1) <= 0:
        parser.error("--timeout must be greater than zero")
    return args


def main() -> int:
    if os.name == "nt":
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if callable(getattr(stream, "reconfigure", None)):
                stream.reconfigure(encoding="utf-8", errors="strict")
    args = parse_args()
    try:
        if args.action == "run":
            stream_verdict.check_reentry_guard()
        handlers = {
            "run": run_task,
            "verify": verify_task,
            "provision": provision_worktree,
            "commit": commit_worktree,
            "merge": merge_worktree,
        }
        return handlers[args.action](args)
    except (
        AgentRuntimeError,
        ExecutionBackendError,
        ProviderError,
        AuditCursorError,
        stream_verdict.ManagedReentryError,
        OSError,
        UnicodeError,
    ) as error:
        print(f"SULDE AGENT RUNTIME: FAIL: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
