"""Private project, native /context and in-memory desktop, no network, no proposed commands run."""
from pathlib import Path
import json,sys,time,threading,unittest
D=Path(__file__).resolve().parent
sys.path.insert(0,str(D))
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
        msg,card=self.send('后台任务 '+text,stream)
        self.assertIsNone(card)
        self.assertIn('后台启动',msg)
        return self.r
    def await_status(self,phase):
        end=time.monotonic()+7
        while True:
            content,q=self.chat('任务进度')
            self.assertIsNone(q)
            if phase in content:return content
            if time.monotonic()>end:self.fail((phase,content))
            time.sleep(.08)
    def test_real_cli_resume(self):
        self.launch(None,'/context',False)
        self.assertIn('完成',self.await_status('后台任务已结束'))
        message,card=self.send('接回任务',False)
        self.assertFalse(card)
        self.assertIn('qwen2.5:14b',message)
        sid=self.state().session
        self.assertIn('qwen2.5:14b',self.send('/context')[0])
        self.assertEqual(self.state().session,sid)
    def test_steer_sequential(self):
        self.launch('steer')
        rid=http.rid()
        self.assertIn('已排队',self.chat('即时追加 只看接口',rid)[0])
        self.assertIn('未重复',self.chat('即时追加 只看接口',rid)[0])
        status=self.await_status('后台任务已结束')
        self.assertIn('追加已接收 1 / 1',status)
        self.assertNotIn('second-result',status)
        body,q=self.send('接回任务')
        self.assertIsNone(q)
        self.assertIn('first-result',body)
        self.assertIn('second-result',body)
        self.assertEqual(body.count('已接收追加指令 #1'),1)
        self.assertEqual([i['text'] for i in self.rows('added')],['只看接口'])
    def test_single_consumer(self):
        rid=self.launch()
        self.f.idle()
        self.assertNotIn('后台启动',self.chat('后台任务 检查当前项目',rid)[0])
        self.assertIn('待接回',self.chat('新消息')[0])
        self.assertIn('待接回',self.chat('后台任务 切换任务')[0])
        self.assertIn('待接回',self.chat('断开项目')[0])
        body=self.send('接回任务')
        self.assertIn('synthetic-done',body[0])
        self.assertEqual(body,self.chat('接回任务',self.r))
        self.assertIn('没有待接回',self.chat('接回任务')[0])
        self.assertEqual(len(self.rows('user')),1)
        self.assertEqual(self.rows('user')[0]['prompt'],'检查当前项目')
        self.assertIn('synthetic-done',self.send('继续')[0])
    def test_bg_does_not_grant(self):
        start=self.launch('bash')
        state=self.await_status('等待命令审批')
        self.assertNotIn('pwd',state)
        self.assertIn('剩余',state)
        self.assertIn('接回任务',self.chat('追加指令 允许')[0])
        pending=self.state().current.pending
        self.assertIn('接回',self.f.exchange(self.s,start,card=pending)[0])
        code=self.state().current.reply_key
        self.assertTrue(code)
        self.assertNotIn(code,state)
        self.assertNotIn(code,http.question(pending)['question'])
        self.assertIn('接回',self.chat('反馈 '+code+' 不执行')[0])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('审批卡片',self.chat('接回任务',tools=False)[0])
        body,card=self.send('接回任务')
        self.assertEqual(card,dict(pending,index=0))
        self.assertIn('pwd',body)
        self.assertIn('不匹配',self.f.exchange(self.s,start,card=card)[0])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(card)[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)
        self.assertIn('完成',self.chat('任务进度')[0])
    def test_bg_question_free_text(self):
        self.launch('question')
        self.await_status('等待Claude 提问')
        body,q=self.send('接回任务')
        self.assertIsNotNone(q,body)
        self.assertIn('synthetic-done',self.answer(q,'自选答案')[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)
    def test_feedback_after_pickup(self):
        self.launch('twice')
        self.await_status('等待命令审批')
        _,q=self.send('接回任务')
        result,fresh=self.answer(q,'仅检查目录内文件')
        self.assertTrue(fresh,result)
        self.assertNotEqual(q['id'],fresh['id'])
        self.assertIn('仅检查目录内文件',self.rows('denied')[0]['reason'])
        self.assertFalse(self.rows('fixture-ok'))
        self.answer(fresh,'拒绝')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('已拒绝',self.chat('任务进度')[0])
    def test_stop_unseen_card(self):
        start=self.launch('bash')
        self.await_status('等待命令审批')
        pending=self.state().current.pending
        self.assertIn('中断',self.chat('停止任务')[0])
        self.f.idle()
        msg,q=self.send('接回任务')
        self.assertFalse(q)
        self.assertIn('已停止',msg)
        self.f.exchange(self.s,start,card=pending)
        self.assertFalse(self.rows('fixture-ok'))
    def test_no_card_on_expiry(self):
        self.f.mod.TTL=.6
        self.launch('bash')
        self.f.idle()
        msg,q=self.send('接回任务')
        self.assertFalse(q)
        self.assertIn('超时',msg)
        self.assertFalse(self.rows('fixture-ok'))
    def test_early_pickup(self):
        self.launch('bash')
        body,q=self.send('接回任务')
        self.assertIn('pwd',body)
        self.assertEqual(http.question(q)['header'],'命令审批')
        self.assertIn('等待命令审批',self.chat('任务进度')[0])
        self.assertIn('拒绝',self.answer(q,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_idempotent_stop(self):
        self.launch('cancel')
        self.await_status('正在处理')
        previous=http.rid()
        self.assertIn('中断',self.chat('/stop',previous)[0])
        self.f.idle()
        self.assertIn('已停止',self.send('接回任务')[0])
        self.launch('cancel')
        self.await_status('正在处理')
        self.assertIn('已处理',self.chat('/stop',previous)[0])
        self.assertFalse(self.state().current.cancel.is_set())
        self.chat('停止任务')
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
            self.assertIn('中断',self.chat('停止任务')[0])
        finally:
            active=self.state().current
            if active:active.cancel.set()
            thread.join(6)
        self.assertIn('已停止',done[0][0])
        self.assertIn('已停止',self.chat('任务进度')[0])
    def test_scope(self):
        self.launch()
        self.f.idle()
        for text in ('任务进度','接回任务'):
            for kwargs in [dict(client='unverified'),dict(project=self.f.other)]:
                msg,q=self.chat(text,**kwargs)
                self.assertIsNone(q)
                self.assertNotIn('synthetic-done',msg)
                self.assertNotIn('后台任务已结束',msg)
        self.assertIn('synthetic-done',self.chat('接回任务')[0])
    def test_other_conversation(self):
        self.launch()
        self.f.idle()
        other=http.task_id()
        self.f.task(other)
        for t in ('任务进度','接回任务'):
            text,q=self.f.exchange(other,http.rid(),text=t)
            self.assertFalse(q)
            self.assertNotIn('synthetic-done',text)
        self.assertIn('synthetic-done',self.chat('接回任务')[0])
    def test_hot_reload_archive(self):
        self.launch()
        self.f.idle()
        self.assertNotIn('synthetic-done',(self.state().base/'ledger.json').read_text())
        self.f.stage(h.flow.ENGINE)
        self.f.reload()
        self.assertIn('后台任务已结束',self.chat('任务进度')[0])
        self.assertIn('synthetic-done',self.send('接回任务')[0])
        self.assertIn('没有待接回',self.send('接回任务')[0])
    def test_cold_no_replay(self):
        rid=self.launch()
        self.f.idle()
        self.f.restart()
        self.assertIn('没有待接回',self.chat('接回任务')[0])
        self.assertIn('已处理',self.chat('后台任务 检查当前项目',rid)[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_overflow_stops(self):
        self.f.mod._BG_LIMIT=2
        self.launch('bash')
        self.f.idle()
        body,q=self.chat('接回任务')
        self.assertFalse(q)
        self.assertIn('缓冲上限',body)
        self.assertFalse(self.rows('fixture-ok'))
    def test_no_op_pickup_cannot_bind_next(self):
        previous=http.rid()
        self.assertIn('没有待接回',self.chat('接回任务',previous)[0])
        self.launch('bash')
        self.await_status('等待命令审批')
        text,q=self.chat('接回任务',previous)
        self.assertIn('已处理',text)
        self.assertIsNone(q)
        self.assertTrue(self.state().current.detached)
        msg,q=self.send('接回任务')
        self.assertIn('在卡内输入完整选项名也会生效。',http.question(q)['question'])
        self.assertEqual(http.question(q)['options'][1]['label'],'仅允许本次')
        self.assertIn('拒绝',self.answer(q,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_results_prompt_reaches_cli(self):
        self.fixture('echo')
        self.send('查看结果')
        self.assertEqual(self.rows('user')[0]['prompt'],'查看结果')
    def test_restricted(self):
        self.fixture('echo')
        for txt in ('后台任务 !pwd','后台任务 /fork','后台任务 <attachment>','后台任务','后台任务 启用扩展'):
            self.assertNotIn('后台启动',self.chat(txt)[0])
        self.assertIn('审批通道',self.chat('后台任务 示例',tools=False)[0])
        self.assertFalse(self.rows('args'))
    def test_reject_unconnected(self):
        other=http.task_id()
        self.f.task(other)
        msg,card=self.f.exchange(other,http.rid(),text='后台任务 项目分析')
        self.assertIsNone(card)
        self.assertIn('连接项目',msg)
    def test_read_only(self):
        self.fixture('echo')
        _,q=self.send('选择模式')
        self.answer(q,'只读')
        self.launch()
        self.f.idle()
        self.assertIn('synthetic-done',self.send('接回任务')[0])
        self.assertNotIn('Bash',self.rows('args')[0]['tools'])
        self.assertNotIn('Edit',self.rows('args')[0]['tools'])

if __name__=='__main__':unittest.main(verbosity=2)
