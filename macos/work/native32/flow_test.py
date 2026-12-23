"""One path from in-memory WorkBuddy HTTP to native CLI stdio and back.
Only the loopback client signature and explicitly indicated CLI tool events are doubles."""
import unittest, json, sys, tempfile, time
from pathlib import Path
import desktop_test as http
D=Path(__file__).resolve().parent
ENGINE=Path(sys.argv.pop(1)).resolve(strict=True)
CLAUDE=str(Path.home()/'.local/bin/claude')

class Wire(http.Desktop):
    def bind(self):
        self.mod=self.m.current
        self.mod._wb_peer_install=lambda h:self.peer
        self.m.one.claude=CLAUDE
        self.m.one.port=1

class Exchange(unittest.TestCase):
    def setUp(self):
        ctx=http.private_home()
        self.root,fake=ctx.__enter__()
        self.addCleanup(ctx.__exit__,None,None,None)
        self.f=Wire(self.root,fake,ENGINE)
        self.addCleanup(lambda:self.f.m.close())
        self.s=http.task_id()
        self.f.task(self.s)
        response=self.send('连接项目')
        self.assertEqual(http.question(response[1])['header'],'项目授权')
        self.assertIsNone(self.answer(response[1],'跟随 Claude Code')[1])
    def send(self,text,stream=True):
        self.r=http.rid()
        return self.f.exchange(self.s,self.r,text=text,stream=stream)
    def answer(self,card,choice=None):
        return self.f.exchange(self.s,self.r,card=card,choice=choice)
    def fixture(self,mode):
        script=(D/'fake_cli.py').read_text()
        # Restrict execution to the HTTP fixture's folders.
        script=script.replace("root/'fake-home/project/repo'","root/'private-home/project/repo-a'").replace(
           "root.name[:10]!='wb-native-'","not (root/'private-home/.workbuddy').is_dir()").replace(
           "root/'bridge/work/live/state'","root/'watcher/work/live/state'")
        probe=D/'llm_tool.json'
        if probe.exists():
            tool=json.loads(probe.read_bytes())
            self.assertEqual(tool,{'name':'Bash','input':{'command':'pwd'}})
            script=script.replace("inp={'command':'pwd'}",'inp='+repr(tool['input']))
        cli=self.root/'fixture.py'
        cli.write_text('#!'+sys.executable+' -I\n'+script.partition('\n')[2])
        cli.chmod(0o700)
        self.log=self.root/'observed.jsonl'
        self.log.write_text('')
        (self.root/'scenario').write_text(mode)
        self.f.m.one.claude=str(cli)
    def rows(self,kind):
        return [x for x in map(json.loads,self.log.read_text().splitlines()) if x['kind']==kind]
    def test_real_session(self):
        result,q=self.send('/context')
        self.assertIsNone(q)
        self.assertIn('qwen2.5:14b',result)
        sid=self.f.m.one.states[self.s].session
        self.assertTrue(sid)
        self.f.restart()
        self.assertIn('qwen2.5:14b',self.send('上下文',stream=False)[0])
        self.assertEqual(self.f.m.one.states[self.s].session,sid)
        for marker in ('Skill','Read','Edit','Task','AskUserQuestion','Bash'):
            self.assertIn(marker,self.send('原生工具')[0])
    def test_bash(self):
        self.fixture('bash')
        prompt='请使用 Bash 工具运行 pwd，查询当前工作目录。'
        body,card=self.send(prompt)
        self.assertIsNotNone(card,body)
        self.assertIn('pwd',body)
        self.assertEqual('命令审批',http.question(card)['header'])
        self.assertFalse(self.rows('fixture-ok'))
        msg,next_card=self.answer(card)
        self.assertIsNone(next_card)
        self.assertEqual(msg.count('synthetic-done'),1,msg)
        self.assertEqual([x['name'] for x in self.rows('fixture-ok')],['Bash'])
        self.assertEqual([x['prompt'] for x in self.rows('user')],[prompt])
        self.answer(card)
        self.assertEqual(len(self.rows('fixture-ok')),1)
    def test_native_decision_no_card(self):
        for mode in ('cli-allowed','cli-denied'):
            with self.subTest(mode=mode):
                self.fixture(mode)
                body,card=self.send('请查看当前目录')
                self.assertIsNone(card,body)
                self.assertIn('synthetic-done',body)
                self.assertFalse(self.rows('response'))
                self.assertFalse(self.rows('get_settings'))
                self.assertFalse(self.rows('error'))
                args,=self.rows('args')
                self.assertIsNone(args['perm'])
                self.assertEqual(args['ask'],[])
                decision,=self.rows('native-decision')
                self.assertEqual(decision['denied'],mode=='cli-denied')
                receipt=self.f.m.one.states[self.s].receipt
                self.assertEqual((receipt['completed'],receipt['errors']),
                                 (0,1) if mode=='cli-denied' else (1,0))
    def test_native_read_confirmation(self):
        self.fixture('read')
        _,q=self.send('请读取样例')
        self.assertEqual(http.question(q)['header'],'读取审批')
        self.assertFalse(self.rows('response'))
        self.assertIn('拒绝',self.answer(q,'拒绝')[0])
        response,=self.rows('response')
        self.assertEqual(response['sub'],'can_use_tool')
        self.assertEqual(response['answer']['response']['behavior'],'deny')
        self.assertFalse(self.rows('fixture-ok'))
    def test_withdrawn_card(self):
        self.fixture('withdraw')
        _,card=self.send('请执行测试')
        self.assertIsNotNone(card)
        self.f.idle()
        self.assertFalse(self.f.m.one.states[self.s].current.waiting())
        self.answer(card)
        self.assertFalse(self.rows('fixture-ok'))
    def test_refusal(self):
        self.fixture('bash')
        _,card=self.send('请执行当前项目测试。')
        self.assertIn('拒绝',self.answer(card,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_choice(self):
        self.fixture('question')
        _,card=self.send('请让我选择。')
        spec=http.question(card)
        self.assertEqual('Claude 提问',spec['header'])
        msg,q=self.answer(card,spec['options'][0]['label'])
        self.assertFalse(q,msg)
        self.assertIn('synthetic-done',msg)
        self.assertEqual([v['name'] for v in self.rows('fixture-ok')],['AskUserQuestion'])
    def test_unmodified_user_text(self):
        self.fixture('echo')
        for msg in ('测试并修复 tests/test_math.py','继续修复','终端 ls','验证 编辑','修复进度','git status','Maven 执行全部单测','帮我定位这个项目里出错的模块'):
            body,card=self.send(msg)
            self.assertFalse(card)
            self.assertIn('synthetic-done',body)
            self.assertEqual(self.rows('user')[-1]['prompt'],msg)
        self.assertFalse(self.rows('fixture-ok'))
    def test_edit(self):
        self.fixture('edit')
        body,card=self.send('修改代码')
        self.assertIn('before',body)
        self.assertIn('after',body)
        self.assertEqual(http.question(card)['header'],'修改审批')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(card)[0])
        self.assertEqual(self.rows('fixture-ok')[0]['name'],'Edit')
        self.assertFalse((self.f.repo/'sample.txt').exists())
if __name__=='__main__':unittest.main(verbosity=2)

