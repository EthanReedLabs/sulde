"""Actual source-readback qualification; no model or production data involved."""
from __future__ import annotations

import copy
import difflib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import memory_review as review


DOCUMENT = """---
doc_id: tech-docs/consumer-contract-example
container: tech-docs
platform: none
summary: 生产者导出变化应以实际消费者结果核验
sedimentation_schema: 2
problem_type: bug-fix
evidence_status: verified
---

# 消费者契约验收

## 问题原型

生产者导出的值与消费者约定不一致，只有生产者局部检查会遗漏实际调用方错误。

## 根因与证据

旧生产者导出错误常量，消费者实际断言失败。修复导出后同一消费者退出成功并输出预期内容。

## 适用边界

适用于生产者与实际调用者共同约定返回值的修改；不把所有独立计算都绑定相同常量。

## 路由正例

- **输入**：导出接口修改后实际消费者收到不符合契约的值
- **预期**：apply
- **原因**：需要沿导出边界核验真实结果消费而非只验源码存在
- **来源**：observed

## 路由反例

- **输入**：仅修改不涉及生产者输出的本地注释内容
- **预期**：skip
- **原因**：没有数据契约变化，不需要重复执行无关消费者
- **来源**：constructed

## 执行合格例

- **做法或输出**：同一实际消费者退出成功并打印约定结果
- **预期**：pass
- **原因**：证明返回值被真实调用方消费且满足既定契约
- **来源**：observed

## 执行失败例

- **做法或输出**：只看生产者源码有导出就声称消费者已经修复
- **预期**：fail
- **原因**：没有验证实际消费，旧值仍会令消费者断言失败
- **来源**：constructed

## 正确做法

保留有效消费者反例，修正生产者返回值，再执行原消费者与正常对照核验实际输出。

## 消费与防复发

由接口修改任务召回并执行相关消费者回归；测试实际结果，不以成功汇报代替验证。
"""


class MemoryReviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.producer = self.root / "producer.py"
        self.consumer = self.root / "consumer.py"
        self.consumer.write_text("from producer import VALUE\nassert VALUE == 2\nprint('consumer: ok 2')\n", encoding="utf-8")
        old, new = "VALUE = 1\n", "VALUE = 2\n"
        self.producer.write_text(old, encoding="utf-8")
        self.execute("before.json")
        self.producer.write_text(new, encoding="utf-8")
        self.execute("after.json")
        (self.root / "change.diff").write_text("".join(difflib.unified_diff(
            old.splitlines(True), new.splitlines(True), fromfile="before", tofile="after")), encoding="utf-8")
        self.sources = [self.source("before", "tool_result", "before.json", "before"),
                        self.source("after", "tool_result", "after.json", "after"),
                        self.source("change", "change_record", "change.diff", "after")]
        self.candidate = {"text": "导出变化需要实际消费者核验", "claim_type": "engineering_fix"}
        self.assessment = {
            "candidate_sha256": review.digest(self.candidate), "reviewer_id": "codex:fixture-review",
            "method": "source_readback", "project_value": "durable", "generalizable": True,
            "privacy": "redacted", "dedup": "new", "reason": "从实际消费者前后结果提炼返回值契约",
            "source_bindings": {item["source_id"]: {"kind": item["kind"], "sha256": item["sha256"], "version": item["version"]}
                                for item in self.sources},
            "claims": {
                "symptom": [self.support("before", '"returncode": 1')],
                "root_cause": [self.support("change", "-VALUE = 1")],
                "remedy": [self.support("change", "+VALUE = 2")],
                "outcome": [self.support("after", "consumer: ok 2")],
            },
            "samples": {"route_positive": [self.support("before", '"returncode": 1')],
                        "outcome_positive": [self.support("after", "consumer: ok 2")]},
        }

    def execute(self, name):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, "-B", str(self.consumer)], cwd=self.root,
                                capture_output=True, text=True, errors='replace', encoding="utf-8", env=env)
        (self.root / name).write_text(json.dumps({"returncode": result.returncode,
                                                "stdout": result.stdout, "stderr": result.stderr}), encoding="utf-8")

    def source(self, identity, kind, filename, version="v1"):
        path = self.root / filename
        return {"source_id": identity, "kind": kind, "path": str(path),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "version": version}

    @staticmethod
    def support(identity, quote):
        return {"source_id": identity, "quote": quote, "reason": "逐字材料对应本项主张，结合实际结果进行语义审阅"}

    def qualify(self, **kwargs):
        arguments = {"sources": self.sources, "assessment": self.assessment,
                     "allowed_roots": [self.root], "markdown": DOCUMENT}
        arguments.update(kwargs)
        return review.qualify_candidate(self.candidate, **arguments)

    def test_normal_real_consumer_evidence_can_qualify(self):
        self.assertEqual(json.loads((self.root / "before.json").read_text())["returncode"], 1)
        self.assertEqual(json.loads((self.root / "after.json").read_text())["returncode"], 0)
        result = self.qualify()
        self.assertEqual(result["status"], "qualified", result)
        self.assertEqual(result["knowledge_eligibility"], "eligible")
        self.assertEqual(result["evidence_status"], "verified")
        self.assertTrue(result["machine_checks"]["source_claim_bindings"])
        self.assertFalse(result["semantic_truth_verified_by_code"])
        self.assertFalse(result["knowledge_write_performed"])
        self.assertFalse(result["business_authority"])
        self.assertEqual(self.qualify(), result, "same inputs have stable classification")
        self.sources.reverse()
        self.assertEqual(self.qualify(), result, "evidence bundle order does not change its qualification")

    def test_legacy_candidate_with_verified_label_is_not_independent_evidence(self):
        self.candidate["evidence_status"] = "verified"
        self.candidate["evidence_entry_ids"] = [123]
        result = self.qualify(assessment=None)
        self.assertEqual(result["status"], "needs_evidence")
        self.assertEqual(result["evidence_status"], "inconclusive")

    def test_high_project_value_can_remain_private(self):
        self.assessment.update(privacy="private", generalizable=False)
        result = self.qualify(sources=())
        self.assertEqual(result["status"], "project_only")
        self.assertEqual(result["project_value"], "durable")
        self.assertEqual(result["source_bindings"], [])

    def test_temporary_state_and_low_increment_have_distinct_routes(self):
        self.assessment.update(project_value="temporary", generalizable=False)
        self.assertEqual(self.qualify()["status"], "project_only")
        self.assessment["project_value"] = "low_increment"
        self.assertEqual(self.qualify()["status"], "low_increment")

    def test_existing_knowledge_does_not_become_new_publication(self):
        self.assessment["dedup"] = "existing"
        self.assertEqual(self.qualify()["status"], "low_increment")

    def test_real_privacy_and_semantic_uncertainty_have_separate_states(self):
        self.assessment["privacy"] = "uncertain"
        self.assertEqual(self.qualify()["status"], "privacy_review")
        self.assessment.update(privacy="redacted", dedup="conflict")
        self.assertEqual(self.qualify()["status"], "semantic_conflict")

    def test_agent_plan_and_constructed_cannot_prove_execution(self):
        for kind in ("agent_statement", "plan", "constructed", "user_requirement", "source_code"):
            with self.subTest(kind=kind):
                self.sources[1]["kind"] = kind
                result = self.qualify()
                self.assertEqual(result["status"], "needs_evidence")
                self.assertIn("claim_unsupported:outcome", result["missing"])

    def test_candidate_draft_cannot_be_its_own_independent_evidence(self):
        (self.root / "self-report.md").write_text(DOCUMENT, encoding="utf-8")
        source = self.source("self-report", "independent_review", "self-report.md")
        self.assessment["source_bindings"] = {"self-report": {key: source[key] for key in ("kind", "sha256", "version")}}
        self.assessment["claims"] = {role: [self.support("self-report", "消费者实际断言失败")]
                                     for role in ("symptom", "root_cause", "remedy", "outcome")}
        result = self.qualify(sources=[source])
        self.assertEqual(result["status"], "needs_evidence")
        self.assertIn("candidate_self_reference", json.dumps(result))

    def test_quote_must_occur_in_source_not_just_claim_success(self):
        self.assessment["claims"]["outcome"] = [self.support("after", "all products have been verified")]
        self.assertEqual(self.qualify()["status"], "needs_evidence")

    def test_missing_claim_cannot_be_filled_from_memory_id(self):
        self.assessment["claims"].pop("root_cause")
        self.candidate["evidence_entry_ids"] = [1, 2, 3]
        self.assessment["candidate_sha256"] = review.digest(self.candidate)
        result = self.qualify()
        self.assertIn("claim_unsupported:root_cause", result["missing"])

    def test_changed_candidate_or_draft_invalidates_assessment(self):
        self.candidate["text"] += " changed"
        self.assertIn("candidate_assessment_stale", self.qualify()["missing"])
        self.assessment["candidate_sha256"] = review.digest(self.candidate)
        self.assessment["draft_sha256"] = "0" * 64
        self.assertIn("draft_assessment_stale", self.qualify()["missing"])

    def test_changed_or_missing_source_preserves_specific_status(self):
        (self.root / "after.json").write_text("changed", encoding="utf-8")
        result = self.qualify()
        self.assertEqual(result["status"], "needs_evidence")
        self.assertIn("source_hash_changed", json.dumps(result))
        (self.root / "after.json").unlink()
        self.assertIn("source_unavailable", json.dumps(self.qualify()))

    def test_evidence_version_is_bound_not_only_same_bytes(self):
        self.assessment["source_bindings"]["after"]["version"] = "another-version"
        self.assertIn("claim_unsupported:outcome", self.qualify()["missing"])

    def test_evidence_role_cannot_change_under_an_existing_binding(self):
        self.assessment["source_bindings"]["after"]["kind"] = "agent_statement"
        self.assertIn("claim_unsupported:outcome", self.qualify()["missing"])

    def test_corrupt_support_or_bundle_is_not_an_unhandled_exception(self):
        self.assessment["claims"]["outcome"] = [{"source_id": ["after"]}]
        self.assertEqual(self.qualify()["status"], "needs_evidence")
        self.assertEqual(self.qualify(sources=None)["status"], "processing_failed")
        self.assertEqual(review.read_source(None)["reason"], "invalid_source_binding")

    def test_complete_document_and_v2_sample_sources_are_required(self):
        self.assertEqual(self.qualify(markdown=None)["status"], "needs_context")
        invalid = DOCUMENT.replace("**来源**：constructed", "**来源**：imagined", 1)
        result = self.qualify(markdown=invalid)
        self.assertEqual(result["status"], "processing_failed")
        self.assertFalse(result["machine_checks"]["document_schema"])
        private = DOCUMENT.replace("**来源**：constructed", '**来源**：/Us' 'ers/private-person/secret', 1)
        self.assertNotIn("private-person", json.dumps(self.qualify(markdown=private)))

    def test_observed_sample_requires_evidence_but_constructed_must_not_fake_it(self):
        self.assessment["samples"].pop("outcome_positive")
        result = self.qualify()
        self.assertIn("observed_sample_unsupported:outcome_positive", result["missing"])
        draft = DOCUMENT.replace("**来源**：observed", "**来源**：constructed")
        self.assertEqual(self.qualify(markdown=draft)["status"], "qualified")

    def test_general_fix_cannot_become_inconclusive_pass(self):
        draft = DOCUMENT.replace("evidence_status: verified", "evidence_status: inconclusive")
        draft = draft.replace("旧生产者导出错误常量", "证据不足，尚未确认；旧生产者导出错误常量")
        self.assertIn("draft_evidence_status_mismatch", self.qualify(markdown=draft)["missing"])

    def test_privacy_in_public_source_metadata_is_not_ignored(self):
        result = self.qualify(public_metadata={"source_ref": '/Us' 'ers/private-person/secret/project'})
        self.assertEqual(result["status"], "privacy_review")
        self.assertNotIn("private-person", json.dumps(result))

    def test_private_terms_and_secret_signals_do_not_echo_values(self):
        result = self.qualify(markdown=DOCUMENT + "\nprivate-label\n", private_terms=["private-label"])
        self.assertEqual(result["status"], "privacy_review")
        self.assertNotIn("private-label", json.dumps(result))
        value = "gh" + "p_" + "a" * 32
        result = self.qualify(public_metadata={"secret": value})
        self.assertEqual(result["status"], "privacy_review")
        self.assertNotIn(value, json.dumps(result))

    def test_decision_contains_neither_private_material_nor_paths(self):
        output = json.dumps(self.qualify())
        self.assertNotIn(str(self.root), output)
        self.assertNotIn("consumer: ok 2", output)
        self.assertNotIn("Traceback", output)

    def test_technical_failure_is_not_semantic_unsure_or_human_gate(self):
        for kind, retry in (("provider_timeout", True), ("invalid_output", True),
                            ("budget_exhausted", False), ("host_denied", False)):
            with self.subTest(kind=kind):
                result = self.qualify(processing_error={"kind": kind, "raw_stderr": "private detail"})
                self.assertEqual(result["status"], "processing_failed")
                self.assertEqual(result["retryable_processing"], retry)
                self.assertNotIn("private detail", json.dumps(result))

    def test_official_fact_has_a_separate_evidence_contract(self):
        (self.root / "official.txt").write_text("Version contract: a source version must be retained.\n", encoding="utf-8")
        source = self.source("official", "official_document", "official.txt", "docs-v1")
        self.candidate["claim_type"] = "platform_fact"
        self.assessment["candidate_sha256"] = review.digest(self.candidate)
        self.assessment["source_bindings"] = {"official": {"kind": source["kind"], "sha256": source["sha256"], "version": source["version"]}}
        self.assessment["claims"] = {role: [self.support("official", "a source version must be retained")]
                                     for role in ("fact", "applicability")}
        draft = DOCUMENT.replace("**来源**：observed", "**来源**：constructed")
        self.assertEqual(self.qualify(sources=[source], markdown=draft)["status"], "qualified")

    def test_uncertainty_boundary_is_not_a_pass_for_guessed_root_cause(self):
        self.candidate["claim_type"] = "uncertainty_boundary"
        self.assessment["candidate_sha256"] = review.digest(self.candidate)
        (self.root / "review.txt").write_text("Observation has limited scope; retain uncertainty and read the exact source.\n", encoding="utf-8")
        source = self.source("limited-review", "independent_review", "review.txt", "r1")
        self.assessment["source_bindings"] = {"limited-review": {"kind": source["kind"], "sha256": source["sha256"], "version": source["version"]}}
        self.assessment["claims"] = {role: [self.support("limited-review", "retain uncertainty and read the exact source")]
                                     for role in ("observation", "limit", "safe_next_step")}
        draft = DOCUMENT.replace("evidence_status: verified", "evidence_status: inconclusive")
        draft = draft.replace("旧生产者导出错误常量", "证据不足，尚未确认完整根因；旧生产者导出错误常量")
        draft = draft.replace("**来源**：observed", "**来源**：constructed")
        result = self.qualify(sources=[source], markdown=draft)
        self.assertEqual(result["status"], "qualified")
        self.assertEqual(result["evidence_status"], "inconclusive")

    def test_source_outside_authorized_root_is_not_read(self):
        source = self.sources[0]
        result = review.read_source(source, allowed_roots=[self.root / "other"])
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("text", result)

    @unittest.skipUnless(hasattr(os, "symlink"), "requires filesystem symlink support")
    def test_symlink_leaf_and_parent_are_not_followed(self):
        link = self.root / "link.json"
        link.symlink_to(self.root / "after.json")
        source = {**self.sources[1], "path": str(link)}
        self.assertNotEqual(review.read_source(source, allowed_roots=[self.root])["status"], "read")
        directory = self.root / "alias"
        directory.symlink_to(self.root, target_is_directory=True)
        source["path"] = str(directory / "after.json")
        self.assertNotEqual(review.read_source(source, allowed_roots=[self.root])["status"], "read")

    @unittest.skipUnless(os.open in os.supports_dir_fd and hasattr(os, "symlink"), "requires anchored directory opens")
    def test_authorized_root_swapped_after_resolution_is_not_followed(self):
        with tempfile.TemporaryDirectory() as outside_name:
            outside = Path(outside_name)
            (outside / "after.json").write_bytes((self.root / "after.json").read_bytes())
            moved = self.root.with_name(self.root.name + "-moved")
            original_open = os.open
            replaced = False

            def swapped(path, flags, *args, **kwargs):
                nonlocal replaced
                if not replaced and Path(path).name == self.root.name:
                    replaced = True
                    self.root.rename(moved)
                    self.root.symlink_to(outside, target_is_directory=True)
                return original_open(path, flags, *args, **kwargs)

            try:
                with mock.patch.object(review.os, "open", side_effect=swapped) as opened, \
                     mock.patch.object(review.os, "supports_dir_fd", {opened}):
                    result = review.read_source(self.sources[1], allowed_roots=[self.root])
                self.assertTrue(replaced)
                self.assertNotEqual(result["status"], "read")
                self.assertNotIn("text", result)
            finally:
                if replaced:
                    self.root.unlink()
                    moved.rename(self.root)

    def test_bounded_read_and_invalid_utf8_are_explicit(self):
        source = self.sources[1]
        self.assertEqual(review.read_source(source, allowed_roots=[self.root], max_bytes=1)["reason"], "source_oversized")
        (self.root / "bytes.bin").write_bytes(b"\xff\xfe")
        invalid = self.source("bad", "tool_result", "bytes.bin")
        self.assertEqual(review.read_source(invalid, allowed_roots=[self.root])["reason"], "source_not_utf8")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires named pipes")
    def test_named_pipe_is_not_a_hanging_evidence_read(self):
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        source = {**self.sources[0], "path": str(fifo)}
        self.assertEqual(review.read_source(source, allowed_roots=[self.root])["reason"], "source_not_regular")

    def test_file_change_during_read_is_an_external_boundary_failure(self):
        original_read = os.read
        changed = False

        def changing_read(descriptor, size):
            nonlocal changed
            data = original_read(descriptor, size)
            if data and not changed:
                changed = True
                with (self.root / "after.json").open("a", encoding="utf-8") as handle:
                    handle.write(" changed")
            return data

        with mock.patch.object(review.os, "read", side_effect=changing_read):
            result = review.read_source(self.sources[1], allowed_roots=[self.root])
        self.assertEqual(result["reason"], "source_changed")

    def test_duplicate_or_invalid_source_ids_do_not_create_false_bindings(self):
        self.assertEqual(self.qualify(sources=self.sources * 2)["status"], "processing_failed")
        invalid = copy.deepcopy(self.sources)
        invalid[0]["source_id"] = ["not-an-id"]
        self.assertIn("invalid_source_identity", self.qualify(sources=invalid)["missing"])

    def test_malformed_value_and_nonfinite_assessment_are_not_guessed(self):
        for field, value in (("project_value", []), ("generalizable", "true"), ("privacy", {})):
            with self.subTest(field=field):
                bad = {**self.assessment, field: value}
                self.assertEqual(self.qualify(assessment=bad)["status"], "processing_failed")
        self.assertEqual(self.qualify(assessment={**self.assessment, "bad": float("nan")})["status"], "processing_failed")

    def test_invalid_knowledge_text_does_not_escape_as_exception(self):
        for draft in (DOCUMENT + "\0", DOCUMENT + "\ud800"):
            self.assertEqual(self.qualify(markdown=draft)["status"], "processing_failed")

    def test_context_is_bounded_and_does_not_silently_truncate_evidence(self):
        context = review.review_context(self.candidate, sources=self.sources,
                                        allowed_roots=[self.root], max_chars=10)
        self.assertEqual(context["status"], "needs_context")
        self.assertTrue(all("text" not in item for item in context["sources"]))
        normal = review.review_context(self.candidate, sources=self.sources,
                                       allowed_roots=(root for root in [self.root]))
        self.assertEqual(normal["status"], "ready")
        self.assertTrue(all(item["status"] == "read" for item in normal["sources"]))
        self.assertIn(review.digest(self.candidate), review.assessment_instructions(self.candidate))


if __name__ == "__main__":
    unittest.main()
