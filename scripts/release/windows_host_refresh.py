"""One bounded reload of the existing Windows daemon after verified install.

This is not live callback acceptance, native trust or a reason to restart/kill
anything. Missing/unsupported refresh leaves a usable committed install with
an explicit pending result. Never retry an uncertain write automatically.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from codex_hook_trust import NativeRejected, TrustError, definitions
from codex_host_client import HostClient
from current_host_migration import loaded_threads


def reload(client, *, config_file, cwd, plugin_root, plugin_id, verify_identity,
           thread_id=None):
    """Consume the real daemon client, never a newly spawned NativeClient."""
    config_file, cwd = Path(config_file), Path(cwd).resolve()
    ids = loaded_threads(client)
    if thread_id is not None and thread_id not in ids:
        raise TrustError("current thread is not loaded in the observed native host")
    before = client.call("config/read", {"cwd": str(cwd), "includeLayers": True})
    values = before.get("layers")
    if not isinstance(values, list) or any(not isinstance(row, dict) for row in values):
        raise TrustError("existing native host config layers are malformed")
    layers = [row for row in values
              if row.get("name", {}).get("type") == "user"
              and row["name"].get("file") == str(config_file)
              and row["name"].get("profile") is None and not row.get("disabledReason")]
    if len(layers) != 1 or not layers[0].get("version"):
        raise TrustError("existing native host user config layer is ambiguous")
    raw = config_file.read_bytes()
    verify_identity()
    reply = client.call("config/batchWrite", {"filePath": str(config_file),
        "expectedVersion": layers[0]["version"], "edits": [], "reloadUserConfig": True})
    if (reply.get("status") != "ok" or reply.get("filePath") != str(config_file)
            or not isinstance(reply.get("version"), str) or not reply["version"]):
        raise TrustError("existing native host reload did not acknowledge the exact config")
    verify_identity()
    if config_file.read_bytes() != raw:
        raise TrustError("configuration changed during native reload; concurrent writer retained")
    payload = client.call("hooks/list", {"cwds": [str(cwd)]})
    hooks = definitions(payload, cwd=cwd, plugin_root=plugin_root, plugin_id=plugin_id)
    selected = [hook for row in payload.get("data", []) for hook in row.get("hooks", [])
                if hook.get("pluginId") == plugin_id]
    if any(hook.get("trustStatus") != "trusted" for hook in selected):
        raise TrustError("existing native host still requires Hook trust review")
    if thread_id is not None and thread_id not in loaded_threads(client):
        raise TrustError("current thread disappeared during native reload")
    catalog = {"status": "unconfirmed", "live_adoption": "unobserved"}
    try:
        discovery = client.call("skills/list", {"cwds": [str(cwd)], "forceReload": True})
        values = discovery.get("data")
        rows = [row for row in values if isinstance(row, dict) and row.get("cwd") == str(cwd)] if isinstance(values, list) else []
        if len(rows) == 1 and rows[0].get("errors") == [] and isinstance(rows[0].get("skills"), list):
            catalog["status"] = "discovery_reloaded"
    except (NativeRejected, OSError):
        # Runtime reload has already acknowledged. A failed catalog read is a
        # separate observation gap, not permission to repeat the reload.
        pass
    verify_identity()
    if config_file.read_bytes() != raw:
        raise TrustError("configuration changed during native reload readback")
    return {"status": "native_reload_acknowledged", "live_execution": "unobserved",
            "config_sha256": hashlib.sha256(raw).hexdigest(), "loaded_thread_count": len(ids),
            "current_thread_preserved": True if thread_id is not None else None,
            "hooks": [{key: hook[key] for key in ("key", "eventName", "currentHash")} for hook in hooks],
            "config_edits": 0, "host_restarted": False, "automatic_retry": False,
            "skill_catalog": catalog, "static_catalog_acceptance": "unobserved"}


def refresh(*, codex_home, cwd, installed_path, thread_id=None):
    """Best-effort post-commit refresh. PID metadata is only a discovery hint."""
    result = {"status": "unavailable", "live_execution": "unobserved",
              "host_restarted": False, "automatic_retry": False,
              "reason": "Windows existing-host reload is unavailable"}
    if os.name != "nt":
        result["reason"] = "not_windows"
        return result
    try:
        from windows_host_socket import Process
        import codex_hook_package as package
        codex_home = Path(codex_home).resolve()
        pid_file = codex_home / "app-server-daemon/daemon.pid"
        with pid_file.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise TrustError("native host discovery exceeds bound")
        pid = json.loads(raw).get("pid")
        with Process(pid) as process:
            executable = Path(process.identity["executable"]).resolve(strict=True)
            releases = codex_home / "packages/app-server-daemon/releases"
            if executable.name.casefold() != "codex.exe" or not executable.is_relative_to(releases):
                raise TrustError("observed peer is not the installed managed Codex host")
            endpoint = codex_home / "app-server-control/app-server-control.sock"
            binding = package.read_binding(Path(installed_path))
            plugin_root = package.installed_root(codex_home, binding) if binding else Path(installed_path)
            plugin_id = package.SELECTOR if binding else "sulde@sulde-local"

            def verify():
                process.verify()
                if pid_file.read_bytes() != raw:
                    raise TrustError("native host discovery changed during reload")

            with HostClient(str(endpoint), expected_pid=pid, timeout=10) as client:
                verify()
                result.update(reload(client, config_file=codex_home / "config.toml", cwd=cwd,
                    plugin_root=plugin_root, plugin_id=plugin_id,
                    verify_identity=verify, thread_id=thread_id))
                result["host_identity"] = dict(process.identity)
                result.pop("reason", None)
    except (OSError, ValueError, AttributeError, RuntimeError) as error:
        # No config contents/argv/payloads in installer output. Preserve unknown
        # outcome: even after a timeout, do not issue another reload or restart.
        result["status"] = "reload_unconfirmed"
        result["reason"] = str(error) if isinstance(error, TrustError) else type(error).__name__
    return result
