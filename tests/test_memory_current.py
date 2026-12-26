"""Correction scope/source integrity and derived recall behavior, using real stores."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/kb-index"))
import memory
import memory_current as current

SOURCE = runpy.run_path(str(ROOT / "hooks/lib/memory_source.py"))
RECALL = runpy.run_path(str(ROOT / "hooks/lib/mem_recall.py"))
SCOPE = {"project": "p", "task_id": "orders", "version": "v2"}


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.db = memory.connect(memory.initialize(self.home / "memory.db"))
        self.addCleanup(self.db.close)

    def add(self, text, *, role="user", scope=SCOPE, project="p"):
        source = SOURCE["message_source"](text, role, 4000, scope=scope)
        identity = memory.add_entry(self.db, project=project, session_id="codex:fixture", source_host="codex",
            role=role, content=text, ts="2026-11-15T00:00:00Z", source=source)
        self.db.commit()
        return identity, source["sha256"]

    def pair(self, *, role="user", scope=SCOPE):
        old, _ = self.add("The old orders requirement says timeout is not available.", scope=scope)
        new_text = "Correction: replace the old orders requirement; this task must use the bounded timeout policy."
        new, digest = self.add(new_text, role=role, scope=scope)
        return old, new, digest, new_text

    def register(self, pair, **kwargs):
        old, new, digest, quote = pair
        return current.register_correction(self.db, old, new, digest, scope=SCOPE, evidence_quote=quote, **kwargs)

    def test_scoped_user_correction_is_usable_without_turning_it_into_verified_fact(self):
        pair = self.pair()
        before = [tuple(row) for row in self.db.execute("SELECT * FROM mem_entries ORDER BY id")]
        self.db.rollback()
        result = self.register(pair)
        self.assertEqual(result["status"], "source_bound_user_declaration")
        self.assertFalse(result["verified_current"])
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), {pair[0]})
        projection = current.read_projection(self.db, [pair[0]], scope=SCOPE)[pair[0]]
        self.assertEqual(projection["currentness"], "superseded")
        self.assertEqual(projection["replacement_entry_id"], pair[1])
        self.assertFalse(projection["verified_current"])
        after = [tuple(row) for row in self.db.execute("SELECT * FROM mem_entries ORDER BY id")]
        self.assertEqual(before, after)

    def test_truncated_user_prefix_cannot_hide_complete_history(self):
        pair=self.pair()
        row=self.db.execute('SELECT source_json FROM mem_entry_sources WHERE entry_id=?',(pair[1],)).fetchone()
        source=json.loads(row['source_json']);source['truncated']=True
        self.db.execute('UPDATE mem_entry_sources SET source_json=? WHERE entry_id=?',(json.dumps(source),pair[1]));self.db.commit()
        result=self.register(pair)
        self.assertEqual(result['status'],'declared')
        self.assertEqual(current.exclusions(self.db,scope=SCOPE),set())

    def test_other_task_version_and_unspecified_scope_never_hide_history(self):
        pair = self.pair()
        self.register(pair)
        self.assertEqual(current.exclusions(self.db, scope={**SCOPE, "task_id": "refunds"}), set())
        self.assertEqual(current.exclusions(self.db, scope={**SCOPE, "version": "v1"}), set())
        self.assertEqual(current.exclusions(self.db), set())
        label = current.read_projection(self.db, [pair[0]])[pair[0]]
        self.assertEqual(label["currentness"], "scoped_correction_declared")
        self.assertFalse(label["applicable"])

    def test_new_assistant_completion_cannot_supersede_old_result(self):
        pair = self.pair(role="assistant")
        result = self.register(pair)
        self.assertEqual(result["status"], "declared")
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), set())
        self.assertIn("not_independent_evidence", result["reason"])

    def test_newer_completion_text_alone_never_creates_a_correction(self):
        old, _ = self.add("The task still requires timeout recovery work.")
        self.add("The timeout task has now completed successfully.", role="assistant")
        self.assertEqual(current.read_projection(self.db, [old], scope=SCOPE), {})
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), set())

    def test_explicit_retraction_and_cross_version_transition_are_scoped(self):
        old, _ = self.add("The old requirement only applied to release v1.", scope={**SCOPE, "version": "v1"})
        quote = "Withdrawal: retire the earlier requirement for release v2 of this task."
        new, digest = self.add(quote)
        scope = {**SCOPE, "previous_version": "v1"}
        current.register_correction(self.db, old, new, digest, relation="retracts", scope=scope, evidence_quote=quote)
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), {old})
        self.assertEqual(current.exclusions(self.db, scope={**SCOPE, "version": "v1"}), set())
        self.assertEqual(current.read_projection(self.db, [old], scope=SCOPE)[old]["currentness"], "retracted")

    def test_scope_unknown_and_missing_quote_remain_declared(self):
        pair = self.pair(scope=None)
        result = self.register(pair)
        self.assertEqual(result["status"], "declared")
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), set())
        self.db.rollback()
        complete_old, _ = self.add("A bounded explicit previous rule.")
        complete_new, digest = self.add("A different source alone is insufficient for correction.")
        result = current.register_correction(self.db, complete_old, complete_new, digest, scope=SCOPE)
        self.assertEqual(result["reason"], "explicit_correction_quote_unavailable")

    def test_source_change_disables_derived_exclusion_and_preserves_relation(self):
        pair = self.pair()
        self.register(pair)
        with self.db:
            self.db.execute("UPDATE mem_entries SET content='The source body changed unexpectedly.' WHERE id=?", (pair[1],))
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), set())
        self.assertEqual(self.db.execute("SELECT count(*) FROM mem_corrections").fetchone()[0], 1)

    def test_source_metadata_or_relation_mutation_is_detected(self):
        pair = self.pair()
        self.register(pair)
        source = memory.entry_source(self.db, pair[1])
        self.db.rollback()
        with self.db:
            self.db.execute("UPDATE mem_entry_sources SET source_json=? WHERE entry_id=?",
                (json.dumps({**source, "event_id":"unexpected replacement identity"}), pair[1]))
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), set())
        self.db.rollback()
        with self.db:
            self.db.execute("UPDATE mem_entry_sources SET source_json=? WHERE entry_id=?", (json.dumps(source), pair[1]))
            self.db.execute("UPDATE mem_corrections SET evidence_quote='Correction:'")
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), set())

    def test_new_source_bound_registration_does_not_conflict_with_unqualified_predecessor(self):
        pair = self.pair()
        old, new, digest, quote = pair
        current.register_correction(self.db, old, new, digest, scope=SCOPE)
        current.register_correction(self.db, old, new, digest, scope=SCOPE, evidence_quote=quote)
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), {old})
        self.assertEqual(self.db.execute("SELECT count(*) FROM mem_corrections").fetchone()[0], 2)

    def test_distinct_explicit_versions_are_not_a_global_conflict(self):
        old, _ = self.add("The original v1 requirement remains part of historical context.", scope={**SCOPE,"version":"v1"})
        for version in ("v2", "v3"):
            quote = f"Correction: a replacement policy applies to the explicit {version} task version."
            new, digest = self.add(quote, scope={**SCOPE,"version":version})
            current.register_correction(self.db, old, new, digest,
                scope={**SCOPE,"version":version,"previous_version":"v1"}, evidence_quote=quote)
        self.assertEqual(current.read_projection(self.db, [old])[old]["currentness"], "multiple_scoped_corrections")
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), {old})

    def test_conflicting_declarations_and_cycles_do_not_choose_latest(self):
        pair = self.pair()
        self.register(pair)
        self.db.rollback()
        third, digest = self.add("Correction: another incompatible policy declared for the same task.")
        current.register_correction(self.db, pair[0], third, digest, scope=SCOPE,
            evidence_quote="Correction: another incompatible policy declared for the same task.")
        self.assertEqual(current.exclusions(self.db, scope=SCOPE), set())
        self.assertEqual(current.read_projection(self.db, [pair[0]], scope=SCOPE)[pair[0]]["currentness"], "conflicting_corrections")
        self.db.rollback()
        a, digest_a = self.add("Correction: source A explicitly changes the policy.")
        b, digest_b = self.add("Correction: source B explicitly changes the policy.")
        current.register_correction(self.db, a, b, digest_b, scope=SCOPE, evidence_quote="Correction: source B explicitly changes the policy.")
        current.register_correction(self.db, b, a, digest_a, scope=SCOPE, evidence_quote="Correction: source A explicitly changes the policy.")
        self.assertFalse(current.exclusions(self.db, scope=SCOPE) & {a, b})
        self.assertEqual(current.read_projection(self.db, [a], scope=SCOPE)[a]["currentness"], "cyclic_corrections")

    def test_duplicate_registration_is_idempotent_and_cross_project_is_rejected(self):
        pair = self.pair()
        first, second = self.register(pair), self.register(pair)
        self.assertEqual(first["relation_sha256"], second["relation_sha256"])
        self.assertTrue(second["replayed"])
        other, digest = self.add("Correction: a different project cannot replace this rule.", project="other")
        with self.assertRaises(ValueError):
            current.register_correction(self.db, pair[0], other, digest, scope=SCOPE)
        self.assertEqual(self.db.execute("SELECT count(*) FROM mem_corrections").fetchone()[0], 1)

    def test_wrong_digest_rejected_and_empty_read_does_not_create_derived_tables(self):
        pair = self.pair()
        self.assertEqual(current.read_projection(self.db, [pair[0]]), {})
        self.assertIsNone(self.db.execute("SELECT name FROM sqlite_master WHERE name='mem_corrections'").fetchone())
        self.db.rollback()
        with self.assertRaises(ValueError):
            current.register_correction(self.db, pair[0], pair[1], "0" * 64, scope=SCOPE)
        self.assertIsNone(self.db.execute("SELECT name FROM sqlite_master WHERE name='mem_corrections'").fetchone())


class RecallCurrentnessTests(unittest.TestCase):
    def test_low_increment_process_never_demotes_user_constraint(self):
        user = {"id": 1, "role": "user", "project": "p", "score": .6,
                "content": "我会先检查订单处理路径，必须保留用户明确的私有约束。"}
        process = {"id": 2, "role": "assistant", "project": "p", "score": .99,
                   "content": "我会先检查当前代码与相关调用链，然后整理下一步工作。"}
        self.assertEqual(SOURCE["recall_value"](user)["weight"], 1.)
        self.assertEqual(SOURCE["recall_value"](process)["kind"], "low_increment_process")
        results = RECALL["select_recall_items"]("请检查订单与原有私有约束", "p", [process, user])
        self.assertEqual([item["id"] for item in results], [1, 2])

    def test_applied_correction_is_not_injected_as_current_and_unknown_scope_is_labelled(self):
        raw = {"id": 1, "role": "assistant", "project": "p", "score": .9,
               "content": "The earlier task still has an unresolved timeout limitation."}
        applied = {**raw, "currentness": {"currentness": "superseded", "applicable": True}}
        unknown = {**raw, "id": 2, "currentness": {"currentness": "scoped_correction_declared", "applicable": False}}
        result = RECALL["select_recall_items"]("Check the earlier timeout limitation", "p", [applied, unknown])
        self.assertEqual([item["id"] for item in result], [2])

    def test_task_scope_only_comes_from_explicit_payload(self):
        self.assertEqual(SOURCE["capture_scope"]({"session_id": "task-like", "timestamp": "v2"}, "p"), {})
        self.assertEqual(SOURCE["capture_scope"]({"memory_scope": SCOPE}, "p"), SCOPE)
        self.assertEqual(SOURCE["capture_scope"]({"task_id": "orders", "task_version": "v2"}, "p"), SCOPE)
        self.assertEqual(SOURCE["capture_scope"]({"memory_scope": SCOPE}, "other"), {})


if __name__ == "__main__":
    unittest.main()
