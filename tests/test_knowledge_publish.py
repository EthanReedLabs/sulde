"""Publication protocol and real source qualification; fake provider is protocol only."""
from __future__ import annotations

import copy
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import sys
import runpy
import tempfile
import time
from types import SimpleNamespace
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest import mock

from tests import test_memory_review as qualification_fixtures

DOCUMENT = qualification_fixtures.DOCUMENT

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import knowledge_publish as publication
from memory_review import digest


def load_auto():
    spec = importlib.util.spec_from_file_location("_test_memory_publication_auto", ROOT / "scripts/kb/auto-sediment.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class PublicationProtocolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.payload = {"schema": "sulde-knowledge-import-v1", "documents": [
            {"source_path": "knowledge/tech-docs/a.md", "source_ref": "source:a", "content": "first\n"},
            {"source_path": "knowledge/tech-docs/b.md", "source_ref": "source:b", "content": "second\n"}]}
        self.qualifications = [{"status": "qualified", "qualification_sha256": "a" * 64}]
        self.target = {"backend": "sqlite", "store_id": "test-local", "routing_epoch": 0}
        self.arguments = {"payload": self.payload, "work_binding": {"work_key": "source-input-v1"},
                          "qualifications": self.qualifications, "target": self.target}

    def test_same_input_runs_writer_once_and_replays_only_readback(self):
        writer = mock.Mock()
        observer = mock.Mock(return_value={"status": "complete"})
        first = publication.publish(self.home, **self.arguments, writer=writer, observe=observer)
        second = publication.publish(self.home, **self.arguments, writer=writer, observe=observer)
        self.assertEqual(first["status"], "verified")
        self.assertTrue(second["readback_only"])
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(observer.call_count, 2)

    def test_document_order_and_line_endings_do_not_create_new_operation(self):
        writer = mock.Mock()
        observer = lambda *_: {"status": "complete"}
        first = publication.publish(self.home, **self.arguments, writer=writer, observe=observer)
        self.payload["documents"].reverse()
        for document in self.payload["documents"]:
            document["content"] = document["content"].replace("\n", "\r\n")
        second = publication.publish(self.home, **self.arguments, writer=writer, observe=observer)
        self.assertEqual(first["op_key"], second["op_key"])
        self.assertEqual(writer.call_count, 1)

    def test_unknown_write_is_not_retried_and_has_explicit_readback_recovery(self):
        writer = mock.Mock(side_effect=OSError("private credential must not leak"))
        observer = mock.Mock(return_value={"status": "unknown"})
        first = publication.publish(self.home, **self.arguments, writer=writer, observe=observer)
        self.assertEqual(first["status"], "unknown")
        second = publication.publish(self.home, **self.arguments, writer=writer, observe=observer)
        self.assertEqual(second["status"], "unknown")
        self.assertEqual(writer.call_count, 1)
        recovered = publication.recover(self.home, first["op_key"], target=self.target,
                                        observe=lambda *_: {"status": "complete"})
        self.assertEqual(recovered["status"], "verified")
        self.assertFalse(recovered["knowledge_write_performed"])
        record = next(path for path in (self.home / "sediment-runs").glob("publish-*.json")
                      if not path.name.startswith("publish-work-")).read_text(encoding="utf-8")
        self.assertNotIn("private credential", record)

    def test_commit_response_loss_is_settled_by_independent_readback(self):
        result = publication.publish(self.home, **self.arguments,
            writer=mock.Mock(side_effect=ConnectionError("lost")), observe=lambda *_: {"status": "complete"})
        self.assertEqual(result["status"], "verified")

    def test_process_death_retains_started_operation_without_replaying_writer(self):
        writer = mock.Mock(side_effect=SystemExit(3))
        with self.assertRaises(SystemExit):
            publication.publish(self.home, **self.arguments, writer=writer, observe=lambda *_: {})
        second = publication.publish(self.home, **self.arguments, writer=writer,
                                     observe=lambda *_: {"status": "unknown"})
        self.assertTrue(second["readback_only"])
        self.assertEqual(writer.call_count, 1)

    def test_target_or_payload_tampering_does_not_recover_as_verified(self):
        initial = publication.publish(self.home, **self.arguments, writer=lambda *_: None,
                                      observe=lambda *_: {"status": "unknown"})
        target = {**self.target, "routing_epoch": 1}
        with self.assertRaises(ValueError):
            publication.recover(self.home, initial["op_key"], target=target, observe=lambda *_: {"status": "complete"})
        path = next(path for path in (self.home / "sediment-runs").glob("publish-*.json")
                    if not path.name.startswith("publish-work-"))
        record = json.loads(path.read_text(encoding="utf-8"))
        record["payload"]["documents"][0]["content"] = "tampered"
        path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaises(ValueError):
            publication.recover(self.home, initial["op_key"], target=self.target, observe=lambda *_: {"status": "complete"})

    def test_same_work_changed_draft_never_retries_unknown_as_a_new_operation(self):
        writer = mock.Mock(side_effect=ConnectionError())
        first = publication.publish(self.home, **self.arguments, writer=writer,
                                    observe=lambda *_: {"status": "unknown"})
        self.payload["documents"][0]["content"] += "another model response\n"
        second = publication.publish(self.home, **self.arguments, writer=writer,
                                     observe=lambda *_: {"status": "unknown"})
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(second["op_key"], first["op_key"])
        self.assertIn("readback_existing_work", second["recovery"])

    def test_no_qualified_content_never_reaches_the_writer(self):
        writer = mock.Mock()
        self.arguments["qualifications"] = [{"status": "needs_evidence"}]
        result = publication.publish(self.home, **self.arguments, writer=writer, observe=mock.Mock())
        self.assertEqual(result["status"], "needs_evidence")
        writer.assert_not_called()


