#!/usr/bin/env python3
"""Canonical host capability contract and live-observation projection.

The contract is deliberately smaller than either host's complete hook surface.
It names only the boundaries Sulde relies on for context recovery, human
control, tool supervision, turn reconciliation, and MCP availability.  Build,
install, smoke, and runtime diagnostics must consume this module instead of
maintaining independent required-hook lists.

Signed live observations provide integrity for telemetry that a host adapter
invoked a boundary. They never grant permission, prove Agent compliance or
verify a business effect. Native host permissions remain independent.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import importlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
from typing import Any, Mapping

# MCP loads this module with runpy from another entrypoint directory. Pin our
# sibling runtime imports to this concrete artifact, never to the caller's cwd.
_RUNTIME_DIRECTORY = str(Path(__file__).resolve().parent)
if _RUNTIME_DIRECTORY not in sys.path:
    sys.path.insert(0, _RUNTIME_DIRECTORY)


def _load_sibling(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)


_specs = _load_sibling("host_capability_specs")
CapabilitySpec = _specs.CapabilitySpec
PROVIDERS = _specs.PROVIDERS
_CAPABILITIES = _specs.CAPABILITIES
_ARTIFACT_METADATA = _specs.ARTIFACT_METADATA

CONTRACT_SCHEMA = "sulde-host-capability-contract-v1"
OBSERVATION_SCHEMA = "sulde-host-capability-observation-v1"
PROVENANCE_SCHEMA = "sulde-host-hook-provenance-v1"
CONTRACT_VERSION = 1
OBSERVATION_LOG_NAME = "host-capabilities.jsonl"
HOOK_FAILURE_DIRECTORY = "hook-failures"
HOOK_FAILURE_SCHEMA = "sulde-host-hook-failure-v1"
PROVENANCE_KEY_NAME = "host-provenance.key"
MAX_OBSERVATION_BYTES = 4 * 1024 * 1024
SESSION_OBSERVATION_TTL_SECONDS = _specs.SESSION_OBSERVATION_TTL_SECONDS
PROVIDER_OBSERVATION_TTL_SECONDS = _specs.PROVIDER_OBSERVATION_TTL_SECONDS
OBSERVATION_REFRESH_SECONDS = 60
PROVENANCE_TTL_SECONDS = 120
PROVENANCE_CLOCK_SKEW_SECONDS = 10
TOOL_ROUNDTRIP_MAX_SECONDS = 15 * 60
OBSERVATION_SOURCES = {
    "live_host_hook",
    "synthetic_smoke",
    "managed_l3",
    "unclassified",
}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")
_TRUSTED_OBSERVATION_SOURCES = {"live_host_hook", "managed_l3"}
_TOOL_CALL_EVENTS = {"PreToolUse", "PostToolUse", "PostToolUseFailure"}

OPERATION_SCHEMA = "sulde-host-operations-v1"
OPERATION_OBSERVATION_SCHEMA = "sulde-host-operation-observation-v1"
OPERATIONS = ("files", "terminal", "events", "usage", "cancel", "resume", "mcp", "input")
_OPERATION_IDENTITIES = {"executable_sha256", "parser_sha256", "config_sha256", "artifact_sha256"}


def operation_capabilities(provider: str, *, session_id: str | None = None,
                           identity: Mapping[str, str] | None = None,
                           observations=(), now: datetime | None = None) -> dict[str, Any]:
    """Pure operation facts; callers supply boundary observations, never authority.

    This side projection does not extend the frozen cli-jsonl-v1 config/event
    schemas, run a probe, read another session or infer support from a version.
    A caller must retain the referenced observation; this is not a signed Hook
    receipt, a permission decision or evidence of business-model behavior.
    """
    if provider not in {*PROVIDERS, "adapter:cli-jsonl-v1"}:
        raise HostCapabilityError("unsupported operation provider")
    selected = dict(identity or {})
    if (set(selected) - _OPERATION_IDENTITIES
            or any(not isinstance(v, str) or _SHA256_RE.fullmatch(v) is None for v in selected.values())):
        raise HostCapabilityError("invalid operation content identity")
    if (session_id is not None and (not isinstance(session_id, str) or not session_id
                                   or len(session_id) > 512)):
        raise HostCapabilityError("invalid operation session")
    if not isinstance(observations, (list, tuple)) or len(observations) > 128:
        raise HostCapabilityError("operation observation bound exceeded")
    current = _utc_now(now)
    unsupported = {"files", "terminal", "mcp", "resume"} if provider == "adapter:cli-jsonl-v1" else set()
    capabilities = {}
    invalid = 0
    for operation in OPERATIONS:
        state = "unsupported" if operation in unsupported else "declared"
        result = {"state": state, "support": "unsupported" if operation in unsupported else "declared",
                  "availability": "unsupported" if operation in unsupported else "unknown",
                  "evidence_level": "adapter_contract" if operation in unsupported else "declaration",
                  "scope": "provided_session_observations", "observed_at": None, "source_sha256": None,
                  "provenance": "caller_reported_not_authenticated",
                  "reason": "native_resume_unavailable_use_explicit_new_attempt" if operation == "resume" and operation in unsupported
                            else "adapter_operation_unsupported" if operation in unsupported else "operation_not_observed"}
        matches, stale = [], False
        for row in observations:
            if not isinstance(row, Mapping):
                if operation == OPERATIONS[0]:
                    invalid += 1
                continue
            if row.get("operation") != operation or row.get("provider") != provider:
                continue
            # A current-session claim needs both a selected execution identity
            # and the exact source session, including for an observed refusal.
            if not session_id or row.get("session_id") != session_id:
                continue
            at = _parse_time(row.get("observed_at"))
            if (row.get("schema") != OPERATION_OBSERVATION_SCHEMA or at is None
                    or row.get("availability") not in {"ready", "unavailable", "unsupported", "unknown"}
                    or row.get("evidence_level") not in {"native_operation", "protocol_boundary"}
                    or not isinstance(row.get("source_sha256"), str)
                    or _SHA256_RE.fullmatch(row["source_sha256"]) is None):
                invalid += 1
                continue
            if (not selected or row.get("identity") != selected
                    or not -PROVENANCE_CLOCK_SKEW_SECONDS <= (current - at).total_seconds() <= SESSION_OBSERVATION_TTL_SECONDS):
                stale = True
                continue
            matches.append((at, row))
        if operation not in unsupported and matches:
            at, row = max(matches, key=lambda item: item[0])
            availability = row["availability"]
            result.update(state="observed" if availability != "unknown" else "unknown",
                          availability=availability, evidence_level=row["evidence_level"],
                          observed_at=at.isoformat(), source_sha256=row["source_sha256"],
                          reason="operation_observed" if availability == "ready" else "operation_probe_" + availability)
        elif operation not in unsupported and stale:
            result.update(state="unknown", reason="operation_identity_or_freshness_changed")
        capabilities[operation] = result
    return {"schema": OPERATION_SCHEMA, "provider": provider, "session_id_present": bool(session_id),
            "identity": selected, "identity_coverage": "complete" if set(selected) == _OPERATION_IDENTITIES else "partial",
            "observed_at": max((op["observed_at"] for op in capabilities.values() if op["observed_at"]), default=None),
            "freshness_ttl_seconds": SESSION_OBSERVATION_TTL_SECONDS,
            "operations": capabilities, "invalid_observations": invalid,
            "coverage": "explicit_operation_observations_only", "business_authority": False,
            "provenance": "caller_reported_not_authenticated",
            "authority_transferred": False, "execution_started": False}


class HostCapabilityError(RuntimeError):
    """A host artifact or observation violates the shared capability contract."""


class HostProvenanceError(HostCapabilityError):
    """A claimed live host observation has no valid host-issued proof."""


def _provider(value: str) -> str:
    provider = value.strip().lower()
    if provider not in PROVIDERS:
        raise HostCapabilityError(f"unsupported host provider: {value!r}")
    return provider


def capability_specs(provider: str) -> tuple[CapabilitySpec, ...]:
    return _CAPABILITIES[_provider(provider)]


def capability_contract(provider: str) -> dict[str, Any]:
    host = _provider(provider)
    capabilities = [
        {
            "capability_id": spec.capability_id,
            "hook_events": list(spec.hook_events),
            "entrypoints": list(spec.entrypoints),
            "interactive_gate": spec.interactive_gate,
            "approval_gate": spec.approval_gate,
            "live_scope": spec.live_scope,
        }
        for spec in capability_specs(host)
    ]
    digest = hashlib.sha256(
        json.dumps(
            capabilities,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "schema": CONTRACT_SCHEMA,
        "version": CONTRACT_VERSION,
        "provider": host,
        "sha256": digest,
        "capabilities": capabilities,
    }


def _contract_dependencies(provider: str) -> tuple[str, ...]:
    shared = ("host_capability_specs.py", "host_observation_index.py", "guardian_advisory.py", "windows_secure_store.py",
              "windows_source_io.py", "platform_runtime.py", "process_lifecycle.py", "execution_backend.py", "pipe_readiness.py")
    return shared + (("codex_hook_package.py",) if provider == "codex" else ())


def _identity_paths(root: Path, provider: str) -> list[tuple[str, Path]]:
    host = _provider(provider)
    metadata = _ARTIFACT_METADATA[host]
    paths: list[tuple[str, Path]] = [
        ("descriptor", root / metadata["descriptor"]),
        ("hook_config", _hook_config_path(root, host)),
        ("contract_runtime", root / metadata["contract_runtime"]),
    ]
    if host == "codex" and (root / ".codex-plugin/hook-package.json").exists():
        paths.append(("fixed_hook_binding", root / ".codex-plugin/hook-package.json"))
    runtime_directory = (root / metadata["contract_runtime"]).parent
    for name in _contract_dependencies(host):
        paths.append(("contract_dependency:" + name, runtime_directory / name))
    for spec in capability_specs(host):
        paths.extend(
            (f"{spec.capability_id}:{relative}", root / relative)
            for relative in spec.entrypoints
        )
    return paths


def artifact_identity(root: Path, *, provider: str) -> str:
    """Hash the concrete hook/adapter files that implement one host contract."""
    digest = hashlib.sha256()
    for logical_name, path in sorted(_identity_paths(root, provider)):
        digest.update(logical_name.encode("utf-8"))
        digest.update(b"\0")
        try:
            content = path.read_bytes()
        except OSError:
            content = b"[missing]"
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _runtime_artifact_root(provider: str) -> Path | None:
    host = _provider(provider)
    metadata = _ARTIFACT_METADATA[host]
    module = Path(__file__).resolve()
    for candidate in module.parents:
        if (candidate / metadata["descriptor"]).is_file():
            return candidate
    if host in {"codex", "agy"}:
        # Development checkout: the shared runtime lives at repository root,
        # while the provider adapter is nested under integrations/<host>.
        for candidate in module.parents:
            plugin = candidate / "integrations" / host / "plugins" / "sulde"
            if (plugin / metadata["descriptor"]).is_file():
                return plugin
    return None


def runtime_identity(provider: str) -> str:
    """Identify the exact currently executing host implementation.

    Packaged artifacts use their native layout.  A source checkout maps Codex/AGY
    runtime entrypoints back to repository files so development and tests have
    the same stale-runtime protection as installed plugins.
    """
    host = _provider(provider)
    artifact = _runtime_artifact_root(host)
    module = Path(__file__).resolve()
    if artifact is not None and (
        artifact / _ARTIFACT_METADATA[host]["contract_runtime"]
    ).is_file():
        return artifact_identity(artifact, provider=host)
    if host in {"codex", "agy"} and artifact is not None:
        source_root = module.parents[2]
        digest = hashlib.sha256()
        metadata = _ARTIFACT_METADATA[host]
        hook_path = (
            _hook_config_path(artifact, host)
            if host == "agy"
            else artifact / "hooks.posix.json"
        )
        paths: list[tuple[str, Path]] = [
            ("descriptor", artifact / metadata["descriptor"]),
            ("hook_config", hook_path),
            ("contract_runtime", module),
        ]
        for name in _contract_dependencies(host):
            paths.append(("contract_dependency:" + name, module.parent / name))
        for spec in capability_specs(host):
            for relative in spec.entrypoints:
                path = (
                    source_root / relative.removeprefix("runtime/")
                    if relative.startswith("runtime/")
                    else artifact / relative
                )
                paths.append((f"{spec.capability_id}:{relative}", path))
        for logical_name, path in sorted(paths):
            digest.update(logical_name.encode("utf-8"))
            digest.update(b"\0")
            try:
                content = path.read_bytes()
            except OSError:
                content = b"[missing]"
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
        return digest.hexdigest()
    # This path is intentionally stable but visibly incomplete. Artifact
    # validation will still fail if required files are not packaged.
    return hashlib.sha256(module.read_bytes()).hexdigest()


def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise HostCapabilityError(f"invalid host capability JSON {path}: {error}") from error
    if not isinstance(value, dict):
        raise HostCapabilityError(f"host capability JSON root must be an object: {path}")
    return value


def _hook_commands(registrations: Any, event: str) -> list[str]:
    if not isinstance(registrations, list) or len(registrations) != 1:
        raise HostCapabilityError(
            f"{event} must have exactly one registration path; got "
            f"{len(registrations) if isinstance(registrations, list) else 'invalid'}"
        )
    hooks = registrations[0].get("hooks") if isinstance(registrations[0], dict) else None
    if not isinstance(hooks, list) or not hooks:
        raise HostCapabilityError(f"{event} has no executable hook entries")
    commands = [
        str(row.get("command") or "")
        for row in hooks
        if isinstance(row, dict) and row.get("type") == "command"
    ]
    if not commands:
        raise HostCapabilityError(f"{event} has no command hook")
    return commands


def _hook_config_path(root: Path, provider: str) -> Path:
    if provider == "codex":
        return _load_sibling("codex_hook_package").hook_config(root)
    if provider == "agy":
        installed = root / _ARTIFACT_METADATA["agy"]["hook_config"]
        if installed.exists():
            return installed
        fallback = "hooks.windows.json" if os.name == "nt" else "hooks.posix.json"
        if (root / fallback).exists():
            return root / fallback
        return installed
    return root / _ARTIFACT_METADATA[provider]["hook_config"]


def validate_artifact(root: Path, *, provider: str) -> dict[str, Any]:
    """Validate one staged/installed artifact against the single host contract."""
    host = _provider(provider)
    artifact = root.expanduser().resolve()
    metadata = _ARTIFACT_METADATA[host]
    descriptor = _read_object(artifact / metadata["descriptor"])
    # Hosts discover hooks from their standard path. Re-introducing an
    # explicit descriptor field would create a second registration path.
    if "hooks" in descriptor:
        raise HostCapabilityError(
            f"{host} descriptor must not explicitly register hooks; use the standard path only"
        )
    if host == "codex":
        read_binding = _load_sibling("codex_hook_package").read_binding
        try:
            read_binding(artifact)
        except (OSError, ValueError) as error:
            raise HostCapabilityError(str(error)) from error
    hook_document = _read_object(_hook_config_path(artifact, host))
    hooks = hook_document if host == "agy" else hook_document.get("hooks")
    if not isinstance(hooks, dict):
        raise HostCapabilityError(f"{host} hook configuration has no hooks object")
    runtime_contract = artifact / metadata["contract_runtime"]
    if not runtime_contract.is_file():
        raise HostCapabilityError(
            f"{host} artifact is missing its capability contract runtime: {runtime_contract}"
        )
    missing_dependencies = [name for name in _contract_dependencies(host)
                            if not (runtime_contract.parent / name).is_file()]
    if missing_dependencies:
        raise HostCapabilityError(
            f"{host} artifact is missing contract dependencies: " + ", ".join(missing_dependencies)
        )

    evidence: dict[str, dict[str, Any]] = {}
    for spec in capability_specs(host):
        missing = [relative for relative in spec.entrypoints if not (artifact / relative).is_file()]
        if missing:
            raise HostCapabilityError(
                f"{host} capability {spec.capability_id} is missing entrypoints: "
                + ", ".join(missing)
            )
        declared_events: list[str] = []
        for event, fragments in spec.command_fragments:
            commands = (
                _specs.agy_hook_commands(hook_document, event, HostCapabilityError)
                if host == "agy"
                else _hook_commands(hooks.get(event), event)
            )
            for fragment in fragments:
                if not any(fragment in command for command in commands):
                    raise HostCapabilityError(
                        f"{host} capability {spec.capability_id} hook {event} "
                        f"does not route through {fragment!r}"
                    )
            declared_events.append(event)
        evidence[spec.capability_id] = {
            "declared": True,
            "packaged": True,
            "hook_events": list(spec.hook_events),
            "validated_hook_events": declared_events,
            "entrypoint_count": len(spec.entrypoints),
            "interactive_gate": spec.interactive_gate,
            "approval_gate": spec.approval_gate,
            "live_scope": spec.live_scope,
        }
    contract = capability_contract(host)
    return {
        "schema": CONTRACT_SCHEMA,
        "version": CONTRACT_VERSION,
        "provider": host,
        "status": "artifact_ready",
        "contract_sha256": contract["sha256"],
        "runtime_sha256": artifact_identity(artifact, provider=host),
        "capabilities": evidence,
    }


def default_kb_home() -> Path:
    configured = os.environ.get("SULDE_KB_HOME")
    if configured:
        return Path(configured).expanduser()
    if os.environ.get("SULDE_TEST_MODE", "").strip().lower() in {"1", "true", "yes", "on"}:
        raise HostCapabilityError(
            "SULDE_TEST_MODE requires an explicit SULDE_KB_HOME; refusing the default production KB"
        )
    return _load_sibling("sulde_paths").kb_home()


def observation_path(home: Path) -> Path:
    return home / OBSERVATION_LOG_NAME


def hook_failure_path(home: Path) -> Path:
    return home / "runtime" / HOOK_FAILURE_DIRECTORY


def provenance_key_path(home: Path) -> Path:
    return home / "runtime" / PROVENANCE_KEY_NAME


def _canonical_workspace(value: Any) -> str:
    if not isinstance(value, (str, os.PathLike)) or not str(value).strip():
        return ""
    try:
        current = Path(value).expanduser().resolve()
        if current.is_file():
            current = current.parent
        for candidate in (current, *current.parents):
            if (candidate / ".git").exists() or (candidate / ".sulde-config.yaml").is_file():
                return str(candidate)
        return str(current)
    except (OSError, RuntimeError, ValueError):
        return os.path.abspath(os.path.expanduser(str(value)))


def workspace_identifier(value: Any) -> str:
    normalized = _canonical_workspace(value)
    if not normalized:
        return ""
    return "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]


def _call_id_sha256(hook_event: str, value: Any) -> str:
    """Return a non-reversible correlation key for a host tool lifecycle."""
    if hook_event not in _TOOL_CALL_EVENTS:
        return ""
    call_id = str(value or "").strip()
    if not call_id or len(call_id) > 1024:
        return ""
    return hashlib.sha256(call_id.encode("utf-8")).hexdigest()


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _utc_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise HostCapabilityError("host observation clock must be timezone-aware")
    return current.astimezone(timezone.utc)


def _resolved(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return Path(os.path.abspath(os.path.expanduser(str(path))))


def _assert_test_write_isolated(target_home: Path, *, explicit_home: bool) -> None:
    """Fail fast if a test attempts to append under the production KB tree."""
    if os.environ.get("SULDE_TEST_MODE", "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return
    if not explicit_home and not os.environ.get("SULDE_KB_HOME"):
        raise HostCapabilityError(
            "SULDE_TEST_MODE requires an explicit observation home"
        )
    production_value = os.environ.get("SULDE_PRODUCTION_KB_HOME", "").strip()
    if not production_value:
        return
    production = _resolved(Path(production_value))
    target = _resolved(target_home)
    if target == production or production in target.parents:
        raise HostCapabilityError(
            f"test observation refused under production KB: {target}"
        )


def _read_provenance_key(home: Path) -> bytes:
    path = provenance_key_path(home)
    descriptor = -1
    windows_parent = None
    try:
        if os.name == "nt":
            windows_parent = _load_sibling("windows_secure_store").Directory(path.parent)
            descriptor = windows_parent.open(path.name, os.O_RDONLY)
        else:
            path_metadata = path.lstat()
            if stat.S_ISLNK(path_metadata.st_mode):
                raise HostProvenanceError("host provenance key must not be a symlink")
            flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_BINARY", 0)
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(path, flags)
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or stat.S_IMODE(metadata.st_mode) & 0o077
                or (hasattr(os, "getuid") and metadata.st_uid != os.getuid())
            ):
                raise HostProvenanceError("host provenance key permissions are not private")
        chunks: list[bytes] = []
        remaining = 33
        while remaining:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        value = b"".join(chunks)
        if windows_parent is not None:
            windows_parent.validate_leaf(descriptor, path.name)
    except HostProvenanceError:
        raise
    except OSError as error:
        raise HostProvenanceError("host provenance key is unavailable") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if windows_parent is not None:
            windows_parent.close()
    if len(value) != 32:
        raise HostProvenanceError("host provenance key has invalid length")
    return value


def provision_provenance_key(home: Path) -> Path:
    """Provision the local host-adapter key with private permissions.

    A host adapter may initialize telemetry on first use. This key is only
    local observation integrity, never permission or a human-decision receipt.
    """
    target_home = home.expanduser()
    _assert_test_write_isolated(target_home, explicit_home=True)
    path = provenance_key_path(target_home)
    if os.name == "nt":
        ensure_private_directory = _load_sibling("windows_secure_store").ensure_private_directory
        home_directory = ensure_private_directory(target_home)
        home_directory.close()
        directory = ensure_private_directory(path.parent)
        try:
            try:
                _read_provenance_key(target_home)
                return path
            except HostProvenanceError:
                if os.path.lexists(path):
                    _read_provenance_key(target_home)
                    return path
            try:
                directory.publish(path.name, secrets.token_bytes(32))
            except FileExistsError:
                _read_provenance_key(target_home)
            return path
        finally:
            directory.close()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        _read_provenance_key(target_home)
        return path
    except HostProvenanceError:
        if os.path.lexists(path):
            # A concurrent publisher may have appeared after our first
            # FileNotFound. Re-read it once: a complete private winner is
            # accepted, while malformed/symlink authority is never replaced.
            _read_provenance_key(target_home)
            return path
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{PROVENANCE_KEY_NAME}.",
        dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        os.chmod(temporary, 0o600)
        key = secrets.token_bytes(32)
        written = os.write(descriptor, key)
        if written != len(key):
            raise OSError("host provenance key write was incomplete")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    try:
        # Hard-link publication is atomic and cannot overwrite another
        # install/bridge process that won the same initialization race.
        os.link(temporary, path)
    except FileExistsError:
        _read_provenance_key(target_home)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return path


def _provenance_payload(value: Mapping[str, Any]) -> bytes:
    unsigned = {key: item for key, item in value.items() if key != "signature"}
    return json.dumps(
        unsigned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def issue_host_provenance(
    *,
    provider: str,
    hook_event: str,
    session_id: str = "",
    workspace: Any = "",
    call_id: str = "",
    source: str = "live_host_hook",
    loaded_module_generation: str = "",
    artifact_generation: str = "",
    home: Path,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Issue short-lived telemetry integrity proof, never permission authority."""
    host = _provider(provider)
    _spec_for_hook(host, hook_event)
    if source not in _TRUSTED_OBSERVATION_SOURCES:
        raise HostProvenanceError("only trusted live sources receive host provenance")
    current = _utc_now(now)
    key = _read_provenance_key(home.expanduser())
    proof: dict[str, Any] = {
        "schema": PROVENANCE_SCHEMA,
        "provider": host,
        "hook_event": hook_event,
        "runtime_sha256": runtime_identity(host),
        "session_id": str(session_id or "")[:256],
        "workspace_id": workspace_identifier(workspace),
        "source": source,
        "issued_at": current.isoformat(),
        "expires_at": (current + timedelta(seconds=PROVENANCE_TTL_SECONDS)).isoformat(),
        "nonce": secrets.token_hex(16),
    }
    loaded_generation = str(loaded_module_generation or "").strip()
    artifact = str(artifact_generation or "").strip()
    if bool(loaded_generation) != bool(artifact):
        raise HostProvenanceError(
            "loaded module and artifact generation must be issued together"
        )
    if loaded_generation:
        proof["loaded_module_generation"] = loaded_generation
        proof["artifact_generation"] = artifact
    call_id_sha256 = _call_id_sha256(hook_event, call_id)
    if call_id_sha256:
        proof["call_id_sha256"] = call_id_sha256
    proof["signature"] = hmac.new(
        key,
        _provenance_payload(proof),
        hashlib.sha256,
    ).hexdigest()
    return proof


