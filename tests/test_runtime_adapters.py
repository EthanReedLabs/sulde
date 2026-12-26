"""Actual runner and local protocol process. No model or external API involved."""
import hashlib
import json
import os
import select
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime_adapters import CONFIG_SCHEMA, PROVIDER, ResultStream, load_config, parser_identity
from execution_backend import ExecutionBackend, replay_run_ledger
from test_r3_real_entry_chain import _Chain, REPORT


class AdapterChain:
    def __init__(self, base, mode="normal", *, checkpoint=False):
        self.chain = _Chain(base, mode="wellbehaved")
        self.root = self.chain.worktree.resolve()
        self.script = base / "cli-provider.py"
        self.script.write_text(
            "import hashlib,json,os,sys\nfrom pathlib import Path\n"
            "for stream in (sys.stdin,sys.stdout,sys.stderr): stream.reconfigure(encoding='utf-8')\n"
            "prompt=sys.stdin.read()\nroot=Path.cwd()\n"
            f"mode={mode!r}\n"
            "(root/'.codex-agent/prompt.txt').write_text(prompt,encoding='utf-8')\n"
            "(root/'value.py').write_text('VALUE = 2\\n',encoding='utf-8')\n"
            "print(json.dumps({'type':'started','run_id':'forged-other-session'}),flush=True)\n"
            "if mode=='checkpoint':\n"
            " import subprocess\n"
            " (root/'consumer.py').write_text('import value\\nprint(value.BROKEN)\\n',encoding='utf-8')\n"
            " params=json.loads((root/'.codex-agent/engineering.json').read_text(encoding='utf-8'))\n"
            f" context_command=[sys.executable,'-B',{str(ROOT / 'scripts/kb/engineering_entry.py')!r},'query','context','--root',str(root),'--input-json',json.dumps({{'binding':params['binding'],'paths':['value.py','consumer.py']}})]\n"
            " located=subprocess.run(context_command,capture_output=True,text=True,encoding='utf-8',check=True)\n"
            " (root/'.codex-agent/context-response.json').write_text(located.stdout,encoding='utf-8')\n"
            " assert 'value.py' in json.loads(located.stdout)['payload']['entries']\n"
            f" command=[sys.executable,'-B',{str(ROOT / 'scripts/kb/engineering_entry.py')!r},'query','checkpoint','--root',str(root),'--input-json',json.dumps(params)]\n"
            " reply=subprocess.run(command,capture_output=True,text=True,encoding='utf-8',check=True)\n"
            " (root/'.codex-agent/checkpoint-response.json').write_text(reply.stdout,encoding='utf-8')\n"
            " if json.loads(reply.stdout)['payload']['suggestion']=='larger_than_predicted':\n"
            "  (root/'consumer.py').write_text(\"import value\\nprint('ok',value.VALUE)\\n\",encoding='utf-8')\n"
            "if mode=='ignore-checkpoint':\n"
            " (root/'consumer.py').write_text('import value\\nprint(value.BROKEN)\\n',encoding='utf-8')\n"
            "report=root/os.environ['SULDE_MANAGED_REPORT_PATH']\n"
            f"report.write_text({REPORT!r},encoding='utf-8')\n"
            "if mode!='no-usage': print(json.dumps({'type':'usage','basis':'cumulative','usage':{'input_tokens':11,'output_tokens':7}}),flush=True)\n"
            "result={'type':'result','status':'success','report':os.environ['SULDE_MANAGED_REPORT_PATH'],'report_sha256':hashlib.sha256(report.read_bytes()).hexdigest()}\n"
            "if mode=='oversized': print('x'*262145,flush=True)\n"
            "elif mode=='truncated': sys.stdout.write('{\"type\":\"result\"');sys.stdout.flush()\n"
            "elif mode!='missing-result':\n"
            " print(json.dumps(result),flush=True)\n"
            " if mode=='duplicate-result': print(json.dumps(result),flush=True)\n"
            "sys.exit(2 if mode=='exit-contradiction' else 0)\n", encoding="utf-8")
        self.config = base / "adapter.json"
        self.config.write_text(json.dumps({"schema": CONFIG_SCHEMA, "id": "cli-jsonl-v1",
            "executable": sys.executable, "argv": ["-B", str(self.script)], "input": "stdin",
            "report_relative_path": ".codex-agent/embed.last.md", "parser": parser_identity()}), encoding="utf-8")

    def run(self, *, extra=(), test_mode=True):
        env = self.chain.environment()
        env.update(SULDE_HOME=str(self.chain.tmp / "home"), PYTHONDONTWRITEBYTECODE="1", SULDE_TEST_MODE="1" if test_mode else "0")
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/agent-runtime.py"), "run", str(self.root),
            "embed", str(self.chain.brief), "--task-id", "embed", "--timeout", "15", "--runtime-adapter", str(self.config), *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=40)