class AutoPublicationTests(unittest.TestCase):
    def setUp(self):
        self.evidence = qualification_fixtures.MemoryReviewTests("test_normal_real_consumer_evidence_can_qualify")
        self.evidence.setUp()
        self.addCleanup(self.evidence.doCleanups)
        self.root = self.evidence.root
        self.home = self.root / "kb-home"
        self.home.mkdir()
        self.auto = load_auto()
        self.candidate = self.auto.Candidate(0, "导出变化需要实际消费者核验", evidence={"sources": self.evidence.sources})
        self.decision = {"action": "new", "container": "tech-docs", "target_doc_id": None,
                         "doc_id": "tech-docs/consumer-contract-example", "slug": None,
                         "markdown": DOCUMENT, "reason": "已按真实消费者来源审阅",
                         "review": copy.deepcopy(self.evidence.assessment)}
        self.decision["review"]["candidate_sha256"] = digest(self.auto.candidate_input(self.candidate))
        self.candidate = self.auto.replace(self.candidate, knowledge_base=self.auto.bind_knowledge((0, {}), set()))
        self.run_id = "20261115-010203"
        self.path = self.home / "distill-candidates.md"
        self.path.write_text(f"- {self.candidate.lesson}（待 /sediment 处理）\n", encoding="utf-8")

    def review(self, decision=None, *, publish=True, formal_result=None):
        decision = self.decision if decision is None else decision
        records = [(self.candidate, decision)]
        decision_file = self.auto.decisions_path(self.home, self.run_id)
        if not decision_file.exists():
            self.auto.append_decision(decision_file, self.candidate, decision)
        lines = self.path.read_text(encoding="utf-8").splitlines(keepends=True)
        with mock.patch.object(self.auto, "knowledge_snapshot", return_value=(0, {})), \
             mock.patch.object(self.auto, "formal_publish", return_value=formal_result or {"status": "verified", "op_key": "memory-kb:" + "a" * 64}) as formal, \
             redirect_stdout(io.StringIO()):
            status = self.auto.database_review(self.home, self.run_id, records, lines, self.path,
                                               (0, {}), publish=publish, allowed_roots=[self.root])
        return status, formal

    def test_same_second_and_concurrent_run_ids_are_unique_with_legacy_read_compatibility(self):
        class FrozenClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 11, 15, 1, 2, 3, tzinfo=timezone.utc)
        with mock.patch.object(self.auto, "datetime", FrozenClock):
            sequential = [self.auto.new_run_id(), self.auto.new_run_id()]
            with ThreadPoolExecutor(max_workers=8) as workers:
                concurrent = list(workers.map(lambda _: self.auto.new_run_id(), range(100)))
        values = sequential + concurrent
        self.assertEqual(len(set(value[:15] for value in values)), 1)
        self.assertEqual(len(set(values)), len(values))
        self.assertTrue(all(self.auto.validate_run_id(value) == value for value in values))
        self.assertEqual(self.auto.validate_run_id("20261115-010203"), "20261115-010203")

    def test_actual_source_qualified_entry_reaches_formal_adapter_and_marker(self):
        status, formal = self.review()
        self.assertEqual(status, 0)
        formal.assert_called_once()
        qualifications = formal.call_args.args[4]
        self.assertEqual(qualifications[0]["status"], "qualified")
        self.assertIn("已沉淀 tech-docs/consumer-contract-example", self.path.read_text(encoding="utf-8"))
        self.assertTrue((self.home / ".distill-candidates.lock").is_file())
        self.assertFalse((self.home / "kb.db").exists(), "the formal adapter is substituted in this protocol test")

    def test_bad_merge_is_retriable_before_qualification_and_does_not_starve_good_candidate(self):
        import hashlib
        import sqlite3
        import sediment_state
        old = self.auto.knowledge_store().original("knowledge/tech-docs/consumer-contract-example.md", DOCUMENT,
                                                  "curated", "fixture-original")
        snapshot = (1, {old.document.doc_id: old})
        labels = ["BAD_MERGE", "GOOD_NEW"]
        self.path.write_text("".join(f"- {label}（待 /sediment 处理）\n" for label in labels), encoding="utf-8")
        responses = {}
        manifest = []
        for label in labels:
            candidate = self.auto.Candidate(0, label, evidence={"sources": self.evidence.sources})
            review = copy.deepcopy(self.evidence.assessment)
            review["candidate_sha256"] = digest(self.auto.candidate_input(candidate))
            value = copy.deepcopy(self.decision)
            value["review"] = review
            if label == "BAD_MERGE":
                value.update(action="merge", target_doc_id=old.document.doc_id, doc_id=None,
                             markdown=DOCUMENT.replace("doc_id: tech-docs/consumer-contract-example", "doc_id: tech-docs/wrong-identity"))
            else:
                value.update(doc_id="tech-docs/good-after-bad-merge", markdown=DOCUMENT.replace(
                    "tech-docs/consumer-contract-example", "tech-docs/good-after-bad-merge"))
            responses[label] = value
            manifest.append({"lesson_sha256": hashlib.sha256(label.encode()).hexdigest(), "context_sha256": "",
                             "sources": self.evidence.sources})
        (self.home / "sediment-evidence.json").write_text(json.dumps({"schema": "sulde-sediment-evidence-v1", "candidates": manifest}), encoding="utf-8")
        response = self.root / "two-responses.json"
        response.write_text(json.dumps(responses, ensure_ascii=False), encoding="utf-8")
        counter = self.root / "actual-provider-starts.txt"
        provider = self.root / "bad-and-good-provider.py"
        provider.write_text("import json,pathlib,sys\nprompt=sys.stdin.read()\n"
            "label='BAD_MERGE' if '\\nBAD_MERGE\\n' in prompt else 'GOOD_NEW'\n"
            f"with pathlib.Path({str(counter)!r}).open('a',encoding='utf-8') as h: h.write(label+'\\n')\n"
            f"print(json.dumps(json.loads(pathlib.Path({str(response)!r}).read_text(encoding='utf-8'))[label],ensure_ascii=False))\n", encoding="utf-8")
        argv = ["auto-sediment", "--publish", "--max-candidates", "2", "--evidence-root", str(self.root),
                "--llm-cmd", shlex.join([sys.executable, "-B", str(provider)])]
        def wake():
            output = io.StringIO()
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}), \
                 mock.patch.object(self.auto, "knowledge_snapshot", return_value=snapshot), \
                 mock.patch.object(self.auto, "kb_search", return_value=[]), \
                 mock.patch.object(self.auto, "formal_publish", return_value={"status": "verified", "op_key": "memory-kb:" + "b" * 64}) as formal, \
                 redirect_stdout(output):
                status = self.auto.main()
            return status, formal, output.getvalue()
        started = time.time()
        status, formal, output = wake()
        self.assertEqual(status, 0, output)
        formal.assert_called_once()
        with sqlite3.connect(self.home / "memory.db") as connection:
            status, attempts, retry, result = connection.execute("SELECT status,attempts,retry_after,result_json FROM qualifications WHERE status='processing_failed'").fetchone()
        self.assertEqual((status, attempts), ("processing_failed", 1))
        self.assertGreaterEqual(retry, started + 300)
        self.assertEqual(json.loads(result)["qualification"]["failure_kind"], "invalid_output")
        status, formal, output = wake()
        self.assertEqual(status, 0, output)
        formal.assert_not_called()
        self.assertEqual(counter.read_text(encoding="utf-8").splitlines(), labels)
        self.assertIn("BAD_MERGE（待 /sediment 处理）", self.path.read_text(encoding="utf-8"))
        self.assertIn("GOOD_NEW（✅ 已沉淀 tech-docs/good-after-bad-merge）", self.path.read_text(encoding="utf-8"))
        with mock.patch.object(sediment_state.time, "time", return_value=retry + 1):
            status, formal, output = wake()
        self.assertEqual(status, 0, output)
        formal.assert_not_called()
        self.assertEqual(counter.read_text(encoding="utf-8").splitlines(), labels + ["BAD_MERGE"])
        with sqlite3.connect(self.home / "memory.db") as connection:
            failed = connection.execute("SELECT attempts,retry_after FROM qualifications WHERE status='processing_failed'").fetchone()
            calls = connection.execute("SELECT count(*) FROM qualification_budget WHERE budget_key LIKE 'call:%'").fetchone()[0]
            qualified = connection.execute("SELECT count(*) FROM qualifications WHERE status='qualified'").fetchone()[0]
        self.assertEqual(failed, (2, retry + 1 + 1800))
        self.assertEqual((calls, qualified), (3, 1))

    def test_formal_draft_preview_rejects_merge_container_change_and_writes_nothing(self):
        old = self.auto.knowledge_store().original("knowledge/tech-docs/consumer-contract-example.md", DOCUMENT,
                                                  "curated", "fixture-original")
        decision = {**self.decision, "action": "merge", "target_doc_id": old.document.doc_id,
                    "markdown": DOCUMENT.replace("container: tech-docs", "container: work-model")}
        before = sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*"))
        with self.assertRaisesRegex(self.auto.SedimentError, "changed container"):
            self.auto.preview_publication_draft(decision, {old.document.doc_id: old})
        self.assertEqual(before, sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*")))

    def test_default_review_preserves_legacy_draft_behavior(self):
        status, formal = self.review(publish=False)
        self.assertEqual(status, 0)
        formal.assert_not_called()
        self.assertIn("候选已成文待入库", self.path.read_text(encoding="utf-8"))

    def test_missing_or_self_report_evidence_never_marks_published(self):
        self.decision.pop("review")
        status, formal = self.review()
        self.assertEqual(status, 0)
        formal.assert_not_called()
        self.assertIn("待 /sediment 处理", self.path.read_text(encoding="utf-8"))
        audit = (self.home / "sediment-runs" / f"qualifications-{self.run_id}.jsonl").read_text(encoding="utf-8")
        self.assertIn("needs_evidence", audit)

    def test_private_project_value_is_retained_without_publication(self):
        self.decision["review"].update(privacy="private", generalizable=False)
        _, formal = self.review()
        formal.assert_not_called()
        self.assertIn("project_only", (self.home / "sediment-runs" / f"qualifications-{self.run_id}.jsonl").read_text(encoding="utf-8"))

    def test_provider_failure_is_recoverable_processing_not_semantic_unsure(self):
        decision = self.auto.unsure_decision("provider could not execute")
        decision["processing"] = {"status": "processing_failed", "kind": "provider_timeout", "retryable": True}
        _, formal = self.review(decision)
        formal.assert_not_called()
        audit = json.loads((self.home / "sediment-runs" / f"qualifications-{self.run_id}.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(audit["qualification"]["status"], "processing_failed")
        self.assertTrue(audit["qualification"]["retryable_processing"])
        self.assertIn("待 /sediment 处理", self.path.read_text(encoding="utf-8"))

    def test_unknown_formal_result_keeps_pending_marker_for_readback(self):
        status, formal = self.review(formal_result={"status": "unknown"})
        self.assertEqual(status, 2)
        formal.assert_called_once()
        self.assertIn("待 /sediment 处理", self.path.read_text(encoding="utf-8"))

    def test_unknown_operation_recovery_finishes_markers_without_writer_or_llm(self):
        _, formal = self.review(formal_result={"status": "unknown"})
        payload, qualifications, dispositions = formal.call_args.args[2], formal.call_args.args[4], formal.call_args.args[5]
        import hashlib
        work_key = "sediment:" + digest([digest(self.auto.candidate_input(self.candidate))])
        target = {"backend": "sqlite", "store_id": "fixture", "routing_epoch": 0}
        initial = publication.publish(self.home, payload=payload, qualifications=qualifications,
            work_binding={"work_key": work_key, "qualification_sha256": digest(qualifications)}, target=target,
            writer=mock.Mock(side_effect=ConnectionError()), observe=lambda *_: {"status": "unknown"},
            context={"run_id": self.run_id,
                     "decisions_sha256": hashlib.sha256(self.auto.decisions_path(self.home, self.run_id).read_bytes()).hexdigest(),
                     "dispositions": [{"line_index": 0, "action": "new", "doc_id": dispositions[0].doc_id}]})
        backend = (SimpleNamespace(describe=lambda: target), None, lambda *_: {"status": "complete"})
        with mock.patch.object(self.auto, "publication_backend", return_value=backend), \
             mock.patch.object(self.auto, "run_llm") as llm, redirect_stdout(io.StringIO()):
            self.assertEqual(self.auto.recover_publication(self.home, self.path, initial["op_key"]), 0)
            self.assertEqual(self.auto.recover_publication(self.home, self.path, initial["op_key"]), 0)
        llm.assert_not_called()
        self.assertIn("已沉淀 tech-docs/consumer-contract-example", self.path.read_text(encoding="utf-8"))

    def test_receipt_history_readback_distinguishes_past_publication_from_current_index(self):
        store = self.auto.knowledge_store()
        payload = {"schema": "sulde-knowledge-import-v1", "documents": [{
            "source_path": "knowledge/tech-docs/consumer-contract-example.md", "content": DOCUMENT, "source_ref": "fixture"}]}
        item = store.original(payload["documents"][0]["source_path"], DOCUMENT, "curated", "fixture")
        state = {"state": "committed", "import_digest": digest(payload), "result": {"documents": [{
            "doc_id": item.document.doc_id, "sha256": item.document.sha256, "revision": 1}]}}
        pg = SimpleNamespace(op_status=mock.Mock(return_value=state), read_document=mock.Mock(return_value={
            "content": item.content, "sha256": item.document.sha256, "revision": 1, "is_current": False}))
        target = SimpleNamespace(backend="postgres")
        storage = SimpleNamespace(resolve=lambda _: target)
        with mock.patch.object(self.auto, "import_module", side_effect=lambda name, _: storage if name == ".storage" else pg), \
             mock.patch.object(store, "verify_import") as current_verify:
            _, _, observe = self.auto.publication_backend(self.home)
            observed = observe("fixture-op", payload)
        self.assertEqual(observed["status"], "complete")
        self.assertEqual(observed["scope"], "historical_publication")
        self.assertFalse(observed["current_retrieval_claimed"])
        current_verify.assert_not_called()
        self.assertEqual(pg.read_document.call_args.kwargs["revision"], 1)

    def test_same_prompt_contains_actual_source_readback_and_machine_binding(self):
        prompt = self.auto.qualification_prompt(self.candidate, [self.root])
        self.assertIn("consumer: ok 2", prompt)
        self.assertIn(digest(self.auto.candidate_input(self.candidate)), prompt)
        self.assertIn("source_bindings", prompt)

    def test_source_adapter_manifest_binding_is_optional_and_cannot_grant_roots(self):
        lines = self.path.read_text(encoding="utf-8").splitlines(keepends=True)
        plain = self.auto.replace(self.candidate, evidence=None)
        empty = self.auto.attach_evidence(plain, home=self.home, lines=lines)
        self.assertEqual(empty.evidence["sources"], [])
        import hashlib
        manifest = {"schema": "sulde-sediment-evidence-v1", "candidates": [{
            "lesson_sha256": hashlib.sha256(plain.lesson.encode()).hexdigest(), "context_sha256": "",
            "sources": self.evidence.sources}]}
        (self.home / "sediment-evidence.json").write_text(json.dumps(manifest), encoding="utf-8")
        bound = self.auto.attach_evidence(plain, home=self.home, lines=lines)
        self.assertEqual(bound.evidence["sources"], self.evidence.sources)
        # A source manifest outside the authorized default home still cannot
        # give the qualifier permission to read its targets by self-declaration.
        prompt = self.auto.qualification_prompt(bound, [self.home])
        self.assertIn("source_outside_scope", prompt)
        self.assertNotIn("consumer: ok 2", prompt)

    def main_with_fake_provider(self, *, failed=False, scheduled=False):
        import hashlib
        manifest = {"schema": "sulde-sediment-evidence-v1", "candidates": [{
            "lesson_sha256": hashlib.sha256(self.candidate.lesson.encode()).hexdigest(), "context_sha256": "",
            "sources": self.evidence.sources}]}
        (self.home / "sediment-evidence.json").write_text(json.dumps(manifest), encoding="utf-8")
        response = self.root / "response.json"
        response.write_text(json.dumps(self.decision, ensure_ascii=False), encoding="utf-8")
        prompt = self.root / "provider-input.txt"
        counter = self.root / "provider-calls.txt"
        provider = self.root / "provider.py"
        provider.write_text("import pathlib,sys\n"
                            f"pathlib.Path({str(prompt)!r}).write_text(sys.stdin.read(), encoding='utf-8')\n"
                            f"with pathlib.Path({str(counter)!r}).open('a', encoding='utf-8') as stream: stream.write('call\\n')\n"
                            + ("sys.stderr.write('private provider details'); sys.exit(42)\n" if failed else
                               f"print(pathlib.Path({str(response)!r}).read_text(encoding='utf-8'))\n"), encoding="utf-8")
        argv = ["auto-sediment.py", "--publish", "--evidence-root", str(self.root),
                "--llm-cmd", shlex.join([sys.executable, "-B", str(provider)])]
        if scheduled:
            target = runpy.run_path(str(ROOT / "tools/kb-index/storage.py"))["resolve"](self.home)
            policy = {"schema": "sulde-scheduled-publication-v1", "enabled": True,
                      **{key: getattr(target, key) for key in ("backend", "store_id", "routing_epoch")},
                      "max_candidates": 3}
            (self.home / "auto-sediment-policy.json").write_text(json.dumps(policy), encoding="utf-8")
            argv[1] = "--scheduled"
        output = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}), \
             mock.patch.object(self.auto, "knowledge_snapshot", return_value=(0, {})), \
             mock.patch.object(self.auto, "kb_search", return_value=[]), \
             mock.patch.object(self.auto, "new_run_id", return_value=self.run_id), \
             mock.patch.object(self.auto, "formal_publish", return_value={"status": "verified", "op_key": "memory-kb:" + "a" * 64}) as formal, \
             redirect_stdout(output):
            status = self.auto.main()
        return status, formal, output.getvalue(), prompt, counter

    def test_actual_main_consumes_same_provider_call_review_without_human_password(self):
        status, formal, output, prompt, counter = self.main_with_fake_provider()
        self.assertEqual(status, 0, output)
        formal.assert_called_once()
        self.assertEqual(counter.read_text(encoding="utf-8"), "call\n")
        self.assertIn("consumer: ok 2", prompt.read_text(encoding="utf-8"))
        self.assertIn("database_ingested=true", output)
        self.assertIn("已沉淀", self.path.read_text(encoding="utf-8"))

    def test_enabled_schedule_reaches_existing_qualification_and_publish_consumer(self):
        status, formal, output, prompt, counter = self.main_with_fake_provider(scheduled=True)
        self.assertEqual(status, 0, output)
        formal.assert_called_once()
        self.assertEqual(counter.read_text(encoding="utf-8"), "call\n")
        self.assertIn("consumer: ok 2", prompt.read_text(encoding="utf-8"))
        self.assertIn("database_ingested=true", output)
        self.assertIn("已沉淀", self.path.read_text(encoding="utf-8"))

    def test_actual_provider_nonzero_is_processing_failed_and_candidate_stays_pending(self):
        status, formal, output, _, counter = self.main_with_fake_provider(failed=True)
        self.assertEqual(status, 0, output)
        formal.assert_not_called()
        self.assertEqual(counter.read_text(encoding="utf-8"), "call\n", "do not blindly retry a failed provider")
        records = self.auto.load_decisions(self.auto.decisions_path(self.home, self.run_id))
        self.assertEqual(records[0][1]["processing"]["kind"], "provider_unavailable")
        self.assertNotIn("private provider details", json.dumps(records[0][1]))
        self.assertIn("待 /sediment 处理", self.path.read_text(encoding="utf-8"))

    def test_two_real_main_wakes_do_not_reask_first_five_and_reach_sixth_candidate(self):
        self.path.write_text("".join(f"- independent candidate {number}（待 /sediment 处理）\n"
                                     for number in range(6)), encoding="utf-8")
        self.decision = self.auto.unsure_decision("actual supporting evidence is missing")
        status, formal, output, _, counter = self.main_with_fake_provider()
        self.assertEqual(status, 0, output)
        formal.assert_not_called()
        self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), 5)
        self.run_id = "20261115-010204"
        status, formal, output, _, counter = self.main_with_fake_provider()
        self.assertEqual(status, 0, output)
        formal.assert_not_called()
        self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), 6,
                         "same first five must be cached; sixth must not starve")
        self.assertIn("decided=1", output)
        import sqlite3
        with sqlite3.connect(self.home / "memory.db") as connection:
            statuses = connection.execute("SELECT status,count(*) FROM qualifications GROUP BY status").fetchall()
        self.assertEqual(statuses, [("needs_evidence", 6)])

    def test_deleted_markdown_is_rebuilt_from_real_job_without_reasking_unchanged_evidence(self):
        import runpy
        import sqlite3
        from distill_state import Store
        memory = runpy.run_path(str(ROOT / "tools/kb-index/memory.py"))
        capture = runpy.run_path(str(ROOT / "hooks/lib/memory_source.py"))
        memory["initialize"](self.home / "memory.db")
        text = "A source-bound project statement; no independent effect verification exists."
        with sqlite3.connect(self.home / "memory.db") as connection:
            connection.row_factory = sqlite3.Row
            ident = memory["add_entry"](connection, project="fixture", session_id="codex:rebuild", source_host="codex",
                role="assistant", content=text, ts="2026-11-15T00:00:00Z",
                source=capture["message_source"](text, "assistant", 10000, event_id="rebuild-visible-message"))
            row = dict(connection.execute("SELECT * FROM mem_entries WHERE id=?", (ident,)).fetchone())
        lesson = {"text": self.candidate.lesson, "problem_type": "bug-fix", "task_context": "保存仍待验证的项目陈述",
                  "symptom": "来源是陈述而不是独立效果证明", "root_cause": "inconclusive，尚缺独立执行证据",
                  "evidence_status": "inconclusive", "evidence_entry_ids": [ident]}
        for role in ("route_positive", "route_negative", "outcome_positive", "outcome_negative"):
            lesson[role] = {"text": "项目陈述与独立效果证据必须保持不同来源角色", "reason": "仅作构造协议样本不能冒充实测", "source": "constructed"}
        store = Store(self.home)
        store.enqueue_rows([row], scan_to=ident)
        job = store.claim()
        store.finish(job["work_key"], job["lease_token"], {"entities": [], "edges": [], "lessons": [lesson]})
        self.path.unlink()
        self.decision = self.auto.unsure_decision("independent evidence is still missing")
        status, _, output, _, counter = self.main_with_fake_provider()
        self.assertEqual(status, 0, output)
        self.assertEqual(counter.read_text(encoding="utf-8"), "call\n")
        self.path.unlink()
        self.run_id = "20261115-010204"
        status, formal, output, _, counter = self.main_with_fake_provider()
        self.assertEqual(status, 0, output)
        formal.assert_not_called()
        self.assertTrue(self.path.exists())
        self.assertEqual(counter.read_text(encoding="utf-8"), "call\n", "rebuilding a projection must not reset source-bound qualification")
        with sqlite3.connect(self.home / "memory.db") as connection:
            self.assertEqual(connection.execute("SELECT status,count(*) FROM qualifications GROUP BY status").fetchall(), [("needs_evidence", 1)])


if __name__ == "__main__":
    unittest.main()
