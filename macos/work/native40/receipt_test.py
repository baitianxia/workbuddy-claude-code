"""Offline native result and interruption traces, no ports, client or child process."""
from pathlib import Path
from types import SimpleNamespace,ModuleType
import sys,time,unittest,uuid
from unittest.mock import patch

D=Path(__file__).resolve().parent
engine=Path(sys.argv.pop(1)) if len(sys.argv)>1 and sys.argv[1].endswith('.command') else D/'base.command'
m=ModuleType('receipt_checks')
m.__file__=str(engine)
s=engine.read_text()
if engine==D/'base.command':
    s=s.replace('class Native:',(D/'receipt.py').read_text()+'\nclass Native:')
    s=s.replace('    def __init__(self,turn,folder,extra):','    @_receipt_start\n    def __init__(self,turn,folder,extra):')
    s=s.replace('    def run(self,prompt):','    @_record_receipt\n    def run(self,prompt):')
    s=s.replace('self.st.receipt=dict(ok=ok,**total)','_receipt_result(self,ok,done,total)')
    s=s.replace('            self.pending.clear()','            self.unconfirmed=len(waiting)\n            self.pending.clear()')
    s=s.replace(next(line for line in s.splitlines() if "lines.append('最近一轮" in line),'        lines.append(_receipt_text(r))')
exec(compile(s,str(engine),'exec'),vars(m))

def use(tid):
    return dict(type='assistant',message=dict(content=[dict(type='tool_use',name='Read',id=tid)]))

def output(tid,error=False):
    return dict(type='user',message=dict(content=[dict(type='tool_result',tool_use_id=tid,is_error=error)]))

