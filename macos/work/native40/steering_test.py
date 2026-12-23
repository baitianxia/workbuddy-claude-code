"""In-memory desktop requests, CLI fixture permissions and an offline CLI /context pair."""
from pathlib import Path
import json,sys,re,time,threading,unittest,uuid
D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native32'))
import flow_test as flow
from flow_test import http

class Interaction(unittest.TestCase):
    setUp=flow.Exchange.setUp
    send=flow.Exchange.send
    answer=flow.Exchange.answer
    rows=flow.Exchange.rows
    def fixture(self,mode):
        flow.Exchange.fixture(self,mode)
        cli=self.root/'fixture.py'
        script=cli.read_text()
        init=script[script.index("    send('system',subtype='init'"):script.index("    if mode=='cancel':")]
        script=script.replace("    if mode=='cancel':", """    if mode in ('steer','other','unacked','merged','wrong_init'):
        assert '--replay-user-messages' in sys.argv
        record('ready')
        item=receive()
        assert item['type']=='user' and item['session_id']==sid and item['uuid']!=packet['uuid']
        record('added',text=item['message']['content'])
        def replay():
            print(json.dumps(dict(type='user',isReplay=True,message=item['message'],
                session_id=str(uuid.uuid4()) if mode=='other' else sid,uuid=item['uuid'])),flush=True)
        if mode=='unacked':return
        if mode=='merged':
            replay()
            replay()
            finish('merged-result')
            return
        finish('first-result')
        send('command_lifecycle',state='completed',command_uuid=packet['uuid'],session_id=sid)
"""+init.replace('session_id=sid,',"session_id=str(uuid.uuid4()) if mode=='wrong_init' else sid,").replace('\n    ','\n        ').replace("    send('system'","        send('system'")+"""        replay()
        finish('second-result')
        return
    if mode=='cancel':""")
        script=script.replace("    if a['behavior']!='allow':","""    if a['behavior']=='deny' and not a.get('interrupt',True):
        assert 'updatedInput' not in a
        record('denied',reason=a['message'])
        return
    if a['behavior']!='allow':""")
        script=script.replace("'选择语言？':'中文'","'选择语言？':'自选答案'")
        probe=D/'llm_tool.json'
        if probe.exists():
            item=json.loads(probe.read_bytes())
            self.assertEqual(item,dict(name='Edit',input=dict(file_path='sample.txt',old_string='before',new_string='after')))
            script=script.replace("call('Edit',dict(file_path='sample.txt',old_string='before',new_string='after'))",
                                  "call('Edit',"+repr(item['input'])+")")
        compile(script,'fixture','exec')
        cli.write_text(script)
    def code(self,card):
        question=http.question(card)
        prompt=question['question']
        if question['header'] not in ('Claude 提问','反馈意见'):
            self.assertNotRegex(prompt,r'反馈 [0-9a-f]{8}')
            prompt=self.chat('任务进度')[0]
        match=re.search(r'(?:反馈|回答) ([0-9a-f]{8}) 文字',prompt)
        self.assertIsNotNone(match,prompt)
        return match[1]
    def chat(self,text,request=None,**kw):
        return self.f.exchange(self.s,request or http.rid(),text=text,**kw)
    def state(self):
        return self.f.m.one.states[self.s]
    def start(self,mode):
        self.fixture(mode)
        self.result=[]
        self.worker=threading.Thread(target=lambda:self.result.append(self.chat('请分析项目')))
        self.worker.start()
        def cleanup():
            if self.worker.is_alive():
                self.state().current.cancel.set()
                self.worker.join(4)
        self.addCleanup(cleanup)
        deadline=time.monotonic()+4
        while time.monotonic()<deadline and self.worker.is_alive():
            t=self.state().current
            job=getattr(t,'job',None)
            if job and job.additions.ready:return
            time.sleep(.02)
        self.fail(self.result)
    def finish(self):
        self.worker.join(6)
        self.assertFalse(self.worker.is_alive())
        return self.result[0][0]
    def test_separate_turns(self):
        self.start('steer')
        request=http.rid()
        self.assertIn('已排队',self.chat('即时追加 只分析不修改',request)[0])
        body=self.finish()
        self.assertIn('first-result',body)
        self.assertIn('second-result',body)
        self.assertEqual(body.count('已接收追加指令 #1'),1)
        self.assertIn('未重复',self.chat('即时追加 只分析不修改',request)[0])
        self.assertEqual([x['text'] for x in self.rows('added')],['只分析不修改'])
    def test_same_round(self):
        self.start('merged')
        self.assertIn('已排队',self.chat('/steer 增加边界条件')[0])
        text=self.finish()
        self.assertEqual(text.count('已接收追加指令'),1)
        self.assertNotIn('增加边界条件',text)
        self.assertIn('merged-result',text)
    def test_loss(self):
        self.start('unacked')
        self.assertIn('已排队',self.chat('即时追加：勿改文件')[0])
        text=self.finish()
        self.assertIn('未收到 CLI 回执',text)
        self.assertNotIn('已接收追加指令',text)
    def test_foreign(self):
        self.start('other')
        self.chat('/steer 先看测试')
        text=self.finish()
        self.assertIn('会话标识不一致',text)
        self.assertNotIn('second-result',text)
    def test_second_init(self):
        self.start('wrong_init')
        self.chat('/steer 先看测试')
        self.assertIn('模型不一致',self.finish())
    def test_limits_and_commands(self):
        q=self.f.mod._Additions()
        self.assertIn('没有',q.offer('示例'))
        q.ready=True
        for msg in ['!pwd',' /context','<attachment>','\0','\u202e','长'*6000]:
            self.assertNotIn('排队',q.offer(msg))
        for n in range(8):self.assertIn('#'+str(n+1),q.offer('示例'))
        self.assertIn('等待回执',q.offer('超出数量'))
        self.assertTrue(q.finish_result(False))
        self.assertNotIn('排队',q.offer('示例'))
    def test_no_job(self):
        self.assertIn('未追加',self.chat('追加指令 已结束')[0])
    def test_card_and_project(self):
        self.fixture('bash')
        _,card=self.send('执行')
        self.assertIn('先处理卡片',self.chat('追加指令 允许')[0])
        self.assertNotIn('已排队',self.chat('追加指令 允许',project=self.f.repo.parent)[0])
        self.assertNotIn('已排队',self.chat('追加指令 允许',client='unverified')[0])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertTrue(self.state().current.waiting())
        self.answer(card,'拒绝')
    def test_feedback(self):
        self.fixture('twice')
        _,card=self.send('检查命令')
        _,next_card=self.answer(card,'拒绝并反馈')
        self.assertEqual('反馈意见',http.question(next_card)['header'])
        self.assertTrue(self.code(next_card))
        text,repeat=self.answer(next_card,'缩小改动')
        self.assertTrue(repeat,text)
        self.assertIn('缩小',self.rows('denied')[0]['reason'])
        self.assertNotEqual(card['id'],repeat['id'])
        self.answer(card)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(repeat)[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)
    def test_text_feedback_is_denial(self):
        self.fixture('twice')
        _,card=self.send('检查命令')
        old=self.r
        code=self.code(card)
        msg,next_card=self.send('反馈 '+code+' 允许')
        self.assertIn('拒绝',msg)
        self.assertNotEqual(self.code(next_card),code)
        self.assertIn('允许',self.rows('denied')[0]['reason'])
        self.f.exchange(self.s,old,card=card)
        self.assertIn('不匹配',self.chat('反馈 '+code+' 请撤销')[0])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('拒绝',self.answer(next_card,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_text_reply(self):
        self.fixture('question')
        _,card=self.send('选择语言')
        code=self.code(card)
        self.assertIn('不匹配',self.chat('反馈 '+code+' 文字')[0])
        self.assertIn('通道',self.chat('回答 '+code+' 文字',tools=False)[0])
        self.assertIn('过长',self.chat('回答 '+code+' 长'*2100)[0])
        self.assertIn('synthetic-done',self.send('回答 '+code+' 自选答案')[0])
        self.assertEqual(self.rows('fixture-ok')[0]['name'],'AskUserQuestion')
        self.assertIn('不匹配',self.chat('回答 '+code+' 自选答案')[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_expired_answer(self):
        self.fixture('question')
        _,card=self.send('选择语言')
        code=self.code(card)
        self.send('取消审批')
        self.assertIn('不匹配',self.chat('回答 '+code+' 自选答案')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_stale_edit(self):
        self.fixture('edit')
        file=self.f.repo/'sample.txt'
        file.write_text('before\n')
        text,card=self.send('请使用 Edit 工具将 sample.txt 中唯一的 before 替换成 after。文件路径传 sample.txt，只发出这一次工具请求。')
        self.assertIn('-before',text)
        self.assertIn('+after',text)
        self.assertIn('新增 1 行',text)
        self.assertIn('sample.txt',http.question(card)['question'])
        file.write_text('another edit\n')
        self.assertIn('文件在审批期间发生变化',self.answer(card)[0])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertEqual(file.read_text(),'another edit\n')
    def test_cli_pair(self):
        # Two non-generative requests to a single real CLI process. Simulate the
        # second /context internally. Slash commands remain disabled in chat steering.
        mod=self.f.mod
        Class=mod.Native
        first=Class.initialize
        sessions=[]
        def init(job,event):
            first(job,event)
            sessions.append(job.session)
            if len(sessions)==1:
                job.additions.pending[str(uuid.uuid4())]=[1,'/context']
        Class.initialize=init
        try:
            text,card=self.send('/context')
        finally:Class.initialize=first
        self.assertFalse(card)
        self.assertEqual(sessions,[self.state().session]*2,text[-250:])
        self.assertIn('已接收追加指令 #1',text)
        self.assertGreaterEqual(text.count('qwen2.5:14b'),2)
        self.assertNotIn('未收到 CLI 回执',text)

if __name__=='__main__':unittest.main(verbosity=2)
