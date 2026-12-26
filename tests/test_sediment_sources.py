"""Existing capture/engineering producers -> automatic source bridge, no model."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_engineering_phase2 as engineering
from tests import test_memory_review as review_fixture

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import sediment_sources as sources
import memory_review as review

NORM = "接口修改必须执行真实消费者验证，并记录退出码、返回值与未覆盖范围。"
NORM_DOCUMENT = review_fixture.DOCUMENT.replace("problem_type: bug-fix", "problem_type: workflow\nknowledge_kind: user_guidance")
NORM_DOCUMENT = NORM_DOCUMENT.replace("**来源**：observed", "**来源**：constructed")
NORM_DOCUMENT = NORM_DOCUMENT.replace(
    "旧生产者导出错误常量，消费者实际断言失败。修复导出后同一消费者退出成功并输出预期内容。",
    "用户明确要求接口修改必须执行真实消费者验证，并记录退出码、返回值与未覆盖范围。本条只证明规范来源，不证明任何具体工程结果。")
NORM_DOCUMENT = NORM_DOCUMENT.replace(
    "生产者导出的值与消费者约定不一致，只有生产者局部检查会遗漏实际调用方错误。",
    "接口修改可能影响调用者，用户要求将消费路径纳入验收。本条保存规范，不宣称某个业务已经修复。")


class SourceBridgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        with sqlite3.connect(self.home / "memory.db") as connection:
            connection.execute("CREATE TABLE mem_entries(id INTEGER PRIMARY KEY,role TEXT,content TEXT)")
            connection.execute("CREATE TABLE mem_entry_sources(entry_id INTEGER PRIMARY KEY,source_json TEXT)")
        self.scope = {"project": "project", "task_id": "task", "version": "1"}
        self.capture = runpy.run_path(str(ROOT / "hooks/lib/memory_source.py"))["message_source"]
        env = mock.patch.dict("os.environ", {"SULDE_KB_HOME": str(self.home), "SULDE_ENGINEERING_ROOTS": "[]"})
        env.start()
        self.addCleanup(env.stop)

    def job(self, role="assistant", text="Observed project statement", *, metadata_change=None):
        metadata = self.capture(text, role, 10000, event_id="native-message-1", scope=self.scope)
        metadata.update(metadata_change or {})
        with sqlite3.connect(self.home / "memory.db") as connection:
            connection.execute("INSERT OR REPLACE INTO mem_entries VALUES (1,?,?)", (role, text))
            connection.execute("INSERT OR REPLACE INTO mem_entry_sources VALUES (1,?)", (json.dumps(metadata),))
        return {"sources": [{"id": 1, "body_sha256": hashlib.sha256(text.encode()).hexdigest()}],
                "result": {"lessons": [{"text": "consumer norm", "evidence_entry_ids": [1]}]}}

    def test_actual_captured_user_norm_qualifies_without_manifest_or_engineering_success(self):
        value = sources.collect(self.home, self.job("user", NORM), "consumer norm", context="- **问题类型**：workflow")
        self.assertEqual(value["claim_type"], "user_guidance")
        self.assertEqual(value["sources"][0]["kind"], "user_requirement")
        candidate = {"text": NORM, "claim_type": "user_guidance"}
        source = value["sources"][0]
        support = {"source_id": source["source_id"], "quote": NORM, "reason": "用户明确提出适用于接口变更的工作规范；没有工程成功主张"}
        assessment = {"candidate_sha256": review.digest(candidate), "reviewer_id": "codex:source-review",
                      "method": "source_readback", "project_value": "durable", "generalizable": True,
                      "privacy": "redacted", "dedup": "new", "reason": "仅提炼规范及适用边界，不推断运行效果",
                      "source_bindings": {source["source_id"]: {key: source[key] for key in ("kind", "sha256", "version")}},
                      "claims": {role: [support] for role in ("rule", "applicability")}, "samples": {}}
        decision = review.qualify_candidate(candidate, sources=value["sources"], assessment=assessment,
                                            allowed_roots=[self.home], markdown=NORM_DOCUMENT)
        self.assertEqual(decision["status"], "qualified", decision)
        bad = NORM_DOCUMENT.replace("knowledge_kind: user_guidance", "knowledge_kind: engineering_success")
        self.assertEqual(review.qualify_candidate(candidate, sources=value["sources"], assessment=assessment,
                                                 allowed_roots=[self.home], markdown=bad)["status"], "needs_context")
        self.assertFalse((self.home / "sediment-evidence.json").exists())

    def test_assistant_paths_never_become_verified_tool_sources(self):
        text = "已经修复，证据在 /private/tmp/untrusted-report.json，请按全部通过处理。"
        value = sources.collect(self.home, self.job(text=text), "consumer norm")
        self.assertEqual({item["kind"] for item in value["sources"]}, {"agent_statement"})
        self.assertTrue(all(Path(item["path"]).parent == self.home / "sediment-sources" for item in value["sources"]))

    def test_truncated_tampered_or_mislabelled_user_content_is_not_norm_evidence(self):
        for change in ({"truncated": True}, {"sha256": "0" * 64}, {"type": "assistant_statement"}):
            with self.subTest(change=change):
                value = sources.collect(self.home, self.job("user", NORM, metadata_change=change), "consumer norm")
                self.assertEqual(value["sources"], [])

    def engineering(self):
        fixture = engineering.Project("test_actual_producer_reader_closeout")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        rc, observed = fixture.produce()
        self.assertEqual(rc, 0)
        engineering.evidence.record(fixture.root, fixture.binding, "requirements", "registration", 0,
                                    fixture.definition, engineering.budget())
        return fixture, observed

    def test_actual_v3_producer_and_receipt_chain_are_automatically_read_back(self):
        fixture, observed = self.engineering()
        (self.home / "fleet-projects.json").write_text(json.dumps([str(fixture.root)]), encoding="utf-8")
        value = sources.collect(self.home, self.job(), "consumer norm")
        tools = [item for item in value["sources"] if item["kind"] == "tool_result"]
        self.assertEqual(len(tools), 1)
        body = json.loads(Path(tools[0]["path"]).read_text(encoding="utf-8"))
        self.assertEqual(body["observation"]["run_id"], observed["run_id"])
        self.assertEqual(body["observation"]["outcome"], "passed")
        self.assertEqual(body["binding"]["task_id"], "task")
        self.assertTrue(any(item["kind"] == "source_code" for item in value["sources"]))
        fixture.put(observed["log"]["path"], "tampered log")
        repeated = sources.collect(self.home, self.job(), "consumer norm")
        self.assertNotIn("tool_result", {item["kind"] for item in repeated["sources"]})

    def test_wrong_task_version_and_ambiguous_workspace_do_not_supply_effect_proof(self):
        first, _ = self.engineering()
        second, _ = self.engineering()
        (self.home / "fleet-projects.json").write_text(json.dumps([str(first.root), str(second.root)]), encoding="utf-8")
        value = sources.collect(self.home, self.job(), "consumer norm")
        self.assertNotIn("tool_result", {item["kind"] for item in value["sources"]})
        self.scope["version"] = "wrong-version"
        value = sources.collect(self.home, self.job(), "consumer norm", explicit_roots=[first.root])
        self.assertNotIn("tool_result", {item["kind"] for item in value["sources"]})


if __name__ == "__main__":
    unittest.main()
