"""Tool details of the last turn, from synthetic CLI events."""
from pathlib import Path
from types import SimpleNamespace as Obj
import sys,time,unittest

D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native32'))
from engine_fixture import load_engine

m=load_engine()

class Detail(unittest.TestCase):
    def setUp(self):
        self.st=Obj(session='local')
        self.buf=[]
        self.t=Obj(st=self.st,check=lambda:None,emit=self.buf.append,started=time.monotonic())
        self.ev=m.NativeEvents(self.t)
        self.job=Obj(turn=self.t,ev=self.ev,st=self.st,session=self.st.session,folder=D)
        self.t.job=self.job

    def rec(self):
        m._d41_record(self.job,dict(status='complete',ok=True,tools=len(self.ev.uses),
            completed=sum(self.ev.results.values()),errors=0))
    def show(self):
        return m.tool_details(self.st)
    def params(self,name,data,tid='tid',parent=False):
        self.ev._use(dict(id=tid,name=name,input=data),parent)
    def test_nothing_yet(self):
        self.assertIn('还没有完成的对话',self.show())

    def test_merge_tool_packets(self):
        self.params('Read',{})
        req=dict(subtype='can_use_tool',tool_name='Read',tool_use_id='tid',input=dict(file_path=str(D/'sample.txt'),offset=7,limit=3))
        self.ev.feed(dict(type='control_request',request=req))
        self.ev.feed(dict(type='control_request',request=req))
        self.ev._result(dict(tool_use_id='tid',content='sensitive'))
        self.rec()
        self.assertEqual(''.join(self.buf).count('参数 #'),1)
        self.assertIn('sample.txt',self.show())
        self.assertIn('从第 7 行',self.show())
        self.assertNotIn('sensitive',self.show())

    def test_command_and_exit_code(self):
        self.params('Bash',dict(command='echo one\necho two',description='x',timeout=2300))
        self.ev._result(dict(tool_use_id='tid',is_error=True,content='Exit code 17\nfailed'))
        self.rec()
        self.assertIn('`echo one echo two`',self.show())
        self.assertIn('退出码 17',self.show())

    def test_what_each_tool_is_about_to_do(self):
        self.params('Edit',dict(file_path='safe.txt',old_string='before',new_string='after'))
        self.params('Grep',dict(pattern='needle',path='src'),tid='two')
        self.params('AskUserQuestion',dict(questions=[dict(question='其他')]),tid='three')
        self.params('mcp__a__b',dict(key='value'),tid='four')
        self.params('Bash',dict(command='x'*900,run_in_background=True),tid='five')
        self.rec()
        for part in ('`safe.txt`','`needle · src`','共 1 题','{"key": "value"}','后台执行'):self.assertIn(part,self.show())
        self.assertNotIn('before',self.show())
        self.assertNotIn('x'*300,self.show())

    def test_nested_statistics(self):
        self.params('Agent',dict(description='检查',prompt='sensitive'))
        self.params('Task',dict(description='复核',prompt='sensitive'),tid='second',parent=True)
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

    def test_every_result_of_the_turn_keeps_its_rows(self):
        self.params('Read',dict(file_path='one.txt'))
        m._d41_settled(self.job)
        self.job.ev=self.ev=m.NativeEvents(self.t)
        self.params('Read',dict(file_path='two.txt'),tid='two')
        self.rec()
        for name in ('one.txt','two.txt'):self.assertEqual(self.show().count(name),1)

    def test_compaction_shows_the_sizes_of_the_cli(self):
        self.ev.feed(dict(type='system',subtype='compact_boundary',compact_metadata=dict(pre_tokens=20100,post_tokens=8844,other='sensitive')))
        self.assertEqual(self.ev.compact_text(),'上下文已压缩 · 压缩前 20,100 tokens · 压缩后 8,844 tokens。')
        self.assertEqual(m.NativeEvents(self.t).compact_text(),'上下文已压缩。')

if __name__=='__main__':unittest.main(verbosity=2)
