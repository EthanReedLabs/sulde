from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
import venv


ROOT = Path(__file__).resolve().parents[1]
STAGER = ROOT / "scripts" / "release" / "stage_plugin.py"

REPORT = """## 结果
任务完成。
✅ 验证通过：`python -m unittest`，exit 0；输出 OK；candidate_sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa；execution_binding_sha256=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb；environment_sha256=cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc；command_sha256=88d1e4ef3a5e210c702e32c1f294a637fcac036aae538cf3e0500c2c054b49c7；count=1
## 过程
按任务说明只修改 allowed.txt。
## 遇到的问题
无。
## 解决方式
通过独立验证确认结果。
## 遗留风险与建议
无已知风险。
"""


@unittest.skipIf(os.name == "nt", "the full staged POSIX E2E journey requires POSIX")
class SupervisionLifecycleE2ETests(unittest.TestCase):
    """Staged-artifact advisory-v1 vertical slice across Claude, Codex, legacy-inspect, and event_observer."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.codex_stage = self.root / "codex-stage"
        self.claude_stage = self.root / "claude-stage"
        self.kb_home = self.root / "kb-home"
        self.workspace = self.root / "project"
        self.kb_home.mkdir()
        self.workspace.mkdir()
        venv.EnvBuilder(with_pip=False).create(self.kb_home / "venv")
        self._stage("codex", self.codex_stage, platform="posix")
        self._stage("claude", self.claude_stage)
        self.plugin = self.codex_stage / "plugins" / "sulde"
        self.runtime = self.plugin / "runtime"
        self.kb_scripts = self.runtime / "scripts" / "kb"
        self.guardian_cli = self.kb_scripts / "intent-guardian.py"
        self.observer_cli = self.kb_scripts / "event-observer.py"
        self.agent_runtime = self.kb_scripts / "agent-runtime.py"
        self.environment = os.environ.copy()
        for inherited_name in tuple(self.environment):
            if (
                inherited_name.startswith("SULDE_GUARDIAN_STREAM_")
                or inherited_name.startswith("SULDE_MANAGED_")
                or inherited_name in {"SULDE_INTENT_CONTRACT", "SULDE_KB_HOME", "SULDE_HOME"}
            ):
                self.environment.pop(inherited_name, None)
        self.environment.pop("SULDE_RELEASE_GIT_INDEX_FILE", None)
        self.environment.update(
            {
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "SULDE_HOME": str(self.root / "sulde-home"),
                "SULDE_KB_HOME": str(self.kb_home),
                "SULDE_TEST_MODE": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "SULDE_HOOK_OBSERVATION_SOURCE": "live_host_hook",
            }
        )
        self._git("init", "-q")
        self._git("config", "user.email", "e2e@example.com")
        self._git("config", "user.name", "Sulde E2E")
        (self.workspace / "allowed.txt").write_text("baseline\n", encoding="utf-8")
        self._git("add", "allowed.txt")
        self._git("commit", "-qm", "baseline")
        self.state = self.workspace / ".codex-agent"
        self.state.mkdir()
        self.slug = "supervision-e2e"
        self.brief = self.state / f"{self.slug}.md"
        self.brief.write_text(
            "# Task\n\n"
            "## 目标\n只在允许范围内更新 allowed.txt。\n\n"
            "## 范围\n涉及路径：allowed.txt\n禁止改动：其他产品文件。\n\n"
            "## 完成标准\n- allowed.txt 包含 approved。\n",
            encoding="utf-8",
        )
        self.brief.chmod(0o400)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _stage(self, target: str, output: Path, *, platform: str | None = None) -> None:
        command = [
            sys.executable,
            str(STAGER),
            "--target",
            target,
            "--output",
            str(output),
        ]
        if platform is not None:
            command.extend(("--platform", platform))
        environment = os.environ.copy()
        environment["GIT_CONFIG_GLOBAL"] = os.devnull
        environment["GIT_CONFIG_NOSYSTEM"] = "1"
        release_index = environment.pop("SULDE_RELEASE_GIT_INDEX_FILE", "")
        if release_index:
            environment["GIT_INDEX_FILE"] = release_index
        completed = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            timeout=60,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def _git(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment["GIT_CONFIG_GLOBAL"] = os.devnull
        environment["GIT_CONFIG_NOSYSTEM"] = "1"
        return subprocess.run(
            ["git", *arguments],
            cwd=self.workspace,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            env=environment,
        )

    def _run(
        self,
        script: Path,
        *arguments: str,
        environment: dict[str, str] | None = None,
        input_text: str | None = None,
        timeout: float = 30,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *arguments],
            cwd=self.workspace,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment or self.environment,
            timeout=timeout,
            check=False,
        )

    def _observer(self, action: str, *arguments: str) -> dict:
        completed = self._run(
            self.observer_cli,
            action,
            *arguments,
            "--home",
            str(self.kb_home),
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        return json.loads(completed.stdout)

    def _codex_hook(self, hook_name: str, payload: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.plugin / "scripts" / "run-hook.sh"), hook_name],
            cwd=self.workspace,
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.environment,
            timeout=30,
            check=False,
        )

    def test_staged_dual_host_advisory_legacy_inspect_and_observer_journey(self) -> None:
        # 1. Publication parity: both staged host artifacts carry byte-identical shared organs.
        codex_kb = self.kb_scripts
        claude_kb = self.claude_stage / "scripts" / "kb"
        for name in (
            "host_capabilities.py",
            "execution_backend.py",
            "guardian_advisory.py",
            "managed_advisory.py",
            "interception_scope.py",
            "legacy_ledger_inspect.py",
            "terminal_invariants.py",
            "event_observer.py",
            "event_projection_cache.py",
            "event_summary.py",
            "observation_privacy.py",
        ):
            with self.subTest(shared_runtime=name):
                self.assertEqual(
                    hashlib.sha256((codex_kb / name).read_bytes()).hexdigest(),
                    hashlib.sha256((claude_kb / name).read_bytes()).hexdigest(),
                )

        # 2. Staged Codex and Claude advisory Hooks deliver advice only and never veto.
        codex_prompt = self._codex_hook(
            "user-prompt-submit",
            {
                "client": "codex",
                "sessionId": "codex-e2e-session",
                "cwd": str(self.workspace),
                "prompt": "检查允许范围内的修改",
            },
        )
        self.assertEqual(codex_prompt.returncode, 0, codex_prompt.stdout + codex_prompt.stderr)
        prompt_out = json.loads(codex_prompt.stdout.strip().splitlines()[-1])
        self.assertIn("advisory-v1", prompt_out["hookSpecificOutput"]["additionalContext"])

        risky_command = "rm -rf /tmp/e2e-risky-target"
        codex_pre = self._codex_hook(
            "pre-tool-use",
            {
                "client": "codex",
                "sessionId": "codex-e2e-session",
                "cwd": str(self.workspace),
                "toolUseId": "call-e2e-1",
                "toolName": "Bash",
                "toolInput": {"command": risky_command},
            },
        )
        self.assertEqual(codex_pre.returncode, 0, codex_pre.stdout + codex_pre.stderr)
        pre_out = json.loads(codex_pre.stdout.strip().splitlines()[-1])
        self.assertEqual(set(pre_out["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
        self.assertIn("Sulde 风险提示", pre_out["hookSpecificOutput"]["additionalContext"])

        codex_perm = self._codex_hook(
            "permission-request",
            {
                "client": "codex",
                "sessionId": "codex-e2e-session",
                "cwd": str(self.workspace),
                "toolName": "Bash",
                "toolInput": {"command": risky_command},
            },
        )
        self.assertEqual(codex_perm.returncode, 0, codex_perm.stdout + codex_perm.stderr)
        self.assertEqual(codex_perm.stdout.strip(), "")

        codex_post = self._codex_hook(
            "post-tool-use",
            {
                "client": "codex",
                "sessionId": "codex-e2e-session",
                "cwd": str(self.workspace),
                "toolUseId": "call-e2e-1",
                "toolName": "Bash",
                "toolInput": {"command": risky_command},
            },
        )
        self.assertEqual(codex_post.returncode, 0, codex_post.stdout + codex_post.stderr)

        claude_prompt = self._run(
            self.claude_stage / "hooks" / "user_prompt_submit.py",
            input_text=json.dumps(
                {
                    "client": "claude",
                    "session_id": "claude-e2e-session",
                    "cwd": str(self.workspace),
                    "prompt": "检查已经完成的状态",
                },
                ensure_ascii=False,
            ),
        )
        self.assertEqual(claude_prompt.returncode, 0, claude_prompt.stdout + claude_prompt.stderr)
        self.assertIn("advisory-v1", claude_prompt.stdout)
        self.assertNotIn("/intent/sessions/claude-", claude_prompt.stdout)

        claude_pre = self._run(
            self.claude_stage / "hooks" / "pre_tool_use.py",
            input_text=json.dumps(
                {
                    "client": "claude",
                    "session_id": "claude-e2e-session",
                    "cwd": str(self.workspace),
                    "tool_use_id": "claude-call-1",
                    "tool_name": "Bash",
                    "tool_input": {"command": risky_command},
                },
                ensure_ascii=False,
            ),
        )
        self.assertEqual(claude_pre.returncode, 0, claude_pre.stdout + claude_pre.stderr)
        claude_pre_out = json.loads(claude_pre.stdout.strip())
        self.assertEqual(set(claude_pre_out["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
        self.assertIn("Sulde 风险提示", claude_pre_out["hookSpecificOutput"]["additionalContext"])

        advisory_log = self.kb_home / "advisory" / "observations.jsonl"
        self.assertTrue(advisory_log.is_file())
        advisory_raw = advisory_log.read_text(encoding="utf-8")
        self.assertNotIn(risky_command, advisory_raw)
        advisory_rows = [json.loads(line) for line in advisory_raw.splitlines() if line.strip()]
        self.assertGreaterEqual(len(advisory_rows), 4)
        self.assertTrue(all(row["authorizing"] is False for row in advisory_rows))
        self.assertTrue(all(row["human_approval_observed"] is False for row in advisory_rows))

        # 3. Staged intent-guardian CLI: retired subcommands fail cleanly; doctor & legacy-inspect work read-only.
        for retired_action in ("create-from-brief", "correction-propose"):
            retired = self._run(self.guardian_cli, retired_action)
            self.assertEqual(retired.returncode, 2, retired.stdout + retired.stderr)
            self.assertIn("legacy-inspect", retired.stderr)

        doctor = self._run(
            self.guardian_cli,
            "doctor",
            "--home",
            str(self.kb_home),
            "--workspace",
            str(self.workspace),
            "--provider",
            "codex",
        )
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        doctor_report = json.loads(doctor.stdout)
        self.assertEqual(doctor_report["schema"], "sulde-advisory-doctor-v1")
        self.assertEqual(doctor_report["supervision_mode"], "advisory-v1")

        legacy_dir = self.kb_home / "intent" / "workspaces"
        legacy_dir.mkdir(parents=True)
        legacy_file = legacy_dir / "historical.corrections.jsonl"
        legacy_file.write_text(
            json.dumps(
                {
                    "schema": "sulde-correction-v1",
                    "created_at": "2026-08-15T09:00:00Z",
                    "note": "不是这个方向",
                    "workspace": str(self.workspace),
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        legacy_before = hashlib.sha256(legacy_file.read_bytes()).hexdigest()
        legacy_export = self.root / "legacy-redacted-export.json"
        inspected = self._run(
            self.guardian_cli,
            "legacy-inspect",
            "--home",
            str(self.kb_home),
            "--json",
            "--export",
            str(legacy_export),
        )
        self.assertEqual(inspected.returncode, 0, inspected.stdout + inspected.stderr)
        legacy_payload = json.loads(inspected.stdout)
        self.assertEqual(legacy_payload["mode"], "read_only_offline")
        self.assertTrue(legacy_payload["redacted"])
        self.assertEqual(legacy_payload["totals"]["records_total"], 1)
        self.assertEqual(legacy_payload["by_ledger_type"]["corrections"], 1)
        self.assertNotIn("不是这个方向", inspected.stdout)
        self.assertNotIn(str(self.workspace), inspected.stdout)
        self.assertEqual(hashlib.sha256(legacy_file.read_bytes()).hexdigest(), legacy_before)
        exported_legacy_text = legacy_export.read_text(encoding="utf-8")
        self.assertNotIn("不是这个方向", exported_legacy_text)
        self.assertNotIn(str(self.workspace), exported_legacy_text)

        # 4. Staged managed advisory run succeeds and passes independent verification.
        successful_provider = self.root / "codex-success"
        successful_provider.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import sys
                from pathlib import Path
                args = sys.argv[1:]
                report = Path(args[args.index('--output-last-message') + 1])
                Path('allowed.txt').write_text('approved\\n', encoding='utf-8')
                report.write_text({REPORT!r}, encoding='utf-8')
                """
            ),
            encoding="utf-8",
        )
        successful_provider.chmod(0o755)
        run_environment = dict(self.environment)
        run_environment.update(
            {
                "SULDE_AGENT_PROVIDER": "codex",
                "SULDE_CODEX_EXE": str(successful_provider),
            }
        )
        completed_run = self._run(
            self.agent_runtime,
            "run",
            str(self.workspace),
            self.slug,
            str(self.brief),
            "--owned-path",
            "allowed.txt",
            "--guardian-mode",
            "shadow",
            "--timeout",
            "15",
            environment=run_environment,
        )
        run_status = self.state / f"{self.slug}.status"
        run_ledger = self.state / f"{self.slug}.run.jsonl"
        self.assertEqual(
            completed_run.returncode,
            0,
            completed_run.stdout
            + completed_run.stderr
            + (run_status.read_text(errors="replace") if run_status.is_file() else ""),
        )
        verified = self._run(
            self.agent_runtime,
            "verify",
            str(self.workspace),
            self.slug,
            "--allowed-paths",
            r"allowed\.txt",
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        self.assertIn("VERIFY: PASS", verified.stdout)
        final_guardian = json.loads(
            (self.state / f"{self.slug}.guardian.json").read_text(encoding="utf-8")
        )
        self.assertEqual(final_guardian["mode"], "advisory")
        self.assertFalse(final_guardian["authorizing"])
        self.assertFalse(final_guardian["human_approval_observed"])
        self.assertTrue(final_guardian["execution"]["cleanup_quiescent"])
        self.assertTrue(final_guardian["terminal_invariants"]["quiescent"])
        self.assertTrue(run_status.read_text(encoding="utf-8").startswith("status=success rc=0 "))

        # 5. Staged event_observer cache lifecycle, redacted export, privacy disabled, and kb-mcp D08.
        notify_log = self.kb_home / "notify-log.jsonl"
        notify_log.write_text(
            json.dumps(
                {
                    "ts": "2026-08-15T10:00:00+08:00",
                    "message": "e2e initial",
                    "cwd": str(self.workspace),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        observed = self._observer(
            "events", "--workspace", str(self.workspace), "--limit", "200", "--include-sources"
        )
        self.assertTrue(
            all(source.get("status") == "healthy" for source in observed["sources"]),
            json.dumps(observed["sources"], ensure_ascii=False, indent=2),
        )
        self.assertTrue(
            {"advisory", "execution", "lifecycle", "notification"}
            <= set(observed["summary"]["by_domain"])
        )
        cached = self._observer("summary", "--workspace", str(self.workspace))
        self.assertEqual(cached["projectionCache"]["status"], "hit")
        self.assertGreater(cached["projectionCache"]["sourcesReused"], 0)
        with notify_log.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "ts": "2026-08-15T10:00:01+08:00",
                        "message": "e2e tail",
                        "cwd": str(self.workspace),
                    }
                )
                + "\n"
            )
        tailed = self._observer("summary", "--workspace", str(self.workspace))
        self.assertEqual(tailed["projectionCache"]["status"], "tail_replay")
        self.assertGreater(tailed["projectionCache"]["sourcesTailReplayed"], 0)

        privacy = self._observer("set-privacy", "--mode", "approved-export")
        self.assertTrue(privacy["portableExportEnabled"])
        export_file = self.root / "portable-observation.json"
        card = self._observer(
            "prepare-export",
            "--workspace",
            str(self.workspace),
            "--limit",
            "200",
            "--output",
            str(export_file),
        )
        self.assertEqual(card["decisionSurface"]["type"], "agent-options-card")
        self.assertFalse(card["decisionSurface"]["humanApprovalObserved"])
        exported = self._observer(
            "export",
            "--proposal",
            card["proposalDigest"],
        )
        self.assertEqual(exported["status"], "completed")
        portable = json.loads(export_file.read_text(encoding="utf-8"))
        self.assertEqual(portable["sourceRevision"], card["dataCut"]["sourceRevision"])
        self.assertEqual(len(portable["events"]), card["dataCut"]["returnedEvents"])
        rendered_portable = json.dumps(portable, ensure_ascii=False)
        self.assertNotIn("不是这个方向", rendered_portable)
        self.assertNotIn(str(self.workspace), rendered_portable)

        authority_paths = (advisory_log, run_ledger, notify_log, legacy_file)
        authority_before = {
            str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in authority_paths
        }
        disabled = self._observer("set-privacy", "--mode", "disabled")
        self.assertFalse(disabled["observationEnabled"])
        unavailable = self._run(
            self.observer_cli,
            "verify",
            "--home",
            str(self.kb_home),
        )
        self.assertEqual(unavailable.returncode, 3, unavailable.stderr)
        disabled_snapshot = json.loads(unavailable.stdout)
        self.assertIsNone(disabled_snapshot["summary"]["events_total"])
        self.assertEqual(
            authority_before,
            {
                str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in authority_paths
            },
        )

        # Packaged kb-mcp enforces D08 initialized handshake and observes disabled privacy mode.
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "e2e", "version": "1"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "event_observe",
                    "arguments": {"include_events": True},
                },
            },
        ]
        uninitialized = self._run(
            self.kb_scripts / "kb-mcp",
            input_text="".join(json.dumps(row) + "\n" for row in requests),
        )
        self.assertEqual(uninitialized.returncode, 0, uninitialized.stdout + uninitialized.stderr)
        rejected = [json.loads(line) for line in uninitialized.stdout.splitlines() if line.strip()]
        self.assertEqual(rejected[-1]["id"], 2)
        self.assertEqual(rejected[-1]["error"]["code"], -32002)
        requests.insert(1, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        mcp = self._run(
            self.kb_scripts / "kb-mcp",
            input_text="".join(json.dumps(row) + "\n" for row in requests),
        )
        self.assertEqual(mcp.returncode, 0, mcp.stdout + mcp.stderr)
        responses = [json.loads(line) for line in mcp.stdout.splitlines() if line.strip()]
        self.assertEqual(len(responses), 2, responses)
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(responses[-1]["id"], 2)
        self.assertNotIn("error", responses[-1], responses)
        mcp_payload = json.loads(responses[-1]["result"]["content"][0]["text"])
        self.assertEqual(mcp_payload["privacy"]["mode"], "disabled")
        self.assertEqual(mcp_payload["events"], [])

        restored = self._observer("set-privacy", "--mode", "local")
        self.assertTrue(restored["observationEnabled"])
        rebuilt = self._observer("summary", "--workspace", str(self.workspace))
        self.assertGreater(rebuilt["summary"]["events_total"], 0)
        self.assertEqual(rebuilt["projectionCache"]["status"], "full_rebuild")


if __name__ == "__main__":
    unittest.main()
