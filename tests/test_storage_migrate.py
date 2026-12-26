"""Consistent SQLite snapshots and opt-in real PostgreSQL migration/restore."""
from __future__ import annotations

import hashlib
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import runpy
import sqlite3
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid


ROOT = Path(__file__).resolve().parents[1]
migrate = SimpleNamespace(**runpy.run_path(str(ROOT / "tools/kb-index/storage_migrate.py")))
memory = SimpleNamespace(**runpy.run_path(str(ROOT / "tools/kb-index/memory.py")))
storage = migrate.storage


@contextmanager
def sqlite_db(path):
    with closing(sqlite3.connect(path)) as connection:
        with connection:
            yield connection


@contextmanager
def pg_db(target, **kwargs):
    with closing(storage.connect_pg(target, **kwargs)) as connection:
        with connection:
            yield connection


def source_files(directory):
    home = Path(directory) / "source"
    home.mkdir()
    database = home / "memory.db"
    with sqlite_db(database) as c:
        memory.create_schema(c)
        for ident in (7, 900):
            c.execute("INSERT INTO mem_entries(id,project,session_id,source_host,role,content,content_hash,ts,embedded) "
                      "VALUES (?,?,?,'codex','assistant',?,?,?,1)",
                      (ident, "fixture", "codex:fixture", f"observation {ident}", f"legacy-hash-{ident}", "2026-01-01T00:00:00Z"))
        c.execute("INSERT INTO mem_entry_sources VALUES (7,?)", (json.dumps({"kind": "agent_statement", "task_id": "t1"}),))
        c.execute("INSERT INTO mem_capture_state VALUES ('fixture/session.jsonl',17)")
        c.execute("INSERT INTO mem_entities VALUES ('A','组件','2026-01-01T00:00:00Z')")
        c.execute("INSERT INTO mem_entities VALUES ('B','组件','2026-01-01T00:00:00Z')")
        c.execute("INSERT INTO mem_edges(id,src,rel,dst,entry_id,extracted_by,confidence,ts) "
                  "VALUES (42,'A','depends','B',7,'codex',0.9,'2026-01-01T00:00:00Z')")
        c.execute("INSERT INTO mem_vectors VALUES (7,2,?)", (struct.pack("<ff", 0.25, 0.75),))
        c.execute("INSERT INTO mem_annotation_receipts VALUES ('request-hash','{}','{}','2026-01-01T00:00:00Z')")
        runpy.run_path(str(ROOT / "tools/kb-index/memory_current.py"))["initialize"](c)
        c.execute("INSERT INTO mem_corrections VALUES ('correction-hash',7,900,'old-sha','new-sha','corrects',"
                  "'fixture','t1','1','{}','fixture unresolved relation','inconclusive','fixture','2026-01-01T00:00:00Z')")
    knowledge = home / "kb.db"
    with sqlite_db(knowledge) as c:
        c.executescript("""
        CREATE TABLE knowledge_documents(doc_id TEXT PRIMARY KEY,source_path TEXT UNIQUE NOT NULL,sha256 TEXT NOT NULL,
          content TEXT NOT NULL,origin TEXT NOT NULL,source_ref TEXT NOT NULL,revision INTEGER NOT NULL,updated_at TEXT NOT NULL);
        CREATE TABLE knowledge_revisions(doc_id TEXT NOT NULL,revision INTEGER NOT NULL,source_path TEXT NOT NULL,sha256 TEXT NOT NULL,
          content TEXT NOT NULL,origin TEXT NOT NULL,source_ref TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(doc_id,revision));
        CREATE TABLE chunks(chunk_id TEXT PRIMARY KEY,doc_id TEXT,title TEXT,section TEXT,role TEXT,container TEXT,platform TEXT,
          problem_type TEXT,evidence_status TEXT,source_path TEXT,text TEXT);
        CREATE TABLE vectors(chunk_id TEXT PRIMARY KEY,dim INTEGER,emb BLOB);
        CREATE TABLE edges(src_doc_id TEXT,dst_doc_id TEXT,rel TEXT,PRIMARY KEY(src_doc_id,dst_doc_id,rel));
        CREATE TABLE manifest(path TEXT PRIMARY KEY,sha256 TEXT);
        CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
        """)
        from tests.test_memory_review import DOCUMENT
        import document_store
        from common import chunks_for
        for revision in (1,2):
            content=DOCUMENT.replace('tech-docs/consumer-contract-example','tech-docs/a')+f"\nPreserved revision {revision}.\n"
            item=document_store.original('knowledge/tech-docs/a.md',content,'curated','fixture',revision)
            c.execute("INSERT INTO knowledge_revisions VALUES (?,?,?,?,?,?,?,?)",
                      (item.document.doc_id,revision,'knowledge/tech-docs/a.md',item.document.sha256,item.content,'curated','fixture','2026-01-01T00:00:00Z'))
        c.execute("INSERT INTO knowledge_documents VALUES (?,?,?,?,?,?,?,?)",
                  (item.document.doc_id,'knowledge/tech-docs/a.md',item.document.sha256,item.content,'curated','fixture',2,'2026-01-01T00:00:00Z'))
        for chunk in chunks_for(item.document):
            c.execute("INSERT INTO chunks VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      tuple(getattr(chunk,k) for k in ('chunk_id','doc_id','title','section','role','container','platform','problem_type','evidence_status','source_path','text')))
            c.execute('INSERT INTO vectors VALUES (?,?,?)',(chunk.chunk_id,2,struct.pack('<ff',.5,.5)))
        c.execute('INSERT INTO manifest VALUES (?,?)',('knowledge/tech-docs/a.md',item.document.sha256))
        c.executemany("INSERT INTO meta VALUES (?,?)", (("schema_version", "3"), ("knowledge_revision", "2"), ("knowledge_store_schema", "1")))
    state = runpy.run_path(str(ROOT / "scripts/kb/distill_state.py"))["Store"](home)
    with sqlite_db(database) as c:
        c.row_factory = sqlite3.Row
        row = dict(c.execute("SELECT * FROM mem_entries WHERE id=7").fetchone())
    state.enqueue_rows([row], scan_to=900)
    job = state.claim(now=100)
    state.finish(job["work_key"], job["lease_token"], {"entities": [], "edges": [], "lessons": []}, now=101)
    qualifications = runpy.run_path(str(ROOT / "scripts/kb/sediment_state.py"))["State"](home)
    claim = qualifications.reserve_call(hashlib.sha256(b"fixture-candidate").hexdigest(),
                                        hashlib.sha256(b"fixture-source").hexdigest(), wake_id="fixture-wake", now=100)
    qualifications.finish(claim, "needs_evidence", result={"fixture": "no model was called"}, now=101)
    return {"memory": database, "knowledge": knowledge}


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.environment = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.root)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.old_config = os.environ.pop("SULDE_STORAGE_CONFIG", None)
        self.addCleanup(lambda: os.environ.update({"SULDE_STORAGE_CONFIG": self.old_config}) if self.old_config is not None else None)
        self.sources = source_files(self.root)

    def snapshot(self, name="snapshot"):
        return migrate.snapshot_sqlite(self.sources, self.root / name, source_store_id="source-one")

    def test_backup_api_captures_committed_wal_and_preserves_pk_hash_and_fts_manifest(self):
        connection = sqlite3.connect(self.sources["memory"])
        self.addCleanup(connection.close)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("UPDATE mem_capture_state SET byte_offset=100")
        connection.commit()
        manifest = self.snapshot()
        self.assertEqual(manifest["consistency"], "per_sqlite_file_only")
        tables = manifest["sources"]["memory"]["tables"]
        self.assertEqual(tables["mem_entries"]["count"], 2)
        self.assertIn("[900]", tables["mem_entries"]["rows"])
        self.assertTrue(tables["mem_fts"]["derived"])
        with sqlite_db(self.root / "snapshot/memory.sqlite") as c:
            self.assertEqual(c.execute("SELECT byte_offset FROM mem_capture_state").fetchone()[0], 100)
        self.assertEqual(migrate.preflight(self.root / "snapshot")["status"], "ready")

    def test_nul_and_invalid_utf8_are_rejected_without_replacing_source(self):
        for value, code, name in (("bad\0value", "nul_text", "nul"), (None, "invalid_utf8", "utf8")):
            with sqlite_db(self.sources["memory"]) as c:
                if value is None:
                    c.execute("UPDATE mem_entries SET content=CAST(X'80' AS TEXT) WHERE id=7")
                else:
                    c.execute("UPDATE mem_entries SET content=? WHERE id=7", (value,))
            before = migrate.file_hash(self.sources["memory"])
            with self.assertRaises(migrate.MigrationError) as caught:
                self.snapshot(name)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(migrate.file_hash(self.sources["memory"]), before)
            self.assertFalse((self.root / name / "sealed.json").exists())

    def test_incompatible_vector_is_a_preflight_blocker_not_silently_dropped(self):
        with sqlite_db(self.sources["memory"]) as c:
            c.execute("UPDATE mem_vectors SET dim=3 WHERE id=7")
        self.snapshot()
        result = migrate.preflight(self.root / "snapshot")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["blockers"], [{"code": "invalid_vector_dimension"}])

    def test_modified_or_incomplete_snapshot_is_not_accepted(self):
        self.snapshot()
        with sqlite_db(self.root / "snapshot/memory.sqlite") as c:
            c.execute("DELETE FROM mem_capture_state")
        self.assertEqual(migrate.preflight(self.root / "snapshot")["blockers"], [{"code": "snapshot_digest_mismatch"}])
        self.assertEqual(migrate.preflight(self.root / "missing")["blockers"], [{"code": "unsealed_bundle"}])


