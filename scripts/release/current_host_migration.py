"""Current-host maintenance observations and native config reload.

This is an alternative maintenance boundary, not a process-drain receipt.
Only one existing native backend and the executing thread may be active.
Other threads must be idle before the cache-changing transaction starts.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

from command_template import split_command_template
from codex_host_client import HostClient
from codex_hook_trust import TrustError


def validate(value):
    if (not isinstance(value, dict) or set(value) != {"socket", "thread_id"}
            or not isinstance(value["socket"], str)
            or not Path(value["socket"]).is_absolute()
            or str(Path(value["socket"]).resolve()) != value["socket"]
            or not re.fullmatch(r"[0-9a-f-]{36}", str(value["thread_id"]))):
        raise TrustError("invalid current-host migration identity")
    return value


def _process_is_exiting(row):
    state = row.get("state", "")
    return isinstance(state, str) and ("E" in state or state.startswith("Z"))


def _process_identity(row):
    return {key: row[key] for key in ("pid", "started", "executable")}


def _process_inventory():
    """Observe POSIX user processes using /bin/ps with fixed locale and PATH."""
    result = subprocess.run(
        ["/bin/ps", "-ww", "-U", str(os.getuid()), "-o", "pid=,ppid=,lstart=,stat=,comm="],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=10, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )
    if result.returncode:
        raise TrustError("process inventory unavailable")
    rows = []
    for line in result.stdout.splitlines():
        if "\ufffd" in line:
            raise TrustError("process inventory encoding is unknown")
        fields = line.split(None, 8)
        if len(fields) != 9:
            raise TrustError("process inventory malformed")
        rows.append({
            "pid": int(fields[0]),
            "parent_pid": int(fields[1]),
            "started": " ".join(fields[2:7]),
            "state": fields[7],
            "executable": fields[8],
        })
    return rows


def check_host(plan, rows, *, worker_pid=None):
    binding = validate(plan["current_host"])
    host = plan["maintenance_host"]
    by_pid = {row["pid"]: row for row in rows}
    if (len(by_pid) != len(rows) or host["pid"] not in by_pid
            or _process_identity(by_pid[host["pid"]]) != host
            or _process_is_exiting(by_pid[host["pid"]])):
        raise TrustError("current native host identity changed")
    if worker_pid is not None:
        parent, seen = worker_pid, set()
        while parent in by_pid and parent not in seen and parent != host["pid"]:
            seen.add(parent)
            parent = by_pid[parent]["parent_pid"]
        if parent != host["pid"]:
            raise TrustError("migration worker is not owned by the current native host")
    observed = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(host["pid"]), "-U", "-Fn"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=10, check=True)
    if "n" + binding["socket"] not in observed.stdout.splitlines():
        raise TrustError("native control socket is not held by the bound host")
    # This macOS migration proves actual Unix peer connections for TUI clients.
    # A process merely named codex, or an independent exec, is not covered.
    pids = [str(row["pid"]) for row in rows
            if "codex" in Path(row["executable"]).name.lower() and not _process_is_exiting(row)]
    if pids:
        sockets = subprocess.run(["/usr/sbin/lsof", "-n", "-a", "-p", ",".join(pids), "-U"],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace",
                                 timeout=10, check=True).stdout
        clients = connected_clients(sockets, host["pid"], binding["socket"])
        observed = subprocess.run(["/bin/ps", "-ww", "-p", ",".join(pids), "-o", "pid=,args="],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=10, check=True)
        seen = set()
        for line in observed.stdout.splitlines():
            pid, command = line.strip().split(None, 1)
            pid = int(pid)
            seen.add(pid)
            if pid == host["pid"]:
                continue
            row = by_pid[pid]
            if (Path(row["executable"]).name == "codex-code-mode-host"
                    and row["parent_pid"] == host["pid"]):
                continue
            # Full argv is transient, never persisted (may contain a prompt).
            args = split_command_template(command, os_name="posix")
            if args[1:4] == ["app-server", "daemon", "pid-update-loop"]:
                continue
            if (pid in clients and Path(row["executable"]).name == "codex"
                    and not any(word in args[1:] for word in ("app-server", "exec", "review"))):
                continue
            raise TrustError("uncovered Codex session/host observed: pid=" + str(pid))
        if seen != {int(pid) for pid in pids}:
            raise TrustError("Codex process inventory changed during observation")


def connected_clients(output, host_pid, socket_path):
    """macOS lsof Unix DEVICE/peer facts; unknown formats prove no coverage."""
    records = []
    for line in output.splitlines():
        parts = line.split(None, 7)
        if (len(parts) == 8 and parts[1].isdigit() and parts[4] == "unix"
                and re.fullmatch(r"0x[0-9a-f]+", parts[5])):
            records.append((int(parts[1]), parts[5], parts[7]))
    endpoints = {address for pid, address, name in records if pid == host_pid and name == socket_path}
    return {pid for pid, _, name in records if name.startswith("->") and name[2:] in endpoints}


def loaded_threads(client):
    ids, cursor = [], None
    for _ in range(100):
        result = client.call("thread/loaded/list", {"cursor": cursor})
        page = result.get("data")
        if not isinstance(page, list) or any(not isinstance(x, str) for x in page):
            raise TrustError("loaded thread inventory is malformed")
        ids.extend(page)
        cursor = result.get("nextCursor")
        if cursor is None:
            if len(ids) != len(set(ids)):
                raise TrustError("loaded thread inventory is ambiguous")
            return ids
    raise TrustError("loaded thread inventory exceeds bound")


def assert_quiet(plan, *, client_factory=HostClient):
    binding = validate(plan["current_host"])
    with client_factory(binding["socket"]) as client:
        ids = loaded_threads(client)
        if binding["thread_id"] not in ids:
            raise TrustError("executing thread is not loaded in the bound native host")
        for identifier in ids:
            row = client.call("thread/read", {"threadId": identifier, "includeTurns": False}).get("thread", {})
            if row.get("id") != identifier or not isinstance(row.get("status"), dict):
                raise TrustError("loaded thread state is unavailable")
            state = row["status"].get("type")
            if identifier == binding["thread_id"] and state == "active":
                continue
            if state != "idle":
                raise TrustError("another thread is not idle: " + identifier + " status=" + str(state))
    return {"status": "quiet_except_executing_thread", "loaded_threads": ids,
            "coverage": "bound-native-host-only-not-global-admission"}


def reload_host(plan, *, cwd, client_factory=HostClient):
    """Refresh the existing backend only. No approval values/settings are edited."""
    binding = validate(plan["current_host"])
    config_path = Path(plan["codex_home"]) / "config.toml"
    with client_factory(binding["socket"]) as client:
        inventory = loaded_threads(client)
        if binding["thread_id"] not in inventory:
            raise TrustError("executing thread disappeared before native reload")
        before = client.call("config/read", {"cwd": str(Path(cwd).resolve()), "includeLayers": True})
        layers = [row for row in before.get("layers", [])
                  if row.get("name", {}).get("type") == "user"
                  and row["name"].get("file") == str(config_path)
                  and row["name"].get("profile") is None and not row.get("disabledReason")]
        if len(layers) != 1 or not layers[0].get("version"):
            raise TrustError("native reload user layer is ambiguous")
        raw = config_path.read_bytes()
        reply = client.call("config/batchWrite", {"filePath": str(config_path),
            "expectedVersion": layers[0]["version"], "edits": [], "reloadUserConfig": True})
        if reply.get("status") != "ok":
            raise TrustError("native host reload did not acknowledge success")
        if config_path.read_bytes() != raw:
            raise TrustError("configuration changed during native reload; review concurrent writer")
        hooks = client.call("hooks/list", {"cwds": [str(Path(cwd).resolve())]})
        return {"status": "native_reload_acknowledged", "time": time.time(),
                "loaded_threads": inventory, "config_sha256": hashlib.sha256(raw).hexdigest(),
                "reply": reply,
                "hooks": [{k: h.get(k) for k in ("key", "eventName", "enabled", "trustStatus", "sourcePath", "pluginId")}
                          for row in hooks.get("data", []) for h in row.get("hooks", [])
                          if h.get("pluginId") in {"sulde@sulde-local", "sulde-hooks@sulde-local"}],
                "live_execution": "unobserved"}


def verify_fixed_hooks(hooks, codex_home):
    import codex_hook_package as package
    root = Path(codex_home) / "plugins/cache/sulde-local/sulde-hooks" / package.VERSION
    events = {"sessionStart", "userPromptSubmit", "preToolUse", "permissionRequest", "postToolUse", "stop"}
    if (len(hooks) != 6 or {h.get("eventName") for h in hooks} != events
            or len({h.get("key") for h in hooks}) != 6
            or root.is_symlink() or not root.is_dir()
            or any(h.get("pluginId") != package.SELECTOR or h.get("enabled") is not True
                   or h.get("trustStatus") != "trusted"
                   or not Path(h.get("sourcePath") or "/").is_relative_to(root) for h in hooks)):
        raise TrustError("reloaded fixed Hooks are not six unique enabled trusted entries")


def recovery_reload(transaction, *, cwd, required=False):
    """Reload before journal cleanup; failure retains exact recovery authority."""
    from codex_hook_trust import record
    from install_codex_plugin import InstallError
    plan = transaction.descriptor["expected_postconditions"].get("current_host_reload")
    if plan is None:
        return None
    result = {"status": "native_reload_unconfirmed", "live_execution": "unobserved"}
    try:
        rows = _process_inventory()
        host = plan["maintenance_host"]
        current = next((row for row in rows if row["pid"] == host["pid"]), None)
        if current is None or _process_identity(current) != host:
            if required:
                raise TrustError("current native host disappeared before commit cleanup")
            result["status"] = "original_host_no_longer_present"
        else:
            check_host(plan, rows, worker_pid=os.getpid() if required else None)
            result.update(reload_host(plan, cwd=cwd))
            if transaction.stage in {"committed", "postconditions_verified", "cleanup_complete"}:
                verify_fixed_hooks(result["hooks"], plan["codex_home"])
    except Exception as error:
        result.update(status="native_reload_failed", error=str(error))
        raise InstallError("current host reload incomplete; retain original transaction: " + str(error)) from error
    finally:
        record(transaction, "current-host-recovered", result)
    return result
