"""Opt-in Windows native plugin-upgrade/notification fixture, no real model.

All host/config/marketplace/process state is owned by this fixture. The callback
is a generated test consumer, not a real desktop task. Artifact/Task Scheduler
installation is separately exercised by test_windows_install_flow.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/"scripts/release"), str(ROOT/"scripts/kb")]
from codex_hook_trust import NativeClient
from install_windows_notify import install, maintain, restore
from tests.test_windows_host_refresh import owned_windows_process, finish_windows_job
from tests.test_windows_notify import callback
from windows_host_socket import Process


def exercise(codex):
    if os.name != "nt" or not codex.is_absolute() or not codex.is_file():
        raise ValueError("explicit native Windows Codex executable required")
    root = ROOT/".codex-agent"/("notify-upgrade-"+uuid.uuid4().hex)
    root.mkdir(parents=True)
    home, cwd = root/"home", root/"workspace"
    home.mkdir(); cwd.mkdir()
    marker = root/"callback.json"
    helper = root/"codex-computer-use.exe"
    digest = callback(helper,
        "import json,os,sys\nfrom pathlib import Path\n"
        "assert sys.argv[1:4]==['turn-ended','--previous-notify','[]']\n"
        "value=json.loads(sys.argv[4])\nassert value['type']=='agent-turn-complete'\n"
        "Path(os.environ['NOTIFY_FIXTURE_CAPTURE']).write_text(json.dumps(value),encoding='utf-8')\n")
    peer_script = root/"peer.py"
    peer_script.write_text(
        "from pathlib import Path\nimport json,os,sys\n"
        "Path(sys.argv[1]).write_text(str(os.getpid()),encoding='utf-8')\n"
        "for line in sys.stdin:\n"
        " r=json.loads(line)\n"
        " if 'id' not in r: continue\n"
        " if r['method']=='initialize':\n"
        "  v={'protocolVersion':r['params']['protocolVersion'],'capabilities':{'tools':{}},"
        "'serverInfo':{'name':'owned-fixture','version':'1'}}\n"
        " else: v={'tools':[]} if r['method']=='tools/list' else {}\n"
        " print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':v}),flush=True)\n", encoding="utf-8")
    response_text, calls, notifications = ["Native normal control."], [], []

    class Provider(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            calls.append(self.path)
            item = {"type": "message", "id": "msg_fixture", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": response_text[0], "annotations": []}]}
            response = {"id": "resp_fixture", "status": "completed", "output": [item],
                        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
            events = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": []}},
                      {"type": "response.output_item.added", "output_index": 0, "item": item},
                      {"type": "response.output_item.done", "output_index": 0, "item": item},
                      {"type": "response.completed", "response": response}]
            body = "".join("event: "+e["type"]+"\ndata: "+json.dumps(e)+"\n\n" for e in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    legacy = [str(helper), "turn-ended", "--previous-notify", "[]"]
    cfg = 'notify = '+json.dumps(legacy)+'\nmodel_provider="fixture"\nmodel="fixture"\n'
    cfg += 'check_for_update_on_startup=false\n[features]\nhooks=true\n'
    cfg += '[model_providers.fixture]\nname="Loopback only"\nwire_api="responses"\nrequires_openai_auth=false\n'
    cfg += f'base_url="http://127.0.0.1:{server.server_port}/v1"\nrequest_max_retries=0\nstream_max_retries=0\n'
    for name in ("left", "right"):
        cfg += f'[mcp_servers.{name}]\ncommand='+json.dumps(sys.executable)+'\nargs='+json.dumps(
            ["-B", str(peer_script), str(root/(name+".pid"))])+'\nstartup_timeout_sec=10\n'
    (home/"config.toml").write_text(cfg, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP"}}
    env.update(USERPROFILE=str(root), APPDATA=str(root/"appdata"), LOCALAPPDATA=str(root/"local"),
               CODEX_HOME=str(home), PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8",
               NOTIFY_FIXTURE_CAPTURE=str(marker))

    def cli(*args):
        process, job = owned_windows_process([str(codex), *args], env=env, cwd=cwd,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = process.communicate(timeout=20)
            if process.returncode:
                raise AssertionError("owned CLI failed: "+err.decode("utf-8", errors="replace")[-1600:])
            return json.loads(out) if out.strip().startswith((b"{", b"[")) else out.decode()
        finally:
            finish_windows_job(job)

    def marketplace(version):
        market = root/("market-"+version)
        manifest = market/".agents/plugins/marketplace.json"
        plugin = market/"plugins/notify-fixture/.codex-plugin/plugin.json"
        manifest.parent.mkdir(parents=True); plugin.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"name": "notify-fixture", "interface": {"displayName": "Owned fixture"},
            "plugins": [{"name": "notify-fixture", "source": {"source": "local", "path": "./plugins/notify-fixture"},
                         "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}}]}), encoding="utf-8")
        plugin.write_text(json.dumps({"name": "notify-fixture", "version": version,
                                      "description": "Owned notification upgrade fixture"}), encoding="utf-8")
        return market

    owner, original_popen, original_loads = {}, subprocess.Popen, json.loads
    def hidden(*args, **kwargs):
        with mock.patch("codex_hook_trust.subprocess.Popen", original_popen):
            process, job = owned_windows_process(*args, **kwargs)
        owner["job"] = job
        return process

    def observe(*args, **kwargs):
        value = original_loads(*args, **kwargs)
        if isinstance(value, dict) and value.get("method") in {"turn/completed", "hook/completed"}:
            notifications.append(value)
        return value

    client = None
    try:
        cli("plugin", "marketplace", "add", str(marketplace("1.0.0")))
        first_install = cli("plugin", "add", "notify-fixture@notify-fixture", "--json")
        with mock.patch("codex_hook_trust.subprocess.Popen", side_effect=hidden):
            client = NativeClient(str(codex), environment=env, timeout=20)
        with mock.patch("codex_hook_trust.json.loads", side_effect=observe), ExitStack() as stack:
            thread = client.call("thread/start", {"cwd": str(cwd), "approvalPolicy": "never", "sandbox": "read-only"})["thread"]["id"]
            def turn(text):
                response_text[0] = text
                identifier = client.call("turn/start", {"threadId": thread, "input": [
                    {"type": "text", "text": "Owned synthetic notification control only."}]})["turn"]["id"]
                deadline = time.monotonic()+20
                while time.monotonic() < deadline:
                    client.call("thread/loaded/list", {})
                    if any(n["method"] == "turn/completed" and n["params"]["turn"]["id"] == identifier for n in notifications):
                        return identifier
                    time.sleep(.02)
                raise AssertionError("owned native turn timed out")
            turn("Native normal control.")
            deadline = time.monotonic()+5
            while not marker.is_file() and time.monotonic() < deadline:
                client.call("thread/loaded/list", {})
                time.sleep(.02)
            assert marker.is_file(), "short legacy callback must be a valid normal control"
            peers = [stack.enter_context(Process(int((root/(name+".pid")).read_text()))) for name in ("left", "right")]
            def verify():
                if client.process.poll() is not None:
                    raise AssertionError("owned native host exited")
                for peer in peers: peer.verify()
            installed = install(client, home=home, cwd=cwd, python=Path(sys.base_prefix)/"pythonw.exe",
                                expected_program_sha256=digest)
            assert maintain(client, home=home, cwd=cwd, verify_identity=verify)["status"] == "preserved"
            cli("plugin", "marketplace", "remove", "notify-fixture", "--json")
            cli("plugin", "marketplace", "add", str(marketplace("1.1.0")))
            second_install = cli("plugin", "add", "notify-fixture@notify-fixture", "--json")
            verify()
            layers = client.call("config/read", {"cwd": str(cwd), "includeLayers": True})["layers"]
            version = next(row["version"] for row in layers if row["name"].get("type") == "user")
            client.call("config/batchWrite", {"filePath": str(home/"config.toml"), "expectedVersion": version,
                "edits": [{"keyPath": "notify", "mergeStrategy": "replace", "value": legacy}], "reloadUserConfig": False})
            repaired = maintain(client, home=home, cwd=cwd, verify_identity=verify)
            assert repaired["status"] == "repaired_native_readback_verified", repaired
            identifier = turn("长消息🧪"*20000)
            receipt = json.loads(Path(installed["receipt"]).read_text())
            captured = json.loads(marker.read_text())
            assert receipt["status"] == "callback_completed" and receipt["input_bytes"] > 200000
            assert receipt["session_id"] == thread and receipt["turn_id"] == identifier
            assert captured["thread-id"] == thread and captured["turn-id"] == identifier
            assert "last-assistant-message" not in captured
            assert maintain(client, home=home, cwd=cwd, verify_identity=verify)["status"] == "preserved"
            restored = restore(client, home=home, cwd=cwd, backup=Path(repaired["backup"]))
            verify()
            assert thread in client.call("thread/loaded/list", {})["data"]
            result = {"status": "passed", "codex": str(codex), "host_pid": client.process.pid,
                "first_plugin_install": first_install, "second_plugin_install": second_install,
                "maintenance": repaired, "restore": restored, "callback": receipt,
                "same_host_thread_and_mcp_peers": True, "loopback_requests": len(calls),
                "scope": "native_fixture_plugins_and_fake_consumer_not_full_Sulde_install_or_GUI"}
            evidence = root/"result.json"
            with evidence.open("x", encoding="utf-8") as output:
                json.dump(result, output, ensure_ascii=True, indent=2)
            return {"evidence": str(evidence), **result}
    finally:
        if client is not None: client.close()
        if owner.get("job") is not None: finish_windows_job(owner["job"])
        server.shutdown(); server.server_close(); worker.join(timeout=2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path, required=True)
    print(json.dumps(exercise(parser.parse_args().codex), ensure_ascii=True))
