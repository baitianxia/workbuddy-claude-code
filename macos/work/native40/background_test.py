"""Private project, native /context and in-memory desktop, no network, no proposed commands run."""
from pathlib import Path
import sys,time,threading,unittest
D=Path(__file__).resolve().parent
sys.path.insert(0,str(D))
from unittest.mock import patch
import steering_test as h
from steering_test import http

class Background(unittest.TestCase):
    setUp=h.Interaction.setUp
    send=h.Interaction.send
    answer=h.Interaction.answer
    chat=h.Interaction.chat
    fixture=h.Interaction.fixture
    rows=h.Interaction.rows
    state=h.Interaction.state
    def launch(self,mode='echo',text='检查当前项目',stream=True):
        if mode:self.fixture(mode)
        msg,card=self.send('/wb 后台任务 '+text,stream)
        self.assertIsNone(card)
        self.assertIn('后台启动',msg)
        self.assertNotRegex(msg,r'(?:三|3)\s*分钟')
        return self.r
    def await_status(self,phase):
        end=time.monotonic()+7
        while True:
            content,q=self.chat('/wb 任务进度')
            self.assertIsNone(q)
            if phase in content:return content
            if time.monotonic()>end:self.fail((phase,content))
            time.sleep(.08)
    def test_real_cli_resume(self):
        self.launch(None,'/context',False)
        self.assertIn('完成',self.await_status('后台任务已结束'))
        message,card=self.send('/wb 接回任务',False)
        self.assertFalse(card)
        self.assertIn('qwen2.5:14b',message)
        sid=self.state().session
        self.assertIn('qwen2.5:14b',self.send('/context')[0])
        self.assertEqual(self.state().session,sid)
    def test_steer_sequential(self):
        self.launch('steer')
        rid=http.rid()
        self.assertIn('已排队',self.chat('/wb 即时追加 只看接口',rid)[0])
        self.assertIn('未重复',self.chat('/wb 即时追加 只看接口',rid)[0])
        status=self.await_status('后台任务已结束')
        self.assertIn('追加已接收 1 / 1',status)
        self.assertNotIn('second-result',status)
        body,q=self.send('/wb 接回任务')
        self.assertIsNone(q)
        self.assertIn('first-result\n\nsecond-result',body)
        self.assertNotIn('追加指令 #',body)
        self.assertEqual([i['text'] for i in self.rows('added')],['只看接口'])
    def test_single_consumer(self):
        rid=self.launch()
        self.f.idle()
        self.assertNotIn('后台启动',self.chat('/wb 后台任务 检查当前项目',rid)[0])
        self.assertIn('待接回',self.chat('新消息')[0])
        self.assertIn('待接回',self.chat('/wb 后台任务 切换任务')[0])
        self.assertIn('待接回',self.chat('/wb 断开项目')[0])
        body=self.send('/wb 接回任务')
        self.assertIn('synthetic-done',body[0])
        self.assertNotIn('synthetic-done',self.chat('/wb 接回任务',self.r)[0])
        self.assertIn('没有待接回',self.chat('/wb 接回任务')[0])
        self.assertEqual(len(self.rows('user')),1)
        self.assertEqual(self.rows('user')[0]['prompt'],'检查当前项目')
        self.assertIn('synthetic-done',self.send('继续')[0])
    def test_bg_does_not_grant(self):
        start=self.launch('bash')
        state=self.await_status('等待命令审批')
        self.assertIn('pwd',state)
        self.assertNotIn('剩余',state)
        self.assertIn('/wb 接回任务',self.chat('/wb 追加指令 允许')[0])
        pending=self.state().current.pending
        self.assertIn('接回',self.f.exchange(self.s,start,card=pending)[0])
        code=self.state().current.reply_key
        self.assertTrue(code)
        self.assertNotIn(code,state)
        self.assertNotIn(code,http.question(pending)['question'])
        self.assertIn('接回',self.chat('/wb 反馈 '+code+' 不执行')[0])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('审批卡片',self.chat('/wb 接回任务',tools=False)[0])
        body,card=self.send('/wb 接回任务')
        self.assertEqual(card,dict(pending,index=0))
        self.assertIn('pwd',body)
        self.assertIn('不匹配',self.f.exchange(self.s,start,card=card)[0])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(card)[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)
        self.assertIn('完成',self.chat('/wb 任务进度')[0])
    def test_bg_question_free_text(self):
        self.launch('question')
        self.await_status('等待Claude 提问')
        body,q=self.send('/wb 接回任务')
        self.assertIsNotNone(q,body)
        self.assertIn('synthetic-done',self.answer(q,'自选答案')[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)
    def test_feedback_after_pickup(self):
        self.launch('twice')
        self.await_status('等待命令审批')
        _,q=self.send('/wb 接回任务')
        _,feedback=self.answer(q,'拒绝并反馈')
        self.assertIsNotNone(feedback)
        result,fresh=self.answer(feedback,'仅检查目录内文件')
        self.assertTrue(fresh,result)
        self.assertNotEqual(q['id'],fresh['id'])
        self.assertIn('仅检查目录内文件',self.rows('denied')[0]['reason'])
        self.assertFalse(self.rows('fixture-ok'))
        text,card=self.answer(fresh,'拒绝')
        self.assertIsNone(card)
        self.assertEqual(text.count('synthetic-done'),1)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(self.state().receipt['status'],'complete')
        self.assertIn('错误 2',self.chat('/wb 任务进度')[0])
    def test_stop_unseen_card(self):
        start=self.launch('bash')
        self.await_status('等待命令审批')
        pending=self.state().current.pending
        self.assertIn('中断',self.chat('/wb 停止任务')[0])
        self.f.idle()
        msg,q=self.send('/wb 接回任务')
        self.assertFalse(q)
        self.assertIn('已停止',msg)
        self.f.exchange(self.s,start,card=pending)
        self.assertFalse(self.rows('fixture-ok'))
    def test_cancel_unseen_card_only_denies_that_tool(self):
        self.launch('bash')
        self.await_status('等待命令审批')
        self.assertIn('接回任务',self.chat('/wb 取消当前审批')[0])
        self.f.idle()
        body,q=self.send('/wb 接回任务')
        self.assertIsNone(q)
        self.assertEqual(body.count('synthetic-done'),1)
        reply,=self.rows('response')
        self.assertIs(reply['answer']['response']['interrupt'],False)
        self.assertFalse(self.rows('interrupt'))
        self.assertFalse(self.rows('fixture-ok'))
    def test_unseen_card_stays_pending_until_pickup(self):
        self.launch('bash')
        self.await_status('等待命令审批')
        pending=self.state().current.pending
        self.f.advance(7200)
        status=self.chat('/wb 任务进度')[0]
        self.assertIn('等待命令审批',status)
        self.assertNotIn('剩余',status)
        self.assertFalse(self.rows('response'))
        body,card=self.send('/wb 接回任务')
        self.assertIsNotNone(card,body)
        self.assertEqual(card['id'],pending['id'])
        self.assertFalse(self.rows('fixture-ok'))
        self.f.advance(3600)
        msg,q=self.answer(card)
        self.assertIsNone(q)
        self.assertEqual(msg.count('synthetic-done'),1)
        reply,=self.rows('response')
        self.assertEqual(reply['answer']['response']['behavior'],'allow')
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(len(self.rows('fixture-ok')),1)
    def test_early_pickup(self):
        self.launch('bash')
        body,q=self.send('/wb 接回任务')
        self.assertIn('pwd',body)
        self.assertEqual(http.question(q)['header'],'命令审批')
        self.assertIn('等待命令审批',self.chat('/wb 任务进度')[0])
        self.assertIn('synthetic-done',self.answer(q,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_idempotent_stop(self):
        self.launch('cancel')
        self.await_status('正在处理')
        previous=http.rid()
        self.assertIn('中断',self.chat('/wb 停止任务',previous)[0])
        self.f.idle()
        self.assertIn('已停止',self.send('/wb 接回任务')[0])
        self.launch('cancel')
        self.await_status('正在处理')
        self.assertIn('已处理',self.chat('/wb 停止任务',previous)[0])
        self.assertFalse(self.state().current.cancel.is_set())
        self.chat('/wb 停止任务')
        self.f.idle()
    def test_foreground_status(self):
        self.fixture('cancel')
        done=[]
        thread=threading.Thread(target=lambda:done.append(self.chat('分析')))
        thread.start()
        try:
            status=self.await_status('正在处理')
            self.assertIn('前台',status)
            self.assertNotIn('ready',status)
            self.assertIn('中断',self.chat('/wb 停止任务')[0])
        finally:
            active=self.state().current
            if active:active.cancel.set()
            thread.join(6)
        self.assertIn('已停止',done[0][0])
        self.assertIn('已停止',self.chat('/wb 任务进度')[0])
    def test_scope(self):
        self.launch()
        self.f.idle()
        for text in ('/wb 任务进度','/wb 接回任务'):
            for kwargs in [dict(client='unverified'),dict(project=self.f.other)]:
                msg,q=self.chat(text,**kwargs)
                self.assertIsNone(q)
                self.assertNotIn('synthetic-done',msg)
                self.assertNotIn('后台任务已结束',msg)
        self.assertIn('synthetic-done',self.chat('/wb 接回任务')[0])
    def test_other_conversation(self):
        self.launch()
        self.f.idle()
        other=http.task_id()
        self.f.task(other)
        for t in ('/wb 任务进度','/wb 接回任务'):
            text,q=self.f.exchange(other,http.rid(),text=t)
            self.assertFalse(q)
            self.assertNotIn('synthetic-done',text)
        self.assertIn('synthetic-done',self.chat('/wb 接回任务')[0])
    def test_hot_reload_can_only_recover_an_unflushed_pickup_once(self):
        self.launch()
        self.f.idle()
        self.fail_send(b'synthetic-done',lambda:self.send('/wb 接回任务',False))
        key=(self.r,'user','')
        state=self.state()
        inbox,index=self.f.mod._inbox(self.f.m.one,state)
        # A previous engine left a cached response in addition to its
        # unflushed inbox entry. A cached body alone proves no delivery.
        mark=self.f.mod.digest('/wb 接回任务')
        inbox[index]['pickup']=key
        state.done[key]=(mark,('synthetic-done',None))
        self.f.stage(h.flow.ENGINE)
        self.f.reload()
        self.assertNotIn('synthetic-done',self.chat('/wb 查看回复',key[0])[0])
        self.assertIn('synthetic-done',self.chat('/wb 接回任务',key[0])[0])
        self.assertNotIn('synthetic-done',self.chat('/wb 接回任务',key[0])[0])
        self.assertIn('没有待接回',self.send('/wb 接回任务')[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_hot_reload_archive(self):
        self.f.mod._BG_LIMIT=2
        self.launch()
        self.f.idle()
        inbox,key=self.f.mod._inbox(self.f.m.one,self.state())
        events=inbox[key]['events']
        saved=next(value.file for kind,value in events.queue if kind=='buffer')
        self.assertIsNotNone(saved)
        self.assertFalse(saved.closed)
        self.assertNotIn('synthetic-done',(self.state().base/'ledger.json').read_text())
        self.f.stage(h.flow.ENGINE)
        self.f.reload()
        self.assertIn('后台任务已结束',self.chat('/wb 任务进度')[0])
        self.assertIn('synthetic-done',self.send('/wb 接回任务')[0])
        self.assertTrue(saved.closed)
        self.assertIn('没有待接回',self.send('/wb 接回任务')[0])
    def test_cold_restart_restores_output_without_reexecution(self):
        rid=self.launch()
        self.f.idle()
        self.f.restart()
        self.assertIn('待接回',self.chat('/wb 消息状态')[0])
        self.assertNotIn('synthetic-done',self.chat('/wb 接回任务',client='unverified')[0])
        self.fail_send(b'[DONE]',lambda:self.send('/wb 接回任务'))
        self.f.restart()
        text,card=self.chat('/wb 接回任务')
        self.assertIsNone(card)
        self.assertEqual(text.count('synthetic-done'),1)
        self.f.restart()
        self.assertIn('HTTP 已写完',self.chat('/wb 消息状态')[0])
        self.assertIn('没有待接回',self.chat('/wb 接回任务')[0])
        self.assertIn('已处理',self.chat('/wb 后台任务 检查当前项目',rid)[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_spool_keeps_approval_and_result(self):
        self.f.mod._BG_LIMIT=2
        self.launch('bash')
        self.await_status('等待命令审批')
        body,q=self.send('/wb 接回任务')
        self.assertIn('pwd',body)
        self.assertTrue(q)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(q)[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)
        self.assertFalse(self.rows('interrupt'))

    def fail_send(self,token,request):
        # Simulate a transport failure in the real HTTP handler. The client
        # decoder is intentionally bypassed for the incomplete wire message.
        original=http.MemoryRequest.sendall
        failed=[]
        def broken(conn,data):
            if token in data:
                failed.append(token)
                raise BrokenPipeError()
            original(conn,data)
        with patch.object(http.MemoryRequest,'sendall',broken),patch.object(http,'decode',return_value=None):
            request()
        self.assertEqual(failed,[token])

    def test_card_delivery_failure_does_not_decide_or_interrupt(self):
        self.fixture('bash')
        self.fail_send(b'AskUserQuestion',lambda:self.send('测试'))
        prior=self.r
        turn=self.state().current
        self.assertTrue(turn.detached)
        self.assertFalse(turn.cancel.is_set())
        card=turn.pending
        self.assertTrue(card)
        self.assertIn('接回',self.f.exchange(self.s,prior,card=card)[0])
        self.assertNotIn('pwd',self.chat('/wb 接回任务',client='unknown')[0])
        self.assertFalse(self.rows('response'))
        body,q=self.send('/wb 接回任务')
        self.assertIn('pwd',body)
        self.assertEqual(card['id'],q['id'])
        self.assertIn('不匹配',self.f.exchange(self.s,prior,card=q)[0])
        self.assertIn('synthetic-done',self.answer(q)[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)
        self.assertFalse(self.rows('interrupt'))

    def test_broken_stream_preserves_display_and_pending_tool(self):
        self.fixture('bash')
        self.fail_send(b'pwd',lambda:self.send('测试'))
        self.await_status('等待命令审批')
        self.assertFalse(self.rows('response'))
        body,q=self.send('/wb 接回任务')
        self.assertIn('pwd',body)
        self.assertTrue(q)
        self.assertIn('synthetic-done',self.answer(q,'拒绝')[0])
        self.assertFalse(self.rows('interrupt'))
        self.assertFalse(self.rows('fixture-ok'))

    def test_pending_tool_can_be_stopped_after_disconnect(self):
        self.fixture('bash')
        self.fail_send(b'AskUserQuestion',lambda:self.send('测试'))
        self.assertIn('中断',self.chat('/wb 停止任务')[0])
        self.f.idle()
        self.assertIn('已停止',self.send('/wb 接回任务')[0])
        self.assertFalse(self.rows('fixture-ok'))

    def test_finished_foreground_delivery_recovered(self):
        for stream,token in ((True,b'[DONE]'),(False,b'synthetic-done')):
            with self.subTest(stream=stream):
                self.fixture('echo')
                self.fail_send(token,lambda:self.send('测试',stream))
                self.f.idle()
                self.assertIn('synthetic-done',self.send('/wb 接回任务')[0])
                self.assertIn('没有待接回',self.send('/wb 接回任务')[0])
                self.assertEqual(len(self.rows('user')),1)

    def test_unflushed_background_result_is_retryable(self):
        for stream,same in ((True,False),(False,True)):
            with self.subTest(stream=stream,same=same):
                self.launch()
                self.f.idle()
                self.fail_send(b'synthetic-done',lambda:self.send('/wb 接回任务',stream))
                result,q=self.chat('/wb 接回任务',self.r if same else None)
                self.assertIn('synthetic-done',result)
                self.assertIsNone(q)
                self.assertIn('没有待接回',self.send('/wb 接回任务')[0])
                self.assertEqual(len(self.rows('user')),1)
    def test_no_op_pickup_cannot_bind_next(self):
        previous=http.rid()
        self.assertIn('没有待接回',self.chat('/wb 接回任务',previous)[0])
        self.launch('bash')
        self.await_status('等待命令审批')
        text,q=self.chat('/wb 接回任务',previous)
        self.assertIn('已处理',text)
        self.assertIsNone(q)
        self.assertTrue(self.state().current.detached)
        msg,q=self.send('/wb 接回任务')
        self.assertIn('在卡内输入完整选项名也会生效。',http.question(q)['question'])
        self.assertEqual(http.question(q)['options'][1]['label'],'仅允许本次')
        self.assertIn('synthetic-done',self.answer(q,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_results_prompt_reaches_cli(self):
        self.fixture('echo')
        self.send('查看结果')
        self.assertEqual(self.rows('user')[0]['prompt'],'查看结果')
    def test_background_plain_prompts(self):
        self.fixture('echo')
        for text in ('启用扩展','确认','修复并复测 pwd','!important','! pwd'):
            self.assertIn('后台启动',self.send('/wb 后台任务 '+text)[0])
            self.f.idle()
            self.assertIn('synthetic-done',self.send('/wb 接回任务')[0])
            self.assertEqual(self.rows('user')[-1]['prompt'],text)
    def test_restricted(self):
        self.fixture('echo')
        for txt in ('/wb 后台任务 /clear','/wb 后台任务'):
            self.assertNotIn('后台启动',self.chat(txt)[0])
        self.assertIn('处理审批',self.chat('/wb 后台任务 示例',tools=False)[0])
        self.assertFalse(self.rows('args'))
    def test_first_message_of_a_task(self):
        self.fixture('echo')
        other=http.task_id()
        self.f.task(other)
        self.assertIn('后台启动',self.f.exchange(other,http.rid(),text='/wb 后台任务 项目分析')[0])
        self.assertNotIn('后台启动',self.f.exchange(http.task_id(),http.rid(),text='/wb 后台任务 项目分析',client='unknown')[0])
if __name__=='__main__':unittest.main(verbosity=2)