class Receipts(unittest.TestCase):
    def setUp(self):
        self.previous=dict(ok=True,tools=8,completed=7,errors=1,compact=False)
        self.st=SimpleNamespace(session=str(uuid.uuid4()),origin=None,inventory={},mode='仅对话',planning=False,
            workspace=D,receipt=self.previous,config_ref=None,base=D)
        self.b=SimpleNamespace(model='test',port=1,claude='never-invoked',store=None)
        self.t=m.Turn(self.b,self.st,'request','test',True)
        self.t.desktop_proof=False
        j=self.j=m.Native.__new__(m.Native)
        self.t.job=j
        j.label='fixture'
        j.st=self.st
        j.turn=self.t
        j.b=self.b
        j.session=self.st.session
        j.folder=D
        j.additions=m._Additions()
        j.additions.ready=True
        j.handshake=j.close=j.stop=lambda:None
        j.send=lambda *a,**kw:None
        j.ev=m.NativeEvents(self.t)
        self.success=dict(type='result',session_id=j.session,result='answer',subtype='success')
        self.fail_result=dict(self.success,subtype='error_during_execution',is_error=True)

    def play(self,*packets,raises=None):
        seq=iter(packets)
        def next_event(deadline):
            self.j.additions.drain(self.j)
            event=next(seq)
            if isinstance(event,Exception):raise event
            return event() if callable(event) else event
        self.j.next=next_event
        if raises:
            with self.assertRaises(raises):self.j.run('sample prompt')
        else:self.j.run('sample prompt')
        return self.st.receipt

    def summary(self):
        return m._diagnostic(self.t,'桥接状态')

    def add(self):
        self.assertIn('已排队',self.j.additions.offer('synthetic confidential input'))
        return next(reversed(self.j.additions.pending))

    def ack(self,key):
        return dict(type='user',isReplay=True,uuid=key,session_id=self.j.session)

    def counts(self,tools,completed,errors):
        self.assertEqual(tuple(self.st.receipt[k] for k in ('tools','completed','errors')),(tools,completed,errors))

    def test_old(self):
        self.assertIn('工具完成 7 / 8',self.summary())

    def test_start_failure(self):
        with patch.object(m.subprocess,'Popen',side_effect=OSError('test')):
            with self.assertRaises(OSError):m.Native(self.t,D,None)
        self.assertFalse(self.st.receipt['ok'])
        self.assertIn('启动失败',self.summary())
        self.counts(0,0,0)

    def test_historical_probe(self):
        self.t.history_source=self.st.session
        self.assertIs(self.play(self.success),self.previous)
        self.assertIs(self.play(m.Blocked('stop'),raises=m.Blocked),self.previous)
        with patch.object(m.subprocess,'Popen',side_effect=OSError('test')):
            with self.assertRaises(OSError):m.Native(self.t,D,None)
        self.assertIs(self.st.receipt,self.previous)

    def test_handshake_failed(self):
        def fail():
            self.assertFalse(self.st.receipt['ok'])
            raise m.Blocked('failure')
        self.j.handshake=fail
        self.assertFalse(self.play(raises=m.Blocked)['ok'])
        self.counts(0,0,0)

    def test_refusal(self):
        self.t.refused=True
        receipt=self.play(use('a'),m.Blocked('test'),raises=m.Blocked)
        self.assertFalse(receipt['ok'])
        self.assertIn('已拒绝',self.summary())
        self.counts(1,0,0)

    def test_stop(self):
        result=self.play(use('a'),output('a'),use('b'),m.Cancelled(),raises=m.Cancelled)
        self.assertFalse(result['ok'])
        self.assertIn('已停止',self.summary())
        self.counts(2,1,0)

    def test_expired(self):
        self.t.refused=True
        self.t.until=time.monotonic()-.1
        self.play(m.Cancelled(),raises=m.Cancelled)
        self.assertIn('超时',self.summary())

    def test_exception(self):
        self.play(RuntimeError('internal error'),raises=RuntimeError)
        self.assertNotIn('internal error',self.summary())
        self.assertIn('调用异常',self.summary())
        self.counts(0,0,0)

    def test_unconfirmed_after_first_result(self):
        self.add()
        r=self.play(use('a'),output('a'),self.success,m.Blocked('lost'),raises=m.Blocked)
        self.assertEqual((r['ok'],r['added'],r['unconfirmed']),(False,1,1))
        self.assertIn('未确认 1 条',self.summary())
        self.assertNotIn('confidential',str(r))
        self.counts(1,1,0)

    def test_interrupted_second_result(self):
        key=self.add()
        def mid():
            self.assertFalse(self.st.receipt['ok'])
            self.assertIn('仍在处理',self.summary())
            return self.ack(key)
        r=self.play(use('a'),output('a'),self.success,mid,use('b'),output('b',True),
                    use('c'),m.Cancelled(),raises=m.Cancelled)
        self.assertFalse(r['ok'])
        self.counts(3,1,1)
        self.assertIn('追加已接收 1 / 1',self.summary())

    def test_failed_second_result(self):
        key=self.add()
        r=self.play(use('a'),output('a'),self.success,self.ack(key),use('b'),output('b',True),
                    self.fail_result,raises=m.Blocked)
        self.assertFalse(r['ok'])
        self.assertIn('CLI 返回错误',self.summary())
        self.counts(2,1,1)

    def test_last_result_only(self):
        first,second=self.add(),self.add()
        r=self.play(use('a'),output('a'),dict(type='system',subtype='compact_boundary'),
                    self.success,self.ack(first),use('b'),output('b',True),self.success,
                    self.ack(second),use('c'),output('c'),self.success)
        self.assertTrue(r['ok'] and r['compact'])
        self.counts(3,2,1)
        self.assertIn('追加已接收 2 / 2',self.summary())
        self.assertIn('上下文已压缩',self.summary())

    def test_lifecycle_ack(self):
        key=self.add()
        completed=dict(type='command_lifecycle',state='completed',command_uuid=key,session_id=self.j.session)
        r=self.play(use('a'),output('a'),self.success,completed)
        self.assertTrue(r['ok'])
        self.counts(1,1,0)
        self.assertIn('追加已接收 1 / 1',self.summary())

    def test_error_after_result(self):
        def fail():raise OSError('test')
        self.j.close=fail
        r=self.play(use('a'),output('a'),self.success,raises=OSError)
        self.assertFalse(r['ok'])
        self.counts(1,1,0)

if __name__=='__main__':unittest.main(verbosity=2)
