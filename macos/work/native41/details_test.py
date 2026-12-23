"""Synthetic stdio packets for WorkBuddy P1, plus isolated native CLI /context."""
from pathlib import Path
from types import SimpleNamespace as Obj,ModuleType
import tempfile,sys,time,queue,unittest,shutil

D=Path(__file__).resolve().parent
if len(sys.argv)>1 and sys.argv[1].endswith('.command'):
    p=Path(sys.argv.pop(1)).resolve()
    src=p.read_text()
else:
    from details41 import patch
    p=D/'base.command'
    src=patch(p.read_text())
m=ModuleType('detail_backend')
m.__file__=str(p)
exec(compile(src,str(p),'exec'),vars(m))

def response(total=2048,limit=32768,key='unit'):
    return dict(type='control_response',response=dict(request_id=key,subtype='success',
        response={'totalTokens':total,'maxTokens':limit,'memoryFiles':['sensitive']}))

class Detail(unittest.TestCase):
    def setUp(self):
        self.st=Obj(session='local')
        self.buf=[]
        self.t=Obj(st=self.st,check=lambda:None,emit=self.buf.append,started=time.monotonic())
        self.ev=m.NativeEvents(self.t)
        self.job=Obj(turn=self.t,ev=self.ev,st=self.st,session=self.st.session,folder=D,inbox=queue.Queue(),
                     request=lambda k:'unit',_native_usage41=False)
        self.t.job=self.job

    def rec(self):
        m._d41_record(self.job,dict(status='complete',ok=True,tools=len(self.ev.uses),
            completed=sum(self.ev.results.values()),errors=0))
    def show(self,msg='工具详情'):
        return m.details41_action(self.t,msg)
    def params(self,name,data,tid='tid',parent=False):
        self.ev._use(dict(id=tid,name=name,input=data),parent)
    def done(self,e,final=True):
        m._d41_collect(self.job,e,True,final,'sample')
        self.rec()

    def test_query_unknown(self):
        self.assertIsNone(self.show('你好'))
        self.assertIn('暂无',self.show('/usage'))
        self.assertIn('/progress',m._PROGRESS)

    def test_merge_tool_packets(self):
        self.params('Read',{})
        req=dict(subtype='can_use_tool',tool_name='Read',tool_use_id='tid',input=dict(file_path=str(D/'sample.txt'),offset=7,limit=3))
        self.ev.feed(dict(type='control_request',request=req))
        self.ev.feed(dict(type='control_request',request=req))
        self.ev._result(dict(tool_use_id='tid',content='sensitive'))
        self.rec()
        self.assertEqual(''.join(self.buf).count('参数 #'),1)
        self.assertIn('sample.txt',self.show())
        self.assertIn('起始行 7',self.show())
        self.assertIn('最多读取行数 3',self.show())
        self.assertNotIn('sensitive',self.show())
        self.assertNotIn(str(D),self.show())

    def test_paths(self):
        for i,path in enumerate(['../sensitive.txt','/private/sensitive.txt','.env.sensitive','token-sensitive.txt','<sensitive>','auth-sensitive.txt','~/.ssh/sensitive']):
            self.params('Read',dict(file_path=path),tid=str(i))
        self.rec()
        self.assertNotIn('sensitive',self.show()+''.join(self.buf))

    def test_command_redacted(self):
        self.params('Bash',dict(command='echo sensitive',description='sensitive',timeout=2300))
        self.ev._result(dict(tool_use_id='tid',is_error=True,content='Exit code 17\ncredentials=sensitive'))
        self.rec()
        self.assertIn('2300 毫秒',self.show('/tools-detail'))
        self.assertIn('退出码 17',self.show())
        self.assertNotIn('sensitive',self.show()+''.join(self.buf))

    def test_private_edit(self):
        self.params('Edit',dict(file_path='safe.txt',old_string='sensitive',new_string='sensitive!'))
        self.params('Grep',dict(pattern='sensitive'),tid='two')
        self.params('AskUserQuestion',dict(questions=[dict(question='sensitive')]),tid='three')
        self.rec()
        self.assertNotIn('sensitive',self.show()+''.join(self.buf))
        self.assertIn('替换 10 字符',self.show())
        self.assertIn('检索模式 9 字符',self.show())
        self.assertIn('共 1 题',self.show())

    def test_nested_statistics(self):
        self.params('Agent',dict(prompt='sensitive'))
        self.params('Task',dict(prompt='sensitive'),tid='second',parent=True)
        for k in ('task_started','task_progress','task_notification'):
            self.ev.feed(dict(type='system',subtype=k,task_id='sensitive',usage=dict(tool_uses=2,total_tokens=134,duration_ms=1200),
                              description='sensitive',status='completed'))
        self.rec()
        self.assertNotIn('sensitive',self.show()+''.join(self.buf))
        for part in ('工具 2 次','134 tokens','1.2 秒','已完成','子代理工具'):
            self.assertIn(part,self.show())

    def test_recent_only(self):
        for i in range(70):self.params('Read',dict(offset=i),tid=str(i))
        self.rec()
        self.assertNotIn('工具 #1 ·',self.show())
        self.assertIn('工具 #70 ·',self.show())
        self.assertEqual(len(m._d41_rows(self.ev,4)),4)
        self.assertIn('等待结果',m._d41_rows(self.ev,4)[0])

    def test_stale(self):
        self.params('Read',dict(file_path='visible.txt'))
        self.rec()
        self.st.session='other'
        self.assertNotIn('visible',self.show())

    def test_wrong_session_no_record(self):
        self.st.session='other'
        self.rec()
        self.assertFalse(hasattr(self.st,'_detail41'))

    def test_native_usage(self):
        self.done(dict(usage=dict(input_tokens=3456,output_tokens=83,cache_read_input_tokens=77,cache_creation_input_tokens=123),
                       duration_api_ms=4000,total_cost_usd=0.019,num_turns=2))
        for msg in ('/usage','/stats','/cost','用量统计','费用统计'):
            for part in ('3,456','83','77','123','4.0 秒','0.019','不代表实际账单'):
                self.assertIn(part,self.show(msg))

    def test_invalid_usage(self):
        self.done(dict(usage=dict(input_tokens=-10,output_tokens=True,cache_read_input_tokens='sensitive'),
                       duration_api_ms=False,total_cost_usd=float('nan')))
        for word in ('nan','sensitive','-10','True'):self.assertNotIn(word,self.show('/usage'))
        self.assertIn('未返回 token',self.show('/usage'))
        self.assertIn('未提供费用',self.show('/usage'))

    def test_usage_not_double_counted(self):
        self.done(dict(usage=dict(input_tokens=201)),False)
        self.done(dict(usage=dict(input_tokens=500)))
        self.assertIn('输入 500',self.show('/cost'))
        self.assertNotIn('701',self.show('/cost'))

    def test_context_command_preserves_last_tool(self):
        self.params('Read',dict(limit=3))
        self.done(dict(usage=dict(input_tokens=35)))
        self.job._query41=True
        self.job._native_usage41=True
        self.job.inbox.put(response())
        self.job.ev=m.NativeEvents(self.t)
        self.done(dict(usage=dict(input_tokens=0)))
        self.assertIn('2,048 / 32,768',self.show('/context-info'))
        self.assertIn('输入 35',self.show('/usage'))
        self.assertIn('Read',self.show())

    def test_meter_categories(self):
        self.job._native_usage41=True
        for n in [27000,3500]:
            a=response(n)
            a['response']['response']['categories']=[{'name':'System tools','tokens':7000},{'name':'Messages','tokens':350},{'name':'sensitive','tokens':2}]
            self.job.inbox.put(a)
            v=m._d41_context(m._d41_meter(self.job))
            self.assertNotIn('sensitive',v)
            self.assertIn('系统工具 7,000 · 消息 350' if n>7000 else '分类与总量口径不一致',v)
    def test_invalid_meter(self):
        self.job._native_usage41=True
        for pair in ((True,5),(100,0),(-3,2000),(1,3.14)):
            self.job.inbox.put(response(*pair))
            self.assertIsNone(m._d41_meter(self.job))

    def test_preserve_unexpected_rpc(self):
        self.job._native_usage41=True
        unexpected=dict(type='control_request',request_id='do-not-grant')
        self.job.inbox.put(unexpected)
        self.assertIsNone(m._d41_meter(self.job))
        self.assertIs(self.job._held41,unexpected)

    def test_compact_replay(self):
        self.job._native_usage41=True
        self.job._before41=(12450,32768)
        self.job.inbox.put(dict(type='command_lifecycle',state='completed'))
        self.job.inbox.put(response(8013))
        self.ev.feed(dict(type='system',subtype='compact_boundary'))
        self.done(dict(usage={}))
        for part in ('压缩前','12,450','压缩后','8,013'):
            self.assertIn(part,self.show('上下文详情'))
        self.assertNotIn('sensitive',self.show('上下文详情'))

    def test_automatic_compaction(self):
        self.ev.feed(dict(type='system',subtype='compact_boundary',compact_metadata=dict(pre_tokens=20100,post_tokens=8844)))
        self.done({})
        self.assertIn('20100',self.show('/usage'))
        self.assertIn('8844',self.show('/usage'))

    def test_no_boundary(self):
        self.job._before41=(10000,32768)
        self.done({})
        self.assertIn('未收到压缩完成事件',self.show('上下文详情'))
        self.assertNotIn('压缩后',self.show('上下文详情'))

if __name__=='__main__':unittest.main(verbosity=2)
