"""FIFO follow-up protocol. Synthetic events, in-memory client and temporary real CLI /context."""
import re,sys,unittest,uuid
from pathlib import Path
from unittest.mock import patch
D=Path(__file__).resolve().parent
sys.path[:0]=[str(D),str(D.parent/'native32')]
import receipt_test as fixture
import flow_test as f
m=fixture.m
class Queue(unittest.TestCase):
    play=fixture.Receipts.play
    ack=fixture.Receipts.ack
    labels=fixture.Receipts.labels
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
    def test_last_withdrawal_after_result_uses_that_result_and_never_restarts(self):
        self.queue('remove')
        self.j.inbox=m.queue.Queue()
        first=uuid.uuid4()
        self.j.inbox.put(dict(self.success,user_message_uuid=str(first)))
        self.j.inbox.put(None)  # Any further blocking read would consume EOF.
        finish=self.lane.finish_result
        def withdraw(ok,answered):
            self.assertFalse(finish(ok,answered))
            self.assertIn('已撤回',self.lane.manage('撤回追加 '+self.lane.key+'-1'))
            return False
        self.lane.finish_result=withdraw
        with patch.object(m.uuid,'uuid4',return_value=first):self.j.run('sample prompt')
        self.assertEqual(self.sent_text(),['sample prompt'])
        self.assertTrue(self.j.native_result_received)
        self.assertEqual(self.j.inbox.qsize(),1)
        self.assertTrue(self.st.receipt['ok'])
        self.assertEqual((self.st.receipt['added'],self.st.receipt['removed']),(0,1))
    def test_failed_result_cannot_end_another_submitted_message(self):
        self.lane.offer('now')
        uid,=self.lane.pending
        self.queue('only after success')
        first=lambda:dict(self.fail_result,user_message_uuid=self.j.prompt_uuid,result='first failed')
        second=dict(self.success,user_message_uuid=uid,result='second answer')
        r=self.play(self.ack(uid),first,self.final(uid),second)
        self.assertEqual(self.sent_text(),['sample prompt','now'])
        self.assertEqual(r['status'],'failed')
        text=''.join(v for kind,v in self.t.events.queue if kind=='text')
        self.assertIn('first failed',text)
        self.assertIn('second answer',text)
        self.assertEqual((r['unconfirmed'],r['unsent']),(0,1))

    def test_immediate_accepted_between_reading_failure_and_settling_it(self):
        self.queue('only on success')
        def first():
            self.assertIn('已排队',self.lane.offer('send anyway'))
            return dict(self.fail_result,user_message_uuid=self.j.prompt_uuid,result='first failed')
        def second():
            self.assertEqual(self.sent_text(),['sample prompt','send anyway'])
            return dict(self.success,user_message_uuid=self.sent[-1]['uuid'],result='second answer')
        r=self.play(first,second)
        self.assertEqual(r['status'],'failed')
        self.assertEqual((r['unconfirmed'],r['unsent']),(0,1))
        self.assertEqual(self.sent_text(),['sample prompt','send anyway'])
        text=''.join(v for kind,v in self.t.events.queue if kind=='text')
        self.assertLess(text.index('first failed'),text.index('second answer'))
        self.assertIn('追加指令 1 未提交',text)

    def test_delivered_before_first_result_still_needs_its_own_result(self):
        self.lane.offer('now')
        uid,=self.lane.pending
        first=lambda:dict(self.success,user_message_uuid=self.j.prompt_uuid,result='first')
        second=dict(self.success,user_message_uuid=uid,result='second')
        r=self.play(self.ack(uid),first,self.final(uid),second)
        self.assertTrue(r['ok'])
        text=''.join(v for kind,v in self.t.events.queue if kind=='text')
        self.assertEqual(text,'first\n\nsecond')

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
        # A result naming the message is its receipt. The later lifecycle
        # event neither delays nor repeats the next one.
        a,b=self.queue(),self.queue('two')
        def on_ack():
            self.assertEqual(self.sent_text(),['sample prompt','one','two'])
            return self.final(a)
        r=self.play(self.success,self.success,on_ack,self.ack(b),self.success)
        self.assertTrue(r['ok'])
        self.assertEqual(self.sent_text(),['sample prompt','one','two'])
    def test_late_replay(self):
        a=self.queue()
        self.assertTrue(self.play(self.success,self.success,self.ack(a))['ok'])
    def test_replay_before_late_completion_does_not_release_next_task_early(self):
        self.lane.offer('now')
        immediate=next(iter(self.lane.pending))
        serial=self.queue('next')
        def completed():
            self.assertEqual(self.sent_text(),['sample prompt','now'])
            return self.final(immediate)
        r=self.play(self.success,self.ack(immediate),self.ack(immediate),completed,self.success,
                    self.ack(serial),self.final(immediate),self.success)
        self.assertTrue(r['ok'])
        self.assertEqual(self.sent_text(),['sample prompt','now','next'])

    def test_replay_is_not_a_completion_of_new_work(self):
        self.lane.offer('now')
        key=next(iter(self.lane.pending))
        r=self.play(self.success,self.ack(key),fixture.use('t'),self.final(key),
                    fixture.output('t'),self.fail_result,raises=m.Blocked)
        self.assertFalse(r['ok'])
        self.assertEqual(r['status'],'failed')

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
        self.assertEqual((r['unconfirmed'],r['unsent']),(0,1))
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
        key=self.queue()
        r=self.play(fixture.use('a'),fixture.output('a',True),self.success,self.ack(key),self.success)
        self.assertTrue(r['ok'])
        self.assertEqual(r['errors'],1)
        self.assertEqual(self.sent_text(),['sample prompt','one'])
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
    def test_changed_folder(self):
        self.queue()
        with unittest.mock.patch.object(m,'_scope',side_effect=[self.j.folder,m.Blocked('changed')]):
            self.play(self.success,raises=m.Blocked)
        self.assertEqual(len(self.sent),1)
    def test_final_offer_latch(self):
        self.queue()
        self.lane.drain(self.j)
        self.assertFalse(self.sent)
        self.assertFalse(self.lane.finish_result(True,set(self.lane.awaiting)))
        self.lane.drain(self.j)
        self.lane.drain(self.j)
        self.assertEqual(len(self.sent),1)
        self.lane.observe(self.j,self.ack(self.sent[0]['uuid']))
        self.assertTrue(self.lane.finish_result(True,set(self.lane.awaiting)))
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
        self.play(self.ack(fast),self.success,self.success,self.ack(a),self.success)
        self.assertEqual(self.sent_text(),['sample prompt','immediate','one'])
    def test_pending_on_timeout(self):
        self.queue()
        self.play(m.Blocked('timeout'),raises=m.Blocked)
        self.assertEqual(len(self.sent),1)
        self.assertEqual((self.st.receipt['unconfirmed'],self.st.receipt['unsent']),(0,1))