def verify_host_provenance(
    proof: Any,
    *,
    provider: str,
    hook_event: str,
    session_id: str,
    workspace: Any,
    call_id: str = "",
    source: str,
    home: Path,
    now: datetime | None = None,
    runtime_sha256: str | None = None,
    loaded_module_generation: str | None = None,
    artifact_generation: str | None = None,
) -> dict[str, Any]:
    """Verify exact binding, generation, signature, and issuance freshness."""
    if not isinstance(proof, Mapping):
        raise HostProvenanceError("live host observation is missing signed provenance")
    host = _provider(provider)
    current = _utc_now(now)
    expected_runtime = runtime_sha256 or runtime_identity(host)
    expected = {
        "schema": PROVENANCE_SCHEMA,
        "provider": host,
        "hook_event": hook_event,
        "runtime_sha256": expected_runtime,
        "session_id": str(session_id or "")[:256],
        "workspace_id": workspace_identifier(workspace),
        "source": source,
    }
    if loaded_module_generation is not None or artifact_generation is not None:
        if not loaded_module_generation or not artifact_generation:
            raise HostProvenanceError(
                "loaded module and artifact generation must be verified together"
            )
        expected["loaded_module_generation"] = loaded_module_generation
        expected["artifact_generation"] = artifact_generation
    for name, value in expected.items():
        if proof.get(name) != value:
            raise HostProvenanceError(f"host provenance {name} binding mismatch")
    expected_call_id = _call_id_sha256(hook_event, call_id)
    if str(proof.get("call_id_sha256") or "") != expected_call_id:
        raise HostProvenanceError("host provenance call_id binding mismatch")
    nonce = str(proof.get("nonce") or "")
    signature = str(proof.get("signature") or "")
    issued = _parse_time(proof.get("issued_at"))
    expires = _parse_time(proof.get("expires_at"))
    if _HEX_32_RE.fullmatch(nonce) is None or _SHA256_RE.fullmatch(signature) is None:
        raise HostProvenanceError("host provenance token shape is invalid")
    if issued is None or expires is None or expires <= issued:
        raise HostProvenanceError("host provenance time window is invalid")
    if (expires - issued).total_seconds() > PROVENANCE_TTL_SECONDS:
        raise HostProvenanceError("host provenance lifetime exceeds policy")
    skew = timedelta(seconds=PROVENANCE_CLOCK_SKEW_SECONDS)
    if current < issued - skew or current > expires + skew:
        raise HostProvenanceError("host provenance is not fresh")
    expected_signature = hmac.new(
        _read_provenance_key(home.expanduser()),
        _provenance_payload(proof),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(signature, expected_signature):
        raise HostProvenanceError("host provenance signature mismatch")
    return dict(proof)


def _stored_provenance_valid(row: Mapping[str, Any], home: Path) -> bool:
    source = str(row.get("source") or "")
    if source not in _TRUSTED_OBSERVATION_SOURCES:
        return True
    proof = row.get("provenance")
    if not isinstance(proof, Mapping):
        return False
    for name in (
        "provider",
        "hook_event",
        "runtime_sha256",
        "session_id",
        "workspace_id",
        "source",
    ):
        if proof.get(name) != row.get(name):
            return False
    generation_fields = ("loaded_module_generation", "artifact_generation")
    if any(proof.get(name) or row.get(name) for name in generation_fields):
        if not all(
            isinstance(proof.get(name), str)
            and bool(str(proof.get(name)).strip())
            and proof.get(name) == row.get(name)
            for name in generation_fields
        ):
            return False
    proof_call_id = str(proof.get("call_id_sha256") or "")
    row_call_id = str(row.get("call_id_sha256") or "")
    if proof_call_id != row_call_id or (
        proof_call_id and _SHA256_RE.fullmatch(proof_call_id) is None
    ):
        return False
    if proof.get("schema") != PROVENANCE_SCHEMA:
        return False
    issued = _parse_time(proof.get("issued_at"))
    expires = _parse_time(proof.get("expires_at"))
    observed = _parse_time(row.get("at"))
    signature = str(proof.get("signature") or "")
    nonce = str(proof.get("nonce") or "")
    if (
        issued is None
        or expires is None
        or observed is None
        or expires <= issued
        or (expires - issued).total_seconds() > PROVENANCE_TTL_SECONDS
        or _SHA256_RE.fullmatch(signature) is None
        or _HEX_32_RE.fullmatch(nonce) is None
    ):
        return False
    skew = timedelta(seconds=PROVENANCE_CLOCK_SKEW_SECONDS)
    if observed < issued - skew or observed > expires + skew:
        return False
    try:
        expected = hmac.new(
            _read_provenance_key(home),
            _provenance_payload(proof),
            hashlib.sha256,
        ).hexdigest()
    except HostProvenanceError:
        return False
    return hmac.compare_digest(signature, expected)


def _spec_for_hook(provider: str, hook_event: str) -> CapabilitySpec:
    for spec in capability_specs(provider):
        if hook_event in spec.hook_events:
            return spec
    raise HostCapabilityError(
        f"{provider} hook {hook_event!r} is outside the Sulde host capability contract"
    )


_CAPABILITY_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "schema",
    "contract_version",
    "provider",
    "runtime_sha256",
    "session_id",
    "workspace_id",
    "capability_id",
    "hook_event",
    "source",
    "outcome",
    "loaded_module_generation",
    "artifact_generation",
)
_TAIL_PROBE_BYTES = 64 * 1024


