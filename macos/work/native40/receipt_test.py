"""Offline native result and interruption traces, no ports, client or child process."""
from pathlib import Path
from types import SimpleNamespace
import sys,tempfile,time,unittest,uuid
from unittest.mock import Mock,patch

D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native32'))
from engine_fixture import load_engine

m=load_engine()

def use(tid):
    return dict(type='assistant',message=dict(content=[dict(type='tool_use',name='Read',id=tid)]))

def output(tid,error=False):
    return dict(type='user',message=dict(content=[dict(type='tool_result',tool_use_id=tid,is_error=error)]))

def stream(kind,**fields):
    return dict(type='stream_event',event=dict(type=kind,**fields))

class Receipts(unittest.TestCase):
    def setUp(self):
        self.previous=dict(ok=True,tools=8,completed=7,errors=1,compact=False)
        self.st=SimpleNamespace(session=str(uuid.uuid4()),origin=None,pin=None,inventory={},next_mode=None,cli_mode=None,meta=None,pending_fork=None,
            workspace=D,receipt=self.previous,base=D,activity=m._Activity())
        self.b=SimpleNamespace(model='test',port=1,claude='never-invoked',store=None,guard=m.threading.Lock(),live_sessions=Mock(get=lambda st:None),cc_notice='')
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

    def test_transport_fault_closes_without_sending_user_interrupt(self):
        self.j.stop, self.j.close = Mock(), Mock()
        self.play(OSError('broken pipe'), raises=OSError)
        self.j.stop.assert_not_called()
        self.j.close.assert_called_once()

    def test_user_cancel_still_interrupts_the_cli(self):
        self.j.stop = Mock()
        self.t.cancel.set()
        self.play(m.Cancelled(), raises=m.Cancelled)
        self.j.stop.assert_called_once()

    def test_cleanup_is_independent_of_result(self):
        def fail():
            raise OSError('private filename')
        job = self.j
        job.close = fail
        job.next = lambda deadline: dict(type='result',subtype='success',result='native answer',
                                         session_id=job.session,user_message_uuid=job.prompt_uuid)
        job.run('fixture')
        self.assertTrue(job.st.receipt['ok'])
        self.assertTrue(job.st.receipt['cleanup_failed'])
        text = ''.join(value for kind,value in job.turn.events.queue if kind=='text')
        self.assertIn('native answer',text)
        self.assertIn('清理进程',text)
        self.assertNotIn('private filename',text)

    def test_save_error_does_not_undo_native_reset(self):
        self.st.io=m.threading.RLock()
        self.st.done={'old':1}
        self.j.resume=self.j._reset_binding=self.st.session
        self.j.session=str(uuid.uuid4())
        def fail(state):raise m._SaveFailed('private path')
        self.b.store=SimpleNamespace(save=fail)
        m._native_reset(self.j)
        self.assertEqual(self.st.session,self.j.session)
        self.assertFalse(self.st.done)
        text=''.join(v for k,v in self.t.events.queue if k=='text')
        self.assertIn('重启后请核对会话',text)
        self.assertNotIn('private path',text)

    def test_progress_storage_failure_never_cancels_running_job(self):
        st = self.st
        st.current = self.j.turn
        st.current.thread = SimpleNamespace(ident=1)
        st.meta = None
        st.io = m.threading.RLock()
        def fail(state):
            raise OSError('simulated full disk')
        st.seen = m._Consumed(SimpleNamespace(save=fail),st,[])
        with self.assertRaises((OSError,m.Blocked)):
            m._task_progress(self.j.b,'task','query',None,st)
        self.assertFalse(st.current.cancel.is_set())
        self.assertIs(st.current,self.j.turn)
        self.assertIn(('query','user',''),st.seen)

    def labels(self):
        # Like the CLI, name the oldest unanswered message on each result
        # unless the test names another one.
        order,send=[],self.j.send
        def record(packet,*args,**kw):
            if packet.get('type')=='user':order.append(packet['uuid'])
            return send(packet,*args,**kw)
        self.j.send=record
        def label(event):
            if event.get('type')!='result' or m._user_message_ids(event):return event
            return dict(event,user_message_uuids=[uid for uid in order if uid in self.j.additions.awaiting][:1])
        return label

    def play(self,*packets,raises=None):
        seq,label=iter(packets),self.labels()
        def next_event(deadline):
            self.j.additions.drain(self.j)
            event=next(seq)
            if isinstance(event,Exception):raise event
            return label(event() if callable(event) else event)
        self.j.next=next_event
        if raises:
            with self.assertRaises(raises):self.j.run('sample prompt')
        else:self.j.run('sample prompt')
        return self.st.receipt

    def summary(self):
        return m.bridge_status(self.t)

    def add(self):
        self.assertIn('已排队',self.j.additions.offer('synthetic confidential input'))
        return next(reversed(self.j.additions.pending))

    def ack(self,key):
        return dict(type='user',isReplay=True,uuid=key,session_id=self.j.session)

    def counts(self,tools,completed,errors):
        self.assertEqual(tuple(self.st.receipt[k] for k in ('tools','completed','errors')),(tools,completed,errors))

    def after_thinking(self,*packets):
        # Use Turn.run so both a returned notice and a blocked turn are
        # observed at the same boundary as a real WorkBuddy response.
        def execute():
            self.play(stream('message_start',message=dict(id='first')),
                      stream('content_block_start',index=0,content_block=dict(type='thinking',thinking='hidden')),
                      stream('content_block_stop',index=0),*packets)
        self.t.execute=execute
        self.t.run()
        events=[]
        while not self.t.events.empty():
            events.append(self.t.events.get_nowait())
        self.assertEqual(events[-1],('end',None))
        # Native thinking is shown live in the collapsible channel only. It is
        # not an answer, progress, a failure notice or part of the receipt.
        self.assertEqual([row for row in events if row[0]=='thought'],[('thought','hidden')])
        events=[row for row in events if row[0]!='thought']
        self.assertNotIn('hidden',str(events))
        self.assertNotIn('hidden',str(self.st.receipt))
        text=''.join(value for kind,value in events if kind=='text')
        self.assertNotIn('正在思考',text)
        return text,self.st.receipt

    def test_structured_provider_error_is_shown_in_full(self):
        event = dict(result='API Error: 429 {"error":{"message":"Quota exceeded"}}', errors=[{"message":"Please retry","code":7}])
        text = m._result_error(event)
        for original in ('429', 'Quota exceeded', 'Please retry', '"code": 7'):self.assertIn(original, text)

    def test_followup_preserves_paths_and_punctuation(self):
        lane = m._Additions()
        lane.ready = True
        for text in ('/usr/bin/env 是什么', '// sample', 'x / y', 'CSS !important', '@types/node'):
            self.assertIn('排队', lane.offer(text, True))
            self.assertEqual(m._front_prompt(text), text)
            self.assertTrue(m._late_text(text))
        for text in ('/clear', '/wb 停止任务'):
            self.assertNotIn('排队', lane.offer(text, True))
            with self.assertRaises(m.Blocked):
                m._front_prompt(text)

    def test_thinking_without_public_answer_preserves_cli_success(self):
        for raw in ('',' \n\t '):
            with self.subTest(raw=raw):
                self.setUp()
                text,r=self.after_thinking(
                    stream('content_block_start',index=1,content_block=dict(type='text',text='')),
                    stream('content_block_delta',index=1,delta=dict(type='text_delta',text=raw)),
                    stream('content_block_stop',index=1),dict(self.success,result=raw))
                self.assertTrue(r['ok'] and r['no_text'])
                self.assertEqual(r['status'],'complete')
                self.assertEqual(text.count('未返回正文'),1)

    def test_thinking_only_at_token_limit(self):
        text,r=self.after_thinking(
            stream('message_delta',delta=dict(stop_reason='max_tokens')),
            stream('message_stop'),dict(self.success,result='',stop_reason='max_tokens'))
        self.assertTrue(r['ok'] and r['no_text'])
        self.assertEqual(r['status'],'complete')
        self.assertIn('未返回正文',text)
        self.assertIn('上限',text)

    def test_whitespace_then_public_answer(self):
        text,r=self.after_thinking(
            stream('content_block_start',index=1,content_block=dict(type='text',text='  ')),
            stream('content_block_delta',index=1,delta=dict(type='text_delta',text='回答')),
            stream('content_block_stop',index=1),dict(self.success,result='  回答'))
        self.assertEqual(text.strip(),'回答')
        self.assertTrue(r['ok'])
        self.assertEqual(r['status'],'complete')

    def test_thinking_then_final_answer_only(self):
        text,r=self.after_thinking(self.success)
        self.assertEqual(text,'answer')
        self.assertTrue(r['ok'])

    def play_with_long_silence(self,*events):
        # Advance only the engine clock. An idle poll is not an end-of-turn event.
        clock=SimpleNamespace(monotonic=lambda:self.t.started+elapsed,time=time.time)
        elapsed=0
        packets,label=iter(events),self.labels()
        def receive(timeout):
            nonlocal elapsed
            packet=next(packets)
            if packet is None:
                elapsed=3600
                raise m.queue.Empty()
            return label(packet)
        self.j.inbox=SimpleNamespace(get=receive)
        self.j.stop=lambda:self.fail('no interrupt before the native result')
        with patch.object(m,'time',clock):
            self.j.run('sample prompt')
        self.assertEqual(self.st.receipt['status'],'complete')
        self.assertEqual(self.st.receipt['elapsed41'],3600)

    def test_wait_for_native_result_after_long_silence(self):
        self.play_with_long_silence(stream('content_block_start',index=0,content_block=dict(type='thinking')),
                                    None,stream('content_block_stop',index=0),self.success)
        self.assertEqual(self.t.events.get_nowait(),('thinking',None))
        self.assertEqual(self.t.events.get_nowait(),('thinking_end',None))
        self.assertEqual(self.t.events.get_nowait(),('text','answer'))

    def test_waits_for_long_running_test(self):
        tool=dict(type='tool_use',name='Bash',id='run')
        result=dict(type='tool_result',tool_use_id='run',content='passed',is_error=False)
        self.play_with_long_silence(dict(type='assistant',message=dict(content=[tool])),None,
                                    dict(type='user',message=dict(content=[result])),self.success)
        self.assertNotIn('repair',self.st.receipt)
        self.counts(1,1,0)

    def test_wait_for_late_addition_receipt(self):
        key=self.add()
        ack=dict(type='command_lifecycle',state='completed',command_uuid=key,session_id=self.j.session)
        self.play_with_long_silence(self.success,None,ack,self.success)
        self.assertEqual(self.st.receipt['unconfirmed'],0)

    def test_tool_only_result_is_valid_without_text(self):
        text,r=self.after_thinking(use('a'),output('a'),dict(self.success,result=''))
        self.assertTrue(r['ok'])
        self.assertNotIn('未返回正文',text)
        self.assertEqual(r['completed'],1)

    def test_auto_compaction_does_not_hide_empty_answer(self):
        self.t.emit('本次只能对话。\n\n')
        text,r=self.after_thinking(dict(type='system',subtype='compact_boundary'),dict(self.success,result=''))
        self.assertTrue(r['ok'] and r['compact'] and r.get('no_text'))
        self.assertEqual(text.count('未返回正文'),1)

    def test_cancel_after_thinking_keeps_cancelled_receipt(self):
        text,r=self.after_thinking(m.Cancelled())
        self.assertFalse(r['ok'])
        self.assertEqual(r['status'],'cancelled')
        self.assertIn('已停止',text)
        self.assertNotIn('未返回正文',text)

    def test_old(self):
        self.assertIn('工具完成 7 / 8',self.summary())

    def test_start_failure(self):
        with patch.object(m.subprocess,'Popen',side_effect=OSError('test')):
            with self.assertRaises(OSError):m.Native(self.t,D)
        self.assertFalse(self.st.receipt['ok'])
        self.assertIn('启动失败',self.summary())
        self.counts(0,0,0)

    def test_a_control_request_keeps_the_last_receipt(self):
        with patch.object(m.subprocess,'Popen',side_effect=OSError('test')):
            with self.assertRaises(OSError):m.Native(self.t,D,aside='files')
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

    def question(self):
        packet=use('q')
        packet['message']['content'][0]['name']='AskUserQuestion'
        self.j.ev.feed(packet)
        self.j.ev.question_cancelled('q')

    def test_cancelled_question_and_real_failure_in_one_final_result(self):
        self.question()
        r=self.play(output('q',True),output('q',True),use('a'),output('a',True),
                    use('b'),output('b'),self.fail_result,raises=m.Blocked)
        self.counts(3,1,2)
        self.assertIs(self.j.ev.results['q'],False)
        self.assertEqual(r['status'],'failed')
        self.assertIn('未完成（CLI 返回错误）',self.summary())
        self.assertIn('用户已取消 1 · 错误 1',self.summary())
        self.assertIn('Read · 未完成',m.tool_details(self.st))

    def test_cancelled_question_before_interrupted_addition(self):
        key=self.add()
        self.question()
        r=self.play(output('q',True),self.success,self.ack(key),use('b'),output('b',True),
                    m.Cancelled(),raises=m.Cancelled)
        self.counts(2,0,2)
        self.assertEqual(r['status'],'cancelled')
        self.assertIn('用户已取消 1 · 错误 1',self.summary())

    def test_cancelled_question_in_unfinished_stream(self):
        self.question()
        self.play(output('q',True),m.Blocked('lost'),raises=m.Blocked)
        self.counts(1,0,1)
        self.assertIn('用户已取消 1 · 错误 0',self.summary())

    def test_cancel_request_cannot_supply_a_missing_tool_result(self):
        self.question()
        self.play(m.Cancelled(),raises=m.Cancelled)
        self.counts(1,0,0)
        self.assertNotIn('用户已取消',self.summary())
        self.assertIn('未收到工具结果',m.tool_details(self.st))

    def test_native_success_overrides_a_cancel_request_for_display(self):
        self.question()
        self.play(output('q'),self.success)
        self.counts(1,1,0)
        self.assertNotIn('用户已取消',m.tool_details(self.st))

    def test_cancel_after_refusal_is_not_a_timeout(self):
        self.t.refused=True
        receipt=self.play(m.Cancelled(),raises=m.Cancelled)
        self.assertEqual(receipt['status'],'cancelled')
        self.assertIn('已停止',self.summary())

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

    def test_interrupted_overlapping_streams_keep_each_tool_once(self):
        key=self.add()
        second=lambda packet:dict(packet,user_message_uuid=key)
        self.play(use('same'),output('same'),second(use('same')),second(output('same',True)),
                  m.Cancelled(),raises=m.Cancelled)
        self.counts(2,1,1)
        rows='\n'.join(self.st._detail41['rows'])
        for n in (1,2):
            self.assertEqual(rows.count(f'工具 #{n} · Read'),1,rows)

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
        r=self.play(use('a'),output('a'),self.success,completed,self.success)
        self.assertTrue(r['ok'])
        self.counts(1,1,0)
        self.assertIn('追加已接收 1 / 1',self.summary())

    def test_error_after_result(self):
        def fail():raise OSError('test')
        self.j.close=fail
        r=self.play(use('a'),output('a'),self.success)
        self.assertTrue(r['ok'])
        self.assertIn('清理进程',self.summary())
        self.counts(1,1,0)

