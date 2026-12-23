"""In-memory desktop HTTP and synthetic stream-json peer. No external service."""
from pathlib import Path
from unittest.mock import patch
import sys,unittest
D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native32'))
import flow_test as f
from flow_test import http

FIRST='说明项目入口'
SECOND='继续说明  调用关系。'
NOTICE='上一轮结束后才送达'

class Late(unittest.TestCase):
    send=f.Exchange.send
    answer=f.Exchange.answer
    rows=f.Exchange.rows
    fixture=f.Exchange.fixture
    def setUp(self):
        f.Exchange.setUp(self)
        self.fixture('echo')
    def state(self):return self.f.m.one.states[self.s]
    def start(self,text=FIRST):
        output,card=self.send(text)
        self.assertIsNone(card)
        self.assertIn('synthetic-done',output)
        self.prior=output
        self.session=self.state().session
        self.assertTrue(self.session)
    def repeat(self,text,**kwargs):
        return self.f.exchange(self.s,self.r,text=text,**kwargs)
    def history(self,text=SECOND,previous=FIRST,response=None):
        bridge=self.f.m.one
        dispatch=bridge.dispatch
        def modify(headers,body,out):
            msgs=body['messages']
            info=msgs[-1]['content'].partition('<user_query>')[0]
            msgs[-1:-1]=[dict(role='user',content=[dict(type='text',text=info+'<user_query>'+previous+'</user_query>')]),
                         dict(role='assistant',content=[dict(type='text',text=self.prior if response is None else response)])]
            return dispatch(headers,body,out)
        with patch.object(bridge,'dispatch',modify):
            return self.repeat(text)
    def check(self,reply):
        msg,card=reply
        self.assertIsNone(card)
        self.assertIn(NOTICE,msg)
        self.assertIn('synthetic-done',msg)
        self.assertEqual(self.rows('args')[-1]['resume'],self.session)
        self.assertEqual(self.rows('user')[-1]['prompt'],SECOND)
        self.assertEqual(len(self.rows('user')),2)
    def test_same_id_immediate(self):
        self.start()
        self.check(self.repeat('即时追加：'+SECOND))
    def test_same_id_serial_json(self):
        self.start()
        self.check(self.repeat('追加指令 '+SECOND,stream=False))
    def test_new_id_explicit(self):
        self.start()
        self.check(self.send('即时追加 '+SECOND))
        self.repeat('即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),2)
    def test_plain_history(self):
        self.start()
        self.check(self.history())
        self.history()
        self.assertEqual(len(self.rows('user')),2)
    def test_plain_mismatch(self):
        self.start()
        self.assertIn('不一致',self.repeat(SECOND)[0])
        self.assertIn('不一致',self.history(previous='其他需求')[0])
        self.assertIn('不一致',self.history(response='其他回答')[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_replay(self):
        self.start()
        self.assertEqual(self.repeat(FIRST)[0],self.prior)
        self.check(self.repeat('追加指令 '+SECOND))
        self.repeat('追加指令 '+SECOND)
        self.repeat('即时追加 再追加')
        self.assertEqual(self.repeat(FIRST)[0],self.prior)
        self.assertEqual(len(self.rows('user')),2)
    def test_specials_blocked(self):
        self.start()
        for tail in ('/help','!pwd','说明\n /compact','<attachment>','\u202e越界','修复并复测 pwd',
                     '开启插话','可插话 改要求','后台任务 解释','追加指令 说明','计划模式 测试','导入技能 foo',
                     '回答 11223344 abc','清空上下文','历史会话','仅允许本次','重置配置','选择模式'):
            with self.subTest(tail=tail):
                self.assertNotIn(NOTICE,self.repeat('即时追加 '+tail)[0])
                if not tail.startswith('追加指令 '):self.assertNotIn(NOTICE,self.history(tail)[0])
        self.assertEqual(len(self.rows('user')),1)
        self.assertFalse(self.state().planning)
        self.assertFalse(getattr(self.state(),'front_auto',False))
    def test_no_aliases(self):
        self.start()
        for prefix in ('/steer ','追加 '):
            self.assertNotIn(NOTICE,self.repeat(prefix+SECOND)[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_trust(self):
        self.start()
        for kwargs in [dict(client='unverified'),dict(tools=False),dict(project=self.f.other)]:
            self.assertNotIn(NOTICE,self.repeat('即时追加 '+SECOND,**kwargs)[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_expired(self):
        with patch.object(self.f.mod,'_LATE_TTL',-1):self.start()
        self.repeat('追加指令 '+SECOND)
        self.send('即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
    def test_binding_changes(self):
        self.start()
        for field,value in [('session',http.task_id()),('mode','只读'),('pin','bad'),('extensions',True),
                            ('planning',True),('receipt',dict(self.state().receipt))]:
            with self.subTest(field=field),patch.object(self.state(),field,value):
                self.assertNotIn(NOTICE,self.repeat('追加指令 '+SECOND)[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_intervening_action(self):
        self.start()
        self.f.exchange(self.s,http.rid(),text='桥接状态')
        self.repeat('追加指令 '+SECOND)
        self.send('即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
    def test_after_restart(self):
        self.start()
        self.f.restart()
        self.fixture('echo')
        self.repeat('即时追加 '+SECOND)
        self.send('追加指令 '+SECOND)
        self.assertFalse(self.rows('user'))
    def test_slim_scope(self):
        self.start('精简任务 '+FIRST)
        self.check(self.repeat('即时追加 '+SECOND))
        self.assertEqual(set(self.rows('args')[0]['tools']),set(self.rows('args')[1]['tools']))
        self.assertNotIn('Skill',self.rows('args')[1]['tools'])
    def test_no_resume_after_failure(self):
        self.fixture('foreign-result')
        self.send(FIRST)
        self.repeat('即时追加 '+SECOND)
        self.send('追加指令 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
    def test_no_resume_after_card(self):
        self.fixture('bash')
        _,card=self.send(FIRST)
        self.assertEqual(http.question(card)['header'],'命令审批')
        self.assertIn('先处理卡片',self.f.exchange(self.s,http.rid(),text='即时追加 '+SECOND)[0])
        self.answer(card)
        self.repeat('即时追加 '+SECOND)
        self.send('追加指令 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
    def test_followup_permissions(self):
        self.start()
        (self.root/'scenario').write_text('bash')
        text,card=self.repeat('即时追加 '+SECOND)
        self.assertIn(NOTICE,text)
        self.assertEqual(http.question(card)['header'],'命令审批')
        self.assertFalse(self.rows('fixture-ok'))
        self.repeat('即时追加 仅允许本次')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('拒绝',self.answer(card,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_no_reuse_after_background(self):
        self.send('后台任务 '+FIRST)
        self.f.idle()
        self.send('接回任务')
        self.repeat('追加指令 '+SECOND)
        self.send('即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)

    def test_eight_followups(self):
        self.start()
        previous,answer=FIRST,self.prior
        for n in range(1,9):
            text='说明第 '+str(n)+' 个问题'
            answer,card=self.history(text,previous,answer)
            self.assertIsNone(card)
            self.assertIn(NOTICE,answer)
            self.assertIn('synthetic-done',answer)
            self.assertEqual(self.rows('args')[-1]['resume'],self.session)
            self.assertEqual(self.rows('user')[-1]['prompt'],text)
            previous=text
        self.assertIn('8 次',self.history('第九个问题',previous,answer)[0])
        self.assertIn('8 次',self.history('即时追加 再追问',previous,answer)[0])
        self.assertEqual(len(self.rows('user')),9)
        self.assertIn('synthetic-done',self.send('开启新的一轮')[0])
        self.assertEqual(len(self.rows('user')),10)
    def test_chain_requires_latest_pair(self):
        self.start()
        second=self.history()[0]
        wrong='即时追加 再追问'
        self.repeat(wrong)
        self.history(wrong,FIRST,self.prior)
        self.history(wrong,SECOND,self.prior)
        self.history(wrong,FIRST,second)
        self.history('普通追问',SECOND,'回答不一致')
        self.assertEqual(len(self.rows('user')),2)
        self.assertIn(NOTICE,self.history(wrong,SECOND,second)[0])
        self.assertEqual(self.rows('user')[-1]['prompt'],'再追问')
    def test_chain_replays(self):
        self.start()
        second=self.history()[0]
        third=self.history('新问题',SECOND,second)[0]
        self.assertIn('未重复',self.history(SECOND,'新问题',third)[0])
        self.assertIn('未重复',self.history('新问题',SECOND,second)[0])
        self.assertEqual(self.history(FIRST,'新问题',third)[0],self.prior)
        self.assertEqual(len(self.rows('user')),3)
        self.assertIn(NOTICE,self.history('下一个问题','新问题',third)[0])
        self.assertEqual(len(self.rows('user')),4)
    def test_chain_after_new_id_explicit(self):
        self.start()
        text='即时追加 '+SECOND
        second=self.send(text)[0]
        self.assertIn(NOTICE,second)
        self.assertIn('不一致',self.history('继续分析',SECOND,second)[0])
        self.assertIn(NOTICE,self.history('继续分析',text,second)[0])
        self.assertEqual(len(self.rows('user')),3)
        self.assertEqual(self.rows('args')[-1]['resume'],self.session)
    def test_chain_failed_turn_ends_eligibility(self):
        self.start()
        (self.root/'scenario').write_text('foreign-result')
        second=self.history()[0]
        self.assertIn(NOTICE,second)
        (self.root/'scenario').write_text('echo')
        self.history('即时追加 继续',SECOND,second)
        self.assertEqual(len(self.rows('user')),2)
    def test_embedded_slash_first(self):
        text='比较 /tmp/a 和 /tmp/b，说明 x / y 中的除法。'
        self.start(text)
        self.check(self.history(previous=text))
    def test_command_first_is_ineligible(self):
        self.start('/context')
        self.history(previous='/context')
        self.repeat('即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
    def chat_only(self):
        _,card=self.send('选择模式')
        self.answer(card,'仅对话')
        self.assertEqual(self.state().mode,'仅对话')
        self.assertIsNone(self.state().origin)
        peer=self.root/'fixture.py'
        script=peer.read_text().replace("repo=root/'private-home/project/repo-a'","repo=home/'chat'")
        script=script.replace("not (repo/'.git').is_dir()","not repo.is_dir()")
        peer.write_text(script)
    def test_chat_only(self):
        self.chat_only()
        self.start()
        second=self.history()[0]
        self.assertIn(NOTICE,second)
        self.assertIn(NOTICE,self.history('追加指令 第三个问题',SECOND,second)[0])
        self.assertIsNone(self.state().origin)
        self.assertEqual(len(self.rows('user')),3)
        for n,row in enumerate(self.rows('args')):
            self.assertEqual(row['tools'],['AskUserQuestion'])
            self.assertEqual(row['resume'],self.session if n else None)
        self.assertFalse(self.rows('fixture-ok'))
    def test_chat_requires_proof(self):
        self.chat_only()
        self.start()
        self.repeat('即时追加 '+SECOND,client='unknown')
        self.repeat('即时追加 '+SECOND,project=self.f.other)
        self.assertEqual(len(self.rows('user')),1)
        self.check(self.repeat('即时追加 '+SECOND))
    def test_chat_no_meta(self):
        self.chat_only()
        with patch.object(self.state(),'meta',None),patch.object(self.f.mod,'project_meta',return_value=None):
            self.start()
            self.history()
            self.repeat('即时追加 '+SECOND)
            self.send('追加指令 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
    def test_chat_workspace_replaced(self):
        self.chat_only()
        self.start()
        workspace=self.state().workspace
        workspace.rename(workspace.with_name('old-chat'))
        workspace.mkdir(mode=0o700)
        self.history()
        self.repeat('即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
    def test_old_grant_ineligible(self):
        self.start()
        self.state()._late39=self.state()._late39[:6]
        self.repeat('即时追加 '+SECOND)
        self.history()
        self.assertEqual(len(self.rows('user')),1)

if __name__=='__main__':unittest.main(verbosity=2)