def capability_fingerprint(row: Mapping[str, Any], *, include_call_id: bool = False) -> str:
    """Return canonical SHA-256 hash of normalized host capability fields."""
    fields = _CAPABILITY_FINGERPRINT_FIELDS + (("call_id_sha256",) if include_call_id else ())
    normalized = {key: row.get(key) for key in fields if row.get(key) is not None}
    return hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _last_observation_state(home: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read the last JSON line of host-capabilities.jsonl in O(1) bounded bytes.

    Returns ``(last_row, log_healthy)``; missing, empty, or corrupted tails yield
    ``(None, False)`` so callers always append a fresh observation row.
    """
    target = observation_path(home)
    windows_parent = None
    descriptor = -1
    try:
        if os.name == "nt":
            ws = _load_sibling("windows_secure_store")
            windows_parent = ws.Directory(target.parent)
            descriptor = windows_parent.open(target.name, os.O_RDONLY)
        else:
            descriptor = os.open(
                target,
                os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0),
            )
        st = os.fstat(descriptor)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            return None, False
        offset = max(0, st.st_size - _TAIL_PROBE_BYTES)
        os.lseek(descriptor, offset, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = st.st_size - offset
        while remaining > 0:
            chunk = os.read(descriptor, min(remaining, 16384))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return None, False
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if windows_parent is not None:
            windows_parent.close()

    if not raw.endswith(b"\n"):
        return None, False
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return None, False
    try:
        parsed = json.loads(lines[-1].decode("utf-8"))
    except (UnicodeError, ValueError, TypeError):
        return None, False
    if not isinstance(parsed, dict) or parsed.get("schema") != OBSERVATION_SCHEMA:
        return None, False
    if not _valid_observation(parsed, home):
        return None, False
    return parsed, True


def _has_hook_failure_since(
    home: Path,
    *,
    provider: str,
    session_id: str,
    hook_event: str,
    since: datetime,
    now: datetime,
    call_id_sha256: str = "",
) -> bool:
    """Return True when a recent hook-failure receipt requires emitting recovery telemetry."""
    failure_dir = hook_failure_path(home)
    try:
        if not failure_dir.is_dir():
            return False
        raw_entries = list(failure_dir.glob("*.json"))
    except OSError:
        return False
    if not raw_entries:
        return False
    sortable: list[tuple[int, Path]] = []
    for path in raw_entries:
        try:
            sortable.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    sortable.sort(key=lambda item: item[0], reverse=True)
    for _mtime, path in sortable[:64]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("provider") != provider or payload.get("hook_event") != hook_event:
            continue
        if session_id and payload.get("session_id") != session_id:
            continue
        failed_at = _parse_time(payload.get("at"))
        if failed_at is None:
            continue
        if failed_at >= since:
            return True
        if (
            call_id_sha256
            and payload.get("call_id_sha256") == call_id_sha256
            and 0 <= (now - failed_at).total_seconds() <= SESSION_OBSERVATION_TTL_SECONDS
        ):
            return True
    return False


def _observation_refresh_window(hook_event: str) -> int | None:
    if hook_event == "SessionStart":
        return None
    if hook_event == "UserPromptSubmit":
        return OBSERVATION_REFRESH_SECONDS
    if hook_event == "MCPInitialize":
        return max(OBSERVATION_REFRESH_SECONDS, PROVIDER_OBSERVATION_TTL_SECONDS // 2)
    return max(OBSERVATION_REFRESH_SECONDS, SESSION_OBSERVATION_TTL_SECONDS // 2)


def _append_observation(home: Path, row: Mapping[str, Any]) -> None:
    target = observation_path(home)
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    windows_parent = None
    if os.name == "nt":
        ws = _load_sibling("windows_secure_store")
        windows_parent = ws.Directory(target.parent)
        try:
            descriptor = windows_parent.open(target.name, os.O_APPEND | os.O_CREAT | os.O_WRONLY)
        except BaseException:
            windows_parent.close()
            raise
    else:
        descriptor = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NONBLOCK
                             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("host observation destination is not a regular file")
        view = memoryview(encoded)
        while view:
            if windows_parent is not None:
                written = ws.append(descriptor, view)
            else:
                written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("host observation append made no progress")
            view = view[written:]
        if windows_parent is not None:
            windows_parent.validate_leaf(descriptor, target.name)
    finally:
        os.close(descriptor)
        if windows_parent is not None:
            windows_parent.close()


def _hook_failure_digest(value: Mapping[str, Any]) -> str:
    unsigned = {
        key: item for key, item in value.items() if key != "integrity_sha256"
    }
    return hashlib.sha256(
        json.dumps(
            unsigned,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _is_reparse_point(path: Path, metadata: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    is_junction = getattr(os.path, "isjunction", None)
    return bool(
        (reparse_flag and (getattr(metadata, "st_file_attributes", 0) & reparse_flag))
        or (callable(is_junction) and is_junction(path))
    )


def record_hook_failure(
    *,
    provider: str,
    hook_event: str,
    stage: str,
    error_kind: str,
    session_id: str = "",
    workspace: Any = "",
    call_id: str = "",
    exit_code: int | None = None,
    loaded_module_generation: str = "",
    artifact_generation: str = "",
    home: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Persist one redacted, non-authorizing Hook failure receipt.

    Receipts intentionally live outside the intent/effect ledgers. They prove
    only that audit delivery was inconclusive, never that the tool succeeded or
    that no side effect occurred. One file per stable id makes concurrent
    retries idempotent without sharing a journal lock with Guardian policy.
    """
    host = _provider(provider)
    _spec_for_hook(host, hook_event)
    if stage not in {"wrapper", "bridge", "adapter", "runtime"}:
        raise HostCapabilityError("hook failure stage is invalid")
    failure_kind = re.sub(r"[^a-zA-Z0-9_.:-]+", "_", str(error_kind or "unknown"))[:96]
    target_home = (home if home is not None else default_kb_home()).expanduser()
    _assert_test_write_isolated(target_home, explicit_home=home is not None)
    current = _utc_now(now)
    call_id_sha256 = _call_id_sha256(hook_event, call_id)
    identity: dict[str, Any] = {
        "provider": host,
        "hook_event": hook_event,
        "stage": stage,
        "error_kind": failure_kind or "unknown",
        "session_id": str(session_id or "")[:256],
        "workspace_id": workspace_identifier(workspace),
        "call_id_sha256": call_id_sha256,
        "loaded_module_generation": str(loaded_module_generation or "")[:256],
        "artifact_generation": str(artifact_generation or "")[:512],
        "exit_code": exit_code if isinstance(exit_code, int) else None,
    }
    if not call_id_sha256:
        # A host event without a call id remains observable, but repeated
        # failures are coalesced only inside a bounded minute rather than for
        # the lifetime of a session.
        identity["minute_bucket"] = current.strftime("%Y-%m-%dT%H:%MZ")
    failure_id = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    row: dict[str, Any] = {
        "schema": HOOK_FAILURE_SCHEMA,
        "failure_id": failure_id,
        "at": current.isoformat(),
        **identity,
        "outcome": "inconclusive",
        "effect_claim": "none",
        "authority": "telemetry_only",
    }
    row["integrity_sha256"] = _hook_failure_digest(row)
    directory = hook_failure_path(target_home)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        metadata = directory.lstat()
    except OSError as error:
        raise HostCapabilityError("hook failure receipt directory is unavailable") from error
    if (
        stat.S_ISLNK(metadata.st_mode)
        or _is_reparse_point(directory, metadata)
        or not stat.S_ISDIR(metadata.st_mode)
        or (os.name != "nt" and stat.S_IMODE(metadata.st_mode) & 0o077)
        or (os.name != "nt" and hasattr(os, "getuid") and metadata.st_uid != os.getuid())
    ):
        raise HostCapabilityError("hook failure receipt directory is unsafe")
    path = directory / f"{failure_id}.json"
    encoded = (
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{failure_id}.",
        dir=directory,
    )
    temporary = Path(temporary_name)
    try:
        try:
            os.chmod(temporary, 0o600)
            view = memoryview(encoded)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("hook failure receipt write made no progress")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        try:
            # Publish only complete fsynced bytes. A concurrent identical
            # writer either wins this publish or reads the complete winner.
            (os.rename if os.name == "nt" else os.link)(temporary, path)
        except FileExistsError:
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as error:
                raise HostCapabilityError(
                    "existing hook failure receipt is invalid"
                ) from error
            if (
                not isinstance(existing, dict)
                or existing.get("failure_id") != failure_id
                or existing.get("integrity_sha256")
                != _hook_failure_digest(existing)
            ):
                raise HostCapabilityError(
                    "existing hook failure receipt failed integrity"
                )
            return existing
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return row


def _read_hook_failures(home: Path) -> tuple[list[dict[str, Any]], int]:
    directory = hook_failure_path(home)
    try:
        metadata = directory.lstat()
    except OSError:
        return [], 0
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode) or _is_reparse_point(directory, metadata):
        return [], 1
    rows: list[dict[str, Any]] = []
    invalid = 0
    try:
        paths = sorted(directory.glob("*.json"))[-500:]
    except OSError:
        return [], 1
    for path in paths:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            invalid += 1
            continue
        if (
            not isinstance(row, dict)
            or row.get("schema") != HOOK_FAILURE_SCHEMA
            or row.get("outcome") != "inconclusive"
            or row.get("effect_claim") != "none"
            or row.get("authority") != "telemetry_only"
            or row.get("failure_id") != path.stem
            or row.get("integrity_sha256") != _hook_failure_digest(row)
            or _parse_time(row.get("at")) is None
        ):
            invalid += 1
            continue
        rows.append(row)
    return rows, invalid


