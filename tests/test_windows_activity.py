"""Real disposable stdio channels, no WorkBuddy profile or external CLI."""
import json
import queue
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import test_windows_live_session as fixture

engine = fixture.engine

IDLE_CARD = """
    if prompt == 'pending':
        emit(type='system',subtype='task_notification',session_id=session,status='completed',task_id='idle')
        rid=str(uuid4())
        emit(type='control_request',request_id=rid,request=dict(subtype='can_use_tool',
             tool_name='Bash',tool_use_id=str(uuid4()),input=dict(command='echo fixture')))
        reply=json.loads(next(sys.stdin))
        assert reply['type']=='control_response' and reply['response']['request_id']==rid
        answer='background-'+reply['response']['response']['behavior']
        emit(type='result',subtype='success',session_id=session,result=answer,uuid=str(uuid4()),
             origin=dict(kind='task-notification'))
"""


class Activity(unittest.TestCase):
    task = fixture.LiveSession.task
    run_turn = fixture.LiveSession.run_turn

    def setUp(self):
        fixture.LiveSession.setUp(self)
        self.alerts = []
        self.got_reply = threading.Event()
        self.got_card = threading.Event()
        def record(text):
            self.alerts.append(text)
            if '收到后台回复' in text:
                self.got_reply.set()
            if '/wb 接回后台卡片' in text:
                self.got_card.set()
        self.bridge.activity_notify = record
        self.desktop = self.enterContext(patch.object(engine, '_real_desktop', return_value=True))
        self.enterContext(patch.object(engine, 'project_meta', return_value=self.a.meta))

    def send(self, prompt, *, rid=None, card=None, selected='拒绝', sid='a'):
        body = dict(model=engine.LABEL,messages=[dict(role='user',content=prompt)],
                    tools=[dict(function=dict(name='AskUserQuestion'))])
        headers = {'x-conversation-id':sid,'x-conversation-request-id':rid or uuid4().hex}
        if card:
            q = json.loads(card['function']['arguments'])['questions'][0]['question']
            body['messages'].extend([dict(role='assistant',tool_calls=[card]),
                dict(role='tool',tool_call_id=card['id'],content=' · '+q+' → '+selected)])
        return self.bridge.dispatch(headers, body)

    def test_idle_reply_can_be_read_without_inference_or_duplicate(self):
        self.got_reply.clear()
        state = self.task('fixture')
        proc, answer = self.run_turn('background',state=state)
        self.assertEqual(answer, '1:background')
        self.assertTrue(self.got_reply.wait(timeout=4))
        self.assertNotIn('background output', ''.join(self.alerts))
        self.assertNotIn('background output',self.send('/wb 后台通知')[0])
        self.desktop.return_value = False
        with self.assertRaises(engine.Blocked):
            self.send('/wb 后台通知',sid='fixture')
        self.desktop.return_value = True
        receipt = state.receipt
        for _ in range(2):
            text, card = self.send('/wb 后台通知',sid='fixture')
            self.assertEqual(text.count('background output'), 1)
            self.assertIsNone(card)
        self.assertIs(receipt,state.receipt)
        notes=[]
        self.assertEqual(self.run_turn('next',state=state,progress=notes.append),(proc,'2:next'))
        self.assertNotIn('background output',''.join(notes))
        state.session = str(uuid4())
        self.assertNotIn('background output',self.send('/wb 后台通知',sid='fixture')[0])
        self.assertEqual(self.spawn.call_count,1)

    def test_live_card_requires_explicit_user_choice_and_preserves_process(self):
        self.enterContext(patch.object(fixture,'CLI',fixture.CLI+IDLE_CARD))
        for choice, behavior in (('拒绝','deny'),('仅允许本次','allow')):
            with self.subTest(behavior=behavior):
                self.got_card.clear()
                self.got_reply.clear()
                state=self.task(behavior)
                proc,_=self.run_turn('pending',state=state)
                self.assertTrue(self.got_card.wait(timeout=4))
                receipt=state.receipt
                prompt='/wb 接回后台卡片'
                self.assertIn(prompt,self.send('/wb 后台通知',sid=behavior)[0])
                rid=uuid4().hex
                text,card=self.send(prompt,rid=rid,sid=behavior)
                self.assertIsNotNone(card,text)
                self.assertFalse(self.got_reply.is_set())
                self.assertIsNone(self.send('/wb 后台通知',sid=behavior)[1])
                text,card=self.send(prompt,rid=rid,card=card,selected=choice,sid=behavior)
                self.assertIsNone(card,text)
                self.assertTrue(self.got_reply.wait(timeout=4),text)
                self.assertIn('background-'+behavior,self.send('/wb 后台通知',sid=behavior)[0])
                self.assertIs(receipt,state.receipt)
                self.assertEqual(self.run_turn('next',state=state),(proc,'2:next'))
                self.assertNotIn('echo fixture',''.join(self.alerts))
        self.assertEqual(self.spawn.call_count,2)

    def test_pending_card_survives_other_session_choices(self):
        self.enterContext(patch.object(fixture,'CLI',fixture.CLI+IDLE_CARD))
        self.got_card.clear()
        self.got_reply.clear()
        state=self.task('fixture')
        proc,_=self.run_turn('pending',state=state)
        self.assertTrue(self.got_card.wait(timeout=4))
        # The CLI changes its own mode without a new process.
        self.assertIn('已进入计划模式', self.send('/cc-plan',sid='fixture')[0])
        self.assertIn('已退出计划模式', self.send('/wb 退出计划模式',sid='fixture')[0])
        other=str(uuid4())
        with patch.object(engine,'_hist_path'),patch.object(engine,'_hist_sessions',return_value={other:(1,None)}):
            for command in ('/cc-branch','/resume '+other):
                text,card=self.send(command,sid='fixture')
                self.assertIsNone(card)
                self.assertIn('/wb 接回后台卡片',text)
                self.assertIsNone(state.pending_fork)
                self.assertIsNone(proc.poll())
                self.assertTrue(engine._activity_pending(self.bridge,state))
        self.assertFalse(self.got_reply.is_set())
        rid=uuid4().hex
        prompt='/wb 接回后台卡片'
        text,card=self.send(prompt,rid=rid,sid='fixture')
        self.assertIsNotNone(card,text)
        self.send(prompt,rid=rid,card=card,selected='拒绝',sid='fixture')
        self.assertTrue(self.got_reply.wait(timeout=4))
        self.assertIn('background-deny',self.send('/wb 后台通知',sid='fixture')[0])

    def test_withdrawn_request_is_not_recreated(self):
        proc,_=self.run_turn('idle-control')
        self.assertTrue(self.got_reply.wait(timeout=4))
        self.assertNotIn('接回后台卡片',self.send('/wb 后台通知')[0])
        text,card=self.send('/wb 接回后台卡片')
        self.assertIsNone(card)
        self.assertIn('没有',text)
        self.assertEqual(self.run_turn('next'),(proc,'2:next'))

    def test_failed_verification_never_submits_and_old_card_cannot_be_used(self):
        self.enterContext(patch.object(fixture,'CLI',fixture.CLI+IDLE_CARD))
        proc,_=self.run_turn('pending')
        self.assertTrue(self.got_card.wait(timeout=4))
        prompt='/wb 接回后台卡片'
        rid=uuid4().hex
        _,old=self.send(prompt,rid=rid)
        self.desktop.return_value=False
        with self.assertRaises(engine.Blocked):
            self.send(prompt,rid=rid,card=old,selected='仅允许本次')
        self.desktop.return_value=True
        rid2=uuid4().hex
        text,card=self.send('/wb 接回任务',rid=rid2)
        self.assertIsNotNone(card,text)
        self.assertNotEqual(card['id'],old['id'])
        with self.assertRaises(engine.Blocked):
            self.send(prompt,rid=rid,card=old,selected='仅允许本次')
        self.assertFalse(self.got_reply.is_set())
        self.send('/wb 接回任务',rid=rid2,card=card,selected='拒绝')
        self.assertTrue(self.got_reply.wait(timeout=4))
        self.assertIn('background-deny',self.send('/wb 后台通知')[0])
        self.assertEqual(self.run_turn('next'),(proc,'2:next'))

    def test_no_relaunch_when_environment_changed(self):
        self.enterContext(patch.object(fixture,'CLI',fixture.CLI+IDLE_CARD))
        proc,_=self.run_turn('pending')
        self.assertTrue(self.got_card.wait(timeout=4))
        self.env['CHANGED']='yes'
        text,card=self.send('/wb 接回后台卡片')
        self.assertIsNone(card)
        self.assertIn('未启动新会话',text)
        self.assertFalse(self.got_reply.is_set())
        self.assertEqual(self.spawn.call_count,1)
        self.assertIsNone(proc.poll())
        self.assertIn(self.a,self.bridge.live_sessions)

    def test_idle_withdrawal_without_result_does_not_absorb_the_next_reply(self):
        cli=fixture.CLI+"""
    if prompt == 'withdraw-idle':
        key=str(uuid4())
        emit(type='control_request',request_id=key,request=dict(subtype='can_use_tool',tool_name='Bash',
             tool_use_id=str(uuid4()),input=dict(command='echo fixture')))
        emit(type='control_cancel_request',request_id=key)
"""
        self.enterContext(patch.object(fixture,'CLI',cli))
        received=threading.Event()
        original=engine._CliChannel.put
        def put(c,e):
            original(c,e)
            if e and e.get('type')=='control_cancel_request':received.set()
        with patch.object(engine._CliChannel,'put',put):
            proc,_=self.run_turn('withdraw-idle')
            self.assertTrue(received.wait(timeout=4))
        self.assertNotIn('接回后台卡片',self.send('/wb 后台通知')[0])
        self.assertEqual(self.run_turn('next'),(proc,'2:next'))

    def test_large_stream_no_raw_thoughts_only_one_notice(self):
        self.a.session=sid=str(uuid4())
        channel=engine._CliChannel(Mock())
        channel.inbox=queue.Queue()
        channel.activity_stream=engine._ActivityStream(self.a.activity,engine._live_binding(self.a),self.alerts.append)
        channel.submitting('foreground',primary=True)
        channel._classify(dict(type='result', subtype='success',session_id=sid,user_message_uuid='foreground'))
        channel._classify(dict(type='system',subtype='task_notification',session_id=sid))
        def put(**payload):
            frame=channel._classify(dict(session_id=sid,**payload))
            if frame is not None:channel.put(frame)
        put(type='assistant',message=dict(id='m',content=[dict(type='thinking',thinking='secret')]))
        for _ in range(700):
            put(type='stream_event',event=dict(type='content_block_delta',index=1,
                 delta=dict(type='text_delta',text='a')))
        uid=str(uuid4())
        for _ in range(2):
            put(type='result',subtype='success',result='a'*700,uuid=uid,origin=dict(kind='task-notification'))
        self.assertEqual(channel.inbox.qsize(),1)
        self.assertEqual(len(self.alerts),1)
        self.assertEqual(self.a.activity.show(self.a).split('\n\n')[-1], 'a'*700)

    def test_history_eviction_does_not_replay_a_read_notice(self):
        box=self.a.activity
        self.a.session=sid=str(uuid4())
        scope=engine._live_binding(self.a)
        stream=engine._ActivityStream(box,scope,None)
        box.add(scope,sid,'noticed')
        self.assertIn('noticed',self.send('/wb 后台通知')[0])
        for _ in range(16):box.add(scope,sid,'a'*34000)
        self.assertEqual(len(box.rows),16)
        self.assertIn('已截短',box.rows[-1]['text'])
        self.assertNotIn('noticed',stream.take(self.a,True))
        self.assertEqual(stream.take(self.a,True),[])

    def test_thinking_signal_emitted_once_while_clock_can_restart(self):
        channel=engine.Output(None,True)
        channel.frame=Mock()
        for _ in range(3):
            channel.thinking()
            self.assertIsNotNone(channel.wait_started)
            channel.end_thinking()
            self.assertIsNone(channel.wait_started)
        signals=[call.args[0] for call in channel.frame.call_args_list if 'reasoning_content' in call.args[0]]
        self.assertEqual(signals,[{'reasoning_content':'Claude Code 正在思考…'}])

    def test_real_status_only_and_no_body_in_local_notifications(self):
        turn = engine.Turn(self.bridge,self.a,uuid4().hex,'test',True)
        turn.desktop_proof=True
        out,notes=[],[]
        turn.emit,turn.progress=out.append,notes.append
        ev=engine.NativeEvents(turn)
        for status in ('allowed_warning','rejected','rejected','allowed'):
            ev.feed(dict(type='rate_limit_event',rate_limit_info=dict(status=status,resetsAt=1800000000)))
        self.assertEqual(len(notes),3)
        self.assertIn('仍允许',notes[0])
        self.assertIn('重置时间',notes[1])
        self.assertEqual(ev.rate_status,'')
        self.assertEqual(len(self.alerts),2)
        self.bridge.activity_notify=Mock(side_effect=OSError)
        ev.feed(dict(type='rate_limit_event',rate_limit_info=dict(status='rejected')))
        self.assertEqual(ev.rate_status,'请求受限')
        notes.clear()
        ev.feed(dict(type='assistant',message=dict(id='a',content=[dict(
            type='tool_use',name='Bash',id='t',input=dict(command='echo private'))])))
        ev.feed(dict(type='user',message=dict(content=[dict(
            type='tool_result',tool_use_id='t',content='done')])))
        self.assertEqual(len(notes),1,notes)
        self.assertIn('完成',notes[0])
        self.assertIn('echo private',notes[0])
        self.assertNotIn('echo private',str(self.alerts))
        self.assertEqual(out,[])
