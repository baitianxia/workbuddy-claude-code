"""Synthetic end-to-end subprocess and stdio control tests, with no command execution."""
from pathlib import Path
from types import SimpleNamespace, ModuleType
import json
import os
import sys
import tempfile
import time
import unittest
import uuid

D=Path(__file__).resolve().parent
candidate=(Path(sys.argv.pop(1)) if len(sys.argv)>1 and sys.argv[1].endswith('.command')
           else D.parents[1]/'outputs/workbuddy-live.command').resolve(strict=True)
m=ModuleType('bridge_runtime_test')
m.__file__=str(candidate)
exec(compile(candidate.read_bytes(),str(candidate),'exec'),m.__dict__)
PROBE={'name':'Bash','input':{'command':'pwd'}}
if (D/'llm_tool.json').is_file():
    assert json.loads((D/'llm_tool.json').read_text())==PROBE

class Turn:
    def __init__(self,st,bridge):
        self.st,self.bridge=st,bridge
        self.rid=uuid.uuid4().hex
        self.refused=self.cancelled=False
        self.can_ask=self.desktop_proof=self.ok=True
        self.until=0
        self.expire=self.cancel_when_ready=self.mutate=False
        self.deadline=time.monotonic()+12
        self.parts,self.cards,self.questions=[],[],[]

    def check(self):
        if time.monotonic()>self.deadline:raise AssertionError('stalled fixture')
        if self.cancelled:raise m.Cancelled()

    def emit(self,text):
        self.check()
        self.parts.append(text)
        if self.cancel_when_ready and text=='ready':self.cancelled=True

    def approval(self,title,detail,preview=''):
        self.cards.append((title,detail,preview))
        if self.mutate:
            # An independent editor's change, never a model-provided patch.
            (self.st.origin/'sample.txt').write_text('external change')
        self.until=time.monotonic()+(-1 if self.expire else 180)
        self.refused=not self.ok
        return self.ok

    def request(self,title,summary,options):
        self.questions.append((title,summary,options))
        self.until=time.monotonic()+180
        return options[0][0] if self.ok else None


