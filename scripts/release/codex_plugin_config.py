"""Read-only user plugin settings continuity across native registry updates.

Native plugin removal deletes user settings. Updates detach the marketplace
instead. This module verifies the selected plugin subtrees using the native user
layer, never an effective/profile configuration or a hand-written TOML parser.
Only plugin enabled fields belong to the install operation. No configuration is
restored here: a concurrent user edit is not permission to overwrite it.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from codex_hook_trust import NativeClient

SCHEMA = "sulde-plugin-config-preservation-v1"
SELECTORS = ("sulde@sulde-local", "sulde-hooks@sulde-local")
PRIVATE_FILE = "plugin-config-prestate.private.json"
MAX_BYTES = 2 * 1024 * 1024


class ConfigurationError(ValueError):
    """A safe outcome signal; values and private paths never enter the message."""
    def __init__(self, reason_code, *, expected=None, observed=None):
        self.reason_code = reason_code
        self.configuration_continuity = {
            "status": "unverified", "reason_code": reason_code,
            "expected_sha256": expected, "observed_sha256": observed,
            "scope": "selected_plugin_user_settings", "configuration_written": False,
        }
        super().__init__(reason_code + "; no automatic configuration overwrite")


def _bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False,
                       separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _sha(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def _file_digest(path, *, private=False):
    with ExitStack() as opened:
        directory = None
        try:
            if os.name == "nt":
                from windows_secure_store import Directory
                # Pin all ancestors and open the leaf without following reparse
                # points. Ordinary user config need not have a private DACL;
                # retained recovery evidence must. Both reads remain binary.
                directory = opened.enter_context(closing(Directory(path.parent, private=private)))
                fd = directory.open(path.name, os.O_RDONLY, private=private)
            else:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return None
        except OSError:
            raise ConfigurationError("plugin_configuration_read_unavailable") from None
        opened.callback(os.close, fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_BYTES or before.st_nlink != 1:
            raise ConfigurationError("plugin_configuration_unsafe_file")
        if private and os.name != "nt" and stat.S_IMODE(before.st_mode) != 0o600:
            raise ConfigurationError("plugin_configuration_unsafe_file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read(MAX_BYTES + 1)
        after = os.fstat(fd)
        identity = lambda row: (row.st_dev, row.st_ino, row.st_size, row.st_mtime_ns, row.st_ctime_ns)
        if len(content) > MAX_BYTES or identity(before) != identity(after):
            raise ConfigurationError("plugin_configuration_changed_during_read")
        if directory is not None:
            try:
                if private:
                    directory.validate_leaf(fd, path.name)
                else:
                    directory.validate()
            except OSError:
                raise ConfigurationError("plugin_configuration_read_unavailable") from None
        return hashlib.sha256(content).hexdigest()


def _read(path, *, codex, cwd, client_factory=None):
    before = _file_digest(path)
    if before is None:
        return {}, None
    try:
        with (client_factory or NativeClient)(codex) as client:
            reply = client.call("config/read", {"includeLayers": True, "cwd": str(Path(cwd).resolve())})
        layers = [row for row in reply.get("layers") or []
                  if row.get("name", {}).get("type") == "user"
                  and isinstance(row["name"].get("file"), str)
                  and Path(row["name"]["file"]).is_absolute()
                  and Path(row["name"]["file"]).resolve() == path
                  and row["name"].get("profile") is None and not row.get("disabledReason")]
        if len(layers) != 1 or not isinstance(layers[0].get("version"), str) or not layers[0]["version"]:
            raise ValueError("user layer unavailable")
        plugins = layers[0]["config"].get("plugins", {})
        if not isinstance(plugins, dict):
            raise ValueError("plugin configuration shape")
        protected = {}
        for selector in SELECTORS:
            row = plugins.get(selector, {})
            if not isinstance(row, dict):
                raise ValueError("plugin configuration shape")
            values = {key: value for key, value in row.items() if key != "enabled"}
            if values:
                protected[selector] = values
        _bytes(protected)
    except ConfigurationError:
        raise
    except Exception:
        raise ConfigurationError("plugin_configuration_native_read_unavailable") from None
    if _file_digest(path) != before:
        raise ConfigurationError("plugin_configuration_changed_during_read")
    return protected, before


def validate(plan):
    if (not isinstance(plan, dict) or set(plan) != {
            "schema", "config_file", "selectors", "protected_sha256", "file_sha256", "snapshot_sha256"}
            or plan.get("schema") != SCHEMA or plan.get("selectors") != list(SELECTORS)
            or not isinstance(plan.get("config_file"), str)):
        raise ConfigurationError("plugin_configuration_plan_invalid")
    path = Path(plan["config_file"])
    if not path.is_absolute() or path.parent.resolve() != path.parent or path.name != "config.toml":
        raise ConfigurationError("plugin_configuration_plan_invalid")
    for key in ("protected_sha256", "snapshot_sha256", "file_sha256"):
        if key == "file_sha256" and plan[key] is None:
            continue
        if not re.fullmatch(r"[0-9a-f]{64}", str(plan[key])):
            raise ConfigurationError("plugin_configuration_plan_invalid")
    return path


def prepare(*, codex, codex_home, cwd, client_factory=None):
    path = Path(codex_home).resolve() / "config.toml"
    values, file_sha = _read(path, codex=codex, cwd=cwd, client_factory=client_factory)
    snapshot = {"schema": SCHEMA, "plugins": values}
    return {"schema": SCHEMA, "config_file": str(path), "selectors": list(SELECTORS),
            "protected_sha256": _sha(values), "file_sha256": file_sha,
            "snapshot_sha256": _sha(snapshot)}, snapshot


def retain_prestate(transaction, snapshot):
    """Private recovery evidence, outside the restorable whole-file snapshot."""
    plan = transaction.descriptor["expected_postconditions"]["plugin_configuration"]
    validate(plan)
    if _sha(snapshot) != plan["snapshot_sha256"]:
        raise ConfigurationError("plugin_configuration_prestate_invalid")
    path = transaction.transaction_root / PRIVATE_FILE
    if os.name == "nt":
        from windows_secure_store import Directory
        with closing(Directory(path.parent)) as directory:
            directory.publish(path.name, _bytes(snapshot))
    else:
        from install_transaction_journal import _fsync_directory
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(_bytes(snapshot))
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_directory(path.parent)
    verify_prestate(transaction)


def verify_prestate(transaction):
    plan = transaction.descriptor["expected_postconditions"].get("plugin_configuration")
    if plan is None:
        return
    validate(plan)
    path = transaction.transaction_root / PRIVATE_FILE
    try:
        observed = _file_digest(path, private=True)
    except ConfigurationError:
        raise ConfigurationError("plugin_configuration_prestate_invalid") from None
    if observed is None:
        # begin_transaction publishes active authority before retain_prestate.
        # Only an empty or recovery-only validated history proves that no
        # forward preparation/effect began. Keep this proof on recovery replay;
        # stage='prepared' already required the private file to be durable.
        from install_transaction_journal import JournalError
        try:
            records = transaction.read_records()
        except (JournalError, OSError):
            raise ConfigurationError("plugin_configuration_prestate_invalid") from None
        if all(row["stage"] in {"rollback_started", "rolled_back", "cleanup_complete"}
               for row in records):
            return
    if observed != plan["snapshot_sha256"]:
        raise ConfigurationError("plugin_configuration_prestate_invalid")


def verify(plan, *, codex, cwd, client_factory=None):
    if plan is None:
        return {"status": "unobserved", "scope": "legacy_transaction"}
    path = validate(plan)
    current = _file_digest(path)
    # Unchanged bytes imply unchanged native user-layer plugin fields. This
    # avoids another app-server startup when no configuration writer ran.
    if current == plan["file_sha256"]:
        observed = plan["protected_sha256"]
    else:
        values, _ = _read(path, codex=codex, cwd=cwd, client_factory=client_factory)
        observed = _sha(values)
    if observed != plan["protected_sha256"]:
        raise ConfigurationError("plugin_configuration_continuity_changed",
                                 expected=plan["protected_sha256"], observed=observed)
    return {"status": "preserved", "scope": "selected_plugin_user_settings",
            "protected_sha256": observed, "configuration_written": False}
