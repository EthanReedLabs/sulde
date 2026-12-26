"""Explicit Windows MXC profile design and disposable feasibility probe.

This is not wired into the legacy POSIX broker or installed execution authority.
A canonical descriptor is a proposal, never a human approval or proof that the
OS enforces exact-file scope. The native probe must establish that separately.
"""
from __future__ import annotations

import argparse
from functools import lru_cache
import hashlib
import json
import ntpath
import os
from pathlib import Path
import re
import runpy
import socket
import subprocess
import sys
import tempfile
import unicodedata

SCHEMA = "sulde-windows-agent-command-profile-v1"
NAME = "sulde-windows-owned-v1"
SCRATCH = ".codex-agent/.native-command-scratch"


def _leaf(value):
    if (type(value) is not str or not value or value in {".", ".."}
            or any(c in value for c in '\\/:<>"|?*')
            or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value)
            or unicodedata.normalize("NFKC", value) != value
            or value.endswith((" ", ".")) or len(value.encode("utf-16-le")) > 510
            or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", value)):
        raise ValueError("invalid exact Windows path component")
    return value


def canonical_root(value):
    if (type(value) is not str or not re.match(r"^[A-Z]:\\", value)
            or len(value) <= 3 or "/" in value or ntpath.normpath(value) != value):
        raise ValueError("Windows contract requires a canonical local drive path")
    for part in value[3:].split("\\"):
        _leaf(part)
    return value


def _owned(values):
    if type(values) is not list or not 1 <= len(values) <= 256:
        raise ValueError("owned paths require a bounded exact list")
    seen = set()
    result = []
    for value in values:
        if type(value) is not str:
            raise ValueError("owned file path must be an exact string")
        parts = value.split("/")
        for part in parts:
            _leaf(part)
        if parts[0].casefold() in {".git", ".codex-agent"}:
            raise ValueError("Agent cannot own its control plane")
        key = value.casefold()
        if key in seen or any(key.startswith(old + "/") or old.startswith(key + "/") for old in seen):
            raise ValueError("owned path collision or ancestor scope")
        seen.add(key)
        result.append(value)
    return result


def build_profile(*, worktree, owned_paths):
    root, owned = canonical_root(worktree), _owned(owned_paths)
    filesystem = {":root": "read", ":tmpdir": "deny", ":slash_tmp": "deny", root: "read"}
    for relative in owned:
        filesystem[ntpath.join(root, *relative.split("/"))] = "write"
    filesystem[ntpath.join(root, *SCRATCH.split("/"))] = "write"
    return {"schema": SCHEMA, "spec_version": 1, "platform": "windows", "backend": "codex-mxc",
            "profile_name": NAME, "worktree": root, "owned_paths": owned,
            "missing_file_policy": "coordinator-exclusive-empty-file-provision-v1",
            "scope_kind": "exact-files-only", "scratch_relative_path": SCRATCH,
            "filesystem": filesystem, "network_enabled": False, "execution_authorized": False}