class Runtime(unittest.TestCase):
    def setUp(self):
        p=tempfile.TemporaryDirectory(prefix='wb-native-')
        self.addCleanup(p.cleanup)
        self.root=Path(p.name).resolve()
        cli=self.root/'fixture.py'
        source=(D/'fake_cli.py').read_text()
        exe=sys.executable
        if len(exe)>210 or any(c.isspace() for c in exe):exe='/usr/bin/python3'
        cli.write_text('#!'+exe+' -I\n'+source.partition('\n')[2])
        cli.chmod(0o700)
        self.log=self.root/'observed.jsonl'
        self.log.touch(mode=0o600)
        self.repo=self.root/'fake-home/project/repo'
        self.repo.mkdir(mode=0o700,parents=True)
        (self.repo/'.git').mkdir()
        self.sample=self.repo/'sample.txt'
        self.sample.write_text('before')
        temp=self.root/'bridge/work/live/state'
        temp.mkdir(mode=0o700,parents=True)
        self.bridge=SimpleNamespace(temp=temp,claude=str(cli),model='qwen2.5:14b',port=18468,live=False,store=None)
        self.addCleanup(setattr,m,'REAL_HOME',m.REAL_HOME)
        m.REAL_HOME=self.root/'fake-home'
        self.st=m.State(self.bridge,str(self.repo))
        self.st.mode='跟随 Claude Code'
        self.st.origin=self.repo
        self.st.pin=m._identity(self.repo)
        self.turn=Turn(self.st,self.bridge)
        self.assertEqual(m._scope(self.st,self.bridge),self.repo)
        self.prompt='仅 stdin 协议样例。请不要实际执行任何操作！'

    def rows(self,kind):
        return [r for r in self.observed if r['kind']==kind]

    def answers(self,sub='can_use_tool'):
        return [r['answer']['response'] for r in self.rows('response') if r['sub']==sub]

    def select_settings(self):
        d=self.repo/'.claude'
        d.mkdir(mode=0o700)
        p=d/'settings.json'
        p.write_text(json.dumps(dict(permissions=dict(ask=['Read(./docs/**)'],deny=['Bash(curl *)']))))
        p.chmod(0o600)
        _,stamp,_=m._cfg_preferences(self.st,'project')
        self.st.config_ref=dict(binding=m._cfg_bind(self.st),prefs=dict(source='project',stamp=stamp))

    def play(self,scenario,blocked=None):
        (self.root/'scenario').write_text(scenario)
        self.log.write_text('')
        extra=None
        if scenario in ('mcp','mcp-failed','bad-extension','mcp-denied'):
            extra=SimpleNamespace(servers=('demo',),args=(),skills=('demo',),agents=('reader',))
        self.job=m.Native(self.turn,self.repo,extra)
        try:
            if blocked:
                with self.assertRaises(blocked):
                    self.job.run(self.prompt)
            else:
                self.job.run(self.prompt)
        finally:
            if self.job.proc.poll() is None:self.job.close()
            self.observed=[json.loads(line) for line in self.log.read_text().splitlines()]
            self.assertFalse(self.rows('error'),self.observed)
            self.assertIsNotNone(self.job.proc.poll())
            self.assertFalse(self.job.reader.is_alive())
        self.assertEqual(self.job.proc.returncode,0,self.observed)
        self.assertEqual(len(self.rows('initialize')),1)
        args,=self.rows('args')
        self.assertEqual(args['perm'],'plan' if self.st.planning else None)
        selected=bool(getattr(self.st,'config_ref',None))
        self.assertEqual(args['ask'],['Read(./docs/**)'] if selected else [])
        self.assertEqual(len(self.rows('get_settings')),int(selected))
        if not blocked:
            self.assertEqual([r['prompt'] for r in self.rows('user')],[self.prompt])
            self.assertEqual(len(self.rows('result')),1)
            self.assertTrue(self.st.receipt['ok'])
            self.assertIsNotNone(self.st.session)
        return ''.join(self.turn.parts)

    def test_bash_allow(self):
        output=self.play('bash')
        self.assertIn('fixture-output',output)
        self.assertEqual(output.count('synthetic-done'),1)
        self.assertEqual([x[0] for x in self.turn.cards],['命令审批'])
        self.assertIn('pwd',self.turn.cards[0][1])
        self.assertEqual([r['sub'] for r in self.rows('response')],['can_use_tool'])
        result=self.answers()[0]
        self.assertEqual(result,dict(behavior='allow',updatedInput=PROBE['input'],toolUseID='use-1'))
        self.assertEqual(self.rows('fixture-ok')[0]['name'],PROBE['name'])
        self.assertEqual(self.st.receipt['completed'],1)
        self.assertEqual(self.sample.read_text(),'before')

    def test_bash_denied(self):
        self.turn.ok=False
        self.play('bash',m.Blocked)
        self.assertEqual(self.answers()[0]['behavior'],'deny')
        self.assertTrue(self.rows('interrupt'))
        self.assertFalse(self.rows('fixture-ok'))

    def test_expired(self):
        self.turn.expire=True
        self.play('bash',m.Blocked)
        self.assertEqual(len(self.turn.cards),1)
        self.assertFalse(self.answers())
        self.assertTrue(self.rows('interrupt'))

    def test_no_desktop(self):
        self.turn.desktop_proof=False
        self.play('bash',m.Blocked)
        self.assertFalse(self.turn.cards)
        self.assertEqual(self.answers()[0]['behavior'],'deny')

    def test_edit(self):
        text=self.play('edit')
        self.assertEqual(self.turn.cards[0][0],'修改审批')
        self.assertIn('before',text)
        self.assertIn('after',text)
        self.assertEqual(self.answers()[0]['updatedInput']['new_string'],'after')
        self.assertEqual(self.sample.read_text(),'before')

    def test_stale_target(self):
        self.turn.mutate=True
        self.play('stale',m.Blocked)
        self.assertFalse(self.answers())
        self.assertEqual(self.sample.read_text(),'external change')

    def test_question(self):
        self.play('question')
        self.assertEqual(self.turn.questions[0][0],'Claude 提问')
        self.assertFalse(self.turn.cards)
        self.assertEqual(self.answers()[0]['updatedInput']['answers'],{'选择语言？':'中文'})

    def test_question_cancel(self):
        self.turn.ok=False
        self.play('question',m.Blocked)
        self.assertEqual(self.answers()[0]['behavior'],'deny')

    def test_mcp(self):
        self.play('mcp')
        self.assertEqual(self.turn.cards[0][0],'MCP 审批')
        self.assertEqual(self.st.inventory['mcp'],['demo'])
        self.assertEqual(self.rows('fixture-ok')[0]['name'],'mcp__demo__echo')
        self.assertEqual(len(self.rows('mcp_status')),1)

    def test_mcp_denied(self):
        self.turn.ok=False
        self.play('mcp-denied',m.Blocked)
        self.assertEqual(self.answers()[0]['behavior'],'deny')
        self.assertFalse(self.rows('fixture-ok'))

    def test_nested(self):
        self.play('nested')
        self.assertEqual(self.turn.cards[0][0],'命令审批')
        self.assertEqual([r['sub'] for r in self.rows('response')],['can_use_tool'])
        self.assertEqual(self.answers()[0]['behavior'],'allow')

    def test_tool_error(self):
        self.play('tool-error')
        self.assertEqual((self.st.receipt['completed'],self.st.receipt['errors']),(0,1))

    def test_unknown(self):
        self.play('unknown',m.Blocked)
        self.assertFalse(self.turn.cards)
        self.assertEqual([r['sub'] for r in self.rows('response')],['can_use_tool'])
        self.assertEqual(self.answers()[0]['behavior'],'deny')
        self.assertFalse(self.rows('fixture-ok'))

    def test_unsupported(self):
        self.play('unsupported')
        self.assertEqual(self.rows('response')[0]['answer']['subtype'],'error')

    def test_cancel(self):
        self.turn.cancel_when_ready=True
        self.play('cancel',m.Cancelled)
        self.assertTrue(self.rows('interrupt'))
        self.assertTrue(self.job.stopped)
        self.assertFalse(self.rows('result'))

    def test_resume(self):
        self.play('text')
        sid=self.st.session
        self.assertIsNone(self.rows('args')[0]['resume'])
        self.turn=Turn(self.st,self.bridge)
        self.play('text')
        self.assertEqual(self.rows('args')[0]['resume'],sid)
        self.assertEqual(self.st.session,sid)

    def test_mismatch(self):
        sid=self.st.session=str(uuid.uuid4())
        self.play('bad-resume',m.Blocked)
        self.assertEqual(self.st.session,sid)

    def test_compact(self):
        self.play('compact')
        self.assertTrue(self.st.receipt['compact'])

    def test_every_grant_independent(self):
        self.play('twice')
        self.assertEqual(len(self.turn.cards),2)
        self.assertEqual([a['toolUseID'] for a in self.answers()],['use-1','use-2'])

    def test_read(self):
        self.st.mode='只读'
        self.play('read')
        self.assertEqual([x[0] for x in self.turn.cards],['读取审批'])
        self.assertEqual(self.answers()[0]['behavior'],'allow')
        self.assertNotIn('Bash',self.rows('args')[0]['tools'])

    def test_native_read_denied(self):
        self.turn.ok=False
        self.play('read',m.Blocked)
        self.assertEqual([x[0] for x in self.turn.cards],['读取审批'])
        self.assertEqual(self.answers()[0]['behavior'],'deny')
        self.assertFalse(self.rows('fixture-ok'))

    def test_read_only_rejects_bash(self):
        self.st.mode='只读'
        self.play('bash',m.Blocked)
        self.assertFalse(self.turn.cards)
        self.assertEqual(self.answers()[0]['behavior'],'deny')
        self.assertFalse(self.rows('fixture-ok'))

    def test_plan(self):
        self.st.planning=True
        self.play('plan')
        self.assertEqual([x[0] for x in self.turn.cards],['读取审批'])
        self.assertEqual(self.rows('args')[0]['perm'],'plan')
        self.assertNotIn('Edit',self.rows('args')[0]['tools'])

    def test_cli_effective_permissions_do_not_trigger_bridge_prompts(self):
        self.select_settings()
        for scenario in ('extra-allow','disabled-hooks'):
            with self.subTest(scenario=scenario):
                self.turn=Turn(self.st,self.bridge)
                self.play(scenario)
                self.assertFalse(self.turn.cards)
                self.assertFalse(self.rows('response'))


