"""Actual Codex tools/hooks. A local response fixture never transports audit data."""
from collections import Counter
import hashlib
import http.server
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "integrations/codex/plugins/sulde/scripts"
HEALTH = ROOT / "scripts/kb/life-health.py"
sys.path.insert(0, str(ROOT / "scripts/release"))
from codex_hook_trust import NativeClient


def producer(source):
    """Synthetic child reports identity before the externally injected failure."""
    return '''import json, os, sys
payload = json.load(sys.stdin)
row = {"source": SOURCE, "session": payload.get("session_id"),
       "call": payload.get("tool_use_id"), "cwd": payload.get("cwd"),
       "event": payload.get("hook_event_name"), "script": __file__}
fd = os.open(os.environ["NATIVE_POSTTOOL_TRACE"], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
os.write(fd, (json.dumps(row) + "\\n").encode("utf-8"))
os.close(fd)
if os.path.exists(os.environ["NATIVE_POSTTOOL_FAULT"]):
    if SOURCE == "third_party":
        raise SystemExit(1)
    raise RuntimeError("isolated fixture failure")
'''.replace("SOURCE", repr(source))


@unittest.skipIf(os.name == "nt", "Native Windows CLI/PowerShell acceptance belongs to Windows")
@unittest.skipUnless(shutil.which("codex"), "native Codex CLI is required")
class NativePostToolDeliveryTests(unittest.TestCase):
    def test_real_tool_fault_automatic_delivery_aggregation_resume_and_isolation(self):
        with tempfile.TemporaryDirectory(prefix="life-r1-posttool-") as temporary:
            base = Path(temporary).resolve()
            workspace, lane = base / "workspace", base / "lane"
            workspace.mkdir()
            home = base / "home"
            codex_home, kb = home / ".codex", home / ".sulde/data/kb"
            codex_home.mkdir(parents=True)
            env = {k: v for k, v in os.environ.items() if k in {"PATH", "TMPDIR", "LANG", "LC_ALL"}}
            env.update(HOME=str(home), CODEX_HOME=str(codex_home), SULDE_HOME=str(home / ".sulde"),
                       SULDE_KB_HOME=str(kb), PYTHONDONTWRITEBYTECODE="1")
            callback_trace, aggregate_trace = base / "callbacks.jsonl", base / "aggregates.jsonl"
            fault = base / "injected-failure"
            env.update(NATIVE_POSTTOOL_TRACE=str(callback_trace), NATIVE_POSTTOOL_FAULT=str(fault))
            calls, protocol, issued_calls = [], [], []
            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_POST(self):
                    # Deliberately discard prompt and request contents immediately.
                    request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    protocol.append({"tools": [(t.get("type"), t.get("name")) for t in request.get("tools", [])],
                                     "tool_errors": [x.get("output") for x in request.get("input", []) if x.get("type") == "function_call_output"],
                                     "result_call_ids": [x.get("call_id") for x in request.get("input", []) if x.get("type") == "function_call_output"]})
                    calls.append(self.path)
                    number = len(calls)
                    if number % 2:
                        item = {"type": "function_call", "name": "exec_command", "id": f"fc_{number}",
                                "call_id": f"isolated_call_{number}", "arguments": json.dumps({
                                    "cmd": "printf 'once\\n' >> action-count.txt", "yield_time_ms": 1000})}
                        issued_calls.append(item["call_id"])
                    else:
                        item = {"type": "message", "id": f"msg_{number}", "role": "assistant", "status": "completed",
                                "content": [{"type": "output_text", "text": "Fixture complete.", "annotations": []}]}
                    response = {"id": f"resp_{number}", "status": "completed", "output": [item],
                                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
                    events = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": []}},
                              {"type": "response.output_item.added", "output_index": 0, "item": item},
                              {"type": "response.output_item.done", "output_index": 0, "item": item},
                              {"type": "response.completed", "response": response}]
                    body = "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            config = ('check_for_update_on_startup = false\nmodel_provider = "isolated"\nmodel = "fixture"\n'
                      '[features]\nhooks = true\n[model_providers.isolated]\nname = "Loopback test fixture"\n'
                      f'base_url = "http://127.0.0.1:{server.server_port}/v1"\nwire_api = "responses"\n'
                      'request_max_retries = 0\nstream_max_retries = 0\n')
            if os.environ.get("SULDE_ISOLATED_TEST_RUN_ID"):
                config = 'sandbox_mode = "danger-full-access"\n' + config
            for cwd in (workspace, lane):
                config += '[projects.' + json.dumps(str(cwd)) + ']\ntrust_level = "trusted"\n'
            config_file = codex_home / "config.toml"
            config_file.write_text(config)
            def command(argv, cwd=workspace, timeout=45):
                result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
                if argv[0] == "codex":
                    print("NATIVE_POSTTOOL_CLI=" + json.dumps({"argv": argv, "rc": result.returncode,
                          "stdout": result.stdout, "stderr": result.stderr}, sort_keys=True), flush=True)
                self.assertEqual(result.returncode, 0, result.stdout[-1000:] + result.stderr[-1500:])
                return result
            def hook(command_text):
                return {"type": "command", "command": command_text, "timeout": 5}
            def observed(name, argv):
                return shlex.join([sys.executable, "-B", str(SCRIPTS / "_hook_observer.py"),
                                   "--hook", name, "--stage", "adapter", "--timeout", "3", "--", *argv])
            failed = base / "project-failure.py"
            failed.write_text(producer("project"), encoding="utf-8")
            project = hook(observed("project:r1", [sys.executable, "-B", str(failed)]))
            (workspace / ".codex").mkdir()
            (workspace / ".codex/hooks.json").write_text(json.dumps({"hooks": {"PostToolUse": [
                {"matcher": "Bash", "hooks": [project, project]}]}}))
            # Native Stop invokes the actual background consumer, after delivery.
            # The test never reads events and feeds them into the recorder.
            stop = hook(shlex.join([sys.executable, "-B", str(HEALTH), "--aggregate"])
                        + " >> " + shlex.quote(str(aggregate_trace)))
            (codex_home / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [stop]}]}}))
            for argv in (["git", "init"], ["git", "add", ".codex"],
                         ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-m", "fixture"]):
                command(argv)
            command(["git", "worktree", "add", "-b", "lane", str(lane)])
            market = base / "market"
            plugins = []
            for name in ("sulde-r1", "third-party-r1"):
                plugin = market / "plugins" / name
                (plugin / ".claude-plugin").mkdir(parents=True)
                (plugin / ".claude-plugin/plugin.json").write_text(json.dumps({"name": name, "version": "1.0.0"}))
                (plugin / "hooks").mkdir()
                if name == "sulde-r1":
                    shutil.copytree(SCRIPTS, plugin / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
                    (plugin / "runtime/hooks").mkdir(parents=True)
                    (plugin / "runtime/scripts/kb").mkdir(parents=True)
                    # Real adapter and runtime entry; the fault marker is outside
                    # the trusted plugin, so injection never changes its definition.
                    (plugin / "runtime/hooks/post_tool_use.py").write_text(producer("sulde"), encoding="utf-8")
                    shutil.copytree(ROOT / "sulde", plugin / "runtime/sulde", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                    for helper in ("guardian_advisory.py", "sulde_paths.py"):
                        shutil.copyfile(ROOT / "scripts/kb" / helper, plugin / "runtime/scripts/kb" / helper)
                    cmd = 'sh "${CLAUDE_PLUGIN_ROOT}/scripts/run-hook.sh" post-tool-use'
                else:
                    (plugin / "hooks/failure.py").write_text(producer("third_party"), encoding="utf-8")
                    cmd = observed("third_party:r1", [sys.executable, "-B", str(plugin / "hooks/failure.py")])
                (plugin / "hooks/hooks.json").write_text(json.dumps({"hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": [hook(cmd)]}]}}))
                plugins.append({"name": name, "source": {"source": "local", "path": "./plugins/" + name},
                                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}})
            (market / ".agents/plugins").mkdir(parents=True)
            (market / ".agents/plugins/marketplace.json").write_text(json.dumps({"name": "life-r1-fixtures", "plugins": plugins}))
            command(["codex", "plugin", "marketplace", "add", str(market), "--json"])
            for plugin in plugins:
                command(["codex", "plugin", "add", plugin["name"] + "@life-r1-fixtures", "--json"])
            cwds = {"cwds": [str(workspace), str(lane)]}
            with NativeClient("codex", environment=env, timeout=15) as client:
                inventory = client.call("hooks/list", cwds)
                print("NATIVE_POSTTOOL_INVENTORY=" + json.dumps(inventory, sort_keys=True), flush=True)
                self.assertCountEqual([entry["cwd"] for entry in inventory["data"]], cwds["cwds"])
                discovered = {}
                for entry in inventory["data"]:
                    self.assertEqual(entry["errors"], [])
                    self.assertEqual(Counter(h["source"] for h in entry["hooks"]),
                                     {"user": 1, "project": 2, "plugin": 2})
                    self.assertEqual({h["pluginId"] for h in entry["hooks"] if h["source"] == "plugin"},
                                     {"sulde-r1@life-r1-fixtures", "third-party-r1@life-r1-fixtures"})
                    for h in entry["hooks"]:
                        self.assertTrue(h["enabled"])
                        self.assertEqual(h["trustStatus"], "untrusted")
                        if h["key"] in discovered:
                            self.assertEqual(discovered[h["key"]], h["currentHash"])
                        discovered[h["key"]] = h["currentHash"]
                self.assertEqual(len(discovered), 5)
                snapshot = client.call("config/read", {"includeLayers": True, "cwd": str(workspace)})
                user = next(layer for layer in snapshot["layers"]
                            if layer["name"].get("type") == "user" and layer["name"].get("file") == str(config_file))
                # The 0.164 native writer splits a compound plugin hash into
                # trusted_hash/trusted_content_hash. Writing it as one TOML
                # trusted_hash leaves discovered plugins in modified state.
                written = client.call("config/batchWrite", {"filePath": str(config_file),
                    "expectedVersion": user["version"], "reloadUserConfig": True,
                    "edits": [{"keyPath": "hooks.state." + json.dumps(key) + ".trusted_hash",
                               "value": value, "mergeStrategy": "replace"} for key, value in discovered.items()]})
                self.assertEqual(written["status"], "ok")
            # A fresh native process proves persisted trust, rather than an
            # in-memory acknowledgment or a fixture's hand-written config.
            with NativeClient("codex", environment=env, timeout=15) as client:
                trusted = client.call("hooks/list", cwds)
                stored = client.call("config/read", {"includeLayers": True, "cwd": str(workspace)})
            self.assertCountEqual([entry["cwd"] for entry in trusted["data"]], cwds["cwds"])
            for entry in trusted["data"]:
                self.assertEqual(entry["errors"], [])
                self.assertEqual({h["key"]: h["currentHash"] for h in entry["hooks"]}, discovered)
                self.assertTrue(all(h["trustStatus"] == "trusted" for h in entry["hooks"]))
            user = next(layer for layer in stored["layers"]
                        if layer["name"].get("type") == "user" and layer["name"].get("file") == str(config_file))
            states = user["config"]["hooks"]["state"]
            for key, value in discovered.items():
                parts = value.split("/")
                self.assertEqual(states[key]["trusted_hash"], parts[0])
                if len(parts) == 2:
                    self.assertEqual(states[key]["trusted_content_hash"], parts[1])
            print("NATIVE_POSTTOOL_TRUST=" + json.dumps({"write": written, "inventory": trusted,
                  "stored_fixture_states": states}, sort_keys=True), flush=True)
            sulde_hook = next(h for h in trusted["data"][0]["hooks"] if h["pluginId"] == "sulde-r1@life-r1-fixtures")
            expected_scripts = {"project": str(failed),
                                "third_party": str(market / "plugins/third-party-r1/hooks/failure.py"),
                                "sulde": str(Path(sulde_hook["sourcePath"]).parents[1] / "runtime/hooks/post_tool_use.py")}
            summaries, session = [], None
            for phase, cwd, resume in (("normal_control", workspace, False), ("new", workspace, False), ("resume", workspace, True),
                                       ("worktree_switch", lane, True), ("new_isolated_session", workspace, False)):
                if phase == "new":
                    # External failure injection follows a valid native normal
                    # control; no plugin bytes or native trust values change.
                    fault.touch()
                before_callbacks = len(callback_trace.read_text(encoding="utf-8").splitlines()) if callback_trace.exists() else 0
                before_aggregates = len(aggregate_trace.read_text(encoding="utf-8").splitlines()) if aggregate_trace.exists() else 0
                before_calls = len(calls)
                argv = ["codex", "-C", str(cwd), "exec"]
                if resume:
                    argv += ["resume", session]
                else:
                    # macOS cannot nest sandbox-exec. The official test runner
                    # already applies OS denial of production writes to children.
                    sandbox = "danger-full-access" if os.environ.get("SULDE_ISOLATED_TEST_RUN_ID") else "workspace-write"
                    argv += ["--sandbox", sandbox]
                argv += ["--json", "Run one isolated fixture action."]
                result = command(argv, cwd=cwd)
                self.assertEqual(len(calls) - before_calls, 2)
                call_id = issued_calls[-1]
                # Exec JSON renders a presentation item ID (e.g. item_1).
                # Native Hooks and the consumed function result retain the
                # provider call_id; bind that identity at both real boundaries.
                self.assertEqual(protocol[-1]["result_call_ids"].count(call_id), 1)
                events = [json.loads(line) for line in result.stdout.splitlines()]
                current = next(row["thread_id"] for row in events if row["type"] == "thread.started")
                if resume:
                    self.assertEqual(current, session)
                elif session:
                    self.assertNotEqual(current, session)
                if phase == "new":
                    session = current
                tool = [e["item"] for e in events if e["type"] == "item.completed" and e.get("item", {}).get("type") == "command_execution"]
                self.assertEqual(len(tool), 1, phase + " " + json.dumps(protocol)[-5000:] + result.stdout[-2000:] + result.stderr[-1000:])
                self.assertEqual(tool[0]["exit_code"], 0)
                callbacks = [json.loads(line) for line in callback_trace.read_text(encoding="utf-8").splitlines()][before_callbacks:]
                self.assertEqual(Counter(row["source"] for row in callbacks), {"project": 2, "sulde": 1, "third_party": 1}, callbacks)
                for row in callbacks:
                    self.assertEqual((row["session"], row["call"], row["cwd"], row["event"]),
                                     (current, call_id, str(cwd), "PostToolUse"))
                    self.assertEqual(row["script"], expected_scripts[row["source"]])
                aggregates = [json.loads(line) for line in aggregate_trace.read_text(encoding="utf-8").splitlines()][before_aggregates:]
                self.assertEqual(len(aggregates), 1)
                aggregated = aggregates[0]
                self.assertEqual(aggregated["observer_status"], "observed", aggregated)
                # Duplicate project callbacks produce one native-call fact. A
                # failing runtime also leaves the adapter's independent normal
                # exit fact, hence four archived rows after fault injection.
                self.assertEqual(aggregated["drain"], {"archived": 3 if phase == "normal_control" else 4,
                                                     "removed": 3 if phase == "normal_control" else 4,
                                                     "changed_problems": 0 if phase == "normal_control" else 3})
                status = json.loads(command([sys.executable, "-B", str(HEALTH), "--status"]).stdout)
                self.assertEqual(status["status"], "observed" if phase == "normal_control" else "open", status)
                with sqlite3.connect(f"file:{kb / 'life/problems/ledger.sqlite3'}?mode=ro", uri=True) as db:
                    facts = [json.loads(row[0]) for row in db.execute("SELECT row FROM processed")]
                selected = [row for row in facts if row["session_id"] == hashlib.sha256(current.encode()).hexdigest()
                            and row["workspace_id"] == hashlib.sha256(str(cwd).encode()).hexdigest()
                            and row["call_id"] == hashlib.sha256(call_id.encode()).hexdigest()]
                self.assertEqual(len(selected), 3 if phase == "normal_control" else 4, selected)
                self.assertEqual({r["source_kind"] for r in selected}, {"sulde", "project", "third_party"})
                self.assertEqual(len([r for r in selected if r["source_kind"] == "project"]), 1)
                self.assertTrue(all(r["tool_result"] == "success" and r["audit_delivery"] == "recorded" for r in selected))
                self.assertTrue(all(r["permission_decision"] == "unknown" for r in selected))
                failures = [row for row in selected if row["error_category"] != "normal"]
                self.assertEqual(aggregated["drain"]["changed_problems"], len({row["fingerprint"] for row in failures}))
                if phase == "normal_control":
                    self.assertEqual(failures, [])
                    self.assertEqual(status["problems"], [])
                else:
                    self.assertEqual(Counter(r["source_kind"] for r in failures), {"sulde": 1, "project": 1, "third_party": 1}, selected)
                    self.assertEqual({r["source_kind"]: r["error_category"] for r in failures},
                                     {"sulde": "internal_exception", "project": "internal_exception", "third_party": "nonzero_exit"})
                with sqlite3.connect(f"file:{kb / 'hook-observer/observations.sqlite3'}?mode=ro", uri=True) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 0)
                summaries.append({"phase": phase, "tool_exit_code": 0, "sources": sorted({r["source_kind"] for r in failures}),
                                  "tool_call": call_id, "display_item": tool[0]["id"], "session": current, "workspace": str(cwd),
                                  "callbacks": callbacks, "facts": selected, "aggregate": aggregated,
                                  "facts_count": len(facts), "problems": status["problems"]})
                print("NATIVE_POSTTOOL_PHASE=" + json.dumps(summaries[-1], sort_keys=True), flush=True)
            self.assertEqual((workspace / "action-count.txt").read_text().splitlines(), ["once"] * 4)
            self.assertEqual((lane / "action-count.txt").read_text().splitlines(), ["once"])
            self.assertEqual(len(calls), 10)
            # Automatic duplicate invocation and recurrence remain bounded by
            # native call identity: 3 distinct source failures per invocation.
            failures = [row for row in facts if row["error_category"] != "normal"]
            self.assertEqual(len(failures), 12)
            self.assertEqual(len({r["id"] for r in failures}), 12)
            self.assertEqual(len(facts), 19)
            self.assertEqual(sorted(p["occurrences"] for p in status["problems"]), [1, 1, 1, 3, 3, 3])
            evidence = {"schema": "life-r1-native-posttool-v1", "codex": command(["codex", "--version"]).stdout.strip(),
                        "platform": sys.platform, "tool_executions": 5, "normal_control_executions": 1,
                        "fault_executions": 4, "external_model_requests": 0,
                        "delivery": "native Hook command -> recorder -> native Stop consumer -> independent CLI/SQLite read",
                        "ingest_calls": 0, "guardian_installed": False, "sessions": summaries,
                        "blind_spots": ["unwrapped foreign Hooks", "Desktop ingress unavailable", "observer pre-start failure"]}
            descriptor, filename = tempfile.mkstemp(prefix="life-r1-native-evidence-", suffix=".json", dir="/private/tmp")
            os.close(descriptor)
            target = Path(filename)
            target.write_text(json.dumps(evidence, indent=2) + "\n")
            print("NATIVE_POSTTOOL_EVIDENCE=" + str(target), flush=True)