def hook_failure_projection(
    home: Path,
    *,
    provider: str | None = None,
    session_id: str | None = None,
    workspace: Any = None,
) -> dict[str, Any]:
    """Return an idempotent, read-only settlement view of Hook failures."""
    failures, invalid = _read_hook_failures(home.expanduser())
    observations, observation_invalid = _read_tail(observation_path(home.expanduser()))
    selected_provider = _provider(provider) if provider else ""
    selected_session = str(session_id or "")
    selected_workspace = workspace_identifier(workspace) if workspace is not None else ""
    recovered_at: dict[tuple[str, ...], datetime] = {}
    for row in observations:
        if (
            row.get("source") not in _TRUSTED_OBSERVATION_SOURCES
            or not row.get("call_id_sha256")
        ):
            continue
        observed_at = _parse_time(row.get("at"))
        if observed_at is None:
            continue
        key = (
            str(row.get("provider") or ""),
            str(row.get("session_id") or ""),
            str(row.get("workspace_id") or ""),
            str(row.get("hook_event") or ""),
            str(row.get("call_id_sha256") or ""),
            str(row.get("loaded_module_generation") or ""),
            str(row.get("artifact_generation") or ""),
        )
        if observed_at > recovered_at.get(key, datetime.min.replace(tzinfo=timezone.utc)):
            recovered_at[key] = observed_at
    current: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    recovered = 0
    for row in failures:
        key = (
            str(row.get("provider") or ""),
            str(row.get("session_id") or ""),
            str(row.get("workspace_id") or ""),
            str(row.get("hook_event") or ""),
            str(row.get("call_id_sha256") or ""),
            str(row.get("loaded_module_generation") or ""),
            str(row.get("artifact_generation") or ""),
        )
        failed_at = _parse_time(row.get("at"))
        status = (
            "callback_recovered"
            if row.get("call_id_sha256")
            and failed_at is not None
            and recovered_at.get(key, datetime.min.replace(tzinfo=timezone.utc))
            > failed_at
            else "inconclusive"
        )
        if status == "callback_recovered":
            recovered += 1
        summary = {
            "failure_id": row["failure_id"],
            "at": row["at"],
            "hook_event": row["hook_event"],
            "stage": row["stage"],
            "error_kind": row["error_kind"],
            "status": status,
            "effect_outcome": "inconclusive",
            "loaded_module_generation": row.get("loaded_module_generation") or "unknown",
            "artifact_generation": row.get("artifact_generation") or "unknown",
        }
        is_current = (
            (not selected_provider or row.get("provider") == selected_provider)
            and (not selected_session or row.get("session_id") == selected_session)
            and (not selected_workspace or row.get("workspace_id") == selected_workspace)
        )
        (current if is_current else other).append(summary)
    return {
        "schema": "sulde-host-hook-failure-projection-v1",
        "status": "invalid" if invalid else "observed" if current else "clear",
        "authority": "telemetry_only_not_effect_truth",
        "current_lane": current[-20:],
        "current_lane_total": len(current),
        "other_lanes_total": len(other),
        "callback_recovered_total": recovered,
        "invalid_receipts": invalid,
        "invalid_observations": observation_invalid,
    }


