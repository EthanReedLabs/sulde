"""Actual isolated PG publication; deterministic embeddings, no business model.

Requires SULDE_TEST_PG_CONFIG naming an explicitly authorized disposable server.
Creates/drops one random database through the established PG fixture helper.
The subprocess provider is protocol only; source observations are real local
consumer executions and the formal writer/status/history/index are not mocked.
"""
from __future__ import annotations

from contextlib import closing, redirect_stdout
import hashlib
from importlib import import_module
import io
import json
import os
from pathlib import Path
import shlex
import sys
import unittest
from unittest import mock
import uuid
import runpy

from tests import test_distill_postgres as pg_fixtures
from tests import test_memory_review as evidence_fixtures
from tests.test_knowledge_publish import load_auto


class TinyEmbedding:
    sulde_model_id = "fixture:tiny-v1"
    def __init__(self, **_options):
        pass

    def embed(self, texts):
        for text in texts:
            raw = hashlib.sha256(text.encode("utf-8")).digest()
            yield [float(value + 1) / 256 for value in raw[:4]]


@unittest.skipUnless(os.environ.get("SULDE_TEST_PG_CONFIG"), "explicit isolated PostgreSQL fixture required")
class PostgresPublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pg_fixtures.PostgresCoverageTests.setUpClass.__func__(cls)

    @classmethod
    def remove_database(cls):
        pg_fixtures.PostgresCoverageTests.remove_database.__func__(cls)

    def setUp(self):
        self.evidence = evidence_fixtures.MemoryReviewTests("test_normal_real_consumer_evidence_can_qualify")
        self.evidence.setUp()
        self.addCleanup(self.evidence.doCleanups)
        self.sources_root = self.evidence.root
        self.home = type(self).home / uuid.uuid4().hex
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.auto = load_auto()
        self.store = self.auto.knowledge_store()
        self.builder = import_module(".build", self.store.__package__)
        self.pg_store = import_module(".pg_store", self.store.__package__)
        self.target = import_module(".storage", self.store.__package__).resolve(self.home)
        self.document_id = "tech-docs/consumer-" + self.home.name[:12]
        self.document = evidence_fixtures.DOCUMENT.replace("tech-docs/consumer-contract-example", self.document_id)
        self.lesson = "消费者契约实证 " + self.home.name[:12]
        self.path = self.home / "distill-candidates.md"
        self.path.write_text(f"- {self.lesson}（待 /sediment 处理）\n", encoding="utf-8")
        candidate = self.auto.Candidate(0, self.lesson, evidence={"sources": self.evidence.sources})
        review = dict(self.evidence.assessment)
        review["candidate_sha256"] = import_module("memory_review").digest(self.auto.candidate_input(candidate))
        decision = {"action": "new", "container": "tech-docs", "target_doc_id": None,
                    "doc_id": self.document_id, "slug": None, "markdown": self.document,
                    "reason": "从真实消费者前后结果提炼", "review": review}
        manifest = {"schema": "sulde-sediment-evidence-v1", "candidates": [{
            "lesson_sha256": hashlib.sha256(self.lesson.encode()).hexdigest(), "context_sha256": "",
            "sources": self.evidence.sources}]}
        (self.home / "sediment-evidence.json").write_text(json.dumps(manifest), encoding="utf-8")
        response = self.home / "provider-response.json"
        response.write_text(json.dumps(decision, ensure_ascii=False), encoding="utf-8")
        self.counter = self.home / "provider-count.txt"
        provider = self.home / "provider.py"
        provider.write_text("import pathlib,sys\nsys.stdin.read()\n"
                            f"with pathlib.Path({str(self.counter)!r}).open('a',encoding='utf-8') as h: h.write('call\\n')\n"
                            f"print(pathlib.Path({str(response)!r}).read_text(encoding='utf-8'))\n", encoding="utf-8")
        self.argv = ["auto-sediment", "--publish", "--evidence-root", str(self.sources_root),
                     "--llm-cmd", shlex.join([sys.executable, "-B", str(provider)])]

    def run_main(self):
        output = io.StringIO()
        with mock.patch.object(sys, "argv", self.argv), \
             mock.patch.object(self.auto, "kb_search", return_value=[]), \
             mock.patch.object(self.builder, "TextEmbedding", TinyEmbedding), redirect_stdout(output):
            result = self.auto.main()
        return result, output.getvalue()

    def operation(self):
        files = [path for path in (self.home / "sediment-runs").glob("publish-*.json")
                 if not path.name.startswith("publish-work-")]
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding="utf-8"))

    def test_actual_main_formal_write_history_and_index_readback(self):
        result, output = self.run_main()
        self.assertEqual(result, 0, output)
        self.assertIn("database_ingested=true", output)
        record = self.operation()
        self.assertEqual(record["status"], "verified")
        status = self.pg_store.op_status(self.target, record["op_key"])
        self.assertEqual(status["state"], "committed")
        self.assertEqual(status["result"]["counts"], {"inserted": 1, "updated": 0, "unchanged": 0})
        historical = self.store.read_document(self.home / "kb.db", self.document_id, revision=1)
        self.assertTrue(historical["is_current"])
        self.assertEqual(self.store.verify_import(self.home / "kb.db", record["payload"])["status"], "complete")
        _, _, observe = self.auto.publication_backend(self.home)
        self.assertEqual(observe(record["op_key"], record["payload"])["status"], "complete")
        self.assertEqual(self.counter.read_text(encoding="utf-8"), "call\n")
        self.assertFalse((self.home / "kb.db").exists())
        self.assertFalse((self.home / "memory.db").exists())

    def test_automatic_engineering_capture_distill_sources_and_formal_publish_without_manifest(self):
        from tests import test_engineering_phase2 as engineering
        from sediment_state import State
        fixture = engineering.Project("test_actual_producer_reader_closeout")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.put("before_value.py", "VALUE = 1\n")
        fixture.put("test_before.py", "import unittest\nfrom before_value import VALUE\nclass Value(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE, 2)\n")
        fixture.definition["associations"] = []
        for module in ("test_before", "test_value"):
            plan = engineering.verification.plan(["value.py"], {"value.py": [module]})
            plan.update(binding=fixture.binding, inputs=["value.py", "before_value.py", "test_value.py", "test_before.py", "SPEC.md"],
                        argv=[sys.executable, "-m", "unittest", module], cwd=".", adapter="unittest")
            rc, row = engineering.verification.run_v3(plan, root=fixture.root, evidence_dir=fixture.root / "evidence")
            self.assertEqual(rc, 1 if module == "test_before" else 0)
            relative = "evidence/" + row["run_id"] + "/evidence.json"
            fixture.definition["associations"].append({"requirement_id": "R1", "requirement_version": "1",
                "path": relative, "sha256": fixture.sha(relative), "case_id": module + ".Value.test_value",
                "assertion": {"method": "assertEqual", "expected_sha256": engineering.digest(2)}})
        engineering.evidence.record(fixture.root, fixture.binding, "requirements", "bound-requirements", 0,
                                    fixture.definition, engineering.budget())
        (self.home / "fleet-projects.json").write_text(json.dumps([str(fixture.root)]), encoding="utf-8")
        (self.home / "sediment-evidence.json").unlink()
        self.path.unlink()
        capture = runpy.run_path(str(Path(self.auto.__file__).parents[2] / "hooks/lib/mem_capture.py"))
        self.assertEqual(capture["run"]({"prompt": "保留前后版本的消费者反例并核验接口修复。", "client": "codex",
            "session_id": "automatic-source-" + self.home.name, "event_id": "native-event-" + self.home.name,
            "cwd": str(fixture.root), "memory_scope": {"project": fixture.root.name,
                "task_id": fixture.binding["task_id"], "version": fixture.binding["task_version"]}}), 1)
        with closing(self.storage.connect_pg(self.target, readonly=True)) as connection:
            captured = connection.execute("SELECT id FROM memory.mem_entries WHERE session_id=%s",
                                           ("codex:automatic-source-" + self.home.name,)).fetchone()
        self.assertIsNotNone(captured)
        ident = captured["id"]
        def clean_raw_test_source():
            with closing(self.storage.connect_pg(self.target)) as connection, connection.transaction():
                keys = [row["work_key"] for row in connection.execute("SELECT DISTINCT work_key FROM curation.distill_coverage WHERE entry_id=%s", (ident,))]
                connection.execute("DELETE FROM curation.distill_coverage WHERE entry_id=%s", (ident,))
                for key in keys:
                    connection.execute("DELETE FROM curation.distill_jobs WHERE work_key=%s", (key,))
                connection.execute("DELETE FROM memory.mem_entry_sources WHERE entry_id=%s", (ident,))
                connection.execute("DELETE FROM memory.mem_entries WHERE id=%s", (ident,))
        self.addCleanup(clean_raw_test_source)
        lesson = {"text": self.lesson, "problem_type": "bug-fix", "task_context": "比较保留的前后代码版本和实际消费者",
                  "symptom": "旧版本消费者断言失败，新版本消费者通过", "root_cause": "常量一与消费者要求二不一致",
                  "evidence_status": "verified", "evidence_entry_ids": [ident]}
        for role in ("route_positive", "route_negative", "outcome_positive", "outcome_negative"):
            lesson[role] = {"text": "接口返回值与真实消费者契约存在可观察边界", "reason": "以实际版本及执行事实判断边界",
                            "source": "constructed"}
        distill = runpy.run_path(str(Path(self.auto.__file__).with_name("auto-distill.py")))
        with mock.patch.object(sys, "argv", ["auto-distill"]), \
             mock.patch.dict(distill["main"].__globals__, {"run_llm": lambda *_: json.dumps(
                 {"entities": [], "edges": [], "lessons": [lesson]}, ensure_ascii=False)}), redirect_stdout(io.StringIO()):
            self.assertEqual(distill["main"](), 0)
        lines, candidates = self.auto.load_candidates(self.path, 10)
        candidate = next(value for value in candidates if value.lesson == self.lesson)
        candidate = self.auto.attach_evidence(candidate, home=self.home, lines=lines)
        tools = {}
        code = {}
        for item in candidate.evidence["sources"]:
            if item["kind"] == "tool_result":
                tools[json.loads(Path(item["path"]).read_text(encoding="utf-8"))["observation"]["outcome"]] = item
            elif item["kind"] == "source_code":
                code[Path(item["path"]).name] = item
        self.assertEqual(set(tools), {"failed", "passed"}, candidate.evidence)
        support = lambda source, quote: {"source_id": source["source_id"], "quote": quote,
                                         "reason": "原生v3执行事实及保留的前后代码直接支持该消费者契约主张"}
        review = {"candidate_sha256": import_module("memory_review").digest(self.auto.candidate_input(candidate)),
                  "reviewer_id": "codex:automatic-source-review", "method": "source_readback", "project_value": "durable",
                  "generalizable": True, "privacy": "redacted", "dedup": "new", "reason": "比较实际保留的失败与成功消费者及原始代码",
                  "source_bindings": {item["source_id"]: {key: item[key] for key in ("kind", "sha256", "version")}
                                      for item in candidate.evidence["sources"]},
                  "claims": {"symptom": [support(tools["failed"], '"outcome": "failed"')],
                             "root_cause": [support(code["before_value.py"], "VALUE = 1")],
                             "remedy": [support(code["value.py"], "VALUE = 2")],
                             "outcome": [support(tools["passed"], '"outcome": "passed"')]},
                  "samples": {"route_positive": [support(tools["failed"], '"outcome": "failed"')],
                              "outcome_positive": [support(tools["passed"], '"outcome": "passed"')]}}
        response = self.home / "provider-response.json"
        value = json.loads(response.read_text(encoding="utf-8"))
        value["review"] = review
        response.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        result, output = self.run_main()
        self.assertEqual(result, 0, output)
        record = self.operation()
        self.assertEqual(record["status"], "verified")
        self.assertEqual(self.store.verify_import(self.home / "kb.db", record["payload"])["status"], "complete")
        self.assertEqual(self.store.read_document(self.home / "kb.db", self.document_id, revision=1)["revision"], 1)
        self.assertFalse((self.home / "sediment-evidence.json").exists())
        self.assertEqual(self.counter.read_text(encoding="utf-8"), "call\n")
        self.path.unlink()
        with mock.patch.object(self.auto, "run_llm", side_effect=AssertionError("unchanged source must not be reasked")), \
             mock.patch.object(self.builder, "build_index", side_effect=AssertionError("verified publication must not be replayed")), \
             mock.patch.object(sys, "argv", self.argv), redirect_stdout(io.StringIO()):
            self.assertEqual(self.auto.main(), 0)
        self.assertTrue(self.path.exists(), "durable distillation result restores the deleted projection")
        self.assertEqual(self.counter.read_text(encoding="utf-8"), "call\n")
        restored = self.path.read_text(encoding="utf-8")
        self.assertIn("（✅ 已沉淀 " + self.document_id + "）", restored,
                      "reconstruction alone is not completion; verified operation must finalize the exact candidate")
        self.assertNotIn("（待 /sediment 处理）", restored)

    def test_real_unknown_commit_recovers_historical_revision_without_replaying_write(self):
        backend = self.auto.publication_backend

        def temporarily_unobservable(home):
            target, pg, _observer = backend(home)
            return target, pg, mock.Mock(side_effect=ConnectionError("injected lost readback"))

        with mock.patch.object(self.auto, "publication_backend", side_effect=temporarily_unobservable):
            result, output = self.run_main()
        self.assertEqual(result, 2, output)
        self.assertIn("待 /sediment 处理", self.path.read_text(encoding="utf-8"))
        record = self.operation()
        self.assertEqual(record["status"], "unknown")
        state = self.pg_store.op_status(self.target, record["op_key"])
        self.assertEqual(state["state"], "committed")
        old = self.store.read_document(self.home / "kb.db", self.document_id)
        newer = {"schema": "sulde-knowledge-import-v1", "documents": [{
            "source_path": old["source_path"], "content": old["content"] + "\n后续独立修订，不改变旧发布事实。\n",
            "source_ref": "isolated-followup", "expected_sha256": old["sha256"]}]}
        with mock.patch.object(self.builder, "TextEmbedding", TinyEmbedding):
            self.builder.build_index(self.auto.REPO_ROOT, payload=newer, path=self.home / "kb.db",
                                     require_existing=True, op_key="test-followup-" + self.home.name)
        with closing(self.storage.connect_pg(self.target, readonly=True)) as connection:
            before = connection.execute("SELECT count(*) AS n FROM knowledge.operations").fetchone()["n"]
        with mock.patch.object(self.builder, "build_index", side_effect=AssertionError("recovery must not write")), \
             mock.patch.object(self.auto, "run_llm", side_effect=AssertionError("recovery must not call provider")), \
             mock.patch.object(sys, "argv", ["auto-sediment", "--recover-publication", record["op_key"]]), \
             redirect_stdout(io.StringIO()):
            self.assertEqual(self.auto.main(), 0)
            self.assertEqual(self.auto.main(), 0)
        recovered = self.operation()
        self.assertEqual(recovered["observation"]["scope"], "historical_publication")
        self.assertFalse(recovered["observation"]["current_retrieval_claimed"])
        self.assertEqual(self.store.read_document(self.home / "kb.db", self.document_id)["revision"], 2)
        self.assertFalse(self.store.read_document(self.home / "kb.db", self.document_id, revision=1)["is_current"])
        with closing(self.storage.connect_pg(self.target, readonly=True)) as connection:
            after = connection.execute("SELECT count(*) AS n FROM knowledge.operations").fetchone()["n"]
        self.assertEqual(before, after)
        self.assertEqual(self.counter.read_text(encoding="utf-8"), "call\n")
        self.assertIn("已沉淀", self.path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