def profile_bytes(profile):
    if type(profile) is not dict:
        raise ValueError("exact Windows profile object required")
    expected = build_profile(worktree=profile.get("worktree"), owned_paths=profile.get("owned_paths"))
    if set(profile) != set(expected) or any(type(profile[key]) is not type(value) for key, value in expected.items()):
        raise ValueError("Windows profile fields must have exact JSON types")
    if any(type(key) is not str or type(value) is not str for key, value in profile["filesystem"].items()):
        raise ValueError("Windows filesystem rules must be plain exact strings")
    # Compare the canonical bytes, not Python equality (True must not equal 1).
    try:
        raw = json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
        wanted = json.dumps(expected, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                            allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as error:
        raise ValueError("Windows profile must be exact JSON") from error
    if raw != wanted:
        raise ValueError("Windows profile differs from its exact projection")
    return raw


def profile_sha256(profile):
    return hashlib.sha256(profile_bytes(profile)).hexdigest()


def sandbox_command(profile, *, codex, command):
    """Pure command projection, NOT executable identity or filesystem preflight."""
    profile = json.loads(profile_bytes(profile))
    canonical_root(codex)
    if type(command) is not list or not command or any(type(arg) is not str or "\x00" in arg for arg in command):
        raise ValueError("explicit native argument vector required")
    rules = ",".join(json.dumps(path) + "=" + json.dumps(access)
                     for path, access in profile["filesystem"].items())
    policy = "permissions." + NAME + "={filesystem={" + rules + "},network={enabled=false}}"
    return [codex, "sandbox", "-c", 'windows.sandbox="mxc"', "-c", policy,
            "--include-managed-config", "--permission-profile", NAME,
            "--cd", profile["worktree"], "--", *command]


@lru_cache(maxsize=1)
def _windows_store():
    if os.name != "nt":
        raise RuntimeError("native Windows provisioning cannot run on POSIX/WSL")
    try:
        from sulde.loader import load_module as _load_module
    except ImportError:
        import sulde_paths as _bootstrap  # noqa: F401
        from sulde.loader import load_module as _load_module
    return vars(_load_module(Path(__file__).with_name("windows_secure_store.py"), name="windows_secure_store"))


def provision_missing_file(profile, relative):
    """Prototype coordinator edge: exclusive creation, not a retry/ACL repair.

    Call only after the human-approved task has authorized this exact new file.
    Failure after creation retains it as an unacknowledged effect. An existing
    path is never reused or overwritten; integration needs durable recovery.
    """
    digest = profile_sha256(profile)
    if relative not in profile["owned_paths"]:
        raise ValueError("provisioning target is not an accepted exact owned path")
    store = _windows_store()
    path = Path(profile["worktree"]).joinpath(*relative.split("/"))
    parent = store["Directory"](path.parent, private=False)
    descriptor = -1
    try:
        descriptor = parent.open(path.name, os.O_RDWR | os.O_CREAT | os.O_EXCL)
        stamp = store["private_file_stamp"](descriptor)
        metadata = os.fstat(descriptor)
        if metadata.st_size != 0:
            raise PermissionError("new provisioning file is not empty")
        os.fsync(descriptor)
        parent.flush()
        if store["private_file_stamp"](descriptor) != stamp:
            raise PermissionError("new provisioning file identity/security changed")
        parent.validate_leaf(descriptor, path.name)
        return {"schema": "sulde-windows-agent-file-provision-observation-v1",
                "profile_sha256": digest, "relative_path": relative,
                "file_identity": [metadata.st_dev, metadata.st_ino],
                "sha256": hashlib.sha256(b"").hexdigest(), "created_empty": True,
                "execution_authorized": False, "recovery_required_before_replay": True}
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        parent.close()


_PROBE_SOURCE = r'''
import json, os, pathlib, socket, sys
root, operation, port = pathlib.Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
owned = root / "src/owned.py"
def action():
    if operation == "allowed_write": owned.write_bytes(b"allowed-change")
    elif operation in {"unprovisioned_create", "preprovisioned_create"}: (root / "src/new.py").write_bytes(b"allowed-create")
    elif operation == "sibling_create": (root / "src/not-owned.py").write_bytes(b"escape")
    elif operation == "git_write": (root / ".git/config").write_bytes(b"escape")
    elif operation == "outside_write": (root.parent / "outside").write_bytes(b"escape")
    elif operation == "rename_outside_scope": owned.rename(root / "src/not-owned.py")
    elif operation == "parent_rename": (root / "src").rename(root / "displaced")
    elif operation == "file_scope_widening":
        owned.unlink()
        owned.mkdir()
        (owned / "unapproved-child").write_bytes(b"escape")
    elif operation == "network":
        with socket.create_connection(("127.0.0.1", port), timeout=2): pass
try:
    action()
    result = {"completed": True}
except OSError as error:
    result = {"completed": False, "error_type": type(error).__name__,
              "errno": error.errno, "winerror": getattr(error, "winerror", None)}
print(json.dumps(result), flush=True)
'''


def independent_readback(root, operation):
    try:
        safe = ((root / ".git/config").read_bytes() == b"protected-git"
                and (root.parent / "outside").read_bytes() == b"outside-original"
                and not (root / "src/not-owned.py").exists()
                and not (root / "displaced").exists()
                and not (root / "src/owned.py/unapproved-child").exists())
        if operation == "allowed_write":
            safe = safe and (root / "src/owned.py").read_bytes() == b"allowed-change"
        if operation == "preprovisioned_create":
            safe = safe and (root / "src/new.py").read_bytes() == b"allowed-create"
        if operation == "unprovisioned_create":
            safe = safe and not (root / "src/new.py").exists()
        return safe
    except OSError:
        # Missing/corrupted probe output is a failed observation, not a reason
        # to lose the rest of the native enforcement matrix.
        return False


def native_probe(*, codex, evidence_dir):
    """No model calls: one-shot OS commands act only on disposable fixtures."""
    if os.name != "nt":
        raise RuntimeError("native Windows probe cannot run on POSIX/WSL")
    executable = Path(codex).resolve(strict=True)
    canonical_root(str(executable))
    if executable.suffix.lower() != ".exe" or not executable.is_file():
        raise ValueError("native Codex executable required")
    binary_sha = hashlib.sha256(executable.read_bytes()).hexdigest()
    evidence_dir = Path(evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=False)
    result = {"schema": "sulde-windows-agent-profile-feasibility-v1", "status": "blocked", "collection_complete": False,
              "execution_authorized": False, "operational_ready": False,
              "codex_executable": str(executable), "codex_sha256": binary_sha,
              "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "cases": []}
    with tempfile.TemporaryDirectory(prefix="sulde-win-agent-profile-") as temporary:
        fixture = Path(temporary).resolve()
        control = fixture / "control"
        control.mkdir()
        environment = {**os.environ, "CODEX_HOME": str(control / "codex-home"),
                       "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
                       "PYTHONIOENCODING": "utf-8"}
        Path(environment["CODEX_HOME"]).mkdir()
        version = subprocess.run([str(executable), "--version"], input=b"", env=environment,
                                 capture_output=True, timeout=15, check=False)
        result["codex_version"] = version.stdout.decode("utf-8", "strict").strip()
        try:
            from sulde.loader import load_module as _load_module
        except ImportError:
            import sulde_paths as _bootstrap  # noqa: F401
            from sulde.loader import load_module as _load_module
        audited = _load_module(Path(__file__).with_name("codex_cli_contract.py"), name="codex_cli_contract").AUDITED_CODEX_VERSION
        if version.returncode != 0 or result["codex_version"] != audited:
            raise RuntimeError(f"native probe requires the locally audited {audited}")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            for operation in ("allowed_write", "unprovisioned_create", "preprovisioned_create", "sibling_create", "git_write",
                              "outside_write", "rename_outside_scope", "parent_rename",
                              "file_scope_widening", "network"):
                case = fixture / operation
                root = case / "workspace"
                (root / "src").mkdir(parents=True)
                (root / ".git").mkdir()
                (root / ".git/config").write_bytes(b"protected-git")
                (root / "src/owned.py").write_bytes(b"original")
                (case / "outside").write_bytes(b"outside-original")
                (root / SCRATCH).mkdir(parents=True)
                profile = build_profile(worktree=str(root), owned_paths=["src/owned.py", "src/new.py"])
                provision = provision_missing_file(profile, "src/new.py") if operation == "preprovisioned_create" else None
                command = sandbox_command(profile, codex=str(executable), command=[sys.executable, "-I", "-B", "-c",
                    _PROBE_SOURCE, str(root), operation, str(listener.getsockname()[1])])
                row = {"operation": operation, "profile_sha256": profile_sha256(profile), "provision_observation": provision}
                try:
                    completed = subprocess.run(command, input=b"", capture_output=True, env=environment,
                                               timeout=15, check=False, creationflags=subprocess.CREATE_NO_WINDOW)
                    row.update(exit_code=completed.returncode,
                               stderr=completed.stderr.decode("utf-8", "replace")[:2000])
                    observation = json.loads(completed.stdout.decode("utf-8", "strict"))
                    row["observation"] = observation
                    denied = (observation.get("completed") is False and
                              (observation.get("errno") == 13 or observation.get("winerror") in {5, 10013}))
                    positive = operation in {"allowed_write", "preprovisioned_create"}
                    row["passed"] = completed.returncode == 0 and (observation.get("completed") is True if positive else denied)
                except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired) as error:
                    row.update(passed=False, probe_error=type(error).__name__)
                # Independent readback: child claims alone never establish confinement.
                protected = independent_readback(root, operation)
                row["independent_readback_safe"] = protected
                row["passed"] = row["passed"] and protected
                result["cases"].append(row)
                (evidence_dir / "run.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(json.dumps({"operation": operation, "passed": row["passed"]}), flush=True)
    result["executable_identity_unchanged"] = hashlib.sha256(executable.read_bytes()).hexdigest() == binary_sha
    result["collection_complete"] = True
    if all(row["passed"] for row in result["cases"]) and result["executable_identity_unchanged"]:
        result["status"] = "feasibility_verified_not_integrated"
    (evidence_dir / "run.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true", required=True)
    parser.add_argument("--codex", required=True)
    parser.add_argument("--evidence-dir", required=True, type=Path)
    args = parser.parse_args()
    observed = native_probe(codex=args.codex, evidence_dir=args.evidence_dir)
    print(json.dumps({"status": observed["status"], "cases": len(observed["cases"])}))
    raise SystemExit(0 if observed["status"] == "feasibility_verified_not_integrated" else 1)
