"""Desktop wire and CLI peer, no real shell action, server, project or model."""
from pathlib import Path
import sys,unittest,threading

D=Path(__file__).resolve().parent
sys.path.insert(0,str(D))
import front_test as f
from front_test import http,flow

class RealTime(unittest.TestCase):
    setUp=f.Front.setUp
    fixture=f.Front.fixture
    send=f.Front.send
    answer=f.Front.answer
    rows=f.Front.rows
    state=f.Front.state
    until=f.Front.until
    release=f.Front.release
    def start(self,mode='front',more=False):
        self.fixture(mode)
        if more:(self.root/'expect-two').touch()
        result,q=self.send('/wb 实时对话 海边周末')
        self.assertIsNone(q,result)
        self.assertIn('实时对话已开始',result)
        self.assertNotRegex(result,r'(?:三|3)\s*分钟')
        self.until(lambda:self.state().session and self.rows('front'),'missing CLI marker')
        self.sid=self.state().session
        self.assertTrue(self.state().current.detached)
        self.assertEqual([x['prompt'] for x in self.rows('user')],['海边周末'])
        return result
    def verify(self,q):
        self.assertTrue(q)
        self.assertEqual(http.question(q)['header'],'前台插话')
    def test_history_edits_do_not_control_the_live_process(self):
        self.start()
        msg,q=self.send('修改要求')
        self.verify(q)
        self.assertIn('fresh-result',msg+self.answer(q,'继续看回复')[0])
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(len(self.rows('args')),1)

    def test_history_edits_do_not_replace_a_followup(self):
        self.start()
        self.release()
        self.f.idle()
        msg,q=self.send('改了要求')
        self.assertIsNone(q)
        self.assertLess(msg.index('original-result'),msg.index('fresh-result'))
        self.assertEqual(self.rows('user')[-1]['prompt'],'改了要求')
    def test_main_addition_same_process(self):
        self.start()
        msg,q=self.send('改为只写一句话')
        self.verify(q)
        self.assertNotIn('已中断上一轮',msg)
        result,n=self.answer(q,'继续看回复')
        self.assertIsNone(n,result)
        self.assertEqual(result.count('fresh-result'),1)
        self.assertEqual([x['prompt'] for x in self.rows('user')],['海边周末','改为只写一句话'])
        self.assertFalse(self.rows('interrupt'))
        self.assertIsNone(self.rows('args')[-1]['resume'])
        self.assertEqual(self.sid,self.state().session)
        self.assertFalse(self.rows('error'))
    def test_main_multiple_changes(self):
        self.start(more=True)
        msg,q=self.send('只保留目的地')
        self.verify(q)
        (self.root/'continue').touch()
        msg,q=self.answer(q,'改为出发地')
        self.verify(q)
        self.assertNotIn('已中断上一轮',msg)
        result,n=self.answer(q,'继续看回复')
        self.assertIsNone(n,result)
        self.assertEqual(result.count('fresh-result'),1)
        self.assertEqual([x['prompt'] for x in self.rows('user')],['海边周末','只保留目的地','改为出发地'])
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual([a['resume'] for a in self.rows('args')],[None])
    def test_continuous_card(self):
        self.fixture('front')
        msg,q=self.send('/wb 连续插话 旅行')
        self.verify(q)
        msg,q=self.answer(q,'补充一站')
        self.verify(q)
        self.assertNotIn('已中断上一轮',msg)
        self.assertIn('fresh-result',self.answer(q,'继续看回复')[0])
        self.assertFalse(self.rows('interrupt'))
    def test_stop(self):
        self.start()
        resp,q=self.send('/wb 停止本轮')
        self.assertIsNone(q,resp)
        self.assertIn('已停止',resp)
        self.assertEqual(len(self.rows('interrupt')),1)
        self.assertEqual(len(self.rows('args')),1)
    def test_stop_task(self):
        self.start()
        self.assertIn('中断',self.send('/wb 停止任务')[0])
        self.f.idle()
        msg,q=self.send('/wb 查看回复')
        self.assertIsNone(q,msg)
        self.assertIn('已停止',msg)
        self.assertEqual(len(self.rows('args')),1)
    def test_stop_while_front_card_owns_unread_tool_failures(self):
        self.fixture('front-used')
        cli=self.root/'fixture.py'
        cli.write_text(cli.read_text().replace("content='read-ok'","is_error=True,content='read-failed'"))
        _,card=self.send('/wb 连续插话 海边周末')
        self.verify(card)
        old=self.r
        turn=self.state().current
        (self.root/'issue-tool').touch()
        self.until(lambda:turn.job.ev.results,'no tool result')
        self.assertTrue(self.f.control(self.s,old))
        self.f.idle()
        answer,q=self.send('/wb 接回任务')
        self.assertIsNone(q,answer)
        self.assertIn('当前轮已停止',answer)
        self.assertEqual(answer.count('`Read` 未完成'),1,answer)
        self.assertNotIn('未完成',self.f.exchange(self.s,old,card=card,choice='继续看回复')[0])
        self.assertIn('没有待接回',self.send('/wb 接回任务')[0])
        self.assertEqual(len(self.rows('interrupt')),1)
    def test_main_inflight_view(self):
        self.start()
        self.assertIn('正在处理',self.send('/wb 任务进度')[0])
        timer=threading.Timer(.25,self.release)
        timer.start()
        try:msg,q=self.send('/wb 查看回复')
        finally:timer.join()
        self.assertIsNone(q,msg)
        self.assertIn('original-result',msg)
        self.assertNotIn('original-result',self.f.exchange(self.s,self.r,text='/wb 查看回复')[0])
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(len(self.rows('args')),1)
    def test_ready_view(self):
        self.start()
        self.release()
        self.f.idle()
        self.assertIn('实时对话已结束',self.send('/wb 任务进度')[0])
        result,q=self.send('/wb 查看回复')
        self.assertIsNone(q)
        self.assertIn('original-result',result)
        self.assertNotIn('original-result',self.f.exchange(self.s,self.r,text='/wb 查看回复')[0])
        self.assertFalse(self.rows('interrupt'))
        self.assertNotIn('original-result',self.send('/wb 查看回复')[0])
        self.assertEqual(len(self.rows('args')),1)
    def test_ready_update_and_replay(self):
        self.start()
        self.release()
        self.f.idle()
        msg,q=self.send('新要求')
        self.assertIsNone(q)
        self.assertLess(msg.index('original-result'),msg.index('fresh-result'))
        self.assertNotIn('上一轮已完成',msg)
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(len(self.rows('args')),2)
        self.f.exchange(self.s,self.r,text='新要求')
        self.assertEqual(len(self.rows('args')),2)

    def follow_after_native_failure(self,command):
        self.fixture('front')
        cli=self.root/'fixture.py'
        cli.write_text(cli.read_text().replace("finish('original-result')",
            "send('result',session_id=sid,subtype='error_during_execution',is_error=True,result='first failed',**answered())"))
        lead,card=self.send('/wb '+command+' 海边周末')
        if command=='实时对话':
            self.assertIsNone(card,lead)
            self.assertIn('实时对话已开始',lead)
        else:self.verify(card)
        turn=self.state().current
        self.release()
        turn.thread.join(6)
        self.assertTrue(turn.job.native_result_received)
        self.assertEqual(self.state().receipt['status'],'failed')
        msg,again=self.answer(card,'新要求') if card else self.send('新要求')
        self.assertIsNone(again,msg)
        self.assertEqual(msg.count('first failed'),1,msg)
        self.assertEqual(msg.count('fresh-result'),1,msg)
        self.assertLess(msg.index('first failed'),msg.index('fresh-result'))
        self.assertEqual([x['prompt'] for x in self.rows('user')],['海边周末','新要求'])
        self.assertFalse(self.rows('interrupt'))

    def test_realtime_followup_after_native_failure(self):
        self.follow_after_native_failure('实时对话')

    def test_card_followup_after_native_failure(self):
        self.follow_after_native_failure('连续插话')

    def test_new_message_when_result_received_but_worker_still_cleaning_up(self):
        self.start()
        turn=self.state().current
        sealed=threading.Event()
        attempted=threading.Event()
        park=turn.job._park_channel
        submit=turn.job.additions.submit
        def delay_close():
            sealed.set()
            if not attempted.wait(5):raise TimeoutError('followup did not reach queue')
            return park()
        def submit_during_close(text):
            result=submit(text)
            attempted.set()
            return result
        turn.job._park_channel=delay_close
        turn.job.additions.submit=submit_during_close
        self.release()
        self.assertTrue(sealed.wait(5))
        msg,card=self.send('继续第二条')
        self.assertTrue(attempted.is_set())
        self.assertIsNone(card,msg)
        self.assertEqual(msg.count('original-result'),1,msg)
        self.assertEqual(msg.count('fresh-result'),1,msg)
        self.assertEqual([x['prompt'] for x in self.rows('user')],['海边周末','继续第二条'])
        self.assertFalse(self.rows('interrupt'))

    def follow_after_tool_failure(self,command,stream):
        self.fixture('front-used')
        # Both native turns finish successfully. Only their tool results fail.
        # A quoted error in the original reply is ordinary CLI text.
        cli=self.root/'fixture.py'
        original='original-result\n\n工具 #98 · `Read` 未完成 · 不足 0.1 秒'
        script=cli.read_text().replace("content='read-ok'","is_error=True,content='read-failed'")
        script=script.replace("finish('original-result')",f"finish({original!r})")
        script=script.replace("finish('fresh-result')","""send('assistant',session_id=sid,message=dict(content=[
                dict(type='tool_use',id='grep1',name='Grep',input=dict(pattern='sample'))]))
            send('user',session_id=sid,message=dict(content=[
                dict(type='tool_result',tool_use_id='grep1',is_error=True,content='grep-failed')]))
            finish('fresh-result')""")
        cli.write_text(script)
        msg,first=self.send('/wb '+command+' 海边周末',stream)
        if command=='实时对话':
            self.assertIsNone(first,msg)
            self.assertIn('实时对话已开始',msg)
        else:self.verify(first)
        turn=self.state().current
        (self.root/'issue-tool').touch()
        self.until(lambda:turn.job.ev.results,'missing first tool result')
        self.release()
        turn.thread.join(6)
        self.assertFalse(turn.thread.is_alive())
        if first:
            lead,second=self.f.exchange(self.s,self.r,card=first,choice='新要求',stream=stream)
        else:lead,second=self.send('新要求',stream)
        self.assertIsNone(second,lead)
        self.assertEqual(lead.count(original),1)
        self.assertTrue(lead.startswith(original))
        tail=lead[len(original):]
        self.assertNotIn('original-result',tail)
        self.assertEqual(tail.count('fresh-result'),1,tail)
        self.assertEqual(tail.count('`Read` 未完成'),1,tail)
        self.assertEqual(tail.count('`Grep` 未完成'),1,tail)
        self.assertLess(tail.index('fresh-result'),tail.index('`Read` 未完成'))
        self.assertLess(tail.index('`Read` 未完成'),tail.index('`Grep` 未完成'))
        self.assertEqual([r['prompt'] for r in self.rows('user')],['海边周末','新要求'])
        self.assertFalse(self.rows('interrupt'))
        self.assertFalse(self.rows('error'))

    def test_ready_followup_defers_tool_failures_stream(self):
        self.follow_after_tool_failure('实时对话',True)
    def test_ready_followup_defers_tool_failures_json(self):
        self.follow_after_tool_failure('实时对话',False)
    def test_card_followup_defers_tool_failures_stream(self):
        self.follow_after_tool_failure('连续插话',True)
    def test_card_followup_defers_tool_failures_json(self):
        self.follow_after_tool_failure('连续插话',False)

    def test_tool_history_is_not_an_unresolved_approval(self):
        self.start('front-used')
        (self.root/'issue-tool').touch()
        self.until(lambda:self.state().current.job.ev.uses,'no tool event')
        msg,q=self.send('确认')
        if q:msg+=self.answer(q,'继续看回复')[0]
        self.assertIn('fresh-result',msg)
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual([r['prompt'] for r in self.rows('user')],['海边周末','确认'])

    def test_authorization_exact_label_is_not_a_grant(self):
        self.start('front-permit')
        self.release()
        self.until(lambda:self.state().current.pending,'no authorization request')
        old=self.r
        msg,q=self.send('仅允许本次')
        self.assertIsNone(q,msg)
        self.assertIn('未提交',msg)
        self.assertNotIn((self.r,'user',''),self.state().seen)
        msg,q=self.send('/wb 查看回复')
        self.assertEqual(http.question(q)['header'],'命令审批')
        self.assertIn('pwd',msg)
        self.assertFalse(self.rows('fixture-ok'))
        self.f.exchange(self.s,old,card=q,choice='仅允许本次')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('original-result',self.answer(q,'拒绝')[0])
        self.assertEqual(len(self.rows('user')),1)
        self.assertFalse(self.rows('fixture-ok'))
    def test_native_question_first(self):
        self.start('front-question')
        self.release()
        self.until(lambda:self.state().current.pending,'no question')
        self.f.advance(3600)
        msg,q=self.send('中文')
        self.assertIsNone(q,msg)
        self.assertIn('未提交',msg)
        self.assertNotIn((self.r,'user',''),self.state().seen)
        msg,q=self.send('/wb 查看回复')
        self.assertEqual(http.question(q)['header'],'Claude 提问')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('original-result',self.answer(q,'中文')[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_dont_preempt_on_bad_input(self):
        self.start()
        for text in ('/clear','/wb 实时对话 你好','/wb 反馈 12345678 允许'):
            msg,q=self.send(text)
            self.assertIsNone(q,msg)
            self.assertEqual(len(self.rows('args')),1)
            self.assertFalse(self.rows('interrupt'))
        self.release()
        self.assertIn('original-result',self.send('/wb 查看回复')[0])
    def test_stop_words_are_not_an_interrupt(self):
        self.start('front-noack')
        msg,q=self.send('不要再写了')
        self.verify(q)
        self.assertIn('fresh-result',msg+self.answer(q,'继续看回复')[0])
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(self.rows('user')[-1]['prompt'],'不要再写了')
    def test_replayed_initial_request(self):
        resp=self.start()
        r=self.r
        again,q=self.f.exchange(self.s,r,text='/wb 实时对话 海边周末')
        self.assertEqual(resp,again)
        self.assertIsNone(q)
        self.assertEqual(len(self.rows('args')),1)
        self.assertFalse(self.rows('interrupt'))
        self.release()
        self.assertIn('original-result',self.send('/wb 查看回复')[0])
    def test_hot_reload_completed(self):
        self.start()
        self.release()
        self.f.idle()
        self.f.stage(flow.ENGINE)
        self.f.reload()
        self.assertIn('original-result',self.send('/wb 查看回复')[0])
    def test_wrong_client(self):
        self.start()
        for kwargs in [dict(client='unverified'),dict(project=self.f.other),dict(tools=False)]:
            result,q=self.f.exchange(self.s,http.rid(),text='请继续',**kwargs)
            self.assertIsNone(q,result)
            self.assertNotIn('original-result',result)
            self.assertFalse(self.rows('interrupt'))
        self.release()
        self.assertIn('original-result',self.send('/wb 查看回复')[0])
    def test_direct_partial_output(self):
        self.fixture('front')
        cli=self.root/'fixture.py'
        cli.write_text(cli.read_text().replace("        deadline=time.monotonic()+6","        delta('before-interrupt')\n        deadline=time.monotonic()+6"))
        msg,q=self.send('/wb 实时对话 旅行')
        self.assertIsNone(q,msg)
        self.until(lambda:not self.state().current.events.empty(),'partial not buffered')
        msg,q=self.send('补充一站')
        self.verify(q)
        self.assertNotIn('已中断上一轮',msg)
        # WorkBuddy folds content delivered alongside a front card. The
        # complete public reply must be in the callback's visible message.
        self.assertNotIn('before-interrupt',msg)
        tail,more=self.answer(q,'继续看回复')
        self.assertIsNone(more)
        self.assertEqual(tail.count('before-interrupt'),1,tail)
        self.assertEqual(tail.count('fresh-result'),1,tail)
        self.assertLess(tail.index('before-interrupt'),tail.index('fresh-result'))
    def test_replaced_folder(self):
        self.start()
        self.release()
        self.f.idle()
        old=self.f.repo.with_name('old-a')
        self.f.repo.rename(old)
        self.f.repo.mkdir(mode=0o700)
        try:
            msg,q=self.send('补充一站')
            self.assertNotIn('original-result',msg)
            self.assertIsNone(q,msg)
            self.assertEqual(len(self.rows('user')),1)
        finally:
            self.f.repo.rmdir()
            old.rename(self.f.repo)
    def test_no_card_no_launch(self):
        self.fixture('front')
        for prompt in ('/wb 实时对话 海边','/wb 连续插话 山间'):
            msg,q=self.f.exchange(self.s,http.rid(),text=prompt,tools=False)
            self.assertIsNone(q,msg)
            self.assertIn('选择卡',msg)
        self.assertFalse(self.rows('args'))

if __name__=='__main__':unittest.main(verbosity=2)
