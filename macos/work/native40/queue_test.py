"""FIFO follow-up protocol. Synthetic events, in-memory client and temporary real CLI /context."""
import json,sys,time,threading,unittest,uuid
from pathlib import Path
from unittest.mock import patch
D=Path(__file__).resolve().parent
sys.path[:0]=[str(D),str(D.parent/'native32')]
run=Path(sys.argv[1]).resolve(strict=True)
import receipt_test as fixture
sys.argv.insert(1,str(run))
import flow_test as f
m=fixture.m
class Queue(unittest.TestCase):
    play=fixture.Receipts.play
    ack=fixture.Receipts.ack
    def setUp(self):
        fixture.Receipts.setUp(self)
        self.j.label='fixture'
        self.lane=self.j.additions
        self.sent=[]
        self.j.send=lambda packet:self.sent.append(packet)
    def queue(self,text='one'):
        self.assertIn('已排队',self.lane.offer(text,True))
        return next(reversed(self.lane.pending))
    def final(self,key):
        return dict(type='command_lifecycle',state='completed',command_uuid=key,session_id=self.j.session)
    def sent_text(self):
        return [item['message']['content'] for item in self.sent]
    def test_serial(self):
        a,b=self.queue(),self.queue('two')
        def on_first():
            self.assertEqual(self.sent_text(),['sample prompt'])
            return self.success
        def on_next():
            self.assertEqual(self.sent_text(),['sample prompt','one'])
            return self.success
        r=self.play(on_first,self.ack(a),self.ack(a),on_next,self.ack(b),self.success)
        self.assertEqual(self.sent_text(),['sample prompt','one','two'])
        self.assertEqual([o['uuid'] for o in self.sent[1:]],[a,b])
        self.assertEqual([o['session_id'] for o in self.sent[1:]],[self.j.session]*2)
        self.assertTrue(r['ok'])
        self.assertEqual(r['added'],2)
    def test_late_lifecycle(self):
        a,b=self.queue(),self.queue('two')
        def on_ack():
            self.assertEqual(self.sent_text(),['sample prompt','one'])
            return self.final(a)
        r=self.play(self.success,self.success,on_ack,self.ack(b),self.success)
        self.assertTrue(r['ok'])
        self.assertEqual(self.sent_text(),['sample prompt','one','two'])
    def test_late_replay(self):
        a=self.queue()
        self.assertTrue(self.play(self.success,self.success,self.ack(a))['ok'])
    def test_completed_does_not_replace_result(self):
        a=self.queue()
        r=self.play(self.success,self.final(a),m.Blocked('lost'),raises=m.Blocked)
        self.assertFalse(r['ok'])
    def test_error_before_release(self):
        self.queue()
        self.play(self.fail_result,raises=m.Blocked)
        self.assertEqual(len(self.sent),1)
    def test_error_after_release(self):
        a,b=self.queue(),self.queue('two')
        r=self.play(self.success,self.ack(a),self.fail_result,raises=m.Blocked)
        self.assertEqual(len(self.sent),2)
        self.assertEqual(r['unconfirmed'],1)
    def test_early_ack_ignored(self):
        a=self.queue()
        self.play(self.ack(a),self.success,m.Blocked('lost'),raises=m.Blocked)
        self.assertEqual(len(self.sent),2)
        self.assertEqual(self.st.receipt['unconfirmed'],1)
    def test_cross_session(self):
        a,b=self.queue(),self.queue('two')
        self.play(self.success,dict(self.ack(a),session_id=str(uuid.uuid4())),raises=m.Blocked)
        self.assertEqual(len(self.sent),2)
    def test_tool_error(self):
        self.queue()
        self.assertFalse(self.play(fixture.use('a'),fixture.output('a',True),self.success)['ok'])
        self.assertEqual(len(self.sent),1)
    def test_abort_in_transition(self):
        self.queue()
        def cancel():
            self.t.cancel.set()
            return self.success
        self.play(cancel,raises=m.Cancelled)
        self.assertEqual(len(self.sent),1)
    def test_stop_on_refusal(self):
        self.queue()
        self.t.refused=True
        self.play(self.success,raises=m.Blocked)
        self.assertEqual(len(self.sent),1)
    def test_settings(self):
        self.queue()
        self.j._recheck_settings=unittest.mock.Mock(side_effect=[None,m.Blocked('changed')])
        self.play(self.success,raises=m.Blocked)
        self.assertEqual(len(self.sent),1)
    def test_final_offer_latch(self):
        self.queue()
        self.lane.drain(self.j)
        self.assertFalse(self.sent)
        self.assertFalse(self.lane.finish_result(True))
        self.lane.drain(self.j)
        self.lane.drain(self.j)
        self.assertEqual(len(self.sent),1)
        self.lane.observe(self.j,self.ack(self.sent[0]['uuid']))
        self.assertTrue(self.lane.finish_result(True))
        self.assertNotIn('已排队',self.lane.offer('late',True))
    def test_logs_are_structural(self):
        a=self.queue('text never logged')
        with patch.object(m,'_live_log') as log:
            self.play(self.success,self.ack(a),self.success)
            self.assertEqual([c.args[1] for c in log.call_args_list if c.args[1].startswith('addition_')],['addition_submitted','addition_received','addition_result'])
            self.assertNotIn('text never logged',str([c.kwargs for c in log.call_args_list]))
    def test_mixed_stream(self):
        a=self.queue()
        self.lane.offer('immediate')
        fast=next(reversed(self.lane.pending))
        self.play(self.ack(fast),self.success,self.ack(a),self.success)
        self.assertEqual(self.sent_text(),['sample prompt','immediate','one'])
    def test_pending_on_timeout(self):
        self.queue()
        self.play(m.Blocked('timeout'),raises=m.Blocked)
        self.assertEqual(len(self.sent),1)
        self.assertEqual(self.st.receipt['unconfirmed'],1)

