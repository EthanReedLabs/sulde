"""Native config-install fixture with real child death and durable service fakes.

Only the host registry/config transport, authority/Hook/MCP observations and Task
Scheduler service are substituted, like WindowsInstallFlowTests. Production
installer CLI, failure boundaries, artifact/files/journal/fence/config guards
run unchanged. State is local JSON in the owned temporary fixture, never real
host configuration or task service. This module is not packaged.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_windows_install_flow import WindowsInstallFlowTests
from tests.test_windows_scheduler_native import Transport, SID
from tests.windows_task_fixture import authority
from tests.test_codex_plugin_install import load_installer
import codex_plugin_config as config_guard
import windows_scheduler_install as controller

SCHEMA = "sulde-windows-config-test-services-v1"


def load_state(root):
    value = json.loads((root / "state.json").read_bytes())
    if value.get("schema") != SCHEMA:
        raise AssertionError("not a native configuration fixture")
    return value


def save_state(root, value):
    # One driver at a time. This is test service backing state, not authority.
    (root / "state.json").write_bytes(json.dumps(value, ensure_ascii=False).encode("utf-8"))


class PersistentTransport:
    def __init__(self, root):
        self.root = root

    def __call__(self, mode, request=None):
        value = load_state(self.root)
        transport = Transport(value["tasks"])
        result = transport(mode, request)
        if mode == "replace":
            value["tasks"] = transport.rows
            value["task_effects"].extend(transport.effects)
            save_state(self.root, value)
        return result


class NativeServices:
    def __init__(self, root):
        self.root = root.resolve(strict=True)
        if not self.root.name.startswith("sulde-win-flow-"):
            raise AssertionError("driver requires the owned Windows flow fixture")
        # Attach paths and real runner methods without re-running setUp, which
        # would destroy prior state. No inherited test methods are discovered.
        self.flow = WindowsInstallFlowTests("test_success_keeps_final_scheduler_seal_and_commits_real_journal")
        flow = self.flow
        flow.root = self.root
        flow.installer = load_installer()
        flow.sulde = self.root / ".sulde"
        flow.kb = flow.sulde / "data/kb"
        flow.codex_home = self.root / "codex-home"
        flow.artifact = self.root / "artifact"
        flow.fake_codex = self.root / "codex-fixture.exe"
        flow.python = flow.kb / "venv/Scripts/python.exe"
        flow.pythonw = flow.python.with_name("pythonw.exe")
        flow.config = flow.codex_home / "config.toml"
        flow.commands = []
        value = load_state(self.root)
        flow.marketplace = Path(value["marketplace"]) if value["marketplace"] else None
        flow.installation = value["installation"]

    def runner(self, command, **kwargs):
        flow = self.flow
        parts = [str(part) for part in command]
        host = parts[0] == str(flow.fake_codex)
        if host and parts[1:] == ["plugin", "list", "--json"]:
            return flow.installer.CommandResult(tuple(parts), 0,
                json.dumps({"installed": [] if flow.installation is None else [flow.installation]}), "")
        result = flow.runner(parts, **kwargs)
        if host:
            value = load_state(self.root)
            value["marketplace"] = str(flow.marketplace) if flow.marketplace else None
            value["installation"] = flow.installation
            if parts[1:3] == ["plugin", "add"]:
                value["effects"]["plugin_add"] = value["effects"].get("plugin_add", 0) + 1
                config = json.loads(flow.config.read_bytes())
                plugin = config.setdefault("plugins", {}).setdefault("sulde@sulde-local", {})
                plugin["enabled"] = True
                if os.environ.get("FAKE_DROP_PLUGIN_POLICY") == "1":
                    plugin.pop("mcp_servers", None)
                if os.environ.get("FAKE_CHANGE_UNRELATED") == "1":
                    config["profile"] = "user-concurrent"
                if os.environ.get("FAKE_CHANGE_PLUGIN_POLICY") == "1":
                    plugin["future_user_option"] = {"keep": "user-concurrent"}
                flow.config.write_bytes(json.dumps(config, ensure_ascii=False).encode("utf-8"))
            save_state(self.root, value)
        return result

    def contexts(self):
        stack = ExitStack()
        flow = self.flow

        class ConfigClient:
            def __init__(self, codex):
                if codex != str(flow.fake_codex):
                    raise AssertionError("unexpected native host")
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return None
            def call(self, method, params):
                if method != "config/read":
                    raise AssertionError(method)
                raw = flow.config.read_bytes()
                return {"layers": [{"name": {"type": "user", "file": str(flow.config)},
                    "version": hashlib.sha256(raw).hexdigest(), "config": json.loads(raw)}]}

        stack.enter_context(mock.patch.object(config_guard, "NativeClient", ConfigClient))
        stack.enter_context(mock.patch.object(flow.installer, "_installed_native_runtime_authority",
            side_effect=lambda plugin, sealed, **kw: authority(plugin / "runtime", sealed["generation"], flow.fake_codex)))
        stack.enter_context(mock.patch.object(flow.installer, "_smoke_installed", return_value={
            "observation_source": "fixture_only_no_live_host", "hook_trust": {"status": "fixture_unverified"},
            "host_readiness": {"status": "fixture_unverified"},
            "supervision_protocol": {"status": "fixture_unverified"}}))
        stack.enter_context(mock.patch.object(controller, "current_sid", return_value=SID))
        stack.enter_context(mock.patch.object(controller, "transport_for",
            return_value=PersistentTransport(self.root)))
        # Inject the service runner at the public boundary only. The actual
        # CLI parsing/error handling and os._exit(86) failpoints stay intact.
        install, recover = flow.installer.install, flow.installer.recover_only
        def with_runner(function):
            def call(*args, **kwargs):
                kwargs["runner"] = self.runner
                return function(*args, **kwargs)
            return call
        stack.enter_context(mock.patch.object(flow.installer, "install", with_runner(install)))
        stack.enter_context(mock.patch.object(flow.installer, "recover_only", with_runner(recover)))
        return stack


class WindowsConfigurationInstallFixture:
    """Opt-in mixin for the original eight assertion bodies, no new skips."""
    def setUp(self):
        flow = WindowsInstallFlowTests("test_success_keeps_final_scheduler_seal_and_commits_real_journal")
        self.addCleanup(flow.doCleanups)
        flow.setUp()
        self.root, self.codex_home = flow.root, flow.codex_home
        self.kb_home, self.artifact, self.fake = flow.kb, flow.artifact, flow.fake_codex
        self.state = self.root / "state.json"
        save_state(self.root, {"schema": SCHEMA, "marketplace": None, "installation": None,
            "effects": {}, "tasks": flow.transport.rows, "task_effects": [], "invocations": []})

    def run_driver(self, *, recover_only=False, read_host=False, failpoint=None, extra_environment=None):
        environment = {**os.environ, "SULDE_INSTALL_FAILPOINT": failpoint or ""}
        environment.update(extra_environment or {})
        return subprocess.run([sys.executable, "-X", "utf8", "-B", str(Path(__file__).resolve()),
            "--root", str(self.root), *(["--recover-only"] if recover_only else []),
            *(["--read-host"] if read_host else [])], cwd=ROOT, env=environment,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW, check=False)

    def run_installer(self, *, failpoint=None, extra_environment=None, recover_only=False):
        return self.run_driver(failpoint=failpoint, extra_environment=extra_environment, recover_only=recover_only)

    def run_host_read(self):
        return self.run_driver(read_host=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--recover-only", action="store_true")
    parser.add_argument("--read-host", action="store_true")
    args = parser.parse_args()
    services = NativeServices(args.root)
    value = load_state(services.root)
    value["invocations"].append({"pid": os.getpid(),
        "mode": "read" if args.read_host else "recover" if args.recover_only else "install"})
    save_state(services.root, value)
    flow = services.flow
    with services.contexts():
        if args.read_host:
            result = services.runner([str(flow.fake_codex), "plugin", "list", "--json"])
            print(result.stdout)
            return result.returncode
        argv = [str(ROOT / "scripts/release/install_codex_plugin.py"),
            "--artifact-root", str(flow.artifact), "--kb-home", str(flow.kb),
            "--codex", str(flow.fake_codex), "--platform", "windows", "--json",
            *(["--recover-only"] if args.recover_only else [])]
        with mock.patch.object(sys, "argv", argv):
            return flow.installer.main()


if __name__ == "__main__":
    raise SystemExit(main())