class Real(unittest.TestCase):
    setUp=f.Exchange.setUp
    send=f.Exchange.send
    answer=f.Exchange.answer
    fixture=f.Exchange.fixture
    rows=f.Exchange.rows
    def test_denial_is_local_and_fifo_follows_native_success(self):
        self.fixture('bash')
        cli=self.root/'fixture.py'
        cli.write_text(cli.read_text().replace("    finish('synthetic-done')", """    finish('synthetic-done')
    item=receive()
    record('user',prompt=item['message']['content'])
    print(json.dumps(dict(type='user',isReplay=True,uuid=item['uuid'],session_id=sid,message=item['message'])),flush=True)
    finish('followup done')"""))
        cls=self.f.mod.Native
        init=cls.initialize
        def prepare(job,event):
            init(job,event)
            job.additions.ready=True
            self.assertIn('已排队',job.additions.offer('后续要求',True))
        with patch.object(cls,'initialize',prepare):
            _,card=self.send('查看工作目录')
            text,more=self.answer(card,'拒绝')
        self.assertIsNone(more)
        self.assertEqual(text.count('synthetic-done'),1)
        self.assertIn('followup done',text)
        self.assertEqual([r['prompt'] for r in self.rows('user')],['查看工作目录','后续要求'])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(self.f.m.one.states[self.s].receipt['unconfirmed'],0)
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
        self.assertNotIn('追加指令 #',text)
        receipt=self.f.m.one.states[self.s].receipt
        self.assertEqual((receipt['added'],receipt['unconfirmed']),(2,0))
        self.assertGreaterEqual(text.count('qwen2.5:14b'),3)
    def test_desktop_fifo(self):
        self.desktop_fifo(manage=False)
    def test_desktop_reorders_edits_and_withdraws_unsent_items(self):
        self.desktop_fifo(manage=True)
    def desktop_fifo(self,manage):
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
        self.assertIn('后台启动',self.send('/wb 后台任务 读取样例')[0])
        self.assertIn('已排队',self.send('/wb 追加指令 只看接口\r\n审查 👩‍💻')[0])
        self.assertIn('已排队',self.send('/wb 追加指令：再看定义')[0])
        expected=['只看接口\r\n审查 👩‍💻','再看定义']
        if manage:
            self.assertIn('已排队',self.send('/wb 追加指令 稍后删除')[0])
            status=self.send('/wb 队列')[0]
            first,second,last=re.findall(r'[a-f0-9]{8}-[1-3]',status)
            self.assertIn('已移动',self.send('/wb 移动追加 '+second+' 1')[0])
            self.assertIn('已修改',self.send('/wb 修改追加 '+first+' 只看测试\r\n👨‍👩‍👦')[0])
            self.assertIn('已撤回',self.send('/wb 撤回追加 '+last)[0])
            expected=['再看定义','只看测试\r\n👨‍👩‍👦']
        (self.root/'go').touch()
        text,q=self.send('/wb 接回任务')
        self.assertFalse(q)
        self.assertEqual([i['text'] for i in self.rows('addition')],expected,text[-250:])
        self.assertIn('result-1\n\nresult-2\n\nresult-3',text)
        self.assertNotIn('追加指令 #',text)
        receipt=self.f.m.one.states[self.s].receipt
        self.assertEqual((receipt['added'],receipt['unconfirmed']),(2,0))
        self.assertEqual(receipt.get('removed',0),int(manage))

if __name__=='__main__':unittest.main(verbosity=2)