class ReceiptDelivery(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bridge=m.One(folder.name,'unused',None)
        self.addCleanup(self.bridge.close)
        self.st=self.bridge.states['task']=m.State(self.bridge,'fixture')
        self.bridge.store=object.__new__(m.AcceptanceStore)
        self.bridge.store.save=Mock()
        self.out=m.Output(None,True)
        self.out.check=lambda:None
        self.out.frame=Mock()
        for name,result in [('project_meta','fixture'),('_real_desktop',True)]:
            p=patch.object(m,name,return_value=result)
            p.start()
            self.addCleanup(p.stop)

    def dispatch(self,prompt,rid=None):
        headers={'x-conversation-id':'task','x-conversation-request-id':rid or uuid.uuid4().hex}
        body=dict(model=m.LABEL,messages=[dict(role='user',content=prompt)],
                  tools=[dict(type='function',function=dict(name='AskUserQuestion'))])
        return self.bridge.dispatch(headers,body,self.out)

    def test_unflushed_reply_survives_status_and_another_turn(self):
        original=m.Turn.execute
        def run(turn):
            return original(turn) if turn.diagnostic else turn.prompt+'-answer'
        with patch.object(m.Turn,'execute',run):
            for query in ('/wb 桥接状态','new'):
                self.dispatch('original')
                waiting=self.out
                self.out=m.Output(None,False)
                self.out.check=lambda:None
                newer,_=self.dispatch(query)
                self.assertNotIn('original-answer',newer)
                self.out.delivered()
                waiting.delivery_failed()
                text,_=self.dispatch('/wb 接回任务')
                self.assertEqual(text,'original-answer')
                self.out.delivered()
                with self.assertRaisesRegex(m.Blocked,'没有待接回'):self.dispatch('/wb 接回任务')

    def test_both_status_and_original_disconnect(self):
        normal=m.Turn.execute
        def run(turn):
            return normal(turn) if turn.diagnostic else 'original-answer'
        with patch.object(m.Turn,'execute',run):
            self.dispatch('original')
            pending=self.out
            self.out=m.Output(None,False)
            self.out.check=lambda:None
            rid=uuid.uuid4().hex
            self.dispatch('/wb 桥接状态',rid)
            self.out.delivery_failed()
            pending.delivery_failed()
            self.assertEqual(self.dispatch('/wb 接回任务')[0],'original-answer')
            self.out.delivered()
            self.assertIn(m.VERSION,self.dispatch('/wb 桥接状态',rid)[0])

    def test_recovered_diagnostic_keeps_just_its_own_receipt_text(self):
        previous=self.st.receipt=dict(ok=True,status='complete',tools=3,completed=2,errors=1)
        for prompt,count in (('/wb 桥接状态',1),('/wb 断开项目',0)):
            self.dispatch(prompt)
            self.out.delivery_failed()
            result,_=self.dispatch('/wb 接回任务')
            self.out.delivered()
            self.assertEqual(result.count('工具完成 2 / 3'),count)
            self.assertIs(self.st.receipt,previous)

    def test_unreadable_finished_reply_does_not_consume_pickup_key(self):
        for realtime in (False,True):
            inbox,index=m._inbox(self.bridge,self.st)
            events=m._ReplyQueue(None)
            events.put(('buffer','complete-answer'))
            ready=inbox[index]=dict(events=events,pin=self.st.pin,session=self.st.session,
                                    receipt=None,recovering=True,realtime=realtime)
            if realtime:ready['rt_scope']=m._rt_scope(self.st,self.bridge)
            rid=uuid.uuid4().hex
            with patch.object(m._BufferedText,'text',side_effect=OSError('private path')):
                with self.assertRaisesRegex(m.Blocked,'暂存回复.*接回任务') as err:
                    self.dispatch('/wb 接回任务',rid)
                self.assertNotIn('private path',str(err.exception))
            self.assertNotIn((rid,'user',''),self.st.seen)
            result,_=self.dispatch('/wb 接回任务',rid)
            self.assertEqual(result,'complete-answer')
            self.out.delivered()
            self.assertNotIn(index,inbox)

    def test_tool_only_recovery_with_and_without_save_failure(self):
        runs=[]
        def run(turn):
            runs.append(turn)
            turn.job=SimpleNamespace(native_result_received=True)
            turn.st.receipt=dict(ok=True,status='complete',tools=1,completed=1,errors=0)
            turn.emit(' \n\t')
            turn.progress('tool-progress')
        def send(delta):
            if '桥接未能保存' in delta.get('content',''):raise m.Cancelled()
        with patch.object(m.Turn,'execute',run):
            answer,_=self.dispatch('first')
            self.assertEqual(answer.count('工具完成 1 / 1'),1)
            self.out.delivery_failed()
            result,_=self.dispatch('/wb 接回任务')
            self.out.delivered()
            self.assertEqual(result,answer)
            self.bridge.store.save.side_effect=OSError('private path')
            self.out=m.Output(None,True)
            self.out.check=lambda:None
            self.out.frame=send
            with self.assertRaises(m.Cancelled):self.dispatch('second')
            self.bridge.store.save.side_effect=None
            result,_=self.dispatch('/wb 接回任务')
            self.assertEqual(result.count('工具完成 1 / 1'),1)
            self.assertEqual(result.count('桥接未能保存本轮状态'),1)
            self.assertNotIn('private path',result)
            self.assertEqual(len(runs),2)

    def test_card_save_failure_after_preview_warns_and_allows_pickup(self):
        def run(turn):
            turn.emit('preview')
            turn.approval('命令审批','fixture')
        self.bridge.store.save.side_effect=OSError('private path')
        with patch.object(m.Turn,'execute',run):
            with self.assertRaises(m.Blocked):self.dispatch('run')
            self.assertEqual(''.join(self.out.parts).count('/wb 接回任务'),1)
            turn=self.st.current
            self.assertTrue(turn.detached and turn.waiting())
            self.bridge.store.save.side_effect=None
            answer,card=self.dispatch('/wb 接回任务')
            self.assertEqual(answer,'preview')
            self.assertIs(card,turn.pending)

if __name__=='__main__':unittest.main(verbosity=2)