@unittest.skipUnless(os.environ.get("SULDE_TEST_PG_CONFIG"), "explicit isolated PostgreSQL fixture required")
class RealMigrationTests(unittest.TestCase):
    snapshot = SnapshotTests.snapshot

    def setUp(self):
        SnapshotTests.setUp(self)
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        self.pg, self.sql = psycopg, sql
        fixture = Path(os.environ["SULDE_TEST_PG_CONFIG"]).resolve()
        with mock.patch.dict(os.environ, {"SULDE_STORAGE_CONFIG": str(fixture)}):
            self.server = storage.resolve()
        self.make_conninfo = make_conninfo
        self.target = self.new_target()

    def new_target(self):
        name = "migration_" + uuid.uuid4().hex
        try:
            with self.pg.connect(self.server.dsn, autocommit=True, connect_timeout=5) as c:
                c.execute(self.sql.SQL("CREATE DATABASE {}").format(self.sql.Identifier(name)))
        except Exception:
            raise RuntimeError("authorized isolated PostgreSQL fixture unavailable") from None
        def cleanup():
            with self.pg.connect(self.server.dsn, autocommit=True, connect_timeout=5) as c:
                c.execute(self.sql.SQL("DROP DATABASE {} WITH (FORCE)").format(self.sql.Identifier(name)))
        self.addCleanup(cleanup)
        home = self.root / name
        home.mkdir()
        config = home / "storage.json"
        config.write_text(json.dumps({"schema": "sulde-storage-v1", "backend": "postgres", "store_id": name,
                                     "dsn": self.make_conninfo(self.server.dsn, dbname=name)}))
        config.chmod(0o600)
        with mock.patch.dict(os.environ, {"SULDE_STORAGE_CONFIG": str(config)}):
            target = storage.resolve(home=home)
        storage.ensure_pg(target)
        return target

    def test_real_copy_delta_deletion_history_offsets_graph_unknown_vectors_and_idempotency(self):
        self.snapshot()
        plan = migrate.migrate(self.root / "snapshot", self.target, run_id="run-1", dry_run=True)
        self.assertEqual(plan["status"], "schema_initialization_required")
        self.assertFalse(plan["applied"])
        import pg_store
        with pg_db(self.target, readonly=True) as c:
            self.assertIsNone(c.execute("SELECT to_regclass('curation.migration_runs') AS name").fetchone()["name"])
            self.assertIsNone(c.execute("SELECT to_regclass('curation.distill_jobs') AS name").fetchone()["name"])
        first = migrate.migrate(self.root / "snapshot", self.target, run_id="run-1")
        self.assertGreater(first["inserted"], 10)
        self.assertIn('Preserved revision 2',pg_store.read_document(self.target,'tech-docs/a')['content'])
        self.assertIn('Preserved revision 1',pg_store.read_document(self.target,'tech-docs/a',revision=1)['content'])
        repeated = migrate.migrate(self.root / "snapshot", self.target, run_id="run-1")
        self.assertEqual((repeated["inserted"], repeated["updated"], repeated["deleted"]), (0, 0, 0))
        with pg_db(self.target, readonly=True) as c:
            self.assertEqual(c.execute("SELECT content_hash FROM memory.mem_entries WHERE id=7").fetchone()["content_hash"], "legacy-hash-7")
            vector = c.execute("SELECT model_id,embedding,vector FROM memory.mem_vectors WHERE id=7").fetchone()
            self.assertEqual(vector["model_id"], "unknown")
            self.assertIsNone(vector["embedding"])
            self.assertEqual(bytes(vector["vector"]), struct.pack("<ff", 0.25, 0.75))
            self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM knowledge.knowledge_revisions").fetchone()["n"], 2)
            correction = c.execute("SELECT * FROM memory.mem_corrections").fetchone()
            self.assertEqual((correction["relation_sha256"], correction["status"]), ("correction-hash", "inconclusive"))
            self.assertEqual(c.execute("SELECT status FROM curation.qualifications").fetchone()["status"], "needs_evidence")
            self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM curation.qualification_budget").fetchone()["n"], 3)
        with sqlite_db(self.sources["memory"]) as c:
            c.execute("UPDATE mem_entries SET content='edited existing row' WHERE id=7")
            c.execute("DELETE FROM mem_entries WHERE id=900")
            c.execute("UPDATE mem_capture_state SET byte_offset=99")
            c.execute("UPDATE mem_edges SET confidence=0.8 WHERE id=42")
        self.snapshot("delta")
        with self.assertRaises(migrate.MigrationError) as caught:
            migrate.migrate(self.root / "delta", self.target, run_id="run-1", final=True)
        self.assertEqual(caught.exception.code, "writers_not_drained")
        final = migrate.migrate(self.root / "delta", self.target, run_id="run-1", final=True, writers_drained=True)
        self.assertGreaterEqual(final["updated"], 3)
        self.assertEqual(final["deleted"], 1)
        with pg_db(self.target, readonly=True) as c:
            self.assertEqual(c.execute("SELECT byte_offset FROM memory.mem_capture_state").fetchone()["byte_offset"], 99)
            self.assertEqual(c.execute("SELECT confidence FROM memory.mem_edges WHERE id=42").fetchone()["confidence"], 0.8)
            self.assertIsNone(c.execute("SELECT 1 FROM memory.mem_entries WHERE id=900").fetchone())
            self.assertGreaterEqual(c.execute("SELECT COUNT(*) AS n FROM curation.migration_source_map").fetchone()["n"], 10)

    def test_failed_delta_rolls_back_and_lost_response_is_read_back_same_run(self):
        self.snapshot()
        def injected(stage):
            if stage == "after_delta":
                raise RuntimeError("injected before commit")
        with self.assertRaises(RuntimeError):
            migrate.migrate(self.root / "snapshot", self.target, run_id="run-1", failpoint=injected)
        with pg_db(self.target, readonly=True) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM memory.mem_entries").fetchone()["n"], 0)
        def lost(stage):
            if stage == "after_commit":
                raise RuntimeError("injected response loss")
        with self.assertRaises(RuntimeError):
            migrate.migrate(self.root / "snapshot", self.target, run_id="run-1", failpoint=lost)
        again = migrate.migrate(self.root / "snapshot", self.target, run_id="run-1")
        self.assertEqual(again["inserted"], 0)
        with self.assertRaises(migrate.MigrationError) as caught:
            migrate.migrate(self.root / "snapshot", self.target, run_id="run-2")
        self.assertEqual(caught.exception.code, "nonempty_target_requires_same_run")

    def test_pg_backup_restores_actual_rows_and_sequences_and_rejects_missing_components(self):
        self.snapshot()
        migrate.migrate(self.root / "snapshot", self.target, run_id="run-1")
        backup = migrate.backup_postgres(self.target, self.root / "pg-backup")
        other = self.new_target()
        result = migrate.restore_postgres(self.root / "pg-backup", other)
        self.assertEqual(result["status"], "restored_verified")
        self.assertEqual(result["table_counts"]["memory.mem_entries"], 2)
        with pg_db(other) as c:
            row = c.execute("INSERT INTO memory.mem_entries(project,session_id,source_host,role,content,content_hash,ts) "
                            "VALUES ('p','s','codex','assistant','new','new-hash','2026-01-01T00:00:00Z') RETURNING id").fetchone()
            self.assertGreater(row["id"], 900)
        component = self.root / "pg-backup" / backup["tables"]["memory.mem_entries"]["file"]
        component.write_text("[]")
        with self.assertRaises(migrate.MigrationError) as caught:
            migrate.restore_postgres(self.root / "pg-backup", other)
        self.assertEqual(caught.exception.code, "backup_component_digest_mismatch")

    def test_new_pg_write_is_not_overwritten_by_source_delta(self):
        self.snapshot()
        migrate.migrate(self.root / "snapshot", self.target, run_id="run-1")
        with pg_db(self.target) as c:
            c.execute("UPDATE memory.mem_entries SET content='new pg fact' WHERE id=7")
        with self.assertRaises(migrate.MigrationError) as caught:
            migrate.migrate(self.root / "snapshot", self.target, run_id="run-1")
        self.assertEqual(caught.exception.code, "target_changed_since_copy")
        with pg_db(self.target, readonly=True) as c:
            self.assertEqual(c.execute("SELECT content FROM memory.mem_entries WHERE id=7").fetchone()["content"], "new pg fact")

    def test_delta_table_boundary_prevents_concurrent_pg_write_from_being_overwritten(self):
        import threading,time
        self.snapshot()
        migrate.migrate(self.root/"snapshot",self.target,run_id="run-1")
        with sqlite_db(self.sources['memory']) as c:
            c.execute("UPDATE mem_entries SET content='source delta' WHERE id=7")
        self.snapshot('delta-concurrent')
        original=migrate.migrate.__globals__['_write_row']
        started,done=threading.Event(),threading.Event()
        failures=[]
        def writer():
            try:
                with pg_db(self.target) as c:
                    c.execute("SET lock_timeout='5s'")
                    started.set()
                    c.execute("UPDATE memory.mem_entries SET content='later pg write' WHERE id=7")
            except Exception as error:failures.append(error)
            finally:done.set()
        thread=None
        def boundary(connection,table,primary,row):
            nonlocal thread
            if table=='memory.mem_entries' and row['id']==7:
                thread=threading.Thread(target=writer);thread.start()
                self.assertTrue(started.wait(2))
                deadline=time.monotonic()+2
                with pg_db(self.target,readonly=True) as reader:
                    while time.monotonic()<deadline:
                        waiting=reader.execute("SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock' AND query LIKE 'UPDATE memory.mem_entries%' ").fetchone()
                        if waiting:break
                        time.sleep(.01)
                self.assertTrue(waiting,'writer must actually wait at PostgreSQL lock boundary')
                self.assertFalse(done.is_set())
            return original(connection,table,primary,row)
        try:
            with mock.patch.dict(migrate.migrate.__globals__,{'_write_row':boundary}):
                migrate.migrate(self.root/'delta-concurrent',self.target,run_id='run-1')
        finally:
            if thread:thread.join(6)
        self.assertFalse(failures)
        self.assertTrue(done.is_set())
        with pg_db(self.target,readonly=True) as c:
            self.assertEqual(c.execute('SELECT content FROM memory.mem_entries WHERE id=7').fetchone()['content'],'later pg write')

    def test_actual_sqlite_writer_operation_receipt_migrates(self):
        with sqlite_db(self.sources['knowledge']) as c:
            c.execute('CREATE TABLE knowledge_operations(op_key TEXT PRIMARY KEY,import_digest TEXT NOT NULL,state TEXT NOT NULL,result_json TEXT)')
            c.execute('INSERT INTO knowledge_operations VALUES (?,?,?,?)',('source-op','a'*64,'committed','{"documents":[]}'))
        self.snapshot()
        self.assertEqual(migrate.preflight(self.root/'snapshot')['status'],'ready')
        migrate.migrate(self.root/'snapshot',self.target,run_id='run-1')
        with pg_db(self.target,readonly=True) as c:
            row=c.execute("SELECT * FROM knowledge.operations WHERE op_key='source-op'").fetchone()
            self.assertEqual(row['state'],'committed')
            self.assertEqual(row['import_digest'],'a'*64)


    def test_restore_preserves_destination_routing_epoch(self):
        self.snapshot()
        migrate.migrate(self.root/'snapshot',self.target,run_id='run-1')
        migrate.backup_postgres(self.target,self.root/'source-backup')
        other=self.new_target()
        config=other.home/'storage.json'
        data=json.loads(config.read_text());data['routing_epoch']=2
        config.write_text(json.dumps(data));config.chmod(0o600)
        other=storage.resolve(other.home,config_path=config)
        with closing(storage.connect_pg(other,verify=False)) as c,c:
            c.execute("UPDATE curation.store_meta SET value='2' WHERE key='routing_epoch'")
        restored=migrate.restore_postgres(self.root/'source-backup',other)
        self.assertEqual(restored['status'],'restored_verified')
        with pg_db(other,readonly=True) as c:
            self.assertEqual(c.execute("SELECT value FROM curation.store_meta WHERE key='routing_epoch'").fetchone()['value'],'2')

    def test_first_copy_rechecks_empty_target_after_writer_before_table_lock(self):
        self.snapshot()
        original=migrate.migrate.__globals__['_ensure_extra']
        entered=False
        def concurrent_write(connection,target,tables):
            nonlocal entered
            result=original(connection,target,tables)
            if not entered:
                entered=True
                # An ordinary writer wins before migration acquires its table
                # boundary. It is not part of the declared source set.
                with pg_db(target) as writer:
                    writer.execute("INSERT INTO memory.mem_entries(id,project,session_id,source_host,role,content,content_hash,ts) VALUES (777,'new','codex:new','codex','user','new independent fact','new-sha','unknown')")
            return result
        with mock.patch.dict(migrate.migrate.__globals__,{'_ensure_extra':concurrent_write}):
            with self.assertRaises(migrate.MigrationError) as caught:
                migrate.migrate(self.root/'snapshot',self.target,run_id='run-1')
        self.assertEqual(caught.exception.code,'nonempty_target_requires_same_run')
        with pg_db(self.target,readonly=True) as c:
            self.assertEqual(c.execute('SELECT content FROM memory.mem_entries WHERE id=777').fetchone()['content'],'new independent fact')
            self.assertIsNone(c.execute('SELECT 1 FROM memory.mem_entries WHERE id=7').fetchone())


if __name__ == "__main__":
    unittest.main()
