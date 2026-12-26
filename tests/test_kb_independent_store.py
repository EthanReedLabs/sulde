"""Database authority invariants; injected embeddings replace computation only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "kb-index"))
import build as builder
import document_store as store
from tests.synthetic_sedimentation import write_examples


class LocalEmbedding:
    def __init__(self, **_kwargs):
        pass

    def embed(self, texts):
        return [np.ones(4, dtype=np.float32) for _ in texts]


class IndependentStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.root = self.base / "package"
        self.path = Path("knowledge/work-model/example.md")
        self.write(self.root, self.path, self.markdown())
        self.env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)

    @staticmethod
    def markdown(suffix="", doc_id="work-model/example"):
        return (
            "---\n"
            f"doc_id: {doc_id}\ncontainer: work-model\nplatform: none\n"
            "summary: synthetic test document\n---\n# Database knowledge\n"
            f"## Rule\nPersistent original text. {suffix}\n"
        )

    @staticmethod
    def write(root, relative, content):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        (root / "knowledge" / "INDEX.md").write_text("fixture\n", encoding="utf-8")

    def build(self, root=None, *arguments, embedding=LocalEmbedding):
        with mock.patch.object(sys, "argv", ["build", "--repo-root", str(root or self.root), *arguments]), mock.patch.object(builder, "TextEmbedding", embedding):
            return builder.main()

    def rows(self, sql, args=()):
        with sqlite3.connect(self.home / "kb.db") as c:
            return c.execute(sql, args).fetchall()

    def get(self, doc_id="work-model/example", root=None):
        server = runpy.run_path(str(ROOT / "tools" / "kb-mcp" / "server.py"))
        with mock.patch.dict(server["kb_get"].__globals__, {"repo_root": lambda: root or self.root}):
            return server["kb_get"]({"doc_id": doc_id})

    def import_file(self, *, old_digest=None, content=None):
        _, examples = write_examples(self.base / "synthetic")
        body = content or examples["work-model/synthetic-range-0"].read_text().replace(
            "work-model/synthetic-range-0", "work-model/example")
        entry = {"source_path": self.path.as_posix(), "content": body,
                 "source_ref": "synthetic fixture; not production evidence"}
        if old_digest is not None:
            entry["expected_sha256"] = old_digest
        path = self.base / "import.json"
        path.write_text(json.dumps({"schema": "sulde-knowledge-import-v1", "documents": [entry]}))
        return path

    def digest(self):
        return self.rows("select sha256 from knowledge_documents where doc_id='work-model/example'")[0][0]

    def test_baseline_normal_control(self):
        self.assertEqual(self.build(), 0)
        response = self.get()
        self.assertFalse(response.get("isError"), response)
        self.assertEqual(json.loads(response["content"][0]["text"])["content"], self.markdown())

    def test_rebuild_with_package_missing_document_preserves_knowledge(self):
        self.assertEqual(self.build(), 0)
        old_package = self.base / "old-package"
        self.write(old_package, Path("knowledge/work-model/other.md"), self.markdown(doc_id="work-model/other"))
        self.assertEqual(self.build(old_package), 0)
        self.assertEqual(self.rows("select count(*) from chunks where doc_id=?", ("work-model/example",))[0][0], 2)

    def test_fulltext_is_available_without_installed_source(self):
        self.assertEqual(self.build(), 0)
        response = self.get(root=self.base / "no-such-package")
        self.assertFalse(response.get("isError"), response)
        self.assertEqual(json.loads(response["content"][0]["text"])["content"], self.markdown())

    def test_full_rebuild_without_any_package_corpus_uses_database_originals(self):
        self.build()
        digest = self.digest()
        empty_package = self.base / "no-corpus"
        empty_package.mkdir()
        self.assertEqual(self.build(empty_package, "--full"), 0)
        self.assertEqual(self.digest(), digest)
        self.assertEqual(self.rows("select count(*) from chunks"), [(2,)])

    def test_auto_sediment_reads_database_fulltext_without_source_file(self):
        self.build()
        script = runpy.run_path(str(ROOT / "scripts/kb/auto-sediment.py"))
        cli = script["KbIndexCli"](python=Path(sys.executable), root=ROOT / "tools/kb-index", home=self.home)
        render = script["render_hits"]
        with mock.patch.dict(render.__globals__, {"REPO_ROOT": self.base}):
            text = render([("symptom", [{"doc_id": "work-model/example", "source_path": self.path.as_posix()}])], cli)
        self.assertIn(self.markdown().strip(), text)

    def test_auto_sediment_rejects_damaged_authority_instead_of_old_package(self):
        self.build()
        self.build(None, "--ingest", str(self.import_file(old_digest=self.digest())))
        script = runpy.run_path(str(ROOT / "scripts/kb/auto-sediment.py"))
        cli = script["KbIndexCli"](python=Path(sys.executable), root=ROOT / "tools/kb-index", home=self.home)
        render = script["render_hits"]
        hits = [("symptom", [{"doc_id": "work-model/example", "source_path": self.path.as_posix()}])]
        with mock.patch.dict(render.__globals__, {"REPO_ROOT": self.root}):
            current = self.rows("select content from knowledge_documents")[0][0]
            self.assertIn(current.strip(), render(hits, cli))
            with sqlite3.connect(self.home / "kb.db") as c:
                c.execute("delete from meta where key='knowledge_store_schema'")
            with self.assertRaisesRegex(script["SedimentError"], "unreadable"):
                render(hits, cli)
            with sqlite3.connect(self.home / "kb.db") as c:
                c.execute("insert into meta values ('knowledge_store_schema', '1')")
                c.execute("drop table knowledge_revisions")
            with self.assertRaisesRegex(script["SedimentError"], "unreadable"):
                render(hits, cli)

    def test_curated_update_survives_older_package_and_full_rebuild(self):
        self.build()
        old_digest = self.digest()
        payload = self.import_file(old_digest=old_digest)
        self.assertEqual(self.build(None, "--ingest", str(payload)), 0)
        new_digest = self.digest()
        self.assertNotEqual(old_digest, new_digest)
        self.assertEqual(self.build(None, "--full"), 0)
        self.assertEqual(self.digest(), new_digest)
        self.assertEqual(self.rows("select count(*) from knowledge_revisions"), [(2,)])
        self.assertEqual(self.rows("select count(*) from chunks"), [(9,)])

    def test_import_cas_rejects_without_changing_current_or_history(self):
        self.build()
        before = self.digest()
        payload = self.import_file(old_digest="0" * 64)
        with self.assertRaisesRegex(store.StoreError, "CAS conflict"):
            self.build(None, "--ingest", str(payload))
        self.assertEqual(self.digest(), before)
        self.assertEqual(self.rows("select count(*) from knowledge_revisions"), [(1,)])

    def test_import_rejects_wrong_identity_and_duplicate_metadata(self):
        self.build()
        payload = self.import_file(old_digest=self.digest())
        data = json.loads(payload.read_text())
        before = self.digest()
        variants = [
            data["documents"][0]["content"].replace("doc_id: work-model/example", "doc_id: work-model/unrelated"),
            data["documents"][0]["content"].replace("doc_id: work-model/example", "doc_id: work-model/example\ndoc_id: work-model/example"),
        ]
        for body in variants:
            with self.subTest(body=body[:100]):
                data["documents"][0]["content"] = body
                payload.write_text(json.dumps(data))
                with self.assertRaisesRegex(store.StoreError, "identity/metadata"):
                    self.build(None, "--ingest", str(payload))
                self.assertEqual(self.digest(), before)

    def test_repeated_import_is_idempotent_even_with_original_expected_digest(self):
        self.build()
        payload = self.import_file(old_digest=self.digest())
        self.build(None, "--ingest", str(payload))
        self.build(None, "--ingest", str(payload))
        self.assertEqual(self.rows("select count(*) from knowledge_revisions"), [(2,)])

    def test_import_result_requires_formal_original_revision_and_index(self):
        self.build()
        payload_file = self.import_file(old_digest=self.digest())
        payload = json.loads(payload_file.read_text())
        database = self.home / "kb.db"
        self.assertEqual(store.verify_import(database, payload)["status"], "not_imported")
        self.build(None, "--ingest", str(payload_file))
        result = store.verify_import(database, payload)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["documents"][0]["revision"], 2)
        native = json.loads(self.get()["content"][0]["text"])
        self.assertEqual(native["sha256"], result["documents"][0]["sha256"])
        self.assertEqual(native["content"], payload["documents"][0]["content"])
        self.assertFalse(result["knowledge_write_performed"])
        cli = subprocess.run([sys.executable, "-B", str(ROOT / "tools/kb-index/document_store.py"),
            "--verify-import", str(payload_file), "--json"], capture_output=True, text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=10, encoding="utf-8", errors="replace")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout), result)
        self.build(None, "--ingest", str(payload_file))
        self.assertEqual(store.verify_import(database, payload), result)

    def test_import_readback_separates_index_failure_and_recovery_without_reimport(self):
        self.build()
        payload_file = self.import_file(old_digest=self.digest())
        self.build(None, "--ingest", str(payload_file))
        payload = json.loads(payload_file.read_text())
        database = self.home / "kb.db"
        before = self.rows("select * from knowledge_revisions")
        with sqlite3.connect(database) as connection:
            connection.execute("delete from vectors")
        partial = store.verify_import(database, payload)
        self.assertEqual(partial["status"], "index_incomplete")
        self.assertEqual(partial["originals"], "verified")
        self.assertEqual(partial["index"], "unverified")
        self.build(None, "--full")
        self.assertEqual(store.verify_import(database, payload)["status"], "complete")
        self.assertEqual(self.rows("select * from knowledge_revisions"), before)

    def test_review_without_solution_stays_rejected_by_import_and_result(self):
        self.build()
        payload_file = self.import_file(old_digest=self.digest())
        payload = json.loads(payload_file.read_text())
        body = payload["documents"][0]["content"]
        payload["documents"][0]["content"] = body.replace("## 正确做法", "## Removed solution")
        with self.assertRaisesRegex(store.StoreError, "quality contract"):
            store.verify_import(self.home / "kb.db", payload)
        with self.assertRaisesRegex(store.StoreError, "quality contract"):
            store.apply_import({}, payload)
        self.assertEqual(self.rows("select count(*) from knowledge_revisions"), [(1,)])

    def test_index_write_failure_rolls_back_original_and_history(self):
        self.build()
        before = self.digest()
        payload = self.import_file(old_digest=before)
        with mock.patch.object(builder, "insert_chunks", side_effect=sqlite3.OperationalError("injected disk full")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "disk full"):
                self.build(None, "--ingest", str(payload))
        self.assertEqual(self.digest(), before)
        self.assertEqual(self.rows("select count(*) from knowledge_revisions"), [(1,)])
        self.assertEqual(self.rows("select count(*) from chunks"), [(2,)])

    def test_embedding_failure_leaves_old_index_and_originals(self):
        self.build()
        before = self.digest()
        payload = self.import_file(old_digest=before)
        class FailingEmbedding(LocalEmbedding):
            def embed(self, _texts):
                raise RuntimeError("injected embedding failure")
        with self.assertRaisesRegex(RuntimeError, "embedding failure"):
            self.build(None, "--ingest", str(payload), embedding=FailingEmbedding)
        self.assertEqual(self.digest(), before)
        self.assertEqual(self.rows("select count(*) from chunks"), [(2,)])

    def test_concurrent_import_is_not_overwritten_by_prepared_build(self):
        self.build()
        payload_a = self.import_file(old_digest=self.digest())
        data_a = json.loads(payload_a.read_text())
        data_b = json.loads(payload_a.read_text())
        data_b["documents"][0]["content"] += "\nIndependent concurrent change.\n"
        payload_b = self.base / "b.json"
        payload_b.write_text(json.dumps(data_b))
        fixture = self
        class RacingEmbedding(LocalEmbedding):
            def embed(self, texts):
                fixture.build(None, "--ingest", str(payload_b))
                return super().embed(texts)
        with self.assertRaisesRegex(store.StoreError, "changed concurrently"):
            self.build(None, "--ingest", str(payload_a), embedding=RacingEmbedding)
        self.assertEqual(self.rows("select content from knowledge_documents")[0][0], data_b["documents"][0]["content"])
        self.assertNotEqual(data_a, data_b)

    def test_unreviewed_package_addition_is_not_implicitly_ingested(self):
        self.build()
        self.write(self.root, Path("knowledge/work-model/a.md"), self.markdown(doc_id="work-model/a"))
        self.build()
        self.assertEqual(self.rows("select doc_id from knowledge_documents"), [("work-model/example",)])

    def test_corrupt_original_never_falls_back_to_matching_package_file(self):
        self.build()
        with sqlite3.connect(self.home / "kb.db") as c:
            c.execute("update knowledge_documents set content=content || 'CORRUPTED'")
        response = self.get()
        self.assertTrue(response.get("isError"))
        self.assertIn("digest mismatch", response["content"][0]["text"])

    def test_migration_requires_complete_hash_exact_source(self):
        self.build()
        with sqlite3.connect(self.home / "kb.db") as c:
            c.execute("drop table knowledge_documents")
            c.execute("drop table knowledge_revisions")
            c.execute("delete from meta where key like 'knowledge_%'")
        self.write(self.root, self.path, self.markdown("changed after index"))
        with self.assertRaisesRegex(store.StoreError, "migration requires exact original"):
            self.build()
        self.assertEqual(self.rows("select count(*) from chunks"), [(2,)])
        self.assertEqual(self.rows("select count(*) from knowledge_documents"), [(0,)])

    def test_legacy_fallback_verifies_the_indexed_source_hash(self):
        self.build()
        with sqlite3.connect(self.home / "kb.db") as c:
            c.execute("delete from meta where key='knowledge_store_schema'")
            c.execute("drop table knowledge_documents")
            c.execute("drop table knowledge_revisions")
        self.assertFalse(self.get().get("isError"))
        self.write(self.root, self.path, self.markdown("changed"))
        self.assertTrue(self.get().get("isError"))

    def test_missing_migration_identity_is_not_treated_as_legacy(self):
        self.build()
        with sqlite3.connect(self.home / "kb.db") as c:
            c.execute("delete from meta where key='knowledge_store_schema'")
        self.assertTrue(self.get().get("isError"))
        with self.assertRaisesRegex(store.StoreError, "without migration identity"):
            self.build()

    def test_missing_history_table_is_not_silently_recreated(self):
        self.build()
        with sqlite3.connect(self.home / "kb.db") as c:
            c.execute("drop table knowledge_revisions")
        with self.assertRaisesRegex(store.StoreError, "incomplete knowledge store schema"):
            self.build()
        self.assertEqual(self.rows("select name from sqlite_master where name='knowledge_revisions'"), [])
        self.assertTrue(self.get().get("isError"))

    def test_dry_run_is_byte_identical_and_does_not_create_absent_database(self):
        self.assertEqual(self.build(None, "--dry-run"), 0)
        self.assertFalse((self.home / "kb.db").exists())
        self.build()
        before = (self.home / "kb.db").read_bytes()
        payload = self.import_file(old_digest=self.digest())
        self.assertEqual(self.build(None, "--ingest", str(payload), "--dry-run"), 0)
        self.assertEqual((self.home / "kb.db").read_bytes(), before)

    def test_full_rebuild_refuses_incomplete_original_store(self):
        self.build()
        with sqlite3.connect(self.home / "kb.db") as c:
            c.execute("delete from knowledge_documents")
        with self.assertRaisesRegex(store.StoreError, "delete authoritative knowledge"):
            self.build(None, "--full")
        self.assertEqual(self.rows("select count(*) from chunks"), [(2,)])

    def test_truncated_embedding_batch_is_rejected_before_commit(self):
        self.build()
        before = self.digest()
        payload = self.import_file(old_digest=before)
        class ShortEmbedding(LocalEmbedding):
            def embed(self, _texts):
                return []
        with self.assertRaisesRegex(store.StoreError, "embedding count"):
            self.build(None, "--ingest", str(payload), embedding=ShortEmbedding)
        self.assertEqual(self.digest(), before)


if __name__ == "__main__":
    unittest.main()
