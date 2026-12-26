"""Actual PostgreSQL transaction and protocol tests. Synthetic embedding boundary."""
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest import mock
import uuid

from tests import test_distill_postgres as fixtures
from tests.test_memory_review import DOCUMENT
from tests.test_memory_publish_postgres import TinyEmbedding

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools/kb-index'))
import storage
import pg_store
import document_store


@unittest.skipUnless(os.environ.get('SULDE_TEST_PG_CONFIG'), 'explicit disposable PostgreSQL fixture required')
class PostgresStorageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PostgresCoverageTests.setUpClass.__func__(cls)

    @classmethod
    def remove_database(cls):
        fixtures.PostgresCoverageTests.remove_database.__func__(cls)

    def setUp(self):
        self.home = type(self).home / uuid.uuid4().hex
        self.home.mkdir()
        self.target = self.storage.resolve(self.home)
        self.identity = 'tech-docs/consumer-' + self.home.name[:12]
        content = DOCUMENT.replace('tech-docs/consumer-contract-example', self.identity)
        self.payload = {'schema': 'sulde-knowledge-import-v1', 'documents': [
            {'source_path': 'knowledge/'+self.identity+'.md', 'content': content, 'source_ref':'isolated-test-evidence'}]}

    def ingest(self, **kwargs):
        return pg_store.ingest(ROOT, self.payload, target=self.target, embedding_model=TinyEmbedding(), **kwargs)

    def test_rollback_has_no_partial_original_index_receipt_or_job_completion(self):
        binding = pg_store.prepare_publication(self.target, work_key=self.home.name, qualification={'status':'qualified'})
        def failure(connection):
            raise RuntimeError('injected before receipt')
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            self.ingest(op_key=self.home.name, work_binding=binding, failpoint=failure)
        self.assertEqual(pg_store.op_status(self.target, self.home.name)['state'], 'not_found')
        with closing(storage.connect_pg(self.target, readonly=True)) as connection:
            self.assertIsNone(connection.execute('SELECT 1 FROM knowledge.knowledge_documents WHERE doc_id=%s',(self.identity,)).fetchone())
            job = connection.execute('SELECT status FROM curation.publish_jobs WHERE work_key=%s',(self.home.name,)).fetchone()
            self.assertEqual(job['status'],'qualified')
        result = self.ingest(op_key=self.home.name, work_binding=binding)
        self.assertTrue(result['applied_this_call'])
        with closing(storage.connect_pg(self.target, readonly=True)) as connection:
            row = connection.execute('SELECT result_json FROM curation.publish_jobs WHERE work_key=%s',(self.home.name,)).fetchone()
            self.assertEqual(json.loads(row['result_json']), result)

    def test_committed_history_replays_before_stale_job_and_current_document_cas(self):
        key = self.home.name
        binding = pg_store.prepare_publication(self.target,work_key=key,qualification={'status':'qualified'})
        initial = self.ingest(op_key=key,work_binding=binding)
        old = pg_store.read_document(self.target,self.identity)
        newer = json.loads(json.dumps(self.payload))
        newer['documents'][0].update(content=old['content']+'\nFollowup independent revision.\n', expected_sha256=old['sha256'])
        pg_store.ingest(ROOT,newer,target=self.target,embedding_model=TinyEmbedding(),op_key=key+'-v2')
        # Invalid current lease/qualification must not turn an old committed fact into a retry.
        replay = self.ingest(op_key=key,work_binding={'work_key':'missing','owner':'expired'})
        self.assertEqual(replay['documents'], initial['documents'])
        self.assertTrue(replay['already_committed'])
        self.assertFalse(replay['applied_this_call'])
        self.assertEqual(pg_store.read_document(self.target,self.identity)['revision'],2)
        self.assertFalse(pg_store.read_document(self.target,self.identity,revision=1)['is_current'])
        with self.assertRaisesRegex(ValueError,'different content'):
            pg_store.ingest(ROOT,newer,target=self.target,op_key=key)

    def test_stale_worker_qualification_cancel_and_expired_lease_write_nothing(self):
        for case in ('owner','revision','cancelled','expired'):
            key = self.home.name+'-'+case
            binding = pg_store.prepare_publication(self.target,work_key=key,qualification={'status':'qualified'})
            target = self.target
            class ChangeAfterEmbedding(TinyEmbedding):
                def embed(self, texts):
                    result = list(super().embed(texts))
                    with closing(storage.connect_pg(target)) as connection,connection:
                        if case=='owner':
                            connection.execute('UPDATE curation.publish_jobs SET owner=%s WHERE work_key=%s',('new-owner',key))
                        elif case=='revision':
                            connection.execute('UPDATE curation.publish_jobs SET qualification_revision=2 WHERE work_key=%s',(key,))
                        elif case=='cancelled':
                            connection.execute("UPDATE curation.publish_jobs SET status='cancelled' WHERE work_key=%s",(key,))
                        else:
                            connection.execute("UPDATE curation.publish_jobs SET lease_until=now()-interval '1 second' WHERE work_key=%s",(key,))
                    return iter(result)
            with self.assertRaises(ValueError):
                pg_store.ingest(ROOT,self.payload,target=target,embedding_model=ChangeAfterEmbedding(),op_key=key,work_binding=binding)
            self.assertEqual(pg_store.op_status(self.target,key)['state'],'not_found')
        with closing(storage.connect_pg(self.target,readonly=True)) as connection:
            self.assertIsNone(connection.execute('SELECT 1 FROM knowledge.knowledge_documents WHERE doc_id=%s',(self.identity,)).fetchone())

    def test_number_reservations_concurrent_and_same_identity_conflict(self):
        found, errors = [], []
        def reserve(key):
            try: found.append(pg_store.reserve_number(self.target,key,'a'*64))
            except Exception as error: errors.append(error)
        ts = [threading.Thread(target=reserve,args=(self.home.name+str(i),)) for i in range(2)]
        for t in ts:t.start()
        for t in ts:t.join(10)
        self.assertFalse(errors)
        self.assertEqual(len(set(found)),2)
        replay = pg_store.reserve_number(self.target,self.home.name+'0','a'*64)
        self.assertIn(replay,found)
        with self.assertRaisesRegex(ValueError,'different content'):
            pg_store.reserve_number(self.target,self.home.name+'0','b'*64)

    def test_two_processes_prepared_before_commit_return_one_original_receipt(self):
        payload_file = self.home/'import.json'
        payload_file.write_text(json.dumps(self.payload))
        child = self.home/'writer.py'
        child.write_text('''import json,pathlib,sys,time
sys.path.insert(0,sys.argv[1])
import pg_store,storage
class Model:
 sulde_model_id="fixture:tiny-v1"
 def embed(self,texts):
  pathlib.Path(sys.argv[4]).write_text("ready")
  deadline=time.monotonic()+10
  while not pathlib.Path(sys.argv[5]).exists():
   if time.monotonic()>deadline: raise RuntimeError("barrier timeout")
   time.sleep(.01)
  return iter([[.1,.2,.3,.4] for _ in texts])
result=pg_store.ingest(pathlib.Path(sys.argv[2]),json.loads(pathlib.Path(sys.argv[3]).read_text()),target=storage.resolve(),embedding_model=Model(),op_key=sys.argv[6])
print(json.dumps(result))
''')
        ready = [self.home/f'ready{i}' for i in range(2)]
        procs = [subprocess.Popen([sys.executable,'-B',str(child),str(ROOT/'tools/kb-index'),str(ROOT),str(payload_file),str(ready[i]),str(ready[1-i]),self.home.name],
                                  env=os.environ.copy(),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True, encoding='utf-8', errors='replace') for i in range(2)]
        outputs=[]
        try:
            for proc in procs:
                out,err=proc.communicate(timeout=20)
                self.assertEqual(proc.returncode,0,err)
                outputs.append(json.loads(out))
        finally:
            for proc in procs:
                if proc.poll() is None:proc.kill();proc.wait()
        self.assertEqual(sum(r['applied_this_call'] for r in outputs),1)
        self.assertEqual(outputs[0]['documents'],outputs[1]['documents'])
        self.assertEqual(pg_store.read_document(self.target,self.identity)['revision'],1)

    def test_kb_only_role_cannot_read_private_memory(self):
        from psycopg import sql
        role='kb_reader_'+uuid.uuid4().hex
        with closing(storage.connect_pg(self.target)) as connection,connection:
            connection.execute(sql.SQL('CREATE ROLE {}').format(sql.Identifier(role)))
            connection.execute(sql.SQL('GRANT USAGE ON SCHEMA knowledge TO {}').format(sql.Identifier(role)))
            connection.execute(sql.SQL('GRANT SELECT ON ALL TABLES IN SCHEMA knowledge TO {}').format(sql.Identifier(role)))
        try:
            with closing(storage.connect_pg(self.target)) as connection:
                connection.execute(sql.SQL('SET ROLE {}').format(sql.Identifier(role)))
                connection.execute('SELECT count(*) FROM knowledge.knowledge_documents').fetchone()
                with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                    connection.execute('SELECT count(*) FROM memory.mem_entries')
        finally:
            with closing(storage.connect_pg(self.target)) as connection,connection:
                connection.execute(sql.SQL('DROP OWNED BY {}').format(sql.Identifier(role)))
                connection.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))

    def test_actual_mcp_stdio_and_cli_read_write_same_store_without_db_files(self):
        provider_dir = self.home/'boundary'
        provider_dir.mkdir()
        (provider_dir/'fastembed.py').write_text("""class TextEmbedding:
 sulde_model_id="fixture:tiny-v1"
 def __init__(self, **kwargs): pass
 def embed(self,texts): return iter([[.1,.2,.3,.4] for _ in texts])
 def query_embed(self,text): return iter([[.1,.2,.3,.4]])
""")
        environment={**os.environ, 'SULDE_KB_HOME':str(self.home), 'PYTHONPATH':str(provider_dir),
                     'SULDE_MCP_OBSERVE_INITIALIZE':'0','SULDE_MCP_BACKEND':'direct','PYTHONDONTWRITEBYTECODE':'1'}
        operation=self.home.name+'-mcp'
        messages=[{'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2024-11-05','capabilities':{},'clientInfo':{'name':'isolated-verifier','version':'1'}}},
                  {'jsonrpc':'2.0','method':'notifications/initialized'},
                  {'jsonrpc':'2.0','id':2,'method':'tools/list'},
                  {'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'kb_ingest','arguments':{'documents':self.payload['documents'],'op_key':operation}}},
                  {'jsonrpc':'2.0','id':4,'method':'tools/call','params':{'name':'kb_ingest_status','arguments':{'op_key':operation}}},
                  {'jsonrpc':'2.0','id':5,'method':'tools/call','params':{'name':'kb_get','arguments':{'doc_id':self.identity,'revision':1}}},
                  {'jsonrpc':'2.0','id':6,'method':'tools/call','params':{'name':'kb_search','arguments':{'query':'consumer contract'}}},
                  {'jsonrpc':'2.0','id':7,'method':'tools/call','params':{'name':'kb_status','arguments':{}}}]
        proc=subprocess.run([sys.executable,'-B',str(ROOT/'tools/kb-mcp/server.py')],input=''.join(json.dumps(m)+'\n' for m in messages),
                            env=environment,capture_output=True,text=True, encoding='utf-8', errors='replace',timeout=25)
        self.assertEqual(proc.returncode,0,proc.stderr)
        results={r['id']:r for line in proc.stdout.splitlines() if 'id' in (r:=json.loads(line))}
        def result(i):
            value=results[i]['result']
            self.assertFalse(value.get('isError'),value)
            return json.loads(value['content'][0]['text'])
        self.assertIn('kb_ingest_status',{t['name'] for t in results[2]['result']['tools']})
        self.assertEqual(result(3)['backend'],'postgres')
        self.assertEqual(result(4)['state'],'committed')
        self.assertEqual(result(5)['doc_id'],self.identity)
        self.assertEqual(result(7)['store_id'],self.target.store_id)
        self.assertTrue(result(6))
        for entry,args in [('document_store.py',[self.identity,'--json','--revision','1']),
                           ('document_store.py',['--op-key',operation,'--json']),
                           ('search.py',['consumer contract','--json'])]:
            proc=subprocess.run([sys.executable,'-B',str(ROOT/'tools/kb-index'/entry),*args],env=environment,capture_output=True,text=True, encoding='utf-8', errors='replace',timeout=15)
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertTrue(json.loads(proc.stdout))
        self.assertFalse((self.home/'kb.db').exists())
        self.assertFalse((self.home/'memory.db').exists())

    def test_retained_writer_fails_on_profile_epoch_change_without_sqlite_fallback(self):
        profile=self.home/'storage.json'
        data=json.loads(self.target.config_path.read_text())
        profile.write_text(json.dumps(data));profile.chmod(0o600)
        selected=storage.resolve(self.home,config_path=profile)
        db=storage.connect_pg(selected)
        try:
            data['routing_epoch']=1
            profile.write_text(json.dumps(data));profile.chmod(0o600)
            with self.assertRaisesRegex(storage.StorageError,'routing changed'):
                db.execute("INSERT INTO memory.mem_capture_state VALUES ('stale',1)")
        finally:db.close()
        self.assertFalse((self.home/'memory.db').exists())

    def test_receipt_commits_after_fast_miss_before_current_cas_reads_successor(self):
        self.ingest(op_key=self.home.name+'-v1')
        first=pg_store.read_document(self.target,self.identity)
        self.payload['documents'][0].update(content=first['content']+'\nVersion two.\n', expected_sha256=first['sha256'])
        operation=self.home.name+'-v2'
        actual_op=pg_store._op
        armed=True
        def race(connection,key):
            nonlocal armed
            snapshot=actual_op(connection,key)
            if key==operation and armed and snapshot['state']=='not_found':
                armed=False
                self.ingest(op_key=operation)
                second=pg_store.read_document(self.target,self.identity)
                later=json.loads(json.dumps(self.payload))
                later['documents'][0].update(content=second['content']+'\nVersion three.\n', expected_sha256=second['sha256'])
                pg_store.ingest(ROOT,later,target=self.target,embedding_model=TinyEmbedding(),op_key=self.home.name+'-v3')
            return snapshot
        with mock.patch.object(pg_store,'_op',side_effect=race):
            result=self.ingest(op_key=operation)
        self.assertTrue(result['already_committed'])
        self.assertEqual(result['documents'][0]['revision'],2)
        self.assertEqual(pg_store.read_document(self.target,self.identity)['revision'],3)
