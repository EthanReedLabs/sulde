#!/usr/bin/env python3
"""Install or upgrade Sulde for Codex and prove the installed runtime is usable."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import selectors
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Sequence
import uuid
from datetime import datetime, timedelta, timezone


# Installation verifies and executes staged Python entrypoints.  Neither the
# installer nor its Python children may add derived bytecode to immutable
# delivery/cache trees whose identity is digest-bound.
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "kb"))
sys.path.insert(0, str(ROOT / "scripts" / "release"))
sys.path.insert(0, str(ROOT / "tools" / "kb-index"))
from command_template import split_command_template  # noqa: E402
import claude_statusline  # noqa: E402
from pipe_read_selector import pipe_read_selector  # noqa: E402
from python_environment import (PythonEnvironmentError, inspect_python, invoking_environment,
                                same_runtime, validate_python)  # noqa: E402
from codex_cli_contract import (  # noqa: E402
    DEFAULT_CODEX_EXECUTABLE,
    NATIVE_AUTHORITY_SPEC_VERSION,
    AUDITED_CODEX_VERSION,
    CodexCliContractError,
    canonical_codex_help_observation,
    codex_probe_environment,
    codex_probe_spec,
    successful_version_identity,
)
import codex_hook_package as hook_package  # noqa: E402
import codex_plugin_config as plugin_config  # noqa: E402
import install_issue  # noqa: E402
import plugin_install_common  # noqa: E402
import windows_bridge_migration as bridge_migration  # noqa: E402
from host_capabilities import (  # noqa: E402
    HostCapabilityError,
    readiness_projection,
    validate_artifact,
)
from install_transaction_journal import (  # noqa: E402
    JournalError,
    Transaction,
    begin_transaction,
    load_active_transaction,
    load_transaction,
)
from knowledge_history import HistoryError, load_history  # noqa: E402
from sulde_paths import (  # noqa: E402
    kb_home as canonical_kb_home,
    launcher_home as canonical_launcher_home,
)
from sulde_paths import layout as sulde_layout  # noqa: E402
from sulde_home_migration import (  # noqa: E402
    QUIESCENCE_SCHEMA,
    MigrationError as HomeMigrationError,
    apply as apply_home_migration,
    ensure_contract_identity_map,
    rollback as rollback_home_migration,
)
from memory_home_reconcile import (  # noqa: E402
    MemoryReconcileError,
    plan as plan_memory_reconciliation,
    reconcile as reconcile_memory_homes,
    restore_legacy_write_mode,
)

STAGER = ROOT / "scripts" / "release" / "stage_plugin.py"
MARKETPLACE_NAME = "sulde-local"
PLUGIN_SELECTOR = "sulde@sulde-local"
REQUIRED_CODEX_HOOK_EVENTS = (
    "preToolUse",
    "permissionRequest",
    "postToolUse",
    "sessionStart",
    "userPromptSubmit",
    "stop",
)
LAUNCHER_NAMES = (
    "sulde-statusline.py",
    "kb-index",
    "sulde-kb-mcp",
    "mem-sync",
    "model-dispatch",
    "intent-guardian",
    "sulde-hygiene",
    ".sulde-launchers.json",
    ".sulde-command-effects.json",
    "sulde-codex-hook",
)
LIVE_SESSION_BRIDGE_FILES = (
    Path("scripts/run-hook.sh"),
    Path("scripts/run-hook.ps1"),
)
DEPLOYMENT_LOCK_NAME = ".deployment.lock"
DEPLOYMENT_GENERATION_NAME = "deployment-generation.json"
GENERATION_SWITCH_FENCE_NAME = ".generation-switch-fence.json"
GENERATION_SWITCH_FENCE_SCHEMA = "sulde-generation-switch-fence-v1"
RUNTIME_OWNER_NAME = "runtime-owner.json"
INSTALL_RECOVERY_NAME = ".install-recovery"
DELIVERY_GENERATION_SCHEMA = "sulde-delivery-generation-v1"
DELIVERY_GENERATION_NAME = "generation.json"
NATIVE_AUTHORITY_SCHEMA = "sulde-installed-native-runtime-authority-v1"
CANDIDATE_RECEIPT_SCHEMA = "sulde-codex-candidate-verification-v1"
PERMISSION_PROFILE_SPEC_VERSION = 4
INSTALLER_NATIVE_RUNTIME_INVENTORY = (
    (Path("scripts/kb/agent-runtime.py"), 0o755),
    (Path("scripts/kb/codex_cli_contract.py"), 0o644),
)
RETIRED_SCHEDULER_LABELS = frozenset(
    {
        "com.sulde.codex-cache-repair",
        "com.sulde.kb-weekly-calibrate",
    }
)


class InstallError(RuntimeError):
    """The install transaction failed or its evidence is incomplete."""


class CommittedCleanupError(InstallError):
    """The verified generation committed; cleanup failure cannot authorize rollback."""


@dataclass(frozen=True)
class CommandResult:
    command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


class InstallQueryError(InstallError):
    """Keep query evidence private while giving callers a precise safe reason."""

    def __init__(self, query, reason, *, result=None, error=None, command=()):
        original = error
        seen = set()
        while original is not None and original.__cause__ is not None and id(original) not in seen:
            seen.add(id(original))
            original = original.__cause__
        if isinstance(original, subprocess.TimeoutExpired):
            reason = "query_timeout"
        source = result if result is not None else original

        def text(value):
            return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""

        self.query_diagnostic = {
            "schema": "sulde-install-query-diagnostic-v1", "query": query, "reason": reason,
            "command": list(command or getattr(source, "command", getattr(source, "cmd", ()))),
            "returncode": getattr(source, "returncode", None),
            "stdout": text(getattr(source, "stdout", getattr(source, "output", ""))),
            "stderr": text(getattr(source, "stderr", "")),
            "error_kind": type(original).__name__ if original is not None else None,
            "error_message": str(original) if original is not None else None,
        }
        suffix = (f" (exit={result.returncode})" if result is not None else "")
        super().__init__(f"Codex {query}: {reason}{suffix}")


Runner = Callable[..., CommandResult]


@dataclass(frozen=True)
class LegacyPluginSource:
    """One old cache path and the bytes used to reconstruct it after a switch."""

    target: Path
    source: Path
    mode: str


@dataclass(frozen=True)
class WarmTreeState:
    """Validated mutable cache state, distinct from an immutable release tree."""

    tree_sha256: str
    normalized_tree_sha256: str
    bytecode_inventory: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class PreparedArtifact:
    """Validated immutable artifact evidence reusable inside one install lock."""

    marketplace: Path
    descriptor: dict[str, Any]
    plugin_tree_sha256: str


@dataclass(frozen=True)
class CacheRetirement:
    alias: Path
    target: Path
    source: Path
    prestate: WarmTreeState
    expected_tree_sha256: str
    record: Path
    alias_preexisting: bool
    preexisting_target: Path | None
    retain_directory: bool = False
    migration_files: tuple[dict[str, Any], ...] = ()

    @property
    def alias_mode(self) -> str | None:
        if not self.retain_directory:
            return None
        return bridge_migration.ALIAS_MODE_RETAINED_BRIDGE_MIGRATION if self.migration_files else bridge_migration.ALIAS_MODE_RETAINED_DIRECTORY


def configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="strict")
            except (LookupError, OSError):
                pass


def run_command(
    command: Sequence[str],
    *,
    input_text: str | None = None,
    environment: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 180,
    check: bool = True,
) -> CommandResult:
    try:
        completed = subprocess.run(
            list(command),
            input=input_text,
            env=environment,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InstallError(f"command unavailable: {' '.join(command)}: {error}") from error
    result = CommandResult(
        tuple(str(value) for value in command),
        completed.returncode,
        completed.stdout,
        completed.stderr,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-1000:]
        raise InstallError(
            f"command failed exit={result.returncode}: {' '.join(result.command)}: {detail}"
        )
    return result


def _json_output(result: CommandResult) -> dict[str, Any]:
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        detail = (result.stderr or result.stdout).strip()[-1000:]
        raise InstallError(
            f"command returned invalid JSON: {' '.join(result.command)}: {detail}"
        ) from error
    if not isinstance(payload, dict):
        raise InstallError(f"command returned a non-object: {' '.join(result.command)}")
    return payload


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise InstallError(f"invalid JSON file: {path}: {error}") from error
    if not isinstance(payload, dict):
        raise InstallError(f"JSON root must be an object: {path}")
    return payload


def tree_digest(root: Path) -> str:
    """Hash every regular file and reject mutable/executable side channels."""
    if root.is_symlink() or not root.is_dir():
        raise InstallError(f"plugin tree is missing or linked: {root}")
    if any(path.name == ".git" for path in root.rglob(".git")):
        raise InstallError(f"plugin tree contains repository metadata: {root}")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        try:
            metadata = path.lstat()
        except OSError as error:
            raise InstallError(f"plugin tree entry is unreadable: {path}") from error
        if stat.S_ISLNK(metadata.st_mode):
            raise InstallError(f"plugin tree contains a symlink: {path}")
        relative_parts = path.relative_to(root).parts
        if "__pycache__" in relative_parts or path.suffix.casefold() == ".pyc":
            raise InstallError(f"plugin tree contains executable Python bytecode: {path}")
        if stat.S_ISDIR(metadata.st_mode):
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise InstallError(f"plugin tree contains a non-regular entry: {path}")
        if metadata.st_nlink != 1:
            raise InstallError(f"plugin tree contains an ambiguous hard link: {path}")
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _digest_tree_entries(
    entries: Sequence[tuple[str, str, int, bytes | None]],
) -> str:
    digest = hashlib.sha256()
    for relative, kind, mode, content in entries:
        encoded = relative.encode("utf-8", "strict")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        digest.update(kind.encode("ascii"))
        digest.update(mode.to_bytes(4, "big"))
        if content is not None:
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
    return digest.hexdigest()


def warm_tree_state(root: Path) -> WarmTreeState:
    """Validate a cache tree while admitting only Python-derived bytecode.

    Immutable release validation deliberately rejects bytecode.  A cache that
    has already executed is different: CPython may have added regular ``.pyc``
    files below ``__pycache__``.  Those bytes and their modes are part of the
    rollback prestate, but are excluded from the normalized pinned tree.
    """

    root = root.expanduser()
    if root.is_symlink() or not root.is_dir():
        raise InstallError(f"warm plugin tree is missing or linked: {root}")
    all_entries: list[tuple[str, str, int, bytes | None]] = []
    normalized: list[tuple[str, str, int, bytes | None]] = []
    bytecode: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        try:
            metadata = path.lstat()
        except OSError as error:
            raise InstallError(f"warm plugin tree entry is unreadable: {path}") from error
        if stat.S_ISLNK(metadata.st_mode):
            raise InstallError(f"warm plugin tree contains a symlink: {path}")
        relative_path = path.relative_to(root)
        relative = relative_path.as_posix()
        in_pycache = "__pycache__" in relative_path.parts
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISDIR(metadata.st_mode):
            entry = (relative, "directory", mode, None)
            all_entries.append(entry)
            if not in_pycache:
                normalized.append(entry)
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise InstallError(f"warm plugin tree contains a non-regular entry: {path}")
        if metadata.st_nlink != 1:
            raise InstallError(f"warm plugin tree contains an ambiguous hard link: {path}")
        if in_pycache and path.suffix.casefold() != ".pyc":
            raise InstallError(f"warm plugin tree contains an unknown derived item: {path}")
        if path.suffix.casefold() == ".pyc" and not in_pycache:
            raise InstallError(f"warm plugin tree contains unscoped Python bytecode: {path}")
        content = path.read_bytes()
        entry = (relative, "file", mode, content)
        all_entries.append(entry)
        if in_pycache:
            bytecode.append(
                {
                    "path": relative,
                    "mode": mode,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
        else:
            normalized.append(entry)
    return WarmTreeState(
        tree_sha256=_digest_tree_entries(all_entries),
        normalized_tree_sha256=_digest_tree_entries(normalized),
        bytecode_inventory=tuple(bytecode),
    )


def _remove_derived_bytecode(root: Path) -> tuple[str, ...]:
    """Normalize one copied warm tree without touching its static bytes."""

    before = warm_tree_state(root)
    removed = tuple(row["path"] for row in before.bytecode_inventory)
    for directory in sorted(
        (path for path in root.rglob("__pycache__") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        shutil.rmtree(directory)
    after = warm_tree_state(root)
    if after.bytecode_inventory or after.tree_sha256 != before.normalized_tree_sha256:
        raise InstallError(f"warm plugin tree normalization did not verify: {root}")
    return removed


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8", "strict")


def _permission_profile_spec() -> dict[str, Any]:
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


def _codex_help_contract() -> dict[str, Any]:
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


def _app_server_initialize_handshake(
    command: Sequence[str],
    *,
    environment: dict[str, str],
    timeout: float = 15,
) -> CommandResult:
    """Complete the JSONL initialize handshake before sending notifications.

    ``subprocess.run(input=...)`` closes stdin after a bulk write and can make a
    server exit zero without ever proving it consumed initialize.  Keep stdin
    open, flush exactly initialize first, and only publish ``initialized``
    after the matching successful response is observed.
    """

    rendered = tuple(str(value) for value in command)
    try:
        process = subprocess.Popen(
            list(rendered),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            bufsize=0,
        )
    except OSError as error:
        raise InstallError(
            f"command unavailable: {' '.join(rendered)}: {error}"
        ) from error
    initialize_id = 0
    request = (
        json.dumps(
            {
                "method": "initialize",
                "id": initialize_id,
                "params": {
                    "clientInfo": {
                        "name": "sulde_installer",
                        "title": "Sulde installed smoke",
                        "version": "1",
                    }
                },
            },
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8", "strict")
    observed_stdout = bytearray()
    observed_stderr = bytearray()
    pending_stdout = bytearray()
    deadline = time.monotonic() + timeout
    matched = False
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        process.stdin.write(request)
        process.stdin.flush()
        selector = pipe_read_selector()
        selector.register(process.stdout, selectors.EVENT_READ)
        assert process.stderr is not None
        selector.register(process.stderr, selectors.EVENT_READ)
        try:
            while time.monotonic() < deadline:
                remaining = max(0.0, deadline - time.monotonic())
                events = selector.select(min(remaining, 0.1))
                if not events:
                    if process.poll() is not None:
                        break
                    continue
                for key, _mask in events:
                    chunk = os.read(key.fd, 64 * 1024)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.fileobj is process.stderr:
                        observed_stderr.extend(chunk)
                        continue
                    observed_stdout.extend(chunk)
                    pending_stdout.extend(chunk)
                    while b"\n" in pending_stdout:
                        raw_line, _, remainder = pending_stdout.partition(b"\n")
                        pending_stdout[:] = remainder
                        try:
                            response = json.loads(raw_line.decode("utf-8", "strict"))
                        except (UnicodeError, json.JSONDecodeError):
                            continue
                        if (
                            not isinstance(response, dict)
                            or response.get("id") != initialize_id
                        ):
                            continue
                        if "error" in response or not isinstance(
                            response.get("result"), dict
                        ):
                            raise InstallError(
                                "installed Codex app-server initialize returned an error"
                            )
                        matched = True
                        break
                    if matched:
                        break
                if matched:
                    break
        finally:
            selector.close()
        if not matched:
            raise InstallError("installed Codex app-server initialize response timed out")
        notification = (
            json.dumps(
                {"method": "initialized", "params": {}},
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8", "strict")
        process.stdin.write(notification)
        process.stdin.flush()
        process.stdin.close()
        process.stdin = None
        remaining = max(0.1, deadline - time.monotonic())
        tail, stderr = process.communicate(timeout=remaining)
        observed_stdout.extend(tail)
        observed_stderr.extend(stderr)
        if process.returncode != 0:
            detail = observed_stderr.decode("utf-8", "replace").strip()[-1000:]
            raise InstallError(
                f"installed Codex app-server exited {process.returncode}: {detail}"
            )
        return CommandResult(
            rendered,
            process.returncode,
            observed_stdout.decode("utf-8", "replace"),
            observed_stderr.decode("utf-8", "replace"),
        )
    except subprocess.TimeoutExpired as error:
        raise InstallError("installed Codex app-server shutdown timed out") from error
    except OSError as error:
        raise InstallError("installed Codex app-server handshake failed") from error
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def _app_server_hooks_list(
    codex: Path,
    *,
    cwd: Path,
    timeout: float = 15,
) -> dict[str, Any]:
    """Read effective Hooks without changing trust.

    Codex app-server may maintain its own SQLite state while serving the
    request, so this is not described as a zero-write host process.  The
    bounded guarantee is that Sulde neither calls ``config/batchWrite`` nor
    supplies a trust bypass while observing the inventory.
    """

    rendered = (str(codex), "app-server", "--listen", "stdio://")
    try:
        process = subprocess.Popen(
            list(rendered),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=os.environ.copy(),
            bufsize=0,
        )
    except OSError as error:
        raise InstallError("Codex Hook inventory app-server could not start") from error

    observed_stderr = bytearray()
    pending_stdout = bytearray()
    deadline = time.monotonic() + timeout
    initialize_id = 0
    hooks_list_id = 1
    hooks_result: dict[str, Any] | None = None

    def send(payload: dict[str, Any]) -> None:
        assert process.stdin is not None
        process.stdin.write(
            (
                json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                + "\n"
            ).encode("utf-8", "strict")
        )
        process.stdin.flush()

    try:
        assert process.stdout is not None
        assert process.stderr is not None
        send(
            {
                "method": "initialize",
                "id": initialize_id,
                "params": {
                    "clientInfo": {
                        "name": "sulde_installer",
                        "title": "Sulde Hook trust inventory",
                        "version": "1",
                    }
                },
            }
        )
        selector = pipe_read_selector()
        selector.register(process.stdout, selectors.EVENT_READ)
        selector.register(process.stderr, selectors.EVENT_READ)
        initialized = False
        try:
            while time.monotonic() < deadline and hooks_result is None:
                remaining = max(0.0, deadline - time.monotonic())
                events = selector.select(min(remaining, 0.1))
                if not events:
                    if process.poll() is not None:
                        break
                    continue
                for key, _mask in events:
                    chunk = os.read(key.fd, 64 * 1024)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.fileobj is process.stderr:
                        observed_stderr.extend(chunk)
                        continue
                    pending_stdout.extend(chunk)
                    while b"\n" in pending_stdout:
                        raw_line, _, remainder = pending_stdout.partition(b"\n")
                        pending_stdout[:] = remainder
                        try:
                            response = json.loads(raw_line.decode("utf-8", "strict"))
                        except (UnicodeError, json.JSONDecodeError):
                            continue
                        if not isinstance(response, dict):
                            continue
                        if response.get("id") == initialize_id and not initialized:
                            if "error" in response or not isinstance(
                                response.get("result"), dict
                            ):
                                raise InstallError(
                                    "Codex Hook inventory initialize returned an error"
                                )
                            send({"method": "initialized", "params": {}})
                            send(
                                {
                                    "method": "hooks/list",
                                    "id": hooks_list_id,
                                    "params": {"cwds": [str(cwd.resolve())]},
                                }
                            )
                            initialized = True
                            continue
                        if response.get("id") == hooks_list_id:
                            if "error" in response or not isinstance(
                                response.get("result"), dict
                            ):
                                raise InstallError(
                                    "Codex Hook inventory request returned an error"
                                )
                            hooks_result = response["result"]
                            break
                    if hooks_result is not None:
                        break
        finally:
            selector.close()
        if hooks_result is None:
            detail = observed_stderr.decode("utf-8", "replace").strip()[-1000:]
            suffix = f": {detail}" if detail else ""
            raise InstallError(f"Codex Hook inventory timed out{suffix}")
        return hooks_result
    except OSError as error:
        raise InstallError("Codex Hook inventory protocol failed") from error
    finally:
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        for stream in (process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def _codex_hook_trust_projection(
    payload: dict[str, Any],
    *,
    cwd: Path,
    trusted_values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = payload.get("data")
    if not isinstance(data, list):
        raise InstallError("Codex Hook inventory response has no data list")
    expected_cwd = cwd.resolve()
    matches = [
        row
        for row in data
        if isinstance(row, dict)
        and isinstance(row.get("cwd"), str)
        and Path(row["cwd"]).resolve() == expected_cwd
    ]
    if len(matches) != 1:
        raise InstallError("Codex Hook inventory did not return exactly one requested cwd")
    inventory = matches[0]
    hooks = inventory.get("hooks")
    errors = inventory.get("errors")
    warnings = inventory.get("warnings")
    if not isinstance(hooks, list) or not isinstance(errors, list) or not isinstance(
        warnings, list
    ):
        raise InstallError("Codex Hook inventory response is malformed")

    plugin_hooks = [
        hook
        for hook in hooks
        if isinstance(hook, dict) and hook.get("pluginId") in {PLUGIN_SELECTOR, hook_package.SELECTOR}
    ]
    from codex_hook_trust import hash_comparison
    hook_owners = [
        {"plugin_id": str(hook.get("pluginId") or "workspace-or-user-hook"),
         "event_name": str(hook.get("eventName") or "unknown"),
         "key": str(hook.get("key") or ""), "enabled": hook.get("enabled") is True,
         "trust_status": str(hook.get("trustStatus") or "unknown"),
         "current_hash": str(hook.get("currentHash") or ""),
         "hash_comparison": hash_comparison(hook.get("currentHash"),
             (trusted_values or {}).get(hook.get("key")),
             observed=trusted_values is not None and hook.get("key") in trusted_values)}
        for hook in hooks if isinstance(hook, dict)
    ]
    post_tool_owners = [
        {
            "plugin_id": str(hook.get("pluginId") or "workspace-or-user-hook"),
            "key": str(hook.get("key") or ""),
            "enabled": hook.get("enabled") is True,
            "trust_status": str(hook.get("trustStatus") or "unknown"),
            "current_hash": str(hook.get("currentHash") or ""),
        }
        for hook in hooks
        if isinstance(hook, dict) and hook.get("eventName") == "postToolUse"
    ]
    observed: list[dict[str, Any]] = []
    missing_events: list[str] = []
    duplicate_events: list[str] = []
    unrunnable_events: list[str] = []
    for event_name in REQUIRED_CODEX_HOOK_EVENTS:
        event_hooks = [
            hook for hook in plugin_hooks if hook.get("eventName") == event_name
        ]
        if not event_hooks:
            missing_events.append(event_name)
            continue
        if len(event_hooks) != 1:
            duplicate_events.append(event_name)
        for hook in event_hooks:
            trust_status = hook.get("trustStatus")
            enabled = hook.get("enabled")
            handler_type = hook.get("handlerType")
            if (
                enabled is not True
                or trust_status not in {"trusted", "managed"}
                or handler_type != "command"
                or hook.get("source") != "plugin"
            ):
                unrunnable_events.append(event_name)
            observed.append(
                {
                    "event_name": event_name,
                    "key": hook.get("key"),
                    "enabled": enabled,
                    "handler_type": handler_type,
                    "source": hook.get("source"),
                    "trust_status": trust_status,
                    "current_hash": hook.get("currentHash"),
                }
            )

    discovery_errors = errors
    ready = not (
        missing_events
        or duplicate_events
        or unrunnable_events
        or discovery_errors
    )
    return {
        "schema": "sulde-codex-hook-trust-v1",
        "status": "ready" if ready else "review_required",
        "authority": "codex_hooks_list_no_trust_write",
        "status_scope": "required Sulde hooks in this native inventory",
        "historical_session_bound": False,
        "plugin_id": (hook_package.SELECTOR if any(h.get("pluginId") == hook_package.SELECTOR
                      for h in plugin_hooks) else PLUGIN_SELECTOR),
        "cwd": str(expected_cwd),
        "required_events": list(REQUIRED_CODEX_HOOK_EVENTS),
        "observed_hooks": observed,
        "missing_events": missing_events,
        "duplicate_events": sorted(set(duplicate_events)),
        "unrunnable_events": sorted(set(unrunnable_events)),
        "discovery_errors": discovery_errors,
        "warnings": warnings,
        "post_tool_hook_owners": post_tool_owners,
        "post_tool_hook_owner_count": len(post_tool_owners),
        "hook_owners": hook_owners,
        "other_unrunnable_hook_count": sum(1 for hook in hook_owners
            if hook["plugin_id"] not in {PLUGIN_SELECTOR, hook_package.SELECTOR}
            and hook["enabled"] and hook["trust_status"] not in {"trusted", "managed"}),
        "trust_write_performed": False,
        "host_state_runtime_may_write": True,
    }


def _codex_hook_trust_observation(codex: Path, *, cwd: Path) -> dict[str, Any]:
    try:
        from codex_hook_trust import HASH, NativeClient, TrustError, read_values
        identity = _codex_command_identity(str(codex))
        version = run_command([str(codex), "--version"], check=False, timeout=15)
        payload = _app_server_hooks_list(codex, cwd=cwd)
        projection = _codex_hook_trust_projection(payload, cwd=cwd)
        owners = projection["hook_owners"]
        keys = {hook["key"]: None for hook in owners if hook["key"]}
        values, approval = None, {"status": "unobserved"}
        if keys and all(HASH.fullmatch(hook["current_hash"]) for hook in owners):
            try:
                with NativeClient(codex) as client:
                    observed = read_values(client, {"config_file": str((default_codex_home() / "config.toml").resolve()),
                        "previous": keys}, cwd=cwd)
                values = observed["values"]
                approval = {"status": "observed", "source": "native user configuration layer",
                            "version": observed["version"]}
            except (TrustError, OSError):
                approval = {"status": "unavailable", "reason": "native_user_trust_layer_unavailable"}
        else:
            approval = {"status": "unobserved", "reason": "no_comparable_native_hashes"}
        projection = _codex_hook_trust_projection(payload, cwd=cwd, trusted_values=values)
        projection["native_query"] = {**identity,
            "version": successful_version_identity(version.returncode, version.stdout),
            "observed_at": datetime.now(timezone.utc).isoformat(), "method": "hooks/list",
            "created_business_thread": False, "approval": approval,
            "same_process_as_historical_session": False}
        if _codex_command_identity(str(codex)) != identity:
            raise InstallError("Codex executable changed during Hook inventory")
        return projection
    except InstallError as error:
        return {
            "schema": "sulde-codex-hook-trust-v1",
            "status": "unavailable",
            "authority": "codex_hooks_list_no_trust_write",
            "plugin_id": PLUGIN_SELECTOR,
            "cwd": str(cwd.resolve()),
            "required_events": list(REQUIRED_CODEX_HOOK_EVENTS),
            "reason": str(error),
            "post_tool_hook_owners": [],
            "post_tool_hook_owner_count": 0,
            "trust_write_performed": False,
            "host_state_runtime_may_write": True,
        }


def _codex_version_preflight(codex: Path, runner: Runner) -> str:
    """Reject an unaudited CLI before candidate staging or registry changes."""
    probe_spec = codex_probe_spec(os.environ)
    version = runner(
        [str(codex), "--version"],
        check=False,
        timeout=15,
        input_text=probe_spec.stdin,
        environment=probe_spec.environment,
    )
    version_identity = successful_version_identity(
        version.returncode, version.stdout
    )
    if version_identity != AUDITED_CODEX_VERSION:
        raise InstallError(
            f"installed Codex version is not exactly {AUDITED_CODEX_VERSION}"
        )
    return version_identity


def _codex_cli_installed_smoke(codex: Path, runner: Runner) -> dict[str, str]:
    _codex_version_preflight(codex, runner)
    probe_spec = codex_probe_spec(os.environ)
    helps = (
        runner(
            [str(codex), "--help"],
            check=False,
            timeout=15,
            input_text=probe_spec.stdin,
            environment=probe_spec.environment,
        ),
        runner(
            [str(codex), "exec", "--help"],
            check=False,
            timeout=15,
            input_text=probe_spec.stdin,
            environment=probe_spec.environment,
        ),
        runner(
            [str(codex), "app-server", "--help"],
            check=False,
            timeout=15,
            input_text=probe_spec.stdin,
            environment=probe_spec.environment,
        ),
    )
    try:
        canonical_surfaces, help_observation_sha256 = (
            canonical_codex_help_observation(
                tuple((row.returncode, row.stdout, row.stderr) for row in helps)
            )
        )
    except CodexCliContractError as error:
        raise InstallError(
            f"installed Codex help surface drifted from the {AUDITED_CODEX_VERSION} contract"
        ) from error
    surfaces = tuple(surface.decode("utf-8", "strict") for surface in canonical_surfaces)
    requirements = _codex_help_contract()
    required_sets = (
        requirements["global_required"],
        requirements["exec_required"],
        requirements["app_server_required"],
    )
    if any(
        any(token not in surface for token in required)
        for surface, required in zip(surfaces, required_sets)
    ):
        raise InstallError(
            f"installed Codex help surface drifted from the {AUDITED_CODEX_VERSION} contract"
        )
    profile = (
        '{filesystem={":minimal"="read",":tmpdir"="deny",'
        '":slash_tmp"="deny",":workspace_roots"={"."="read",'
        '"installed-smoke-owned"="write"}},network={enabled=false}}'
    )
    profile_arguments = [
        "-c",
        'default_permissions="sulde-owned-paths"',
        "-c",
        f"permissions.sulde-owned-paths={profile}",
    ]
    parsed = runner(
        [
            str(codex),
            "exec",
            "--ignore-user-config",
            "--strict-config",
            "--dangerously-bypass-hook-trust",
            *profile_arguments,
            "-c",
            (
                'hooks.PreToolUse=[{matcher=".*",hooks=['
                '{type="command",command="/usr/bin/true",timeout=1}]}]'
            ),
            "--help",
        ],
        check=False,
        timeout=15,
        input_text=probe_spec.stdin,
        environment=probe_spec.environment,
    )
    if parsed.returncode != 0:
        raise InstallError(
            "installed Codex rejected the exact strict profile and hook contract"
        )
    with tempfile.TemporaryDirectory(prefix="sulde-codex-smoke-") as codex_home:
        environment = os.environ.copy()
        environment["CODEX_HOME"] = codex_home
        initialized = _app_server_initialize_handshake(
            [
                str(codex),
                "app-server",
                "--strict-config",
                *profile_arguments,
                "--listen",
                "stdio://",
            ],
            environment=environment,
            timeout=15,
        )
    return {
        "version": AUDITED_CODEX_VERSION,
        "help_observation_sha256": help_observation_sha256,
    }


def _installed_native_runtime_authority(
    installed_plugin: Path,
    sealed_generation: dict[str, Any],
    *,
    registry_codex: str,
    runner: Runner,
) -> dict[str, Any]:
    test_mode = os.environ.get("SULDE_TEST_MODE") == "1"
    codex = Path(registry_codex).expanduser()
    if not codex.is_absolute():
        resolved_name = shutil.which(str(codex))
        if not resolved_name:
            raise InstallError("Codex executable cannot be resolved for native authority")
        codex = Path(resolved_name)
    try:
        resolved_codex = codex.resolve(strict=True)
    except OSError as error:
        raise InstallError(f"Codex executable cannot be sealed: {codex}") from error
    if not resolved_codex.is_file():
        raise InstallError(f"Codex executable target is not a regular file: {resolved_codex}")
    executable_sha256 = hashlib.sha256(resolved_codex.read_bytes()).hexdigest()
    if test_mode:
        stable_codex_executable = str(resolved_codex)
        cli_smoke = {
            "version": AUDITED_CODEX_VERSION,
            "help_observation_sha256": hashlib.sha256(
                b"synthetic-test-cli-help-observation"
            ).hexdigest(),
        }
    else:
        # The approved installation selects this target once. Production
        # execution and recovery bind its canonical path and exact bytes;
        # they must not select a new executable from ambient PATH later.
        stable_codex_executable = str(resolved_codex)
        cli_smoke = _codex_cli_installed_smoke(resolved_codex, runner)
        if (codex.resolve(strict=True) != resolved_codex
                or hashlib.sha256(resolved_codex.read_bytes()).hexdigest()
                != executable_sha256):
            raise InstallError("Codex executable changed during native identity probes")
    runtime_root = installed_plugin / "runtime"
    agent_runtime = runtime_root / "scripts" / "kb" / "agent-runtime.py"
    codex_cli_contract = runtime_root / "scripts" / "kb" / "codex_cli_contract.py"
    for label, path in (
        ("agent runtime", agent_runtime),
        ("Codex CLI contract", codex_cli_contract),
    ):
        if path.is_symlink() or not path.is_file():
            raise InstallError(f"installed {label} is not a regular file: {path}")
    if (codex.resolve(strict=True) != resolved_codex
            or hashlib.sha256(resolved_codex.read_bytes()).hexdigest()
            != executable_sha256):
        raise InstallError("Codex executable changed before native authority sealing")
    authority = {
        "schema": NATIVE_AUTHORITY_SCHEMA,
        "spec_version": NATIVE_AUTHORITY_SPEC_VERSION,
        "provider": "codex",
        "production_codex_executable": stable_codex_executable,
        "production_codex_resolved_executable": str(resolved_codex),
        "codex_version": cli_smoke["version"],
        "codex_executable_sha256": executable_sha256,
        "codex_help_contract_sha256": hashlib.sha256(
            _canonical_json_bytes(_codex_help_contract())
        ).hexdigest(),
        "codex_help_observation_sha256": cli_smoke["help_observation_sha256"],
        "permission_profile_spec_version": PERMISSION_PROFILE_SPEC_VERSION,
        "permission_profile_spec_sha256": hashlib.sha256(
            _canonical_json_bytes(_permission_profile_spec())
        ).hexdigest(),
        "agent_runtime_path": str(agent_runtime.resolve()),
        "agent_runtime_sha256": hashlib.sha256(agent_runtime.read_bytes()).hexdigest(),
        "codex_cli_contract_path": str(codex_cli_contract.resolve()),
        "codex_cli_contract_sha256": hashlib.sha256(
            codex_cli_contract.read_bytes()
        ).hexdigest(),
        "runtime_generation": sealed_generation["generation"],
        "runtime_tree_sha256": sealed_generation["runtime_tree_sha256"],
    }
    authority["authority_sha256"] = hashlib.sha256(
        _canonical_json_bytes(authority)
    ).hexdigest()
    return authority


def product_version(root: Path = ROOT) -> str:
    value = _read_json(root / ".claude-plugin" / "plugin.json").get("version")
    if not isinstance(value, str) or not value:
        raise InstallError("product version is missing")
    return value


def plugin_version(root: Path = ROOT) -> str:
    value = _read_json(
        root / "integrations" / "codex" / "plugins" / "sulde" / ".codex-plugin" / "plugin.json"
    ).get("version")
    if not isinstance(value, str) or not value:
        raise InstallError("Codex plugin version is missing")
    return value


def default_artifact_root(root: Path = ROOT) -> Path:
    product = re.sub(r"[^0-9A-Za-z._-]+", "-", product_version(root))
    plugin = re.sub(r"[^0-9A-Za-z._-]+", "-", plugin_version(root))
    return Path.home() / ".sulde" / "artifacts" / f"sulde-{product}-{plugin}" / "codex"


def default_kb_home() -> Path:
    configured = os.environ.get("SULDE_KB_HOME")
    if configured:
        return Path(configured).expanduser()
    return canonical_kb_home()


def launcher_home(kb_home: Path) -> Path:
    """Return the provider-neutral product root for public launchers.

    Explicit non-default KB homes retain the historic ``<kb>/bin`` layout so
    isolated tests and portable deployments remain self-contained.
    """
    return canonical_launcher_home(kb_home)


def deployment_lock_dir(kb_home: Path) -> Path:
    resolved = kb_home.expanduser().resolve(strict=False)
    neutral_root = Path(os.environ.get("SULDE_HOME") or Path.home() / ".sulde")
    neutral_kb = (neutral_root / "data" / "kb").expanduser().resolve(strict=False)
    if resolved == neutral_kb:
        return launcher_home(kb_home) / "control" / "deployment.lock"
    return resolved / DEPLOYMENT_LOCK_NAME


def default_codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".codex"


def _canonical_cache_root() -> Path:
    return (
        default_codex_home()
        / "plugins"
        / "cache"
        / MARKETPLACE_NAME
        / "sulde"
    )


def _canonical_cache_path(version: str) -> Path:
    if not version or Path(version).name != version or version in {".", ".."}:
        raise InstallError(f"unsafe installed plugin version: {version!r}")
    return _canonical_cache_root() / version


def _is_cache_enumeration_child(path: Path) -> bool:
    lexical = Path(os.path.abspath(str(path.expanduser())))
    root = Path(os.path.abspath(str(_canonical_cache_root())))
    return lexical.parent == root


def _stable_jsonl_snapshot(
    path: Path,
    *,
    attempts: int = 5,
    retry_delay: float = 0.02,
) -> dict[str, Any]:
    """Read append-only JSONL without treating a concurrent tail as corruption."""

    if attempts < 2:
        raise ValueError("stable JSONL reads require at least two attempts")
    prior_raw: bytes | None = None
    changed = False
    complete_records: list[dict[str, Any]] = []
    for index in range(attempts):
        try:
            before = path.lstat()
            if (
                stat.S_ISLNK(before.st_mode)
                or not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
            ):
                raise InstallError(f"session JSONL is not an unambiguous regular file: {path}")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            try:
                current = os.fstat(descriptor)
                if (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino):
                    changed = True
                    continue
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(descriptor, 1024 * 1024)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks)
            finally:
                os.close(descriptor)
            after = path.lstat()
        except OSError as error:
            raise InstallError(f"session JSONL cannot be read safely: {path}: {error}") from error
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        ):
            changed = True
            prior_raw = raw
            if index + 1 < attempts:
                time.sleep(retry_delay)
            continue
        lines = raw.splitlines(keepends=True)
        trailing_partial = bool(lines and not lines[-1].endswith(b"\n"))
        parsed: list[dict[str, Any]] = []
        complete = lines[:-1] if trailing_partial else lines
        for line_number, line in enumerate(complete, 1):
            if not line.strip():
                raise InstallError(
                    f"session JSONL contains an empty structural record: {path}:{line_number}"
                )
            try:
                record = json.loads(line.decode("utf-8", "strict"))
            except (UnicodeError, json.JSONDecodeError) as error:
                raise InstallError(
                    f"session JSONL is structurally damaged: {path}:{line_number}"
                ) from error
            if not isinstance(record, dict):
                raise InstallError(
                    f"session JSONL record is not an object: {path}:{line_number}"
                )
            parsed.append(record)
        complete_records = parsed
        if not trailing_partial:
            return {
                "records": parsed,
                "status": "stable",
                "attempts": index + 1,
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        if prior_raw is not None and raw != prior_raw:
            changed = True
        elif prior_raw == raw:
            raise InstallError(f"session JSONL has a stable damaged tail: {path}")
        prior_raw = raw
        if index + 1 < attempts:
            time.sleep(retry_delay)
    if changed:
        return {
            "records": complete_records,
            "status": "concurrent_tail_ignored",
            "attempts": attempts,
            "sha256": None,
        }
    raise InstallError(f"session JSONL has a stable damaged tail: {path}")


def _observe_peer_session_safety() -> dict[str, Any]:
    """Observe peer-session file identity without replaying historical logs.

    Session contents do not determine whether a plugin generation can be
    installed, and replaying every historical JSONL made unrelated history a
    serial success-path dependency.  Structural JSONL validation remains
    available through ``_stable_jsonl_snapshot`` for failure-triggered
    diagnostics; the install hot path needs only a bounded metadata inventory.
    """

    sessions_root = default_codex_home() / "sessions"
    if not sessions_root.is_dir():
        return {
            "status": "no_sessions",
            "files_observed": 0,
            "concurrent_tails": 0,
            "validation_scope": "metadata_only",
            "deep_audit": "failure_triggered",
            "termination_authority": False,
        }
    files = sorted(sessions_root.rglob("*.jsonl"))
    before: dict[Path, tuple[int, int, int, int]] = {}
    for path in files:
        try:
            metadata = path.lstat()
        except OSError as error:
            raise InstallError(
                f"session JSONL metadata cannot be observed safely: {path}: {error}"
            ) from error
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
        ):
            raise InstallError(
                f"session JSONL is not an unambiguous regular file: {path}"
            )
        before[path] = (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
        )
    concurrent = 0
    for path, identity in before.items():
        try:
            metadata = path.lstat()
        except OSError:
            concurrent += 1
            continue
        current = (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
        )
        if current != identity:
            concurrent += 1
    return {
        "status": "observed",
        "files_observed": len(files),
        "concurrent_tails": concurrent,
        "validation_scope": "metadata_only",
        "deep_audit": "failure_triggered",
        "termination_authority": False,
    }


def _lock_owner(lock_dir: Path) -> dict[str, Any] | None:
    marker = lock_dir / "owner.json"
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _process_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # Windows os.kill(pid, 0) is not a read-only POSIX signal probe.
        # Request only synchronization, never termination or mutation rights.
        import ctypes
        from ctypes import wintypes
        if pid > 0xFFFFFFFF:
            return True  # Not representable by DWORD: liveness is unknown.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        wait = kernel.WaitForSingleObject
        wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        wait.restype = wintypes.DWORD
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        handle = open_process(0x00100000, False, pid)  # SYNCHRONIZE only.
        if not handle:
            # Access denied and all other errors remain conservatively held.
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER.
        try:
            return wait(handle, 0) != 0  # Only WAIT_OBJECT_0 proves exit.
        finally:
            close(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _looks_like_codex_host(command: str, arguments: str) -> bool:
    """Recognize Codex host processes without treating arbitrary mentions as hosts."""
    try:
        argv = split_command_template(arguments, os_name="posix")
    except ValueError:
        argv = arguments.split()
    # ``comm`` identifies native Codex directly. For interpreter-hosted CLI
    # entrypoints, argv[0:2] covers ``node codex.js`` and ``python codex-cli``.
    # Later arguments are user payload and must never create a false host match.
    names = [Path(command).name.lower()]
    names.extend(Path(token).name.lower() for token in argv[:2])
    return any(
        name == "codex"
        or name == "codex.exe"
        or name.startswith("codex-")
        or name in {"codex.js", "codex-cli", "codex-cli.exe"}
        for name in names
    )


def _codex_host_preflight(runner: Runner) -> dict[str, Any]:
    """Fail before the install transaction if any POSIX Codex host is stopped."""
    if os.name == "nt":
        return {
            "status": "not_applicable",
            "reason": "POSIX stopped process state is unavailable on Windows",
            "stopped_hosts": [],
        }
    ps = os.environ.get("SULDE_PS", "ps")
    result = runner(
        [ps, "-axo", "pid=,stat=,comm=,args="],
        check=False,
        timeout=15,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-1000:]
        raise InstallError(
            "cannot inspect Codex host process states before installation"
            + (f": {detail}" if detail else "")
        )
    stopped: list[dict[str, Any]] = []
    for raw_line in result.stdout.splitlines():
        fields = raw_line.strip().split(None, 3)
        if len(fields) < 3:
            continue
        raw_pid, state, command = fields[:3]
        arguments = fields[3] if len(fields) == 4 else command
        if "T" not in state.upper() or not _looks_like_codex_host(command, arguments):
            continue
        try:
            pid = int(raw_pid)
        except ValueError:
            continue
        stopped.append({"pid": pid, "state": state, "command": command})
    if stopped:
        summary = ", ".join(
            f"pid={row['pid']} state={row['state']} command={row['command']}"
            for row in stopped
        )
        raise InstallError(
            "stopped Codex host preflight failed; resume or terminate the affected "
            f"host outside this installer before retrying: {summary}"
        )
    return {"status": "clear", "stopped_hosts": []}


def _reclaim_stale_deployment_lock(lock_dir: Path) -> bool:
    """Remove only a proven-dead lock left by a crashed local installer."""
    owner = _lock_owner(lock_dir)
    if owner is not None:
        pid = owner.get("pid")
        if isinstance(pid, int) and _process_is_alive(pid):
            return False
    else:
        try:
            if time.time() - lock_dir.stat().st_mtime < 300:
                return False
        except OSError:
            return False
    try:
        marker = lock_dir / "owner.json"
        if marker.exists() or marker.is_symlink():
            marker.unlink()
        lock_dir.rmdir()
    except OSError:
        return False
    return True


@contextmanager
def _deployment_lock(kb_home: Path):
    """Serialize plugin and scheduler generation changes on one host.

    A directory lock is shared with ``install-agents.sh``.  The owner marker
    makes crash recovery bounded without allowing one live process to steal
    another process' deployment lock.
    """
    lock_dir = deployment_lock_dir(kb_home)
    lock_dir.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    acquired = False
    for _attempt in range(2):
        try:
            lock_dir.mkdir(mode=0o700)
            acquired = True
            break
        except FileExistsError:
            if not _reclaim_stale_deployment_lock(lock_dir):
                break
    if not acquired:
        raise InstallError(
            f"another plugin or scheduler deployment owns {lock_dir}"
        )
    marker = lock_dir / "owner.json"
    try:
        _atomic_bytes(
            marker,
            (
                json.dumps(
                    {
                        "schema_version": 1,
                        "pid": os.getpid(),
                        "token": token,
                        "operation": "codex-plugin-install",
                    },
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8"),
            0o600,
        )
        # Cooperating Windows task runners hold a shared lease until their
        # children finish. Never switch immutable runtime/control state under
        # them. Legacy runners still require native Running/Queued preflight.
        if os.name == "nt":
            from windows_scheduler_admission import admission
            generation_lease = admission(kb_home.resolve(), deployment=True)
        else:
            generation_lease = nullcontext()
        with generation_lease:
            yield token
    finally:
        current = _lock_owner(lock_dir)
        if current is not None and current.get("token") == token:
            try:
                marker.unlink()
                lock_dir.rmdir()
            except OSError:
                pass


def _desired_scheduler_labels(runtime_root: Path) -> tuple[str, ...]:
    template_dir = runtime_root / "templates" / "launchagents"
    if not template_dir.is_dir():
        raise InstallError(f"LaunchAgent templates are missing: {template_dir}")
    labels: list[str] = []
    for path in sorted(template_dir.glob("*.plist")):
        try:
            with path.open("rb") as handle:
                payload = plistlib.load(handle)
        except (OSError, plistlib.InvalidFileException) as error:
            raise InstallError(f"invalid LaunchAgent template: {path}: {error}") from error
        label = payload.get("Label")
        if not isinstance(label, str) or not label.startswith("com.sulde."):
            raise InstallError(f"invalid Sulde LaunchAgent label: {path}")
        if path.name != f"{label}.plist":
            raise InstallError(f"LaunchAgent filename/label mismatch: {path}")
        labels.append(label)
    if not labels or len(labels) != len(set(labels)):
        raise InstallError("LaunchAgent desired labels are empty or duplicated")
    return tuple(labels)


def _launchctl_path() -> str | None:
    configured = os.environ.get("SULDE_LAUNCHCTL")
    if configured:
        return configured
    if sys.platform == "darwin":
        return "launchctl"
    return None


def _loaded_sulde_labels(runner: Runner) -> tuple[str, ...] | None:
    launchctl = _launchctl_path()
    if launchctl is None:
        return None
    result = runner([launchctl, "list"], check=False, timeout=15)
    if result.returncode != 0:
        raise InstallError(
            "cannot enumerate LaunchAgents before changing the plugin generation"
        )
    labels = {
        fields[-1]
        for line in result.stdout.splitlines()
        if (fields := line.split()) and fields[-1].startswith("com.sulde.")
    }
    return tuple(sorted(labels))


def _launchagents_dir() -> Path:
    configured = os.environ.get("SULDE_LAUNCHAGENTS_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home().expanduser().resolve() / "Library" / "LaunchAgents"


def _installed_sulde_labels() -> tuple[str, ...]:
    launchagents = _launchagents_dir()
    if not launchagents.is_dir():
        return ()
    labels: set[str] = set()
    for path in sorted(launchagents.glob("com.sulde.*.plist")):
        label: object = path.stem
        try:
            with path.open("rb") as handle:
                payload = plistlib.load(handle)
            label = payload.get("Label")
        except (OSError, plistlib.InvalidFileException):
            pass
        if not isinstance(label, str) or not label.startswith("com.sulde."):
            raise InstallError(f"cannot identify installed Sulde actor: {path}")
        if path.name != f"{label}.plist":
            raise InstallError(f"installed LaunchAgent filename/label mismatch: {path}")
        labels.add(label)
    return tuple(sorted(labels))


def _scheduler_actor_preflight(runtime_root: Path, runner: Runner, *, platform: str | None = None) -> dict[str, Any]:
    if platform == "windows":
        import windows_scheduler as scheduler
        from windows_scheduler_install import transport_for
        observed = scheduler.snapshot(transport_for(runner)("inventory"))
        plan = scheduler.reconciliation_plan(observed)
        return {"status": "observed_idle", "windows_snapshot": observed,
                "desired_labels": list(scheduler.DESIRED_LABELS),
                "loaded_labels_before": [], "loaded_labels": None,
                "retired_or_unknown_labels": plan["retire_labels"]}
    desired = set(_desired_scheduler_labels(runtime_root))
    loaded = _loaded_sulde_labels(runner)
    if loaded is None:
        return {
            "status": "unverified_platform",
            "loaded_labels": None,
            "retired_or_unknown_labels": [],
        }
    launchagents = _launchagents_dir()
    unrestorable = sorted(
        label
        for label in loaded
        if (
            (plist := launchagents / f"{label}.plist").is_symlink()
            or not plist.is_file()
        )
    )
    if unrestorable:
        raise InstallError(
            "loaded Sulde LaunchAgents have no rollback-safe plist: "
            + ", ".join(unrestorable)
        )
    installed = set(_installed_sulde_labels())
    observed = set(loaded) | installed
    outside_desired = observed - desired
    safely_retired = sorted(outside_desired & RETIRED_SCHEDULER_LABELS)
    unknown = sorted(outside_desired - RETIRED_SCHEDULER_LABELS)
    if unknown:
        raise InstallError(
            "unknown Sulde LaunchAgents block the generation switch: "
            + ", ".join(unknown)
        )
    evidence = {
        "status": "retirement_required" if safely_retired else "clear",
        "loaded_labels_before": list(loaded),
        "installed_labels_before": sorted(installed),
        "loaded_labels": list(loaded),
        "desired_labels": sorted(desired),
        "retired_or_unknown_labels": safely_retired,
        "unknown_labels": [],
        "retirement_labels": safely_retired,
    }
    return evidence


def _quiesce_loaded_scheduler_writers(
    actor_preflight: dict[str, Any], runner: Runner
) -> None:
    if "windows_snapshot" in actor_preflight:
        raise InstallError("Windows legacy data migration requires a separate durable scheduler transaction")
    labels = actor_preflight.get("loaded_labels_before") or []
    launchctl = _launchctl_path()
    if labels and launchctl is None:
        raise InstallError("cannot quiesce legacy scheduler writers on this platform")
    for label in labels:
        result = runner([str(launchctl), "remove", str(label)], check=False, timeout=15)
        if result.returncode != 0:
            raise InstallError(f"cannot quiesce legacy scheduler writer: {label}")
    loaded = _loaded_sulde_labels(runner)
    if loaded is not None and set(loaded) & set(labels):
        raise InstallError("legacy scheduler writers remained loaded after quiescence")


def _legacy_home_migration_source(kb_home: Path) -> Path | None:
    neutral_root = Path(os.environ.get("SULDE_HOME") or Path.home() / ".sulde")
    neutral_kb = (neutral_root / "data" / "kb").expanduser().resolve(strict=False)
    if kb_home.expanduser().resolve(strict=False) != neutral_kb or kb_home.exists():
        return None
    legacy = Path.home() / ".claude" / "plugins" / "data" / "sulde-cc" / "kb"
    if legacy.is_dir() and not legacy.is_symlink():
        return legacy.absolute()
    return None


def _legacy_memory_database(kb_home: Path) -> Path | None:
    neutral = kb_home.expanduser().resolve(strict=False) / "memory.db"
    legacy = (
        Path.home()
        / ".claude"
        / "plugins"
        / "data"
        / "sulde-cc"
        / "kb"
        / "memory.db"
    )
    if (
        neutral.is_file()
        and not neutral.is_symlink()
        and legacy.is_file()
        and not legacy.is_symlink()
        and neutral.resolve() != legacy.resolve()
    ):
        return legacy.absolute()
    return None


def _delivery_generation(plugin: Path, *, expected_version: str) -> dict[str, Any]:
    path = plugin / ".codex-plugin" / DELIVERY_GENERATION_NAME
    payload = _read_json(path)
    runtime = plugin / "runtime"
    actual_digest = tree_digest(runtime)
    expected = {
        "schema": DELIVERY_GENERATION_SCHEMA,
        "schema_version": 1,
        "provider": "codex",
        "plugin_version": expected_version,
        "runtime_tree_sha256": actual_digest,
        "generation": f"{expected_version}:{actual_digest}",
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise InstallError(
                f"delivery generation mismatch for {key}: {payload.get(key)!r} != {value!r}"
            )
    if payload.get("platform") not in {"posix", "windows"}:
        raise InstallError("delivery generation platform is invalid")
    return payload


def _plugin_mcp_stdio_route(plugin: Path, *, platform: str) -> dict[str, Any]:
    """Validate and resolve the exact stdio route Codex will spawn."""
    manifest = _read_json(plugin / ".mcp.json")
    servers = manifest.get("mcpServers")
    server = servers.get("sulde_kb") if isinstance(servers, dict) else None
    if not isinstance(server, dict):
        raise InstallError("staged plugin MCP manifest does not define sulde_kb")
    command = server.get("command")
    args = server.get("args", [])
    cwd = server.get("cwd")
    if not isinstance(command, str) or not command:
        raise InstallError("staged plugin MCP command is missing")
    if not isinstance(args, list) or any(not isinstance(value, str) for value in args):
        raise InstallError("staged plugin MCP args must be a string array")

    plugin_root = plugin.resolve()
    if platform == "posix":
        expected_command = "./scripts/run-mcp.sh"
        if command != expected_command or args or cwd != ".":
            raise InstallError(
                "POSIX plugin MCP route must use the contained ./scripts/run-mcp.sh "
                "command with plugin-relative '.' cwd"
            )
        target = plugin_root / "scripts" / "run-mcp.sh"
        try:
            metadata = target.lstat()
        except OSError as error:
            raise InstallError(f"plugin MCP command is unavailable: {target}") from error
        if (
            target.is_symlink()
            or not stat.S_ISREG(metadata.st_mode)
            or not os.access(target, os.X_OK)
        ):
            raise InstallError("plugin MCP command must be a contained executable regular file")
        spawn_cwd = plugin_root
    elif platform == "windows":
        expected_args = [
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            "./scripts/run-mcp.ps1",
        ]
        if command != "powershell.exe" or args != expected_args or cwd != ".":
            raise InstallError(
                "Windows plugin MCP route must use the contained PowerShell launcher"
            )
        target = plugin_root / "scripts" / "run-mcp.ps1"
        if target.is_symlink() or not target.is_file():
            raise InstallError("Windows plugin MCP launcher is unavailable or unsafe")
        spawn_cwd = plugin_root
    else:
        raise InstallError(f"unsupported plugin MCP platform: {platform}")

    return {
        "command": [command, *args],
        "cwd": str(spawn_cwd),
        "launcher": str(target),
    }


def validate_plugin_root(plugin: Path, *, expected_version: str) -> dict[str, Any]:
    descriptor_path = plugin / ".codex-plugin" / "plugin.json"
    descriptor = _read_json(descriptor_path)
    runtime = plugin / "runtime"
    required = (
        plugin / ".mcp.json",
        hook_package.hook_config(plugin),
        plugin / "scripts" / "session-start.py",
        plugin / "scripts" / "user-prompt-submit.py",
        plugin / "scripts" / "pre-tool-use.py",
        plugin / "scripts" / "_recovery_defer.py",
        plugin / "scripts" / "post-tool-use.py",
        plugin / "scripts" / "record-hook-failure.py",
        plugin / "scripts" / "_hook_observer.py",
        plugin / "scripts" / "stop.py",
        plugin / "skills" / "intent-guardian" / "SKILL.md",
        runtime / "scripts" / "kb" / "bootstrap.sh",
        runtime / "scripts" / "kb" / "configure-global.py",
        runtime / "scripts" / "kb" / "launcher_contract.py",
        runtime / "scripts" / "kb" / "model-dispatch.py",
        runtime / "scripts" / "kb" / "intent-guardian.py",
        runtime / "scripts" / "kb" / "provider_events.py",
        runtime / "scripts" / "kb" / "agent-runtime.py",
        runtime / "scripts" / "kb" / "host_capabilities.py",
        runtime / "scripts" / "kb" / "kb-mcp",
        runtime / "scripts" / "kb" / "sulde-hygiene",
        runtime / "templates" / "global" / "codex-agents-rules.md",
        runtime / "tools" / "kb-mcp" / "server.py",
        runtime / "knowledge" / "MANIFEST.json",
        runtime / "knowledge" / "HISTORY.json",
    )
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise InstallError("staged marketplace is incomplete: " + ", ".join(missing))
    active_dispatch = (plugin / "skills" / "dispatch-task" / "SKILL.md").is_file()
    parked_dispatch = (plugin / "disabled-skills" / "dispatch-task" / "SKILL.md.disabled").is_file()
    if active_dispatch == parked_dispatch:
        raise InstallError(
            "staged plugin must expose dispatch-task either active in skills/ or parked in disabled-skills/"
        )
    if descriptor.get("name") != "sulde":
        raise InstallError("staged plugin name is not sulde")
    if descriptor.get("version") != expected_version:
        raise InstallError(
            f"staged version mismatch: {descriptor.get('version')!r} != {expected_version!r}"
        )
    if descriptor.get("skills") != "./skills/":
        raise InstallError("staged plugin does not expose its skills directory")
    if descriptor.get("mcpServers") != "./.mcp.json":
        raise InstallError("staged plugin does not expose its MCP companion manifest")
    try:
        load_history(runtime)
    except HistoryError as error:
        raise InstallError(
            f"staged plugin knowledge history is invalid: {error}"
        ) from error
    descriptor["delivery_generation"] = _delivery_generation(
        plugin,
        expected_version=expected_version,
    )
    descriptor["mcp_stdio_route"] = _plugin_mcp_stdio_route(
        plugin,
        platform=descriptor["delivery_generation"]["platform"],
    )
    try:
        capability_evidence = validate_artifact(plugin, provider="codex")
    except HostCapabilityError as error:
        raise InstallError(f"staged plugin violates the host capability contract: {error}") from error
    descriptor["host_capability_contract"] = capability_evidence
    descriptor["task_dispatch_skills_enabled"] = active_dispatch
    return descriptor


def validate_staged_marketplace(marketplace: Path, *, expected_version: str) -> dict[str, Any]:
    marketplace_descriptor = marketplace / ".agents" / "plugins" / "marketplace.json"
    if not marketplace_descriptor.is_file():
        raise InstallError(f"staged marketplace descriptor is missing: {marketplace_descriptor}")
    descriptor = validate_plugin_root(
        marketplace / "plugins" / "sulde",
        expected_version=expected_version,
    )
    try:
        binding = hook_package.read_binding(marketplace / "plugins/sulde")
        if binding:
            hook_package.validate(marketplace / "plugins" / hook_package.NAME, binding)
            rows = _read_json(marketplace_descriptor).get("plugins", [])
            matching = [r for r in rows if r.get("name") == hook_package.NAME]
            if len(matching) != 1 or matching[0].get("source") != {
                    "source": "local", "path": "./plugins/" + hook_package.NAME}:
                raise ValueError("fixed Hook marketplace registration differs")
    except (ValueError, OSError) as error:
        raise InstallError(str(error)) from error
    return descriptor


def _marketplace_root(output: str) -> Path | None:
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("MARKETPLACE") or line.startswith("WARNING"):
            continue
        name, separator, root = line.partition(" ")
        if name == MARKETPLACE_NAME and separator and root.strip():
            return Path(root.strip()).expanduser()
    return None


def _installation_query(query: str, command: Sequence[str], runner: Runner) -> CommandResult:
    try:
        result = runner(command, check=False, timeout=30)
    except (InstallError, OSError, subprocess.TimeoutExpired) as error:
        raise InstallQueryError(query, "query_unavailable", error=error, command=command) from error
    if result.returncode != 0:
        raise InstallQueryError(query, "query_exit", result=result)
    return result


def current_marketplace_root(codex: str, runner: Runner) -> Path | None:
    result = _installation_query("marketplaces", [codex, "plugin", "marketplace", "list"], runner)
    return _marketplace_root(result.stdout)


def current_plugin_installation(codex: str, runner: Runner) -> tuple[str, Path] | None:
    row = _installed_plugin_registration(codex, runner)
    return (row["version"], Path(row["source"]["path"]).resolve()) if row else None


def _installed_plugin_registration(codex: str, runner: Runner) -> dict[str, Any] | None:
    """Read installed identities, not the available remote catalog.

    Do not filter by marketplace: that would hide ambiguous Sulde registrations.
    Each call reads fresh state so transaction/CAS boundaries retain their checks.
    """
    result = _installation_query("installed_inventory", [sys.executable, "-B",
        str(ROOT / "scripts/release/codex_installed_inventory.py"), codex], runner)
    try:
        document = json.loads(result.stdout)
    except (ValueError, TypeError) as error:
        raise InstallQueryError("installed_inventory", "inventory_json_invalid", result=result) from error
    if not isinstance(document, dict) or not isinstance(document.get("installed"), list):
        raise InstallQueryError("installed_inventory", "inventory_schema_invalid", result=result)
    rows = document["installed"]
    if any(not isinstance(row, dict) or not isinstance(row.get("name"), str)
           or not isinstance(row.get("pluginId"), str) or row.get("installed") is not True for row in rows):
        raise InstallQueryError("installed_inventory", "inventory_schema_invalid", result=result)
    matches = [row for row in rows if row["name"] == "sulde" or row["pluginId"].startswith("sulde@")]
    if not matches:
        return None
    if len(matches) != 1:
        raise InstallQueryError("installed_inventory", "inventory_ambiguous", result=result)
    row = matches[0]
    source = row.get("source")
    version = row.get("version")
    if (row["pluginId"] != "sulde@sulde-local" or row["name"] != "sulde"
            or row.get("marketplaceName") != MARKETPLACE_NAME
            or not isinstance(version, str) or not version.strip()
            or not isinstance(source, dict) or source.get("source") != "local"
            or not isinstance(source.get("path"), str) or not Path(source["path"]).is_absolute()):
        raise InstallQueryError("installed_inventory", "inventory_identity_incomplete", result=result)
    return row


def _stable_registry_installation(codex: str, runner: Runner) -> tuple[str, Path] | None:
    row = _installed_plugin_registration(codex, runner)
    return (row["version"], Path(row["source"]["path"])) if row else None


def _verify_enabled_plugin(codex: str, runner: Runner) -> None:
    row = _installed_plugin_registration(codex, runner)
    if row is None or row.get("enabled") is not True or row["version"] != plugin_version():
        raise InstallError("Codex plugin list does not prove the expected enabled version")


def _stable_entry_migration_gate(candidate: Path, kb_home: Path, codex: str, runner: Runner, *, platform: str) -> dict[str, Any]:
    """Prove cache paths safe to prune; verify fresh or committed migrated stable lineage."""
    from codex_hook_registration import is_stable_hook_document, validate_registration
    if platform != "posix":
        return {"status": "legacy_unverified", "coverage": "not_assessed"}
    manifest = hook_package.hook_config(candidate)
    split_candidate = hook_package.read_binding(candidate) is not None if candidate.is_dir() else platform == "posix"
    if manifest.is_file():
        protocol = validate_registration(candidate).get("protocol")
    else:
        document = _read_json(ROOT / "integrations/codex/plugins/sulde/hooks.posix.json")
        protocol = "stable-v1" if is_stable_hook_document(document) else ("legacy" if "PLUGIN_ROOT" in json.dumps(document) else "unknown")
    if protocol == "legacy":
        deployment_path = kb_home / DEPLOYMENT_GENERATION_NAME
        if deployment_path.exists() and _read_json(deployment_path).get("stable_hook_entry") is not None:
            raise InstallError("migration_required: stable Hook transport cannot downgrade to a legacy command")
        return {"status": "legacy_unverified", "coverage": "not_assessed"}
    if protocol != "stable-v1":
        raise InstallError("migration_required: candidate Hook registration is unknown")
    installation = _stable_registry_installation(codex, runner)
    if split_candidate and installation is not None and hook_package.read_binding(_canonical_cache_path(installation[0])) is None:
        raise InstallError("migration_required: bundled Hooks require a clean reinstall into the fixed package")
    cache_root = _canonical_cache_root()
    try:
        if cache_root.is_symlink() or (cache_root.exists() and not cache_root.is_dir()):
            raise InstallError("migration_required: cache inventory identity is unknown")
        paths = sorted(cache_root.iterdir()) if cache_root.exists() else []
    except OSError as error:
        raise InstallError("migration_required: cache inventory cannot be read") from error
    if installation is None and not paths:
        public_home = launcher_home(kb_home)
        retirement_root = default_codex_home() / "plugins/retired" / MARKETPLACE_NAME / "sulde"
        residues = (kb_home / DEPLOYMENT_GENERATION_NAME, public_home / "bin/sulde-codex-hook")
        try:
            if (any(path.exists() or path.is_symlink() for path in residues) or retirement_root.is_symlink()
                    or (retirement_root.exists() and (not retirement_root.is_dir() or any(retirement_root.iterdir())))
                    or current_marketplace_root(codex, runner) is not None):
                raise InstallError("migration_required: empty registry cannot erase prior deployment provenance")
            launcher_manifest = public_home / "bin/.sulde-launchers.json"
            if launcher_manifest.exists() or launcher_manifest.is_symlink():
                launcher = _read_json(launcher_manifest)
                source = Path(str(launcher.get("source_root") or ""))
                claude_source = (source / ".claude-plugin/plugin.json").is_file()
                if launcher.get("provider") == "codex" or not (launcher.get("provider") == "claude" or (launcher.get("provider") is None and source.is_absolute() and claude_source)):
                    raise InstallError("migration_required: prior launcher Codex provenance is unknown")
        except InstallQueryError:
            raise
        except (OSError, InstallError) as error:
            raise InstallError("migration_required: prior deployment provenance cannot be read") from error
        return {"status": "fresh_install", "lineage_origin": "fresh-cache-root", "coverage": "cache-paths-only",
                "cache_paths": [], "cache_bindings": [], "registry_installation": None}

    observed_trees: dict[Path, WarmTreeState] = {}

    def read_tree(path: Path) -> WarmTreeState:
        if path not in observed_trees:
            observed_trees[path] = warm_tree_state(path)
        return observed_trees[path]

    try:
        from codex_hook_entry import MIGRATED_LINEAGE_ORIGINS, STABLE_LINEAGE_ORIGINS, verify, verify_migrated_origin
        deployment = _read_json(kb_home / DEPLOYMENT_GENERATION_NAME)
        entry, retired_legacy = deployment.get("stable_hook_entry"), set()
        if isinstance(entry, dict) and entry.get("lineage_origin") in MIGRATED_LINEAGE_ORIGINS:
            origin_desc = verify_migrated_origin(kb_home, entry, deployment.get("maintenance_origin_transaction"))
            re_rows = origin_desc["expected_postconditions"].get("retirements", [])
            _verify_retirement_descriptors(re_rows, read_tree=read_tree, allow_absent_aliases=True)
            retired_legacy = {row["alias"] for row in re_rows}
        sources = {str(row.target.absolute()): row for row in _legacy_install_sources((), read_tree=read_tree)}
        for path in paths:
            source = sources.get(str(path.absolute()))
            if source is None or source.mode not in {"existing_cache", "controlled_retired_alias"}:
                raise InstallError("migration_required: cached Hook provenance is unknown")
            if validate_registration(source.source, allow_previous=True).get("protocol") != "stable-v1":
                if source.mode != "controlled_retired_alias" or str(path) not in retired_legacy:
                    raise InstallError("migration_required: a legacy cached Hook command remains")
        if installation is None:
            raise InstallError("migration_required: stable registry lineage is missing")
        installed = _canonical_cache_path(installation[0])
        if validate_registration(installed, allow_previous=True).get("protocol") != "stable-v1":
            raise InstallError("migration_required: active registry is still legacy")
        if (not isinstance(entry, dict) or entry.get("lineage_origin") not in STABLE_LINEAGE_ORIGINS
                or not isinstance(entry.get("descriptor"), dict) or deployment.get("plugin_tree_sha256") != tree_digest(installed)
                or deployment.get("installed_plugin") not in {str(installed), str(installed.resolve())}):
            raise InstallError("migration_required: no verified fresh-origin stable lineage")
        if verify(launcher_home(kb_home), expected=entry["descriptor"]).get("healthy") is not True:
            raise InstallError("migration_required: stable bootstrap identity is unverified")
        if entry["lineage_origin"] == "atomic-cache-handoff":
            if installation[0] == plugin_version():
                raise InstallError("migration_required: live update requires a distinct candidate version")
            from atomic_cache_handoff import probe
            probe(default_codex_home().resolve() / "plugins")
    except InstallError as error:
        if str(error).startswith("migration_required:"):
            raise
        raise InstallError(f"migration_required: cached Hook provenance cannot be verified: {error}") from error
    except (OSError, ValueError, RuntimeError) as error:
        raise InstallError("migration_required: stable route coverage is unknown") from error
    extra = ({"maintenance_origin": entry["maintenance_origin"], "maintenance_origin_transaction": deployment["maintenance_origin_transaction"]}
             if entry["lineage_origin"] in MIGRATED_LINEAGE_ORIGINS else {})
    return {"status": "stable_update", "lineage_origin": entry["lineage_origin"], "coverage": "cache-paths-only",
            "cache_paths": [str(path) for path in paths], "cache_bindings": _stable_cache_bindings(paths, read_tree=read_tree),
            "registry_installation": [installation[0], str(installation[1])], **extra}


def _stable_cache_bindings(
    paths: Sequence[Path], *, read_tree: Callable[[Path], WarmTreeState] | None = None,
) -> list[dict[str, str]]:
    read_tree = read_tree or warm_tree_state
    return [{"path": str(path), "target": str(path.resolve()),
             "sha256": read_tree(path.resolve()).normalized_tree_sha256}
            for path in paths]


def _recheck_stable_entry_before_prune(
    projection: dict[str, Any], codex: str, runner: Runner,
) -> None:
    if projection.get("lineage_origin") not in {"fresh-cache-root", "maintenance-window", "atomic-cache-handoff"}:
        return
    root = _canonical_cache_root()
    try:
        paths = sorted(root.iterdir()) if root.exists() else []
        installation = _stable_registry_installation(codex, runner)
        observed = [installation[0], str(installation[1])] if installation else None
        if (root.is_symlink() or _stable_cache_bindings(paths) != projection["cache_bindings"]
                or observed != projection["registry_installation"]):
            raise InstallError("migration_required: cached Hook routes changed before prune")
    except (OSError, ValueError) as error:
        raise InstallError("migration_required: cache coverage unavailable before prune") from error


def deployment_cas_snapshot(
    kb_home: Path,
    codex: str,
    runner: Runner = run_command,
) -> dict[str, Any]:
    """Return stable live identities that must not drift before promotion.

    Candidate verification can take minutes. It must never reserve or mutate the
    live generation during that time, so promotion compares this projection again
    inside the deployment lock before any registry, launcher, scheduler, home, or
    ledger write. Mutable logs and scheduler counters are intentionally excluded.
    """

    try:
        marketplace = current_marketplace_root(codex, runner)
        installation = current_plugin_installation(codex, runner)
    except InstallQueryError as error:
        install_issue.observe(error, kb_home=kb_home)
        raise
    installed_version: str | None = None
    installed_path: Path | None = None
    installed_tree_sha256: str | None = None
    if installation is not None:
        installed_version, installed_path = installation
        if not installed_path.is_dir() or installed_path.is_symlink():
            raise InstallError(
                f"current Codex plugin path is unavailable for promotion CAS: {installed_path}"
            )
        installed_tree_sha256 = warm_tree_state(
            installed_path
        ).normalized_tree_sha256

    deployment_path = kb_home / DEPLOYMENT_GENERATION_NAME
    launcher_path = launcher_home(kb_home) / "bin" / ".sulde-launchers.json"
    owner_path = kb_home / RUNTIME_OWNER_NAME

    def stable_descriptor(path: Path) -> dict[str, Any] | None:
        digest = _file_sha256(path)
        if digest is None:
            return None
        payload = _read_json(path)
        return {
            "sha256": digest,
            "generation": payload.get("generation"),
            "runtime_tree_sha256": payload.get("runtime_tree_sha256"),
        }

    return {
        "schema": "sulde-codex-promotion-prestate-v1",
        "configuration": {
            "codex_home": str(default_codex_home().resolve()),
            "config_file": str((default_codex_home() / "config.toml").resolve()),
            "sha256": _file_sha256((default_codex_home() / "config.toml").resolve()),
        },
        "marketplace": str(marketplace.resolve()) if marketplace is not None else None,
        "plugin": {
            "version": installed_version,
            "path": str(installed_path.resolve()) if installed_path is not None else None,
            "normalized_tree_sha256": installed_tree_sha256,
        },
        "deployment": stable_descriptor(deployment_path),
        "launcher": stable_descriptor(launcher_path),
        "scheduler_owner": stable_descriptor(owner_path),
    }


def _assert_deployment_cas(
    expected: dict[str, Any],
    *,
    kb_home: Path,
    codex: str,
    runner: Runner,
) -> None:
    actual = deployment_cas_snapshot(kb_home, codex, runner)
    if _canonical_json_bytes(actual) != _canonical_json_bytes(expected):
        raise InstallError(
            "candidate promotion prestate drifted; prepare and verify a new candidate"
        )


def _previous_install_paths(
    installation: tuple[str, Path] | None,
) -> tuple[Path, ...]:
    if installation is None:
        return ()
    version, registered_path = installation
    canonical = _canonical_cache_path(version)
    candidates = (canonical,)
    if _is_cache_enumeration_child(registered_path):
        candidates = (registered_path, canonical)
    existing: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate.is_symlink() or not candidate.is_dir():
            continue
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        existing.append(candidate)
    return tuple(existing)


def _legacy_install_paths(excluded: tuple[Path, ...]) -> tuple[Path, ...]:
    """Find older Codex cache paths that a resumed thread may still execute."""
    cache_root = _canonical_cache_root()
    excluded_resolved = {
        path.expanduser().resolve()
        for path in excluded
        if path.exists()
    }
    if not cache_root.is_dir():
        return ()
    paths: list[Path] = []
    for candidate in sorted(cache_root.iterdir()):
        if not candidate.is_dir() or candidate.is_symlink():
            continue
        resolved = candidate.resolve()
        if resolved in excluded_resolved:
            continue
        descriptor = candidate / ".codex-plugin" / "plugin.json"
        if not descriptor.is_file():
            continue
        try:
            payload = _read_json(descriptor)
        except InstallError:
            continue
        if (
            payload.get("name") != "sulde"
            or payload.get("version") != candidate.name
        ):
            continue
        if not any((candidate / relative).is_file() for relative in LIVE_SESSION_BRIDGE_FILES):
            continue
        paths.append(candidate)
    return tuple(paths)


def _legacy_artifact_plugin_root(
    version: str,
    *,
    artifacts_root: Path | None = None,
) -> Path | None:
    """Resolve a complete persistent artifact for one damaged cache version."""
    safe_product = re.sub(r"[^0-9A-Za-z._-]+", "-", product_version())
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+-]*", version):
        return None
    safe_version = re.sub(r"[^0-9A-Za-z._-]+", "-", version)
    if not safe_version:
        return None
    root = artifacts_root or (Path.home() / ".sulde" / "artifacts")
    plugin = (
        root
        / f"sulde-{safe_product}-{safe_version}"
        / "codex"
        / "plugins"
        / "sulde"
    )
    if not plugin.is_dir() or plugin.is_symlink():
        return None
    required = (
        plugin / ".codex-plugin" / "plugin.json",
        plugin / "scripts" / "user-prompt-submit.py",
        plugin / "runtime" / "scripts" / "kb" / "intent-guardian.py",
        plugin / "skills" / "intent-guardian" / "SKILL.md",
        *(plugin / relative for relative in LIVE_SESSION_BRIDGE_FILES),
    )
    if any(not path.is_file() or path.is_symlink() for path in required):
        return None
    if any(path.is_symlink() for path in plugin.rglob("*")):
        return None
    try:
        descriptor = _read_json(required[0])
    except InstallError:
        return None
    if descriptor.get("name") != "sulde" or descriptor.get("version") != version:
        return None
    return plugin


def _legacy_install_sources(
    excluded: tuple[Path, ...],
    *,
    artifacts_root: Path | None = None,
    read_tree: Callable[[Path], WarmTreeState] | None = None,
) -> tuple[LegacyPluginSource, ...]:
    """Discover complete caches plus narrowly recoverable partial caches.

    A previous installer may have been interrupted after Codex pruned an old
    cache but before rollback restored the whole tree. Such a directory is
    recoverable only when it still contains a known Hook bridge and an exact,
    complete, version-matched persistent artifact exists.
    """
    read_tree = read_tree or warm_tree_state
    complete = _legacy_install_paths(excluded)
    sources = [
        LegacyPluginSource(path, path, "existing_cache") for path in complete
    ]
    known = {path.expanduser().resolve() for path in (*excluded, *complete)}
    known_lexical = {
        Path(os.path.abspath(str(path.expanduser()))) for path in (*excluded, *complete)
    }
    cache_root = _canonical_cache_root()
    if not cache_root.is_dir():
        return tuple(sources)
    for candidate in sorted(cache_root.iterdir()):
        if Path(os.path.abspath(str(candidate))) in known_lexical:
            continue
        if candidate.is_symlink():
            target = candidate.resolve()
            record_path = target.with_name(f"{target.name}.retirement.json")
            try:
                record = _read_json(record_path)
                state = read_tree(target)
                descriptor = _read_json(target / ".codex-plugin" / "plugin.json")
            except InstallError:
                record = {}
                state = None
                descriptor = {}
            if (
                _path_outside_cache_enumeration_root(target)
                and record.get("schema") == "sulde-retired-codex-cache-v1"
                and record.get("alias") == str(candidate)
                and record.get("target") in {str(target), str(target.resolve())}
                and state is not None
                and not state.bytecode_inventory
                and record.get("tree_sha256") == state.tree_sha256
                and descriptor.get("name") == "sulde"
                and descriptor.get("version") == candidate.name
            ):
                sources.append(
                    LegacyPluginSource(candidate, target, "controlled_retired_alias")
                )
                continue
            artifact_plugin = _legacy_artifact_plugin_root(
                candidate.name,
                artifacts_root=artifacts_root,
            )
            if artifact_plugin is not None:
                sources.append(
                    LegacyPluginSource(
                        candidate,
                        artifact_plugin,
                        "retired_whole_tree_symlink_recovery",
                    )
                )
                continue
            raise InstallError(
                "retired whole-tree cache symlink has no same-version immutable "
                f"artifact: {candidate}"
            )
        if not candidate.is_dir():
            continue
        if candidate.resolve() in known:
            continue
        descriptor = candidate / ".codex-plugin" / "plugin.json"
        if descriptor.exists():
            # A malformed or foreign descriptor is not an interrupted tree we
            # can safely reconstruct by inference.
            continue
        if not any(
            (candidate / relative).is_file()
            for relative in LIVE_SESSION_BRIDGE_FILES
        ):
            continue
        artifact_plugin = _legacy_artifact_plugin_root(
            candidate.name,
            artifacts_root=artifacts_root,
        )
        if artifact_plugin is None:
            continue
        sources.append(
            LegacyPluginSource(
                candidate,
                artifact_plugin,
                "persistent_artifact_recovery",
            )
        )
        known.add(candidate.resolve())
        known_lexical.add(Path(os.path.abspath(str(candidate))))
    return tuple(sources)


def _preserve_previous_install_path(
    previous: Path | None,
    snapshot: Path,
    *,
    current_install: Path | None = None,
) -> dict[str, Any] | None:
    """Keep one live-session path pinned to its pre-switch runtime bytes."""
    if previous is None:
        return None
    previous = previous.expanduser()
    snapshot = snapshot.expanduser().resolve()
    installed = current_install.expanduser().resolve() if current_install else None
    if installed is not None and previous.resolve() == installed:
        return {"path": str(previous), "mode": "current_install"}
    snapshot_hook = snapshot / "scripts" / "user-prompt-submit.py"
    if not snapshot.is_dir() or not snapshot_hook.is_file():
        raise InstallError(f"previous Codex plugin snapshot is incomplete: {snapshot}")
    expected_digest = warm_tree_state(snapshot).tree_sha256
    required_hook = previous / "scripts" / "user-prompt-submit.py"
    if previous.is_dir() and not previous.is_symlink():
        if required_hook.is_file() and warm_tree_state(previous).tree_sha256 == expected_digest:
            return {
                "path": str(previous),
                "mode": "existing_pinned_copy",
                "plugin_tree_sha256": expected_digest,
            }
        raise InstallError(
            f"previous Codex plugin path was reused with different bytes: {previous}"
        )
    if previous.is_symlink():
        previous.unlink()
    elif previous.exists() and not previous.is_dir():
        raise InstallError(f"previous Codex plugin path is not a directory: {previous}")
    previous.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(snapshot, previous, symlinks=False)
    if not required_hook.is_file() or warm_tree_state(previous).tree_sha256 != expected_digest:
        raise InstallError(f"previous Codex plugin path could not be preserved: {previous}")
    return {
        "path": str(previous),
        "mode": "pinned_copy",
        "plugin_tree_sha256": expected_digest,
    }


def _snapshot_previous_install_paths(
    paths: tuple[Path, ...],
    snapshot_root: Path,
) -> list[tuple[Path, Path]]:
    """Copy runtimes before Codex removes their versioned cache paths."""
    snapshot_root.mkdir(parents=True, exist_ok=True)
    snapshots: list[tuple[Path, Path]] = []
    for index, previous in enumerate(paths):
        source = previous.expanduser().resolve()
        required_hook = source / "scripts" / "user-prompt-submit.py"
        if not source.is_dir() or not required_hook.is_file():
            raise InstallError(f"current Codex plugin path is incomplete: {previous}")
        snapshot = snapshot_root / f"{index}-{previous.name}"
        shutil.copytree(source, snapshot, symlinks=False)
        if warm_tree_state(snapshot) != warm_tree_state(source):
            raise InstallError(f"cannot snapshot current Codex plugin path: {previous}")
        snapshots.append((previous, snapshot))
    return snapshots


def _snapshot_launchers(kb_home: Path) -> dict[str, tuple[bytes, int] | None]:
    snapshot: dict[str, tuple[bytes, int] | None] = {}
    for name in LAUNCHER_NAMES:
        path = launcher_home(kb_home) / "bin" / name
        try:
            snapshot[name] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
        except OSError:
            snapshot[name] = None
    return snapshot


def _atomic_bytes(path: Path, content: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            temporary.chmod(mode)
        os.replace(temporary, path)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _deployment_generation(
    installed_plugin: Path,
    artifact: Path,
    *,
    plugin_tree_sha256: str,
    codex: str,
    runner: Runner,
) -> dict[str, Any]:
    runtime_root = (installed_plugin / "runtime").resolve()
    sealed = _delivery_generation(
        installed_plugin,
        expected_version=plugin_version(),
    )
    native_authority = _installed_native_runtime_authority(
        installed_plugin,
        sealed,
        registry_codex=codex,
        runner=runner,
    )
    if sealed["platform"] == "windows":
        from windows_scheduler import DESIRED_LABELS
        scheduler_labels = list(DESIRED_LABELS)
    else:
        scheduler_labels = list(_desired_scheduler_labels(runtime_root))
    return {
        "schema_version": 1,
        "schema": "sulde-installed-deployment-generation-v1",
        "status": "installed_degraded",
        "operational_ready": False,
        "provider": "codex",
        "platform": sealed["platform"],
        "plugin_version": plugin_version(),
        "plugin_tree_sha256": plugin_tree_sha256,
        "runtime_tree_sha256": sealed["runtime_tree_sha256"],
        "generation": sealed["generation"],
        "artifact_platform": sealed["platform"],
        "artifact": str(artifact.resolve()),
        "installed_plugin": str(installed_plugin.resolve()),
        "runtime_root": str(runtime_root),
        "managed_labels": scheduler_labels,
        "native_runtime_authority": native_authority,
        "native_runtime_authority_sha256": native_authority["authority_sha256"],
    }


def _write_deployment_generation(kb_home: Path, payload: dict[str, Any]) -> Path:
    target = kb_home / DEPLOYMENT_GENERATION_NAME
    _atomic_bytes(
        target,
        (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        ),
        0o600,
    )
    if _read_json(target) != payload:
        raise InstallError(f"deployment generation did not verify: {target}")
    return target


def _verify_recomputed_native_runtime_authority(
    deployment: dict[str, Any],
    recomputed: dict[str, Any],
) -> None:
    """Require exact recomputation, including a fresh canonical authority hash."""

    unsigned = dict(recomputed)
    supplied_digest = unsigned.pop("authority_sha256", None)
    recomputed_digest = hashlib.sha256(_canonical_json_bytes(unsigned)).hexdigest()
    if (
        supplied_digest != recomputed_digest
        or deployment.get("native_runtime_authority") != recomputed
        or deployment.get("native_runtime_authority_sha256") != recomputed_digest
    ):
        raise InstallError("recovery postcondition native runtime authority differs")


def _installed_native_authority_load_smoke(
    installed_plugin: Path,
    kb_home: Path,
    sealed_generation: dict[str, Any],
    authority: dict[str, Any],
    *,
    runner: Runner,
) -> dict[str, Any]:
    """Load the sealed authority in a fresh interpreter without bytecode env help."""

    agent_runtime = (
        installed_plugin / "runtime" / "scripts" / "kb" / "agent-runtime.py"
    )
    if agent_runtime.is_symlink() or not agent_runtime.is_file():
        raise InstallError(
            f"installed agent runtime is not a regular file: {agent_runtime}"
        )
    probe_source = (
        "import json,runpy,sys;"
        "namespace=runpy.run_path(sys.argv[1]);"
        "payload={'module_loaded':True} if len(sys.argv)>2 "
        "else namespace['load_installed_native_authority']();"
        "print(json.dumps(payload,"
        "ensure_ascii=False,sort_keys=True,separators=(',',':')))"
    )
    test_mode = os.environ.get("SULDE_TEST_MODE") == "1"
    environment = os.environ.copy()
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    environment.pop("PYTHONPYCACHEPREFIX", None)
    environment["SULDE_KB_HOME"] = str(kb_home.expanduser().resolve())
    command = [sys.executable, "-I", "-c", probe_source, str(agent_runtime.resolve())]
    expected_payload = authority
    if test_mode:
        command.append("synthetic-import-only")
        expected_payload = {"module_loaded": True}
    loaded = runner(
        command,
        environment=environment,
        check=False,
        timeout=30,
    )
    try:
        payload = json.loads(loaded.stdout)
    except json.JSONDecodeError as error:
        raise InstallError(
            "installed native authority load smoke returned invalid JSON"
        ) from error
    if loaded.returncode != 0 or payload != expected_payload:
        detail = (loaded.stderr or loaded.stdout).strip()[-1000:]
        raise InstallError(
            "installed native authority could not be loaded independently"
            + (f": {detail}" if detail else "")
        )
    reloaded_generation = _delivery_generation(
        installed_plugin,
        expected_version=plugin_version(),
    )
    if reloaded_generation != sealed_generation:
        raise InstallError("native authority load smoke changed the sealed generation")
    return {
        "authority_load_verified": not test_mode,
        "module_load_verified": True,
        "authority_sha256": authority["authority_sha256"],
        "runtime_tree_sha256": sealed_generation["runtime_tree_sha256"],
        "bytecode_free": True,
    }


def _scheduler_generation_projection(
    kb_home: Path,
    deployment: dict[str, Any],
    runner: Runner,
) -> dict[str, Any]:
    if deployment.get("platform") == "windows":
        return _windows_scheduler_projection(kb_home, deployment, runner)
    desired = set(deployment.get("managed_labels", []))
    blockers: list[str] = []
    owner_path = kb_home / RUNTIME_OWNER_NAME
    try:
        owner = _read_json(owner_path)
    except InstallError:
        owner = None
        blockers.append("runtime_owner_missing_or_invalid")
    if owner is not None:
        expected = {
            "status": "active",
            "provider": "codex",
            "runtime_root": deployment["runtime_root"],
            "runtime_tree_sha256": deployment["runtime_tree_sha256"],
            "generation": deployment["generation"],
            "managed_labels": sorted(desired),
        }
        actual = {
            "status": owner.get("status"),
            "provider": owner.get("provider"),
            "runtime_root": owner.get("runtime_root"),
            "runtime_tree_sha256": owner.get("runtime_tree_sha256"),
            "generation": owner.get("generation"),
            "managed_labels": sorted(owner.get("managed_labels", []))
            if isinstance(owner.get("managed_labels"), list)
            else None,
        }
        for key, value in expected.items():
            if actual.get(key) != value:
                blockers.append(f"runtime_owner_{key}_mismatch")

    loaded = _loaded_sulde_labels(runner)
    retired_or_unknown: list[str] = []
    missing: list[str] = []
    if loaded is None:
        blockers.append("launchctl_unverified_platform")
    else:
        loaded_set = set(loaded)
        retired_or_unknown = sorted(loaded_set - desired)
        missing = sorted(desired - loaded_set)
        if retired_or_unknown:
            blockers.append("retired_or_unknown_actor_loaded")
        if missing:
            blockers.append("managed_actor_not_loaded")

    return {
        "status": "generation_verified" if not blockers else "degraded",
        "healthy": not blockers,
        "generation": deployment["generation"],
        "runtime_owner": str(owner_path),
        "owner": owner,
        "loaded_labels": list(loaded) if loaded is not None else None,
        "retired_or_unknown_labels": retired_or_unknown,
        "missing_labels": missing,
        "blockers": blockers,
    }


def _scheduler_snapshot_targets(
    kb_home: Path,
    desired_labels: Sequence[str],
) -> tuple[Path, ...]:
    if any(label.startswith("Sulde-") for label in desired_labels):
        return (kb_home / RUNTIME_OWNER_NAME, kb_home / "bin" / "sulde-windows-task.py")
    launchagents = _launchagents_dir()
    labels = set(desired_labels) | set(_installed_sulde_labels())
    return (
        kb_home / RUNTIME_OWNER_NAME,
        kb_home / "bin" / "sulde-scheduled-run",
        *(launchagents / f"{label}.plist" for label in sorted(labels)),
        launchagents / ".sulde-retired",
    )


def _prepare_windows_scheduler(descriptor, *, artifact_plugin, kb_home, codex, runner, actor_preflight):
    from launcher_contract import runtime_interpreter
    import windows_scheduler_install as windows
    before = actor_preflight.get("windows_snapshot")
    if before is None:
        raise InstallError("Windows scheduler inventory was not captured before the transaction")
    sealed = _delivery_generation(artifact_plugin, expected_version=plugin_version())
    authority = _installed_native_runtime_authority(artifact_plugin, sealed, registry_codex=codex, runner=runner)
    interpreter = runtime_interpreter(kb_home).resolve(strict=True)
    pythonw = interpreter.with_name("pythonw.exe")
    if pythonw.is_symlink() or not pythonw.is_file():
        raise InstallError("Windows scheduler requires a verified adjacent pythonw.exe")
    runner_source = artifact_plugin / "runtime/scripts/kb/windows-task.py"
    binding = {"kb_home": str(kb_home.resolve()),
               "runtime_root": str((_canonical_cache_path(plugin_version()) / "runtime").resolve()),
               "runner": str((kb_home / "bin/sulde-windows-task.py").resolve()),
               "runner_sha256": _file_sha256(runner_source), "pythonw": str(pythonw),
               "provider_executable": authority["production_codex_resolved_executable"],
               "generation": sealed["generation"]}
    descriptor["expected_postconditions"]["windows_scheduler_flow"] = windows.prepare(
        before, binding=binding, user_sid=windows.current_sid(),
        # The registered Windows service stores local whole seconds, unlike
        # detached definitions which echo UTC/fractional input unchanged.
        start_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).astimezone().isoformat(timespec="seconds"),
        transport=windows.transport_for(runner))
    descriptor["expected_postconditions"]["windows_scheduler_binding"] = binding
    descriptor["expected_postconditions"]["scheduler"]["runner"] = binding["runner"]


def _windows_scheduler_projection(kb_home, deployment, runner):
    import windows_scheduler as scheduler
    import windows_scheduler_native as native
    import windows_scheduler_install as windows
    owner = _read_json(kb_home / RUNTIME_OWNER_NAME)
    observed = scheduler.snapshot(windows.transport_for(runner)("inventory"))
    blockers = []
    for field, wanted in {"status": "active", "installation_status": "generation_verified",
                          "operational_ready": True, "provider": "codex", "scheduler": "windows-task-scheduler",
                          "runtime_root": deployment["runtime_root"], "generation": deployment["generation"],
                          "runtime_tree_sha256": deployment["runtime_tree_sha256"],
                          "scheduler_runner_sha256": deployment.get("scheduler_runner_sha256")}.items():
        if owner.get(field) != wanted:
            blockers.append("runtime_owner_" + field + "_mismatch")
    if (set(row["name"] for row in observed["tasks"]) != set(scheduler.DESIRED_LABELS)
            or sorted(owner.get("managed_labels", [])) != sorted(scheduler.DESIRED_LABELS)):
        blockers.append("task_inventory_mismatch")
    rows = {row["task_name"]: row for row in owner.get("task_readback", [])}
    for row in observed["tasks"]:
        identity = native.execution_identity(row["xml"], user_sid=windows.current_sid())
        expected = rows.get(row["name"], {})
        if (identity["Command"] != expected.get("action_execute")
                or identity["Arguments"] != expected.get("action_arguments")
                or identity["WorkingDirectory"] != str(kb_home.resolve())
                or row["enabled"] != expected.get("enabled")):
            blockers.append("task_action_or_enabled_mismatch:" + row["name"])
    return {"status": "generation_verified" if not blockers else "degraded", "healthy": not blockers,
            "generation": deployment["generation"], "runtime_owner": str(kb_home / RUNTIME_OWNER_NAME),
            "owner": owner, "loaded_labels": [row["name"] for row in observed["tasks"]],
            "retired_or_unknown_labels": [], "missing_labels": [], "blockers": blockers}


def _reconcile_windows_scheduler(transaction, *, installed_path, kb_home, runner):
    import windows_scheduler as scheduler
    import windows_scheduler_native as native
    import windows_scheduler_install as windows
    import windows_scheduler_transaction as participant
    from windows_scheduler_admission import require_deployment_admission
    require_deployment_admission(kb_home)
    participant._bind(transaction, "deployment_published", "reconcile")
    expected = transaction.descriptor["expected_postconditions"]
    binding = expected["windows_scheduler_binding"]
    deployment = _read_json(kb_home / DEPLOYMENT_GENERATION_NAME)
    source = installed_path / "runtime/scripts/kb/windows-task.py"
    runner_bytes = source.read_bytes()
    if (binding["runtime_root"] != str((installed_path / "runtime").resolve())
            or binding["kb_home"] != str(kb_home.resolve())
            or binding["runner"] != str((kb_home / "bin/sulde-windows-task.py").resolve())
            or binding["runner_sha256"] != hashlib.sha256(runner_bytes).hexdigest()
            or binding["generation"] != deployment["generation"]
            or binding["provider_executable"] != deployment["native_runtime_authority"]["production_codex_resolved_executable"]):
        raise InstallError("Windows scheduler installed binding differs from sealed plan")
    # The new runner denies all jobs while the parent journal/deployment lease
    # is active. Thus task preference restoration cannot launch a background job
    # before complete documents and independent validation below are committed.
    _atomic_bytes(Path(binding["runner"]), runner_bytes, 0o600)
    transport = windows.transport_for(runner)
    windows.advance(transaction, "reconcile", transport=transport, failpoint=_failure_boundary)
    windows.advance(transaction, "activate", transport=transport, failpoint=_failure_boundary)
    observed = windows.verify_final(transaction.descriptor, transport=transport)
    readback = []
    for row in observed["tasks"]:
        identity = native.execution_identity(row["xml"], user_sid=windows.current_sid())
        readback.append({"task_name": row["name"], "action_execute": identity["Command"],
                         "action_arguments": identity["Arguments"], "runtime_root": binding["runtime_root"],
                         "generation": binding["generation"], "runner_sha256": binding["runner_sha256"],
                         "enabled": row["enabled"], "LastTaskResult": None})
    owner = {"schema_version": 2, "status": "active", "installation_status": "installed_degraded",
             "operational_ready": False, "provider": "codex", "executable": binding["provider_executable"],
             "source_root": binding["runtime_root"], "runtime_root": binding["runtime_root"],
             "runtime_tree_sha256": deployment["runtime_tree_sha256"], "generation": binding["generation"],
             "scheduler_runner_sha256": binding["runner_sha256"], "managed_labels": list(scheduler.DESIRED_LABELS),
             "retired_labels": sorted(scheduler.RETIRED_LABELS),
             "disabled_labels": [row["name"] for row in observed["tasks"] if not row["enabled"]],
             "task_readback": readback, "scheduler": "windows-task-scheduler",
             "installed_at": datetime.now(timezone.utc).isoformat()}
    launcher_path = Path(expected["launcher"])
    launcher = _read_json(launcher_path)
    for document in (deployment, launcher):
        document.update(scheduler_runner=binding["runner"], scheduler_runner_sha256=binding["runner_sha256"])
    deployment.update(status="installed_degraded", operational_ready=False, managed_labels=list(scheduler.DESIRED_LABELS))
    _atomic_bytes(launcher_path, _canonical_json_bytes(launcher) + b"\n", 0o600)
    _write_deployment_generation(kb_home, deployment)
    _atomic_bytes(kb_home / RUNTIME_OWNER_NAME, _canonical_json_bytes(owner) + b"\n", 0o600)
    # This is a read-only runner entrypoint; it never starts harvest/embed/distill.
    runner([binding["pythonw"], "-B", binding["runner"], "--kb-home", binding["kb_home"],
            "--runtime-root", binding["runtime_root"], "--generation", binding["generation"],
            "--runner-sha256", binding["runner_sha256"], "verify-installed"], timeout=60)
    deployment.update(status="generation_verified", operational_ready=True)
    owner.update(installation_status="generation_verified", operational_ready=True)
    _write_deployment_generation(kb_home, deployment)
    _atomic_bytes(kb_home / RUNTIME_OWNER_NAME, _canonical_json_bytes(owner) + b"\n", 0o600)
    projection = _windows_scheduler_projection(kb_home, deployment, runner)
    if not projection["healthy"]:
        raise InstallError("Windows scheduler independent readback differs")
    return projection


def _scheduler_reconcile_installed_generation(
    *,
    installed_path: Path,
    kb_home: Path,
    codex: str,
    deployment_lock_token: str,
    runner: Runner,
    transaction: Transaction | None = None,
) -> dict[str, Any]:
    if _read_json(kb_home / DEPLOYMENT_GENERATION_NAME).get("platform") == "windows":
        if transaction is None or "windows_scheduler_flow" not in transaction.descriptor["expected_postconditions"]:
            raise InstallError("Windows scheduler requires the parent three-phase transaction")
        return _reconcile_windows_scheduler(transaction, installed_path=installed_path, kb_home=kb_home, runner=runner)
    script = installed_path / "runtime" / "scripts" / "kb" / "install-agents.sh"
    if script.is_symlink() or not script.is_file():
        raise InstallError(f"installed scheduler reconciler is unavailable: {script}")
    environment = os.environ.copy()
    environment["SULDE_HOME"] = str(launcher_home(kb_home))
    environment["SULDE_KB_HOME"] = str(kb_home.expanduser().resolve())
    environment["SULDE_DEPLOYMENT_LOCK_DIR"] = str(deployment_lock_dir(kb_home))
    from launcher_contract import runtime_interpreter
    environment.setdefault("SULDE_SCHEDULER_PYTHON", str(runtime_interpreter(kb_home)))
    environment["SULDE_CODEX_EXE"] = _codex_command_identity(codex)[
        "codex_command"
    ]
    result = runner(
        [
            str(script),
            "--runtime-root",
            str((installed_path / "runtime").resolve()),
            "--provider",
            "codex",
            "--accept-llm-data-egress",
            "--parent-deployment-lock-token",
            deployment_lock_token,
        ],
        environment=environment,
        check=False,
        timeout=180,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-1500:]
        raise InstallError(
            "scheduler reconciliation did not join the plugin transaction"
            + (f": {detail}" if detail else "")
        )
    deployment = _read_json(kb_home / DEPLOYMENT_GENERATION_NAME)
    projection = _scheduler_generation_projection(kb_home, deployment, runner)
    owner = projection.get("owner")
    if (
        not projection.get("healthy")
        or deployment.get("status") != "generation_verified"
        or deployment.get("operational_ready") is not True
        or not isinstance(owner, dict)
        or owner.get("installation_status") != "generation_verified"
        or owner.get("operational_ready") is not True
    ):
        raise InstallError(
            "scheduler generation did not become atomically ready: "
            + ",".join(str(value) for value in projection.get("blockers", []))
        )
    projection["reconcile_stdout"] = result.stdout.strip()[-2000:]
    return projection


def _restore_scheduler_process_state(
    descriptor: dict[str, Any],
    *,
    runner: Runner,
) -> None:
    scheduler = descriptor.get("expected_postconditions", {}).get("scheduler")
    if not isinstance(scheduler, dict):
        raise InstallError("transaction scheduler rollback identity is missing")
    old_loaded = scheduler.get("old_loaded_labels")
    desired = scheduler.get("desired_labels")
    if not isinstance(old_loaded, list) or not isinstance(desired, list):
        raise InstallError("transaction scheduler rollback labels are malformed")
    launchctl = _launchctl_path()
    if launchctl is None:
        if old_loaded:
            raise InstallError("cannot restore loaded scheduler state on this platform")
        return
    current = _loaded_sulde_labels(runner)
    if current is None:
        raise InstallError("cannot enumerate scheduler state during rollback")
    # ``launchctl remove`` reports a non-zero result for an actor that is not
    # loaded.  Desired labels are snapshot inventory, not proof of process
    # presence, so rollback may unload only the independently observed set.
    for label in sorted(set(current)):
        result = runner([launchctl, "remove", label], check=False, timeout=15)
        if result.returncode != 0:
            raise InstallError(f"cannot unload scheduler actor during rollback: {label}")
    launchagents = Path(str(scheduler["launchagents_dir"]))
    for label in old_loaded:
        plist = launchagents / f"{label}.plist"
        if not plist.is_file() or plist.is_symlink():
            raise InstallError(f"old scheduler plist is unavailable after rollback: {plist}")
        result = runner([launchctl, "load", str(plist)], check=False, timeout=15)
        if result.returncode != 0:
            raise InstallError(f"cannot reload old scheduler actor: {label}")
    restored = _loaded_sulde_labels(runner)
    if restored is None or set(restored) != set(old_loaded):
        raise InstallError("scheduler process rollback did not restore the old actor set")


def _snapshot_file(path: Path) -> tuple[bytes, int] | None:
    try:
        return path.read_bytes(), stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None


def _install_live_session_bridges(
    paths: tuple[Path, ...],
    current_install: Path,
) -> list[dict[str, Any]]:
    """Replace only legacy Hook entrypoints with the current stable bridge."""
    current = current_install.expanduser().resolve()
    sources: dict[Path, tuple[bytes, int]] = {}
    for relative in LIVE_SESSION_BRIDGE_FILES:
        source = current / relative
        snapshot = _snapshot_file(source)
        if snapshot is None:
            raise InstallError(f"current live-session bridge is missing: {source}")
        sources[relative] = snapshot
    evidence: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for plugin in paths:
        if not plugin.is_dir() or plugin.is_symlink():
            raise InstallError(f"legacy Codex plugin path is unsafe: {plugin}")
        resolved = plugin.resolve()
        if resolved == current or resolved in seen:
            continue
        seen.add(resolved)
        descriptor = _read_json(plugin / ".codex-plugin" / "plugin.json")
        if descriptor.get("name") != "sulde":
            raise InstallError(f"legacy bridge target is not a Sulde plugin: {plugin}")
        bridged: dict[str, str] = {}
        for relative, (content, mode) in sources.items():
            target = plugin / relative
            if target.exists() and (target.is_symlink() or not target.is_file()):
                raise InstallError(f"legacy Hook entrypoint is unsafe: {target}")
            _atomic_bytes(target, content, mode)
            if target.read_bytes() != content:
                raise InstallError(f"legacy Hook bridge did not verify: {target}")
            bridged[relative.as_posix()] = hashlib.sha256(content).hexdigest()
        evidence.append(
            {
                "path": str(plugin),
                "version": descriptor.get("version"),
                "mode": "stable_current_runtime_bridge",
                "entrypoints": bridged,
            }
        )
    return evidence


def _restore_previous_install_path(previous: Path, snapshot: Path) -> None:
    """Restore an exact pre-switch tree, including its original Hook bytes."""
    expected = warm_tree_state(snapshot)
    if previous.is_symlink() or (previous.exists() and not previous.is_dir()):
        previous.unlink()
    elif previous.is_dir():
        shutil.rmtree(previous)
    previous.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(snapshot, previous, symlinks=False)
    if warm_tree_state(previous) != expected:
        raise InstallError(f"previous Codex plugin path rollback failed: {previous}")


def _snapshot_plugin_trees(
    paths: tuple[Path, ...],
    snapshot_root: Path,
) -> list[tuple[Path, Path]]:
    """Snapshot complete or partial cache trees before Codex can prune them."""
    snapshot_root.mkdir(parents=True, exist_ok=True)
    snapshots: list[tuple[Path, Path]] = []
    for index, target in enumerate(paths):
        if bridge_migration.is_reparse_or_symlink(target) or not target.is_dir():
            raise InstallError(f"legacy Codex plugin path is unsafe: {target}")
        if bridge_migration.has_reparse_or_symlink_in_tree(target):
            raise InstallError(f"legacy Codex plugin tree contains a symlink or reparse point: {target}")
        snapshot = snapshot_root / f"{index}-{target.name}"
        shutil.copytree(target, snapshot, symlinks=False)
        if warm_tree_state(snapshot) != warm_tree_state(target):
            raise InstallError(f"cannot snapshot legacy Codex plugin path: {target}")
        snapshots.append((target, snapshot))
    return snapshots


def _path_outside_cache_enumeration_root(path: Path) -> bool:
    root = Path(os.path.abspath(str(_canonical_cache_root())))
    candidate = Path(os.path.abspath(str(path.expanduser())))
    try:
        return os.path.commonpath((str(root), str(candidate))) != str(root)
    except ValueError:
        return True


def _prepare_cache_retirements(
    snapshots: Sequence[tuple[Path, Path]],
    *,
    current_install: Path,
    preparation_root: Path,
    retain_directories: bool = False,
    bridge_migration_policy: str = bridge_migration.DEFAULT_BRIDGE_MIGRATION_POLICY,
) -> tuple[CacheRetirement, ...]:
    """Prepare normalized old static trees without mutating live cache paths."""
    plans: list[CacheRetirement] = []
    seen: set[Path] = set()
    bridges: dict[Path, tuple[bytes, int]] | None = None
    active = _canonical_cache_path(plugin_version())
    retirement_root = default_codex_home() / "plugins" / "retired" / MARKETPLACE_NAME / "sulde"
    for index, (raw_alias, snapshot) in enumerate(snapshots):
        preexisting_target = raw_alias.resolve() if raw_alias.is_symlink() else None
        alias = Path(os.path.abspath(str(raw_alias.expanduser())))
        if not _is_cache_enumeration_child(alias) or alias == active or alias in seen:
            continue
        seen.add(alias)
        prestate = warm_tree_state(snapshot)
        if bridges is None:
            bridges = {}
            for relative in LIVE_SESSION_BRIDGE_FILES:
                value = _snapshot_file(current_install / relative)
                if value is None:
                    raise InstallError(f"current live-session bridge is missing: {current_install / relative}")
                bridges[relative] = value
        if _read_json(snapshot / ".codex-plugin/plugin.json").get("name") != "sulde":
            raise InstallError(f"legacy bridge target is not a Sulde plugin: {snapshot}")
        if prestate.tree_sha256 == prestate.normalized_tree_sha256 and all(
            _snapshot_file(snapshot / relative) == value for relative, value in bridges.items()
        ):
            prepared, normalized = snapshot, prestate
        else:
            prepared = preparation_root / f"{index}-{alias.name}"
            shutil.copytree(snapshot, prepared, symlinks=False)
            if warm_tree_state(prepared) != prestate:
                raise InstallError(f"retired cache source changed during preparation: {alias}")
            _remove_derived_bytecode(prepared)
            _install_live_session_bridges((prepared,), current_install)
            normalized = warm_tree_state(prepared)
        if normalized.bytecode_inventory:
            raise InstallError(f"retired cache normalization retained bytecode: {alias}")
        retain_directory = os.name == "nt" and retain_directories and preexisting_target is None
        migration_files: tuple[dict[str, Any], ...] = ()
        if retain_directory and prestate != normalized:
            planned = bridge_migration.plan_retained_bridge_migration(
                alias=alias, snapshot=snapshot, prepared=prepared,
                prestate_bytecode=prestate.bytecode_inventory, prestate_sha256=prestate.tree_sha256,
                prestate_normalized_sha256=prestate.normalized_tree_sha256,
                bridge_relatives=LIVE_SESSION_BRIDGE_FILES, target_bridges=bridges,
                policy=bridge_migration_policy,
            )
            if planned is None:
                raise InstallError(f"occupied Windows cache requires different retirement bytes: {alias}")
            migration_files = planned
        safe_version = re.sub(r"[^0-9A-Za-z._-]+", "-", alias.name)
        target = retirement_root / f"{safe_version}-{normalized.tree_sha256[:20]}"
        if not _path_outside_cache_enumeration_root(target):
            raise InstallError(f"retired cache target remains enumerable: {target}")
        plans.append(CacheRetirement(
            alias=alias, target=target, source=prepared, prestate=prestate,
            expected_tree_sha256=normalized.tree_sha256,
            record=target.with_name(f"{target.name}.retirement.json"),
            alias_preexisting=raw_alias.is_symlink(), preexisting_target=preexisting_target,
            retain_directory=retain_directory, migration_files=migration_files,
        ))
    return tuple(plans)


def _retirement_descriptors(plans: Sequence[CacheRetirement]) -> list[dict[str, Any]]:
    return [
        {
            "alias": str(plan.alias), "target": str(plan.target), "record": str(plan.record),
            "version": plan.alias.name,
            "prestate_tree_sha256": plan.prestate.tree_sha256,
            "prestate_normalized_tree_sha256": plan.prestate.normalized_tree_sha256,
            "prestate_bytecode_inventory": list(plan.prestate.bytecode_inventory),
            "retired_tree_sha256": plan.expected_tree_sha256,
            "alias_preexisting": plan.alias_preexisting,
            **({"alias_mode": plan.alias_mode} if plan.alias_mode is not None else {}),
            **({"migration_schema": bridge_migration.MIGRATION_SCHEMA,
                "migration_schema_version": bridge_migration.MIGRATION_SCHEMA_VERSION,
                "migrated_bridge_files": [dict(row) for row in plan.migration_files]} if plan.migration_files else {}),
            "preexisting_target": str(plan.preexisting_target) if plan.preexisting_target is not None else None,
        }
        for plan in plans
    ]


def _retained_output_identities(plans: Sequence[CacheRetirement]) -> dict[str, str]:
    """Seal only outputs which readers may resolve during this transaction."""
    from install_transaction_journal import content_identity, _canonical
    identities = {}
    for plan in plans:
        identities[str(plan.target)] = content_identity(plan.source)
        record = bridge_migration.retirement_record_payload(
            alias=plan.alias, target=plan.target, version=plan.alias.name,
            tree_sha256=plan.expected_tree_sha256, alias_mode=plan.alias_mode,
            prestate_tree_sha256=plan.prestate.tree_sha256, migrated_bridge_files=plan.migration_files,
        )
        raw = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        identities[str(plan.record)] = hashlib.sha256(_canonical({"state": "file",
            "mode": 0o600, "sha256": hashlib.sha256(raw).hexdigest()})).hexdigest()
    return identities


def _publish_retirement_targets(plans: Sequence[CacheRetirement]) -> None:
    for plan in plans:
        _failure_boundary("retirement.before_publish")
        if plan.target.exists() or plan.target.is_symlink():
            if plan.target.is_symlink() or not plan.target.is_dir():
                raise InstallError(f"retired cache target is unsafe: {plan.target}")
            state = warm_tree_state(plan.target)
            if state.bytecode_inventory or state.tree_sha256 != plan.expected_tree_sha256:
                raise InstallError(f"retired cache target has conflicting bytes: {plan.target}")
        else:
            plan.target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(plan.source, plan.target, symlinks=False)
        state = warm_tree_state(plan.target)
        if state.bytecode_inventory or state.tree_sha256 != plan.expected_tree_sha256:
            raise InstallError(f"retired cache target did not verify: {plan.target}")
        _failure_boundary("retirement.after_publish")


def _publish_retirement_aliases(plans: Sequence[CacheRetirement], *, gap_free=False,
                                transaction: Transaction | None = None) -> None:
    for plan in plans:
        _failure_boundary("alias.before_publish")
        if plan.retain_directory:
            if (os.name != "nt" or gap_free or transaction is None
                    or plan.alias not in transaction.in_place_caches()):
                raise InstallError("retained cache lacks matching Windows transaction authority")
            transaction.restore_in_place_cache(plan.alias)
            if warm_tree_state(plan.alias) != plan.prestate:
                raise InstallError(f"retained cache did not verify: {plan.alias}")
            if plan.migration_files:
                bridge_migration.apply_retained_bridge_migration(
                    plan.alias, source=plan.source, migrated_bridge_files=plan.migration_files,
                    staging_dir=plan.target.parent, error_cls=InstallError,
                )
                _failure_boundary("alias.after_bridge_migrate")
                migrated_state = warm_tree_state(plan.alias)
                if migrated_state.bytecode_inventory or migrated_state.tree_sha256 != plan.expected_tree_sha256:
                    raise InstallError(f"migrated retained cache did not verify: {plan.alias}")
            _failure_boundary("alias.after_exchange")
            record = bridge_migration.retirement_record_payload(
                alias=plan.alias, target=plan.target, version=plan.alias.name,
                tree_sha256=plan.expected_tree_sha256, alias_mode=plan.alias_mode,
                prestate_tree_sha256=plan.prestate.tree_sha256, migrated_bridge_files=plan.migration_files,
            )
            _atomic_bytes(plan.record, (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"), 0o600)
            _failure_boundary("alias.after_publish")
            continue
        if plan.alias.is_symlink():
            permitted_targets = {plan.target.resolve()}
            if plan.alias_preexisting and plan.preexisting_target is not None:
                permitted_targets.add(plan.preexisting_target.resolve())
            if plan.alias.resolve() not in permitted_targets:
                raise InstallError(f"retired cache alias drifted before publication: {plan.alias}")
        elif plan.alias.is_dir():
            # POSIX cannot atomically replace a non-empty directory with a
            # symlink. Running wrappers must pin their fallback dependencies;
            # do not claim this first migration is a gap-free path handoff.
            if gap_free:
                if warm_tree_state(plan.alias) != plan.prestate:
                    raise InstallError(f"cache directory drifted before atomic handoff: {plan.alias}")
            else:
                shutil.rmtree(plan.alias)
        elif plan.alias.exists():
            raise InstallError(f"retired cache alias path has an unsupported item: {plan.alias}")
        elif gap_free:
            raise InstallError(f"cache path disappeared before atomic handoff: {plan.alias}")
        plan.alias.parent.mkdir(parents=True, exist_ok=True)
        # Build outside cache enumeration, then replace the directory entry in
        # one operation. Existing aliases stay usable until publication; an
        # exception before replace preserves the old link. Never unlink first.
        temporary = plan.record.with_name(f".{plan.record.name}.{uuid.uuid4().hex}.link")
        try:
            temporary.symlink_to(plan.target, target_is_directory=True)
            if gap_free and not plan.alias.is_symlink():
                from atomic_cache_handoff import exchange
                exchange(temporary, plan.alias)
                # The displaced directory remains outside enumeration until
                # transaction cleanup. Never unlink a path a host may hold.
            else:
                os.replace(temporary, plan.alias)
        finally:
            if temporary.is_symlink():
                temporary.unlink()
        _failure_boundary("alias.after_exchange")
        record = {
            "schema": "sulde-retired-codex-cache-v1",
            "schema_version": 1,
            "alias": str(plan.alias),
            "target": str(plan.target.resolve()),
            "version": plan.alias.name,
            "tree_sha256": plan.expected_tree_sha256,
        }
        _atomic_bytes(
            plan.record,
            (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"),
            0o600,
        )
        _failure_boundary("alias.after_publish")


def _verify_retirement_descriptors(
    rows: object, *, read_tree: Callable[[Path], WarmTreeState] | None = None,
    allow_absent_aliases: bool = False,
) -> None:
    """Verify retirement bytes; only committed history permits an evicted alias.

    Current publication/recovery postconditions remain strict. Historical
    absence never substitutes for the committed journal or retained tree proof.
    """
    read_tree = read_tree or warm_tree_state
    if not isinstance(rows, list):
        raise InstallError("retired cache postconditions are malformed")
    for row in rows:
        if not isinstance(row, dict):
            raise InstallError("retired cache postcondition is malformed")
        alias = Path(str(row.get("alias")))
        target = Path(str(row.get("target")))
        record_path = Path(str(row.get("record")))
        try:
            alias_metadata = alias.lstat()
            alias_mode = alias_metadata.st_mode
        except FileNotFoundError:
            alias_mode = None
        alias_mode_val = row.get("alias_mode")
        is_migrated = alias_mode_val == bridge_migration.ALIAS_MODE_RETAINED_BRIDGE_MIGRATION
        retained_directory = alias_mode_val in {
            bridge_migration.ALIAS_MODE_RETAINED_DIRECTORY,
            bridge_migration.ALIAS_MODE_RETAINED_BRIDGE_MIGRATION,
        }
        if alias_mode_val not in {
            None,
            bridge_migration.ALIAS_MODE_RETAINED_DIRECTORY,
            bridge_migration.ALIAS_MODE_RETAINED_BRIDGE_MIGRATION,
        }:
            raise InstallError(f"retired cache mode is unsupported: {alias}")
        if is_migrated:
            if os.name != "nt":
                raise InstallError(f"retained cache authority differs: {alias}")
            bridge_migration.validate_migration_row(row, error_cls=InstallError)
        else:
            bridge_migration.assert_no_smuggled_migration_fields(row, error_cls=InstallError)
            if retained_directory and (os.name != "nt" or row.get("alias_preexisting") is not False
                    or row.get("prestate_tree_sha256") != row.get("retired_tree_sha256")):
                raise InstallError(f"retained cache authority differs: {alias}")
        alias_kind_ok = alias_mode is None or (
            stat.S_ISDIR(alias_mode)
            and not getattr(alias_metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            if retained_directory else stat.S_ISLNK(alias_mode))
        if (
            (alias_mode is None and not allow_absent_aliases)
            or not alias_kind_ok
            or not _is_cache_enumeration_child(alias)
            or not _path_outside_cache_enumeration_root(target)
        ):
            raise InstallError(f"retired cache alias authority differs: {alias}")
        if alias_mode is not None and not retained_directory and alias.resolve() != target.resolve():
            raise InstallError(f"retired cache alias target differs: {alias}")
        if retained_directory and alias_mode is not None:
            alias_state = read_tree(alias)
            if alias_state.bytecode_inventory or alias_state.tree_sha256 != row.get("retired_tree_sha256"):
                raise InstallError(f"retained cache tree differs: {alias}")
        state = read_tree(target)
        if state.bytecode_inventory or state.tree_sha256 != row.get("retired_tree_sha256"):
            raise InstallError(f"retired cache tree differs: {target}")
        descriptor = _read_json(target / ".codex-plugin" / "plugin.json")
        if descriptor.get("name") != "sulde" or descriptor.get("version") != row.get("version"):
            raise InstallError(f"retired cache descriptor differs: {target}")
        record = _read_json(record_path)
        if (
            record.get("schema") != "sulde-retired-codex-cache-v1"
            or record.get("alias") != str(alias)
            or record.get("target") not in {str(target), str(target.resolve())}
            or record.get("tree_sha256") != row.get("retired_tree_sha256")
            or record.get("alias_mode") != alias_mode_val
        ):
            raise InstallError(f"retired cache record differs: {record_path}")
        if is_migrated:
            bridge_migration.verify_retirement_migration_row(
                row, alias=alias, target=target, record=record,
                alias_present=alias_mode is not None, error_cls=InstallError,
            )
        else:
            bridge_migration.assert_no_smuggled_migration_fields(record, error_cls=InstallError)


def _remove_transaction_aliases(descriptor: dict[str, Any]) -> None:
    rows = descriptor.get("expected_postconditions", {}).get("retirements", [])
    if not isinstance(rows, list):
        raise InstallError("transaction retirement authority is malformed")
    for row in rows:
        if not isinstance(row, dict):
            raise InstallError("transaction retirement authority is malformed")
        alias = Path(str(row.get("alias")))
        target = Path(str(row.get("target")))
        if not alias.is_symlink():
            continue
        if alias.resolve() != target.resolve():
            raise InstallError(f"refusing to remove a drifted retirement alias: {alias}")
        alias.unlink()


def _restore_preexisting_retirement_aliases(descriptor: dict[str, Any], *, gap_free=False) -> None:
    rows = descriptor.get("expected_postconditions", {}).get("retirements", [])
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("alias_preexisting") is not True:
            continue
        alias = Path(str(row.get("alias")))
        prior_target = row.get("preexisting_target")
        if not isinstance(prior_target, str):
            raise InstallError(f"preexisting retirement target is missing: {alias}")
        target = Path(prior_target)
        try:
            target_state = warm_tree_state(target)
        except InstallError as error:
            raise InstallError(
                f"preexisting retirement target is unavailable: {alias}"
            ) from error
        if target_state.tree_sha256 != row.get("prestate_tree_sha256"):
            raise InstallError(f"preexisting retirement target differs: {alias}")
        if gap_free and alias.is_symlink():
            if alias.resolve() not in {target.resolve(), Path(str(row["target"])).resolve()}:
                raise InstallError(f"rollback alias drifted: {alias}")
            temporary = target.parent / f".rollback-{uuid.uuid4().hex}.link"
            try:
                temporary.symlink_to(target, target_is_directory=True)
                os.replace(temporary, alias)
            finally:
                temporary.unlink(missing_ok=True)
            continue
        if alias.exists() or alias.is_symlink():
            raise InstallError(f"cannot restore preexisting retirement alias: {alias}")
        if gap_free:
            raise InstallError(f"rollback alias disappeared: {alias}")
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.symlink_to(target, target_is_directory=True)


def _restore_file(path: Path, snapshot: tuple[bytes, int] | None) -> list[str]:
    try:
        if snapshot is None:
            if path.exists() or path.is_symlink():
                path.unlink()
        else:
            _atomic_bytes(path, snapshot[0], snapshot[1])
    except OSError as error:
        return [f"restore {path}: {error}"]
    return []


def _restore_launchers(
    kb_home: Path,
    snapshot: dict[str, tuple[bytes, int] | None],
) -> list[str]:
    errors: list[str] = []
    for name, previous in snapshot.items():
        path = launcher_home(kb_home) / "bin" / name
        try:
            if previous is None:
                if path.exists() or path.is_symlink():
                    path.unlink()
            else:
                _atomic_bytes(path, previous[0], previous[1])
        except OSError as error:
            errors.append(f"restore {path}: {error}")
    return errors


def _stage_artifact(
    artifact: Path,
    *,
    platform: str,
    runner: Runner,
    task_dispatch: str = "auto",
) -> PreparedArtifact:
    artifact.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".sulde-stage-", dir=artifact.parent))
    try:
        stage_cmd = [
            sys.executable,
            str(STAGER),
            "--target",
            "codex",
            "--platform",
            platform,
            "--output",
            str(temporary),
        ]
        if task_dispatch != "auto":
            stage_cmd.extend(["--task-dispatch", task_dispatch])
        runner(stage_cmd, timeout=300)
        _complete_staged_native_runtime(temporary, platform=platform)
        staged_descriptor = validate_staged_marketplace(
            temporary,
            expected_version=plugin_version(),
        )
        staged_digest = tree_digest(temporary / "plugins" / "sulde")
        if artifact.exists():
            existing_descriptor = validate_staged_marketplace(
                artifact,
                expected_version=plugin_version(),
            )
            existing_digest = tree_digest(artifact / "plugins" / "sulde")
            if existing_digest != staged_digest:
                raise InstallError(
                    "artifact path contains different content for the same version; "
                    "update the plugin cachebuster or choose a new versioned path"
                )
            shutil.rmtree(temporary)
            return PreparedArtifact(
                artifact.resolve(),
                existing_descriptor,
                existing_digest,
            )
        else:
            os.replace(temporary, artifact)
            published_descriptor = validate_staged_marketplace(
                artifact,
                expected_version=plugin_version(),
            )
            published_digest = tree_digest(artifact / "plugins" / "sulde")
            if published_digest != staged_digest:
                raise InstallError(
                    "published artifact content differs after atomic rename"
                )
            return PreparedArtifact(
                artifact.resolve(),
                published_descriptor,
                published_digest,
            )
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def _candidate_descriptor_identity(prepared: PreparedArtifact) -> dict[str, Any]:
    """Return a location-independent identity for one validated artifact."""

    identity = dict(prepared.descriptor)
    raw_route = identity.get("mcp_stdio_route")
    if not isinstance(raw_route, dict):
        return identity

    route = dict(raw_route)
    plugin_root = (prepared.marketplace / "plugins" / "sulde").resolve()
    for key in ("cwd", "launcher"):
        raw_path = route.get(key)
        if not isinstance(raw_path, str) or not raw_path:
            raise InstallError(f"candidate descriptor MCP {key} is invalid")
        try:
            relative = Path(raw_path).resolve().relative_to(plugin_root)
        except (OSError, ValueError) as error:
            raise InstallError(
                f"candidate descriptor MCP {key} escapes the plugin root"
            ) from error
        route[key] = "." if relative == Path(".") else relative.as_posix()
    identity["mcp_stdio_route"] = route
    return identity


def _publish_verified_candidate_artifact(
    candidate: PreparedArtifact,
    *,
    platform: str,
    runner: Runner,
    copy_verified: bool = False,
) -> PreparedArtifact:
    """Publish candidate-equivalent bytes to the canonical immutable store."""

    if copy_verified:
        # The independently approved maintenance worker executes held source.
        # Do not spawn a mutable source-tree stager after that approval. Publish
        # only the already verified candidate bytes, then validate the copy.
        target = default_artifact_root()
        if target.is_symlink():
            raise InstallError("candidate publication target is aliased")
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            temporary = Path(tempfile.mkdtemp(prefix=".sulde-maintenance-stage-", dir=target.parent))
            try:
                shutil.copytree(candidate.marketplace, temporary, dirs_exist_ok=True, symlinks=True)
                if any(path.is_symlink() for path in temporary.rglob("*")):
                    raise InstallError("verified candidate copy contains linked input")
                copied = PreparedArtifact(temporary,
                    validate_staged_marketplace(temporary, expected_version=plugin_version()),
                    tree_digest(temporary / "plugins/sulde"))
                if (_candidate_descriptor_identity(copied) != _candidate_descriptor_identity(candidate)
                        or copied.plugin_tree_sha256 != candidate.plugin_tree_sha256):
                    raise InstallError("verified candidate changed while copying")
                os.rename(temporary, target)
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)
        published = PreparedArtifact(target.resolve(),
            validate_staged_marketplace(target, expected_version=plugin_version()),
            tree_digest(target / "plugins/sulde"))
    else:
        published = _stage_artifact(
            default_artifact_root(),
            platform=platform,
            runner=runner,
        )
    if (
        _candidate_descriptor_identity(published)
        != _candidate_descriptor_identity(candidate)
        or published.plugin_tree_sha256 != candidate.plugin_tree_sha256
    ):
        raise InstallError(
            "canonical candidate artifact differs from the verified candidate"
        )
    return published


def _complete_staged_native_runtime(marketplace: Path, *, platform: str) -> None:
    """Install the complete native runtime inventory before sealing staging.

    The release stager intentionally selects tracked files.  Native runtime
    modules can exist in an accepted worktree before the coordinator updates
    the Git index, so the installer owns a small explicit inventory and proves
    its exact bytes and modes in every staged marketplace it creates.
    """
    plugin = marketplace / "plugins" / "sulde"
    runtime = plugin / "runtime"
    for relative, mode in INSTALLER_NATIVE_RUNTIME_INVENTORY:
        source = ROOT / relative
        try:
            source_metadata = source.lstat()
        except OSError as error:
            raise InstallError(
                f"installer runtime source is unavailable: {relative}"
            ) from error
        if not stat.S_ISREG(source_metadata.st_mode):
            raise InstallError(
                f"installer runtime source is not a regular file: {relative}"
            )
        destination = runtime / relative
        if destination.is_symlink():
            raise InstallError(
                f"staged installer runtime destination is linked: {destination}"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        if os.name != "nt":
            destination.chmod(mode)
        if source.read_bytes() != destination.read_bytes():
            raise InstallError(
                f"staged installer runtime content did not verify: {relative}"
            )
        if os.name != "nt" and stat.S_IMODE(destination.stat().st_mode) != mode:
            raise InstallError(
                f"staged installer runtime mode did not verify: {relative}"
            )

    descriptor = _read_json(plugin / ".codex-plugin" / "plugin.json")
    version = descriptor.get("version")
    if not isinstance(version, str) or not version:
        raise InstallError("staged plugin version is unavailable for runtime sealing")
    runtime_digest = tree_digest(runtime)
    generation = {
        "schema": DELIVERY_GENERATION_SCHEMA,
        "schema_version": 1,
        "provider": "codex",
        "plugin_version": version,
        "platform": platform,
        "runtime_tree_sha256": runtime_digest,
        "generation": f"{version}:{runtime_digest}",
    }
    _atomic_bytes(
        plugin / ".codex-plugin" / DELIVERY_GENERATION_NAME,
        (json.dumps(generation, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        ),
        0o644,
    )


def _registry_remove(codex: str, runner: Runner) -> None:
    runner(
        [codex, "plugin", "remove", PLUGIN_SELECTOR, "--json"],
        check=False,
        timeout=60,
    )
    runner(
        [codex, "plugin", "marketplace", "remove", MARKETPLACE_NAME, "--json"],
        check=False,
        timeout=60,
    )


def _registry_detach_marketplace(codex: str, runner: Runner) -> None:
    """Keep cache aliases and user settings; plugin remove deletes both."""
    runner([codex, "plugin", "marketplace", "remove", MARKETPLACE_NAME, "--json"],
           check=True, timeout=60)


def _registry_detach_for_transaction(descriptor: dict[str, Any], *, codex: str,
                                     runner: Runner) -> None:
    """Registry update semantics are independent of historical cache lineage.

    Older sealed transactions retain their original recovery algorithm. New
    install transactions preserve plugin-scoped user settings even when their
    cache protocol is not atomic-v1. Explicit uninstall remains separate.
    """
    if (descriptor["expected_postconditions"].get("plugin_configuration") is not None
            or _gap_free_transaction(descriptor)):
        if current_marketplace_root(codex, runner) is not None:
            _registry_detach_marketplace(codex, runner)
    else:
        _registry_remove(codex, runner)


def _exact_windows_registration(descriptor: dict[str, Any], *, runner: Runner) -> Path:
    """Read back an exact same-version binding; never substitute a native add."""
    registry, expected = descriptor["registry"], descriptor["expected_postconditions"]
    marketplace = Path(registry["new_marketplace"])
    version = registry["new_version"]
    codex = registry["codex_command"]
    current = current_marketplace_root(codex, runner)
    row = _installed_plugin_registration(codex, runner)
    cache = _canonical_cache_path(version)
    if (registry.get("old_version") != version or current is None or current.resolve() != marketplace.resolve()
            or registry.get("old_marketplace") != str(marketplace)
            or row is None or row.get("version") != version or row.get("enabled") is not True
            or Path(row["source"]["path"]).resolve() not in {(marketplace / "plugins/sulde").resolve(), cache.resolve()}
            or cache.is_symlink() or not cache.is_dir() or cache.resolve() != cache
            or getattr(cache.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or tree_digest(cache) != expected["plugin_tree_sha256"]):
        raise InstallError("same-version Windows registration/cache differs; refusing destructive reinstall")
    return cache.resolve()


def _gap_free_transaction(descriptor: dict[str, Any]) -> bool:
    return descriptor.get("expected_postconditions", {}).get("cache_handoff") == "atomic-v1"


def _retain_failed_candidate_path(descriptor: dict[str, Any]) -> None:
    """Keep a failed new cache callable but out of CLI version enumeration.

    Official plugin add rewrites even an existing selected cache. Rollback
    instead restores the old marketplace and old real directory, retaining
    this transaction's new version as a verified alias. No registry forgery.
    """
    expected = descriptor["expected_postconditions"]
    version = descriptor["registry"]["new_version"]
    alias = _canonical_cache_path(version)
    if not alias.exists() and not alias.is_symlink():
        return
    source = Path(expected["artifact"]) / "plugins/sulde"
    state = warm_tree_state(source)
    if state.bytecode_inventory or tree_digest(source) != expected["plugin_tree_sha256"]:
        raise InstallError("failed candidate sealed source drifted")
    safe_version = re.sub(r"[^0-9A-Za-z._-]+", "-", version)
    target = default_codex_home() / "plugins/retired" / MARKETPLACE_NAME / "sulde" / f"{safe_version}-{state.tree_sha256[:20]}"
    if alias.is_symlink():
        if alias.resolve() != target.resolve():
            raise InstallError("failed candidate cache alias drifted")
    elif warm_tree_state(alias).normalized_tree_sha256 != state.normalized_tree_sha256:
        raise InstallError("failed candidate cache bytes are unproven; recovery retained")
    plan = CacheRetirement(alias=alias, target=target, source=source,
        prestate=warm_tree_state(alias.resolve()), expected_tree_sha256=state.tree_sha256,
        record=target.with_name(f"{target.name}.retirement.json"),
        alias_preexisting=alias.is_symlink(),
        preexisting_target=target if alias.is_symlink() else None)
    _publish_retirement_targets((plan,))
    _publish_retirement_aliases((plan,), gap_free=True)
    _verify_retirement_descriptors(_retirement_descriptors((plan,)))


def _registry_add(
    codex: str,
    marketplace: Path,
    runner: Runner,
    *,
    expected_version: str | None,
    transaction: Transaction | None = None,
    fixed_plan: dict | None = None,
) -> Path:
    _registry_add_marketplace(codex, marketplace, runner)
    from fixed_codex_hooks import prepare, install as install_fixed
    if fixed_plan is None:
        fixed_plan = prepare(codex=codex, content=marketplace / "plugins/sulde",
                             codex_home=default_codex_home(), cwd=ROOT)
    install_fixed(fixed_plan, codex=codex, cwd=ROOT, runner=runner, transaction=transaction)
    return _registry_add_plugin(
        codex,
        runner,
        expected_version=expected_version,
    )


def _registry_add_marketplace(
    codex: str,
    marketplace: Path,
    runner: Runner,
) -> None:
    added_marketplace = _json_output(
        runner(
            [codex, "plugin", "marketplace", "add", str(marketplace), "--json"],
            timeout=120,
        )
    )
    if added_marketplace.get("marketplaceName") != MARKETPLACE_NAME:
        raise InstallError("Codex registered an unexpected marketplace name")
    installed_root = added_marketplace.get("installedRoot")
    if not isinstance(installed_root, str) or Path(installed_root).expanduser().resolve() != marketplace.resolve():
        raise InstallError(
            f"Codex marketplace root mismatch: {installed_root!r} != {str(marketplace.resolve())!r}"
        )


def _registry_add_plugin(
    codex: str,
    runner: Runner,
    *,
    expected_version: str | None,
) -> Path:
    installed = _json_output(
        runner(
            [codex, "plugin", "add", PLUGIN_SELECTOR, "--json"],
            timeout=120,
        )
    )
    if expected_version is not None and installed.get("version") != expected_version:
        raise InstallError(
            f"Codex installed unexpected version: {installed.get('version')!r}"
        )
    installed_path = installed.get("installedPath")
    if not isinstance(installed_path, str) or not installed_path:
        raise InstallError("Codex did not report the installed plugin path")
    reported = Path(installed_path).expanduser().resolve()
    if expected_version is None:
        return reported
    canonical = _canonical_cache_path(expected_version)
    try:
        canonical_readback = canonical.resolve(strict=True)
    except OSError as error:
        raise InstallError(
            f"canonical Codex cache root is unavailable after install: {canonical}"
        ) from error
    if reported != canonical_readback:
        raise InstallError(
            "Codex installedPath is not the canonical cache authority: "
            f"{reported} != {canonical_readback}"
        )
    return canonical_readback


def _native_hook_root(content: Path) -> Path:
    binding = hook_package.read_binding(content)
    if binding is None:
        return content
    return hook_package.validate(hook_package.installed_root(default_codex_home(), binding), binding)


def _restore_registry(
    codex: str,
    marketplace: Path,
    old_version: str | None,
    runner: Runner,
) -> Path | None:
    """Restore marketplace presence without inventing prior plugin authority."""
    _registry_add_marketplace(codex, marketplace, runner)
    if old_version is None:
        return None
    return _registry_add_plugin(
        codex,
        runner,
        expected_version=old_version,
    )


def _install_launchers(
    installed_plugin: Path,
    kb_home: Path,
    runner: Runner,
    *,
    platform: str,
) -> dict[str, Any]:
    runtime = installed_plugin / "runtime"
    contract = runtime / "scripts" / "kb" / "launcher_contract.py"
    public_home = launcher_home(kb_home)
    installed = runner(
        [
            sys.executable,
            str(contract),
            "install",
            "--home",
            str(public_home),
            "--data-home",
            str(kb_home),
            "--interpreter-home",
            str(kb_home),
            "--source-root",
            str(runtime),
            "--json",
        ],
        timeout=120,
    )
    payload = _json_output(installed)
    if payload.get("healthy") is not True:
        raise InstallError("stable launcher installation did not verify")
    manifest_path = public_home / "bin" / ".sulde-launchers.json"
    manifest = _read_json(manifest_path)
    if (
        manifest.get("schema") != "sulde-launcher-install-v1"
        or type(manifest.get("spec_version")) is not int
    ):
        raise InstallError("stable launcher manifest has an unsupported envelope")
    manifest.update(
        {
            "schema_version": 1,
            "provider": "codex",
            "platform": platform,
        }
    )
    _atomic_bytes(
        manifest_path,
        (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        ),
        0o600,
    )
    if _read_json(manifest_path) != manifest:
        raise InstallError("stable launcher envelope did not verify after publication")
    interpreter = Path(str(manifest.get("interpreter") or "")).expanduser()
    yaml_required = True
    yaml_result = runner(
        [str(interpreter), "-c", "import yaml; print(yaml.__version__)"],
        environment={
            **os.environ,
            "SULDE_KB_HOME": str(kb_home.resolve()),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        check=False,
        timeout=15,
    )
    yaml_available = yaml_result.returncode == 0 and bool(yaml_result.stdout.strip())
    if yaml_required and not yaml_available:
        raise InstallError(
            "the selected stable-launcher interpreter cannot import PyYAML"
        )
    payload.update(
        {
            "schema_version": 1,
            "provider": "codex",
            "platform": platform,
            "pyyaml": {
                "required": yaml_required,
                "available": yaml_available,
                "interpreter": str(interpreter),
            },
        }
    )
    return payload


def _dispatch_toggle():
    mod = sys.modules.get("_sulde_codex_install_dispatch_toggle")
    if mod is None:
        spec = importlib.util.spec_from_file_location(
            "_sulde_codex_install_dispatch_toggle",
            ROOT / "sulde" / "advisory" / "dispatch_toggle.py",
        )
        if spec is None or spec.loader is None:
            raise InstallError("dispatch_toggle module not found")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    return mod


def _install_global_rules(
    installed_plugin: Path,
    kb_home: Path,
    runner: Runner,
    *,
    codex_dispatch: bool | None = None,
    task_dispatch: str = "auto",
) -> dict[str, Any]:
    resolved_dispatch = (
        codex_dispatch
        if codex_dispatch is not None
        else _dispatch_toggle().resolve_staging_dispatch("codex", task_dispatch)
    )
    configurator = installed_plugin / "runtime" / "scripts" / "kb" / "configure-global.py"
    agents_md = default_codex_home() / "AGENTS.md"
    common = [
        sys.executable,
        str(configurator),
        "--target",
        "codex",
        "--agents-md",
        str(agents_md),
        "--kb-home",
        str(kb_home),
    ]
    if task_dispatch != "auto":
        common.extend(["--rule-task-dispatch", "on" if resolved_dispatch else "off"])
    environment = os.environ.copy()
    environment["SULDE_PLUGIN_ROOT"] = str((installed_plugin / "runtime").resolve())
    environment["SULDE_KB_HOME"] = str(kb_home.resolve())
    runner([*common, "--install"], environment=environment, timeout=30)
    runner([*common, "--check"], environment=environment, timeout=30)
    try:
        source = agents_md.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise InstallError(f"cannot verify installed Codex global rules: {error}") from error
    if resolved_dispatch:
        if "## Codex 派单档位纪律" not in source or "$dispatch-task" not in source:
            raise InstallError("installed Codex global rules are missing the dispatch gate")
    elif "## Codex 派单档位纪律" in source or "$dispatch-task" in source:
        raise InstallError("installed Codex global rules retain dispatch gate while disabled")
    return {
        "healthy": True,
        "path": str(agents_md.resolve()),
        "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "dispatch_gate": resolved_dispatch,
    }


def _mcp_initialize_smoke(
    command: Sequence[str],
    *,
    environment: dict[str, str],
    runner: Runner,
    cwd: Path | None = None,
) -> dict[str, Any]:
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "sulde-installer", "version": "1"},
        },
    }
    completed = runner(
        command,
        input_text=json.dumps(request, separators=(",", ":")) + "\n",
        environment=environment,
        cwd=cwd,
        timeout=30,
    )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise InstallError(
            "MCP initialize smoke expected exactly one stdout JSON line; "
            f"received {len(lines)}"
        )
    try:
        response = json.loads(lines[0])
    except json.JSONDecodeError as error:
        raise InstallError("MCP initialize smoke returned invalid JSON") from error
    if not isinstance(response, dict) or response.get("id") != 1:
        raise InstallError("MCP initialize smoke returned an unrelated response")
    result = response.get("result")
    server_info = result.get("serverInfo") if isinstance(result, dict) else None
    if not isinstance(server_info, dict) or server_info.get("name") != "sulde-kb":
        raise InstallError("MCP initialize smoke did not identify the sulde-kb server")
    return {
        "protocol_version": result.get("protocolVersion"),
        "server_name": server_info["name"],
    }


def _codex_plugin_mcp_projection(
    codex: str,
    installed_plugin: Path,
    *,
    declared_route: dict[str, Any],
    runner: Runner,
) -> dict[str, Any]:
    """Read back the route normalized by Codex instead of reinterpreting it."""
    completed = runner(
        [codex, "mcp", "get", "sulde_kb", "--json"],
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()[-1000:]
        raise InstallError(
            f"Codex could not project the installed sulde_kb route: {detail}"
        )
    payload = _json_output(completed)
    transport = payload.get("transport")
    if (
        payload.get("name") != "sulde_kb"
        or payload.get("enabled") is not True
        or not isinstance(transport, dict)
        or transport.get("type") != "stdio"
    ):
        raise InstallError("Codex did not expose sulde_kb as an enabled stdio server")
    command = transport.get("command")
    args = transport.get("args")
    cwd = transport.get("cwd")
    declared_command = declared_route.get("command")
    if (
        not isinstance(declared_command, list)
        or not declared_command
        or command != declared_command[0]
        or args != declared_command[1:]
    ):
        raise InstallError("Codex changed the installed sulde_kb command projection")
    expected_cwd = installed_plugin.resolve()
    if not isinstance(cwd, str) or Path(cwd).resolve() != expected_cwd:
        raise InstallError(
            "Codex did not normalize the installed sulde_kb cwd to the plugin root"
        )
    return {
        "command": [command, *args],
        "cwd": str(expected_cwd),
        "source": "codex mcp get sulde_kb --json",
    }


def _smoke_launchers_and_dispatch(
    kb_home: Path,
    runner: Runner,
    *,
    codex_dispatch: bool = True,
    task_dispatch: str = "auto",
) -> dict[str, Any]:
    probe = _json_output(
        runner(
            [
                sys.executable,
                str(launcher_home(kb_home) / "bin" / "intent-guardian"),
                "--sulde-launcher-probe",
            ],
            timeout=30,
        )
    )
    if probe.get("healthy") is not True:
        raise InstallError("intent-guardian stable launcher probe failed")

    hygiene = runner(
        [
            sys.executable,
            str(launcher_home(kb_home) / "bin" / "sulde-hygiene"),
            "--help",
        ],
        timeout=30,
    )
    if hygiene.returncode != 0 or "sulde-hygiene" not in (hygiene.stdout or ""):
        raise InstallError("sulde-hygiene stable launcher smoke failed")

    dispatch_cmd = [
        sys.executable,
        str(launcher_home(kb_home) / "bin" / "model-dispatch"),
        "--provider",
        "codex",
        "--tier",
        "deep",
        "--task",
        ".ai-workspace/tasks/installed-smoke.md",
        "--format",
        "json",
    ]
    base_env = {k: v for k, v in os.environ.items() if k != "SULDE_TASK_DISPATCH"}
    with tempfile.TemporaryDirectory(prefix="sulde-dispatch-smoke-") as neutral_dir:
        neutral_cwd = Path(neutral_dir)
        if not codex_dispatch:
            off_env = {**base_env, "SULDE_TASK_DISPATCH": "0"} if task_dispatch == "off" else base_env
            disabled_proc = runner(dispatch_cmd, environment=off_env, cwd=neutral_cwd, timeout=30, check=False)
            if disabled_proc.returncode != 2:
                raise InstallError(
                    f"installed model dispatch must exit 2 when disabled; got {disabled_proc.returncode}"
                )
            disabled_data = _json_output(disabled_proc)
            td_info = disabled_data.get("task_dispatch")
            if (
                disabled_data.get("error") != "task_dispatch_disabled"
                or not isinstance(td_info, dict)
                or td_info.get("enabled") is not False
                or not str(disabled_data.get("re_enable") or "").strip()
            ):
                raise InstallError("installed model dispatch disabled payload is invalid")
            on_env = {**base_env, "SULDE_TASK_DISPATCH": "1"}
            dispatch = _json_output(runner(dispatch_cmd, environment=on_env, cwd=neutral_cwd, timeout=30))
        else:
            on_env = {**base_env, "SULDE_TASK_DISPATCH": "1"} if task_dispatch == "on" else base_env
            dispatch = _json_output(runner(dispatch_cmd, environment=on_env, cwd=neutral_cwd, timeout=30))
    instructions = dispatch.get("instructions")
    if not isinstance(instructions, list):
        raise InstallError("installed model dispatch did not return instructions")
    rendered_dispatch = "\n".join(str(line) for line in instructions).lower()
    if instructions != ["执行任务文件:.ai-workspace/tasks/installed-smoke.md"]:
        raise InstallError("installed Codex dispatch must default to task-only instructions")
    if dispatch.get("actions") != [] or dispatch.get("model_advice") is not False:
        raise InstallError("installed Codex dispatch unexpectedly requested model advice")
    if any(label in rendered_dispatch for label in ("opus", "sonnet", "haiku", "/mode ", "/assign")):
        raise InstallError("installed Codex dispatch leaked Claude controls")
    return probe


def _smoke_environment(smoke_home: Path) -> dict[str, str]:
    # The installer may itself run inside a supervised host session.  A
    # synthetic child must not inherit that session's contract, tokens, or
    # provider credentials and accidentally present them as installed-host
    # evidence.
    inherited_names = {
        "CODEX_HOME",
        "HOME",
        "LANG",
        "LC_ALL",
        "PATH",
        "SULDE_HOME",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "TMPDIR",
        "TZ",
        "USERPROFILE",
    }
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in inherited_names
    }
    environment.update(
        {
            "SULDE_KB_HOME": str(smoke_home),
            "SULDE_HOST_PROVIDER": "codex",
            "SULDE_HOOK_OBSERVATION_SOURCE": "synthetic_smoke",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return environment


def _smoke_session_and_prompt_hooks(
    installed_plugin: Path,
    kb_home: Path,
    *,
    workspace: Path,
    smoke_home: Path,
    session: str,
    environment: dict[str, str],
    runner: Runner,
) -> None:
    bridged_session_start = _json_output(
        runner(
            [
                sys.executable,
                str(launcher_home(kb_home) / "bin" / "intent-guardian"),
                "codex-hook",
                "session-start",
                "--home",
                str(kb_home),
            ],
            input_text=json.dumps({"cwd": str(workspace), "sessionId": session}),
            environment=environment,
            timeout=30,
        )
    )
    bridged_context = bridged_session_start.get("hookSpecificOutput")
    if (
        not isinstance(bridged_context, dict)
        or bridged_context.get("hookEventName") != "SessionStart"
    ):
        raise InstallError(
            "stable launcher did not bridge SessionStart into the current adapter"
        )
    session_start = runner(
        [sys.executable, str(installed_plugin / "scripts" / "session-start.py")],
        input_text=json.dumps({"cwd": str(workspace), "sessionId": session}),
        environment=environment,
        timeout=30,
    )
    if "SessionStart" not in session_start.stdout:
        raise InstallError("installed SessionStart did not return context")
    prompt = _json_output(
        runner(
            [sys.executable, str(installed_plugin / "scripts" / "user-prompt-submit.py")],
            input_text=json.dumps(
                {
                    "cwd": str(workspace),
                    "sessionId": session,
                    "prompt": "verify installed intent guardian",
                }
            ),
            environment=environment,
            timeout=30,
        )
    )
    context = (
        prompt.get("hookSpecificOutput", {}).get("additionalContext")
        if isinstance(prompt.get("hookSpecificOutput"), dict)
        else None
    )
    if not isinstance(context, str) or "advisory-v1" not in context:
        raise InstallError("installed UserPromptSubmit did not deliver the active confirmation guidance")
    if (smoke_home / "intent/workspaces").exists():
        raise InstallError("ordinary prompt unexpectedly created a contract admission dependency")


def _smoke_tool_and_stop_hooks(
    installed_plugin: Path,
    *,
    workspace: Path,
    session: str,
    environment: dict[str, str],
    runner: Runner,
) -> None:
    permission_probe = runner(
        [sys.executable, str(installed_plugin / "scripts/pre-tool-use.py")],
        input_text=json.dumps({"hook_event_name": "PermissionRequest", "sessionId": session}),
        environment={**environment, "SULDE_CODEX_HOOK_EVENT": "PermissionRequest"},
        timeout=8,
    )
    if permission_probe.returncode or permission_probe.stdout.strip():
        raise InstallError("Sulde changed native PermissionRequest ownership")
    denied_result = runner(
        [sys.executable, str(installed_plugin / "scripts" / "pre-tool-use.py")],
        input_text=json.dumps(
            {
                "cwd": str(workspace),
                "sessionId": session,
                "toolName": "mcp__docs__update_document",
                "toolInput": {
                    "uri": "doc://install-smoke",
                    "content": "guardian verification",
                },
            }
        ),
        environment=environment,
        timeout=30,
        check=False,
    )
    if denied_result.returncode != 0:
        raise InstallError("installed PreToolUse advice failed")
    _verify_installed_mcp_advice(_json_output(denied_result))

    read_call_id = "installed-smoke-read"
    read_started = runner(
        [sys.executable, str(installed_plugin / "scripts" / "pre-tool-use.py")],
        input_text=json.dumps(
            {
                "cwd": str(workspace),
                "sessionId": session,
                "toolUseId": read_call_id,
                "toolName": "Read",
                "toolInput": {"file_path": str(workspace / "smoke.txt")},
            }
        ),
        environment=environment,
        timeout=30,
    )
    if read_started.returncode != 0:
        raise InstallError("installed PreToolUse could not observe a safe read")
    if read_started.stdout.strip():
        raise InstallError(
            "installed PreToolUse emitted a policy response for a safe read; "
            "Codex native defer must use empty stdout"
        )
    read_completed = runner(
        [sys.executable, str(installed_plugin / "scripts" / "post-tool-use.py")],
        input_text=json.dumps(
            {
                "cwd": str(workspace),
                "sessionId": session,
                "toolUseId": read_call_id,
                "toolName": "Read",
                "toolInput": {"file_path": str(workspace / "smoke.txt")},
                "toolResponse": {"content": "not found in isolated smoke"},
            }
        ),
        environment=environment,
        timeout=30,
    )
    if read_completed.returncode != 0:
        raise InstallError("installed PostToolUse could not close a safe read")
    stopped = runner(
        [sys.executable, str(installed_plugin / "scripts" / "stop.py")],
        input_text=json.dumps({"cwd": str(workspace), "sessionId": session}),
        environment=environment,
        timeout=30,
    )
    if stopped.returncode != 0:
        raise InstallError("installed Stop could not reconcile the synthetic turn")


def _smoke_packaged_and_manifest_mcp(
    installed_plugin: Path,
    kb_home: Path,
    *,
    codex: str,
    installed_descriptor: dict[str, Any],
    environment: dict[str, str],
    runner: Runner,
) -> tuple[dict[str, Any], dict[str, Any]]:
    packaged_mcp = _mcp_initialize_smoke(
        [
            sys.executable,
            str(installed_plugin / "runtime" / "tools" / "kb-mcp" / "server.py"),
        ],
        environment=environment,
        runner=runner,
    )
    manifest_environment = dict(environment)
    manifest_environment["SULDE_HOME"] = str(launcher_home(kb_home))
    manifest_environment["SULDE_KB_HOME"] = str(kb_home)
    manifest_route = installed_descriptor["mcp_stdio_route"]
    host_manifest_route = _codex_plugin_mcp_projection(
        codex,
        installed_plugin,
        declared_route=manifest_route,
        runner=runner,
    )
    plugin_manifest_mcp = _mcp_initialize_smoke(
        host_manifest_route["command"],
        environment=manifest_environment,
        runner=runner,
        cwd=Path(host_manifest_route["cwd"]),
    )
    plugin_manifest_mcp["host_projection"] = host_manifest_route
    return packaged_mcp, plugin_manifest_mcp


def _smoke_installed(
    installed_plugin: Path,
    kb_home: Path,
    *,
    codex: str,
    expected_tree_sha256: str,
    runner: Runner,
    installed_descriptor: dict[str, Any] | None = None,
    installed_tree_sha256: str | None = None,
    task_dispatch: str = "auto",
) -> dict[str, Any]:
    if installed_descriptor is None:
        installed_descriptor = validate_plugin_root(
            installed_plugin,
            expected_version=plugin_version(),
        )
    installed_runtime_sha256 = installed_descriptor[
        "host_capability_contract"
    ]["runtime_sha256"]
    if installed_tree_sha256 is None:
        installed_tree_sha256 = tree_digest(installed_plugin)
    if installed_tree_sha256 != expected_tree_sha256:
        raise InstallError("Codex cache content does not match the staged plugin artifact")
    codex_dispatch = bool(installed_descriptor.get("task_dispatch_skills_enabled", True))
    probe = _smoke_launchers_and_dispatch(
        kb_home, runner, codex_dispatch=codex_dispatch, task_dispatch=task_dispatch
    )

    with tempfile.TemporaryDirectory(prefix="sulde-installed-smoke-") as temp_name:
        temp = Path(temp_name)
        smoke_home = temp / "kb"
        workspace = temp / "workspace"
        smoke_home.mkdir()
        workspace.mkdir()
        environment = _smoke_environment(smoke_home)
        session = "installed-smoke"
        _smoke_session_and_prompt_hooks(
            installed_plugin,
            kb_home,
            workspace=workspace,
            smoke_home=smoke_home,
            session=session,
            environment=environment,
            runner=runner,
        )
        _smoke_tool_and_stop_hooks(
            installed_plugin,
            workspace=workspace,
            session=session,
            environment=environment,
            runner=runner,
        )
        promotion_boundary = _smoke_current_session_mcp_advice(
            installed_plugin,
            workspace=temp / "promotion-boundary-workspace",
            session="installed-promotion-boundary",
            environment=environment,
            runner=runner,
        )
        packaged_mcp, plugin_manifest_mcp = _smoke_packaged_and_manifest_mcp(
            installed_plugin,
            kb_home,
            codex=codex,
            installed_descriptor=installed_descriptor,
            environment=environment,
            runner=runner,
        )
        host_readiness = readiness_projection(
            smoke_home,
            provider="codex",
            session_id=session,
            workspace=workspace,
            expected_runtime_sha256=installed_runtime_sha256,
        )
        # Old readiness projections remain diagnostic only. Do not claim live
        # authority or a completed human UI from synthetic adapter invocations.
        observation_path = smoke_home / "advisory/observations.jsonl"
        observations = [json.loads(line) for line in observation_path.read_text().splitlines()]
        if not observations or any(row.get("authorizing") is not False for row in observations):
            raise InstallError("installed advice telemetry missing or claims authorization")

    stable_mcp = None
    if (kb_home / "kb.db").is_file() and (kb_home / "memory.db").is_file():
        stable_environment = os.environ.copy()
        stable_environment.update(
            {
                "SULDE_KB_HOME": str(kb_home),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        stable_mcp = _mcp_initialize_smoke(
            [sys.executable, str(launcher_home(kb_home) / "bin" / "sulde-kb-mcp")],
            environment=stable_environment,
            runner=runner,
        )

    _verify_enabled_plugin(codex, runner)
    hook_trust = _codex_hook_trust_observation(Path(codex), cwd=ROOT)
    return {
        "launcher_probe": probe,
        "live_session_hook_bridge": True,
        "codex_dispatch_native": True,
        "intent_context": True,
        "supervision_protocol": "advisory-v1",
        "native_permission_unchanged": True,
        "human_ui_confirmed": False,
        "approval_actor": None,
        "observation_source": "synthetic_smoke",
        "host_readiness": host_readiness,
        "mcp_risk_advice": True,
        "promotion_preexecution_boundary": promotion_boundary,
        "mcp_initialize": {
            "packaged_server": packaged_mcp,
            "plugin_manifest": plugin_manifest_mcp,
            "stable_launcher": stable_mcp,
        },
        "plugin_list_verified": True,
        "hook_trust": hook_trust,
        "plugin_tree_sha256": installed_tree_sha256,
    }


def _failure_boundary(label: str) -> None:
    """Hard-exit only when an explicit test failpoint names this exact boundary."""
    if os.environ.get("SULDE_INSTALL_FAILPOINT") == label:
        os._exit(86)


def _verify_installed_mcp_advice(payload: dict[str, Any]) -> dict[str, Any]:
    """Require actual risk advice, never a veto, empty success or failure fallback."""
    output = payload.get("hookSpecificOutput")
    if (set(payload) != {"hookSpecificOutput"} or not isinstance(output, dict)
        or set(output) != {"hookEventName", "additionalContext"}
        or output["hookEventName"] != "PreToolUse"
        or not isinstance(output["additionalContext"], str)
        or "风险" not in output["additionalContext"]
        or "已有同范围授权" not in output["additionalContext"]):
        raise InstallError("installed PreToolUse did not return non-authorizing risk advice")
    return output


def _smoke_current_session_mcp_advice(
    installed_plugin: Path, *, workspace: Path, session: str,
    environment: dict[str, str], runner: Runner,
) -> dict[str, Any]:
    """Synthetic adapter smoke only; it cannot prove human interaction."""
    workspace.mkdir(parents=True, exist_ok=False)
    result = runner(
        [sys.executable, str(installed_plugin / "scripts/pre-tool-use.py")],
        input_text=json.dumps({"cwd": str(workspace), "sessionId": session,
            "toolName": "mcp__docs__update_document",
            "toolInput": {"uri": "doc://candidate-advice-canary", "content": "fixture"}}),
        environment=environment, timeout=8, check=False)
    if result.returncode:
        raise InstallError("installed risk advice adapter failed")
    _verify_installed_mcp_advice(_json_output(result))
    return {"status": "ready", "protocol": "advisory-v1", "execution_authority": "native_host",
            "human_ui_confirmed": False}


def _candidate_stable_hook_trust(receipt: dict[str, Any], artifact_tree_sha256: str) -> dict[str, Any] | None:
    """Validate the optional, explicitly prepared six-key native update."""
    if "stable_hook_trust" not in receipt:
        return None
    from codex_hook_trust import TrustError, validate_plan
    try:
        plan = validate_plan(receipt["stable_hook_trust"])
    except (TrustError, TypeError, KeyError) as error:
        raise InstallError("candidate stable Hook trust plan is invalid") from error
    if (plan["artifact_tree_sha256"] != artifact_tree_sha256
            or plan["config_file"] != str((default_codex_home() / "config.toml").resolve())):
        raise InstallError("candidate stable Hook trust plan belongs to another artifact or host")
    return json.loads(json.dumps(plan))


def _validated_candidate_receipt(
    receipt: dict[str, Any],
    *,
    prepared: PreparedArtifact,
    expected_live_state: dict[str, Any],
    codex: str,
    runner: Runner,
) -> dict[str, Any]:
    """Validate one exact, single-use candidate receipt before live mutation."""

    if (
        receipt.get("schema") != CANDIDATE_RECEIPT_SCHEMA
        or receipt.get("schema_version") != 1
        or receipt.get("status") != "verified"
    ):
        raise InstallError("candidate verification receipt is unsupported or not verified")
    supplied_digest = receipt.get("receipt_sha256")
    unsigned = dict(receipt)
    unsigned.pop("receipt_sha256", None)
    actual_digest = hashlib.sha256(_canonical_json_bytes(unsigned)).hexdigest()
    if supplied_digest != actual_digest:
        raise InstallError("candidate verification receipt digest differs")

    artifact = receipt.get("artifact")
    generation = prepared.descriptor.get("delivery_generation")
    if not isinstance(artifact, dict) or not isinstance(generation, dict):
        raise InstallError("candidate receipt has no sealed artifact generation")
    expected_artifact = {
        "path": str(prepared.marketplace.resolve()),
        "plugin_tree_sha256": prepared.plugin_tree_sha256,
        "runtime_tree_sha256": generation.get("runtime_tree_sha256"),
        "generation": generation.get("generation"),
        "plugin_version": generation.get("plugin_version"),
        "platform": generation.get("platform"),
    }
    if artifact != expected_artifact:
        raise InstallError("candidate receipt does not bind the prepared artifact")
    _candidate_stable_hook_trust(receipt, prepared.plugin_tree_sha256)

    if receipt.get("live_prestate") != expected_live_state:
        raise InstallError("candidate receipt does not bind the promotion prestate")
    expected_prestate_digest = hashlib.sha256(
        _canonical_json_bytes(expected_live_state)
    ).hexdigest()
    if receipt.get("live_prestate_sha256") != expected_prestate_digest:
        raise InstallError("candidate receipt promotion prestate digest differs")

    source = receipt.get("source")
    if not isinstance(source, dict):
        raise InstallError("candidate receipt source identity is missing")
    current_commit = run_command(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, timeout=15
    ).stdout.strip()
    current_tree = run_command(
        ["git", "rev-parse", "HEAD^{tree}"], cwd=ROOT, timeout=15
    ).stdout.strip()
    if source.get("commit") != current_commit or source.get("tree") != current_tree:
        raise InstallError("candidate source commit changed after verification")

    codex_receipt = receipt.get("codex")
    if not isinstance(codex_receipt, dict):
        raise InstallError("candidate Codex identity is missing")
    current_codex = _codex_command_identity(codex)
    version_result = runner([codex, "--version"], check=False, timeout=15)
    current_version = successful_version_identity(
        version_result.returncode, version_result.stdout
    )
    if (
        codex_receipt.get("executable") != current_codex["codex_command"]
        or codex_receipt.get("executable_sha256")
        != current_codex["codex_command_sha256"]
        or codex_receipt.get("version") != current_version
    ):
        raise InstallError("Codex executable identity changed after candidate verification")
    python_receipt = receipt.get("python")
    if not isinstance(python_receipt, dict):
        raise InstallError("candidate Python identity is missing")
    try:
        candidate_python = Path(str(python_receipt.get("executable"))).resolve(
            strict=True
        )
    except OSError as error:
        raise InstallError("candidate Python executable is unavailable") from error
    if (
        not candidate_python.is_file()
        or python_receipt.get("executable_sha256")
        != hashlib.sha256(candidate_python.read_bytes()).hexdigest()
    ):
        raise InstallError("candidate Python identity changed after verification")
    try:
        validate_python(python_receipt)
    except PythonEnvironmentError as error:
        raise InstallError(str(error)) from error

    verifications = receipt.get("verifications")
    if not isinstance(verifications, dict):
        raise InstallError("candidate verification matrix is missing")
    required_ready = (
        "artifact",
        "isolated_registry",
        "hooks",
        "preexecution_chain",
        "mcp",
        "doctor",
        "scheduler_entrypoint",
    )
    if any(
        not isinstance(verifications.get(name), dict)
        or verifications[name].get("status") != "ready"
        for name in required_ready
    ):
        raise InstallError("candidate verification matrix is incomplete")
    native = verifications["preexecution_chain"]
    if (native.get("transport") != "codex-cli-app-server"
        or native.get("native_tool") != "exec_command"
        or native.get("executor") != "unified_exec"
        or any(native.get(key) is not True for key in (
            "positive_executed", "outside_plan_write_executed", "risky_fixture_executed", "legacy_state_unchanged",
            "guidance_delivered", "risk_advice_delivered"))
        or native.get("artifact_generation") != receipt["artifact"]["generation"]
        or not re.fullmatch(r"[0-9a-f]{64}", str(native.get("loaded_module_generation", "")))
        or not re.fullmatch(r"[0-9a-f]{64}", str(native.get("proof_id", "")))
        or native.get("schema") != "sulde-advisory-native-proof-v1"
        or native.get("execution_authority") != "native_host"
        or native.get("human_ui_confirmed") is not False
        or not native.get("session_id")
        or not isinstance(native.get("pretool_run_ids"), list)
        or len(set(native["pretool_run_ids"])) != 3):
        raise InstallError("candidate lacks native PreToolUse execution evidence")
    native_ui = verifications.get("native_permission_ui")
    scheduler_host = verifications.get("scheduler_host")
    for label, observation in (
        ("native PermissionRequest UI", native_ui),
        ("candidate scheduler daemon", scheduler_host),
    ):
        if (
            not isinstance(observation, dict)
            or observation.get("status") != "unobserved"
            or not isinstance(observation.get("exit_code"), int)
            or observation.get("exit_code") == 0
        ):
            raise InstallError(f"{label} must be explicitly nonzero/unobserved")
    return receipt


def _smoke_promoted_candidate(
    installed_plugin: Path,
    kb_home: Path,
    *,
    codex: str,
    expected_tree_sha256: str,
    runner: Runner,
    installed_descriptor: dict[str, Any],
    installed_tree_sha256: str,
    candidate_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Run only post-switch checks that candidate isolation cannot prove.

    The expensive proposal/authority/doctor/scheduler matrix was already sealed
    against these exact bytes.  Promotion still proves Codex's installed cache,
    isolated advisory delivery, MCP routing, and live Hook discovery. These
    checks do not observe callbacks from the user's existing interactive session.
    """

    if installed_tree_sha256 != expected_tree_sha256:
        raise InstallError("promoted cache differs from the verified candidate")
    with tempfile.TemporaryDirectory(prefix="sulde-promoted-canary-") as name:
        root = Path(name)
        smoke_home = root / "kb"
        workspace = root / "workspace"
        smoke_home.mkdir()
        environment = {
            key: value
            for key, value in os.environ.items()
            if key
            in {
                "CODEX_HOME",
                "HOME",
                "LANG",
                "LC_ALL",
                "PATH",
                "SYSTEMROOT",
                "TEMP",
                "TMP",
                "TMPDIR",
                "TZ",
                "USERPROFILE",
            }
        }
        environment.update(
            {
                "SULDE_KB_HOME": str(smoke_home),
                "SULDE_HOST_PROVIDER": "codex",
                "SULDE_HOOK_OBSERVATION_SOURCE": "promotion_canary",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        promotion_boundary = _smoke_current_session_mcp_advice(
            installed_plugin,
            workspace=workspace,
            session="candidate-promotion-canary",
            environment=environment,
            runner=runner,
        )
        packaged_mcp = _mcp_initialize_smoke(
            [
                sys.executable,
                str(installed_plugin / "runtime/tools/kb-mcp/server.py"),
            ],
            environment=environment,
            runner=runner,
        )

    manifest_route = _codex_plugin_mcp_projection(
        codex,
        installed_plugin,
        declared_route=installed_descriptor["mcp_stdio_route"],
        runner=runner,
    )
    _verify_enabled_plugin(codex, runner)
    hook_trust = _codex_hook_trust_observation(Path(codex), cwd=ROOT)
    if hook_trust.get("status") != "ready":
        error = InstallError("promoted candidate Hooks are not live, unique, and trusted")
        error.hook_trust = hook_trust
        raise error
    return {
        "candidate_receipt_sha256": candidate_receipt["receipt_sha256"],
        "observation_source": "promotion_canary",
        "intent_context": True,
        "mcp_risk_advice": True,
        "promotion_preexecution_boundary": promotion_boundary,
        "mcp_initialize": {
            "packaged_server": packaged_mcp,
            "plugin_manifest": manifest_route,
            "stable_launcher": None,
        },
        "plugin_list_verified": True,
        "hook_trust": hook_trust,
        "host_readiness": {"status": "candidate_verified_then_live_canary"},
        "supervision_protocol": "advisory-v1",
        "human_ui_confirmed": False,
        "plugin_tree_sha256": installed_tree_sha256,
    }


def _codex_command_identity(codex: str) -> dict[str, str]:
    candidate = Path(codex).expanduser() if os.path.sep in codex else None
    resolved_name = str(candidate) if candidate is not None else shutil.which(codex)
    if not resolved_name:
        raise InstallError(f"Codex command cannot be resolved for recovery: {codex}")
    try:
        resolved = Path(resolved_name).resolve(strict=True)
    except OSError as error:
        raise InstallError(f"Codex command cannot be sealed for recovery: {codex}") from error
    if not resolved.is_file():
        raise InstallError(f"Codex command is not a regular file: {resolved}")
    return {
        "codex_command": str(resolved),
        "codex_command_sha256": hashlib.sha256(resolved.read_bytes()).hexdigest(),
    }


def _optional_tree_digest(path: Path | None, *, warm: bool = False) -> str | None:
    if path is None or not path.is_dir() or path.is_symlink():
        return None
    return warm_tree_state(path).tree_sha256 if warm else tree_digest(path)


def _file_sha256(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _generation_fence_state(kb_home: Path) -> dict[str, Any] | None:
    from generation_fence import read_fence

    return read_fence(kb_home)


def _generation_fence_path(kb_home: Path) -> Path:
    from generation_fence import fence_path

    return fence_path(kb_home)


def _write_generation_fence(
    kb_home: Path,
    *,
    from_generation: str | None,
    to_generation: str,
    transaction_id: str | None = None,
    transaction_descriptor_sha256: str | None = None,
) -> None:
    """Publish the in-switch fence UNDER THE FENCE LOCK (R3 followup 2).

    Holding the shared fence lock across the write makes the write and the
    scope re-check one critical section, mutually exclusive with run-side
    lease admission ([fence check + lease publication]).  The fence carries
    the transaction identity so recovery can match and clear it."""
    from generation_fence import write_fence

    if os.path.lexists(_generation_fence_path(kb_home)):
        raise InstallError("an unresolved generation fence already exists; explicit recovery is required")

    # The CALLER holds the fence lock (the write+recheck critical section in
    # _install_locked); acquiring it here again would self-deadlock.
    write_fence(
        kb_home,
        from_generation=from_generation,
        to_generation=to_generation,
        transaction_id=transaction_id,
        transaction_descriptor_sha256=transaction_descriptor_sha256,
    )


def _remove_generation_fence(kb_home: Path) -> bool:
    from generation_fence import clear_fence

    return clear_fence(kb_home)


def _bound_transaction_fence(kb_home: Path, transaction: Transaction) -> dict[str, Any] | None:
    """A legacy ID alone never proves the journal this fence was published for."""
    fence = _generation_fence_state(kb_home)
    if not isinstance(fence, dict):
        return None
    descriptor = transaction.descriptor
    if (fence.get("schema_version") != 1 or type(fence.get("schema_version")) is not int
            or fence.get("state") != "in-switch"
            or not re.fullmatch(r"[0-9a-f]{32}", str(fence.get("token") or ""))
            or fence.get("transaction_id") != transaction.transaction_id
            or fence.get("transaction_descriptor_sha256") != transaction.descriptor_sha256
            or fence.get("from_generation") != descriptor.get("old_generation")
            or fence.get("to_generation") != descriptor.get("new_generation")):
        return None
    return fence


def _clear_verified_generation_fence(kb_home: Path, expected: dict[str, Any] | None) -> bool:
    """CAS only after independent terminal verification; caller holds deployment lock."""
    if expected is None:
        if os.name == "nt":
            from generation_fence import fence_lock, sync_fence_absence
            with fence_lock(kb_home):
                sync_fence_absence(kb_home)
        return False
    from generation_fence import fence_lock
    with fence_lock(kb_home):
        if _generation_fence_state(kb_home) != expected:
            return False
        _failure_boundary("fence.before_clear")
        cleared = _remove_generation_fence(kb_home)
        _failure_boundary("fence.after_clear")
        return cleared


def _finish_verified_transaction_cleanup(
    kb_home: Path, transaction: Transaction, expected_fence: dict[str, Any] | None,
    *, detached: bool = False,
) -> bool:
    """Retain real active authority until the fence removal is durably complete."""
    try:
        cleared = _clear_verified_generation_fence(kb_home, expected_fence)
        if expected_fence is not None and not cleared:
            raise InstallError("verified transaction fence changed before cleanup")
        if not detached:
            transaction.clear_active()
        return cleared
    except Exception as error:
        raise InstallError(
            f"verified recovery cleanup incomplete; retained transaction={transaction.transaction_id}; "
            f"run --recover-only after resolving cleanup failure: {error}"
        ) from error


def _staged_target_generation(artifact: Path) -> str:
    """Target delivery generation of the staged artifact (version:runtime tree)."""
    return (
        f"{plugin_version()}:"
        f"{tree_digest(artifact / 'plugins' / 'sulde' / 'runtime')}"
    )


def _generation_switch_projection(new_generation: str) -> dict[str, Any]:
    """Project in-flight managed-run generations before a switch (R1-06).

    Scope is explicit and opt-in: ``SULDE_ACTIVE_LEASES_DIRS`` (``os.pathsep``
    separated) lists the managed-run lease directories this installation must
    respect.  Nothing here claims global workspace coverage.  Policy:
    ``observe`` (default) records the report in the transaction evidence;
    ``SULDE_GENERATION_SWITCH_POLICY=block`` fails the install while any
    scoped lease references an incompatible generation.  This complements the
    observe-only peer-session authority and the live-session bridges; it does
    not replace them and never terminates anything.
    """
    raw_dirs = os.environ.get("SULDE_ACTIVE_LEASES_DIRS") or ""
    policy = (os.environ.get("SULDE_GENERATION_SWITCH_POLICY") or "observe").strip()
    scopes: list[dict[str, Any]] = []
    compatible: bool | None = True
    for raw_dir in raw_dirs.split(os.pathsep):
        candidate_dir = raw_dir.strip()
        if not candidate_dir:
            continue
        leases_dir = Path(candidate_dir)
        # R2-04: a missing or unreadable scope cannot prove safety.  It is
        # UNKNOWN coverage — never compatible, and in block policy it refuses
        # the switch outright.
        if not leases_dir.is_dir():
            scopes.append(
                {
                    "leases_dir": candidate_dir,
                    "status": "missing",
                    "compatible": None,
                    "coverage": "unknown",
                }
            )
            compatible = None
            continue
        try:
            from generation_guard import assert_switch_allowed

            report = assert_switch_allowed(
                leases_dir,
                target_generation=new_generation,
                policy="observe",
            )
        except Exception as error:  # noqa: BLE001 - projection must not crash install
            scopes.append(
                {
                    "leases_dir": candidate_dir,
                    "status": "unavailable",
                    "error": str(error)[:200],
                    "compatible": None,
                    "coverage": "unknown",
                }
            )
            compatible = None
            continue
        scopes.append(
            {
                "leases_dir": candidate_dir,
                "status": "observed",
                "active_generations": report["active_generations"],
                "incompatible_active": report["incompatible_active"],
                "compatible": report["compatible"],
                "coverage": "observed",
            }
        )
        if compatible is True:
            compatible = report["compatible"]
    if not scopes:
        # No scopes declared at all: reference coverage is unknown.  Observe
        # continues but must display "unverified", never "safe".
        compatible = None
    if policy == "block" and compatible is not True:
        raise InstallError(
            "generation switch blocked by SULDE_GENERATION_SWITCH_POLICY: "
            "an active managed run references an incompatible generation, or "
            "reference coverage is not proven (missing/unreadable/undeclared "
            "lease scopes)"
        )
    return {
        "new_generation": new_generation,
        "policy": policy,
        "scope": "explicit-SULDE_ACTIVE_LEASES_DIRS",
        "coverage": (
            "declared-scopes-observed"
            if scopes and compatible is not None
            else "unknown"
        ),
        "compatible": compatible,
        "scopes": scopes,
    }


def _transaction_descriptor(
    *,
    transaction_id: str,
    artifact: Path,
    kb_home: Path,
    codex: str,
    platform: str,
    previous_marketplace: Path | None,
    previous_installation: tuple[str, Path] | None,
    sealed_generation: dict[str, Any],
    staged_tree_sha256: str,
    retirements: Sequence[CacheRetirement],
    actor_preflight: dict[str, Any],
) -> dict[str, Any]:
    generation_path = kb_home / DEPLOYMENT_GENERATION_NAME
    launcher_path = launcher_home(kb_home) / "bin" / ".sulde-launchers.json"
    previous_generation: object = None
    try:
        previous_generation = _read_json(generation_path).get("generation")
    except InstallError:
        pass
    old_installed_path = None
    if previous_installation is not None:
        candidate = _canonical_cache_path(previous_installation[0])
        if candidate.is_dir() and not candidate.is_symlink():
            old_installed_path = candidate
    command_identity = _codex_command_identity(codex)
    return {
        "transaction_id": transaction_id,
        "old_generation": previous_generation,
        "new_generation": sealed_generation["generation"],
        "artifact": {
            "path": str(artifact.resolve()),
            "plugin_tree_sha256": staged_tree_sha256,
            "platform": sealed_generation["platform"],
        },
        "runtime": {
            "artifact_runtime_path": str((artifact / "plugins" / "sulde" / "runtime").resolve()),
            "runtime_tree_sha256": sealed_generation["runtime_tree_sha256"],
        },
        "registry": {
            **command_identity,
            "old_marketplace": str(previous_marketplace.resolve())
            if previous_marketplace is not None
            else None,
            "old_marketplace_tree_sha256": _optional_tree_digest(previous_marketplace),
            "old_version": previous_installation[0] if previous_installation else None,
            "old_installed_path": str(old_installed_path.resolve())
            if old_installed_path is not None
            else None,
            "old_plugin_tree_sha256": _optional_tree_digest(old_installed_path, warm=True),
            "new_marketplace": str(artifact.resolve()),
            "new_version": plugin_version(),
        },
        "launcher": {
            "path": str(launcher_path.resolve()),
            "old_sha256": _file_sha256(launcher_path),
            "new_generation": sealed_generation["generation"],
        },
        "deployment": {
            "path": str(generation_path.resolve()),
            "old_sha256": _file_sha256(generation_path),
            "new_generation": sealed_generation["generation"],
        },
        "installed_tree": {
            "path_authority": "canonical-cache-root-readback",
            "plugin_tree_sha256": staged_tree_sha256,
            "peer_session_authority": "observe-only-no-termination",
        },
        "expected_postconditions": {
            "provider": "codex",
            "platform": platform,
            "generation": sealed_generation["generation"],
            "runtime_tree_sha256": sealed_generation["runtime_tree_sha256"],
            "plugin_tree_sha256": staged_tree_sha256,
            "artifact": str(artifact.resolve()),
            "deployment": str(generation_path.resolve()),
            "launcher": str(launcher_path.resolve()),
            "retirements": _retirement_descriptors(retirements),
            "scheduler": {
                "owner": str((kb_home / RUNTIME_OWNER_NAME).resolve()),
                "runner": str((kb_home / "bin" / "sulde-scheduled-run").resolve()),
                "launchagents_dir": str(_launchagents_dir()),
                "old_loaded_labels": list(
                    actor_preflight.get("loaded_labels_before") or []
                ),
                "desired_labels": list(
                    actor_preflight.get("desired_labels") or []
                ),
            },
        },
    }


def _snapshot_targets(
    *,
    kb_home: Path,
    previous_install_paths: tuple[Path, ...],
    legacy_tree_paths: tuple[Path, ...],
    retirements: Sequence[CacheRetirement] = (),
    scheduler_labels: Sequence[str] = (),
    candidate_install_path: Path | None = None,
) -> tuple[Path, ...]:
    launchers = tuple(launcher_home(kb_home) / "bin" / name for name in LAUNCHER_NAMES)
    caches = (*previous_install_paths, *legacy_tree_paths)
    # A same-version update already snapshots this cache as its previous tree.
    candidate = () if candidate_install_path is None or candidate_install_path in caches else (candidate_install_path,)
    return (
        *caches,
        *candidate,
        *(plan.target for plan in retirements),
        *(plan.record for plan in retirements),
        *launchers,
        default_codex_home() / "AGENTS.md",
        kb_home / DEPLOYMENT_GENERATION_NAME,
        *_scheduler_snapshot_targets(kb_home, scheduler_labels),
    )


def _verify_old_registry(
    descriptor: dict[str, Any],
    *,
    runner: Runner,
) -> bool:
    registry = descriptor["registry"]
    codex = str(registry["codex_command"])
    marketplace = current_marketplace_root(codex, runner)
    installation = current_plugin_installation(codex, runner)
    old_marketplace = registry.get("old_marketplace")
    old_version = registry.get("old_version")
    if old_marketplace is None:
        return old_version is None and marketplace is None and installation is None
    if not isinstance(old_marketplace, str):
        return False
    if marketplace is None or marketplace.resolve() != Path(old_marketplace).resolve():
        return False
    old_marketplace_digest = registry.get("old_marketplace_tree_sha256")
    if not isinstance(old_marketplace_digest, str):
        return False
    try:
        if tree_digest(Path(old_marketplace)) != old_marketplace_digest:
            return False
    except InstallError:
        return False
    if old_version is None:
        return installation is None
    if not isinstance(old_version, str):
        return False
    if installation is None or installation[0] != old_version:
        return False
    old_path = registry.get("old_installed_path")
    old_digest = registry.get("old_plugin_tree_sha256")
    canonical = _canonical_cache_path(old_version)
    if isinstance(old_path, str) and canonical.resolve() != Path(old_path).resolve():
        return False
    if isinstance(old_digest, str):
        try:
            if warm_tree_state(canonical).tree_sha256 != old_digest:
                return False
        except InstallError:
            return False
    return True


def _verify_new_postconditions(
    descriptor: dict[str, Any],
    *,
    runner: Runner,
) -> Path:
    registry = descriptor["registry"]
    expected = descriptor["expected_postconditions"]
    codex = str(registry["codex_command"])
    plugin_config.verify(expected.get("plugin_configuration"), codex=codex, cwd=ROOT)
    marketplace = current_marketplace_root(codex, runner)
    installation = current_plugin_installation(codex, runner)
    if marketplace is None or marketplace.resolve() != Path(expected["artifact"]).resolve():
        raise InstallError("recovery postcondition registry marketplace differs")
    if installation is None or installation[0] != registry["new_version"]:
        raise InstallError("recovery postcondition registry installation differs")
    installed_path = _canonical_cache_path(str(registry["new_version"]))
    if not installed_path.is_dir() or installed_path.is_symlink():
        raise InstallError("recovery canonical cache installation is unavailable")
    installed_path = installed_path.resolve()
    if tree_digest(installed_path) != expected["plugin_tree_sha256"]:
        raise InstallError("recovery postcondition installed tree differs")
    if expected.get("hook_trust") is not None:
        from codex_hook_trust import verify as verify_hook_trust
        verify_hook_trust(expected["hook_trust"], codex=codex, cwd=ROOT, plugin_root=_native_hook_root(installed_path))
    from fixed_codex_hooks import verify as verify_fixed
    verify_fixed(expected.get("fixed_hook_package"), codex=codex, cwd=ROOT)
    sealed = _delivery_generation(installed_path, expected_version=str(registry["new_version"]))
    if (
        sealed.get("generation") != expected["generation"]
        or sealed.get("runtime_tree_sha256") != expected["runtime_tree_sha256"]
        or sealed.get("provider") != expected["provider"]
        or sealed.get("platform") != expected["platform"]
    ):
        raise InstallError("recovery postcondition installed generation differs")
    deployment = _read_json(Path(expected["deployment"]))
    expected_entry = expected.get("stable_hook_entry")
    if expected_entry is not None:
        from codex_hook_entry import verify
        if (deployment.get("stable_hook_entry") != expected_entry
                or verify(Path(expected["launcher"]).parent.parent,
                          expected=expected_entry["descriptor"]).get("healthy") is not True):
            raise InstallError("recovery postcondition stable Hook entry differs")
        if expected_entry.get("lineage_origin") in {"maintenance-window", "atomic-cache-handoff"}:
            proof = {"transaction_id": descriptor["transaction_id"],
                     "descriptor_sha256": hashlib.sha256(
                         (json.dumps(descriptor, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()}
            if deployment.get("maintenance_origin_transaction") != proof:
                raise InstallError("recovery postcondition maintenance transaction identity differs")
    launcher = _read_json(Path(expected["launcher"]))
    runtime = str((installed_path / "runtime").resolve())
    if (
        deployment.get("schema") != "sulde-installed-deployment-generation-v1"
        or type(deployment.get("schema_version")) is not int
        or deployment.get("schema_version") != 1
        or deployment.get("provider") != expected["provider"]
        or deployment.get("platform") != expected["platform"]
        or deployment.get("generation") != expected["generation"]
        or deployment.get("runtime_tree_sha256") != expected["runtime_tree_sha256"]
        or deployment.get("plugin_tree_sha256") != expected["plugin_tree_sha256"]
        or deployment.get("runtime_root") != runtime
        or deployment.get("installed_plugin") != str(installed_path.resolve())
        or deployment.get("status") != "generation_verified"
        or deployment.get("operational_ready") is not True
    ):
        raise InstallError("recovery postcondition deployment descriptor differs")
    native_authority = _installed_native_runtime_authority(
        installed_path,
        sealed,
        registry_codex=codex,
        runner=runner,
    )
    _verify_recomputed_native_runtime_authority(deployment, native_authority)
    _installed_native_authority_load_smoke(
        installed_path,
        Path(expected["deployment"]).parent,
        sealed,
        native_authority,
        runner=runner,
    )
    if (
        launcher.get("schema") != "sulde-launcher-install-v1"
        or type(launcher.get("schema_version")) is not int
        or launcher.get("schema_version") != 1
        or launcher.get("provider") != expected["provider"]
        or launcher.get("platform") != expected["platform"]
        or launcher.get("generation") != expected["generation"]
        or launcher.get("runtime_tree_sha256") != expected["runtime_tree_sha256"]
        or launcher.get("source_root") != runtime
    ):
        raise InstallError("recovery postcondition launcher descriptor differs")
    scheduler_expected = expected.get("scheduler")
    if not isinstance(scheduler_expected, dict):
        raise InstallError("recovery postcondition scheduler identity is missing")
    if "windows_scheduler_flow" in expected:
        import windows_scheduler_install as windows
        windows.verify_final(descriptor, transport=windows.transport_for(runner))
    projection = _scheduler_generation_projection(
        Path(expected["deployment"]).parent,
        deployment,
        runner,
    )
    owner = projection.get("owner")
    if (
        not projection.get("healthy")
        or not isinstance(owner, dict)
        or owner.get("installation_status") != "generation_verified"
        or owner.get("operational_ready") is not True
        or projection.get("loaded_labels")
        != scheduler_expected.get("desired_labels")
    ):
        raise InstallError("recovery postcondition scheduler generation differs")
    _verify_retirement_descriptors(expected.get("retirements", []))
    return installed_path


def _recover_transaction(
    transaction: Transaction,
    *,
    codex: str,
    runner: Runner,
    detached: bool = False,
) -> dict[str, Any]:
    """Verify/recover generation facts; the caller then durably cleans the fence
    before releasing active authority with _finish_verified_transaction_cleanup.
    """
    descriptor = transaction.descriptor
    plugin_config.verify_prestate(transaction)
    supplied_identity = _codex_command_identity(codex)
    registry = descriptor["registry"]
    if any(registry.get(key) != value for key, value in supplied_identity.items()):
        raise InstallError(
            "recovery caller does not match the sealed Codex command identity"
        )
    stage = transaction.stage
    windows_flow = descriptor["expected_postconditions"].get("windows_scheduler_flow")
    if windows_flow is not None:
        import windows_scheduler_install as windows
        windows_transport = windows.transport_for(runner)
    if detached and stage not in {"committed", "rolled_back", "cleanup_complete"}:
        raise InstallError("a detached fence journal is not terminal; recovery authority remains unresolved")
    if stage in {"postconditions_verified", "committed", "cleanup_complete"}:
        installed_path = _verify_new_postconditions(descriptor, runner=runner)
        if stage == "postconditions_verified":
            transaction.append("committed")
        # Independent journal and postcondition readback precedes active cleanup.
        readback = (load_transaction(transaction.recovery_root, transaction.transaction_id,
                                    expected_descriptor_sha256=transaction.descriptor_sha256)
                    if detached else load_active_transaction(transaction.recovery_root))
        if readback is None or readback.stage not in {"committed", "cleanup_complete"}:
            raise InstallError("committed recovery journal did not read back independently")
        _verify_new_postconditions(readback.descriptor, runner=runner)
        from current_host_migration import recovery_reload
        recovery_reload(readback, cwd=ROOT)
        return {
            "status": "recovered_new_generation",
            "operational_status": "scheduler_ready_live_host_unverified",
            "operational_ready": False,
            "generation": descriptor["new_generation"],
            "installed_path": str(installed_path),
            "transaction_id": transaction.transaction_id,
            "recovery_evidence": str(transaction.transaction_root),
        }
    # Trust has its own per-key compensation. It is deliberately excluded from
    # filesystem snapshots so concurrent unrelated user settings survive.
    from codex_hook_trust import restore as restore_hook_trust, verify_previous as verify_old_hook_trust
    old_trust_plan = descriptor["expected_postconditions"].get("hook_trust")
    from fixed_codex_hooks import restore as restore_fixed
    if stage in {"rolled_back"}:
        # Terminal replay is observational; a later user re-trust is not ours
        # to undo, even if it happens to equal this transaction's desired value.
        if old_trust_plan is not None:
            verify_old_hook_trust(old_trust_plan, codex=codex, cwd=ROOT)
        restore_fixed(transaction, codex=codex, cwd=ROOT, readonly=True)
        plugin_config.verify(descriptor["expected_postconditions"].get("plugin_configuration"),
                             codex=codex, cwd=ROOT)
        if not transaction.verify_restored_snapshot() or not _verify_old_registry(
            descriptor, runner=runner
        ):
            raise InstallError("rolled-back transaction no longer matches old generation")
        if windows_flow is not None:
            windows.verify_final(descriptor, transport=windows_transport, restored=True)
    else:
        restore_hook_trust(transaction, codex=codex, cwd=ROOT)
        restore_fixed(transaction, codex=codex, cwd=ROOT)
        if stage != "rollback_started":
            transaction.append("rollback_started")
        if windows_flow is not None:
            scheduler_rollback = windows.restore_before_files(transaction, transport=windows_transport,
                verify_old_state=lambda: transaction.verify_restored_snapshot() and _verify_old_registry(descriptor, runner=runner))
            if scheduler_rollback["files_untouched"]:
                # Before verified quiescence no registry/runtime writes may
                # occur. Do not overwrite later user edits with a snapshot.
                if not transaction.verify_restored_snapshot() or not _verify_old_registry(descriptor, runner=runner):
                    raise InstallError("Windows pre-switch rollback found unexpected file or registry changes")
                transaction.append("rolled_back")
                windows.verify_final(descriptor, transport=windows_transport, restored=True)
                return {"status": "recovered_old_generation", "operational_status": "degraded",
                        "operational_ready": False, "generation": descriptor["old_generation"],
                        "transaction_id": transaction.transaction_id,
                        "recovery_evidence": str(transaction.transaction_root)}
        gap_free = _gap_free_transaction(descriptor)
        cache_restored = not gap_free and bool(transaction.in_place_caches())
        if cache_restored:
            # Native inventory alone still names an emptied cache. Restore its
            # sealed bytes before deciding whether the registry needs repair;
            # plugin add would otherwise collide with the same held directory.
            _remove_transaction_aliases(descriptor)
            transaction.restore_snapshot()
        if gap_free:
            _retain_failed_candidate_path(descriptor)
            # Restore identities while aliases are still valid, before the
            # official CLI sees the old version as its selected cache entry.
            _restore_preexisting_retirement_aliases(descriptor, gap_free=True)
            rows = descriptor["expected_postconditions"].get("retirements", [])
            for row in rows:
                alias = Path(row["alias"])
                if not row["alias_preexisting"]:
                    if alias.is_symlink():
                        if alias.resolve() != Path(row["target"]).resolve():
                            raise InstallError("atomic rollback alias identity drifted")
                    elif warm_tree_state(alias).tree_sha256 != row["prestate_tree_sha256"]:
                        raise InstallError("atomic rollback directory identity drifted")
            transaction.restore_snapshot(
                atomic_directories=[Path(row["alias"]) for row in rows if not row["alias_preexisting"]]
                    + [Path(row["target"]) for row in rows],
                staging_parent=default_codex_home() / "plugins")
        registry_repaired = False
        if not _verify_old_registry(descriptor, runner=runner):
            registry_repaired = True
            sealed_codex = str(registry["codex_command"])
            _registry_detach_for_transaction(descriptor, codex=sealed_codex, runner=runner)
            old_marketplace, old_version = registry.get("old_marketplace"), registry.get("old_version")
            if isinstance(old_marketplace, str):
                old_marketplace_digest = registry.get("old_marketplace_tree_sha256")
                if not isinstance(old_marketplace_digest, str) or tree_digest(Path(old_marketplace)) != old_marketplace_digest:
                    raise InstallError("sealed old marketplace bytes drifted before registry recovery")
                if gap_free:
                    _registry_add_marketplace(sealed_codex, Path(old_marketplace), runner)
                else:
                    _restore_registry(sealed_codex, Path(old_marketplace), str(old_version) if old_version is not None else None, runner)
        if not gap_free and (not cache_restored or registry_repaired):
            _remove_transaction_aliases(descriptor)
            transaction.restore_snapshot()
        if windows_flow is None:
            _restore_scheduler_process_state(descriptor, runner=runner)
        if not gap_free:
            _restore_preexisting_retirement_aliases(descriptor)
        if not _verify_old_registry(descriptor, runner=runner):
            raise InstallError("old registry generation did not verify after recovery")
        if old_trust_plan is not None:
            verify_old_hook_trust(old_trust_plan, codex=codex, cwd=ROOT)
        plugin_config.verify(descriptor["expected_postconditions"].get("plugin_configuration"),
                             codex=codex, cwd=ROOT)
        if windows_flow is not None:
            if not transaction.verify_restored_snapshot():
                raise InstallError("Windows scheduler cannot resume before old files verify")
            windows.restore_after_files(transaction, transport=windows_transport)
        transaction.append("rolled_back")
        readback = load_active_transaction(transaction.recovery_root)
        if (
            readback is None
            or readback.stage != "rolled_back"
            or not readback.verify_restored_snapshot()
            or not _verify_old_registry(readback.descriptor, runner=runner)
        ):
            raise InstallError("rolled-back recovery authority did not read back independently")
        if old_trust_plan is not None:
            verify_old_hook_trust(readback.descriptor["expected_postconditions"]["hook_trust"],
                codex=codex, cwd=ROOT)
        restore_fixed(readback, codex=codex, cwd=ROOT, readonly=True)
        if windows_flow is not None:
            windows.verify_final(readback.descriptor, transport=windows_transport, restored=True)
    from current_host_migration import recovery_reload
    recovery_reload(transaction, cwd=ROOT)
    return {
        "status": "recovered_old_generation",
        "operational_status": "degraded",
        "operational_ready": False,
        "generation": descriptor.get("old_generation"),
        "transaction_id": transaction.transaction_id,
        "recovery_evidence": str(transaction.transaction_root),
    }


def _prepare_locked_descriptor(
    *,
    artifact: Path,
    kb_home: Path,
    codex: str,
    platform: str,
    artifact_prepared: bool,
    prepared_artifact: PreparedArtifact | None,
    candidate_evidence: PreparedArtifact | None,
    candidate_receipt: dict[str, Any] | None,
    expected_live_state: dict[str, Any] | None,
    previous_marketplace: Path | None,
    previous_installation: Any,
    previous_snapshots: list[tuple[Path, Path]],
    legacy_sources: Any,
    legacy_prestate_snapshots: list[tuple[Path, Path]],
    previous_snapshot_root: Path,
    actor_preflight: dict[str, Any],
    runner: Runner,
    bridge_migration_policy: str = bridge_migration.DEFAULT_BRIDGE_MIGRATION_POLICY,
    task_dispatch: str = "auto",
) -> dict[str, Any]:
    if not artifact_prepared:
        prepared_artifact = _stage_artifact(
            artifact,
            platform=platform,
            runner=runner,
            task_dispatch=task_dispatch,
        )
    artifact_plugin = artifact / "plugins" / "sulde"
    if (
        prepared_artifact is not None
        and prepared_artifact.marketplace.resolve() != artifact.resolve()
    ):
        raise InstallError("prepared artifact evidence belongs to another marketplace")
    if prepared_artifact is None:
        artifact_descriptor = validate_plugin_root(
            artifact_plugin,
            expected_version=plugin_version(),
        )
        staged_tree_sha256 = tree_digest(artifact_plugin)
    else:
        artifact_descriptor = prepared_artifact.descriptor
        staged_tree_sha256 = prepared_artifact.plugin_tree_sha256
    sealed_generation = artifact_descriptor["delivery_generation"]
    if candidate_receipt is not None:
        receipt_evidence = candidate_evidence or prepared_artifact
        if receipt_evidence is None or expected_live_state is None:
            raise InstallError(
                "candidate promotion requires prepared artifact and live prestate"
            )
        _validated_candidate_receipt(
            candidate_receipt,
            prepared=receipt_evidence,
            expected_live_state=expected_live_state,
            codex=codex,
            runner=runner,
        )
    legacy_prestate = {
        path.expanduser(): snapshot for path, snapshot in legacy_prestate_snapshots
    }
    retirement_inputs: list[tuple[Path, Path]] = list(previous_snapshots)
    for legacy in legacy_sources:
        if legacy.mode == "existing_cache":
            retirement_inputs.append(
                (legacy.target, legacy_prestate[legacy.target.expanduser()])
            )
        elif legacy.mode == "controlled_retired_alias":
            # Retired targets live outside native cache pruning. They are
            # never normalized in place; changed bridges get a private copy
            # and the existing journal still captures every rollback target.
            retirement_inputs.append((legacy.target, legacy.source))
        elif platform == "windows" and legacy.mode == "persistent_artifact_recovery":
            # Retained-directory publication restores the captured live
            # snapshot, not a reconstructed artifact. Do not enter that
            # profile with two different byte authorities and fail later
            # after native registry/launcher mutations.
            observed = legacy_prestate[legacy.target.expanduser()]
            if warm_tree_state(observed) != warm_tree_state(legacy.source):
                raise InstallError(
                    f"Windows retained cache requires reconstruction before switching: {legacy.target}"
                )
            retirement_inputs.append((legacy.target, legacy.source))
        else:
            retirement_inputs.append((legacy.target, legacy.source))
    retirements = _prepare_cache_retirements(
        retirement_inputs,
        current_install=artifact_plugin,
        preparation_root=previous_snapshot_root / "normalized-retirements",
        retain_directories=platform == "windows",
        bridge_migration_policy=bridge_migration_policy,
    )
    descriptor = _transaction_descriptor(
        transaction_id=uuid.uuid4().hex,
        artifact=artifact,
        kb_home=kb_home,
        codex=codex,
        platform=platform,
        previous_marketplace=previous_marketplace,
        previous_installation=previous_installation,
        sealed_generation=sealed_generation,
        staged_tree_sha256=staged_tree_sha256,
        retirements=retirements,
        actor_preflight=actor_preflight,
    )
    if platform == "windows":
        _prepare_windows_scheduler(descriptor, artifact_plugin=artifact_plugin, kb_home=kb_home,
            codex=codex, runner=runner, actor_preflight=actor_preflight)
    return {
        "prepared_artifact": prepared_artifact,
        "artifact_plugin": artifact_plugin,
        "artifact_descriptor": artifact_descriptor,
        "staged_tree_sha256": staged_tree_sha256,
        "sealed_generation": sealed_generation,
        "retirements": retirements,
        "descriptor": descriptor,
    }


def _begin_locked_install_transaction(
    state: dict[str, Any],
    *,
    artifact_plugin: Path,
    kb_home: Path,
    codex: str,
    platform: str,
    descriptor: dict[str, Any],
    stable_migration: dict[str, Any],
    candidate_receipt: dict[str, Any] | None,
    staged_tree_sha256: str,
    previous_installation: Any,
    previous_install_paths: Any,
    legacy_tree_paths: Any,
    retirements: tuple[CacheRetirement, ...],
    actor_preflight: dict[str, Any],
    runner: Runner,
) -> dict[str, Any]:
    stable_entry: dict[str, Any] | None = None
    stable_interpreter: Path | None = None
    prepared_entry: Any = None
    if stable_migration.get("lineage_origin") in {"fresh-cache-root", "maintenance-window", "atomic-cache-handoff"}:
        from codex_hook_entry import MIGRATED_LINEAGE_ORIGINS, describe
        from launcher_contract import runtime_interpreter
        stable_interpreter = runtime_interpreter(kb_home).absolute()
        stable_entry = {"descriptor": describe(artifact_plugin, launcher_home(kb_home), interpreter=stable_interpreter),
                        "lineage_origin": stable_migration["lineage_origin"], "coverage": "cache-paths-only"}
        if stable_migration["lineage_origin"] in MIGRATED_LINEAGE_ORIGINS:
            stable_entry["maintenance_origin"] = stable_migration["maintenance_origin"]
        descriptor["expected_postconditions"]["stable_hook_entry"] = stable_entry
    if stable_migration.get("lineage_origin") == "atomic-cache-handoff":
        descriptor["expected_postconditions"].update(cache_handoff="atomic-v1", retained_outputs=_retained_output_identities(retirements))
    if candidate_receipt is not None and "stable_hook_trust" in candidate_receipt:
        plan = _candidate_stable_hook_trust(candidate_receipt, staged_tree_sha256)
        fixed = hook_package.read_binding(artifact_plugin)
        if fixed is None and stable_migration.get("status") != "stable_update":
            raise InstallError("bundled Hook trust update requires an established stable installation")
        if plan.get("plugin_id", PLUGIN_SELECTOR) != (hook_package.SELECTOR if fixed else PLUGIN_SELECTOR):
            raise InstallError("candidate trust plan selects a different Hook package")
        descriptor["expected_postconditions"]["hook_trust"] = plan
    from fixed_codex_hooks import prepare as prepare_fixed
    fixed_plan = prepare_fixed(codex=codex, content=artifact_plugin,
                               codex_home=default_codex_home(), cwd=ROOT)
    if fixed_plan is not None:
        descriptor["expected_postconditions"]["fixed_hook_package"] = fixed_plan
    config_plan, config_snapshot = plugin_config.prepare(
        codex=codex, codex_home=default_codex_home(), cwd=ROOT)
    descriptor["expected_postconditions"]["plugin_configuration"] = config_plan
    reuse_registration = platform == "windows" and previous_installation is not None and previous_installation[0] == plugin_version()
    if reuse_registration:
        _exact_windows_registration(descriptor, runner=runner)
        descriptor["expected_postconditions"]["registry_update"] = "reuse-exact-v1"
    transaction = begin_transaction(
        kb_home / INSTALL_RECOVERY_NAME,
        descriptor,
        snapshot_paths=_snapshot_targets(
            kb_home=kb_home,
            previous_install_paths=previous_install_paths,
            legacy_tree_paths=legacy_tree_paths,
            retirements=retirements,
            scheduler_labels=tuple(str(value) for value in actor_preflight.get("desired_labels", [])),
            # Non-atomic rollback removes/restores only this transaction's
            # content cache, never native plugin remove (which clears user
            # settings). Atomic handoff retains its separately sealed alias.
            candidate_install_path=(None if _gap_free_transaction(descriptor)
                                    else _canonical_cache_path(plugin_version())),
        ),
        failpoint=_failure_boundary,
    )
    state["transaction"] = transaction
    plugin_config.retain_prestate(transaction, config_snapshot)
    transaction.append("prepared")
    if platform == "windows":
        import windows_scheduler_install as windows
        windows.advance(transaction, "quiesce", transport=windows.transport_for(runner),
                        failpoint=_failure_boundary)
    if stable_entry is not None:
        from codex_hook_entry import prepare, publish, verify
        prepared_entry = prepare(artifact_plugin, launcher_home(kb_home),
                                 interpreter=stable_interpreter)
        if prepared_entry != stable_entry["descriptor"]:
            raise InstallError("stable Hook bundle drifted after transaction sealing")
    return {
        "transaction": transaction,
        "stable_entry": stable_entry,
        "prepared_entry": prepared_entry,
        "fixed_plan": fixed_plan,
        "config_plan": config_plan,
        "reuse_registration": reuse_registration,
    }


def _publish_generation_fence_and_recheck(
    state: dict[str, Any],
    *,
    kb_home: Path,
    transaction: Transaction,
    descriptor: dict[str, Any],
    sealed_generation: dict[str, Any],
    generation_switch_gate: dict[str, Any] | None,
) -> dict[str, Any]:
    # Fence publication and the final lease recheck remain one critical
    # section, excluding admission until both have completed.
    from generation_fence import fence_lock

    previous_generation = None
    try:
        deployment = _read_json(kb_home / DEPLOYMENT_GENERATION_NAME)
        previous_generation = deployment.get("generation")
    except InstallError:
        previous_generation = None
    with fence_lock(kb_home):
        # R3 closeout A2: only a BLOCK-policy switch publishes the
        # admission fence.  Observe records the re-check evidence and
        # never creates a blocking marker, so ordinary old-generation
        # admission is not obstructed by an observe-mode install.
        block_policy = (
            generation_switch_gate is not None
            and generation_switch_gate.get("policy") == "block"
        )
        if block_policy:
            _write_generation_fence(
                kb_home,
                from_generation=(
                    str(previous_generation)
                    if previous_generation is not None
                    else None
                ),
                to_generation=str(sealed_generation["generation"]),
                transaction_id=str(descriptor["transaction_id"]),
                transaction_descriptor_sha256=transaction.descriptor_sha256,
            )
            published_fence = _bound_transaction_fence(kb_home, transaction)
            state["published_fence"] = published_fence
            if published_fence is None:
                raise InstallError("new generation fence did not bind its durable transaction")
            _failure_boundary("fence.after_publish")
        generation_switch_recheck = _generation_switch_projection(
            str(sealed_generation["generation"])
        )
        fence_state = None
        fence_file = _generation_fence_path(kb_home)
        if fence_file.is_file():
            try:
                fence_state = json.loads(
                    fence_file.read_text(encoding="utf-8")
                ).get("state")
            except (OSError, UnicodeError, json.JSONDecodeError):
                fence_state = "damaged"
    generation_switch_recheck["fence_state_at_recheck"] = fence_state
    generation_switch_recheck["fence_transaction_id"] = str(
        descriptor["transaction_id"]
    )
    if (
        generation_switch_recheck.get("policy") == "block"
        and generation_switch_recheck.get("compatible") is not True
    ):
        raise InstallError(
            "generation switch blocked at re-check before the first "
            "production mutation: a new incompatible managed run "
            "appeared or coverage became unproven"
        )
    return generation_switch_recheck


def _execute_locked_registry_and_smoke(
    state: dict[str, Any],
    *,
    artifact: Path,
    kb_home: Path,
    codex: str,
    platform: str,
    transaction: Transaction,
    descriptor: dict[str, Any],
    retirements: tuple[CacheRetirement, ...],
    stable_migration: dict[str, Any],
    stable_entry: dict[str, Any] | None,
    prepared_entry: Any,
    reuse_registration: bool,
    fixed_plan: Any,
    config_plan: Any,
    staged_tree_sha256: str,
    candidate_receipt: dict[str, Any] | None,
    runner: Runner,
    finish_phase: Any,
    task_dispatch: str = "auto",
) -> dict[str, Any]:
    if stable_entry is not None:
        from codex_hook_entry import publish, verify
    _failure_boundary("normalization.before_publish")
    _publish_retirement_targets(retirements)
    _failure_boundary("normalization.after_publish")
    _recheck_stable_entry_before_prune(stable_migration, codex, runner)
    if stable_entry is not None:
        _failure_boundary("hook_entry.before_publish")
        publish(launcher_home(kb_home), prepared_entry)
        if verify(launcher_home(kb_home), expected=prepared_entry).get("healthy") is not True:
            raise InstallError("stable Hook entry did not verify before registry mutation")
        _failure_boundary("hook_entry.after_publish")
    transaction.append("registry_remove_started")
    _failure_boundary("registry.before_remove")
    if _gap_free_transaction(descriptor):
        _publish_retirement_aliases(retirements, gap_free=True)
        _verify_retirement_descriptors(descriptor["expected_postconditions"]["retirements"])
    if not reuse_registration:
        _registry_detach_for_transaction(descriptor, codex=codex, runner=runner)
    _failure_boundary("registry.after_remove")
    state["switched"] = True
    transaction.append("registry_removed")
    transaction.append("registry_add_started")
    _failure_boundary("registry.before_add")
    if reuse_registration:
        # Recheck after failure hooks/callbacks and any external state
        # changes. A mismatch is not permission to fall back to remove/add.
        installed_path = _exact_windows_registration(descriptor, runner=runner)
    else:
        installed_path = _registry_add(
            codex,
            artifact,
            runner,
            expected_version=plugin_version(),
            transaction=transaction,
            fixed_plan=fixed_plan,
        )
    _failure_boundary("registry.after_add")
    transaction.append("registry_added")
    configuration_continuity = plugin_config.verify(config_plan, codex=codex, cwd=ROOT)
    if not installed_path.is_dir():
        raise InstallError(f"Codex installed path does not exist: {installed_path}")
    installed_descriptor = validate_plugin_root(
        installed_path,
        expected_version=plugin_version(),
    )
    installed_tree_sha256 = tree_digest(installed_path)
    if installed_tree_sha256 != staged_tree_sha256:
        raise InstallError("Codex cache content does not match the staged plugin artifact")
    artifact_capabilities = installed_descriptor["host_capability_contract"]
    finish_phase("registry_switch_and_readback")
    transaction.append("launcher_publish_started")
    _failure_boundary("launcher.before_publish")
    launcher_evidence = _install_launchers(
        installed_path,
        kb_home,
        runner,
        platform=platform,
    )
    _failure_boundary("launcher.after_publish")
    transaction.append("launcher_published")
    sealed_generation = installed_descriptor["delivery_generation"]
    if (
        launcher_evidence.get("generation") != sealed_generation["generation"]
        or launcher_evidence.get("runtime_tree_sha256")
        != sealed_generation["runtime_tree_sha256"]
    ):
        raise InstallError(
            "stable launcher is not bound to the installed delivery generation"
        )
    codex_dispatch = bool(installed_descriptor.get("task_dispatch_skills_enabled", True))
    global_rules_evidence = _install_global_rules(
        installed_path,
        kb_home,
        runner,
        codex_dispatch=codex_dispatch,
        task_dispatch=task_dispatch,
    )
    if transaction.descriptor["expected_postconditions"].get("hook_trust") is not None:
        from codex_hook_trust import apply as apply_hook_trust
        apply_hook_trust(transaction, codex=codex, cwd=ROOT, plugin_root=_native_hook_root(installed_path))
    if candidate_receipt is None:
        smoke = _smoke_installed(
            installed_path,
            kb_home,
            codex=codex,
            expected_tree_sha256=staged_tree_sha256,
            runner=runner,
            installed_descriptor=installed_descriptor,
            installed_tree_sha256=installed_tree_sha256,
            task_dispatch=task_dispatch,
        )
    else:
        smoke = _smoke_promoted_candidate(
            installed_path,
            kb_home,
            codex=codex,
            expected_tree_sha256=staged_tree_sha256,
            runner=runner,
            installed_descriptor=installed_descriptor,
            installed_tree_sha256=installed_tree_sha256,
            candidate_receipt=candidate_receipt,
        )
    _failure_boundary("bridge.before_publish")
    _publish_retirement_aliases(retirements, transaction=transaction)
    _failure_boundary("bridge.after_publish")
    return {
        "installed_path": installed_path,
        "installed_descriptor": installed_descriptor,
        "installed_tree_sha256": installed_tree_sha256,
        "artifact_capabilities": artifact_capabilities,
        "configuration_continuity": configuration_continuity,
        "launcher_evidence": launcher_evidence,
        "sealed_generation": sealed_generation,
        "global_rules_evidence": global_rules_evidence,
        "smoke": smoke,
    }


def _publish_deployment_and_scheduler(
    *,
    artifact: Path,
    installed_path: Path,
    kb_home: Path,
    codex: str,
    platform: str,
    transaction: Transaction,
    previous_snapshots: list[tuple[Path, Path]],
    retirements: tuple[CacheRetirement, ...],
    staged_tree_sha256: str,
    launcher_evidence: dict[str, Any],
    stable_entry: dict[str, Any] | None,
    sealed_generation: dict[str, Any],
    smoke: dict[str, Any],
    deployment_lock_token: str,
    runner: Runner,
) -> dict[str, Any]:
    preserved_previous_paths = [
        {"path": str(path), "mode": "current_install"}
        for path, _snapshot in previous_snapshots
        if path.resolve() == installed_path.resolve()
    ]
    legacy_cache_restorations = [
        {
            "path": str(plan.alias),
            "mode": plan.alias_mode or "controlled_retired_alias",
            "retired_target": str(plan.target),
            "restored_tree_sha256": plan.expected_tree_sha256,
            "derived_bytecode_removed": list(plan.prestate.bytecode_inventory),
            **({"migration_schema": bridge_migration.MIGRATION_SCHEMA,
                "migrated_bridge_files": [dict(r) for r in plan.migration_files]} if plan.migration_files else {}),
        }
        for plan in retirements
    ]
    live_session_bridges = [
        {
            "path": str(plan.alias),
            "target": str(plan.target),
            "version": plan.alias.name,
            "mode": "stable_current_runtime_bridge",
            "entrypoints": {
                relative.as_posix(): hashlib.sha256(
                    (plan.target / relative).read_bytes()
                ).hexdigest()
                for relative in LIVE_SESSION_BRIDGE_FILES
            },
        }
        for plan in retirements
    ]
    deployment_generation = _deployment_generation(
        installed_path,
        artifact,
        plugin_tree_sha256=staged_tree_sha256,
        codex=codex,
        runner=runner,
    )
    if deployment_generation["generation"] != launcher_evidence["generation"]:
        raise InstallError("deployment descriptor and stable launcher generations differ")
    transaction.append("deployment_publish_started")
    _failure_boundary("deployment.before_publish")
    if stable_entry is not None:
        deployment_generation["stable_hook_entry"] = stable_entry
        if stable_entry["lineage_origin"] in {"maintenance-window", "atomic-cache-handoff"}:
            deployment_generation["maintenance_origin_transaction"] = {
                "transaction_id": transaction.transaction_id,
                "descriptor_sha256": transaction.descriptor_sha256}
    _write_deployment_generation(kb_home, deployment_generation)
    _failure_boundary("deployment.after_publish")
    transaction.append("deployment_published")
    smoke["native_runtime_authority_load"] = (
        _installed_native_authority_load_smoke(
            installed_path,
            kb_home,
            sealed_generation,
            deployment_generation["native_runtime_authority"],
            runner=runner,
        )
    )
    if platform != "windows":
        transaction.append("scheduler_reconcile_started")
    _failure_boundary("scheduler.before_reconcile")
    scheduler_generation = _scheduler_reconcile_installed_generation(
        installed_path=installed_path,
        kb_home=kb_home,
        codex=codex,
        deployment_lock_token=deployment_lock_token,
        runner=runner,
        **({"transaction": transaction} if platform == "windows" else {}),
    )
    _failure_boundary("scheduler.after_reconcile")
    if platform != "windows":
        transaction.append("scheduler_reconciled")
    return {
        "preserved_previous_paths": preserved_previous_paths,
        "legacy_cache_restorations": legacy_cache_restorations,
        "live_session_bridges": live_session_bridges,
        "deployment_generation": deployment_generation,
        "scheduler_generation": scheduler_generation,
    }


def _build_install_result(
    *,
    artifact: Path,
    installed_path: Path,
    kb_home: Path,
    generation_path: Path,
    reuse_registration: bool,
    previous_marketplace: Path | None,
    previous_installation: Any,
    preserved_previous_paths: list[dict[str, Any]],
    legacy_cache_restorations: list[dict[str, Any]],
    live_session_bridges: list[dict[str, Any]],
    peer_session_observation: Any,
    stable_migration: dict[str, Any],
    generation_switch_gate: dict[str, Any] | None,
    generation_switch_recheck: dict[str, Any],
    actor_preflight: dict[str, Any],
    host_preflight: dict[str, Any],
    scheduler_generation: Any,
    launcher_evidence: dict[str, Any],
    global_rules_evidence: Any,
    staged_tree_sha256: str,
    smoke: dict[str, Any],
    artifact_capabilities: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    deployment_generation = _read_json(generation_path)
    kb_initialized = (kb_home / "kb.db").is_file() and (kb_home / "memory.db").is_file()
    bootstrap_command = (
        f'"{installed_path / "runtime" / "scripts" / "kb" / "bootstrap.sh"}" '
        "--host codex"
    )
    hook_trust = smoke["hook_trust"]
    hook_trust_ready = hook_trust.get("status") == "ready"
    hook_trust_reason = (
        "Codex reports every required Sulde Hook as enabled and trusted; "
        "advisory delivery and generation in the current interactive session "
        "remain unobserved; verify them on a natural Hook callback"
        if hook_trust_ready
        else "Codex has not reported every required Sulde Hook as runnable; "
        "review the host Hook discovery and trust diagnostics; a session restart "
        "does not establish native trust or prove advisory delivery"
    )
    live_status = (
        "live_unverified" if hook_trust_ready else "hook_trust_review_required"
    )
    result = {
        "status": "generation_verified",
        "registry_update": {"status": "reused_exact_registration" if reuse_registration else "registered",
                            "native_registry_write": not reuse_registration},
        "operational_status": (
            "scheduler_ready_live_host_unverified"
            if hook_trust_ready
            else "scheduler_ready_hook_trust_review_required"
        ),
        "operational_ready": False,
        "ready_scope": (
            "atomic_generation_ready_live_host_unverified"
            if hook_trust_ready
            else "atomic_generation_ready_hook_trust_review_required"
        ),
        "artifact": str(artifact.resolve()),
        "installed_path": str(installed_path),
        "plugin_version": plugin_version(),
        "previous_marketplace": str(previous_marketplace) if previous_marketplace else None,
        "previous_plugin_version": previous_installation[0] if previous_installation else None,
        "preserved_previous_paths": preserved_previous_paths,
        "legacy_cache_restorations": legacy_cache_restorations,
        "live_session_bridges": live_session_bridges,
        "peer_session_observation": peer_session_observation,
        "hook_entry_migration": stable_migration,
        "generation_switch": {
            "gate": generation_switch_gate,
            "recheck": generation_switch_recheck,
        },
        "deployment_generation": deployment_generation,
        "scheduler_actor_preflight": actor_preflight,
        "codex_host_preflight": host_preflight,
        "scheduler_generation": scheduler_generation,
        "scheduler_reconciliation_command": None,
        "launcher_contract": launcher_evidence,
        "claude_statusline": claude_statusline.observe_claude_statusline(kb_home, run_probe=False),
        "global_rules": global_rules_evidence,
        "staged_plugin_tree_sha256": staged_tree_sha256,
        "smoke": smoke,
        "host_capabilities": {
            "artifact": artifact_capabilities,
            "synthetic": smoke["host_readiness"],
            "live": {
                "status": live_status,
                "hook_trust": hook_trust,
                "reason": (
                    hook_trust_reason
                    + "; isolated observations do not prove current-session delivery; "
                    "execution authority remains with the native host"
                ),
            },
        },
        "interactive_supervision": {
            "status": live_status,
            "live_host_hook_verified": False,
            "hook_trust": hook_trust,
            "supervision_protocol": smoke["supervision_protocol"],
            "human_ui_confirmed": False,
            "reason": hook_trust_reason,
            "verification_command": (
                f'"{launcher_home(kb_home) / "bin" / "intent-guardian"}" doctor '
                "--workspace <project-path> --provider codex"
            ),
        },
        "kb_initialized": kb_initialized,
        "kb_initialization_command": None if kb_initialized else bootstrap_command,
        # Retain the aggregate field for static-catalog refresh only. The
        # installer has no session callback evidence to infer a Hook restart.
        "restart_required": True,
        "restart_scope": "static_skill_catalog",
        "hook_restart_required": None,
        "hook_hot_rebind_available": bool(live_session_bridges),
        "hook_restart_reason": (
            "a stable bridge can refresh code only for Hook subscriptions the host "
            "still dispatches; Hook restart need is unknown, not required merely "
            "because live delivery is unobserved; "
            + hook_trust_reason
        ),
        "skill_catalog_restart_required": True,
        "skill_catalog_restart_reason": (
            "a new session is needed to load the updated static Skill catalog; "
            "existing business sessions need not be closed for this diagnostic"
        ),
    }
    return result, deployment_generation


def _commit_and_refresh_locked_install(
    state: dict[str, Any],
    *,
    installed_path: Path,
    kb_home: Path,
    platform: str,
    transaction: Transaction,
    deployment_generation: dict[str, Any],
    configuration_continuity: Any,
    result: dict[str, Any],
    refresh_windows_host: bool,
    runner: Runner,
    finish_phase: Any,
    phase_timings: dict[str, float],
    previous_snapshot_root: Path,
) -> dict[str, Any]:
    published_fence = state["published_fence"]
    _verify_new_postconditions(transaction.descriptor, runner=runner)
    transaction.append("postconditions_verified")
    # Codex may refresh its built-in system skills while registry and Hook
    # postconditions are being read.  Those helpers are inputs to the
    # command-effect allowlist, so the launcher snapshot created before
    # the smoke can become stale inside the same otherwise-successful
    # transaction.  Re-pin only after the last Codex host read, while the
    # deployment lock and rollback snapshot are still active.
    _failure_boundary("launcher.final_repin.before_publish")
    launcher_evidence = _install_launchers(
        installed_path,
        kb_home,
        runner,
        platform=platform,
    )
    _failure_boundary("launcher.final_repin.after_publish")
    if (
        launcher_evidence.get("generation")
        != deployment_generation["generation"]
        or launcher_evidence.get("runtime_tree_sha256")
        != deployment_generation["runtime_tree_sha256"]
    ):
        raise InstallError(
            "final launcher snapshot and deployment generation differ"
        )
    result["launcher_contract"] = launcher_evidence
    result["configuration_continuity"] = configuration_continuity
    transaction.append("committed")
    committed = load_active_transaction(kb_home / INSTALL_RECOVERY_NAME)
    if committed is None or committed.stage != "committed":
        raise InstallError("committed install journal did not read back independently")
    if committed.descriptor != transaction.descriptor:
        raise InstallError("committed install journal descriptor changed on readback")
    state["commit_verified"] = True
    if "current_host_reload" in committed.descriptor["expected_postconditions"]:
        from current_host_migration import recovery_reload
        _failure_boundary("current_host.before_reload")
        result["current_host_reload"] = recovery_reload(committed, cwd=ROOT, required=True)
        _failure_boundary("current_host.after_reload")
    if platform == "windows" and refresh_windows_host:
        # Refresh the daemon that owns existing conversations, not one of
        # the short-lived CLI/readback clients used by installation smoke.
        # This is post-commit best effort, never a rollback/restart trigger.
        from install_windows_notify import refresh as refresh_notification
        result["windows_notification"] = refresh_notification(
            codex_home=default_codex_home(), cwd=ROOT,
            thread_id=os.environ.get("CODEX_THREAD_ID") or None,
        )
        from windows_host_refresh import refresh
        result["current_host_reload"] = ({
            "status": "skipped_after_notification_uncertainty", "live_execution": "unobserved",
            "host_restarted": False, "automatic_retry": False,
        } if result["windows_notification"]["status"] == "repair_unconfirmed" else refresh(
            codex_home=default_codex_home(), cwd=ROOT, installed_path=installed_path,
            thread_id=os.environ.get("CODEX_THREAD_ID") or None,
        ))
        # Native discovery may refresh Codex's bundled helper scripts.
        # Rebind after this asynchronous state boundary, while committed
        # recovery evidence is still retained. No native reads follow it.
        _failure_boundary("current_host.before_final_repin")
        launcher_evidence = _install_launchers(installed_path, kb_home, runner, platform=platform)
        if any(launcher_evidence.get(key) != deployment_generation[key]
               for key in ("generation", "runtime_tree_sha256")):
            raise InstallError("post-refresh launcher snapshot and deployment generation differ")
        result["launcher_contract"] = launcher_evidence
        _failure_boundary("current_host.after_final_repin")
        # Discovery refresh and the model's already-delivered static catalog
        # are different lifetimes. Neither absence of a callback nor a
        # catalog read establishes a need to close conversations/reboot.
        result.update(
            restart_required=None,
            restart_scope="live_callback_and_static_catalog_unverified",
            skill_catalog_restart_required=None,
            skill_catalog_restart_reason=(
                "the existing native host was offered an in-place runtime/catalog refresh; "
                "current-session catalog adoption remains unobserved, not a prescribed "
                "conversation, host or computer restart"
            ),
        )
    elif platform == "windows":
        result["windows_notification"] = {
            "status": "deferred_by_caller_scope", "live_execution": "unobserved",
            "config_edits": 0, "trust_writes": 0,
            "host_restarted": False, "automatic_retry": False,
        }
        result["current_host_reload"] = {
            "status": "deferred_by_caller_scope", "live_execution": "unobserved",
            "host_restarted": False, "automatic_retry": False,
            "reason": "caller did not authorize a global native runtime refresh",
        }
        result.update(restart_required=None,
            restart_scope="live_callback_and_static_catalog_unverified",
            skill_catalog_restart_required=None,
            skill_catalog_restart_reason="discovery/adoption unverified; no session exit or restart requested")
    finish_phase("postconditions_and_commit")
    # R3 closeout A2: commit complete — release the admission fence ONLY
    # when it belongs to this transaction.  An observe install writes no
    # fence, and a pre-existing historical fence (unrecovered protection)
    # must survive an observe install.
    _finish_verified_transaction_cleanup(kb_home, committed, published_fence)
    result["install_timings_seconds"] = {
        **phase_timings,
        "locked_total": round(sum(phase_timings.values()), 3),
    }
    shutil.rmtree(previous_snapshot_root, ignore_errors=True)
    result["snapshot_refresh"] = plugin_install_common.refresh_status_snapshot(kb_home, installed_path / "runtime")
    return result


def _rollback_locked_install(
    error: Exception,
    state: dict[str, Any],
    *,
    kb_home: Path,
    codex: str,
    platform: str,
    previous_marketplace: Path | None,
    previous_installation: Any,
    previous_snapshots: list[tuple[Path, Path]],
    legacy_prestate_snapshots: list[tuple[Path, Path]],
    launcher_snapshot: Any,
    agents_md: Path,
    agents_snapshot: Any,
    generation_path: Path,
    generation_snapshot: Any,
    previous_snapshot_root: Path,
    runner: Runner,
) -> None:
    transaction = state["transaction"]
    switched = state["switched"]
    published_fence = state["published_fence"]
    commit_verified = state["commit_verified"]
    rollback_errors: list[str] = []
    install_issue.observe(error, kb_home=kb_home, transaction=transaction)
    if transaction is not None and getattr(error, "hook_trust", None) is not None:
        from codex_hook_trust import record as record_hook_trust
        record_hook_trust(transaction, "readiness-failure", error.hook_trust)
    if commit_verified:
        # This is a cleanup failure, not permission for an unfenced reverse
        # generation switch. The outer home-migration handler must preserve
        # the same committed generation as well.
        raise CommittedCleanupError(
            f"installation committed but post-commit cleanup incomplete; "
            f"transaction={transaction.transaction_id}; operational readiness not claimed; "
            f"run --recover-only: {error}"
        ) from error
    if transaction is None and platform == "windows":
        # Pre-journal preparation has not mutated production. A refused
        # same-version reuse must not run a destructive cache "rollback".
        shutil.rmtree(previous_snapshot_root, ignore_errors=True)
        raise
    if transaction is not None and (
        _gap_free_transaction(transaction.descriptor)
        or transaction.descriptor["expected_postconditions"].get("plugin_configuration") is not None
        or transaction.descriptor["expected_postconditions"].get("hook_trust") is not None
        or transaction.descriptor["expected_postconditions"].get("fixed_hook_package") is not None
        or transaction.descriptor["expected_postconditions"].get("windows_scheduler_flow") is not None
    ):
        # Native trust is outside the filesystem snapshot. Every lineage
        # that changes it needs acknowledged per-key compensation before
        # restoring the plugin; an unknown write must retain recovery.
        try:
            recovered = _recover_transaction(transaction, codex=codex, runner=runner)
            readback = load_active_transaction(kb_home / INSTALL_RECOVERY_NAME)
            _finish_verified_transaction_cleanup(kb_home, readback, published_fence)
        except Exception as recovery_error:
            raise InstallError(
                f"live install failed; recovery retained: {error}; {recovery_error}"
            ) from error
        if recovered["status"] == "recovered_new_generation":
            raise CommittedCleanupError(
                f"live installation independently recovered new generation after: {error}"
            ) from error
        raise InstallError(f"install did not verify and was rolled back; restored old generation: {error}") from error
    if transaction is not None and transaction.stage not in {
        "rollback_started",
        "rolled_back",
        "committed",
        "cleanup_complete",
    }:
        try:
            transaction.append("rollback_started")
        except Exception as rollback_error:
            rollback_errors.append(f"journal rollback start: {rollback_error}")
    if switched:
        try:
            _registry_remove(codex, runner)
            if previous_marketplace is not None:
                _restore_registry(
                    codex,
                    previous_marketplace,
                    previous_installation[0]
                    if previous_installation is not None
                    else None,
                    runner,
                )
        except Exception as rollback_error:
            rollback_errors.append(f"registry rollback: {rollback_error}")
    for previous_path, snapshot in previous_snapshots:
        try:
            _restore_previous_install_path(previous_path, snapshot)
        except Exception as rollback_error:
            rollback_errors.append(
                f"previous runtime rollback {previous_path}: {rollback_error}"
            )
    for legacy_path, snapshot in legacy_prestate_snapshots:
        try:
            _restore_previous_install_path(legacy_path, snapshot)
        except Exception as rollback_error:
            rollback_errors.append(
                f"legacy runtime rollback {legacy_path}: {rollback_error}"
            )
    rollback_errors.extend(_restore_launchers(kb_home, launcher_snapshot))
    rollback_errors.extend(_restore_file(agents_md, agents_snapshot))
    rollback_errors.extend(_restore_file(generation_path, generation_snapshot))
    if transaction is not None:
        try:
            _remove_transaction_aliases(transaction.descriptor)
            transaction.restore_snapshot()
            _restore_scheduler_process_state(
                transaction.descriptor,
                runner=runner,
            )
            _restore_preexisting_retirement_aliases(transaction.descriptor)
            if not _verify_old_registry(transaction.descriptor, runner=runner):
                raise InstallError("old registry generation did not verify")
            if not rollback_errors:
                transaction.append("rolled_back")
                readback = load_active_transaction(kb_home / INSTALL_RECOVERY_NAME)
                if (
                    readback is None
                    or readback.stage != "rolled_back"
                    or not readback.verify_restored_snapshot()
                    or not _verify_old_registry(readback.descriptor, runner=runner)
                ):
                    raise InstallError("rollback journal did not read back independently")
                _finish_verified_transaction_cleanup(kb_home, readback, published_fence)
        except Exception as rollback_error:
            rollback_errors.append(f"durable transaction rollback: {rollback_error}")
    shutil.rmtree(previous_snapshot_root, ignore_errors=True)
    detail = f"; rollback issues: {'; '.join(rollback_errors)}" if rollback_errors else ""
    raise InstallError(f"install did not verify and was rolled back: {error}{detail}") from error


def _install_locked(
    *,
    artifact: Path,
    kb_home: Path,
    codex: str,
    platform: str,
    actor_preflight: dict[str, Any],
    host_preflight: dict[str, Any],
    deployment_lock_token: str,
    artifact_prepared: bool = False,
    prepared_artifact: PreparedArtifact | None = None,
    candidate_evidence: PreparedArtifact | None = None,
    candidate_receipt: dict[str, Any] | None = None,
    expected_live_state: dict[str, Any] | None = None,
    runner: Runner = run_command,
    generation_switch_gate: dict[str, Any] | None = None,
    refresh_windows_host: bool = True,
    bridge_migration_policy: str = bridge_migration.DEFAULT_BRIDGE_MIGRATION_POLICY,
    task_dispatch: str = "auto",
) -> dict[str, Any]:
    if expected_live_state is not None:
        # Close the gap between the outer locked CAS and the actual transaction.
        # This is still read-only and precedes snapshots or live mutation.
        _assert_deployment_cas(expected_live_state, kb_home=kb_home, codex=codex, runner=runner)
    phase_started = time.perf_counter()
    phase_timings: dict[str, float] = {}

    def finish_phase(name: str) -> None:
        nonlocal phase_started
        now = time.perf_counter()
        phase_timings[name] = round(now - phase_started, 3)
        phase_started = now

    try:
        stable_migration = _stable_entry_migration_gate(
            artifact / "plugins/sulde", kb_home, codex, runner, platform=platform,
        )
        stable_entry: dict[str, Any] | None = None
        stable_interpreter: Path | None = None
        peer_session_observation = _observe_peer_session_safety()
        previous_marketplace = current_marketplace_root(codex, runner)
        previous_installation = current_plugin_installation(codex, runner)
    except InstallError as error:
        install_issue.observe(error, kb_home=kb_home)
        raise
    previous_install_paths = _previous_install_paths(previous_installation)
    legacy_sources = _legacy_install_sources(previous_install_paths)
    legacy_tree_paths = tuple(
        row.target
        for row in legacy_sources
        if row.mode in {"existing_cache", "persistent_artifact_recovery"}
        and row.target.is_dir()
        and not row.target.is_symlink()
    )
    launcher_snapshot = _snapshot_launchers(kb_home)
    agents_md = default_codex_home() / "AGENTS.md"
    agents_snapshot = _snapshot_file(agents_md)
    generation_path = kb_home / DEPLOYMENT_GENERATION_NAME
    generation_snapshot = _snapshot_file(generation_path)
    previous_snapshot_root = Path(
        tempfile.mkdtemp(prefix="sulde-codex-previous-install-")
    )
    previous_snapshots: list[tuple[Path, Path]] = []
    legacy_prestate_snapshots: list[tuple[Path, Path]] = []
    retirements: tuple[CacheRetirement, ...] = ()
    transaction: Transaction | None = None
    switched = False
    rollback_errors: list[str] = []
    published_fence: dict[str, Any] | None = None
    commit_verified = False
    state: dict[str, Any] = {
        "transaction": None,
        "switched": False,
        "published_fence": None,
        "commit_verified": False,
    }
    try:
        previous_snapshots = _snapshot_previous_install_paths(
            previous_install_paths,
            previous_snapshot_root / "current",
        )
        legacy_prestate_snapshots = _snapshot_plugin_trees(
            legacy_tree_paths,
            previous_snapshot_root / "legacy-prestate",
        )
        prep = _prepare_locked_descriptor(
            artifact=artifact, kb_home=kb_home, codex=codex, platform=platform,
            artifact_prepared=artifact_prepared, prepared_artifact=prepared_artifact,
            candidate_evidence=candidate_evidence, candidate_receipt=candidate_receipt,
            expected_live_state=expected_live_state, previous_marketplace=previous_marketplace,
            previous_installation=previous_installation, previous_snapshots=previous_snapshots,
            legacy_sources=legacy_sources, legacy_prestate_snapshots=legacy_prestate_snapshots,
            previous_snapshot_root=previous_snapshot_root, actor_preflight=actor_preflight,
            runner=runner, bridge_migration_policy=bridge_migration_policy,
            task_dispatch=task_dispatch,
        )
        tx = _begin_locked_install_transaction(
            state, artifact_plugin=prep["artifact_plugin"], kb_home=kb_home, codex=codex,
            platform=platform, descriptor=prep["descriptor"], stable_migration=stable_migration,
            candidate_receipt=candidate_receipt, staged_tree_sha256=prep["staged_tree_sha256"],
            previous_installation=previous_installation, previous_install_paths=previous_install_paths,
            legacy_tree_paths=legacy_tree_paths, retirements=prep["retirements"],
            actor_preflight=actor_preflight, runner=runner,
        )
        finish_phase("snapshot_and_prepare")
        generation_switch_recheck = _publish_generation_fence_and_recheck(
            state,
            kb_home=kb_home,
            transaction=tx["transaction"],
            descriptor=prep["descriptor"],
            sealed_generation=prep["sealed_generation"],
            generation_switch_gate=generation_switch_gate,
        )
        reg = _execute_locked_registry_and_smoke(
            state,
            artifact=artifact,
            kb_home=kb_home,
            codex=codex,
            platform=platform,
            transaction=tx["transaction"],
            descriptor=prep["descriptor"],
            retirements=prep["retirements"],
            stable_migration=stable_migration,
            stable_entry=tx["stable_entry"],
            prepared_entry=tx["prepared_entry"],
            reuse_registration=tx["reuse_registration"],
            fixed_plan=tx["fixed_plan"],
            config_plan=tx["config_plan"],
            staged_tree_sha256=prep["staged_tree_sha256"],
            candidate_receipt=candidate_receipt,
            runner=runner,
            finish_phase=finish_phase,
            task_dispatch=task_dispatch,
        )
        finish_phase("launcher_rules_and_smoke")
        dep = _publish_deployment_and_scheduler(
            artifact=artifact,
            installed_path=reg["installed_path"],
            kb_home=kb_home,
            codex=codex,
            platform=platform,
            transaction=tx["transaction"],
            previous_snapshots=previous_snapshots,
            retirements=prep["retirements"],
            staged_tree_sha256=prep["staged_tree_sha256"],
            launcher_evidence=reg["launcher_evidence"],
            stable_entry=tx["stable_entry"],
            sealed_generation=reg["sealed_generation"],
            smoke=reg["smoke"],
            deployment_lock_token=deployment_lock_token,
            runner=runner,
        )
        finish_phase("deployment_and_scheduler")
        result, deployment_generation = _build_install_result(
            artifact=artifact,
            installed_path=reg["installed_path"],
            kb_home=kb_home,
            generation_path=generation_path,
            reuse_registration=tx["reuse_registration"],
            previous_marketplace=previous_marketplace,
            previous_installation=previous_installation,
            preserved_previous_paths=dep["preserved_previous_paths"],
            legacy_cache_restorations=dep["legacy_cache_restorations"],
            live_session_bridges=dep["live_session_bridges"],
            peer_session_observation=peer_session_observation,
            stable_migration=stable_migration,
            generation_switch_gate=generation_switch_gate,
            generation_switch_recheck=generation_switch_recheck,
            actor_preflight=actor_preflight,
            host_preflight=host_preflight,
            scheduler_generation=dep["scheduler_generation"],
            launcher_evidence=reg["launcher_evidence"],
            global_rules_evidence=reg["global_rules_evidence"],
            staged_tree_sha256=prep["staged_tree_sha256"],
            smoke=reg["smoke"],
            artifact_capabilities=reg["artifact_capabilities"],
        )
        return _commit_and_refresh_locked_install(
            state,
            installed_path=reg["installed_path"],
            kb_home=kb_home,
            platform=platform,
            transaction=tx["transaction"],
            deployment_generation=deployment_generation,
            configuration_continuity=reg["configuration_continuity"],
            result=result,
            refresh_windows_host=refresh_windows_host,
            runner=runner,
            finish_phase=finish_phase,
            phase_timings=phase_timings,
            previous_snapshot_root=previous_snapshot_root,
        )
    except Exception as error:
        _rollback_locked_install(
            error,
            state,
            kb_home=kb_home,
            codex=codex,
            platform=platform,
            previous_marketplace=previous_marketplace,
            previous_installation=previous_installation,
            previous_snapshots=previous_snapshots,
            legacy_prestate_snapshots=legacy_prestate_snapshots,
            launcher_snapshot=launcher_snapshot,
            agents_md=agents_md,
            agents_snapshot=agents_snapshot,
            generation_path=generation_path,
            generation_snapshot=generation_snapshot,
            previous_snapshot_root=previous_snapshot_root,
            runner=runner,
        )
        raise


def _preflight_install_environment(
    *,
    artifact: Path,
    kb_home: Path,
    codex: str,
    platform: str,
    install_started: float,
    runner: Runner,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    from platform_runtime import installation_profile
    platform_profile = installation_profile(platform, scheduler_override=bool(os.environ.get("SULDE_LAUNCHCTL")))
    if platform_profile["status"] != "available":
        error = InstallError("installation platform unavailable: " + platform_profile["reason"])
        error.platform_profile = platform_profile
        raise error
    host_preflight_started = install_started
    host_preflight = _codex_host_preflight(runner)
    try:
        load_active_transaction(kb_home / INSTALL_RECOVERY_NAME)
    except JournalError as error:
        raise InstallError(f"ambiguous durable install recovery state was retained: {error}") from error
    if not (kb_home / INSTALL_RECOVERY_NAME / "active.json").exists():
        try:
            _stable_entry_migration_gate(
                artifact / "plugins/sulde", kb_home, codex, runner, platform=platform,
            )
        except InstallError as error:
            install_issue.observe(error, kb_home=kb_home)
            raise
    try:
        python_preflight = invoking_environment()
        from launcher_contract import runtime_interpreter
        target_python = runtime_interpreter(kb_home)
        required_venv = kb_home / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not required_venv.is_file():
            raise InstallError(
                "installation runtime venv is missing; MCP requires the selected Python under "
                "the target data root. Explicitly prepare that isolated venv with the verified "
                "interpreter and hooks/requirements.txt before installing; no registry switch was attempted"
            )
        target_identity = (python_preflight if target_python.absolute() == Path(python_preflight["executable"])
                           else inspect_python(target_python))
        if not same_runtime(python_preflight, target_identity):
            raise InstallError("stable launcher Python dependencies differ from the verified installation environment")
    except PythonEnvironmentError as error:
        raise InstallError(str(error)) from error
    return platform_profile, host_preflight, python_preflight


def _recover_active_install_transaction(
    active: Transaction,
    *,
    kb_home: Path,
    codex: str,
    runner: Runner,
    lock_started: float,
    install_started: float,
    outer_timings: dict[str, float],
    platform_profile: dict[str, Any],
) -> dict[str, Any]:
    try:
        expected_fence = _bound_transaction_fence(kb_home, active)
        recovered = _recover_transaction(
            active,
            codex=codex,
            runner=runner,
        )
        outer_timings["deployment_lock_and_recovery"] = round(
            time.perf_counter() - lock_started, 3
        )
        outer_timings["total"] = round(
            time.perf_counter() - install_started, 3
        )
        recovered["install_timings_seconds"] = outer_timings
        recovered["platform_profile"] = platform_profile
        # R3 followup 3: recovery independently succeeded — clear the
        # fence only when its transaction identity matches; a foreign
        # or unresolvable fence is never cleared blind.
        if _finish_verified_transaction_cleanup(kb_home, active, expected_fence):
            recovered["fence"] = {"cleared": True}
        return recovered
    except (JournalError, InstallError, plugin_config.ConfigurationError) as error:
        install_issue.observe(error, kb_home=kb_home, transaction=active)
        raise InstallError(
            f"durable install recovery failed closed and evidence was retained: {error}"
        ) from error


def _prepare_locked_install_artifact(
    *,
    artifact: Path,
    kb_home: Path,
    codex: str,
    platform: str,
    prepared_artifact: PreparedArtifact | None,
    candidate_receipt: dict[str, Any] | None,
    expected_live_state: dict[str, Any] | None,
    python_preflight: dict[str, Any],
    runner: Runner,
    lock_started: float,
    outer_timings: dict[str, float],
    task_dispatch: str = "auto",
) -> tuple[Path, PreparedArtifact, PreparedArtifact | None]:
    candidate_arguments = (
        prepared_artifact is not None,
        candidate_receipt is not None,
        expected_live_state is not None,
    )
    if any(candidate_arguments) and not all(candidate_arguments):
        raise InstallError(
            "candidate promotion requires prepared artifact, receipt, and live prestate"
        )
    if expected_live_state is not None:
        _assert_deployment_cas(
            expected_live_state,
            kb_home=kb_home,
            codex=codex,
            runner=runner,
        )
    if candidate_receipt is not None and candidate_receipt.get("python") != python_preflight:
        raise InstallError("installation must use the verified candidate Python environment")
    test_prepared = (
        os.environ.get("SULDE_TEST_MODE") == "1"
        and os.environ.get("SULDE_TEST_PREPARED_ARTIFACT") == "1"
    )
    outer_timings["deployment_lock_and_recovery_scan"] = round(
        time.perf_counter() - lock_started, 3
    )
    artifact_started = time.perf_counter()
    if prepared_artifact is not None:
        if prepared_artifact.marketplace.resolve() != artifact.resolve():
            raise InstallError("prepared candidate belongs to another artifact path")
        prepared_descriptor = validate_staged_marketplace(
            artifact,
            expected_version=plugin_version(),
        )
        prepared_digest = tree_digest(artifact / "plugins" / "sulde")
        if (
            prepared_descriptor != prepared_artifact.descriptor
            or prepared_digest != prepared_artifact.plugin_tree_sha256
        ):
            raise InstallError("prepared candidate bytes changed after verification")
        prepared_artifact = PreparedArtifact(
            artifact.resolve(), prepared_descriptor, prepared_digest
        )
    elif test_prepared:
        prepared_descriptor = validate_staged_marketplace(
            artifact,
            expected_version=plugin_version(),
        )
        prepared_artifact = PreparedArtifact(
            artifact.resolve(),
            prepared_descriptor,
            tree_digest(artifact / "plugins" / "sulde"),
        )
    else:
        prepared_artifact = _stage_artifact(
            artifact,
            platform=platform,
            runner=runner,
            task_dispatch=task_dispatch,
        )
    candidate_evidence: PreparedArtifact | None = None
    if candidate_receipt is not None:
        assert prepared_artifact is not None
        assert expected_live_state is not None
        _validated_candidate_receipt(
            candidate_receipt,
            prepared=prepared_artifact,
            expected_live_state=expected_live_state,
            codex=codex,
            runner=runner,
        )
        candidate_evidence = prepared_artifact
        prepared_artifact = _publish_verified_candidate_artifact(
            candidate_evidence,
            platform=platform,
            runner=runner,
        )
        artifact = prepared_artifact.marketplace
    return artifact, prepared_artifact, candidate_evidence


def _run_legacy_home_and_memory_migrations(
    migration_state: dict[str, Any],
    *,
    kb_home: Path,
    platform: str,
    actor_preflight: dict[str, Any],
    runner: Runner,
) -> Any:
    migration_source = _legacy_home_migration_source(kb_home)
    migration_activation: dict[str, object] | None = None
    memory_reconciliation: dict[str, Any] | None = None
    writers_quiesced = False
    receipt: Path | None = None

    def quiesce_writers_once() -> None:
        nonlocal writers_quiesced
        if not writers_quiesced:
            _quiesce_loaded_scheduler_writers(actor_preflight, runner)
            writers_quiesced = True

    if migration_source is not None:
        quiesce_writers_once()
        descriptor, receipt_name = tempfile.mkstemp(
            prefix="sulde-home-quiescence-", suffix=".json"
        )
        receipt = Path(receipt_name)
        migration_state["receipt"] = receipt
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(
                _canonical_json_bytes(
                    {
                        "schema": QUIESCENCE_SCHEMA,
                        "status": "quiesced",
                        "source": str(migration_source),
                        "active_writers": 0,
                        "loaded_scheduler_labels": [],
                        "token": uuid.uuid4().hex,
                    }
                )
                + b"\n"
            )
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(receipt, 0o600)
        try:
            migration_activation = apply_home_migration(
                migration_source,
                sulde_layout(home=launcher_home(kb_home)),
                receipt,
            )
        except HomeMigrationError as error:
            _restore_scheduler_process_state(
                {
                    "expected_postconditions": {
                        "scheduler": {
                            "old_loaded_labels": actor_preflight.get("loaded_labels_before", []),
                            "desired_labels": actor_preflight.get("desired_labels", []),
                            "launchagents_dir": str(_launchagents_dir()),
                        }
                    }
                },
                runner=runner,
            )
            raise InstallError(f"legacy Sulde home migration failed: {error}") from error
    migration_state["migration_activation"] = migration_activation
    legacy_memory = _legacy_memory_database(kb_home)
    if legacy_memory is not None:
        try:
            memory_plan = plan_memory_reconciliation(
                legacy_memory,
                kb_home / "memory.db",
            )
            if memory_plan.get("reconcile_required") is True:
                quiesce_writers_once()
                memory_reconciliation = reconcile_memory_homes(
                    legacy_memory,
                    kb_home / "memory.db",
                    archive_root=(
                        launcher_home(kb_home)
                        / "control"
                        / "memory-migrations"
                    ),
                )
        except (MemoryReconcileError, OSError, sqlite3.Error, ValueError) as error:
            raise InstallError(
                f"legacy memory reconciliation failed: {error}"
            ) from error
    migration_state["memory_reconciliation"] = memory_reconciliation
    try:
        identity_activation = ensure_contract_identity_map(
            sulde_layout(home=launcher_home(kb_home)),
            **({"allow_upgrade": False} if platform == "windows" else {}),
        )
    except HomeMigrationError as error:
        raise InstallError(
            f"migrated contract identity activation failed: {error}"
        ) from error
    return identity_activation


def _rollback_failed_home_migration(
    *,
    kb_home: Path,
    migration_activation: dict[str, object] | None,
    memory_reconciliation: dict[str, Any] | None,
    actor_preflight: dict[str, Any],
    runner: Runner,
) -> None:
    if migration_activation is not None:
        loaded = _loaded_sulde_labels(runner)
        expected = set(actor_preflight.get("loaded_labels_before") or [])
        if loaded is not None and set(loaded) != expected:
            raise InstallError(
                "install failed and legacy scheduler state is not safe for home rollback"
            )
        if memory_reconciliation is not None:
            restore_legacy_write_mode(memory_reconciliation)
        rollback_home_migration(
            migration_activation,
            sulde_layout(home=launcher_home(kb_home)),
            allow_quiesced_managed_drift=True,
        )
    # R3 closeout A1/A2: fence cleanup on failure is identity-checked
    # inside _install_locked (only a fence THIS transaction wrote is
    # removed); a failure before the fence was written leaves every
    # pre-existing fence (historical protection) intact.
    raise


def install(
    *,
    artifact: Path,
    kb_home: Path,
    codex: str,
    platform: str,
    prepared_artifact: PreparedArtifact | None = None,
    candidate_receipt: dict[str, Any] | None = None,
    expected_live_state: dict[str, Any] | None = None,
    runner: Runner = run_command,
    refresh_windows_host: bool = True,
    bridge_migration_policy: str = bridge_migration.DEFAULT_BRIDGE_MIGRATION_POLICY,
    task_dispatch: str = "auto",
) -> dict[str, Any]:
    install_started = time.perf_counter()
    platform_profile, host_preflight, python_preflight = _preflight_install_environment(
        artifact=artifact, kb_home=kb_home, codex=codex, platform=platform,
        install_started=install_started, runner=runner,
    )
    outer_timings = {"host_preflight": round(time.perf_counter() - install_started, 3)}
    generation_switch_gate: dict[str, Any] | None = None
    lock_started = time.perf_counter()
    with _deployment_lock(kb_home) as deployment_lock_token:
        try:
            active = load_active_transaction(
                kb_home / INSTALL_RECOVERY_NAME,
                failpoint=_failure_boundary,
            )
        except JournalError as error:
            raise InstallError(
                f"ambiguous durable install recovery state was retained: {error}"
            ) from error
        if active is not None:
            return _recover_active_install_transaction(
                active,
                kb_home=kb_home,
                codex=codex,
                runner=runner,
                lock_started=lock_started,
                install_started=install_started,
                outer_timings=outer_timings,
                platform_profile=platform_profile,
            )
        artifact_started = time.perf_counter()
        artifact, prepared_artifact, candidate_evidence = _prepare_locked_install_artifact(
            artifact=artifact,
            kb_home=kb_home,
            codex=codex,
            platform=platform,
            prepared_artifact=prepared_artifact,
            candidate_receipt=candidate_receipt,
            expected_live_state=expected_live_state,
            python_preflight=python_preflight,
            runner=runner,
            lock_started=lock_started,
            outer_timings=outer_timings,
            task_dispatch=task_dispatch,
        )
        outer_timings["artifact_stage_and_validation"] = round(
            time.perf_counter() - artifact_started, 3
        )
        pre_install_started = time.perf_counter()
        staged_plugin = artifact / "plugins" / "sulde"
        _stable_entry_migration_gate(
            staged_plugin, kb_home, codex, runner, platform=platform,
        )
        actor_preflight = _scheduler_actor_preflight(
            staged_plugin / "runtime",
            runner,
            **({"platform": platform} if platform == "windows" else {}),
        )
        migration_state: dict[str, Any] = {
            "migration_activation": None,
            "memory_reconciliation": None,
            "receipt": None,
        }
        try:
            identity_activation = _run_legacy_home_and_memory_migrations(
                migration_state,
                kb_home=kb_home,
                platform=platform,
                actor_preflight=actor_preflight,
                runner=runner,
            )
            migration_activation = migration_state["migration_activation"]
            memory_reconciliation = migration_state["memory_reconciliation"]
            outer_timings["scheduler_and_home_preflight"] = round(
                time.perf_counter() - pre_install_started,
                3,
            )
            # R2-03: the switch-protection gate runs BEFORE the first
            # production mutation.  Everything above this line only stages
            # and inspects; a block refusal here changes zero active state.
            generation_switch_gate = _generation_switch_projection(
                _staged_target_generation(artifact)
            )
            if (
                generation_switch_gate.get("policy") == "block"
                and generation_switch_gate.get("compatible") is not True
            ):
                raise InstallError(
                    "generation switch blocked before any production change: "
                    "an active managed run references an incompatible "
                    "generation, or reference coverage is not proven"
                )
            # R3 followup 3: the fence itself is written inside
            # _install_locked AFTER the transaction identity exists (the
            # fence carries the transaction_id so recovery can match it);
            # this level only performs the pre-mutation gate and the
            # failure-path cleanup.
            result = _install_locked(
                artifact=artifact, kb_home=kb_home, codex=codex, platform=platform,
                actor_preflight=actor_preflight, host_preflight=host_preflight,
                deployment_lock_token=deployment_lock_token, artifact_prepared=True,
                prepared_artifact=prepared_artifact, candidate_evidence=candidate_evidence,
                candidate_receipt=candidate_receipt, expected_live_state=expected_live_state,
                runner=runner, generation_switch_gate=generation_switch_gate,
                refresh_windows_host=refresh_windows_host,
                bridge_migration_policy=bridge_migration_policy,
                task_dispatch=task_dispatch,
            )
            # R3 closeout A2: the identity-checked clear above already
            # released THIS transaction's fence; a pre-existing historical
            # fence (foreign identity) is never touched here.
            locked_timings = result.get("install_timings_seconds", {})
            result["install_timings_seconds"] = {
                **outer_timings,
                **locked_timings,
                "total": round(time.perf_counter() - install_started, 3),
            }
            result["platform_profile"] = platform_profile
            active_home = migration_activation or identity_activation
            if active_home is not None:
                result["home_migration"] = {
                    key: active_home[key]
                    for key in (
                        "status", "source", "sulde_home", "kb_home",
                        "manifest_sha256", "contract_identity_map_sha256",
                        "transaction_id",
                    )
                }
            if memory_reconciliation is not None:
                result["memory_reconciliation"] = memory_reconciliation
            return result
        except CommittedCleanupError:
            # Home migration is already part of the committed generation's
            # dependencies; a fence cleanup error cannot undo it either.
            raise
        except Exception:
            _rollback_failed_home_migration(
                kb_home=kb_home,
                migration_activation=migration_state["migration_activation"],
                memory_reconciliation=migration_state["memory_reconciliation"],
                actor_preflight=actor_preflight,
                runner=runner,
            )
        finally:
            receipt = migration_state["receipt"]
            if receipt is not None:
                try:
                    receipt.unlink()
                except OSError:
                    pass


def recover_only(
    *,
    kb_home: Path,
    codex: str,
    runner: Runner = run_command,
) -> dict[str, Any]:
    """Recover one durable install transaction without staging or Guardian.

    This entrypoint intentionally lives in the installer rather than the
    candidate controller or any Hook.  It remains usable when either of those
    control paths is the component that failed.
    """

    with _deployment_lock(kb_home):
        try:
            active = load_active_transaction(
                kb_home / INSTALL_RECOVERY_NAME,
                failpoint=_failure_boundary,
            )
        except JournalError as error:
            raise InstallError(
                f"ambiguous durable install recovery state was retained: {error}"
            ) from error
        if active is None:
            # New installations publish journal authority before the fence.
            # Missing authority is therefore never proof of no prior mutation.
            # A terminal journal can outlive active cleanup; only its exact
            # descriptor binding and current postconditions permit fence CAS.
            fence_file = _generation_fence_path(kb_home)
            fence_state = _generation_fence_state(kb_home)
            if os.path.lexists(fence_file) and fence_state is None:
                return {
                    "status": "recovery_required",
                    "kb_home": str(kb_home.resolve()),
                    "fence": {
                        "cleared": False,
                        "diagnosis": "fence file is damaged or unparsable",
                    },
                }
            if fence_state is None:
                return {
                    "status": "no_recovery_required",
                    "kb_home": str(kb_home.resolve()),
                }
            fence_transaction = fence_state.get("transaction_id")
            terminal = None
            try:
                terminal = load_transaction(kb_home / INSTALL_RECOVERY_NAME, fence_transaction,
                    expected_descriptor_sha256=fence_state.get("transaction_descriptor_sha256"))
                expected_fence = _bound_transaction_fence(kb_home, terminal)
                if expected_fence is None or terminal.stage not in {"committed", "rolled_back", "cleanup_complete"}:
                    raise InstallError("fence lacks matching terminal transaction evidence")
                result = _recover_transaction(terminal, codex=codex, runner=runner, detached=True)
                result["fence"] = {"cleared": _finish_verified_transaction_cleanup(
                                       kb_home, terminal, expected_fence, detached=True),
                                   "state": fence_state.get("state")}
                return result
            except (JournalError, InstallError, plugin_config.ConfigurationError) as error:
                install_issue.observe(error, kb_home=kb_home, transaction=terminal)
                return {
                    "status": "recovery_required",
                    "kb_home": str(kb_home.resolve()),
                    "fence": {"cleared": False, "transaction_id": fence_transaction,
                              "diagnosis": "bound terminal recovery evidence unavailable: " + str(error)},
                }
        expected_fence = _bound_transaction_fence(kb_home, active)
        try:
            result = _recover_transaction(active, codex=codex, runner=runner)
            fence_cleared = _finish_verified_transaction_cleanup(kb_home, active, expected_fence)
        except (JournalError, InstallError, plugin_config.ConfigurationError) as error:
            install_issue.observe(error, kb_home=kb_home, transaction=active)
            # A1: recovery failed — the fence is retained with its
            # transaction; admission guarantees are not expanded.
            raise InstallError(
                f"durable install recovery failed closed and evidence was retained: {error}"
            ) from error
        # A1: recovery independently succeeded (commit or rollback) — clear
        # the fence only when its transaction identity matches the recovered
        # transaction; mismatched, damaged, or unresolvable fences are kept.
        fence_state = _generation_fence_state(kb_home)
        result["fence"] = {
            "cleared": fence_cleared,
            "state": (
                fence_state.get("state") if isinstance(fence_state, dict) else None
            ),
        }
        return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-root", type=Path)
    parser.add_argument("--kb-home", type=Path, default=default_kb_home())
    parser.add_argument("--codex", default=DEFAULT_CODEX_EXECUTABLE)
    parser.add_argument("--platform", choices=("posix", "windows"), default="windows" if os.name == "nt" else "posix")
    parser.add_argument("--task-dispatch", choices=("auto", "on", "off"), default="auto")
    parser.add_argument("--bridge-migration-policy", choices=bridge_migration.VALID_MIGRATION_POLICIES, default=bridge_migration.DEFAULT_BRIDGE_MIGRATION_POLICY)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--recover-only", action="store_true", help="recover an active install transaction without staging or installing")
    parser.add_argument("--json", action="store_true")
    return parser


def main() -> int:
    configure_utf8_stdio()
    args = _parser().parse_args()
    artifact = (args.artifact_root or default_artifact_root()).expanduser()
    if args.dry_run and args.recover_only:
        print("SULDE CODEX INSTALL: FAIL: --dry-run and --recover-only conflict", file=sys.stderr)
        return 2
    if args.recover_only:
        try:
            result = recover_only(kb_home=args.kb_home.expanduser(), codex=args.codex)
        except InstallError as error:
            print(f"SULDE CODEX RECOVERY: FAIL: {error}", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2 if not args.json else None))
        return 0
    if args.dry_run:
        result = {
            "status": "dry-run", "artifact": str(artifact), "kb_home": str(args.kb_home.expanduser()),
            "plugin_version": plugin_version(), "platform": args.platform,
            "bridge_migration_policy": args.bridge_migration_policy,
            "claude_statusline": claude_statusline.observe_claude_statusline(args.kb_home.expanduser(), run_probe=False),
            **({"windows_bridge_migration_preview": bridge_migration.preview_windows_bridge_migrations(
                cache_root=_canonical_cache_root(), active_version=plugin_version(),
                target_plugin_root=artifact / "plugins" / "sulde",
                fallback_plugin_root=ROOT / "integrations" / "codex" / "plugins" / "sulde",
                bridge_relatives=LIVE_SESSION_BRIDGE_FILES, policy=args.bridge_migration_policy,
            )} if args.platform == "windows" else {}),
            "steps": [
                "stage self-contained marketplace into a new persistent path",
                "validate guardian skills, hooks and runtime files",
                "quiesce memory writers, back up and deduplicate the legacy host database into the neutral Sulde home",
                "switch the Codex marketplace/plugin registration",
                "install and verify the stable launcher contract",
                "pin trusted local script effects to exact interpreter, content, and argv contracts outside the workspace",
                "smoke advisory-only Hook delivery without permission decisions, and packaged/stable MCP initialize handshakes",
                "report current interactive advisory delivery as unverified until natural host callbacks are observed",
                "distinguish static Skill catalogue refresh from Hook delivery and native trust",
                "pin the previous cache path to its pre-switch bytes or execute pinned Windows bridge migration",
                "roll back registry and launchers if any proof fails",
            ],
            "writes": 0,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2 if not args.json else None))
        return 0
    try:
        result = install(
            artifact=artifact, kb_home=args.kb_home.expanduser(), codex=args.codex,
            platform=args.platform, bridge_migration_policy=args.bridge_migration_policy,
            task_dispatch=args.task_dispatch,
        )
    except InstallError as error:
        print(f"SULDE CODEX INSTALL: FAIL: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2 if not args.json else None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
