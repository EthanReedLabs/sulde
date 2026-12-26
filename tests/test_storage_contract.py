"""Storage discovery, compatibility receipts and no read-side creation."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools/kb-index'))
import storage
import document_store
from tests import test_kb_independent_store as fixtures


class StorageContractTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.home=Path(temporary.name)
        patch=mock.patch.dict(os.environ,{'SULDE_KB_HOME':str(self.home),'SULDE_STORAGE_CONFIG':'','SULDE_STORAGE_EXPECTED':'','SULDE_MCP_FORCE_CLI':''})
        patch.start();self.addCleanup(patch.stop)

    def test_default_and_explicit_missing_profile_have_distinct_behavior(self):
        self.assertEqual(storage.resolve().backend,'sqlite')
        with mock.patch.dict(os.environ,{'SULDE_STORAGE_CONFIG':str(self.home/'missing.json')}):
            with self.assertRaises(storage.StorageError):storage.resolve()
        self.assertFalse((self.home/'memory.db').exists())

    def test_configuration_discovery_never_imports_driver_and_never_prints_credentials(self):
        profile=self.home/'storage.json'
        secret='pos' 'tgresql://private-user:do-not-output@127.0.0.1/test'
        profile.write_text(json.dumps({'schema':'sulde-storage-v1','backend':'postgres','store_id':'test-only','dsn':secret}))
        profile.chmod(0o600)
        with mock.patch.dict(sys.modules,{'psycopg':None}):
            target=storage.resolve()
            self.assertNotIn('do-not-output',repr(target))
            self.assertNotIn('do-not-output',json.dumps(target.describe()))
            with self.assertRaisesRegex(storage.StorageError,'driver unavailable'):storage.connect_pg(target)
        self.assertFalse((self.home/'memory.db').exists())

    def test_mcp_memory_read_missing_database_creates_nothing(self):
        server=runpy.run_path(str(ROOT/'tools/kb-mcp/server.py'))
        with mock.patch.dict(server['memory_search'].__globals__,{'run_cli_json':mock.Mock(return_value=(None,server['tool_error']('missing')))}):
            result=server['memory_search']({'query':'never capture from a read'})
        self.assertTrue(result['isError'])
        self.assertFalse((self.home/'memory.db').exists())

    def test_mcp_direct_to_actual_cli_refuses_profile_change_in_same_request(self):
        server=runpy.run_path(str(ROOT/'tools/kb-mcp/server.py'))
        def failed_connection():
            (self.home/'storage.json').write_text(json.dumps({'schema':'sulde-storage-v1','backend':'sqlite','store_id':'different-store','routing_epoch':1}))
            raise OSError('injected direct read failure')
        backend=SimpleNamespace(connect_readonly=failed_connection)
        def actual_cli(*args,**kwargs):
            proc=subprocess.run([sys.executable,'-B',str(ROOT/'tools/kb-index/memory.py'),'search','test','--json','--skip-pending-embed'],
                                env=os.environ.copy(),capture_output=True,text=True, encoding='utf-8', errors='replace',timeout=8)
            return SimpleNamespace(ok=proc.returncode==0,returncode=proc.returncode,stdout=proc.stdout,stderr=proc.stderr,detail='',status='test')
        original=server['_direct_runtime']
        def runtime(name):return backend if name=='memory' else original(name)
        with mock.patch.dict(server['memory_search'].__globals__,{'_direct_runtime':runtime}),mock.patch.object(server['kb_cli'],'run_cli',side_effect=actual_cli):
            result=server['memory_search']({'query':'test'})
        self.assertTrue(result['isError'],result)
        self.assertIn('target changed',result['content'][0]['text'])
        self.assertEqual(os.environ['SULDE_STORAGE_EXPECTED'],'')
        self.assertFalse((self.home/'memory.db').exists())


class SQLitePublicationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.IndependentStoreTests('test_baseline_normal_control')
        self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.home=self.fixture.home
        with redirect_stdout(io.StringIO()):self.fixture.build()

    def test_op_receipt_replays_original_after_successor_revision(self):
        payload=json.loads(self.fixture.import_file(old_digest=self.fixture.digest()).read_text())
        with mock.patch.object(fixtures.builder,'TextEmbedding',fixtures.LocalEmbedding):
            first=fixtures.builder.build_index(ROOT,path=self.home/'kb.db',payload=payload,require_existing=True,op_key='sqlite-operation')
            old=document_store.read_document(self.home/'kb.db','work-model/example')
            later=json.loads(json.dumps(payload))
            later['documents'][0].update(content=old['content']+'\nLater valid revision.\n',expected_sha256=old['sha256'])
            fixtures.builder.build_index(ROOT,path=self.home/'kb.db',payload=later,require_existing=True,op_key='later-operation')
            with mock.patch.object(fixtures.builder,'TextEmbedding',side_effect=AssertionError('replay cannot embed')):
                replay=fixtures.builder.build_index(ROOT,path=self.home/'kb.db',payload=payload,require_existing=True,op_key='sqlite-operation')
        self.assertTrue(replay['already_committed'])
        self.assertEqual(replay['imports'],first['imports'])
        self.assertEqual(document_store.op_status(self.home/'kb.db','sqlite-operation')['state'],'committed')
        self.assertFalse(document_store.read_document(self.home/'kb.db','work-model/example',revision=old['revision'])['is_current'])
        self.assertEqual(document_store.read_document(self.home/'kb.db','work-model/example')['revision'],old['revision']+1)

    def test_reservation_is_stable_and_other_ordinary_writer_cannot_claim_it(self):
        identity=document_store.reserve_number(self.home/'kb.db','source-candidate','a'*64)
        self.assertEqual(identity,document_store.reserve_number(self.home/'kb.db','source-candidate','a'*64))
        other=document_store.reserve_number(self.home/'kb.db','source-candidate-2','b'*64)
        self.assertNotEqual(identity,other)
        with self.assertRaisesRegex(ValueError,'different content'):
            document_store.reserve_number(self.home/'kb.db','source-candidate','b'*64)
        with sqlite3.connect(self.home/'kb.db') as db:
            db.row_factory=sqlite3.Row
            with self.assertRaisesRegex(ValueError,'reserved'):
                document_store.check_reservations(db,[identity],{})
            document_store.check_reservations(db,[identity],{'reservations':{identity:{'reservation_key':'source-candidate','draft_digest':'a'*64}}})