def record_observation(
    *,
    provider: str,
    hook_event: str,
    session_id: str = "",
    workspace: Any = "",
    call_id: str = "",
    source: str | None = None,
    home: Path | None = None,
    provenance: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Append non-authorizing telemetry that a host boundary was invoked."""
    host = _provider(provider)
    spec = _spec_for_hook(host, hook_event)
    target_home = (home if home is not None else default_kb_home()).expanduser()
    _assert_test_write_isolated(target_home, explicit_home=home is not None)
    current = _utc_now(now)
    observation_source = str(
        source or os.environ.get("SULDE_HOOK_OBSERVATION_SOURCE") or "unclassified"
    ).strip()
    if observation_source not in OBSERVATION_SOURCES:
        observation_source = "unclassified"
    verified_provenance: dict[str, Any] | None = None
    if observation_source in _TRUSTED_OBSERVATION_SOURCES:
        proof_loaded_generation = (
            str(provenance.get("loaded_module_generation") or "")
            if isinstance(provenance, Mapping)
            and "loaded_module_generation" in provenance
            else None
        )
        proof_artifact_generation = (
            str(provenance.get("artifact_generation") or "")
            if isinstance(provenance, Mapping) and "artifact_generation" in provenance
            else None
        )
        verified_provenance = verify_host_provenance(
            provenance,
            provider=host,
            hook_event=hook_event,
            session_id=str(session_id or ""),
            workspace=workspace,
            call_id=call_id,
            source=observation_source,
            home=target_home,
            now=current,
            loaded_module_generation=proof_loaded_generation,
            artifact_generation=proof_artifact_generation,
        )
    row: dict[str, Any] = {
        "schema": OBSERVATION_SCHEMA,
        "contract_version": CONTRACT_VERSION,
        "at": current.isoformat(),
        "provider": host,
        "runtime_sha256": runtime_identity(host),
        "session_id": str(session_id or "")[:256],
        "workspace_id": workspace_identifier(workspace),
        "capability_id": spec.capability_id,
        "hook_event": hook_event,
        "source": observation_source,
        "outcome": "observed",
    }
    call_id_sha256 = _call_id_sha256(hook_event, call_id)
    if call_id_sha256:
        row["call_id_sha256"] = call_id_sha256
    if verified_provenance is not None:
        row["provenance"] = verified_provenance
        if verified_provenance.get("loaded_module_generation"):
            row["loaded_module_generation"] = verified_provenance[
                "loaded_module_generation"
            ]
            row["artifact_generation"] = verified_provenance[
                "artifact_generation"
            ]
    # Readiness needs proof that a boundary exists, not a duplicate audit row
    # for every tool call. Deduplicate by normalized capability fingerprint hash
    # so host-capabilities.jsonl appends only when capability state changes,
    # freshness requires refresh, a Stop turn boundary intervened, or the log
    # is empty/corrupt.
    index_session = "@provider" if spec.live_scope == "provider" else str(row["session_id"])
    existing_rows, _index = _read_session_observations(target_home, host, index_session)
    last_row, log_healthy = _last_observation_state(target_home)
    refresh_rows = existing_rows
    if hook_event == "Stop":
        prompt_boundaries = [
            observed for item in existing_rows
            if item.get("hook_event") in {"UserPromptSubmit", "PreInvocation"}
            and item.get("source") in _TRUSTED_OBSERVATION_SOURCES
            and (observed := _parse_time(item.get("at"))) is not None
        ]
        if prompt_boundaries:
            boundary = max(prompt_boundaries)
            refresh_rows = [
                item for item in existing_rows
                if (observed := _parse_time(item.get("at"))) is not None
                and observed > boundary
            ]
    elif hook_event in {
        "UserPromptSubmit",
        "PreInvocation",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "PostInvocation",
    }:
        stop_boundaries = [
            observed for item in existing_rows
            if item.get("hook_event") == "Stop"
            and item.get("source") in _TRUSTED_OBSERVATION_SOURCES
            and (observed := _parse_time(item.get("at"))) is not None
        ]
        if stop_boundaries:
            boundary = max(stop_boundaries)
            refresh_rows = [
                item for item in existing_rows
                if (observed := _parse_time(item.get("at"))) is not None
                and observed > boundary
            ]
    need_call_corr = bool(
        call_id_sha256
        and _verified_tool_roundtrip(
            refresh_rows,
            provider=host,
            runtime_sha256=str(row["runtime_sha256"]),
            session_id=str(row["session_id"]),
            workspace_id=str(row["workspace_id"]),
            now=current,
        ) is None
    )
    cand_fp = capability_fingerprint(row, include_call_id=need_call_corr)
    refresh_window = _observation_refresh_window(hook_event)
    if log_healthy:
        candidates = list(reversed(refresh_rows))
        if last_row is not None and (not candidates or candidates[0].get("event_id") != last_row.get("event_id")):
            last_at = _parse_time(last_row.get("at"))
            if hook_event in {"SessionStart", "MCPInitialize"} or not existing_rows or (
                last_at is not None
                and not any(
                    item.get("hook_event") == "Stop"
                    and (obs := _parse_time(item.get("at"))) is not None
                    and obs >= last_at
                    for item in existing_rows
                )
            ):
                candidates.insert(0, last_row)
        for existing in candidates:
            if capability_fingerprint(existing, include_call_id=need_call_corr) == cand_fp:
                observed_at = _parse_time(existing.get("at"))
                if (
                    observed_at is not None
                    and (
                        refresh_window is None
                        or 0 <= (current - observed_at).total_seconds() < refresh_window
                    )
                    and not _has_hook_failure_since(
                        target_home,
                        provider=host,
                        session_id=str(row["session_id"]),
                        hook_event=hook_event,
                        since=observed_at,
                        now=current,
                        call_id_sha256=call_id_sha256,
                    )
                ):
                    if _index.get("status") != "verified":
                        _publish_session_observations(target_home, host, index_session)
                    return existing
                break
    row["event_id"] = hashlib.sha256(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    _append_observation(target_home, row)
    _publish_session_observations(target_home, host, index_session)
    return row


def record_hook_delivery(
    payload: Mapping[str, Any], *, provider: str, hook_event: str, home: Path,
) -> bool:
    """Record an actual advisory entry, not a caller-supplied completion proof.

    Shared Hook entrypoints own this call. Reuse the signed per-session stream
    and bounded index so cold starts work without a contract or install receipt.
    Explicit synthetic/unknown source labels never become live observations.
    """
    try:
        session = payload.get("session_id") or payload.get("sessionId")
        if not session and provider == "codex":
            session = os.environ.get("CODEX_THREAD_ID")
        workspace = payload.get("cwd")
        if (not isinstance(session, str) or not session.strip()
                or not isinstance(workspace, str) or not workspace.strip()):
            return False
        source = (os.environ.get("SULDE_HOOK_OBSERVATION_SOURCE")
                  or payload.get("sulde_observation_source") or "live_host_hook")
        if source not in {"live_host_hook", "synthetic_smoke"}:
            source = "unclassified"
        call = str(payload.get("call_id") or payload.get("toolUseId")
                   or payload.get("tool_use_id") or payload.get("callId") or "")
        loaded_gen = str(os.environ.get("SULDE_LOADED_MODULE_GENERATION") or "").strip()[:256]
        artifact_gen = str(os.environ.get("SULDE_ARTIFACT_GENERATION") or "").strip()[:512]
        if not (loaded_gen and artifact_gen):
            loaded_gen, artifact_gen = "", ""
        proof = None
        if source == "live_host_hook":
            provision_provenance_key(home)
            proof = issue_host_provenance(
                provider=provider, hook_event=hook_event, session_id=session,
                workspace=workspace, call_id=call,
                loaded_module_generation=loaded_gen, artifact_generation=artifact_gen,
                home=home,
            )
        record_observation(provider=provider, hook_event=hook_event, session_id=session,
                           workspace=workspace, call_id=call, source=source, home=home, provenance=proof)
        return True
    except (HostCapabilityError, OSError, UnicodeError, ValueError, TypeError):
        return False


def record_mcp_initialize(
    *,
    provider: str,
    hook_event: str = "MCPInitialize",
    source: str | None = None,
    home: Path | None = None,
    provenance: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record a provider-scoped MCPInitialize boundary with signed provenance for live hosts.

    Mirrors ``record_hook_delivery``: live MCP servers launched by a built-in host
    default to ``live_host_hook`` backed by an HMAC-signed provenance proof, while
    explicit ``synthetic_smoke`` or unknown/canary labels never elevate to live.
    """
    if hook_event != "MCPInitialize":
        raise HostCapabilityError("record_mcp_initialize only accepts MCPInitialize")
    host = _provider(provider)
    target_home = (home if home is not None else default_kb_home()).expanduser()
    _assert_test_write_isolated(target_home, explicit_home=home is not None)
    raw_source = source if source is not None else os.environ.get("SULDE_HOOK_OBSERVATION_SOURCE")
    resolved_source = str(raw_source or "live_host_hook").strip() or "live_host_hook"
    if resolved_source not in {"live_host_hook", "managed_l3", "synthetic_smoke"}:
        resolved_source = "unclassified"
    proof = provenance
    if proof is None and resolved_source in _TRUSTED_OBSERVATION_SOURCES:
        provision_provenance_key(target_home)
        proof = issue_host_provenance(
            provider=host, hook_event="MCPInitialize",
            source=resolved_source, home=target_home, now=now,
        )
    return record_observation(
        provider=host, hook_event="MCPInitialize",
        source=resolved_source, home=target_home, provenance=proof, now=now,
    )


def record_hook_observation(
    payload: Mapping[str, Any],
    *,
    provider: str,
    hook_event: str,
    home: Path | None = None,
) -> bool:
    """Best-effort hook adapter; authority never depends on readiness telemetry."""
    requested_source = str(
        payload.get("sulde_observation_source")
        or os.environ.get("SULDE_HOOK_OBSERVATION_SOURCE")
        or "unclassified"
    )
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "")
    workspace = (
        payload.get("sulde_workspace_root")
        or payload.get("cwd")
        or os.getcwd()
    )
    call_id = str(
        payload.get("call_id")
        or payload.get("toolUseId")
        or payload.get("tool_use_id")
        or payload.get("callId")
        or ""
    )
    try:
        record_observation(
            provider=provider,
            hook_event=hook_event,
            session_id=session_id,
            workspace=workspace,
            call_id=call_id,
            source=requested_source,
            home=home,
            provenance=(
                payload.get("sulde_host_provenance")
                if isinstance(payload.get("sulde_host_provenance"), Mapping)
                else None
            ),
        )
        return True
    except HostProvenanceError:
        # Preserve an auditable non-authorizing fact. A payload/env string can
        # request a source label, but only a signed adapter proof can elevate it.
        try:
            record_observation(
                provider=provider,
                hook_event=hook_event,
                session_id=session_id,
                workspace=workspace,
                call_id=call_id,
                source="unclassified",
                home=home,
            )
        except (HostCapabilityError, OSError, UnicodeError, ValueError):
            return False
        return False
    except HostCapabilityError:
        if os.environ.get("SULDE_TEST_MODE", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            raise
        return False
    except (OSError, UnicodeError, ValueError):
        return False


def _valid_observation(row: Any, home: Path) -> bool:
    if (
        not isinstance(row, dict)
        or row.get("schema") != OBSERVATION_SCHEMA
        or not isinstance(row.get("provider"), str)
        or row.get("provider") not in PROVIDERS
        or not isinstance(row.get("source"), str)
        or row.get("source") not in OBSERVATION_SOURCES
        or row.get("outcome") != "observed"
        or not isinstance(row.get("runtime_sha256"), str)
        or _SHA256_RE.fullmatch(str(row.get("runtime_sha256"))) is None
        or _parse_time(row.get("at")) is None
        or (row.get("call_id_sha256") is not None and row.get("call_id_sha256") != ""
            and _SHA256_RE.fullmatch(str(row.get("call_id_sha256"))) is None)
        or bool(row.get("loaded_module_generation")) != bool(row.get("artifact_generation"))
    ):
        return False
    try:
        spec = _spec_for_hook(str(row["provider"]), str(row.get("hook_event") or ""))
        return row.get("capability_id") == spec.capability_id and _stored_provenance_valid(row, home)
    except (HostCapabilityError, TypeError, ValueError):
        return False


def _read_session_observations(home: Path, provider: str, session_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    read_index = _load_sibling("host_observation_index").read_index

    try:
        return read_index(home, provider, session_id, key=_read_provenance_key(home),
                          validate=lambda row: _valid_observation(row, home))
    except (HostProvenanceError, OSError, ValueError, TypeError):
        rows, invalid = _read_tail(observation_path(home))
        return rows, {"status": "unavailable", "invalid_rows": invalid,
                      "authority": "telemetry_only_not_permission"}


def _publish_session_observations(home: Path, provider: str, session_id: str) -> bool:
    publish_index = _load_sibling("host_observation_index").publish_index

    try:
        return publish_index(home, provider, session_id, key=_read_provenance_key(home),
                             validate=lambda row: _valid_observation(row, home))
    except (HostProvenanceError, OSError, ValueError, TypeError):
        return False


def _read_tail(path: Path) -> tuple[list[dict[str, Any]], int]:
    if not path.is_file():
        return [], 0
    invalid = 0
    rows: list[dict[str, Any]] = []
    try:
        if os.name == "nt":
            descriptor = _load_sibling("host_observation_index")._private_file(path, os.O_RDONLY)
        else:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
                                 | getattr(os, "O_BINARY", 0))
        with os.fdopen(descriptor, "rb") as handle:
            metadata = os.fstat(handle.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                return [], 1
            size = metadata.st_size
            offset = max(0, size - MAX_OBSERVATION_BYTES)
            handle.seek(offset)
            payload = handle.read(MAX_OBSERVATION_BYTES)
        if offset:
            newline = payload.find(b"\n")
            payload = payload[newline + 1 :] if newline >= 0 else b""
    except OSError:
        return [], 1
    for raw_line in payload.splitlines():
        try:
            row = json.loads(raw_line.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            invalid += 1
            continue
        if not _valid_observation(row, path.parent):
            invalid += 1
            continue
        rows.append(row)
    return rows, invalid


def _source_status(rows: list[dict[str, Any]]) -> str:
    if any(row.get("source") in {"live_host_hook", "managed_l3"} for row in rows):
        return "live_verified"
    if any(row.get("source") == "synthetic_smoke" for row in rows):
        return "synthetic_only"
    return "unobserved"


def _verified_tool_roundtrip(
    rows: list[dict[str, Any]],
    *,
    provider: str,
    runtime_sha256: str,
    session_id: str,
    workspace_id: str,
    now: datetime,
) -> dict[str, Any] | None:
    """Find the latest signed, ordered Pre/Post pair for one exact host call."""
    eligible: list[tuple[dict[str, Any], datetime]] = []
    for row in rows:
        if (
            row.get("provider") != provider
            or row.get("runtime_sha256") != runtime_sha256
            or row.get("session_id") != session_id
            or row.get("workspace_id") != workspace_id
            or row.get("source") not in _TRUSTED_OBSERVATION_SOURCES
            or _SHA256_RE.fullmatch(str(row.get("call_id_sha256") or "")) is None
        ):
            continue
        observed = _parse_time(row.get("at"))
        if observed is None:
            continue
        age_seconds = (now - observed).total_seconds()
        if (
            age_seconds < -PROVENANCE_CLOCK_SKEW_SECONDS
            or age_seconds > SESSION_OBSERVATION_TTL_SECONDS
        ):
            continue
        eligible.append((row, observed))
    starts: dict[
        tuple[str, str, str], list[tuple[dict[str, Any], datetime]]
    ] = {}
    for row, observed in eligible:
        if row.get("hook_event") == "PreToolUse":
            key = (
                str(row["call_id_sha256"]),
                str(row.get("loaded_module_generation") or ""),
                str(row.get("artifact_generation") or ""),
            )
            starts.setdefault(key, []).append((row, observed))
    pairs: list[tuple[datetime, datetime, str, str, str]] = []
    for row, completed_at in eligible:
        if row.get("hook_event") not in {"PostToolUse", "PostToolUseFailure"}:
            continue
        call_key = str(row["call_id_sha256"])
        generation_key = (
            call_key,
            str(row.get("loaded_module_generation") or ""),
            str(row.get("artifact_generation") or ""),
        )
        for _started, started_at in starts.get(generation_key, []):
            elapsed = (completed_at - started_at).total_seconds()
            if 0 < elapsed <= TOOL_ROUNDTRIP_MAX_SECONDS:
                pairs.append((completed_at, started_at, *generation_key))
    if not pairs and provider == "agy":
        # Contingency A AGY active-turn continuity: PreInvocation -> PostToolUse/PostInvocation.
        agy_rows: list[tuple[dict[str, Any], datetime]] = []
        for row in rows:
            if (row.get("provider") != "agy" or row.get("runtime_sha256") != runtime_sha256
                    or row.get("session_id") != session_id or row.get("workspace_id") != workspace_id
                    or row.get("source") not in _TRUSTED_OBSERVATION_SOURCES):
                continue
            observed = _parse_time(row.get("at"))
            if observed is None:
                continue
            age = (now - observed).total_seconds()
            if -PROVENANCE_CLOCK_SKEW_SECONDS <= age <= SESSION_OBSERVATION_TTL_SECONDS:
                agy_rows.append((row, observed))
        for row, completed_at in agy_rows:
            if row.get("hook_event") not in {"PostToolUse", "PostInvocation"}:
                continue
            gen_loaded = str(row.get("loaded_module_generation") or "")
            gen_art = str(row.get("artifact_generation") or "")
            for start_row, started_at in agy_rows:
                if start_row.get("hook_event") != "PreInvocation":
                    continue
                if (str(start_row.get("loaded_module_generation") or "") != gen_loaded
                        or str(start_row.get("artifact_generation") or "") != gen_art):
                    continue
                elapsed = (completed_at - started_at).total_seconds()
                if 0 <= elapsed <= TOOL_ROUNDTRIP_MAX_SECONDS:
                    pairs.append((completed_at, started_at, str(row.get("call_id_sha256") or ""), gen_loaded, gen_art))
    if not pairs:
        return None
    (
        completed_at,
        started_at,
        call_key,
        loaded_module_generation,
        artifact_generation,
    ) = max(pairs)
    return {
        "call_id_sha256": call_key,
        "started_at": started_at,
        "completed_at": completed_at,
        "loaded_module_generation": loaded_module_generation or "legacy",
        "artifact_generation": artifact_generation or "legacy",
    }


def _aggregate_provider_readiness(
    home: Path,
    *,
    session_id: str | None,
    workspace: Path | str | None,
    expected_runtime_sha256: str | None,
    approval_required: bool,
    now: datetime | None,
) -> dict[str, Any]:
    by_provider = {
        host: readiness_projection(
            home,
            provider=host,
            session_id=session_id,
            workspace=workspace,
            expected_runtime_sha256=expected_runtime_sha256,
            approval_required=approval_required,
            now=now,
        )
        for host in PROVIDERS
    }
    states = {value["status"] for value in by_provider.values()}
    status = (
        "interactive_ready"
        if "interactive_ready" in states
        else "interactive_partial"
        if "interactive_partial" in states
        else "synthetic_only"
        if "synthetic_only" in states
        else "unobserved"
    )
    return {
        "schema": CONTRACT_SCHEMA,
        "version": CONTRACT_VERSION,
        "provider": "any",
        "status": status,
        "telemetry_authority": "integrity_only_not_permission_authority",
        "by_provider": by_provider,
    }


def _load_delivery_observations(
    home: Path,
    host: str,
    session_id: str | None,
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    if session_id:
        rows, index_projection = _read_session_observations(home, host, session_id)
        provider_rows, provider_index = _read_session_observations(home, host, "@provider")
        identities = {json.dumps(row, sort_keys=True) for row in rows}
        rows.extend(
            row
            for row in provider_rows
            if row.get("capability_id") == "mcp_initialize"
            and json.dumps(row, sort_keys=True) not in identities
        )
        invalid = index_projection.get("invalid_rows", 0) + provider_index.get("invalid_rows", 0)
        return rows, invalid, index_projection
    rows, invalid = _read_tail(observation_path(home))
    index_projection = {"status": "provider_tail", "authority": "telemetry_only_not_permission"}
    return rows, invalid, index_projection


def _select_fresh_observations(
    rows: list[dict[str, Any]],
    *,
    host: str,
    current_runtime: str,
    session_id: str | None,
    wanted_workspace: str,
    current: datetime,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int], int]:
    selected: dict[str, list[dict[str, Any]]] = {}
    stale: dict[str, int] = {}
    stale_runtime_rows = 0
    for spec in capability_specs(host):
        matches = []
        stale_count = 0
        ttl = spec.freshness_ttl_seconds
        for row in rows:
            if row.get("provider") != host or row.get("capability_id") != spec.capability_id:
                continue
            if row.get("runtime_sha256") != current_runtime:
                stale_runtime_rows += 1
                continue
            if spec.live_scope == "session":
                if session_id is not None and row.get("session_id") != session_id:
                    continue
                if wanted_workspace and row.get("workspace_id") != wanted_workspace:
                    continue
            observed = _parse_time(row.get("at"))
            if observed is None:
                stale_count += 1
                continue
            age_seconds = (current - observed).total_seconds()
            if age_seconds < -PROVENANCE_CLOCK_SKEW_SECONDS:
                stale_count += 1
                continue
            if ttl is not None and age_seconds > ttl:
                stale_count += 1
                continue
            matches.append(row)
        selected[spec.capability_id] = matches
        stale[spec.capability_id] = stale_count
    return selected, stale, stale_runtime_rows


def _session_continuity_row(
    row: Mapping[str, Any],
    *,
    host: str,
    capability_id: str,
    session_id: str | None,
    wanted_workspace: str,
) -> bool:
    row_workspace = str(row.get("workspace_id") or "")
    return bool(
        row.get("provider") == host
        and row.get("capability_id") == capability_id
        and row.get("session_id") == session_id
        and row_workspace == wanted_workspace
        and row.get("source") in _TRUSTED_OBSERVATION_SOURCES
    )


def _observed_before_roundtrip(
    row: Mapping[str, Any],
    roundtrip_started: datetime,
) -> datetime | None:
    observed = _parse_time(row.get("at"))
    if observed is None:
        return None
    if row.get("provider") == "agy" and row.get("hook_event") == "PreInvocation":
        return observed if observed <= roundtrip_started else None
    if observed >= roundtrip_started:
        return None
    return observed


def _prompt_belongs_to_active_turn(
    rows: list[dict[str, Any]],
    *,
    host: str,
    session_id: str | None,
    observed: datetime,
    current: datetime,
) -> bool:
    for candidate in rows:
        # Stop ends this host turn even if it was observed while the
        # same session visited another workspace or runtime generation.
        if not (
            candidate.get("provider") == host
            and candidate.get("session_id") == session_id
            and candidate.get("capability_id") == "turn_reconcile"
            and candidate.get("source") in _TRUSTED_OBSERVATION_SOURCES
        ):
            continue
        stopped = _parse_time(candidate.get("at"))
        if stopped is not None and observed < stopped <= current:
            return False
    return True


def _reconcile_active_turn_prompt(
    rows: list[dict[str, Any]],
    selected: dict[str, list[dict[str, Any]]],
    *,
    host: str,
    current_runtime: str,
    session_id: str | None,
    wanted_workspace: str,
    current: datetime,
    roundtrip_started: datetime,
    active_turn_capabilities: set[str],
    carried_workspace_by_capability: dict[str, str],
    carried_runtime_by_capability: dict[str, str],
) -> None:
    selected["prompt_control"] = [
        row
        for row in selected["prompt_control"]
        if row.get("source") not in _TRUSTED_OBSERVATION_SOURCES
        or (
            (observed := _observed_before_roundtrip(row, roundtrip_started)) is not None
            and _prompt_belongs_to_active_turn(
                rows, host=host, session_id=session_id, observed=observed, current=current
            )
        )
    ]

    # A long tool call can legitimately outlive the prompt activity TTL.
    # Keep that prompt only while an exact current-runtime tool roundtrip
    # proves the turn is still running and no Stop reconciled it.
    if _source_status(selected["prompt_control"]) != "live_verified":
        current_prompts: list[tuple[datetime, dict[str, Any]]] = []
        for row in rows:
            if row.get("runtime_sha256") == current_runtime and _session_continuity_row(
                row,
                host=host,
                capability_id="prompt_control",
                session_id=session_id,
                wanted_workspace=wanted_workspace,
            ):
                observed = _observed_before_roundtrip(row, roundtrip_started)
                if (
                    observed is not None
                    and (current - observed).total_seconds() >= -PROVENANCE_CLOCK_SKEW_SECONDS
                    and _prompt_belongs_to_active_turn(
                        rows, host=host, session_id=session_id, observed=observed, current=current
                    )
                ):
                    current_prompts.append((observed, row))
        if current_prompts:
            _observed, prompt = max(current_prompts, key=lambda item: item[0])
            selected["prompt_control"].append(prompt)
            active_turn_capabilities.add("prompt_control")
            if prompt.get("workspace_id") != wanted_workspace:
                carried_workspace_by_capability["prompt_control"] = str(prompt["workspace_id"])
                carried_runtime_by_capability["prompt_control"] = current_runtime


def _carry_predecessor_lineage(
    rows: list[dict[str, Any]],
    selected: dict[str, list[dict[str, Any]]],
    *,
    host: str,
    current_runtime: str,
    session_id: str | None,
    wanted_workspace: str,
    current: datetime,
    roundtrip_started: datetime,
    active_turn_capabilities: set[str],
    carried_workspace_by_capability: dict[str, str],
    carried_runtime_by_capability: dict[str, str],
) -> None:
    missing_lineage = [
        capability_id
        for capability_id in ("session_context", "prompt_control")
        if _source_status(selected[capability_id]) != "live_verified"
    ]
    predecessor_rows: dict[str, dict[str, list[tuple[datetime, dict[str, Any]]]]] = {}
    for row in rows:
        capability_id = str(row.get("capability_id") or "")
        row_runtime = str(row.get("runtime_sha256") or "")
        if (
            capability_id not in missing_lineage
            or (row_runtime == current_runtime and row.get("workspace_id") == wanted_workspace)
            or not _session_continuity_row(
                row,
                host=host,
                capability_id=capability_id,
                session_id=session_id,
                wanted_workspace=wanted_workspace,
            )
        ):
            continue
        observed = _observed_before_roundtrip(row, roundtrip_started)
        if observed is None:
            continue
        spec = next(
            item
            for item in capability_specs(host)
            if item.capability_id == capability_id
        )
        age_seconds = (current - observed).total_seconds()
        normally_fresh = bool(
            age_seconds >= -PROVENANCE_CLOCK_SKEW_SECONDS
            and (
                spec.freshness_ttl_seconds is None
                or age_seconds <= spec.freshness_ttl_seconds
            )
        )
        active_turn = bool(
            capability_id == "prompt_control"
            and _prompt_belongs_to_active_turn(
                rows, host=host, session_id=session_id, observed=observed, current=current
            )
        )
        if capability_id == "prompt_control" and not active_turn:
            continue
        if not normally_fresh and not active_turn:
            continue
        predecessor_rows.setdefault(row_runtime, {}).setdefault(
            capability_id, []
        ).append((observed, row))

    # SessionStart lives for the native session; its current prompt can
    # legitimately come from a later install. Each fact must satisfy its
    # own provenance, workspace-chain and time checks above. Requiring all
    # missing facts to share one obsolete runtime couples unrelated clocks.
    for capability_id in missing_lineage:
        candidates = [
            (observed, row, runtime)
            for runtime, by_capability in predecessor_rows.items()
            for observed, row in by_capability.get(capability_id, [])
        ]
        if candidates:
            observed, row, predecessor_runtime = max(candidates, key=lambda item: item[0])
            selected[capability_id].append(row)
            carried_runtime_by_capability[capability_id] = predecessor_runtime
            if row.get("workspace_id") != wanted_workspace:
                carried_workspace_by_capability[capability_id] = str(row["workspace_id"])
            spec = next(
                item
                for item in capability_specs(host)
                if item.capability_id == capability_id
            )
            if (
                spec.freshness_ttl_seconds is not None
                and (current - observed).total_seconds() > spec.freshness_ttl_seconds
            ):
                active_turn_capabilities.add(capability_id)


def _project_session_readiness(
    host: str,
    selected: dict[str, list[dict[str, Any]]],
    stale: dict[str, int],
    *,
    approval_required: bool,
    carried_workspace_by_capability: dict[str, str],
    carried_runtime_by_capability: dict[str, str],
    active_turn_capabilities: set[str],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    capabilities: dict[str, dict[str, Any]] = {}
    latest_values: list[str] = []
    for spec in capability_specs(host):
        matches = selected[spec.capability_id]
        latest = max((str(row.get("at") or "") for row in matches), default="") or None
        if latest:
            latest_values.append(latest)
        capabilities[spec.capability_id] = {
            "status": _source_status(matches),
            "live_observations": sum(
                1
                for row in matches
                if row.get("source") in {"live_host_hook", "managed_l3"}
            ),
            "synthetic_observations": sum(
                1 for row in matches if row.get("source") == "synthetic_smoke"
            ),
            "last_observed_at": latest,
            "live_scope": spec.live_scope,
            "stale_observations": stale[spec.capability_id],
            "freshness_policy": (
                "session_lifetime"
                if spec.freshness_ttl_seconds is None
                else "activity_ttl"
            ),
            "freshness_ttl_seconds": spec.freshness_ttl_seconds,
            "required_for_interactive": bool(
                spec.interactive_gate
                and (not spec.approval_gate or approval_required)
            ),
            "runtime_binding": (
                "verified_workspace_continuity"
                if spec.capability_id in carried_workspace_by_capability
                else "verified_hot_rebind"
                if spec.capability_id in carried_runtime_by_capability
                else "current_runtime_active_turn"
                if spec.capability_id in active_turn_capabilities
                else "current_runtime"
            ),
            "carried_from_runtime_sha256": carried_runtime_by_capability.get(
                spec.capability_id
            ),
            "carried_from_workspace_id": carried_workspace_by_capability.get(spec.capability_id),
            "active_turn_continuity": bool(
                spec.capability_id in active_turn_capabilities
            ),
        }
    return capabilities, latest_values


def _summarize_readiness_state(
    host: str,
    capabilities: dict[str, dict[str, Any]],
    *,
    approval_required: bool,
    roundtrip: dict[str, Any] | None,
) -> tuple[str, str, str]:
    interactive_specs = [
        spec
        for spec in capability_specs(host)
        if spec.interactive_gate and (not spec.approval_gate or approval_required)
    ]
    interactive_states = [
        capabilities[spec.capability_id]["status"]
        for spec in interactive_specs
    ]
    if interactive_states and all(value == "live_verified" for value in interactive_states):
        interactive_status = "live_verified"
        status = "interactive_ready"
    elif any(value == "live_verified" for value in interactive_states):
        interactive_status = "partial"
        status = "interactive_partial"
    elif interactive_states and all(value == "synthetic_only" for value in interactive_states):
        interactive_status = "synthetic_only"
        status = "synthetic_only"
    else:
        interactive_status = "unobserved"
        status = "unobserved"

    supervision_ids = tuple(
        spec.capability_id for spec in capability_specs(host) if spec.supervision_gate
    )
    supervision_states = [capabilities[name]["status"] for name in supervision_ids if name in capabilities]
    tool_guard_ready = (
        "tool_guard" not in capabilities or capabilities["tool_guard"]["status"] == "live_verified"
    )
    tool_result_ready = (
        "tool_result" in capabilities and capabilities["tool_result"]["status"] == "live_verified"
    )
    active_turn_supervised = bool(
        roundtrip is not None and tool_guard_ready and tool_result_ready
    )
    supervision_status = (
        "live_verified"
        if all(value == "live_verified" for value in supervision_states)
        or active_turn_supervised
        else "partial"
        if any(value == "live_verified" for value in supervision_states)
        else "synthetic_only"
        if all(value == "synthetic_only" for value in supervision_states)
        else "unobserved"
    )
    return status, interactive_status, supervision_status


def readiness_projection(
    home: Path,
    *,
    provider: str | None = None,
    session_id: str | None = None,
    workspace: Path | str | None = None,
    expected_runtime_sha256: str | None = None,
    approval_required: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Project artifact-independent live readiness without exposing raw event rows."""
    if provider is None:
        return _aggregate_provider_readiness(
            home,
            session_id=session_id,
            workspace=workspace,
            expected_runtime_sha256=expected_runtime_sha256,
            approval_required=approval_required,
            now=now,
        )

    host = _provider(provider)
    rows, invalid, index_projection = _load_delivery_observations(home, host, session_id)
    current = _utc_now(now)
    current_runtime = expected_runtime_sha256 or runtime_identity(host)
    if _SHA256_RE.fullmatch(current_runtime) is None:
        raise HostCapabilityError("expected runtime identity must be lowercase sha256")
    wanted_workspace = workspace_identifier(workspace) if workspace is not None else ""
    selected, stale, stale_runtime_rows = _select_fresh_observations(
        rows,
        host=host,
        current_runtime=current_runtime,
        session_id=session_id,
        wanted_workspace=wanted_workspace,
        current=current,
    )

    roundtrip = (
        _verified_tool_roundtrip(
            rows,
            provider=host,
            runtime_sha256=current_runtime,
            session_id=str(session_id or ""),
            workspace_id=wanted_workspace,
            now=current,
        )
        if session_id and wanted_workspace
        else None
    )
    carried_runtime_by_capability: dict[str, str] = {}
    carried_workspace_by_capability: dict[str, str] = {}
    workspace_continuity_status = "unverified"
    active_turn_capabilities: set[str] = set()
    if roundtrip is not None:
        roundtrip_started = roundtrip["started_at"]
        workspace_continuity_status = (
            "current_workspace"
            if (
                roundtrip["loaded_module_generation"] != "legacy"
                and roundtrip["artifact_generation"] != "legacy"
            )
            else "missing_generation_binding"
        )
        _reconcile_active_turn_prompt(
            rows,
            selected,
            host=host,
            current_runtime=current_runtime,
            session_id=session_id,
            wanted_workspace=wanted_workspace,
            current=current,
            roundtrip_started=roundtrip_started,
            active_turn_capabilities=active_turn_capabilities,
            carried_workspace_by_capability=carried_workspace_by_capability,
            carried_runtime_by_capability=carried_runtime_by_capability,
        )
        _carry_predecessor_lineage(
            rows,
            selected,
            host=host,
            current_runtime=current_runtime,
            session_id=session_id,
            wanted_workspace=wanted_workspace,
            current=current,
            roundtrip_started=roundtrip_started,
            active_turn_capabilities=active_turn_capabilities,
            carried_workspace_by_capability=carried_workspace_by_capability,
            carried_runtime_by_capability=carried_runtime_by_capability,
        )

    capabilities, latest_values = _project_session_readiness(
        host,
        selected,
        stale,
        approval_required=approval_required,
        carried_workspace_by_capability=carried_workspace_by_capability,
        carried_runtime_by_capability=carried_runtime_by_capability,
        active_turn_capabilities=active_turn_capabilities,
    )
    status, interactive_status, supervision_status = _summarize_readiness_state(
        host,
        capabilities,
        approval_required=approval_required,
        roundtrip=roundtrip,
    )
    return {
        "schema": CONTRACT_SCHEMA,
        "version": CONTRACT_VERSION,
        "provider": host,
        "status": status,
        "telemetry_authority": "integrity_only_not_permission_authority",
        "interactive_status": interactive_status,
        "observation_index": {
            key: value for key, value in index_projection.items() if key != "checkpoint"
        },
        "approval_required": bool(approval_required),
        "approval_status": (
            capabilities["host_approval"]["status"]
            if host == "codex"
            else "not_supported"
        ),
        "supervision_status": supervision_status,
        "session_id_present": bool(session_id),
        "workspace_bound": bool(wanted_workspace),
        "observation_count": sum(len(value) for value in selected.values()),
        "runtime_sha256": current_runtime,
        "stale_runtime_rows": stale_runtime_rows,
        "carried_runtime_rows": len(carried_runtime_by_capability),
        "invalid_rows": invalid,
        "latest_observed_at": max(latest_values, default=None),
        "runtime_continuity": {
            "status": "verified" if roundtrip is not None else "unverified",
            "call_id_sha256": (
                str(roundtrip["call_id_sha256"]) if roundtrip is not None else None
            ),
            "started_at": (
                roundtrip["started_at"].isoformat() if roundtrip is not None else None
            ),
            "completed_at": (
                roundtrip["completed_at"].isoformat() if roundtrip is not None else None
            ),
            "carried_capabilities": sorted(carried_runtime_by_capability),
            "active_turn_capabilities": sorted(active_turn_capabilities),
            "authority": "telemetry_integrity_only_not_permission_authority",
        },
        "workspace_continuity": {
            "status": workspace_continuity_status,
            "carried_capabilities": sorted(carried_workspace_by_capability),
            "authority_transferred": False,
        },
        "capabilities": capabilities,
    }