def check_failure(scenario):
    def test(self):
        if scenario in ('missing-ask','missing-deny'):
            self.select_settings()
        self.play(scenario,m.Blocked)
        if scenario in ('duplicate-id','duplicate-tool'):
            self.assertEqual(len(self.turn.cards),1)
            self.assertEqual(len(self.answers()),1)
        else:
            self.assertFalse(self.turn.cards)
            self.assertFalse(self.answers())
        if scenario in ('bad-mode','missing-ask','missing-deny','mcp-failed'):
            self.assertFalse(self.rows('user'))
    return test


def check_delegation(scenario,title):
    def test(self):
        self.play(scenario)
        self.assertEqual(self.turn.cards[0][0],title)
        self.assertEqual(self.rows('fixture-ok')[0]['name'],scenario.title())
    return test


for scenario in ('bad-mode','missing-ask','missing-deny','mcp-failed',
                 'bad-model','bad-folder','wrong-mode','bad-tools','pre-init','foreign-result',
                 'bad-extension','background','outside','duplicate-id','duplicate-tool'):
    setattr(Runtime,'test_'+scenario.replace('-','_'),check_failure(scenario))

for scenario,title in [('agent','子代理审批'),('task','子代理审批'),('skill','Skill 审批')]:
    setattr(Runtime,'test_'+scenario,check_delegation(scenario,title))


if __name__=='__main__':
    unittest.main()