class Real(unittest.TestCase):
    setUp=f.Exchange.setUp
    send=f.Exchange.send
    answer=f.Exchange.answer
    fixture=f.Exchange.fixture
    rows=f.Exchange.rows
    def test_cli_same_session(self):
        # Verify three real local calls without sending any user data or model requests.
        cls=self.f.mod.Native
        init,recv,write=cls.initialize,cls.next,cls.send
        sequence=[]
        sessions=[]
        def prepare(job,event):
            init(job,event)
            sessions.append(job.session)
            if len(sessions)==1:
                for i in range(1,3):
                    uid=str(uuid.uuid4())
                    job.additions.seq=i
                    job.additions.pending[uid]=[i,'/context']
                    job.additions.serial.add(uid)
        def read(job,end):
            event=recv(job,end)
            if event.get('type')=='result':sequence.append('result')
            return event
        def emit(job,packet,*args,**kw):
            if packet.get('type')=='user':sequence.append('user')
            return write(job,packet,*args,**kw)
        with patch.object(cls,'initialize',prepare),patch.object(cls,'next',read),patch.object(cls,'send',emit):
            text,card=self.send('/context')
        self.assertFalse(card)
        self.assertEqual(sequence,['user','result']*3,text[-250:])
        self.assertEqual(sessions,[self.f.m.one.states[self.s].session]*3)
        self.assertEqual(text.count('已接收追加指令'),2)
        self.assertGreaterEqual(text.count('qwen2.5:14b'),3)
    def test_desktop_fifo(self):
        self.fixture('queue')
        cli=self.root/'fixture.py'
        s=cli.read_text()
        s=s.replace("    if mode=='cancel':","""    if mode=='queue':
        import time,select
        end=time.monotonic()+6
        while not (root/'go').exists():
            if time.monotonic()>end:raise AssertionError('no user')
            time.sleep(.02)
        for n in (1,2):
            assert not select.select([sys.stdin],[],[],.1)[0]
            finish('result-'+str(n))
            item=receive()
            assert item['session_id']==sid
            record('addition',text=item['message']['content'])
            print(json.dumps(dict(type='user',isReplay=True,uuid=item['uuid'],session_id=sid,message=item['message'])),flush=True)
        finish('result-3')
        return
    if mode=='cancel':""")
        cli.write_text(s)
        self.assertIn('后台启动',self.send('后台任务 读取样例')[0])
        self.assertIn('已排队',self.send('追加指令 只看接口')[0])
        self.assertIn('已排队',self.send('追加：再看定义')[0])
        (self.root/'go').touch()
        text,q=self.send('接回任务')
        self.assertFalse(q)
        self.assertEqual([i['text'] for i in self.rows('addition')],['只看接口','再看定义'],text[-250:])
        self.assertIn('result-3',text)
        self.assertEqual(text.count('已接收追加指令'),2)

if __name__=='__main__':unittest.main(verbosity=2)
