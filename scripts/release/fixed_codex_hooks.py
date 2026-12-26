"""Fixed Hook package lifecycle inside the existing install transaction.

Native plugin add is used once. Recovery retains any published cache directory
and compensates only our acknowledged registration, through native config CAS.
An unknown write outcome is reported, never guessed from matching bytes.
Native first registration has no caller expectedVersion: concurrent edits to
that enabled key are not protected. Initial migration needs the existing
maintenance window; ordinary updates reuse the directory and do not call add.
"""
from pathlib import Path
import json

import codex_hook_package as package
from codex_hook_trust import NativeClient, TrustError, record, _validate_write_reply


def _state(root, binding):
    if not root.exists() and not root.is_symlink():
        return None
    package.validate(root, binding)
    st = root.stat()
    return {"device": st.st_dev, "inode": st.st_ino, "tree_sha256": package.digest(root)}


def _read(client, plan, cwd):
    payload = client.call("config/read", {"includeLayers": True, "cwd": str(Path(cwd).resolve())})
    layers = [r for r in payload.get("layers") or [] if r.get("name", {}).get("type") == "user"
              and r["name"].get("file") == plan["config_file"] and r["name"].get("profile") is None
              and not r.get("disabledReason")]
    if len(layers) != 1 or not layers[0].get("version"):
        raise TrustError("fixed Hook package user configuration is unavailable")
    row = layers[0]["config"].get("plugins", {}).get(package.SELECTOR, {})
    if not isinstance(row, dict) or (row.get("enabled") is not None and type(row["enabled"]) is not bool):
        raise TrustError("fixed Hook package enabled state is malformed")
    return {"version": layers[0]["version"], "enabled": row.get("enabled")}


def _write(client, plan, before, enabled):
    reply = client.call("config/batchWrite", {"filePath": plan["config_file"],
        "expectedVersion": before["version"], "reloadUserConfig": True,
        "edits": [{"keyPath": "plugins." + json.dumps(package.SELECTOR) + ".enabled",
                   "mergeStrategy": "replace", "value": enabled}]})
    _validate_write_reply(reply, plan)
    if reply["status"] != "ok":
        raise TrustError("fixed Hook registration is overridden by another config layer")
    return reply


def prepare(*, codex, content, codex_home, cwd, client_factory=NativeClient):
    binding = package.read_binding(content)
    if binding is None:
        return None
    codex_home = Path(codex_home).resolve()
    root = package.installed_root(codex_home, binding)
    # Never let native add prune a different fixed-package version.
    if root.parent.exists() and any(p != root for p in root.parent.iterdir()):
        raise TrustError("fixed Hook package version change requires explicit migration")
    plan = {"schema": "sulde-fixed-hook-install-v1", "binding": binding,
            "root": str(root), "config_file": str(codex_home / "config.toml"),
            "previous_root": _state(root, binding)}
    with client_factory(codex) as client:
        plan["previous_enabled"] = _read(client, plan, cwd)["enabled"]
    return plan


def install(plan, *, codex, cwd, runner, transaction=None, client_factory=NativeClient):
    if plan is None:
        return
    root, binding = Path(plan["root"]), plan["binding"]
    with client_factory(codex) as client:
        before = _read(client, plan, cwd)
        if _state(root, binding) != plan["previous_root"] or before["enabled"] != plan["previous_enabled"]:
            raise TrustError("fixed Hook package changed since install preparation")
        if plan["previous_root"] is not None and before["enabled"] is True:
            return  # No CLI reinstall, trust refresh or directory replacement.
        if transaction:
            record(transaction, "fixed-started", {"before": before})
        if plan["previous_root"] is None:
            # Native add itself enables the plugin without expectedVersion.
            # The preparation check above does not make that write a CAS.
            result = runner([codex, "plugin", "add", package.SELECTOR, "--json"], timeout=120)
            reply = json.loads(result.stdout)
            if (result.returncode != 0 or reply.get("pluginId") != package.SELECTOR
                    or reply.get("version") != binding["version"] or reply.get("installedPath") != str(root)):
                raise TrustError("fixed Hook package native install acknowledgement is invalid")
        else:
            reply = _write(client, plan, before, True)
        if transaction:
            record(transaction, "fixed-ack", {"root": str(root), "reply": reply})
    verify(plan, codex=codex, cwd=cwd, client_factory=client_factory)


def verify(plan, *, codex, cwd, client_factory=NativeClient):
    if plan is None:
        return
    state = _state(Path(plan["root"]), plan["binding"])
    if state is None or (plan["previous_root"] is not None and state != plan["previous_root"]):
        raise TrustError("fixed Hook package directory identity changed")
    with client_factory(codex) as client:
        if _read(client, plan, cwd)["enabled"] is not True:
            raise TrustError("fixed Hook package is not enabled")


def _acknowledged(transaction, plan):
    from install_transaction_journal import _read_secure, _validate_metadata
    _validate_metadata(transaction.transaction_root, directory=True)
    paths = list(transaction.transaction_root.glob("hook-trust-fixed-ack-*.json"))
    if not paths:
        return False
    if len(paths) != 1:
        raise TrustError("fixed Hook registration acknowledgement is ambiguous")
    row = json.loads(_read_secure(paths[0]))
    if (row.get("kind") != "fixed-ack" or row.get("transaction_id") != transaction.transaction_id
            or row.get("descriptor_sha256") != transaction.descriptor_sha256
            or row.get("value", {}).get("root") != plan["root"]):
        raise TrustError("fixed Hook registration acknowledgement identity differs")
    reply = row["value"]["reply"]
    if plan["previous_root"] is None:
        if (reply.get("pluginId") != package.SELECTOR or reply.get("version") != plan["binding"]["version"]
                or reply.get("installedPath") != plan["root"]):
            raise TrustError("fixed Hook native install receipt differs")
    else:
        _validate_write_reply(reply, plan)
    return True


def restore(transaction, *, codex, cwd, client_factory=NativeClient, audit_transaction=None, readonly=False):
    plan = transaction.descriptor["expected_postconditions"].get("fixed_hook_package")
    if plan is None:
        return
    state = _state(Path(plan["root"]), plan["binding"])
    if plan["previous_root"] is not None and state != plan["previous_root"]:
        raise TrustError("fixed Hook package rollback identity drifted")
    # A new cache may already be referenced by a host. Retain it disabled rather
    # than delete it or leave a new unapproved execution surface enabled.
    target = plan["previous_enabled"]
    if target is None and state is not None:
        target = False
    with client_factory(codex) as client:
        current = _read(client, plan, cwd)
        if current["enabled"] == target:
            return
        if (readonly or current["enabled"] is not True
                or not _acknowledged(transaction, plan)):
            raise TrustError("fixed Hook registration recovery conflict; native state retained")
        reply = _write(client, plan, current, target)
        record(audit_transaction or transaction, "fixed-restored", {"enabled": target, "reply": reply})
        if _read(client, plan, cwd)["enabled"] != target:
            raise TrustError("fixed Hook registration rollback did not settle")
