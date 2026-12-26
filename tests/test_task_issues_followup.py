"""Effective issue selection and bounded readback; real store and CLI boundaries."""
import hashlib
import json
import sqlite3
import time
import unittest

from tests import test_task_issues as fixtures
import task_issues as issues


class QueryFollowupTests(fixtures.IssueFixture):
    def notification(self, name="execution"):
        return {"boundary_key": hashlib.sha256(name.encode()).hexdigest(),
                "transport_scope": "runtime_stdout"}

    def close(self, row, index=0):
        return self.disposition(row, request_id="close-"+str(index), state="reviewed",
            assessment="agent_supported", evidence=[self.evidence()], root=self.project)

    def send(self, row, *, state="accepted", name="execution", request_id="send-1"):
        return issues.record_delivery(self.home, target=self.target, issue_id=row["id"],
            occurrence_id=row["occurrence_id"], request_id=request_id, state=state,
            **self.notification(name))

    def test_effective_pending_rechecks_closed_source_without_changing_history(self):
        row = self.record()["issue"]
        self.close(row)
        # Valid paired normal: current evidence excludes the reviewed issue.
        self.assertEqual(self.query(open_only=True)["issues"], [])
        before = self.db_rows()
        (self.project / "result.json").write_text('{"preserved":false}', encoding="utf-8")
        view = self.query(open_only=True)
        self.assertEqual([r["id"] for r in view["issues"]], [row["id"]])
        self.assertEqual(view["issues"][0]["status"], "closed")
        self.assertEqual(view["reviews"][0]["validity"], "stale")
        self.assertEqual(view["unresolved"], 1)
        self.assertEqual(self.db_rows(), before)
        self.assertEqual(issues.closeout(view)["status"], "incomplete")

    def test_no_root_keeps_closed_assessment_unverified_and_pending(self):
        row = self.record()["issue"]
        self.close(row)
        self.assertEqual(self.query(open_only=True)["issues"], [])
        view = self.query(open_only=True, root=None)
        self.assertEqual([r["id"] for r in view["issues"]], [row["id"]])
        self.assertEqual(view["unverified"], 1)
        self.assertEqual(issues.closeout(view)["status"], "unverified")

    def test_all_35_occurrences_can_be_paged_without_terminal_page_claiming_complete(self):
        expected = {self.record(request_id="event-"+str(i))["issue"]["id"] for i in range(35)}
        first = self.query(limit=32, deadline=time.monotonic()+2)
        self.assertEqual(first["coverage"], "partial")
        self.assertTrue(first["next_cursor"])
        rows = list(first["issues"])
        cursor = first["next_cursor"]
        while cursor:
            page = self.query(limit=32, cursor=cursor, deadline=time.monotonic()+2)
            self.assertEqual(page["status"], "observed")
            self.assertEqual(page["coverage"], "partial")
            rows.extend(page["issues"])
            cursor = page["next_cursor"]
        self.assertEqual(page["page_coverage"], "complete")
        self.assertEqual({r["id"] for r in rows}, expected)
        self.assertEqual(len(rows), 35)
        self.assertEqual(issues.closeout(page)["status"], "incomplete")
        # A pagination token is not portable to another recipient or filter.
        with self.assertRaises(issues.IssueError):
            self.query(target=self.target_for(session_id="different"), cursor=first["next_cursor"])
        with self.assertRaises(issues.IssueError):
            self.query(open_only=True, cursor=first["next_cursor"])
        with self.assertRaises(issues.IssueError):
            self.query(root=None, cursor=first["next_cursor"])

    def test_last_page_of_current_assessments_is_not_whole_task_closeout(self):
        for i in range(2):
            self.close(self.record(request_id="reviewed-"+str(i))["issue"], i)
        first = self.query(limit=1)
        last = self.query(limit=1, cursor=first["next_cursor"])
        self.assertEqual(last["unresolved"], 0)
        self.assertEqual(last["page_coverage"], "complete")
        self.assertEqual(last["coverage"], "partial")
        self.assertEqual(issues.closeout(last)["status"], "unverified")
        self.assertEqual(issues.compose_closeout({"status":"complete"},last)["status"], "unverified")

    def test_notification_suppression_precedes_limit(self):
        rows = [self.record(request_id="event-"+str(i))["issue"] for i in range(4)]
        rows.sort(key=lambda r: r["occurrence_id"])
        self.assertEqual(len(self.query(open_only=True, limit=3)["issues"]), 3)
        for i, state in enumerate(("accepted", "received", "unknown")):
            self.send(rows[i], state=state, request_id="send-"+str(i))
        view = self.query(open_only=True, limit=3, notification=self.notification())
        self.assertEqual([r["id"] for r in view["issues"]], [rows[-1]["id"]])
        # Pull remains complete; suppressing delivery never resolves an issue.
        self.assertEqual(self.query()["unresolved"], 4)
        self.assertEqual(view["selection"], "notification")
        self.assertEqual(issues.closeout(view)["status"], "incomplete")

    def test_boundary_receipt_survives_new_boundary_and_is_exact_readonly(self):
        row = self.record()["issue"]
        self.send(row, name="execution", request_id="send-exec")
        self.send(row, name="Stop", request_id="send-stop")
        before = self.db_rows()
        result = issues.lookup_delivery(self.home, target=self.target, issue_id=row["id"],
            occurrence_id=row["occurrence_id"], **self.notification())
        self.assertEqual(result["status"], "observed")
        self.assertEqual(result["delivery"]["state"], "accepted")
        self.assertEqual(self.query(open_only=True, notification=self.notification())["issues"], [])
        self.assertEqual(len(self.query(open_only=True, notification=self.notification("UserPromptSubmit"))["issues"]), 1)
        self.assertEqual(self.db_rows(), before)
        result = issues.lookup_delivery(self.home, target=self.target, issue_id=row["id"],
            occurrence_id=row["occurrence_id"], boundary_key=self.notification()["boundary_key"],
            transport_scope="managed_stdin")
        self.assertEqual(result["status"], "unobserved")
        replay = self.send(row, name="execution", request_id="send-exec")
        self.assertEqual(replay["status"], "replayed")
        with self.assertRaises(issues.IssueError):
            self.send(row, name="execution", request_id="other-attempt")

    def test_missing_boundary_store_stays_missing_and_unbound_lookup_rejected(self):
        phantom = self.record()["issue"]
        absent = self.root / "not-created"
        result = issues.lookup_delivery(absent, target=self.target, issue_id=phantom["id"],
            occurrence_id=phantom["occurrence_id"], **self.notification())
        self.assertEqual(result["status"], "unobserved")
        self.assertFalse(absent.exists())
        with self.assertRaises(issues.IssueError):
            issues.lookup_delivery(absent, target=self.target_for(session_id="other"),
                issue_id=phantom["id"], occurrence_id=phantom["occurrence_id"], **self.notification())

    def test_bounded_scan_resumes_past_suppressed_history(self):
        rows = [self.record(request_id="many-"+str(i))["issue"] for i in range(70)]
        rows.sort(key=lambda r: r["occurrence_id"])
        for i, row in enumerate(rows[:-1]):
            self.send(row, request_id="send-"+str(i))
        first = self.query(open_only=True, limit=3, notification=self.notification(), deadline=time.monotonic()+2)
        self.assertEqual(first["issues"], [])
        self.assertEqual(first["coverage"], "partial")
        self.assertTrue(first["next_cursor"])
        self.assertLessEqual(first["scanned"], issues.MAX_SCAN)
        last = self.query(open_only=True, limit=3, notification=self.notification(), cursor=first["next_cursor"], deadline=time.monotonic()+2)
        self.assertEqual([r["id"] for r in last["issues"]], [rows[-1]["id"]])
        self.assertIsNone(last["next_cursor"])
        self.assertEqual(last["coverage"], "partial")

    def test_corrupt_boundary_receipt_is_not_empty_or_retransmit_permission(self):
        row = self.record()["issue"]
        sent = self.send(row)
        with sqlite3.connect(self.home / "life/problems/ledger.sqlite3") as conn:
            conn.execute("UPDATE processed SET row='{}' WHERE id=?", (sent["event_id"],))
        result = issues.lookup_delivery(self.home, target=self.target, issue_id=row["id"],
            occurrence_id=row["occurrence_id"], **self.notification())
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.query(open_only=True, notification=self.notification())["status"], "unavailable")


class QueryFollowupEntryTests(fixtures.IssueFixture):
    run_cli = fixtures.EntryTests.run_cli

    def test_actual_cli_exposes_pagination_and_effective_pending(self):
        for i in range(4):
            self.record(request_id="entry-"+str(i))
        first = self.run_cli("query", "issues", {"target":self.target,"limit":2})
        self.assertEqual(first.returncode, 0, first.stdout+first.stderr)
        payload = json.loads(first.stdout)["payload"]
        second = self.run_cli("query", "issues", {"target":self.target,"limit":2,"cursor":payload["next_cursor"]})
        self.assertEqual(second.returncode, 0, second.stdout+second.stderr)
        last = json.loads(second.stdout)["payload"]
        self.assertEqual(len(payload["issues"])+len(last["issues"]), 4)
        self.assertEqual(last["coverage"], "partial")


if __name__ == "__main__":
    unittest.main()
