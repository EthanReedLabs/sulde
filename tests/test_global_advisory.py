from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_GLOBAL_TEST_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / "scripts/kb"))


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


class GlobalAdvisoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.env = {**os.environ, "SULDE_KB_HOME": str(self.root / "kb"),
                    "PYTHONDONTWRITEBYTECODE": "1", "SULDE_INTENT_CONTRACT": "",
                    "SULDE_TEST_MODE": "1"}

    def command(self, args, *, cwd=None, timeout=20):
        return subprocess.run(args, cwd=cwd or self.root, env=self.env,
                              text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=timeout)

    def git(self, *args):
        result = self.command(["git", *args])
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def runtime_fixture_command(self, provider):
        if os.name != "nt":
            return [sys.executable, "-B", str(ROOT / "scripts/kb/agent-runtime.py")]
        # Windows cannot directly launch the shebang-only synthetic provider.
        # Substitute only its native executable prefix. The real command
        # builder's host flags and every runtime/backend/report check remain.
        self.env["SULDE_CODEX_EXE"] = sys.executable
        driver = self.root / "native-runtime-fixture.py"
        driver.write_text(
            "import importlib.util,sys\n"
            f"spec=importlib.util.spec_from_file_location('_native_runtime_fixture',{str(ROOT / 'scripts/kb/agent-runtime.py')!r})\n"
            "runtime=importlib.util.module_from_spec(spec)\nsys.modules[spec.name]=runtime\n"
            "spec.loader.exec_module(runtime)\nnative_command=runtime.task_command\n"
            "def command(*args,**kwargs):\n"
            " native=native_command(*args,**kwargs)\n"
            " assert native[0]==sys.executable and native[1]=='exec'\n"
            f" return [sys.executable,'-B',{str(provider)!r},*native[1:]]\n"
            "runtime.task_command=command\nsys.argv[0]=runtime.__file__\n"
            "raise SystemExit(runtime.main())\n", encoding="utf-8")
        return [sys.executable, "-B", str(driver)]

    def test_all_git_checks_are_advisory_even_with_strict_configuration(self):
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.com")
        (self.root / ".sulde-config.yaml").write_text(
            "enforcement_level: strict\nenforcement:\n  branch:\n    protected: [main]\n"
            "    commit_alias_required: true\nteam:\n  - alias: fixture\n")
        (self.root / ".codex-agent").mkdir()
        (self.root / ".codex-agent/log.txt").write_text("fixture")
        self.git("add", ".")
        checks = ROOT / "hooks/git-precommit"
        for name in ("check_branch_protect.sh", "check_commit_alias.sh", "check_ai_traces.sh"):
            with self.subTest(check=name):
                result = self.command(["bash", str(checks / name)])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("sulde", result.stderr)
        self.git("checkout", "-q", "-b", "unexpected-name")
        result = self.command(["bash", str(checks / "check_branch_format.sh")])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pattern", result.stderr)

    def test_git_diagnostic_failure_and_timeout_cannot_veto_commit(self):
        runner = module("global_precommit", ROOT / "hooks/git-precommit/advisory_runner.py")
        (self.root / "first.sh").write_text("exit 9\n")
        (self.root / "slow.sh").write_text("sleep 10\n")
        (self.root / "last.sh").write_text("echo last-check-reached\n")
        started = time.monotonic()
        with mock.patch.object(runner, "CHECKS", ("first.sh", "slow.sh", "last.sh")):
            self.assertEqual(runner.run(self.root, timeout=0.1), 0)
        self.assertLess(time.monotonic() - started, 2)

    def test_installed_git_wrapper_survives_old_check_failure(self):
        self.git("init", "-q", "-b", "main")
        scripts = self.root / "scripts"
        scripts.mkdir()
        installer = scripts / "install.sh"
        installer.write_bytes((ROOT / "template/android/scripts/pre-commit-installer.sh").read_bytes())
        self.env["CLAUDE_PLUGIN_ROOT"] = str(ROOT)
        result = self.command(["bash", str(installer)])
        self.assertEqual(result.returncode, 0, result.stderr)
        hook = self.root / ".git/hooks/pre-commit"
        result = self.command(["bash", str(hook)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("advisory_runner.py", hook.read_text())

    def test_skill_observation_does_not_read_bad_contract(self):
        contract = self.root / "broken.json"
        contract.write_bytes(b"{invalid legacy contract")
        skill = self.root / "SKILL.md"
        skill.write_text("# test instruction\n")
        for phase in ("skill-start", "skill-end"):
            result = self.command([
                sys.executable, "-B", str(ROOT / "scripts/kb/intent-guardian.py"), phase,
                "fixture", "--skill-path", str(skill), "--contract", str(contract),
                "--provider", "codex", "--session-id", "fixture", "--home", str(self.root / "kb"),
            ])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ADVISORY", result.stdout)
        self.assertEqual(contract.read_bytes(), b"{invalid legacy contract")
        rows = [json.loads(line) for line in (self.root / "kb/advisory/observations.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["authorizing"] is False for row in rows))
        self.assertEqual(rows[0]["instruction_sha256"], hashlib.sha256(skill.read_bytes()).hexdigest())

    def test_managed_provider_uses_host_permissions_without_sulde_veto_rules(self):
        provider = module("global_provider", ROOT / "scripts/kb/runtime_provider.py")
        for host in ("codex", "claude"):
            args = provider.task_command(host, "/fake/provider", worktree=self.root,
                                         report=self.root / "report", effort="high")
            joined = " ".join(args)
            self.assertNotIn("danger-full-access", joined)
            self.assertNotIn("hooks.PreToolUse", joined)
            self.assertNotIn('"deny"', joined)
            self.assertNotIn("--ignore-user-config", args)
            if host == "codex":
                self.assertIn("workspace-write", args)
                self.assertIn('approval_policy="on-request"', args)

    def run_monitor(self, *, fault=None, timeout=3, pause=False, input_block=False, output_flood=False, slow_observer=False, slow_completion=False):
        runtime = module("global_runtime", ROOT / "scripts/kb/agent-runtime.py")
        marker = self.root / "operation-completed"
        child = subprocess.Popen([sys.executable, "-B", "-c",
            "import sys,time; from pathlib import Path; "
            + ("time.sleep(10); " if input_block else "")
            + ("print(\"x\" * 131072, flush=True); " if output_flood else "")
            + "sys.stdin.read(); "
            "print('{\"type\":\"status\"}',flush=True); time.sleep(.25); "
            f"Path({str(marker)!r}).write_text('done')"],
            cwd=self.root, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", start_new_session=True)
        interrupts = []
        self.interrupt_delays = []
        monitor_started = None

        def interrupt(reason):
            interrupts.append(reason)
            if monitor_started is not None:
                self.interrupt_delays.append(time.monotonic() - monitor_started)
            child.terminate()
            child.wait(timeout=2)

        def observation(line):
            if fault == "exception":
                raise ValueError("broken supervisor")
            return SimpleNamespace(action="deny" if fault == "deny" else "allow",
                                   would_action="deny" if fault == "deny" else "allow",
                                   awaiting_human=False)

        if pause:
            (self.root / "intent.corrections.jsonl").write_text(
                json.dumps({
                    "intervention_id": "cor-fixture",
                    "state": "queued",
                    "actor": "human",
                    "source": "user_prompt",
                    "provider": "claude",
                    "session_id": "s",
                }) + "\n",
                encoding="utf-8",
            )
        guardian = SimpleNamespace(path=self.root / "intent.json", provider="claude", session_id="s",
            contract={"mode": "enforce"}, last_observed_events=[], observe_provider_line=observation,
            warn=lambda message: None, observe=lambda event: time.sleep(1) if slow_completion else SimpleNamespace(action="allow", would_action="allow"))
        heartbeat = SimpleNamespace(publish=lambda *a, **kw: time.sleep(0.4) if slow_observer else None)
        handle = SimpleNamespace(process=child, interrupt=interrupt)
        try:
            monitor_started = time.monotonic()
            result = runtime.monitor_process(handle, prompt=("x" * 131072 if input_block or output_flood else "scope\n"), events_path=self.root / "events",
                cursor_path=self.root / "cursor", cursor_generation="fixture", guardian=guardian,
                root=self.root, initial_side_effects=runtime.observable_worktree_snapshot(self.root),
                initial_correction_store=b"", initial_correction_sequence=0, timeout=timeout, heartbeat=heartbeat)
            return marker.exists(), interrupts, result
        finally:
            if child.poll() is None:
                interrupt("test_cleanup")
            child.stdout.close()

    def test_completed_process_does_not_wait_for_stuck_completion_observer(self):
        started = time.monotonic()
        completed, interrupts, result = self.run_monitor(slow_completion=True, timeout=3)
        self.assertTrue(completed)
        self.assertEqual(interrupts, [])
        self.assertEqual(result[0], 0)
        self.assertLess(time.monotonic() - started, 0.8)

    def test_slow_observer_cannot_delay_timeout_or_human_pause(self):
        for pause in (False, True):
            with self.subTest(pause=pause):
                started = time.monotonic()
                completed, interrupts, result = self.run_monitor(
                    slow_observer=True, timeout=0.08, pause=pause)
                self.assertFalse(completed)
                self.assertEqual(interrupts, ["human_pause" if pause else "timeout"])
                # Measure control response separately from module loading and
                # bounded post-run observation drains in a cold staged runtime.
                self.assertLess(self.interrupt_delays[0], 0.3)
                self.assertLess(time.monotonic() - started, 0.8)

    def test_input_delivery_stall_obeys_caller_timeout(self):
        started = time.monotonic()
        completed, interrupts, result = self.run_monitor(input_block=True, timeout=0.1)
        self.assertFalse(completed)
        self.assertEqual(interrupts, ["timeout"])
        self.assertEqual(result[1], "timeout")
        self.assertLess(time.monotonic() - started, 2)

    def test_stdout_before_large_input_does_not_deadlock(self):
        completed, interrupts, result = self.run_monitor(output_flood=True, timeout=3)
        self.assertTrue(completed)
        self.assertEqual(interrupts, [])
        self.assertEqual(result[0], 0)

    def test_normal_monitor_completes_before_fault_injection(self):
        completed, interrupts, result = self.run_monitor()
        self.assertTrue(completed)
        self.assertEqual(interrupts, [])
        self.assertEqual(result[0], 0)

    def test_supervision_denial_does_not_interrupt_actual_process(self):
        completed, interrupts, result = self.run_monitor(fault="deny")
        self.assertTrue(completed)
        self.assertEqual(interrupts, [])
        self.assertEqual(result[:2], (0, "running"))

    def test_supervision_exception_does_not_interrupt_actual_process(self):
        completed, interrupts, result = self.run_monitor(fault="exception")
        self.assertTrue(completed)
        self.assertEqual(interrupts, [])
        self.assertEqual(result[0], 0)

    def test_human_pause_still_interrupts(self):
        completed, interrupts, result = self.run_monitor(pause=True)
        self.assertFalse(completed)
        self.assertEqual(interrupts, ["human_pause"])
        self.assertEqual(result[1], "paused")

    def test_caller_timeout_still_interrupts(self):
        completed, interrupts, result = self.run_monitor(timeout=0.05)
        self.assertFalse(completed)
        self.assertEqual(interrupts, ["timeout"])
        self.assertEqual(result[1], "timeout")

    def full_managed_run(self, observation_fault=None):
        from tests.test_agent_runtime import REPORT
        state = self.root / ".codex-agent"
        state.mkdir()
        brief = state / "fixture.md"
        brief_text = "# Task\n\nWrite a fixture artifact.\n"
        if os.name == "nt":
            from windows_secure_store import Directory
            parent = Directory(state)
            try:
                parent.publish(brief.name, brief_text.encode("utf-8"), readonly=True)
            finally:
                parent.close()
        else:
            brief.write_text(brief_text)
            brief.chmod(0o400)
        legacy = state / "fixture.intent.json"
        legacy.write_bytes(b"{invalid historical intent")
        if observation_fault == "stale_heartbeat":
            (state / "fixture.heartbeat.json").write_text('{"run_id":"old","terminal":false}')
        elif observation_fault == "prediction_shape":
            (state / "prediction-feedback-consumed.json").write_text('{"consumed":null}')
        elif observation_fault in {"legacy_lock", "legacy_active"}:
            (state / "fixture.lock.d").mkdir()
        elif observation_fault == "prediction_fifo":
            os.mkfifo(state / "predictions.jsonl")
        provider = self.root / "provider"
        provider.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
            "args=sys.argv; sys.stdin.read()\nPath('result.txt').write_text('done')\n"
            f"Path(args[args.index('--output-last-message')+1]).write_bytes({REPORT!r}.encode('utf-8'))\n"
            "print('{\"type\":\"done\"}')\n")
        if observation_fault == "legacy_retry":
            provider.write_text(provider.read_text() + "\nsys.exit(4)\n")
        provider.chmod(0o755)
        self.env.update(SULDE_AGENT_PROVIDER="codex", SULDE_CODEX_EXE=str(provider))
        command = self.runtime_fixture_command(provider) + [
            "run", str(self.root), "fixture", str(brief), "--owned-path", "result.txt", "--timeout", "5"]
        result = self.command(command, timeout=20)
        if observation_fault == "legacy_active":
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("already running in legacy process", result.stderr)
            self.assertFalse((self.root / "result.txt").exists())
            return
        if observation_fault == "legacy_retry":
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            # Synthetic historical stop label on a real, terminated fixture run.
            # No production record or human approval is created by this test.
            for name in ("fixture.run.jsonl", "fixture.dispatch.jsonl"):
                path = state / name
                rows = [json.loads(line) for line in path.read_text().splitlines()]
                for row in rows:
                    if row.get("type") in {"execution.result", "dispatch.closed"}:
                        row["stop_reason"] = "awaiting_human"
                path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            provider.write_text(provider.read_text().replace("\nsys.exit(4)\n", "\n"))
            retry = command + ["--retry", "--retry-op", "explicit-fixture-retry"]
            result = self.command(retry, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            repeated = self.command(retry, timeout=20)
            self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
            rows = [json.loads(line) for line in (state / "fixture.dispatch.jsonl").read_text().splitlines()]
            self.assertEqual(sum(row["type"] == "dispatch.launched" for row in rows), 2)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr +
                         ((state / "fixture.stderr.log").read_text() if (state / "fixture.stderr.log").exists() else ""))
        self.assertEqual((self.root / "result.txt").read_text(), "done")
        self.assertEqual(legacy.read_bytes(), b"{invalid historical intent")
        summary = json.loads((state / "fixture.guardian.json").read_text())
        self.assertEqual(summary["schema"], "sulde-managed-advisory-summary-v1")
        self.assertFalse(summary["authorizing"])
        self.assertFalse(summary["legacy_state_consulted"])

    def test_full_managed_run_ignores_corrupt_legacy_intent(self):
        self.full_managed_run()

    def test_stale_heartbeat_does_not_prevent_launch(self):
        self.full_managed_run("stale_heartbeat")
        self.assertEqual(json.loads((self.root / ".codex-agent/fixture.round1.heartbeat.json").read_text()),
                         {"run_id": "old", "terminal": False})

    def test_explicit_retry_of_old_human_gate_is_not_vetoed_or_duplicated(self):
        self.full_managed_run("legacy_retry")

    def test_legacy_directory_lock_does_not_prevent_launch(self):
        self.full_managed_run("legacy_lock")
        self.assertTrue((self.root / ".codex-agent/fixture.lock.d").is_dir())

    def test_bad_prediction_feedback_shape_does_not_prevent_launch(self):
        self.full_managed_run("prediction_shape")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO requires POSIX")
    def test_prediction_fifo_does_not_stall_launch(self):
        self.full_managed_run("prediction_fifo")


    @unittest.skipUnless(os.name == "posix", "file lock requires POSIX")
    def test_busy_observation_cursor_does_not_stall_task(self):
        import fcntl
        lock = self.root / ".cursor.lock"
        descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            def deadline(signum, frame):
                raise TimeoutError("observation cursor blocked task")
            previous = signal.signal(signal.SIGALRM, deadline)
            signal.alarm(3)
            try:
                completed, interrupts, result = self.run_monitor()
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, previous)
            self.assertTrue(completed)
            self.assertEqual(interrupts, [])
            self.assertEqual(result[0], 0)
        finally:
            os.close(descriptor)

    def test_heartbeat_failure_is_observation_only(self):
        runtime = module("global_heartbeat", ROOT / "scripts/kb/agent-runtime.py")
        warnings = []
        heartbeat = runtime.AdvisoryHeartbeat(self.root / "current", self.root / "history",
                                             run_id="fixture", warn=warnings.append)
        with mock.patch.object(runtime.PhaseHeartbeat, "publish", side_effect=OSError("disk failed")):
            self.assertIsNone(heartbeat.publish("provider_starting"))
            self.assertIsNone(heartbeat.publish("run_finalized", terminal=True))
            heartbeat.flush()
        self.assertTrue(heartbeat.unavailable)
        self.assertFalse(heartbeat.terminal)
        self.assertEqual(heartbeat.rows, [])
        self.assertEqual(len(warnings), 1)

    def test_installer_preserves_third_party_hook(self):
        self.git("init", "-q", "-b", "main")
        scripts = self.root / "scripts"
        scripts.mkdir()
        installer = scripts / "install.sh"
        installer.write_bytes((ROOT / "template/android/scripts/pre-commit-installer.sh").read_bytes())
        hook = self.root / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\\n# project-specific check\\nexit 4\\n")
        before = hook.read_bytes()
        self.env["CLAUDE_PLUGIN_ROOT"] = str(ROOT)
        result = self.command(["bash", str(installer)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(hook.read_bytes(), before)
        self.assertIn("retained", result.stderr)


    def production_report_case(self, case):
        from tests.test_agent_runtime import REPORT, AgentRuntimeTests
        self.git("init", "-q", "-b", "dev")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.com")
        (self.root / "base.txt").write_text("base\n")
        self.git("add", "base.txt")
        self.git("commit", "-qm", "fixture base")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        control = self.root / "guardian-program"
        (control / "briefs").mkdir(parents=True)
        (control / "task-definitions").mkdir()
        (control / "reports").mkdir()
        brief = control / "briefs/production.md"
        brief.write_text("# Task\nWrite the report and artifact.\n")
        task = AgentRuntimeTests.fixture_task_v1(self, owned_paths=[
            "result.txt", "guardian-program/reports/production.md"])
        task.update(task_id="production", base_commit=base, depends_on=[])
        definition = control / "task-definitions/production.json"
        definition.write_text(json.dumps(task) + "\n")
        provider = self.root / "provider"
        provider.write_text(f"#!{sys.executable}\nimport sys,json\nfrom pathlib import Path\n"
            "args=sys.argv; sys.stdin.read()\nPath('result.txt').write_text('done')\n"
            "context=json.loads(Path('.codex-agent/production.advisory.intent.json').read_text())\n"
            f"report={REPORT!r}.replace('b'*64,context['execution_binding']['sha256'])\n"
            "Path(args[args.index('--output-last-message')+1]).write_bytes(report.encode('utf-8'))\n"
            + ("" if case == "missing" else
               f"Path('guardian-program/reports/production.md').write_bytes(({'report' if case == 'same' else repr('different report')}).encode('utf-8'))\n")
            + "print('{\"type\":\"turn.completed\"}')\n")
        provider.chmod(0o755)
        self.env.update(SULDE_TEST_MODE="0", SULDE_AGENT_PROVIDER="codex", SULDE_CODEX_EXE=str(provider))
        result = self.command(self.runtime_fixture_command(provider) + [
            "run", str(self.root), "production", str(brief), "--control-root", str(control),
            "--brief-sha256", hashlib.sha256(brief.read_bytes()).hexdigest(),
            "--task-id", "production", "--task-definition", str(definition),
            "--task-definition-sha256", hashlib.sha256(definition.read_bytes()).hexdigest(),
            "--timeout", "5"], timeout=20)
        self.assertTrue((self.root / "result.txt").exists(), result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0 if case == "same" else 1, result.stdout + result.stderr)
        if case != "same":
            self.assertIn("durable worker report", result.stderr)
            self.assertNotIn("status=success", result.stdout)

    def test_production_run_accepts_matching_durable_report(self):
        self.production_report_case("same")

    def test_production_run_rejects_missing_durable_report(self):
        self.production_report_case("missing")

    def test_production_run_rejects_different_durable_report(self):
        self.production_report_case("different")

    def test_legacy_process_detection_is_scoped(self):
        from managed_advisory import active_legacy_processes
        legacy = self.root / "agent-runtime.py"
        legacy.write_text("import time; time.sleep(10)\n")
        process = subprocess.Popen([sys.executable, "-B", str(legacy), "run",
                                    str(self.root), "fixture"])
        try:
            owners = active_legacy_processes(self.root, "fixture")
            if owners is None:
                self.skipTest("host sandbox denies process listing; verified separately outside sandbox")
            self.assertIn(process.pid, owners)
            self.full_managed_run("legacy_active")
            self.assertEqual(active_legacy_processes(self.root, "other-task"), [])
        finally:
            process.terminate()
            process.wait(timeout=2)

    def test_export_cli_without_legacy_contract_completes(self):
        cli = [sys.executable, "-B", str(ROOT / "scripts/kb/event-observer.py")]
        home = self.root / "kb"
        output = self.root / "export.json"
        from observation_privacy import set_mode
        set_mode(home, "approved-export")
        (home / "notify-log.jsonl").write_text(json.dumps({
            "ts": "2026-08-15T10:00:00+08:00", "message": "export fixture"}) + "\n")
        prepared = self.command(cli + ["prepare-export", "--home", str(home),
                                       "--output", str(output)])
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        card = json.loads(prepared.stdout)
        self.assertFalse(output.exists())
        exported = self.command(cli + ["export", "--home", str(home),
                                      "--proposal", card["proposalDigest"]])
        self.assertEqual(exported.returncode, 0, exported.stderr)
        self.assertTrue(output.is_file())
        self.assertFalse(json.loads(output.read_text())["privacy"]["humanApprovalObserved"])

    def test_advisory_export_has_no_contract_receipt_dependency(self):
        from event_observer import collect_snapshot
        from observation_privacy import prepare_advisory_export, export_advisory, set_mode
        home = self.root / "kb"
        home.mkdir()
        (home / "notify-log.jsonl").write_text(json.dumps({
            "ts": "2026-08-15T10:00:00+08:00", "message": "private-secret-fixture",
            "cwd": str(self.root / "private-customer")}) + "\n")
        set_mode(home, "approved-export")
        snapshot = collect_snapshot(home, include_events=True)
        legacy = self.root / "invalid-contract.json"
        legacy.write_bytes(b"{broken")
        first = prepare_advisory_export(home, legacy, output=self.root / "first.json", snapshot=snapshot)
        second = prepare_advisory_export(home, legacy, output=self.root / "second.json", snapshot=snapshot)
        self.assertEqual(first["decisionSurface"]["type"], "agent-options-card")
        self.assertFalse(first["decisionSurface"]["humanApprovalObserved"])
        self.assertFalse((self.root / "first.json").exists())
        export_advisory(home, legacy, first["proposalDigest"])
        payload = json.loads((self.root / "first.json").read_text())
        self.assertFalse(payload["privacy"]["humanApprovalObserved"])
        self.assertTrue(payload["privacy"]["oneShotProposalConsumed"])
        self.assertEqual(payload["privacy"]["confirmationProtocol"], "agent-options-card")
        self.assertNotIn("approvalRequestSha256", payload["privacy"])
        self.assertNotIn("private-secret-fixture", json.dumps(payload))
        self.assertEqual(legacy.read_bytes(), b"{broken")
        # An unrelated pending card is not a lock; exact destination protection remains.
        export_advisory(home, None, second["proposalDigest"])
        from observation_privacy import ObservationPrivacyError
        with self.assertRaises(ObservationPrivacyError):
            export_advisory(home, legacy, first["proposalDigest"])


if __name__ == "__main__":
    unittest.main()
