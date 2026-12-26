"""Readback only: synthetic references, no live recipients or model calls."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
import engineering_entry as entry
import requirement_evidence as evidence
from engineering_contract import EvaluationBudget


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.put("handoff.md", "Check the same failure at the next natural boundary; keep the original goal.")
        self.put("send.json", '{"threadId":"session-a"}')
        self.put("recipient.md", "Read concern-1; checked the failure and repaired its handler.")
        self.put("review.md", "Scoped review of the existing probe and source, not whole-goal acceptance.")
        self.put("probe.json", '{"old":"fail","candidate":"pass","scope":"one callback"}')
        self.data = {"request_id": "concern-1", "target": {"workspace_key": evidence.workspace_key(self.root),
            "task_id": "ongoing-task", "task_version": "1", "session_id": "session-a", "adapter": "native-cli"},
            "source": self.ref("handoff.md"), "observations": []}

    def put(self, path, content):
        (self.root / path).write_text(content, encoding="utf-8")

    def ref(self, path):
        return {"path": path, "sha256": hashlib.sha256((self.root / path).read_bytes()).hexdigest()}

    def observe(self, kind, state, key=None):
        row = {"id": key or kind, "kind": kind, "state": state,
               "about": {"request_id": self.data["request_id"], "target": copy.deepcopy(self.data["target"]),
                         "feedback_sha256": self.data["source"]["sha256"]},
               "source": self.ref({"transport": "send.json", "consumption": "recipient.md", "review": "review.md"}[kind]),
               "evidence": [self.ref("probe.json")] if kind == "review" else []}
        self.data["observations"].append(row)
        return row

    def complete(self):
        self.observe("transport", "accepted")
        self.observe("consumption", "processed")
        self.observe("review", "agent_supported")

    def params(self):
        return {"interactive_feedback": self.data}

    def view(self):
        return entry.evaluate("query", "closeout", self.params(), root=self.root,
                              budget=EvaluationBudget(time.monotonic() + 5))["payload"]

    def safe(self, params=None, budget=None):
        return entry.safe_evaluate("query", "closeout", self.params() if params is None else params,
                                   root=self.root, budget=budget or EvaluationBudget(time.monotonic() + 5))

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob("*") if p.is_file()}

    def assert_advisory(self, result):
        for key in ("business_authority", "authority_transferred", "goal_changed", "automatic_retry",
                    "execution_started", "accepted", "persisted"):
            self.assertIs(result[key], False, key)
        self.assertEqual(result["semantic_verification"], "not_inferred")
        self.assertEqual(result["identity_authentication"], "not_inferred")
        self.assertEqual(result["scope"], "one-feedback-not-task-or-goal-completion")


class NormalTests(Fixture):
    def test_prepared_is_not_sent_or_consumed(self):
        before = self.snapshot()
        result = self.view()
        self.assertEqual(result["source_validity"], "current")
        self.assertEqual(result["status"], "unverified")
        self.assertTrue(all(v["reported_state"] == "unobserved" for v in result["stages"].values()))
        self.assert_advisory(result)
        self.assertEqual(before, self.snapshot())

    def test_send_acceptance_and_receipt_do_not_prove_processing(self):
        self.observe("transport", "accepted")
        sent = self.view()
        self.assertEqual(sent["stages"]["transport"]["reported_state"], "accepted")
        self.assertEqual(sent["stages"]["consumption"]["reported_state"], "unobserved")
        self.observe("consumption", "received")
        self.observe("review", "agent_supported")
        received = self.view()
        self.assertEqual(received["stages"]["consumption"]["reported_state"], "received")
        self.assertEqual(received["status"], "unverified")
        self.assert_advisory(received)

    def test_processed_and_current_review_is_only_source_bound_agent_assessment(self):
        self.complete()
        before = self.snapshot()
        result = self.view()
        self.assertEqual(result["status"], "agent_assessed")
        self.assertEqual(result["read_set"]["status"], "revalidated")
        self.assertEqual(result["assessment_basis"], "caller_statements_with_revalidated_source_references")
        self.assert_advisory(result)
        self.assertEqual(before, self.snapshot())
        self.assertFalse((self.root / ".ai-workspace").exists())

    def test_unknown_transport_with_later_recipient_evidence_never_requests_resend(self):
        self.observe("transport", "unknown")
        self.assertEqual(self.view()["status"], "unverified")
        self.observe("consumption", "processed")
        self.observe("review", "agent_supported")
        result = self.view()
        self.assertEqual(result["stages"]["transport"]["reported_state"], "unknown")
        self.assertEqual(result["status"], "agent_assessed")
        self.assert_advisory(result)

    def test_native_transport_absent_and_different_adapter_names_remain_advisory(self):
        for adapter in ("cli", "mcp", "file-handoff"):
            with self.subTest(adapter=adapter):
                self.data["target"]["adapter"] = adapter
                self.data["observations"] = []
                self.observe("transport", "unavailable")
                result = self.view()
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["stages"]["transport"]["reported_state"], "unavailable")
                self.assert_advisory(result)

    def test_not_adopted_disposition_needs_review_not_new_goal(self):
        self.observe("consumption", "not_adopted")
        self.assertEqual(self.view()["status"], "unverified")
        self.put("review.md", "The shared handler already owns recovery; no second repair is needed.")
        self.observe("review", "agent_supported")
        result = self.view()
        self.assertEqual(result["status"], "agent_assessed")
        self.assert_advisory(result)

    def test_duplicate_observation_and_query_do_not_duplicate_events_or_writes(self):
        self.complete()
        self.data["observations"].append(copy.deepcopy(self.data["observations"][0]))
        before = self.snapshot()
        first, second = self.view(), self.view()
        self.assertEqual(first, second)
        self.assertEqual(first["duplicates_ignored"], 1)
        self.assertEqual(len(first["observations"]), 3)
        self.assertEqual(first["status"], "agent_assessed")
        self.assertEqual(before, self.snapshot())

    def test_coordinator_evidence_root_is_not_the_recipient_workspace(self):
        self.data["target"]["workspace_key"] = "b" * 64
        self.complete()
        result = self.view()
        self.assertEqual(result["status"], "agent_assessed")
        self.assertNotEqual(result["target"]["workspace_key"], result["evidence_workspace_key"])
        self.assertEqual(result["evidence_workspace_key"], evidence.workspace_key(self.root))
        self.assert_advisory(result)

    def test_missing_current_review_cannot_be_hidden_by_a_previous_positive_one(self):
        self.complete()
        newer = self.observe("review", "agent_supported", "later-review")
        newer["source"] = {"path": "missing-current-review.md", "sha256": "c" * 64}
        result = self.view()
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["stages"]["review"]["reported_state"], "unknown")


class FaultTests(Fixture):
    def test_wrong_session_task_version_adapter_and_feedback_do_not_join(self):
        self.complete()
        original = copy.deepcopy(self.data)
        for field in ("workspace_key", "session_id", "task_id", "task_version", "adapter", "request_id", "feedback_sha256"):
            with self.subTest(field=field):
                self.data = copy.deepcopy(original)
                about = self.data["observations"][1]["about"]
                (about if field in {"request_id", "feedback_sha256"} else about["target"])[field] = "other"
                result = self.view()
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["observations"][1]["validity"], "identity_mismatch")
                self.assertEqual(result["stages"]["consumption"]["reported_state"], "unobserved")
                self.assert_advisory(result)

    def test_invalid_workspace_identity_unavailable_without_writes(self):
        self.complete()
        self.data["target"]["workspace_key"] = "other-project"
        before = self.snapshot()
        result = self.safe()
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["persisted"])
        self.assertEqual(before, self.snapshot())

    def test_stale_advice_invalidates_stages_without_erasing_observations(self):
        self.complete()
        self.put("handoff.md", "Changed scope or version after delivery.")
        result = self.view()
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["source_validity"], "stale")
        self.assertTrue(all(v["reported_state"] == "unknown" for v in result["stages"].values()))
        self.assertEqual(len(result["observations"]), 3)

    def test_missing_evidence_does_not_turn_received_into_done(self):
        self.complete()
        self.data["observations"][2]["evidence"] = []
        result = self.view()
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["observations"][2]["validity"], "evidence_missing")

    def test_changed_missing_unreadable_and_oversized_outcome_keeps_unknown(self):
        self.complete()
        original = (self.root / "probe.json").read_bytes()
        self.put("probe.json", "changed evidence")
        self.assertEqual(self.view()["observations"][2]["validity"], "stale")
        (self.root / "probe.json").unlink()
        self.assertEqual(self.view()["observations"][2]["validity"], "unavailable")
        (self.root / "probe.json").write_bytes(original)
        read = evidence._read_bytes
        def denied(root, path, *args, **kwargs):
            if path == "probe.json":
                raise PermissionError("injected read boundary")
            return read(root, path, *args, **kwargs)
        with mock.patch.object(evidence, "_read_bytes", side_effect=denied):
            result = self.view()
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["observations"][2]["validity"], "unavailable")
        self.put("probe.json", "x" * (1024 * 1024 + 1))
        self.assertEqual(self.view()["status"], "unverified")

    def test_symlinked_reference_and_path_escape_never_followed(self):
        self.complete()
        (self.root / "probe.json").rename(self.root / "real.json")
        (self.root / "probe.json").symlink_to(self.root / "real.json")
        self.assertEqual(self.view()["observations"][2]["validity"], "unavailable")
        self.data["source"]["path"] = "../elsewhere.md"
        self.assertEqual(self.safe()["status"], "unavailable")

    def test_mutation_after_read_before_publication_retracts_claim(self):
        self.complete()
        original = evidence._file_stamp
        def mutate(root, path):
            if path == "probe.json":
                self.put(path, "modified after read, before final validation")
            return original(root, path)
        with mock.patch.object(evidence, "_file_stamp", side_effect=mutate):
            result = self.view()
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["read_set"]["status"], "stale")
        self.assertEqual(result["stages"]["review"]["reported_state"], "unknown")

    def test_conflicting_observations_are_not_latest_wins(self):
        self.complete()
        self.observe("review", "contradicted", "review-2")
        result = self.view()
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["stages"]["review"]["reported_state"], "conflicting")
        self.data["observations"].reverse()
        self.assertEqual(self.view()["stages"]["review"]["reported_state"], "conflicting")

    def test_conflicting_duplicate_id_unavailable(self):
        self.complete()
        self.observe("transport", "unknown")
        before = self.snapshot()
        self.assertEqual(self.safe()["status"], "unavailable")
        self.assertEqual(before, self.snapshot())

    def test_budget_and_capacity_exhaustion_never_publish_success(self):
        self.complete()
        before = self.snapshot()
        result = self.safe(budget=EvaluationBudget(time.monotonic() - 1))
        self.assertEqual(result["status"], "unavailable")
        self.data["observations"] *= 7
        self.assertEqual(self.safe()["status"], "unavailable")
        self.assertEqual(before, self.snapshot())

    def test_mixing_enrollment_or_record_routes_is_rejected(self):
        self.complete()
        for field in ("binding", "local_task", "definition", "handoff_request_id"):
            with self.subTest(field=field):
                self.assertEqual(self.safe({**self.params(), field: {}})["status"], "unavailable")
        result = entry.safe_evaluate("record", "goal-feedback", self.params(), root=self.root)
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse((self.root / ".ai-workspace").exists())

    def test_invalid_kind_and_state_cannot_be_silent_success(self):
        self.complete()
        for field, value in (("kind", "human-grant"), ("state", "verified"), ("state", [])):
            original = self.data["observations"][0][field]
            self.data["observations"][0][field] = value
            self.assertEqual(self.safe()["status"], "unavailable")
            self.data["observations"][0][field] = original


class EntryTests(Fixture):
    def environment(self):
        return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "",
            "SULDE_HOME": str(self.root / "absent-home"), "SULDE_KB_HOME": str(self.root / "absent-kb"),
            "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)]), "SULDE_MCP_OBSERVE_INITIALIZE": "0"}

    def cli(self):
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "query", "closeout", "--root", str(self.root), "--input-json", json.dumps(self.params())],
            env=self.environment(), capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=5)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def test_cli_and_real_mcp_stdio_consume_the_same_existing_report(self):
        self.complete()
        before = self.snapshot()
        direct = self.cli()
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "engineering_query",
             "arguments": {"operation": "closeout", "root": str(self.root), "parameters": self.params()}}}]
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")],
            input="".join(json.dumps(r) + "\n" for r in requests), env=self.environment(),
            capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=10)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        via_mcp = json.loads(replies[1]["result"]["content"][0]["text"])
        self.assertEqual(direct["payload"], via_mcp["payload"])
        self.assertEqual(direct["binding"], {"kind": "ephemeral"})
        self.assertEqual(direct["payload"]["status"], "agent_assessed")
        self.assertEqual(before, self.snapshot())

    def test_actual_entry_audit_no_even_transient_writes_or_child_processes(self):
        self.complete()
        script = '''import os, runpy, sys
sys.dont_write_bytecode = True
def audit(event, args):
    if event == "open":
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND)):
            raise RuntimeError("unexpected query write")
    if event in {"os.mkdir", "os.remove", "os.rename", "os.rmdir", "subprocess.Popen", "socket.connect"}:
        raise RuntimeError("unexpected query side effect")
sys.addaudithook(audit)
sys.path.insert(0, sys.argv[1])
sys.argv = [sys.argv[1] + "/engineering_entry.py", "query", "closeout", "--root", sys.argv[2], "--input-json", sys.argv[3]]
runpy.run_path(sys.argv[0], run_name="__main__")
'''
        done = subprocess.run([sys.executable, "-S", "-B", "-c", script, str(ROOT / "scripts/kb"),
            str(self.root), json.dumps(self.params())], env=self.environment(), capture_output=True,
            text=True, encoding="utf-8", errors='replace', timeout=5)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["payload"]["status"], "agent_assessed")

    def test_current_sources_but_wrong_session_over_actual_cli(self):
        self.complete()
        self.data["target"]["session_id"] = "session-b"
        result = self.cli()["payload"]
        self.assertEqual(result["status"], "unverified")
        self.assertTrue(all(r["validity"] == "identity_mismatch" for r in result["observations"]))
        self.assert_advisory(result)


if __name__ == "__main__":
    unittest.main()
