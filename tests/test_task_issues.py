"""Real LIFE storage and engineering entries; no model or production state."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import engineering_entry
import task_issues as issues
from requirement_evidence import workspace_key


class IssueFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.project.mkdir()
        self.target = self.target_for()

    def target_for(self, **changes):
        return issues.make_target(**{"adapter": "test-cli", "workspace_key": workspace_key(self.project),
            "session_id": "session-A", "task_id": "task-A", "task_version": "v1", **changes})

    def record(self, **changes):
        return issues.record_issue(self.home, **{"target": self.target, "request_id": "event-1",
            "kind": "outcome_violation", "invariant": "config-preserved",
            "summary": "Install exited zero but a user policy disappeared", **changes})

    def query(self, **changes):
        return issues.query_issues(self.home, **{"target": self.target, "root": self.project, **changes})

    def evidence(self):
        path = self.project / "result.json"
        path.write_text('{"preserved":true}', encoding="utf-8")
        return {"kind": "readback", "path": "result.json", "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def disposition(self, row, **changes):
        return issues.record_disposition(self.home, **{"target": self.target, "issue_id": row["id"],
            "request_id": "review-1", "occurrence_id": row["occurrence_id"], "state": "processed",
            "summary": "Restored the missing setting", **changes})

    def db_rows(self):
        with sqlite3.connect(self.home / "life/problems/ledger.sqlite3") as conn:
            return {name: conn.execute("SELECT * FROM " + name + " ORDER BY 1").fetchall()
                    for name in ("problems", "processed", "history")}


class IssueTests(IssueFixture):
    def test_normal_record_restart_query_and_explicit_outcome_review(self):
        self.assertEqual(self.query()["status"], "unobserved")
        self.assertFalse(self.home.exists())
        row = self.record()["issue"]
        snapshot = self.db_rows()
        view = self.query()
        self.assertEqual(view["unresolved"], 1)
        self.assertEqual(view["issues"][0], row)
        self.assertEqual(self.db_rows(), snapshot)
        result = self.disposition(row, state="reviewed", assessment="agent_supported",
                                  evidence=[self.evidence()], root=self.project)
        self.assertEqual(result["issue"]["status"], "closed")
        self.assertEqual(result["issue"]["evidence_status"], "agent_assessed")
        self.assertFalse(result["issue"]["independently_verified"])
        self.assertFalse(issues.closeout(self.query())["accepted"])
        self.assertEqual(issues.closeout(self.query())["task_completion"], "not_inferred")
        # Query in another actual process, with no inherited memory projection.
        code = "import json,sys; from pathlib import Path; import task_issues as t; print(json.dumps(t.query_issues(Path(sys.argv[1]),target=json.loads(sys.argv[2]))))"
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.home), json.dumps(self.target)],
            env={**os.environ, "PYTHONPATH": str(ROOT / "scripts/kb")}, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["issues"][0]["evidence_status"], "agent_assessed")

    def test_session_task_version_adapter_and_run_do_not_cross_route(self):
        row = self.record()["issue"]
        for changes in ({"session_id": "B"}, {"task_id": "B"}, {"task_version": "v2"},
                        {"adapter": "another-cli"}, {"run_id": "other-run"}):
            target = self.target_for(**changes)
            with self.subTest(changes=changes):
                self.assertEqual(self.query(target=target)["issues"], [])
                with self.assertRaises(issues.IssueError):
                    issues.record_delivery(self.home, target=target, issue_id=row["id"], request_id="send", state="accepted", occurrence_id=row["occurrence_id"])
        with self.assertRaises(issues.IssueError):
            self.target_for(task_version="")
        self.record(target=None, request_id="unbound")
        self.assertEqual(self.query(target=None)["reason"], "recipient_identity_missing")
        self.assertEqual(len(self.query()["issues"]), 1)

    def test_duplicate_same_request_and_concurrent_publish_are_idempotent(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.record(), range(4)))
        self.assertEqual(sum(r["status"] == "recorded" for r in results), 1)
        self.assertEqual(self.query()["issues"][0]["occurrences"], 1)
        self.assertEqual(len(self.db_rows()["history"]), 1)
        with self.assertRaisesRegex(issues.IssueError, "request_content_conflict"):
            self.record(summary="Different content under same request")

    def test_delivery_accepted_or_received_never_claims_processing_or_closure(self):
        row = self.record()["issue"]
        for state in ("unknown", "failed", "accepted", "received", "unknown"):
            result = issues.record_delivery(self.home, target=self.target, issue_id=row["id"],
                occurrence_id=row["occurrence_id"], request_id="delivery-" + state,
                state=state)
            self.assertEqual(result["issue"]["status"], "open")
            self.assertIsNone(result["issue"]["disposition"])
        self.assertEqual(self.query()["issues"][0]["delivery"]["state"], "received")
        self.disposition(row)
        self.assertEqual(self.query()["unresolved"], 1)
        self.assertEqual(issues.closeout(self.query())["status"], "incomplete")

    def test_failed_review_and_new_occurrence_are_not_silently_closed(self):
        row = self.record()["issue"]
        with self.assertRaisesRegex(issues.IssueError, "current_evidence_required"):
            self.disposition(row, state="reviewed", assessment="agent_supported")
        self.disposition(row, state="reviewed", assessment="agent_supported", evidence=[self.evidence()], root=self.project)
        fresh = self.record(request_id="event-2")["issue"]
        self.assertEqual(fresh["occurrences"], 1)
        self.assertEqual(fresh["status"], "open")
        self.assertEqual(fresh["delivery"]["state"], "pending")
        with self.assertRaisesRegex(issues.IssueError, "stale_issue_occurrence"):
            self.disposition(fresh, occurrence_id=row["occurrence_id"], request_id="late-review", state="reviewed", assessment="agent_supported", evidence=[self.evidence()], root=self.project)
        with self.assertRaisesRegex(issues.IssueError, "stale_issue_occurrence"):
            issues.record_delivery(self.home, target=self.target, issue_id=fresh["id"], request_id="late-send",
                occurrence_id=row["occurrence_id"], state="accepted")
        self.assertEqual(self.query()["unresolved"], 1)

    def test_changed_or_wrong_evidence_never_closes(self):
        row = self.record()["issue"]
        ref = self.evidence()
        (self.project / "result.json").write_text('{"preserved":false}', encoding="utf-8")
        with self.assertRaisesRegex(issues.IssueError, "evidence_changed"):
            self.disposition(row, state="reviewed", assessment="agent_supported", evidence=[ref], root=self.project)
        self.assertEqual(self.query()["unresolved"], 1)
        with self.assertRaisesRegex(issues.IssueError, "evidence_workspace_mismatch"):
            self.disposition(row, state="reviewed", assessment="agent_supported", evidence=[ref], root=self.root)

    def test_source_drift_before_publication_is_retained_as_unresolved(self):
        row = self.record()["issue"]
        ref = self.evidence()
        original = issues._current
        def changed(*args):
            (self.project / "result.json").write_text('changed', encoding="utf-8")
            return original(*args)
        with mock.patch.object(issues, "_current", side_effect=changed), self.assertRaisesRegex(issues.IssueError, "evidence_changed_during_review"):
            self.disposition(row, state="reviewed", assessment="agent_supported", evidence=[ref], root=self.project)
        self.assertEqual(self.query()["unresolved"], 1)
        self.assertEqual(len(self.db_rows()["history"]), 1)

    def test_review_is_historical_until_current_source_readback(self):
        row = self.record()["issue"]
        self.disposition(row, state="reviewed", assessment="agent_supported", evidence=[self.evidence()], root=self.project)
        self.assertEqual(issues.closeout(self.query())["status"], "agent_assessed")
        self.assertEqual(issues.closeout(self.query(root=None))["status"], "unverified")
        (self.project / "result.json").write_text('{"preserved":false}', encoding="utf-8")
        view = self.query()
        self.assertEqual(view["reviews"][0]["validity"], "stale")
        self.assertEqual(view["issues"][0]["status"], "closed")  # Historical record remains immutable.
        self.assertEqual(issues.closeout(view)["status"], "incomplete")

    def test_recurrence_during_closeout_read_invalidates_snapshot(self):
        import requirement_evidence
        row = self.record()["issue"]
        self.disposition(row, state="reviewed", assessment="agent_supported", evidence=[self.evidence()], root=self.project)
        original = requirement_evidence.read_bytes
        def recur(*args, **kwargs):
            data = original(*args, **kwargs)
            self.record(request_id="new-occurrence")
            return data
        with mock.patch.object(requirement_evidence, "read_bytes", side_effect=recur):
            self.assertEqual(self.query()["status"], "unavailable")
        self.assertEqual(self.query()["unresolved"], 1)

    def test_transaction_failure_rolls_back_fact_projection_and_history(self):
        self.record()
        before = self.db_rows()
        with sqlite3.connect(self.home / "life/problems/ledger.sqlite3") as conn:
            conn.execute("CREATE TRIGGER fail_history BEFORE INSERT ON history BEGIN SELECT RAISE(ABORT, 'injected'); END")
        with self.assertRaisesRegex(issues.IssueError, "issue_store_unavailable"):
            self.record(request_id="event-2")
        self.assertEqual(self.db_rows(), before)
        with sqlite3.connect(self.home / "life/problems/ledger.sqlite3") as conn:
            conn.execute("DROP TRIGGER fail_history")
        self.assertEqual(self.record(request_id="event-2")["issue"]["occurrences"], 1)
        self.assertEqual(self.query()["unresolved"], 2)

    def test_invalid_projection_and_budget_are_observation_gaps(self):
        row = self.record()["issue"]
        self.assertEqual(self.query(deadline=time.monotonic()-1)["status"], "unavailable")
        with sqlite3.connect(self.home / "life/problems/ledger.sqlite3") as conn:
            conn.execute("UPDATE problems SET row='{}' WHERE id=?", (row["id"],))
        self.assertEqual(self.query()["status"], "unavailable")
        # Corrupt unrelated history is not a veto on recording new facts.
        self.record(request_id="event-2")
        self.assertEqual(self.query(open_only=True)["status"], "unavailable")

    def test_missing_projection_cannot_be_reported_as_empty_success(self):
        row = self.record()["issue"]
        with sqlite3.connect(self.home / "life/problems/ledger.sqlite3") as conn:
            conn.execute("DELETE FROM problems WHERE id=?", (row["id"],))
        self.assertEqual(self.query()["status"], "unavailable")
        self.assertEqual(self.query(open_only=True)["status"], "unavailable")

    def test_same_invariant_different_calls_are_not_coalesced_or_closed_together(self):
        first = self.record(subject_sha256="d"*64)["issue"]
        second = self.record(request_id="event-2", subject_sha256="d"*64)["issue"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["family_id"], second["family_id"])
        self.disposition(second, state="reviewed", assessment="agent_supported", evidence=[self.evidence()], root=self.project)
        self.assertEqual(self.query()["unresolved"], 1)
        self.assertEqual(self.query(open_only=True)["issues"], [first])

    def test_pending_filter_does_not_hide_later_open_item_or_invalid_closed_row(self):
        rows = [self.record(request_id="event-"+str(n))["issue"] for n in range(8)]
        rows.sort(key=lambda row: row["id"])
        for i, row in enumerate(rows[:-1]):
            self.disposition(row, request_id="close-"+str(i), state="reviewed", assessment="agent_supported", evidence=[self.evidence()], root=self.project)
        view = self.query(open_only=True, limit=1)
        self.assertEqual([r["id"] for r in view["issues"]], [rows[-1]["id"]])
        self.assertEqual(view["coverage"], "complete")
        with sqlite3.connect(self.home / "life/problems/ledger.sqlite3") as conn:
            conn.execute("UPDATE problems SET row=? WHERE id=?", (json.dumps({"status":"closed"}), rows[0]["id"]))
        self.assertEqual(self.query(open_only=True)["status"], "unavailable")

    def test_rehashed_receipt_with_wrong_source_cannot_replay(self):
        receipt = self.record()
        with sqlite3.connect(self.home / "life/problems/ledger.sqlite3") as conn:
            event = json.loads(conn.execute("SELECT row FROM processed WHERE id=?", (receipt["event_id"],)).fetchone()[0])
            event["receipt"]["event_id"] = "another-event"
            event["receipt_sha256"] = issues.digest(event["receipt"])
            conn.execute("UPDATE processed SET row=? WHERE id=?", (json.dumps(event), receipt["event_id"]))
        with self.assertRaisesRegex(issues.IssueError, "issue_receipt_invalid"):
            self.record()

    def test_query_limit_unknown_recipient_and_session_scope_do_not_prove_completion(self):
        self.record(invariant="first")
        self.record(invariant="second", request_id="event-2")
        self.assertEqual(self.query(limit=1)["coverage"], "partial")
        session = self.target_for(task_id="", task_version="")
        self.record(target=session, request_id="session-event")
        view = self.query(target=session)
        self.assertEqual(view["scope"], "session_only_not_task_completion")
        self.assertEqual(issues.closeout(view)["task_completion"], "not_inferred")

    def test_redaction_and_symlink_no_capture_of_private_configuration(self):
        row = self.record(summary='Failed at /Us' 'ers/private/secret/config.toml api' '_key=private-value')["issue"]
        encoded = json.dumps(self.db_rows())
        self.assertNotIn('/Us' 'ers/private', encoded)
        self.assertNotIn("private-value", encoded)
        self.assertIn("<private-path>", row["summary"])
        self.home.rename(self.root / "real-home")
        self.home.symlink_to(self.root / "real-home", target_is_directory=True)
        self.assertEqual(self.query()["status"], "unavailable")
        with self.assertRaisesRegex(issues.IssueError, "unsafe_problem_store"):
            self.record(request_id="new")

    def test_legacy_life_verifier_cannot_close_task_issue_by_exit_zero(self):
        import life_health
        row = self.record()["issue"]
        fake_git = lambda *args, **kwargs: type("R", (), {"returncode": 0, "stdout": "a"*40 if "HEAD" in args[0] else ""})()
        with mock.patch.object(life_health, "aggregate", return_value={"observer_status":"observed"}), mock.patch.object(life_health.subprocess, "run", side_effect=fake_git):
            with self.assertRaisesRegex(ValueError, "scoped outcome review"):
                life_health.verify_problem(self.home, row["id"], command=["true"], repair_commit="a"*40, source_root=self.project)
        self.assertEqual(self.query()["unresolved"], 1)


class EntryTests(IssueFixture):
    """Run only entry tests here; core tests above are not counted twice."""
    def run_cli(self, action, operation, payload):
        return subprocess.run([sys.executable, "-B", "-S", str(ROOT / "scripts/kb/engineering_entry.py"),
            action, operation, "--root", str(self.project), "--input-json", json.dumps(payload)],
            env={**os.environ, "SULDE_KB_HOME": str(self.home)}, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=5)

    def test_actual_cli_record_query_closeout_and_wrong_workspace(self):
        result = self.run_cli("record", "issue", {"target": self.target, "request_id": "native-1",
            "kind": "outcome_violation", "invariant": "config-preserved", "summary": "Missing user policy"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        row = json.loads(result.stdout)["payload"]["issue"]
        result = self.run_cli("query", "closeout", {"issues": {"target": self.target}})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["payload"]["status"], "incomplete")
        self.assertEqual(json.loads(self.run_cli("query", "issues", {"target": self.target}).stdout)["payload"]["issues"][0], row)
        wrong = {**self.target, "workspace_key": "f"*64}
        result = self.run_cli("query", "issues", {"target": wrong})
        self.assertEqual(result.returncode, 2)
        self.assertFalse(json.loads(result.stdout)["business_authority"])

    def test_real_mcp_record_and_query_share_durable_cli_results(self):
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"}]
        for index, action, operation, params in (
            (2, "record", "issue", {"target": self.target, "request_id": "mcp-1", "kind": "execution_failure",
                                    "invariant": "consumer-result", "summary": "Consumer output missing"}),
            (3, "query", "issues", {"target": self.target}),
            (4, "query", "closeout", {"issues": {"target": self.target}})):
            requests.append({"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
                "name": "engineering_" + action, "arguments": {"operation": operation, "root": str(self.project), "parameters": params}}})
        result = subprocess.run([sys.executable, "-B", "-S", str(ROOT / "tools/kb-mcp/server.py")],
            input="".join(json.dumps(r) + "\n" for r in requests), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=10,
            env={**os.environ, "SULDE_KB_HOME": str(self.home), "SULDE_HOME": str(self.root / "sulde"),
                 "SULDE_MCP_OBSERVE_INITIALIZE": "0", "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.project)])})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        payloads = {r["id"]: json.loads(r["result"]["content"][0]["text"])["payload"] for r in replies if r["id"] > 1}
        self.assertEqual(payloads[3]["issues"][0], payloads[2]["issue"])
        self.assertEqual(payloads[4]["status"], "incomplete")
        self.assertEqual(self.query()["issues"][0], payloads[2]["issue"])


class ScopeCloseoutTests(unittest.TestCase):
    def test_green_clause_with_runtime_issue_is_not_complete_and_wrong_task_rejected(self):
        from tests import test_engineering_phase2 as fixture
        project = fixture.Project()
        project.setUp()
        self.addCleanup(project.doCleanups)
        self.assertEqual(project.produce()[0], 0)
        target = issues.make_target(adapter=project.binding["adapter"], workspace_key=workspace_key(project.root),
            session_id="session", task_id=project.binding["task_id"], task_version=project.binding["task_version"])
        home = project.root / "kb"
        params = {"binding": project.binding, "definition": project.definition}
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(home)}):
            normal = engineering_entry.evaluate("query", "closeout", params, root=project.root, budget=fixture.budget())
            self.assertEqual(normal["payload"]["status"], "complete")
            issues.record_issue(home, target=target, request_id="operation", kind="outcome_violation",
                                invariant="requested-output", summary="Tests passed but output is missing")
            current = engineering_entry.evaluate("query", "closeout", {**params, "issue_target": target},
                root=project.root, budget=fixture.budget())["payload"]
            self.assertEqual(current["status"], "incomplete")
            self.assertEqual(current["without_issue_assessment"], "complete")
            self.assertEqual(current["runtime_issues"]["unresolved"], 1)
            wrong = {**target, "task_key": "e"*64}
            result = engineering_entry.safe_evaluate("query", "closeout", {**params, "issue_target": wrong},
                root=project.root, budget=fixture.budget())
            self.assertEqual(result["status"], "unavailable")
            self.assertFalse(result["business_authority"])


if __name__ == "__main__":
    unittest.main()
