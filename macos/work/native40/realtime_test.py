"""Desktop wire and CLI peer, no real shell action, server, project or model."""
from pathlib import Path
import sys,unittest,threading,time

D=Path(__file__).resolve().parent
sys.path.insert(0,str(D if (D/'front_test.py').is_file() else D.parent/'native39'))
import front_test as f
from front_test import http,flow,UPDATE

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
        if more:
            p=self.root/'fixture.py'
            p.write_text(p.read_text().replace("if option('--resume'):", "if option('--resume') and (root/'continue').is_file():"))
        result,q=self.send('实时对话 海边周末')
        self.assertIsNone(q,result)
        self.assertIn('实时对话已开始',result)
        self.until(lambda:self.state().session and self.rows('front'),'missing CLI marker')
        self.sid=self.state().session
        self.assertTrue(self.state().current.detached)
        self.assertEqual([x['prompt'] for x in self.rows('user')],['海边周末'])
        return result
    def verify(self,q):
        self.assertTrue(q)
        self.assertEqual(http.question(q)['header'],'前台插话')
    def test_history_changed_during_generation(self):
        self.start()
        self.state().current.ui40=dict(n=2,post='unmatched')
        self.assertIn('已编辑或回退',self.send('修改要求')[0])
        self.assertFalse(self.rows('interrupt'))
        self.assertIn('已停止',self.send('停止本轮')[0])
        self.assertEqual(len(self.rows('args')),1)
    def test_history_changed_after_generation(self):
        self.start()
        self.state().current.ui40=dict(n=2,post='unmatched')
        self.release()
        self.f.idle()
        self.assertIn('已编辑或回退',self.send('改了要求')[0])
        self.assertIn('original-result',self.send('查看回复')[0])
        self.assertEqual(len(self.rows('args')),1)
    def test_main_interrupt_and_continue(self):
        self.start()
        msg,q=self.send('改为只写一句话')
        self.verify(q)
        self.assertIn('已中断',msg)
        result,n=self.answer(q,'继续看回复')
        self.assertIsNone(n,result)
        self.assertEqual(result.count('fresh-result'),1)
        self.assertEqual([x['prompt'] for x in self.rows('user')],['海边周末',UPDATE+'改为只写一句话'])
        self.assertEqual(len(self.rows('interrupt')),1)
        self.assertEqual(self.rows('args')[-1]['resume'],self.sid)
        self.assertEqual(self.sid,self.state().session)
        self.assertFalse(self.rows('error'))
    def test_main_multiple_changes(self):
        self.start(more=True)
        msg,q=self.send('只保留目的地')
        self.verify(q)
        (self.root/'continue').touch()
        msg,q=self.answer(q,'改为出发地')
        self.verify(q)
        self.assertIn('已中断',msg)
        result,n=self.answer(q,'继续看回复')
        self.assertIsNone(n,result)
        self.assertEqual(result.count('fresh-result'),1)
        self.assertEqual([x['prompt'] for x in self.rows('user')],['海边周末',UPDATE+'只保留目的地',UPDATE+'改为出发地'])
        self.assertEqual(len(self.rows('interrupt')),2)
        self.assertEqual([a['resume'] for a in self.rows('args')],[None,self.sid,self.sid])
    def test_continuous_card(self):
        self.fixture('front')
        msg,q=self.send('连续插话 旅行')
        self.verify(q)
        msg,q=self.answer(q,'补充一站')
        self.verify(q)
        self.assertIn('已中断',msg)
        self.assertIn('fresh-result',self.answer(q,'继续看回复')[0])
        self.assertEqual(len(self.rows('interrupt')),1)
    def test_stop(self):
        self.start()
        resp,q=self.send('停止本轮')
        self.assertIsNone(q,resp)
        self.assertIn('已停止',resp)
        self.assertEqual(len(self.rows('interrupt')),1)
        self.assertEqual(len(self.rows('args')),1)
    def test_stop_task(self):
        self.start()
        self.assertIn('中断',self.send('停止任务')[0])
        self.f.idle()
        msg,q=self.send('查看回复')
        self.assertIsNone(q,msg)
        self.assertIn('已停止',msg)
        self.assertEqual(len(self.rows('args')),1)
    def test_main_inflight_view(self):
        self.start()
        self.assertIn('正在处理',self.send('任务进度')[0])
        timer=threading.Timer(.25,self.release)
        timer.start()
        try:msg,q=self.send('查看回复')
        finally:timer.join()
        self.assertIsNone(q,msg)
        self.assertIn('original-result',msg)
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(len(self.rows('args')),1)
    def test_ready_view(self):
        self.start()
        self.release()
        self.f.idle()
        self.assertIn('实时对话已结束',self.send('任务进度')[0])
        result,q=self.send('查看回复')
        self.assertIsNone(q)
        self.assertIn('original-result',result)
        self.assertFalse(self.rows('interrupt'))
        self.assertNotIn('original-result',self.send('查看回复')[0])
        self.assertEqual(len(self.rows('args')),1)
    def test_ready_update_and_replay(self):
        self.start()
        self.release()
        self.f.idle()
        msg,q=self.send('新要求')
        self.verify(q)
        self.assertIn('original-result',msg)
        self.assertIn('上一轮已完成',msg)
        self.assertIn('fresh-result',self.answer(q,'继续看回复')[0])
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(len(self.rows('args')),2)
        self.f.exchange(self.s,self.r,text='新要求')
        self.assertEqual(len(self.rows('args')),2)
    def test_authorization_exact_label_is_not_a_grant(self):
        self.start('front-permit')
        self.release()
        self.until(lambda:self.state().current.pending,'no authorization request')
        old=self.r
        msg,q=self.send('仅允许本次')
        self.assertEqual(http.question(q)['header'],'命令审批')
        self.assertIn('未提交',msg)
        self.assertIn('pwd',msg)
        self.assertFalse(self.rows('fixture-ok'))
        self.f.exchange(self.s,old,card=q,choice='仅允许本次')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('拒绝',self.answer(q,'拒绝')[0])
        self.assertEqual(len(self.rows('user')),1)
        self.assertFalse(self.rows('fixture-ok'))
    def test_native_question_first(self):
        self.start('front-question')
        self.release()
        self.until(lambda:self.state().current.pending,'no question')
        msg,q=self.send('中文')
        self.assertEqual(http.question(q)['header'],'Claude 提问')
        self.assertIn('未提交',msg)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('original-result',self.answer(q,'中文')[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_dont_preempt_on_bad_input(self):
        self.start()
        for text in ('仅允许本次','/clear','!pwd','新建会话','实时对话 你好','反馈 12345678 允许'):
            msg,q=self.send(text)
            self.assertIsNone(q,msg)
            self.assertEqual(len(self.rows('args')),1)
            self.assertFalse(self.rows('interrupt'))
        self.release()
        self.assertIn('original-result',self.send('查看回复')[0])
    def test_interrupt_ack_missing(self):
        self.start('front-noack')
        msg,q=self.send('不要再写了')
        self.assertIsNone(q,msg)
        self.assertIn('未发送',msg)
        self.assertEqual(len(self.rows('interrupt')),1)
        self.assertEqual(len(self.rows('user')),1)
    def test_replayed_initial_request(self):
        resp=self.start()
        r=self.r
        again,q=self.f.exchange(self.s,r,text='实时对话 海边周末')
        self.assertEqual(resp,again)
        self.assertIsNone(q)
        self.assertEqual(len(self.rows('args')),1)
        self.assertFalse(self.rows('interrupt'))
        self.release()
        self.assertIn('original-result',self.send('查看回复')[0])
    def test_hot_reload_completed(self):
        self.start()
        self.release()
        self.f.idle()
        self.f.stage(flow.ENGINE)
        self.f.reload()
        self.assertIn('original-result',self.send('查看回复')[0])
    def test_wrong_client(self):
        self.start()
        for kwargs in [dict(client='unverified'),dict(project=self.f.other),dict(tools=False)]:
            result,q=self.f.exchange(self.s,http.rid(),text='请继续',**kwargs)
            self.assertIsNone(q,result)
            self.assertNotIn('original-result',result)
            self.assertFalse(self.rows('interrupt'))
        self.release()
        self.assertIn('original-result',self.send('查看回复')[0])
    def test_direct_partial_output(self):
        self.fixture('front')
        cli=self.root/'fixture.py'
        cli.write_text(cli.read_text().replace("        deadline=time.monotonic()+6","        delta('before-interrupt')\n        deadline=time.monotonic()+6"))
        msg,q=self.send('实时对话 旅行')
        self.assertIsNone(q,msg)
        self.until(lambda:not self.state().current.events.empty(),'partial not buffered')
        msg,q=self.send('补充一站')
        self.verify(q)
        self.assertIn('已中断',msg)
        self.assertEqual(msg.count('before-interrupt'),1)
        self.assertIn('fresh-result',self.answer(q,'继续看回复')[0])
    def test_chat_only_scope(self):
        self.fixture('front')
        _,card=self.send('选择模式')
        self.answer(card,'仅对话')
        cli=self.root/'fixture.py'
        s=cli.read_text().replace("repo=root/'private-home/project/repo-a'","repo=home/'chat'")
        cli.write_text(s.replace("not (repo/'.git').is_dir()","not repo.is_dir()"))
        msg,q=self.send('实时对话 旅行')
        self.assertIsNone(q,msg)
        self.assertIn('实时对话已开始',msg)
        msg,q=self.send('补充一站')
        self.verify(q)
        self.assertIn('已中断',msg)
        self.assertIn('fresh-result',self.answer(q,'继续看回复')[0])
        self.assertEqual([r['tools'] for r in self.rows('args')],[['AskUserQuestion']]*2)
        self.assertIsNone(self.state().origin)
    def test_replaced_chat_scope(self):
        self.fixture('front')
        _,card=self.send('选择模式')
        self.answer(card,'仅对话')
        cli=self.root/'fixture.py'
        s=cli.read_text().replace("repo=root/'private-home/project/repo-a'","repo=home/'chat'")
        cli.write_text(s.replace("not (repo/'.git').is_dir()","not repo.is_dir()"))
        msg,q=self.send('实时对话 旅行')
        self.assertIsNone(q,msg)
        self.assertIn('实时对话已开始',msg)
        self.release()
        self.f.idle()
        w=self.state().workspace
        w.rename(w.with_name('old-chat'))
        w.mkdir(mode=0o700)
        msg,q=self.send('补充一站')
        self.assertNotIn('original-result',msg)
        self.assertIsNone(q,msg)
        self.assertEqual(len(self.rows('user')),1)
    def test_readonly(self):
        _,q=self.send('选择模式')
        self.answer(q,'只读')
        self.start()
        msg,q=self.send('改为短诗')
        self.verify(q)
        self.answer(q,'继续看回复')
        self.assertEqual(self.state().mode,'只读')
        self.assertTrue(all(set(a['tools'])==f.VIEW for a in self.rows('args')))
    def test_no_card_no_launch(self):
        self.fixture('front')
        for prompt in ('实时对话 海边','连续插话 山间'):
            msg,q=self.f.exchange(self.s,http.rid(),text=prompt,tools=False)
            self.assertIsNone(q,msg)
            self.assertIn('审批',msg)
        self.assertFalse(self.rows('args'))

if __name__=='__main__':unittest.main(verbosity=2)
