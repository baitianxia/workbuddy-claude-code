"""One WorkBuddy request at a time, with a synthetic stream-json peer in a private HOME."""
import copy
import json
from pathlib import Path
import sys
import threading
import time
import unittest

D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native32'))
import flow_test as flow
from flow_test import http

VIEW={'Read','Glob','Grep','AskUserQuestion'}
FULL=VIEW|{'Bash','Write','Edit','Task','Skill','Workflow'}

# A gate keeps the first request open until the test explicitly releases it.
# While waiting, handle native interrupt on stdin and record it before ack.
# No real commands or API calls are issued, even for the permission test.
PEER="""    if mode in ('front','front-used','front-permit','front-question','front-noack','form-front','form-after-feedback'):
        import select,time
        record('front',session=sid)
        if option('--resume'):
            finish('fresh-result')
            return
        if mode=='front-used':
            tool_deadline=time.monotonic()+6
            while not (root/'issue-tool').exists():
                assert time.monotonic()<tool_deadline
                time.sleep(.01)
            send('assistant',session_id=sid,parent_tool_use_id=None,message=dict(content=[
                dict(type='tool_use',id='read1',name='Read',input=dict(file_path='sample.txt'))]))
            send('user',session_id=sid,parent_tool_use_id=None,message=dict(content=[
                dict(type='tool_result',tool_use_id='read1',content='read-ok')]))
        deadline=time.monotonic()+6
        while not (root/'release').exists():
            assert time.monotonic()<deadline,'frontend did not signal the synthetic CLI'
            if select.select([sys.stdin],[],[],.015)[0]:
                # Both messages can already be in the stdin buffer, where
                # select() no longer reports the second one.
                for _ in range(2 if (root/'expect-two').exists() else 1):
                    msg=receive()
                    assert msg['type']=='user' and msg['session_id']==sid
                    record('user',prompt=msg['message']['content'])
                    print(json.dumps(dict(type='user',session_id=sid,uuid=msg['uuid'],isReplay=True,message=msg['message'])),flush=True)
                finish('fresh-'+'result',every=True)
                return
        if mode in ('front-permit','form-after-feedback'):
            call('Bash',dict(command='pwd'))
        if mode in ('form-front','form-after-feedback'):
            call('AskUserQuestion',form(),2 if mode=='form-after-feedback' else 1)
        if mode=='front-question':
            call('AskUserQuestion',dict(questions=[dict(header='语言',question='选择语言？',multiSelect=False,
                 options=[dict(label='中文',description='第一项'),dict(label='英语',description='第二项')])]))
        finish('original-result')
        return
"""