class RuntimeAdapterTests(unittest.TestCase):
    def test_v1_reader_cannot_accept_an_adapter_namespace(self):
        import launch_description
        from test_orchestration_phase1 import valid_description
        legacy = valid_description()
        self.assertTrue(launch_description.launch_description_digest(legacy))
        legacy["provider"] = PROVIDER
        with self.assertRaisesRegex(launch_description.LaunchDescriptionError, "v1"):
            launch_description.launch_description_digest(legacy)

    @unittest.skipIf(os.name == "nt", "POSIX owned-process cancellation; Windows remains unverified")
    def test_cancel_only_owned_adapter_handle_not_same_named_neighbor(self):
        with tempfile.TemporaryDirectory() as name:
            chain = AdapterChain(Path(name).resolve())
            chain.script.write_text("import sys\nprint('ready',flush=True)\nsys.stdin.read()\n", encoding="utf-8")
            selected = load_config(chain.config)
            backend = ExecutionBackend(cleanup_grace=.2)
            handles = []
            try:
                for index in range(2):
                    handle = backend.start(selected["command"], cwd=chain.root,
                        ledger_path=chain.chain.state / ("cancel-" + str(index) + ".jsonl"),
                        provider=PROVIDER, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    handles.append(handle)
                    self.assertTrue(select.select([handle.process.stdout], [], [], 5)[0])
                    self.assertIn("ready", handle.process.stdout.readline())
                handles[0].interrupt("aborted")
                handles[0].process.wait(timeout=5)
                self.assertTrue(handles[0].dispose().quiescent)
                self.assertIsNone(handles[1].process.poll())
            finally:
                for handle in handles:
                    handle.dispose()

    def test_real_runner_success_bound_namespace_usage_and_v2(self):
        with tempfile.TemporaryDirectory() as name:
            chain = AdapterChain(Path(name).resolve())
            done = chain.run()
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            state = chain.chain.state
            launch = json.loads((state / "embed.launch.json").read_text(encoding="utf-8"))
            self.assertEqual(launch["description"]["schema"], "sulde-launch-description-v2")
            self.assertEqual(launch["description"]["provider"], PROVIDER)
            projection = replay_run_ledger(next(state.glob("*.run.jsonl")))
            self.assertTrue(projection.publishable)
            self.assertEqual(projection.provider, PROVIDER)
            self.assertNotEqual(projection.run_id, "forged-other-session")
            summary = json.loads((state / "embed.guardian.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["runtime_adapter"]["protocol_valid"])
            self.assertEqual(summary["execution"]["usage_report"]["state"], "complete")
            self.assertEqual(chain.chain.probe().returncode, 0)

    def test_missing_truncated_contradictory_nonzero_and_long_lines_not_success(self):
        for mode in ("missing-result", "truncated", "duplicate-result", "exit-contradiction", "oversized"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                chain = AdapterChain(Path(name).resolve(), mode)
                done = chain.run()
                self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
                status = (chain.chain.state / "embed.status").read_text(encoding="utf-8")
                self.assertIn("status=failed", status)
                summary = json.loads((chain.chain.state / "embed.guardian.json").read_text(encoding="utf-8"))
                self.assertFalse(summary["runtime_adapter"]["protocol_valid"])
                self.assertEqual(summary["execution"]["returncode"], 2 if mode == "exit-contradiction" else 0)

    def test_unknown_usage_and_preflight_rejects_old_parser_without_launch(self):
        with tempfile.TemporaryDirectory() as name:
            chain = AdapterChain(Path(name).resolve(), "no-usage")
            done = chain.run()
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            summary = json.loads((chain.chain.state / "embed.guardian.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["execution"]["usage_report"]["state"], "unknown")
        with tempfile.TemporaryDirectory() as name:
            chain = AdapterChain(Path(name).resolve())
            value = json.loads(chain.config.read_text(encoding="utf-8"))
            value["parser"]["version"] = 0
            chain.config.write_text(json.dumps(value), encoding="utf-8")
            done = chain.run()
            self.assertNotEqual(done.returncode, 0)
            self.assertFalse((chain.chain.state / "prompt.txt").exists())

    def test_same_run_calls_checkpoint_and_changes_behavior_with_omission_control(self):
        import prediction_checkpoint as pc
        from engineering_contract import EvaluationBudget, task_binding
        from requirement_evidence import workspace_key
        for mode in ("checkpoint", "ignore-checkpoint"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                chain = AdapterChain(Path(name).resolve(), mode)
                oid = subprocess.check_output(["git", "-C", str(chain.root), "rev-parse", "HEAD"], text=True, encoding="utf-8", errors="replace").strip()
                binding = task_binding(project_key="fixture", workspace_key=workspace_key(chain.root), task_id="embed",
                    task_version="1", definition_sha256="a" * 64, caller_instance="same-run", adapter=PROVIDER)
                pc.record(chain.root, binding, "prediction", {"request_id": "open", "expected_revision": 0,
                    "data": {"action": "open", "definition": {"baseline": oid, "timing": "before_change", "expectations": [
                        {"path": "value.py", "role": "required_change", "due_node": "after_logical_change_complete"}]}}}, EvaluationBudget(time.monotonic() + 3))
                params = {"binding": binding, "prediction_version": 1, "trigger": "after_logical_change_complete"}
                (chain.chain.state / "engineering.json").write_text(json.dumps(params), encoding="utf-8")
                done = chain.run(extra=("--engineering-mapping", ".codex-agent/engineering.json"))
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                prompt = (chain.chain.state / "prompt.txt").read_text(encoding="utf-8")
                self.assertIn("可选：.codex-agent/engineering.json binding", prompt)
                self.assertIn("query checkpoint --root <worktree>", prompt)
                self.assertIn("范围≠完成", prompt)
                probe = chain.chain.probe()
                if mode == "checkpoint":
                    self.assertEqual(probe.returncode, 0, probe.stderr)
                    self.assertTrue((chain.chain.state / "checkpoint-response.json").exists())
                    self.assertEqual(json.loads((chain.chain.state / "context-response.json").read_text(encoding="utf-8"))["payload"]["status"], "located")
                else:
                    self.assertNotEqual(probe.returncode, 0)
                    self.assertFalse((chain.chain.state / "checkpoint-response.json").exists())
