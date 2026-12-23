"""Opt-in tool scope tests. All files belong to temporary workspaces."""
from pathlib import Path
from unittest.mock import patch
import json,sys,unittest
D=Path(__file__).resolve().parent
sys.path[:0]=[str(D.parent/'native32'),str(D.parent/'native33')]
import flow_test as f
from flow_test import http

FULL={'Read','Glob','Grep','AskUserQuestion','Bash','Edit','Write'}
VIEW={'Read','Glob','Grep','AskUserQuestion'}

class Slim(unittest.TestCase):
    setUp=f.Exchange.setUp
    send=f.Exchange.send
    answer=f.Exchange.answer
    fixture=f.Exchange.fixture
    rows=f.Exchange.rows
    def state(self):return self.f.m.one.states[self.s]
    def test_exact_prompt(self):
        self.fixture('echo')
        for p in ['请检查 src/add.py，保留  两个空格。','Please explain calc.py!','说明计算逻辑。\n第二行保持原样。']:
            text,card=self.send('精简任务 '+p)
            self.assertIsNone(card)
            self.assertIn('synthetic-done',text)
            self.assertEqual(self.rows('user')[-1]['prompt'],p)
            self.assertEqual(set(self.rows('args')[-1]['tools']),FULL)
    def test_no_switch_on_normal_sentence(self):
        self.fixture('echo')
        body='精简任务说明怎么写？'
        self.send(body)
        self.assertEqual(self.rows('user')[0]['prompt'],body)
        self.assertIn('Skill',self.rows('args')[0]['tools'])
    def test_no_implicit_slashes(self):
        self.fixture('echo')
        for tail in ['',' /context','：/compact',' /plan 检查',' !pwd',' 注意\n !pwd',
                     ' 先看结果；/clear',' <attachment>text',' 启用扩展',' 后台任务 测试',' 双向\u202e']:
            msg,q=self.send('精简任务'+tail)
            self.assertIsNone(q)
            self.assertIn('精简任务仅支持',msg)
        self.assertFalse(self.rows('user'))
        self.assertFalse(self.state().planning)
        self.assertFalse(self.state().extensions)
    def test_afterward(self):
        self.fixture('echo')
        self.send('精简任务：检查接口')
        session=self.state().session
        self.send('请继续')
        self.assertEqual(self.rows('args')[-1]['resume'],session)
        self.assertIn('Skill',self.rows('args')[-1]['tools'])
        self.assertNotIn('Skill',self.rows('args')[0]['tools'])
    def test_no_extensions(self):
        self.fixture('echo')
        self.state().extensions=True
        cls=self.f.mod
        with patch.object(cls,'extension_plan',side_effect=AssertionError('extension should not load')),patch.object(cls,'config_extra',side_effect=AssertionError('unexpected import')):
            text,q=self.send('精简任务 请解释代码')
            self.assertIsNone(q)
            self.assertIn('不加载额外扩展',text)
            self.assertIn('synthetic-done',text)
        self.assertTrue(self.state().extensions)
    def test_permission_denied(self):
        self.fixture('bash')
        body,q=self.send('精简任务 查看目录')
        self.assertIn('pwd',body)
        self.assertEqual(http.question(q)['header'],'命令审批')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('拒绝',self.answer(q,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_permission_granted(self):
        self.fixture('edit')
        self.f.repo.joinpath('sample.txt').write_text('before\n')
        body,q=self.send('精简任务 修改样例')
        self.assertIn('+after',body)
        self.assertIn('-before',body)
        self.assertEqual(http.question(q)['header'],'修改审批')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(q)[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)
    def test_ask(self):
        self.fixture('question')
        _,q=self.send('精简任务 让我选择')
        self.assertEqual(http.question(q)['header'],'Claude 提问')
        label=http.question(q)['options'][0]['label']
        self.assertIn('synthetic-done',self.answer(q,label)[0])
    def test_bg_slim(self):
        self.fixture('echo')
        notice,q=self.send('后台任务 精简任务 检查仓库')
        self.assertIn('后台启动',notice)
        self.f.idle()
        self.assertIn('synthetic-done',self.send('接回任务')[0])
        self.assertEqual(set(self.rows('args')[0]['tools']),FULL)
        self.assertEqual(self.rows('user')[0]['prompt'],'检查仓库')
    def test_plan(self):
        self.fixture('echo')
        self.send('计划模式')
        self.send('精简任务 解释接口')
        self.assertTrue(self.state().planning)
        self.assertEqual(set(self.rows('args')[0]['tools']),VIEW)
    def test_read_only(self):
        self.fixture('echo')
        _,q=self.send('选择模式')
        self.answer(q,'只读')
        self.send('精简任务 解释接口')
        self.assertEqual(set(self.rows('args')[0]['tools']),VIEW)
        self.assertEqual(self.state().mode,'只读')
    def test_chat_only(self):
        cls=self.f.mod
        st=self.state()
        st.detach()
        t=cls.Turn(self.f.m.one,st,'probe','精简任务 普通消息',True)
        t.desktop_proof=True
        t.slim_prompt=cls._slim_input(t.prompt)
        job=cls.Native(t,st.workspace,None)
        job.run('/context')
        self.assertEqual(job.active,{'AskUserQuestion'})
    def test_cli_tools_and_resume(self):
        cls=self.f.mod
        st=self.state()
        sid=None
        for slim in (True,False):
            t=cls.Turn(self.f.m.one,st,'probe','精简任务 请检查' if slim else '请继续',True)
            t.desktop_proof=True
            t.slim_prompt=cls._slim_input(t.prompt)
            job=cls.Native(t,self.f.repo,None)
            job.run('/context')
            self.assertEqual(job.resume,sid)
            self.assertEqual(job.settings,{})
            if slim:
                self.assertEqual(job.active,FULL)
                sid=st.session
            else:
                self.assertEqual(st.session,sid)
                self.assertTrue(job.active>FULL)
            print('CLI /context', 'slim' if slim else 'normal', len(job.active),'tools',flush=True)
            if __name__=='__main__' and D.name=='native39' and 'slimprobe' in str(f.ENGINE):
                print(''.join(x[1] for x in list(t.events.queue) if x[0]=='text')[:490])
    def test_config_skill_and_deny(self):
        self.fixture('echo')
        st=self.state()
        c=self.f.mod
        p=self.f.repo/'.claude'
        d=p/'skills'/'brief'
        d.mkdir(parents=True,mode=0o700)
        (d/'SKILL.md').write_text('---\nname: brief\ndescription: Brief notes.\n---\nShort.')
        (p/'settings.json').write_text(json.dumps({'language':'中文','permissions':{'deny':['Write'],'ask':['Read']}}))
        _,stamp,_=c._cfg_preferences(st,'project')
        _,skill=c._cfg_skill(st,'project','brief')
        st.config_ref=dict(binding=c._cfg_bind(st),prefs=dict(source='project',stamp=stamp),
                           skill=dict(name='brief',source='project',stamp=skill))
        before=json.dumps(st.config_ref)
        text,q=self.send('精简任务 分析')
        self.assertFalse(q)
        self.assertIn('不加载额外扩展',text)
        self.assertIn('synthetic-done',text)
        self.assertEqual(json.dumps(st.config_ref),before)
        self.assertEqual(c.config_apply(st)['permissions'],{'deny':['Write'],'ask':['Read']})
        self.assertEqual(self.rows('args')[0]['ask'],['Read'])

if __name__=='__main__':unittest.main(verbosity=2)
