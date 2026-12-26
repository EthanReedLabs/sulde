"""Task issue presentation over real LIFE storage and existing scoped entries."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock

from tests import test_life_problem_view as existing
import task_issues as issues
import task_issue_delivery as delivery

SOURCE = existing.SOURCE
health = existing.health


class TaskIssueView(existing.Case):
    def setUp(self):
        super().setUp()
        # The evidence reader intentionally rejects macOS /var symlink aliases.
        self.root = self.root.resolve()
        self.home = self.root / "kb"
        self.db = self.home / "life/problems/ledger.sqlite3"
        self.project = self.root / "project"
        self.project.mkdir()
        self.payload = {"client": "test-cli", "cwd": str(self.project),
                        "session_id": "original-session", "task_id": "original-task",
                        "task_version": "v1", "call_id": "call-1"}
        self.target = delivery.target_from_payload(self.payload)

    def environment(self):
        return {**os.environ, "SULDE_HOME": str(self.root / "sulde"),
                "SULDE_KB_HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1",
                "SULDE_MCP_OBSERVE_INITIALIZE": "0",
                "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.project)])}

    def run_command(self, argv, **kwargs):
        return subprocess.run(argv, env=self.environment(), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=15, **kwargs)

    def cli(self, action, operation, params):
        result = self.run_command([sys.executable, "-B", "-S",
            str(SOURCE / "scripts/kb/engineering_entry.py"), action, operation,
            "--root", str(self.project), "--input-json", json.dumps(params)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)["payload"]

    def record(self, **changes):
        return issues.record_issue(self.home, **{"target": self.target, "request_id": "issue-1",
            "kind": "execution_failure", "invariant": "tool_result_reported_failure",
            "summary": "Reported failure; semantic classification needs source evidence",
            "source_version": "fixture-v1", **changes})["issue"]

    def projected(self, row):
        return next(item for item in self.view()["task_issues"] if item["problem_id"] == row["id"])

    def review(self, row, **changes):
        return issues.record_disposition(self.home, **{"target": row["target"],
            "issue_id": row["id"], "occurrence_id": row["occurrence_id"],
            "request_id": "review-1", "state": "processed", "summary": "Reported handling",
            **changes})["issue"]

    def proof(self):
        proof = self.project / "outcome.json"
        proof.write_text('{"result":"checked"}\n', encoding="utf-8")
        return {"kind": "readback", "path": proof.name,
                "sha256": hashlib.sha256(proof.read_bytes()).hexdigest()}

    def test_normal_view_preserves_original_identity_provenance_and_readonly_storage(self):
        row = self.record()
        before = self.snapshot()
        item = self.projected(row)
        for field in ("occurrence_id", "target", "origin", "invariant", "first_seen",
                      "last_seen", "source_version", "evidence", "disposition"):
            self.assertEqual(item[field], row[field])
        self.assertEqual(item["identity_scope"], "task")
        self.assertEqual(item["reference_validity"], {"status": "unverified", "reason": "no_disposition"})
        self.assertFalse(item["independently_verified"])
        self.assertEqual(before, self.snapshot())

    def test_missing_task_identity_is_not_rebound_or_replayed_to_current_task(self):
        original = delivery.target_from_payload({k: v for k, v in self.payload.items()
                                                if k not in {"task_id", "task_version"}})
        row = self.record(target=original)
        item = self.projected(row)
        self.assertEqual(item["target"], original)
        self.assertEqual(item["identity_scope"], "session_only")
        self.assertTrue(all(item["target"][key] is None for key in ("task_key", "task_version_key", "run_key")))
        pending = delivery.prepare("PreToolUse", self.payload, home=self.home)
        self.assertEqual(pending["context"], "")
        unbound = self.record(target=None, request_id="unbound")
        self.assertEqual(self.projected(unbound)["identity_scope"], "unbound")
        self.assertIsNone(self.projected(unbound)["target"])

    def test_transport_acceptance_without_handling_stays_open_and_unverified(self):
        row = self.record()
        issues.record_delivery(self.home, target=self.target, issue_id=row["id"],
            occurrence_id=row["occurrence_id"], request_id="send-1", state="accepted",
            transport_scope="runtime_stdout")
        item = self.projected(row)
        self.assertEqual(item["delivery"]["state"], "accepted")
        self.assertEqual(item["status"], "open")
        self.assertIsNone(item["disposition"])
        self.assertEqual(item["reference_validity"]["status"], "unverified")
        self.assertFalse(item["independently_verified"])

    def test_reported_handling_and_classification_without_references_are_visible(self):
        row = self.record()
        summary = "Classification inconclusive; original outcome not independently observed"
        handled = self.review(row, state="not_adopted", summary=summary)
        item = self.projected(row)
        self.assertEqual(item["disposition"], handled["disposition"])
        self.assertEqual(item["disposition"]["summary"], summary)
        self.assertEqual(item["status"], "open")
        self.assertEqual(item["reference_validity"], {"status": "unverified", "reason": "no_evidence_references"})

    def test_global_view_does_not_promote_current_or_stale_scoped_evidence(self):
        row = self.record()
        reviewed = self.review(row, state="reviewed", assessment="agent_supported",
                               evidence=[self.proof()], root=self.project)
        scoped = issues.query_issues(self.home, target=self.target, root=self.project)
        self.assertEqual(scoped["reviews"][0]["validity"], "current")
        item = self.projected(row)
        self.assertEqual(item["disposition"], reviewed["disposition"])
        self.assertEqual(item["reference_validity"], {"status": "unverified", "reason": "workspace_readback_required"})
        (self.project / "outcome.json").write_text('{"result":"changed"}\n', encoding="utf-8")
        before = self.snapshot()
        stale = issues.query_issues(self.home, target=self.target, root=self.project, open_only=True)
        self.assertEqual(stale["reviews"][0]["validity"], "stale")
        self.assertEqual(stale["unresolved"], 1)
        self.assertEqual(self.projected(row)["status"], "closed")
        self.assertEqual(self.projected(row)["reference_validity"]["status"], "unverified")
        self.assertFalse(self.projected(row)["independently_verified"])
        self.assertEqual(before, self.snapshot())

    def test_real_comparator_contract_callback_disposition_and_reopened_cli(self):
        left, right = self.project / "left.txt", self.project / "right.txt"
        left.write_text("same\n", encoding="utf-8")
        right.write_text("same\n", encoding="utf-8")
        cases = [("same", 0), ("different", 1), ("unavailable_input", 2)]
        for scenario, expected in cases:
            with self.subTest(scenario=scenario):
                if scenario == "different":
                    right.write_text("different\n", encoding="utf-8")
                compared = right if scenario != "unavailable_input" else self.project / "missing.txt"
                result = self.run_command(["diff", str(left), str(compared)])
                self.assertEqual(result.returncode, expected, result.stderr)
                payload = {**self.payload, "call_id": "compare-" + scenario,
                           "tool_response": {"exit_code": result.returncode}}
                callback = self.run_command([sys.executable, "-B",
                    str(SOURCE / "scripts/kb/guardian_advisory.py"), "PostToolUse"], input=json.dumps(payload))
                self.assertEqual(callback.returncode, 0, callback.stderr)
                if scenario == "same":
                    self.assertFalse(self.db.exists())
                    continue
                view = self.cli("query", "issues", {"target": self.target})
                row = next(item for item in view["issues"] if item["delivery"]["state"] == "accepted"
                           and item["disposition"] is None)
                # The classification comes from this comparator's known input
                # relation and contract. The observer never parses its output.
                classification = "expected_nonzero" if scenario == "different" else "execution_failure"
                proof = self.project / (scenario + ".json")
                proof.write_text(json.dumps({"contract": "diff: 0 same; 1 different; 2 error",
                    "input_relation": scenario, "actual_exit": result.returncode}), encoding="utf-8")
                ref = {"kind": "comparator_readback", "path": proof.name,
                       "sha256": hashlib.sha256(proof.read_bytes()).hexdigest()}
                self.cli("record", "issue-disposition", {"target": self.target,
                    "issue_id": row["id"], "occurrence_id": row["occurrence_id"],
                    "request_id": "classify-" + scenario, "state": "not_adopted" if expected == 1 else "processed",
                    "summary": "Classification " + classification + "; original task outcome remains unverified",
                    "evidence": [ref]})
        status = self.run_command([sys.executable, "-B", str(SOURCE / "scripts/kb/life-health.py"),
                                   "--home", str(self.home), "--status"])
        self.assertEqual(status.returncode, 0, status.stderr)
        projected = json.loads(status.stdout)["assessment"]["task_issues"]
        self.assertEqual(len(projected), 2)
        self.assertEqual({item["disposition"]["state"] for item in projected}, {"not_adopted", "processed"})
        self.assertTrue(all(item["status"] == "open" and not item["independently_verified"] for item in projected))
        self.assertTrue(all(item["reference_validity"]["status"] == "unverified" for item in projected))

    def test_hook_bridge_nonzero_is_retained_when_business_tool_succeeded(self):
        observer = SOURCE / "integrations/codex/plugins/sulde/scripts/_hook_observer.py"
        for code in (1, 2):
            payload = {"cwd": str(self.project), "session_id": "bridge-session",
                       "tool_use_id": "bridge-" + str(code), "hook_event_name": "PostToolUse",
                       "tool_response": {"exit_code": 0}}
            result = self.run_command([sys.executable, "-B", str(observer), "--hook", "fixture-bridge",
                "--stage", "bridge", "--", sys.executable, "-B", "-c", "raise SystemExit(" + str(code) + ")"],
                input=json.dumps(payload))
            self.assertEqual(result.returncode, code, result.stderr)
        row = self.archive()["problems"][0]
        self.assertEqual(row["error_category"], "nonzero_exit")
        self.assertEqual(row["occurrences"], 2)
        item = self.view()["historical_unsettled"][0]
        self.assertEqual(item["audit_status"], "open")
        self.assertEqual(item["unclassified_occurrences"], 2)
        self.assertEqual(item["reason_groups"][0]["reason_code"], "unknown")
        with closing(sqlite3.connect(self.db)) as conn:
            events = [json.loads(raw) for raw, in conn.execute("SELECT row FROM processed")]
        self.assertEqual({event["exit_code"] for event in events}, {1, 2})
        self.assertTrue(all(event["phase"] == "bridge" and event["tool_result"] == "success" for event in events))

    def test_real_mcp_reopens_existing_disposition_and_keeps_stale_review_unresolved(self):
        row = self.record()
        self.review(row, state="reviewed", assessment="agent_supported", evidence=[self.proof()], root=self.project)
        (self.project / "outcome.json").write_text("changed\n", encoding="utf-8")
        before = self.snapshot()
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "engineering_query", "arguments": {"operation": "issues", "root": str(self.project),
                    "parameters": {"target": self.target, "open_only": True}}}}]
        result = self.run_command([sys.executable, "-B", "-S", str(SOURCE / "tools/kb-mcp/server.py")],
            input="".join(json.dumps(request) + "\n" for request in requests))
        self.assertEqual(result.returncode, 0, result.stderr)
        reply = next(json.loads(line) for line in result.stdout.splitlines() if json.loads(line).get("id") == 2)
        scoped = json.loads(reply["result"]["content"][0]["text"])["payload"]
        self.assertEqual(scoped["issues"][0]["target"], self.target)
        self.assertEqual(scoped["reviews"][0]["validity"], "stale")
        self.assertEqual(scoped["unresolved"], 1)
        self.assertFalse(scoped["independently_verified"])
        self.assertEqual(before, self.snapshot())

    def test_new_event_during_real_legacy_verifier_remains_open(self):
        observer = SOURCE / "integrations/codex/plugins/sulde/scripts/_hook_observer.py"
        payload = {"cwd": str(self.project), "session_id": "race-session", "call_id": "before"}
        command = [sys.executable, "-B", str(observer), "--hook", "fixture-race", "--stage", "runtime",
                   "--", sys.executable, "-B", "-c", "raise SystemExit(1)"]
        initial = self.run_command(command, input=json.dumps(payload))
        self.assertEqual(initial.returncode, 1, initial.stderr)
        row = self.archive()["problems"][0]
        verifier = self.project / "verify.py"
        verifier.write_text("import json,subprocess\n" +
            "result=subprocess.run(" + repr(command) + ",input=" + repr(json.dumps({**payload, "call_id": "during"})) +
            ",text=True,capture_output=True)\nassert result.returncode == 1\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                    "commit", "-qm", "fixture verifier"]):
            result = self.run_command(["git", "-C", str(self.project), *args])
            self.assertEqual(result.returncode, 0, result.stderr)
        commit = self.run_command(["git", "-C", str(self.project), "rev-parse", "HEAD"]).stdout.strip()
        with mock.patch.dict(os.environ, self.environment()):
            current = health.verify_problem(self.home, row["id"], command=[sys.executable, "-B", str(verifier)],
                                            repair_commit=commit, source_root=self.project)
        self.assertEqual(current["status"], "open")
        self.assertEqual(current["occurrences"], 2)
        self.assertEqual(current["verification"]["status"], "inconclusive")
        self.assertEqual(current["verification"]["reason"], "recurrence_during_verification")
        self.assertNotEqual(current["last_event"], row["last_event"])


if __name__ == "__main__":
    unittest.main()
