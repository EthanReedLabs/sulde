"""Same host facts across observer sources, using real isolated LIFE storage."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get("SULDE_TEST_SOURCE", ROOT))
sys.path[:0] = [str(SOURCE / "scripts/kb"), str(ROOT / "tests")]
import test_codex_tool_results as fixture
import codex_tool_results
import task_issues
delivery = fixture.delivery


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LegacyProducer:
    """Old issue-request format over an audited host envelope, not host proof."""
    def __init__(self, source_version="legacy-producer-v1"):
        self.source_version = source_version

    def prepare(self, event, payload, **kwargs):
        class Core:
            def __getattr__(self, name):
                return getattr(task_issues, name)

            def record_tool_failure(self, home, *, target, event, call, signal,
                                    summary, source_version, evidence=(), turn=None, deadline=None):
                request = "tool-" + delivery._digest([target, event, call, signal, source_version])
                # Legacy native envelopes used a different digest than the fact.
                refs = [{**ref, "sha256": "1" * 64} for ref in evidence]
                return task_issues.record_issue(home, target=target, request_id=request,
                    kind="execution_failure", invariant="tool_result_reported_failure",
                    summary=summary, evidence=refs, source_version=source_version, deadline=deadline)

        with patch.object(delivery, "_source_version", return_value=self.source_version):
            return delivery.prepare(event, payload, core=Core(), **kwargs)

    finish = staticmethod(delivery.finish)


class ObservationIdentityTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.CodexToolResultTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.legacy = LegacyProducer()
        self.old_decoder = codex_tool_results

    def version(self, module, name):
        path = self.f.root / (name + ".py")
        path.write_bytes(Path(module.__file__).read_bytes() + b"\n# source-only version change\n")
        return load(name, path)

    def prepare(self, producer=delivery, decoder=codex_tool_results, *, payload=None, event="PreToolUse"):
        with patch.dict(sys.modules, {"codex_tool_results": decoder}), redirect_stderr(io.StringIO()):
            return producer.prepare(event, payload or self.f.payload, home=self.f.home)

    def db(self):
        with sqlite3.connect(self.f.home / "life/problems/ledger.sqlite3") as conn:
            return {table:conn.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()
                    for table in ("processed", "problems", "history")}

    def seed_legacy(self, state="accepted"):
        self.f.write((7,))
        result = self.prepare(self.legacy, self.old_decoder)
        if state == "accepted":
            self.legacy.finish(result)
        elif state == "unknown":
            self.legacy.finish(result, send_failed=True)
        elif state == "received":
            row = self.f.issues()[0]
            task_issues.record_delivery(self.f.home, target=row["target"], issue_id=row["id"],
                request_id="receiver", occurrence_id=row["occurrence_id"], state="received")
        return self.f.issues()[0]

    def test_same_source_normal_control(self):
        self.f.write((7,))
        self.assertEqual(self.f.rows[0]["payload"]["cli_version"], fixture.AUDITED_ROLLOUT_VERSION)
        delivery.finish(self.prepare())
        self.assertEqual(self.prepare()["context"], "")
        self.assertEqual(len(self.f.issues()), 1)

    def test_old_host_version_does_not_rewrite_or_redeliver_an_accepted_fact(self):
        self.f.write((7,))
        delivery.finish(self.prepare())
        before = self.db()
        self.f.rows[0]["payload"]["cli_version"] = fixture.CAPTURED_ROLLOUT_VERSION
        self.f.save()
        result = self.prepare()
        self.assertEqual(result["context"], "")
        self.assertEqual(result["native_result_coverage"], "unconfirmed")
        self.assertEqual(self.db(), before)

    def test_producer_version_change_does_not_create_or_resend(self):
        self.f.write((7,))
        delivery.finish(self.prepare())
        original = self.f.issues()[0]
        before = self.db()
        result = self.prepare(self.version(delivery, "identity_new_producer"))
        self.assertEqual(self.f.issues(), [original])
        self.assertEqual(result["context"], "")
        self.assertEqual(self.db(), before)

    def test_decoder_version_change_does_not_create_or_resend(self):
        self.f.write((7,))
        delivery.finish(self.prepare())
        original = self.f.issues()[0]
        result = self.prepare(decoder=self.version(codex_tool_results, "identity_new_decoder"))
        self.assertEqual(self.f.issues(), [original])
        self.assertEqual(result["context"], "")

    def test_legacy_accepted_link_preserves_all_original_facts(self):
        original = self.seed_legacy()
        before = self.db()
        result = self.prepare()
        after = self.db()
        self.assertEqual(self.f.issues(), [original])
        self.assertEqual(result["context"], "")
        self.assertEqual(after["problems"], before["problems"])
        self.assertEqual(after["history"], before["history"])
        self.assertEqual(dict(before["processed"]), {k:v for k,v in after["processed"] if k in dict(before["processed"])})
        self.assertEqual(len(after["processed"]), len(before["processed"]) + 1)
        self.prepare(self.version(delivery, "identity_third_producer"))
        self.assertEqual(self.db(), after)

    def test_legacy_pending_can_deliver_original_occurrence(self):
        original = self.seed_legacy("pending")
        result = self.prepare()
        self.assertIn(original["id"], result["context"])
        self.assertEqual(len(self.f.issues()), 1)
        delivery.finish(result)
        row = self.f.issues()[0]
        self.assertEqual((row["id"], row["occurrence_id"], row["source_version"]),
                         (original["id"], original["occurrence_id"], original["source_version"]))
        self.assertEqual(row["delivery"]["state"], "accepted")
        self.assertEqual(row["status"], "open")

    def test_legacy_unknown_is_not_automatically_resent(self):
        original = self.seed_legacy("unknown")
        result = self.prepare()
        self.assertEqual(result["context"], "")
        self.assertEqual(self.f.issues(), [original])

    def test_legacy_received_is_not_automatically_resent(self):
        original = self.seed_legacy("received")
        self.assertEqual(self.prepare()["context"], "")
        self.assertEqual(self.f.issues(), [original])

    def test_closed_legacy_review_is_not_reopened_or_promoted_to_verification(self):
        original = self.seed_legacy()
        proof = self.f.workspace / "review.txt"
        proof.write_text("checked expected outcome", encoding="utf-8")
        task_issues.record_disposition(self.f.home, target=original["target"], issue_id=original["id"],
            occurrence_id=original["occurrence_id"], request_id="review", state="reviewed",
            assessment="agent_supported", summary="checked result", root=self.f.workspace,
            evidence=[{"kind":"readback", "path":proof.name,
                       "sha256":hashlib.sha256(proof.read_bytes()).hexdigest()}])
        reviewed = self.f.issues()[0]
        before = self.db()
        self.assertEqual(self.prepare()["context"], "")
        self.assertEqual(self.f.issues(), [reviewed])
        self.assertEqual(self.db()["history"], before["history"])
        self.assertEqual(reviewed["status"], "closed")
        self.assertFalse(reviewed["independently_verified"])

    def test_generic_record_issue_content_conflicts_are_unchanged(self):
        target = delivery.target_from_payload(self.f.payload)
        supplied = dict(target=target, request_id="generic", kind="execution_failure",
                        invariant="tool_result_reported_failure", summary="same fact")
        task_issues.record_issue(self.f.home, source_version="first", **supplied)
        with self.assertRaisesRegex(ValueError, "request_content_conflict"):
            task_issues.record_issue(self.f.home, source_version="second", **supplied)

    def direct(self, **changes):
        return {**self.f.payload, "call_id": "direct-call", "tool_response": {"exit_code": 7}, **changes}

    def core_observe(self, payload):
        return task_issues.record_tool_failure(self.f.home, target=delivery.target_from_payload(payload),
            event="PostToolUse", call=payload["call_id"], turn=payload.get("turn_id"),
            signal=delivery.failure_signal("PostToolUse", payload),
            summary=delivery._failure_text(delivery.failure_signal("PostToolUse", payload)),
            source_version=delivery._source_version())

    def test_structured_callback_version_change_preserves_first_source(self):
        payload = self.direct(turn_id=None)
        first = self.prepare(payload=payload, event="PostToolUse")
        delivery.finish(first)
        original = self.f.issues()[0]
        changed = self.version(delivery, "structured_changed")
        self.assertEqual(self.prepare(changed, payload=payload, event="PostToolUse")["context"], "")
        self.assertEqual(self.f.issues(), [original])

    def test_new_calls_turns_and_signals_are_not_merged(self):
        first = self.direct(turn_id="turn-a")
        self.core_observe(first)
        for changed in ({"call_id":"another-call"}, {"turn_id":"turn-b"},
                        {"tool_response":{"exit_code":9}}):
            with self.subTest(changed=changed):
                self.assertEqual(self.core_observe({**first, **changed})["status"], "recorded")
        self.assertEqual(len(self.f.issues()), 4)

    def test_other_recipient_scopes_are_not_merged(self):
        original = self.direct()
        delivery.finish(self.prepare(payload=original, event="PostToolUse"))
        for changed in ({"session_id":"other-session"}, {"client":"claude"},
                        {"task_id":"task", "task_version":"v1"},
                        {"task_id":"task", "task_version":"v2"}):
            with self.subTest(changed=changed):
                payload = {**original, **changed}
                self.assertIn("退出码 7", self.prepare(payload=payload, event="PostToolUse")["context"])
                target = delivery.target_from_payload(payload)
                self.assertEqual(len(task_issues.query_issues(self.f.home, target=target)["issues"]), 1)

    def test_alias_cannot_redirect_to_another_valid_call(self):
        payload = self.direct(turn_id=None)
        self.legacy.finish(self.prepare(self.legacy, payload=payload, event="PostToolUse"))
        self.prepare(payload=payload, event="PostToolUse")
        self.prepare(self.legacy, payload={**payload, "call_id":"other-call"}, event="PostToolUse")
        with sqlite3.connect(self.f.home / "life/problems/ledger.sqlite3") as conn:
            key, raw = conn.execute("SELECT id,row FROM processed WHERE id LIKE 'tio-%'").fetchone()
            link = json.loads(raw)
            other = next(json.loads(r) for r, in conn.execute("SELECT row FROM processed WHERE id LIKE 'tie-%-issue-%'")
                         if json.loads(r)["event_id"] != link["occurrence_id"])
            link.update(issue_id=other["receipt"]["issue"]["id"], occurrence_id=other["event_id"],
                        source_event_sha256=task_issues.digest(other))
            link["sha256"] = task_issues.digest({k:v for k,v in link.items() if k != "sha256"})
            conn.execute("UPDATE processed SET row=? WHERE id=?", (json.dumps(link), key))
        before = self.db()
        with self.assertRaises(task_issues.IssueError):
            self.core_observe(payload)
        self.assertEqual(self.db(), before)

    def test_valid_event_at_the_wrong_database_key_is_not_replayed(self):
        first = self.core_observe(self.direct())
        second = self.core_observe(self.direct(call_id="other-call"))
        with sqlite3.connect(self.f.home / "life/problems/ledger.sqlite3") as conn:
            raw = conn.execute("SELECT row FROM processed WHERE id=?", (second["event_id"],)).fetchone()[0]
            conn.execute("UPDATE processed SET row=? WHERE id=?", (raw, first["event_id"]))
        before = self.db()
        with self.assertRaises(task_issues.IssueError):
            self.core_observe(self.direct())
        self.assertEqual(self.db(), before)

    def test_ambiguous_legacy_records_are_not_merged_or_rewritten(self):
        self.seed_legacy()
        other = LegacyProducer("legacy-producer-v2")
        other.finish(self.prepare(other, self.old_decoder))
        before = self.db()
        result = self.prepare()
        self.assertEqual(result["status"], "not_required")
        self.assertEqual(result["children"][0]["status"], "unavailable")
        self.assertIn("记录未确认", result["context"])
        self.assertEqual(self.db(), before)

    def test_sixty_four_scan_limit_and_point_replay(self):
        target = delivery.target_from_payload(self.f.payload)
        for i in range(64):
            task_issues.record_issue(self.f.home, target=target, request_id="noise-"+str(i),
                kind="verification_gap", invariant="other", summary="unrelated")
        result = self.core_observe(self.direct())
        self.assertEqual(result["status"], "recorded")
        before = self.db()
        self.assertEqual(self.core_observe(self.direct())["status"], "replayed")
        self.assertEqual(self.db(), before)
        self.assertEqual(self.core_observe(self.direct(call_id="new-call"))["status"], "recorded")

    def test_initial_legacy_coverage_above_limit_remains_unconfirmed(self):
        target = delivery.target_from_payload(self.f.payload)
        for i in range(65):
            task_issues.record_issue(self.f.home, target=target, request_id="noise-"+str(i),
                kind="verification_gap", invariant="other", summary="unrelated")
        before = self.db()
        with self.assertRaisesRegex(task_issues.IssueError, "coverage_partial"):
            self.core_observe(self.direct(call_id="unconfirmed-new-call"))
        self.assertEqual(self.db(), before)

    def test_concurrent_versions_create_one_occurrence(self):
        payload = self.direct()
        changed = self.version(delivery, "concurrent_producer")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda m:m.prepare("PostToolUse", payload, home=self.f.home),
                                    [delivery, changed, delivery, changed]))
        self.assertEqual(len(self.f.issues()), 1)
        for result in results:
            delivery.finish(result)
        self.assertEqual(self.prepare(changed, payload=payload, event="PostToolUse")["context"], "")

    def test_invalid_link_keeps_history_and_never_creates_replacement_issue(self):
        self.seed_legacy()
        self.prepare()
        with sqlite3.connect(self.f.home / "life/problems/ledger.sqlite3") as conn:
            key, valid = conn.execute("SELECT id,row FROM processed WHERE id LIKE 'tio-%'").fetchone()
        for raw in ("[]", "null", "{}", "x" * (task_issues.MAX_ROW + 1)):
            with self.subTest(raw=raw[:20]):
                with sqlite3.connect(self.f.home / "life/problems/ledger.sqlite3") as conn:
                    conn.execute("UPDATE processed SET row=? WHERE id=?", (raw,key))
                before = self.db()
                result = self.prepare()
                self.assertEqual(result["children"][0]["status"], "unavailable")
                self.assertEqual(self.db(), before)
        with sqlite3.connect(self.f.home / "life/problems/ledger.sqlite3") as conn:
            conn.execute("UPDATE processed SET row=? WHERE id=?", (valid,key))

    def test_projection_damage_is_not_hidden_by_stable_replay(self):
        result = self.core_observe(self.direct())
        with sqlite3.connect(self.f.home / "life/problems/ledger.sqlite3") as conn:
            conn.execute("UPDATE problems SET row='{}' WHERE id=?", (result["issue"]["id"],))
        before = self.db()
        with self.assertRaises(task_issues.IssueError):
            self.core_observe(self.direct())
        self.assertEqual(self.db(), before)

    def test_legacy_without_turn_evidence_is_not_assumed_to_match_new_turn(self):
        payload = self.direct(turn_id="old-turn")
        self.prepare(self.legacy, payload=payload, event="PostToolUse")
        before = self.db()
        result = self.prepare(payload={**payload,"turn_id":"new-turn"}, event="PostToolUse")
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.db(), before)

    def test_cached_legacy_source_can_match_a_later_record_from_that_source(self):
        payload = self.direct(turn_id=None)
        self.prepare(self.legacy, payload=payload, event="PostToolUse")
        self.core_observe(self.direct(call_id="new-protocol-call"))
        late = self.direct(call_id="late-old-source-call", turn_id=None)
        self.legacy.finish(self.prepare(self.legacy, payload=late, event="PostToolUse"))
        before = self.db()
        self.assertEqual(self.prepare(payload=late, event="PostToolUse")["context"], "")
        self.assertEqual(len(self.db()["problems"]), len(before["problems"]))

    def test_corrupt_source_directory_cannot_be_treated_as_empty(self):
        payload = self.direct()
        self.prepare(self.legacy, payload=payload, event="PostToolUse")
        self.core_observe(self.direct(call_id="new-protocol-call"))
        with sqlite3.connect(self.f.home / "life/problems/ledger.sqlite3") as conn:
            key, raw = conn.execute("SELECT id,row FROM processed WHERE id LIKE 'tiv-%'").fetchone()
            cache = json.loads(raw)
            cache["versions"] = []
            cache["sha256"] = task_issues.digest({k:v for k,v in cache.items() if k != "sha256"})
            conn.execute("UPDATE processed SET row=? WHERE id=?", (json.dumps(cache),key))
        before = self.db()
        with self.assertRaises(task_issues.IssueError):
            self.core_observe(self.direct(call_id="must-not-create"))
        self.assertEqual(self.db(), before)


if __name__ == "__main__":
    unittest.main()
