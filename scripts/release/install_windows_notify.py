#!/usr/bin/env python3
"""Install one explicitly approved Windows stdin notification compatibility hook.

Uses the existing native config API with expected-version CAS. Never restores an
entire config, grants unrelated trust, reloads MCP, or retries an unknown write.
The user must accept Stop-attempt timing, which is not AfterAgent timing.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[2]


def _toml_loads(text):
    try:
        from sulde.platform.runtime import PlatformUnavailable, toml_loads
    except ImportError:
        import importlib.util as _iu
        _spec = _iu.spec_from_file_location("sulde.platform.runtime", ROOT / "sulde/platform/runtime.py")
        assert _spec is not None and _spec.loader is not None
        _mod = _iu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        PlatformUnavailable, toml_loads = _mod.PlatformUnavailable, _mod.toml_loads
    try:
        return toml_loads(text)
    except PlatformUnavailable as error:
        raise RuntimeError("notification_toml_parser_unavailable") from error


def private_backup(home, raw, plan):
    from windows_secure_store import ensure_private_directory
    from windows_notify import receipt
    backup = home/"backups"/("windows-notify-"+uuid.uuid4().hex)
    with closing(ensure_private_directory(backup)) as private:
        private.private_security_stamp()
        (backup/"before.toml").write_bytes(raw)
        receipt(backup/"installation.json", plan)
    return backup


def regular_bytes(path):
    before = path.lstat()
    if (not path.is_absolute() or path.resolve() != path or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1 or getattr(before, "st_file_attributes", 0) & 0x400):
        raise RuntimeError("notification_file_identity_requires_review")
    raw = path.read_bytes()
    after = path.lstat()
    identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
    if identity(before) != identity(after):
        raise RuntimeError("notification_file_changed_during_read")
    return raw


def group_for(argv):
    return {"hooks": [{"type": "command", "command": subprocess.list2cmdline(argv), "timeout": 10,
                       "statusMessage": "Completing Computer Use notification"}]}


@contextmanager
def current_host(home, *, apply_version=None):
    """One target/lifetime owner shared by maintenance and explicit restore."""
    from codex_host_client import HostClient
    from windows_host_socket import Process
    pid_file = home/"app-server-daemon/daemon.pid"
    with pid_file.open("rb") as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise RuntimeError("native_host_discovery_exceeds_bound")
    with Process(json.loads(raw)["pid"]) as process:
        executable = Path(process.identity["executable"]).resolve(strict=True)
        releases = home/"packages/app-server-daemon/releases"
        if executable.name.casefold() != "codex.exe" or not executable.is_relative_to(releases):
            raise RuntimeError("not_the_installed_managed_codex_host")
        if apply_version and executable != releases/apply_version/"bin/codex.exe":
            raise RuntimeError("host_version_differs_from_native_test")
        def verify():
            process.verify()
            if pid_file.read_bytes() != raw:
                raise RuntimeError("host_discovery_changed")
        with HostClient(str(home/"app-server-control/app-server-control.sock"),
                        expected_pid=process.pid, timeout=10) as client:
            verify()
            yield client, process, verify


def read_layer(client, home, cwd):
    reply = client.call("config/read", {"cwd": str(cwd), "includeLayers": True})
    rows = [row for row in reply["layers"] if row["name"].get("type") == "user"
            and row["name"].get("file") == str(home/"config.toml")
            and row["name"].get("profile") is None and not row.get("disabledReason")]
    if len(rows) != 1 or not rows[0].get("version"):
        raise RuntimeError("native_user_layer_is_ambiguous")
    if reply.get("config", {}).get("features", {}).get("hooks") is not True:
        raise RuntimeError("hooks_not_enabled_no_feature_change_authorized")
    return {**rows[0], "effective_notify": reply.get("config", {}).get("notify")}


def write(client, home, edits, *, version, reload):
    reply = client.call("config/batchWrite", {"filePath": str(home/"config.toml"),
        "expectedVersion": version, "edits": edits, "reloadUserConfig": reload})
    if reply.get("status") != "ok":
        raise RuntimeError("native_config_write_unconfirmed")


def hooks(client, cwd):
    reply = client.call("hooks/list", {"cwds": [str(cwd)]})
    rows = [row for row in reply["data"] if row.get("cwd") == str(cwd)]
    if len(rows) != 1 or rows[0].get("errors"):
        raise RuntimeError("native_hook_discovery_unavailable")
    return rows[0]["hooks"]


def fingerprint(rows):
    return {row["key"]: {key: row.get(key) for key in ("enabled", "trustStatus", "currentHash")}
            for row in rows}


def protected(value, *, group, key):
    value = copy.deepcopy(value)
    value.pop("notify", None)
    table = value.get("hooks", {})
    if "Stop" in table:
        table["Stop"] = [row for row in table["Stop"] if row != group]
        if not table["Stop"]:
            table.pop("Stop")
    if "state" in table:
        table["state"].pop(key, None)
        if not table["state"]:
            table.pop("state")
    if not table:
        value.pop("hooks", None)
    return value


def restore(client, *, home, cwd, backup):
    """Revert only still-owned fields; refuse drift, never replay a whole file."""
    home, cwd = home.resolve(), cwd.resolve()
    if backup.parent != home/"backups" or backup.resolve() != backup:
        raise RuntimeError("restore_requires_original_private_backup")
    from windows_secure_store import Directory
    with closing(Directory(backup)) as private:
        private.private_security_stamp()
        plan = json.loads((backup/"installation.json").read_text(encoding="utf-8"))
    if plan.get("schema") == "windows-notify-repair-v1":
        return restore_notify(client, home=home, cwd=cwd, backup=backup, plan=plan)
    if plan.get("schema") != "windows-notify-install-v1" or not plan.get("hook_key"):
        raise RuntimeError("backup_has_no_discovered_notification_hook")
    group, key = plan["new_group"], plan["hook_key"]
    layer = read_layer(client, home, cwd)
    before = _toml_loads((home/"config.toml").read_text(encoding="utf-8-sig"))
    stops = before.get("hooks", {}).get("Stop", [])
    state = before.get("hooks", {}).get("state", {}).get(key)
    if (read_layer(client, home, cwd)["version"] != layer["version"]
            or stops != plan["old_stop_groups"]+[group]
            or before.get("notify") not in ([], plan["old_notify"])
            or state not in (None, {"trusted_hash": plan["trusted_hash"]})):
        raise RuntimeError("restore_owned_fields_changed_no_write")
    prior_hooks = [row for row in hooks(client, cwd) if row["key"] != key]
    edits = [{"keyPath": "hooks.Stop", "mergeStrategy": "replace", "value": plan["old_stop_groups"] or None},
             {"keyPath": "notify", "mergeStrategy": "replace", "value": plan["old_notify"]}]
    if state is not None:
        edits.append({"keyPath": "hooks.state."+json.dumps(key), "mergeStrategy": "replace", "value": None})
    from windows_notify import receipt as atomic_receipt
    plan["stage"] = "restore_write_started"
    atomic_receipt(backup/"installation.json", plan)
    write(client, home, edits, version=layer["version"], reload=True)
    after = _toml_loads((home/"config.toml").read_text(encoding="utf-8-sig"))
    after_hooks = hooks(client, cwd)
    if (after.get("notify") != plan["old_notify"]
            or after.get("hooks", {}).get("Stop", []) != plan["old_stop_groups"]
            or key in after.get("hooks", {}).get("state", {})
            or protected(after, group=group, key=key) != protected(before, group=group, key=key)
            or any(row["key"] == key for row in after_hooks)
            or fingerprint(after_hooks) != fingerprint(prior_hooks)):
        raise RuntimeError("restore_readback_differs_evidence_retained")
    plan["stage"] = "restored_native_readback_verified"
    atomic_receipt(backup/"installation.json", plan)
    return {"status": plan["stage"], "backup": str(backup), "other_configuration_preserved": True,
            "script_retained_unreferenced": plan["script"]}


def restore_notify(client, *, home, cwd, backup, plan):
    """The automatic maintenance owns notify only, not Hook definitions/trust."""
    from windows_notify import receipt
    layer = read_layer(client, home, cwd)
    before = _toml_loads((home/"config.toml").read_text(encoding="utf-8-sig"))
    if before.get("notify") != [] or read_layer(client, home, cwd)["version"] != layer["version"]:
        raise RuntimeError("restore_owned_notify_changed_no_write")
    prior = fingerprint(hooks(client, cwd))
    plan["stage"] = "restore_write_started"
    receipt(backup/"installation.json", plan)
    write(client, home, [{"keyPath": "notify", "mergeStrategy": "replace", "value": plan["old_notify"]}],
          version=layer["version"], reload=True)
    after = _toml_loads((home/"config.toml").read_text(encoding="utf-8-sig"))
    expected = {**before, "notify": plan["old_notify"]}
    if after != expected or fingerprint(hooks(client, cwd)) != prior:
        raise RuntimeError("restore_readback_differs_evidence_retained")
    plan["stage"] = "restored_native_readback_verified"
    receipt(backup/"installation.json", plan)
    return {"status": plan["stage"], "backup": str(backup), "other_configuration_preserved": True}


def maintain(client, *, home, cwd, verify_identity):
    """Maintain an already trusted exact entry; never enroll or grant trust."""
    from command_template import split_command_template
    from windows_notify import receipt
    home, cwd = home.resolve(), cwd.resolve()
    result = {"status": "review_required", "config_edits": 0, "trust_writes": 0,
              "live_execution": "unobserved", "host_restarted": False, "automatic_retry": False}
    verify_identity()
    layer = read_layer(client, home, cwd)
    raw = (home/"config.toml").read_bytes()
    before = _toml_loads(raw.decode("utf-8-sig"))
    if layer["effective_notify"] != before.get("notify"):
        return {**result, "reason": "effective_notification_override_preserved"}
    if read_layer(client, home, cwd)["version"] != layer["version"]:
        return {**result, "reason": "configuration_changed_during_observation"}
    candidates = []
    for group in before.get("hooks", {}).get("Stop", []):
        for handler in group.get("hooks", []):
            command = handler.get("command", "")
            if handler.get("type") == "command" and "computer-use-notify-" in command:
                candidates.append((group, command))
    if not candidates:
        return {**result, "status": "not_managed", "reason": "initial_registration_requires_explicit_approval"}
    if len(candidates) != 1:
        return {**result, "reason": "ambiguous_notification_entries"}
    group, command = candidates[0]
    try:
        argv = split_command_template(command, os_name="nt")
        if (len(argv) != 11 or argv[1:4] != ["-I", "-S", "-B"]
                or argv[5] != "--program" or argv[7] != "--sha256" or argv[9] != "--receipt"
                or not re.fullmatch(r"[0-9a-f]{64}", argv[8]) or group != group_for(argv)):
            raise RuntimeError("notification_command_requires_review")
        python, script, program, saved = map(Path, (argv[0], argv[4], argv[6], argv[10]))
        source = Path(__file__).with_name("windows_notify.py").read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        expected = home/"hooks"/f"computer-use-notify-{digest[:12]}.py"
        if (script != expected or saved != script.with_suffix(".last.json")
                or python.name.casefold() != "pythonw.exe" or program.name.casefold() != "codex-computer-use.exe"
                or regular_bytes(script) != source
                or hashlib.sha256(regular_bytes(program)).hexdigest() != argv[8]):
            raise RuntimeError("notification_source_or_program_requires_review")
        regular_bytes(python)
        prior_rows = hooks(client, cwd)
        prior = fingerprint(prior_rows)
        selected = [row for row in prior_rows if row.get("command") == command]
        if (len(prior) != len(prior_rows) or len(selected) != 1
                or selected[0].get("eventName") != "stop" or selected[0].get("source") != "user"
                or selected[0].get("sourcePath") != str(home/"config.toml")
                or selected[0].get("enabled") is not True or selected[0].get("trustStatus") != "trusted"):
            raise RuntimeError("notification_native_trust_requires_review")
        hook = selected[0]
        if before.get("hooks", {}).get("state", {}).get(hook["key"], {}).get("trusted_hash") != hook["currentHash"]:
            raise RuntimeError("notification_trust_binding_changed")
        notify = before.get("notify")
        if notify in (None, []):
            verify_identity()
            if ((home/"config.toml").read_bytes() != raw or regular_bytes(script) != source
                    or hashlib.sha256(regular_bytes(program)).hexdigest() != argv[8]):
                raise RuntimeError("configuration_changed_during_observation")
            return {**result, "status": "preserved", "reason": "trusted_stdin_route_already_active"}
        if notify != [str(program), "turn-ended", "--previous-notify", "[]"]:
            raise RuntimeError("custom_notification_chain_preserved")
    except (OSError, ValueError, RuntimeError) as error:
        return {**result, "reason": str(error) if isinstance(error, RuntimeError) else type(error).__name__}
    plan = {"schema": "windows-notify-repair-v1", "old_notify": notify, "hook_key": hook["key"],
            "trusted_hash": hook["currentHash"], "stage": "prepared", "native_before": prior}
    backup = private_backup(home, raw, plan)
    result["backup"] = str(backup)
    try:
        verify_identity()
        if (fingerprint(hooks(client, cwd)) != prior or regular_bytes(script) != source
                or hashlib.sha256(regular_bytes(program)).hexdigest() != argv[8]):
            raise RuntimeError("notification_inputs_changed_before_write")
        plan["stage"] = "notify_write_started"
        receipt(backup/"installation.json", plan)
        # A single version-checked edit. Never rewrite or re-trust any Hook.
        result["config_edits"] = None  # unknown until write and readback agree
        write(client, home, [{"keyPath": "notify", "mergeStrategy": "replace", "value": []}],
              version=layer["version"], reload=True)
        after = _toml_loads((home/"config.toml").read_text(encoding="utf-8-sig"))
        verify_identity()
        if (after != {**before, "notify": []} or fingerprint(hooks(client, cwd)) != prior
                or regular_bytes(script) != source
                or hashlib.sha256(regular_bytes(program)).hexdigest() != argv[8]):
            raise RuntimeError("notification_repair_readback_differs")
        plan["stage"] = "repaired_native_readback_verified"
        receipt(backup/"installation.json", plan)
        return {**result, "status": plan["stage"], "config_edits": 1}
    except Exception as error:
        # This effect boundary must return uncertainty even if recording the
        # failure itself is unavailable; the installer must not reload/retry it.
        plan.update(last_stage=plan["stage"], stage="repair_unconfirmed", error_type=type(error).__name__)
        failed = {**result, "status": "repair_unconfirmed", "reason": type(error).__name__}
        try:
            receipt(backup/"installation.json", plan)
        except OSError:
            failed["evidence_update"] = "unavailable_original_backup_retained"
        return failed


def refresh(*, codex_home, cwd, thread_id=None):
    """Best-effort installer participant after plugin commit, not its rollback."""
    result = {"status": "unavailable", "config_edits": 0, "trust_writes": 0,
              "live_execution": "unobserved", "host_restarted": False, "automatic_retry": False}
    if os.name != "nt":
        return {**result, "reason": "not_windows"}
    try:
        from current_host_migration import loaded_threads
        home = Path(codex_home).resolve()
        with current_host(home) as (client, process, verify):
            initial = loaded_threads(client)
            if thread_id is not None and thread_id not in initial:
                raise RuntimeError("executing_thread_not_loaded")
            result.update(maintain(client, home=home, cwd=Path(cwd), verify_identity=verify))
            verify()
            if not set(initial).issubset(loaded_threads(client)):
                raise RuntimeError("loaded_threads_changed")
            result.update(host_pid=process.pid, loaded_threads_preserved=True)
    except (OSError, ValueError, RuntimeError, KeyError, AttributeError) as error:
        # A partially completed operation is never relabeled unavailable/success.
        result["status"] = "repair_unconfirmed" if "backup" in result else "unavailable"
        result["reason"] = type(error).__name__
    return result


def install(client, *, home, cwd, python, expected_program_sha256):
    if os.name != "nt":
        raise RuntimeError("native_windows_required")
    home, cwd = home.resolve(), cwd.resolve()
    source = Path(__file__).with_name("windows_notify.py")
    source_bytes = source.read_bytes()
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    layer = read_layer(client, home, cwd)
    raw = (home/"config.toml").read_bytes()
    before = _toml_loads(raw.decode("utf-8-sig"))
    if read_layer(client, home, cwd)["version"] != layer["version"]:
        raise RuntimeError("config_changed_during_preflight")
    notify = before.get("notify")
    if (not isinstance(notify, list) or len(notify) != 4
            or notify[1:3] != ["turn-ended", "--previous-notify"]
            or json.loads(notify[3]) != []):
        raise RuntimeError("only_empty_computer_use_previous_notify_is_supported")
    program = Path(notify[0])
    if (not program.is_absolute() or program.name.casefold() != "codex-computer-use.exe"
            or hashlib.sha256(program.read_bytes()).hexdigest() != expected_program_sha256):
        raise RuntimeError("computer_use_program_changed_since_verification")
    if not python.is_absolute() or not python.is_file():
        raise RuntimeError("pythonw_unavailable")
    directory = home/"hooks"
    if directory.resolve() != directory:
        raise RuntimeError("hook_directory_is_aliased")
    destination = directory/f"computer-use-notify-{source_sha[:12]}.py"
    receipt = directory/f"computer-use-notify-{source_sha[:12]}.last.json"
    group = group_for([str(python), "-I", "-S", "-B", str(destination),
        "--program", str(program), "--sha256", expected_program_sha256, "--receipt", str(receipt)])
    command = group["hooks"][0]["command"]
    previous_stops = before.get("hooks", {}).get("Stop", [])
    if not isinstance(previous_stops, list) or group in previous_stops:
        raise RuntimeError("notification_hook_already_present_or_ambiguous")
    prior_hooks = hooks(client, cwd)
    plan = {"schema": "windows-notify-install-v1", "source_sha256": source_sha,
        "script": str(destination), "receipt": str(receipt), "program": str(program),
        "program_sha256": expected_program_sha256, "python": str(python),
        "old_notify": notify, "old_stop_groups": previous_stops, "new_group": group,
        "native_before": fingerprint(prior_hooks), "stage": "prepared"}
    backup = private_backup(home, raw, plan)
    def record():
        from windows_notify import receipt as atomic_receipt
        atomic_receipt(backup/"installation.json", plan)
    record()
    try:
        directory.mkdir(exist_ok=True)
        if destination.exists():
            if destination.is_symlink() or destination.read_bytes() != source_bytes:
                raise RuntimeError("content_addressed_script_conflict")
        else:
            with destination.open("xb") as output:
                output.write(source_bytes); output.flush(); os.fsync(output.fileno())
        if (home/"config.toml").read_bytes() != raw:
            raise RuntimeError("config_changed_before_publication")
        # Stage only a not-yet-trusted definition. Loaded threads keep legacy
        # notification until the following atomic trust+notify commit.
        plan["stage"] = "definition_write_started"; record()
        write(client, home, [{"keyPath": "hooks.Stop", "mergeStrategy": "replace",
            "value": previous_stops+[group]}], version=layer["version"], reload=False)
        selected = [row for row in hooks(client, cwd) if row.get("command") == command
                    and row.get("eventName") == "stop" and row.get("source") == "user"]
        if len(selected) != 1 or selected[0].get("enabled") is not True:
            raise RuntimeError("new_hook_discovery_differs")
        hook = selected[0]
        key = hook["key"]
        staged_layer = read_layer(client, home, cwd)
        staged = _toml_loads((home/"config.toml").read_text(encoding="utf-8-sig"))
        if (read_layer(client, home, cwd)["version"] != staged_layer["version"]
                or staged.get("notify") != notify
                or staged.get("hooks", {}).get("Stop") != previous_stops+[group]
                or key in before.get("hooks", {}).get("state", {})
                or protected(staged, group=group, key=key) != protected(before, group=group, key=key)
                or destination.read_bytes() != source_bytes):
            raise RuntimeError("staged_configuration_or_script_changed")
        plan.update(stage="commit_started", hook_key=key, trusted_hash=hook["currentHash"]); record()
        write(client, home, [
            {"keyPath": "hooks.state."+json.dumps(key)+".trusted_hash", "mergeStrategy": "replace", "value": hook["currentHash"]},
            {"keyPath": "notify", "mergeStrategy": "replace", "value": []}],
            version=staged_layer["version"], reload=True)
        after = _toml_loads((home/"config.toml").read_text(encoding="utf-8-sig"))
        after_hooks = hooks(client, cwd)
        own = [row for row in after_hooks if row["key"] == key]
        unrelated = [row for row in after_hooks if row["key"] != key]
        if (after.get("notify") != [] or after.get("hooks", {}).get("Stop") != previous_stops+[group]
                or protected(after, group=group, key=key) != protected(before, group=group, key=key)
                or len(own) != 1 or own[0].get("trustStatus") != "trusted"
                or own[0].get("currentHash") != hook["currentHash"] or own[0].get("enabled") is not True
                or destination.read_bytes() != source_bytes
                or fingerprint(unrelated) != fingerprint(prior_hooks)):
            raise RuntimeError("installation_readback_differs_evidence_retained")
        plan["stage"] = "installed_native_readback_verified"; record()
        return {"status": plan["stage"], "backup": str(backup), "script": str(destination),
            "receipt": str(receipt), "hook_key": key, "hook_hash": hook["currentHash"],
            "other_configuration_preserved": True, "other_hooks_preserved": True,
            "live_callback": "unobserved", "timing": "Stop_attempt_compatibility_accepted"}
    except BaseException as error:
        plan.update(last_stage=plan["stage"], stage="incomplete_evidence_retained", error_type=type(error).__name__)
        record()
        raise RuntimeError("notification_install_incomplete; inspect private evidence: "+str(backup)) from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--apply", action="store_true")
    action.add_argument("--restore", type=Path)
    parser.add_argument("--expected-program-sha256")
    parser.add_argument("--codex-home", type=Path, help="target home; defaults to CODEX_HOME or ~/.codex")
    args = parser.parse_args()
    if args.apply and not args.expected_program_sha256:
        parser.error("--apply requires --expected-program-sha256")
    from current_host_migration import loaded_threads
    home = Path(args.codex_home or os.environ.get("CODEX_HOME") or Path.home()/".codex").expanduser().resolve()
    # A restore grants no trust; retain the independent strict apply boundary.
    version = "0.166.0-x86_64-pc-windows-msvc" if args.apply else None
    with current_host(home, apply_version=version) as (client, process, verify):
        loaded = loaded_threads(client)
        cwd = ROOT.parent.parent if ROOT.parent.name == ".worktrees" else ROOT
        result = (install(client, home=home, cwd=cwd, python=Path(sys.base_prefix)/"pythonw.exe",
                          expected_program_sha256=args.expected_program_sha256)
                  if args.apply else restore(client, home=home, cwd=cwd, backup=args.restore))
        verify()
        if not set(loaded).issubset(loaded_threads(client)):
            raise RuntimeError("host_or_loaded_threads_changed_after_install")
        result.update(host_pid=process.pid, host_restarted=False, loaded_threads_preserved=True,
                      explicit_mcp_reload=False)
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
