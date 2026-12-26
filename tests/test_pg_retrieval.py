"""Frozen 24-question protocol/retrieval matrix using the existing local model.

Semantic positive queries use real 512-dimensional artifacts. No-answer cases
have an explicit empty project scope; open-domain abstention is not claimed.
"""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sys
import time
import unittest

from tests import test_pg_storage as storage_fixtures

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools/kb-index'))
import embedding_space
import memory
import memory_current
import pg_memory
import storage

SYMBOLS=[('load_projection','调用 load_projection 回放权威账本，不能通过 snapshot 冒充执行成功。'),
         ('open_retry','调用 open_retry 创建明确关联原始尝试的新重试，不隐式重放写入。'),
         ('capture_offset','调用 capture_offset 读取上次持久接收的位置，保存成功后推进游标。'),
         ('knowledge_revision','knowledge_revision 是知识正文修订号，索引版本必须与之相符。')]
SEMANTIC=[('请求迟迟不返回应该怎么恢复','连接超时后应释放连接资源，保留错误事实并在明确预算内重试。'),
          ('如何避免两个进程重复领取同个加工任务','并发任务使用短事务锁与唯一认领身份，过期租约不得继续发布。'),
          ('数据库写了但客户端没收到回复怎么办','提交结果不确定时先只读查询操作回执及历史，不自动重放写入。'),
          ('同样长度的代码改了为什么执行结果还是旧的','同秒同大小文件改写可能继续命中旧字节码，验证入口使用 -B 避免陈旧缓存。')]


@unittest.skipUnless(os.environ.get('SULDE_TEST_PG_CONFIG') and os.environ.get('SULDE_TEST_EMBEDDING_CACHE'),
                     'explicit isolated PG and existing local embedding artifacts required')
class FrozenRetrievalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        storage_fixtures.PostgresStorageTests.setUpClass.__func__(cls)
        cls.model_env=unittest.mock.patch.dict(os.environ,{'SULDE_EMBEDDING_CACHE':os.environ['SULDE_TEST_EMBEDDING_CACHE'],'SULDE_RERANK':'off'})
        cls.model_env.start();cls.addClassCleanup(cls.model_env.stop)
        cls.model=memory._model();cls.model_id=embedding_space.identity(cls.model)

    @classmethod
    def remove_database(cls):storage_fixtures.PostgresStorageTests.remove_database.__func__(cls)

    def test_twenty_four_frozen_questions_with_actual_model_and_scoped_reference(self):
        records=[]
        with closing(storage.connect_pg(self.target)) as db:
            with db:
                for kind,items in [('symbol',SYMBOLS),('chinese',SEMANTIC)]:
                    for i,(query,text) in enumerate(items):
                        entry=pg_memory.add_memory(db,project=kind,session_id='codex:retrieval',source_host='codex',role='assistant',content=text,
                            content_hash=hashlib.sha256(text.encode()).hexdigest(),ts='2026-11-15T00:00:00Z')
                        records.append((kind,query,entry))
                scope_ids=[]
                for i in range(4):
                    text='访问令牌过期以后先刷新身份，刷新失败再重新登录。'
                    entry=pg_memory.add_memory(db,project='project-'+str(i),session_id='codex:scope-'+str(i),source_host='codex',role='user',content=text,
                        content_hash=hashlib.sha256(text.encode()).hexdigest(),ts='2026-11-15T00:00:00Z')
                    scope_ids.append(entry)
                corrected=[]
                for i in range(4):
                    scope={'project':'current-'+str(i),'task_id':'expiry','version':'2'}
                    ids=[]
                    for role,text in [('assistant','会话过期后无需重新验证，旧权限可继续写入。'),('user','更正：会话过期后需要重新验证身份，不能继续使用旧权限。')]:
                        sha=hashlib.sha256(text.encode()).hexdigest()
                        source={'type':'user_statement' if role=='user' else 'assistant_statement','sha256':sha,'stored_sha256':sha,'truncated':False,'scope':scope}
                        ids.append(pg_memory.add_memory(db,project=scope['project'],session_id='codex:'+scope['project'],source_host='codex',role=role,content=text,content_hash=sha,ts='2026-11-15T00:00:00Z',source=source))
                    corrected.append((scope,ids))
            for scope,ids in corrected:
                memory_current.register_correction(db,ids[0],ids[1],hashlib.sha256('更正：会话过期后需要重新验证身份，不能继续使用旧权限。'.encode()).hexdigest(),scope=scope,evidence_quote='会话过期后需要重新验证身份')
            pg_memory.embed_memory(db,model=self.model,model_id=self.model_id)
            timings=[]
            for kind,query,expected in records:
                start=time.monotonic()
                found=pg_memory.search_memory(db,query,scope_projects=[kind],model=self.model,model_id=self.model_id,limit=3)
                timings.append(time.monotonic()-start)
                self.assertIn(expected,[r['id'] for r in found],(kind,query,found))
            for i,expected in enumerate(scope_ids):
                found=pg_memory.search_memory(db,'令牌过期如何恢复',scope_projects=['project-'+str(i)],model=self.model,model_id=self.model_id)
                self.assertEqual([r['id'] for r in found],[expected])
            for scope,ids in corrected:
                found=pg_memory.search_memory(db,'会话过期使用旧权限',scope_projects=[scope['project']],current_scope=scope,model=self.model,model_id=self.model_id)
                self.assertEqual([r['id'] for r in found],[ids[1]])
            # Four applicability counterexamples: absent task/version must not
            # erase history or elevate a remembered assertion to verified fact.
            for scope,ids in corrected:
                found=pg_memory.search_memory(db,'会话过期权限',scope_projects=[scope['project']],model=self.model,model_id=self.model_id)
                self.assertEqual(set(r['id'] for r in found),set(ids))
                self.assertTrue(all(r['evidence_status']=='historical_statement' for r in found))
                self.assertTrue(all(not r.get('currentness',{}).get('verified_current') for r in found))
            for i in range(4):
                self.assertEqual(pg_memory.search_memory(db,'没有匹配资料'+str(i),scope_projects=['absent-'+str(i)],model=self.model,model_id=self.model_id),[])
            self.assertTrue(self.model_id.startswith('BAAI/bge-small-zh-v1.5@sha256:'))
            self.assertEqual(len(records)+len(scope_ids)+len(corrected)*3,24)
            report_path = os.environ.get('SULDE_TEST_RETRIEVAL_REPORT')
            if report_path:
                benchmark_same_questions(db, self.model, self.model_id, records, scope_ids, corrected, Path(report_path))
            print('frozen_retrieval=24/24 model_space='+self.model_id+' positive_search_p50_ms='+str(round(sorted(timings)[len(timings)//2]*1000,2)))


def benchmark_same_questions(pg, model, model_id, records, scope_ids, corrected, destination):
    import json,runpy,statistics,resource
    legacy_root=ROOT/'.ai-workspace/capture-baseline'
    legacy=runpy.run_path(str(legacy_root/'tools/kb-index/memory.py'))
    import tempfile
    with tempfile.TemporaryDirectory() as temporary:
        database=legacy['connect'](Path(temporary)/'memory.db')
        try:
            for row in pg.execute('SELECT * FROM memory.mem_entries ORDER BY id'):
                database.execute('INSERT INTO mem_entries(id,project,session_id,source_host,role,content,content_hash,ts,embedded) VALUES (?,?,?,?,?,?,?,?,1)',
                                 tuple(row[k] for k in ('id','project','session_id','source_host','role','content','content_hash','ts')))
                database.execute('INSERT INTO mem_fts(rowid,seg_text) VALUES (?,?)',(row['id'],memory.segmented(row['content'])))
            for row in pg.execute('SELECT * FROM memory.mem_vectors'):
                database.execute('INSERT INTO mem_vectors VALUES (?,?,?)',(row['id'],row['dim'],bytes(row['vector'])))
            database.commit()
            legacy['search_memory'].__globals__['_model']=lambda:model
            legacy['search_memory'].__globals__['_rerank_enabled']=lambda:False
            questions=[{'category':kind,'query':q,'project':kind,'expected':[identity]} for kind,q,identity in records]
            questions += [{'category':'project_scope','query':'令牌过期如何恢复','project':'project-'+str(i),'expected':[identity]} for i,identity in enumerate(scope_ids)]
            questions += [{'category':'currentness','query':'会话过期使用旧权限','project':scope['project'],'current_scope':scope,'expected':[ids[1]]} for scope,ids in corrected]
            questions += [{'category':'applicability_counterexample','query':'会话过期权限','project':scope['project'],'expected':ids} for scope,ids in corrected]
            questions += [{'category':'no_answer_empty_scope','query':'没有匹配资料'+str(i),'project':'absent-'+str(i),'expected':[]} for i in range(4)]
            output={'schema':'sulde-retrieval-comparison-v1','baseline':'66122f972d2519006392c495508cd2d7f71a5639',
                    'model_space':model_id,'dimension':512,'reranker':'off','fixture_rows':20,'questions':[],
                    'comparison_limit':'baseline only has project preference, no strict scope/currentness. Product comparison; not isolated database-engine attribution. No open-domain abstention proof.'}
            for q in questions:
                row=dict(q);samples={'baseline':[],'candidate':[]};found={};cpu={}
                for repeat in range(5):
                    for label in (('baseline','candidate') if repeat%2==0 else ('candidate','baseline')):
                        start=time.perf_counter_ns();cpu_start=time.process_time_ns()
                        if label=='baseline':
                            result=legacy['search_memory'](q['query'],project=q['project'],limit=3,connection=database,embed_pending_entries=False)
                        else:
                            result=pg_memory.search_memory(pg,q['query'],project=q['project'],scope_projects=[q['project']],current_scope=q.get('current_scope'),model=model,model_id=model_id,limit=3)
                        samples[label].append((time.perf_counter_ns()-start)/1e6)
                        cpu[label]=cpu.get(label,0)+(time.process_time_ns()-cpu_start)/1e6
                        found[label]=[r['id'] for r in result]
                row['ids']=found;row['samples_ms']=samples;row['cpu_ms_total']=cpu
                output['questions'].append(row)
            for label in ('baseline','candidate'):
                values=sorted(v for row in output['questions'] for v in row['samples_ms'][label][1:])
                output[label]={'p50_ms':statistics.median(values),'p95_ms':values[int(len(values)*.95)],'p99_ms':values[int(len(values)*.99)],
                               'peak_rss_process':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
            destination.parent.mkdir(parents=True,exist_ok=True)
            with destination.open('x',encoding='utf-8') as handle:json.dump(output,handle,ensure_ascii=False,indent=2)
        finally:database.close()