class Front(unittest.TestCase):
    setUp=flow.Exchange.setUp
    send=flow.Exchange.send
    answer=flow.Exchange.answer
    rows=flow.Exchange.rows

    def fixture(self,mode):
        flow.Exchange.fixture(self,mode)
        cli=self.root/'fixture.py'
        marker="    if mode=='cancel':"
        script=cli.read_text()
        self.assertEqual(script.count(marker),1)
        script=script.replace(marker,PEER+marker)
        marker="        record('interrupt')"
        self.assertEqual(script.count(marker),1)
        script=script.replace(marker,marker+"\n        if mode=='front-noack':raise SystemExit(0)")
        compile(script,'fixture','exec')
        cli.write_text(script)

    def state(self):
        return self.f.m.one.states[self.s]

    def until(self,condition,reason):
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            if condition():return
            time.sleep(.015)
        self.fail((reason,self.log.read_text()))

    def start(self,mode='front',tools=FULL,stream=True):
        self.fixture(mode)
        text,self.card=self.send('/wb 可插话 你好',stream=stream)
        self.assertIsNotNone(self.card,text)
        q=http.question(self.card)
        self.assertEqual(q['header'],'前台插话')
        self.assertNotRegex(q['question'],r'(?:三|3)\s*分钟')
        self.assertEqual([v['label'] for v in q['options']],['继续看回复','停止本轮'])
        self.until(lambda:self.state().session and self.rows('front'),'no verified CLI session')
        self.sid=self.rows('front')[0]['session']
        self.assertEqual(self.state().session,self.sid)
        self.assertEqual([x['prompt'] for x in self.rows('user')],['你好'])
        args,=self.rows('args')
        self.assertIsNone(args['resume'])
        self.assertEqual(set(args['tools']),tools)
        self.assertFalse(self.rows('result'))

    def release(self):
        (self.root/'release').touch()

    def completed(self,body):
        text,card=body
        self.assertIsNone(card,text)
        self.f.idle()
        self.assertEqual(text.count('original-result'),1,text)
        self.assertEqual(len(self.rows('args')),1)
        self.assertFalse(self.rows('interrupt'))
        self.assertFalse(self.rows('error'))

    def original(self):
        self.release()
        self.completed(self.answer(self.card,'继续看回复'))

    def update(self,message,**kw):
        text,card=self.f.exchange(self.s,self.r,card=self.card,choice=message,**kw)
        if card:
            self.assertEqual(http.question(card)['header'],'前台插话')
            tail,card=self.answer(card,'继续看回复')
            text+=tail
        self.assertIsNone(card,text)
        self.f.idle()
        self.assertNotIn('original-result',text)
        self.assertEqual(text.count('fresh-result'),1,text)
        self.assertFalse(self.rows('error'))
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(len(self.rows('args')),1)
        self.assertEqual(self.state().session,self.sid)
        self.assertEqual([x['prompt'] for x in self.rows('user')],['你好',message])

    def test_continue(self):
        self.start()
        self.original()

    def test_stop(self):
        self.start()
        text,card=self.answer(self.card,'停止本轮')
        self.assertIsNone(card,text)
        self.f.idle()
        self.assertNotIn('original-result',text)
        self.assertEqual(len(self.rows('interrupt')),1)
        self.assertEqual(len(self.rows('args')),1)
        self.assertFalse(self.rows('error'))

    def test_same_process_addition_and_duplicate(self):
        self.start()
        self.update('改为只解释接口')
        for choice in ('改为只解释接口','不同的要求'):
            self.answer(self.card,choice)
        self.f.idle()
        self.assertEqual(len(self.rows('args')),1)
        self.assertEqual(len(self.rows('user')),2)
        self.assertFalse(self.rows('interrupt'))

    def test_structured_json_callback(self):
        self.start(stream=False)
        self.update('保留  空格。\n分为两段说明。',structured=True,stream=False)

    def foreign(self,sid,request,**kw):
        text,q=self.f.exchange(sid,request,card=self.card,choice='不应提交',**kw)
        self.assertIsNone(q,text)
        self.assertNotIn('fresh-result',text)
        self.assertEqual(len(self.rows('user')),1)
        self.original()

    def test_wrong_request(self):
        self.start()
        self.foreign(self.s,http.rid())

    def test_wrong_conversation(self):
        self.start()
        other=http.task_id()
        self.f.task(other)
        self.foreign(other,self.r)

    def test_wrong_project(self):
        self.start()
        self.foreign(self.s,self.r,project=self.f.other)

    def test_unknown_peer(self):
        self.start()
        text,q=self.f.exchange(self.s,self.r,client='unknown',card=self.card,choice='不应提交')
        self.assertIsNone(q,text)
        self.assertNotIn('original-result',text)
        self.assertFalse(self.state().current.cancel.is_set())
        self.release()
        self.completed(self.send('/wb 接回任务'))
        self.assertEqual(len(self.rows('user')),1)
        self.assertFalse(self.rows('fixture-ok'))

    def invalid(self,card,choice):
        # Let the original CLI finish AFTER the invalid receipt arrives.
        timer=threading.Timer(.3,self.release)
        timer.start()
        try:self.completed(self.answer(card,choice))
        finally:
            timer.cancel()
            timer.join()

    def test_tampered_question(self):
        self.start()
        card=copy.deepcopy(self.card)
        args=json.loads(card['function']['arguments'])
        args['questions'][0]['question']='篡改题目'
        card['function']['arguments']=json.dumps(args)
        self.invalid(card,'改为检查界面')

    def test_command_not_forwarded(self):
        self.start()
        self.invalid(self.card,'/clear')

    def test_plain_confirmation_is_a_prompt(self):
        self.start()
        self.update('确认')
        self.assertFalse(self.rows('fixture-ok'))

    def test_front_update_after_hours(self):
        self.start()
        self.f.advance(7200)
        self.update('用中文逐句说明')

    def test_session_changed(self):
        self.start()
        self.state().session=http.task_id()
        self.invalid(self.card,'不得投递到另一个会话')

    def finish_original(self):
        self.start()
        self.release()
        turn=self.state().current
        self.assertTrue(turn.front_finished.wait(4),'original CLI still running with the card visible')
        turn.thread.join(2)
        self.assertFalse(turn.thread.is_alive(),'completed front card held a worker thread')
        self.assertEqual(self.state().receipt['status'],'complete')

    def test_pickup_completed_front_after_hours(self):
        self.finish_original()
        previous=self.r
        self.f.advance(7200)
        self.assertIn('/wb 接回任务',self.send('/wb 任务进度')[0])
        self.completed(self.send('/wb 接回任务'))
        self.assertNotIn('original-result',self.send('/wb 接回任务')[0])
        text,more=self.f.exchange(self.s,previous,card=self.card,choice='不再追加')
        self.assertIsNone(more,text)
        self.assertNotIn('original-result',text)
        self.assertEqual(len(self.rows('user')),1)

    def test_completed_before_reply(self):
        self.finish_original()
        text,q=self.answer(self.card,'继续分析新需求')
        self.assertIsNone(q,text)
        self.f.idle()
        self.assertEqual(text.count('original-result'),1,text)
        self.assertEqual(text.count('fresh-result'),1,text)
        self.assertLess(text.index('original-result'),text.index('fresh-result'))
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual([v['resume'] for v in self.rows('args')],[None,self.sid])
        self.assertEqual(self.rows('user')[1]['prompt'],'继续分析新需求')

    def test_hot_reload_waits_for_visible_card(self):
        self.finish_original()
        self.f.advance(7200)
        self.f.stage(flow.ENGINE)
        self.assertTrue(self.f.m.busy())
        self.assertFalse(self.f.m.scan(),'hot reload discarded the unread result')
        self.original()
        self.f.reload()
        self.assertEqual(self.state().session,self.sid)

    def test_followup_needs_no_interrupt_ack(self):
        self.start('front-noack')
        self.update('不应重新启动')

    def test_front_requires_card_channel(self):
        self.fixture('front')
        for prompt in ('/wb 开启插话','/wb 可插话 你好'):
            text,q=self.f.exchange(self.s,http.rid(),text=prompt,tools=False)
            self.assertIsNone(q,text)
            self.assertIn('插话',text)
        self.assertFalse(self.rows('args'))
        self.assertFalse(getattr(self.state(),'front_auto',False))

    def test_toggle_is_opt_in(self):
        self.fixture('front')
        self.assertIn('开启插话',self.send('/wb 开启插话')[0])
        _,self.card=self.send('你好')
        self.assertEqual(http.question(self.card)['header'],'前台插话')
        self.assertIn('Skill',self.rows('args')[0]['tools'])
        self.original()
        self.assertIn('关闭插话',self.send('/wb 关闭插话')[0])
        text,q=self.send('请继续')
        self.assertIsNone(q,text)
        self.assertIn('fresh-result',text)
        self.assertEqual([v['prompt'] for v in self.rows('user')],['你好','请继续'])

    def test_auto_update_preserves_tools(self):
        self.fixture('front')
        self.assertIn('开启插话',self.send('/wb 开启插话')[0])
        _,self.card=self.send('你好')
        self.assertEqual(http.question(self.card)['header'],'前台插话')
        self.sid=self.state().session
        self.assertTrue(self.sid)
        self.assertIn('Skill',self.rows('args')[0]['tools'])
        self.update('说明接口分层')

    def test_duplicate_original_request(self):
        self.start()
        _,q=self.f.exchange(self.s,self.r,text='/wb 可插话 你好')
        self.assertEqual(q,self.card)
        self.assertEqual(len(self.rows('args')),1)
        self.original()
        text,q=self.f.exchange(self.s,self.r,text='/wb 可插话 你好')
        self.assertIsNone(q,text)
        self.assertEqual(len(self.rows('args')),1)

    def pending_native(self,mode):
        self.start(mode)
        self.release()
        def pending():
            turn=self.state().current
            return turn and turn.waiting() and turn.job.waiting_on=='permit-1'
        self.until(pending,'native permission was blocked by the front card')

    def cancel_hidden(self,mode):
        self.pending_native(mode)
        old=self.r
        if mode=='form-front':
            issued=self.state().current.pending
            self.assertEqual(len(json.loads(issued['function']['arguments'])['questions']),4)
        result=self.send('/wb 取消当前审批')
        self.completed(result)
        self.assertEqual(self.f.exchange(self.s,self.r,text='/wb 取消当前审批'),('',None))
        self.f.exchange(self.s,old,card=self.card,choice='停止本轮')
        response,=self.rows('response')
        reply=response['answer']['response']
        self.assertEqual((reply['behavior'],reply['toolUseID']),('deny','use-1'))
        self.assertIs(reply['interrupt'],False)
        self.assertNotIn('updatedInput',reply)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('interrupt'))

    def test_cancel_hidden_form_keeps_receiving(self):
        self.cancel_hidden('form-front')

    def test_cancel_hidden_approval_keeps_receiving(self):
        self.cancel_hidden('front-permit')

    def test_feedback_retires_front_card_before_following_form(self):
        self.pending_native('form-after-feedback')
        old=self.r
        code=self.state().current.reply_key
        self.assertTrue(code)
        self.assertIn('/wb 反馈 '+code,self.send('/wb 任务进度')[0])
        note='/wb 反馈 '+code+' 不运行'
        text,card=self.send(note)
        self.assertIsNotNone(card,text)
        specs=json.loads(card['function']['arguments'])['questions']
        self.assertEqual([q['multiSelect'] for q in specs],[True,False,True,False])
        self.assertEqual(self.f.exchange(self.s,self.r,text=note),(text,card))
        self.f.exchange(self.s,old,card=self.card,choice='停止本轮')
        self.assertEqual(len(self.rows('response')),1)
        values=['Rust, Python, Go','详情','日志, 补充 A → B, C','仅允许本次']
        raw='\n'.join(' · '+q['question']+' → '+v for q,v in zip(specs,values))
        result=self.f.exchange(self.s,self.r,card=card,form_result=raw)
        self.assertIn('original-result',result[0])
        self.completed(result)
        self.assertEqual(self.f.exchange(self.s,self.r,card=card,form_result=raw),('',None))
        denied,answered=[row['answer']['response'] for row in self.rows('response')]
        self.assertEqual((denied['behavior'],denied['toolUseID']),('deny','use-1'))
        self.assertIs(denied['interrupt'],False)
        self.assertIn('不运行',denied['message'])
        self.assertEqual((answered['behavior'],answered['toolUseID']),('allow','use-2'))
        self.assertEqual([row['name'] for row in self.rows('fixture-ok')],['AskUserQuestion'])

    def test_native_question_takes_priority(self):
        self.pending_native('front-question')
        text,q=self.answer(self.card,'先解释用途')
        self.assertIsNotNone(q,text)
        self.assertEqual(http.question(q)['header'],'Claude 提问')
        self.assertNotEqual(q['id'],self.card['id'])
        self.assertFalse(self.rows('fixture-ok'))
        self.completed(self.answer(q,http.question(q)['options'][0]['label']))
        self.assertEqual([v['name'] for v in self.rows('fixture-ok')],['AskUserQuestion'])

    def test_native_permission_takes_priority(self):
        self.pending_native('front-permit')
        # Even a typed approval label belongs to the front card only.
        text,q=self.answer(self.card,'仅允许本次')
        self.assertIsNotNone(q,text)
        self.assertEqual(http.question(q)['header'],'命令审批')
        self.assertNotEqual(q['id'],self.card['id'])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(len(self.rows('args')),1)
        self.assertIn('original-result',self.answer(q,'拒绝')[0])
        self.f.idle()
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('error'))

if __name__=='__main__':unittest.main(verbosity=2)
