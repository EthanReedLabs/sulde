"""D package boundary controls. Local processes only; no business model calls."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import execution_assistance as assistance
import test_execution_assistance as assistance_fixtures
import host_capabilities as capabilities
import runtime_adapters
import test_runtime_adapters as adapter_fixtures
import tempfile
import subprocess
from types import SimpleNamespace
from execution_backend import ExecutionBackend
from managed_advisory import monitor
import dispatch_registry


class OperationCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 11, tzinfo=timezone.utc)
        self.identity = {key: str(index) * 64 for index, key in enumerate(
            ("executable_sha256", "parser_sha256", "config_sha256", "artifact_sha256"), 1)}

    def observation(self, operation, **extra):
        return {"schema": capabilities.OPERATION_OBSERVATION_SCHEMA, "provider": "codex",
                "operation": operation, "session_id": "session-a", "identity": self.identity,
                "observed_at": self.now.isoformat(), "availability": "ready",
                "evidence_level": "native_operation", "source_sha256": "a" * 64, **extra}

    def project(self, observations=(), **extra):
        return capabilities.operation_capabilities("codex", session_id="session-a",
            identity=self.identity, observations=observations, now=self.now, **extra)

    def test_declarations_are_not_live_support_and_optional_resume_is_independent(self):
        result = self.project([self.observation("terminal"), self.observation("resume", availability="unavailable")])
        operations = result["operations"]
        self.assertEqual(operations["terminal"]["state"], "observed")
        self.assertEqual(operations["terminal"]["availability"], "ready")
        self.assertEqual(operations["resume"]["availability"], "unavailable")
        self.assertEqual(operations["mcp"]["state"], "declared")
        self.assertEqual(operations["mcp"]["availability"], "unknown")
        self.assertFalse(result["business_authority"])
        self.assertFalse(result["execution_started"])

    def test_other_session_cannot_supply_current_observation_or_refusal(self):
        result = self.project([self.observation("terminal", session_id="session-b"),
                               self.observation("resume", session_id="session-b", availability="unavailable")])
        self.assertTrue(all(op["state"] == "declared" for op in result["operations"].values()))
        no_session = capabilities.operation_capabilities("codex", identity=self.identity,
            observations=[self.observation("terminal")], now=self.now)
        self.assertEqual(no_session["operations"]["terminal"]["availability"], "unknown")

    def test_content_and_freshness_drift_invalidate_only_matching_operation(self):
        for key in self.identity:
            drift = {**self.identity, key: "f" * 64}
            result = self.project([self.observation("terminal", identity=drift), self.observation("files")])
            self.assertEqual(result["operations"]["terminal"]["state"], "unknown")
            self.assertEqual(result["operations"]["files"]["availability"], "ready")
        for age in (timedelta(hours=1), timedelta(seconds=-11)):
            result = self.project([self.observation("terminal", observed_at=(self.now - age).isoformat())])
            self.assertEqual(result["operations"]["terminal"]["state"], "unknown")

    def test_versions_neither_enable_nor_discard_content_bound_operation_probe(self):
        for version in ("0.166.0", "future-version"):
            result = self.project([self.observation("terminal", host_version=version)])
            self.assertEqual(result["operations"]["terminal"]["availability"], "ready")
        changed_identity = {**self.identity, "executable_sha256": "f" * 64}
        result = capabilities.operation_capabilities("codex", session_id="session-a", identity=changed_identity,
            observations=[self.observation("terminal", host_version="0.166.0")], now=self.now)
        self.assertEqual(result["operations"]["terminal"]["state"], "unknown")

    def test_failed_probe_supersedes_prior_success_without_widening_other_operations(self):
        result = self.project([self.observation("terminal", observed_at=(self.now - timedelta(seconds=1)).isoformat()),
                               self.observation("terminal", availability="unavailable"), self.observation("files")])
        self.assertEqual(result["operations"]["terminal"]["availability"], "unavailable")
        self.assertEqual(result["operations"]["files"]["availability"], "ready")
        malformed = self.project([self.observation("terminal", source_sha256="not-a-digest")])
        self.assertEqual(malformed["invalid_observations"], 1)
        self.assertEqual(malformed["operations"]["terminal"]["availability"], "unknown")

    def test_generic_config_stays_strict_and_projection_does_not_grant_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            chain = adapter_fixtures.AdapterChain(Path(directory).resolve())
            selected = runtime_adapters.load_config(chain.config)
            self.assertEqual(selected, runtime_adapters.load_config(chain.config))
            ops = selected["operation_capabilities"]["operations"]
            self.assertEqual(ops["events"]["state"], "declared")
            self.assertEqual(ops["resume"]["state"], "unsupported")
            self.assertEqual(ops["terminal"]["state"], "unsupported")
            value = json.loads(chain.config.read_text())
            value["capabilities"] = {"resume": True}
            chain.config.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, "invalid adapter fields"):
                runtime_adapters.load_config(chain.config)


class ActualRuntimeCapabilityTests(unittest.TestCase):
    def test_same_request_actual_runner_replays_one_launch_and_preserves_result(self):
        with tempfile.TemporaryDirectory() as directory:
            chain = adapter_fixtures.AdapterChain(Path(directory).resolve())
            first = chain.run(extra=("--request-id", "same-operation"))
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            before = (chain.chain.state / "embed.run.jsonl").read_bytes()
            replay = chain.run(extra=("--request-id", "same-operation"))
            self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
            self.assertEqual((chain.chain.state / "embed.run.jsonl").read_bytes(), before)
            rows = dispatch_registry.read_registry(chain.chain.state / "embed.dispatch.jsonl")
            self.assertEqual(sum(r["type"] == "dispatch.launched" for r in rows), 1)
            self.assertEqual(dispatch_registry.lookup(chain.chain.state / "embed.dispatch.jsonl", "same-operation")["task_status"], "success")

    def test_protocol_operation_producer_reaches_existing_runner_summary(self):
        for mode, events, usage in (("normal", "ready", "ready"), ("no-usage", "ready", "unknown"),
                                    ("missing-result", "unavailable", "unknown")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                chain = adapter_fixtures.AdapterChain(Path(directory).resolve(), mode)
                done = chain.run()
                self.assertEqual(done.returncode == 0, mode != "missing-result", done.stdout + done.stderr)
                summary = json.loads((chain.chain.state / "embed.guardian.json").read_text())
                result = summary["runtime_adapter"]["operation_capabilities"]
                self.assertEqual(result["provenance"], "in_process_result_stream_parser")
                self.assertEqual(result["identity_coverage"], "partial")
                self.assertEqual(result["operations"]["events"]["availability"], events)
                self.assertEqual(result["operations"]["usage"]["availability"], usage)
                self.assertEqual(result["operations"]["input"]["availability"], "unknown")
                self.assertEqual(result["operations"]["resume"]["availability"], "unsupported")
                raw = (chain.chain.state / "embed.events.jsonl").read_bytes()
                self.assertEqual(result["operations"]["events"]["source_sha256"], hashlib.sha256(raw).hexdigest())
                self.assertFalse(result["authority_transferred"])

    def test_cancel_request_process_exit_and_external_result_are_distinct(self):
        # Real owned process; it performs a local marker write and exits zero
        # when interrupted. Neither the signal nor exit zero settles that effect.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            script = ("import signal,sys,time\nfrom pathlib import Path\n"
                      "def finish(*args):\n Path('written').write_text('effect')\n sys.exit(0)\n"
                      "signal.signal(signal.SIGTERM,finish)\nprint('ready',flush=True)\n"
                      "sys.stdin.read()\ntime.sleep(30)\n")
            handle = ExecutionBackend(cleanup_grace=.2).start([sys.executable, "-B", "-c", script], cwd=root,
                ledger_path=root / "run.jsonl", provider="codex", stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                self.assertEqual(handle.process.stdout.readline(), "ready\n")
                observed = monitor(handle, prompt="input", events_path=root / "events.jsonl",
                    guardian=SimpleNamespace(warn=lambda *a: None, observe_provider_line=lambda *a: None),
                    timeout=2, heartbeat=SimpleNamespace(publish=lambda *a, **k: None), poll_human_pause=lambda: True)
                self.assertEqual(observed[1], "paused")
                state = handle.event_capture["cancellation"]
                self.assertEqual(state["request"], "requested")
                self.assertEqual(state["peer_acknowledgement"], "unobserved")
                self.assertEqual(state["process_exit"], "observed")
                self.assertEqual(state["process_returncode"], 0)
                self.assertEqual(state["external_result"], "unknown")
                self.assertEqual((root / "written").read_text(), "effect")
            finally:
                if handle.process.poll() is None:
                    handle.interrupt("test_cleanup")
                handle.settle(stop_reason="policy_paused")
                handle.dispose()
                handle.process.stdout.close()


class DispatchBoundaryTests(unittest.TestCase):
    def test_old_attempt_late_completion_cannot_settle_new_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory) / "dispatch.jsonl"
            run1, run2 = "run-" + "1" * 24, "run-" + "2" * 24
            dispatch_registry.open_request(registry, request_id="request", request_sha256="a" * 64, slug="task")
            dispatch_registry.record_launched(registry, request_id="request", attempt=1, run_id=run1)
            dispatch_registry.record_closed(registry, request_id="request", attempt=1, run_id=run1,
                outcome="terminal", stop_reason="timeout")
            retry = dispatch_registry.open_retry(registry, retry_op_id="retry-1", request_id="request",
                request_sha256="a" * 64, slug="task", from_run_id=run1)
            self.assertEqual(retry["attempt"], 2)
            dispatch_registry.record_launched(registry, request_id="request", attempt=2, run_id=run2)
            before = registry.read_bytes()
            dispatch_registry.record_closed(registry, request_id="request", attempt=1, run_id=run1,
                outcome="terminal", stop_reason="completed", task_status="done", returncode=0)
            self.assertEqual(registry.read_bytes(), before)
            current = dispatch_registry.lookup(registry, "request")
            self.assertEqual((current["state"], current["run_id"]), ("launched", run2))
            with self.assertRaises(dispatch_registry.DispatchConflictError):
                dispatch_registry.open_request(registry, request_id="request", request_sha256="b" * 64, slug="task")


class MethodAdjustmentBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = assistance_fixtures.AssistanceTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.fixture.put("value.py", "VALUE = 3\n")

    def failure_and_delivery(self):
        self.assertNotEqual(self.fixture.fixture.produce()[0], 0)
        self.assertEqual(self.fixture.plan()["proposal"]["mode"], "targeted")
        self.fixture.deliver()
        self.fixture.fixture.definition["associations"] = []

    def test_same_input_failure_after_delivery_still_segments(self):
        self.failure_and_delivery()
        self.assertNotEqual(self.fixture.fixture.produce()[0], 0)
        self.assertEqual(self.fixture.plan()["proposal"]["mode"], "segmented")

    def test_paged_real_failure_uses_same_budget_and_still_segments(self):
        fillers = "".join(f" def test_filler_{i}(self): self.assertEqual(1, 1)\n" for i in range(150))
        self.fixture.fixture.put("test_value.py", "import unittest\nfrom value import VALUE\nclass Value(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE, 2)\n" + fillers)
        rc, original = self.fixture.fixture.produce()
        self.assertNotEqual(rc, 0)
        self.assertIn("cases_ref", original, "fixture must exercise actual paged producer")
        self.assertTrue(self.fixture.plan()["facts"][0]["failure_bases"])
        self.fixture.deliver()
        self.fixture.fixture.definition["associations"] = []
        rc, repeated = self.fixture.fixture.produce()
        self.assertNotEqual(rc, 0)
        self.assertIn("cases_ref", repeated)
        planned = self.fixture.plan()
        self.assertEqual(planned["proposal"]["mode"], "segmented")
        pages = [s["path"] for s in planned["source_snapshot"] if ".pages/" in s["path"]]
        self.assertTrue(pages, "consumed page must be part of publication revalidation")
        original_lock = assistance.lock_exclusive_nonblocking
        def drift_at_publication(handle):
            original_lock(handle)
            page = self.fixture.root / pages[0]
            page.write_bytes(page.read_bytes() + b" ")
        with mock.patch.object(assistance, "lock_exclusive_nonblocking", side_effect=drift_at_publication):
            with self.assertRaisesRegex(ValueError, "sources changed"):
                self.fixture.choice("paged-drift")

    def test_changed_source_failure_is_new_diagnosis_not_no_progress(self):
        self.failure_and_delivery()
        self.fixture.fixture.put("value.py", "VALUE = 4\n")
        self.assertNotEqual(self.fixture.fixture.produce()[0], 0)
        proposal = self.fixture.plan()["proposal"]
        self.assertEqual(proposal["mode"], "targeted")
        self.assertEqual(proposal["adjustments_used"], 1)

    def test_changed_execution_environment_is_not_no_progress(self):
        self.failure_and_delivery()
        with mock.patch.dict(os.environ, {"SULDE_D_METHOD_INPUT": "changed"}):
            self.assertNotEqual(self.fixture.fixture.produce()[0], 0)
            self.assertEqual(self.fixture.plan()["proposal"]["mode"], "targeted")

    def test_changed_test_assertion_is_not_same_failure(self):
        self.failure_and_delivery()
        self.fixture.fixture.put("test_value.py", "import unittest\nfrom value import VALUE\nclass Value(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE + 1, 2)\n")
        self.assertNotEqual(self.fixture.fixture.produce()[0], 0)
        self.assertEqual(self.fixture.plan()["proposal"]["mode"], "targeted")

    def test_unchanged_delivered_guidance_is_not_injected_again(self):
        self.assertNotEqual(self.fixture.fixture.produce()[0], 0)
        mapping = self.fixture.root / "mapping.json"
        mapping.write_text(json.dumps({**self.fixture.params, "assistance": True}))
        prepared = assistance.managed_input(self.fixture.root, "mapping.json", task_id="task")
        self.assertIsNotNone(prepared)
        assistance.delivered(self.fixture.root, prepared, run_id="owned-run")
        self.assertIsNone(assistance.managed_input(self.fixture.root, "mapping.json", task_id="task"))
        self.assertEqual(self.fixture.plan()["proposal"]["adjustments_used"], 1)
        self.fixture.fixture.definition["associations"] = []
        self.assertNotEqual(self.fixture.fixture.produce()[0], 0)
        mapping.write_text(json.dumps({**self.fixture.params, "assistance": True}))
        refreshed = assistance.managed_input(self.fixture.root, "mapping.json", task_id="task")
        self.assertIsNotNone(refreshed)
        self.assertEqual(refreshed["plan"]["proposal"]["mode"], "segmented")


if __name__ == "__main__":
    unittest.main()
