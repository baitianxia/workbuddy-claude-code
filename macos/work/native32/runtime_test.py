"""Synthetic end-to-end subprocess and stdio control tests, with no command execution."""
from pathlib import Path
from types import SimpleNamespace
from engine_fixture import load_engine
import json
import sys
import tempfile
import threading
import time
import unittest
import uuid

D=Path(__file__).resolve().parent
m=load_engine()
PROBE={'name':'Bash','input':{'command':'pwd'}}

class Turn:
    def __init__(self,st,bridge):
        self.st,self.bridge=st,bridge
        self.rid=uuid.uuid4().hex
        self.refused=False
        self.cancel=threading.Event()
        self.can_ask=self.desktop_proof=self.ok=True
        self.cancel_after_choice=self.cancel_when_ready=self.mutate=False
        self.deadline=time.monotonic()+12
        self.parts,self.cards,self.questions=[],[],[]

    def check(self):
        if time.monotonic()>self.deadline:raise AssertionError('stalled fixture')
        if self.cancel.is_set():raise m.Cancelled()

    def show_request(self,text):self.emit(text)

    def resume_thinking(self):pass

    def end_thinking(self):pass

    def emit(self,text):
        self.check()
        self.parts.append(text)
        if self.cancel_when_ready and text=='ready':self.cancel.set()

    def approval(self,title,detail,preview=''):
        self.cards.append((title,detail,preview))
        if self.mutate:
            # An independent editor's change, never a model-provided patch.
            (self.st.origin/'sample.txt').write_text('external change')
        if self.cancel_after_choice:self.cancel.set()
        return self.ok

    def request(self,title,summary,options,*,details=''):
        self.questions.append((title,summary,options,details))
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
        self.bridge=SimpleNamespace(temp=temp,claude=str(cli),model='qwen2.5:14b',port=18468,live=False,store=None,guard=threading.Lock())
        self.addCleanup(setattr,m,'REAL_HOME',m.REAL_HOME)
        m.REAL_HOME=self.root/'fake-home'
        self.st=m.State(self.bridge,str(self.repo))
        self.st.origin=self.repo
        self.st.pin=m._identity(self.repo)
        self.turn=Turn(self.st,self.bridge)
        self.assertEqual(m._scope(self.st,self.bridge),self.repo)
        self.prompt='仅 stdin 协议样例。请不要实际执行任何操作！'

    def rows(self,kind):
        return [r for r in self.observed if r['kind']==kind]

    def answers(self,sub='can_use_tool'):
        return [r['answer'].get('response',r['answer']) for r in self.rows('response') if r['sub']==sub]

    def play(self,scenario,blocked=None):
        (self.root/'scenario').write_text(scenario)
        self.log.write_text('')
        self.job=m.Native(self.turn,self.repo)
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
        self.assertIsNone(args['perm'])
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

    def api_turn(self,prompt,failed=False):
        if not hasattr(self.bridge,'live_sessions'):
            self.bridge.live_sessions={}
            self.bridge.guard=threading.Lock()
            self.bridge.closed=False
            self.addCleanup(m.close_live_sessions,self.bridge)
            (self.root/'scenario').write_text('api-errors')
        turn=m.Turn(self.bridge,self.st,uuid.uuid4().hex,prompt,True)
        turn.desktop_proof=True
        turn.check=self.turn.check
        pieces=[]
        turn.emit=pieces.append
        job=turn.job=m.Native(turn,self.repo)
        if failed:
            with self.assertRaises(m.Blocked) as error:job.run(prompt)
            pieces.append(str(error.exception))
            self.assertEqual(self.st.receipt['status'],'failed')
        else:
            job.run(prompt)
            self.assertEqual(self.st.receipt['status'],'complete')
        self.assertTrue(job.native_result_received)
        return job,''.join(pieces)

    def test_marked_api_errors_are_shown_once_in_full(self):
        for version in ('legacy','modern'):
            with self.subTest(version=version):
                _,text=self.api_turn(version,failed=True)
                self.assertIn('fixture-header',text)
                self.assertEqual(text.count('public failure'),1)
        quote='API Error: 400 authorization example'
        self.assertEqual(self.api_turn(quote)[1],quote)

    def test_failed_command_name_does_not_reset_the_live_process(self):
        first,_=self.api_turn('first')
        failed,_=self.api_turn('legacy',failed=True)
        after,text=self.api_turn('after')
        self.assertIs(first.proc,failed.proc)
        self.assertIs(first.proc,after.proc)
        self.assertEqual(first.session,after.session)
        self.assertEqual(text,'after')
        failed,_=self.api_turn('/clear',failed=True)
        self.assertIs(self.bridge.live_sessions[self.st].proc,first.proc)
        self.assertEqual(self.st.session,first.session)
        self.observed=[json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([row['prompt'] for row in self.rows('user')],['first','legacy','after','/clear'])
        self.assertFalse(self.rows('interrupt'))

    def test_idle_error_reaches_the_mailbox_in_full(self):
        received=threading.Event()
        self.bridge.activity_notify=lambda note:received.set() if '收到后台回复' in note else None
        job,text=self.api_turn('idle-error')
        self.assertEqual(text,'foreground')
        self.assertTrue(received.wait(3))
        notice=self.st.activity.show(self.st)
        self.assertIn('fixture-header',notice)
        self.assertEqual(notice.count('public failure'),1)
        after,text=self.api_turn('after')
        self.assertEqual((after.proc,text),(job.proc,'after'))

    def denied_operation(self,scenario,*,error=False):
        body=self.play(scenario)
        answer,=self.answers()
        if error:
            self.assertEqual(answer['subtype'],'error')
            self.assertTrue(answer['error'])
            self.assertNotIn('response',answer)
        else:
            self.assertEqual(answer['behavior'],'deny')
            self.assertIs(answer['interrupt'],False)
        self.assertNotIn('updatedInput',answer)
        self.assertFalse(self.rows('interrupt'))
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.turn.refused)
        self.assertEqual(body.count('synthetic-done'),1)
        self.assertEqual((self.st.receipt['completed'],self.st.receipt['errors']),(0,1))

    def test_bash_denied(self):
        self.turn.ok=False
        self.denied_operation('bash')

    def test_cancel_after_choice_before_reply(self):
        self.turn.cancel_after_choice=True
        self.play('bash',m.Cancelled)
        self.assertEqual(len(self.turn.cards),1)
        self.assertFalse(self.answers())
        self.assertTrue(self.rows('interrupt'))

    def test_no_desktop(self):
        self.turn.desktop_proof=False
        self.denied_operation('bash',error=True)
        self.assertFalse(self.turn.cards)

    def test_edit(self):
        text=self.play('edit')
        self.assertEqual(self.turn.cards[0][0],'修改审批')
        self.assertIn('before',text)
        self.assertIn('after',text)
        self.assertEqual(self.answers()[0]['updatedInput']['new_string'],'after')
        self.assertEqual(self.sample.read_text(),'before')

    def test_question(self):
        body=self.play('question')
        self.assertEqual(self.turn.questions[0][0],'Claude 提问')
        self.assertEqual([label for label,_ in self.turn.questions[0][2]],['中文 — 第一项','英语 — 第二项','取消回答'])
        self.assertEqual(self.turn.questions[0][3],'')
        self.assertFalse(self.turn.cards)
        self.assertEqual(self.answers()[0]['updatedInput']['answers'],{'选择语言？':'中文'})

    def test_question_cancel(self):
        self.turn.ok=False
        self.denied_operation('question')

    def test_mcp(self):
        self.play('mcp')
        self.assertEqual(self.turn.cards[0][0],'MCP 审批')
        self.assertEqual(self.st.inventory['mcp'],['demo'])
        self.assertEqual(self.rows('fixture-ok')[0]['name'],'mcp__demo__echo')

    def test_mcp_denied(self):
        self.turn.ok=False
        self.denied_operation('mcp-denied')

    def test_nested(self):
        self.play('nested')
        self.assertEqual(self.turn.cards[0][0],'命令审批')
        self.assertEqual([r['sub'] for r in self.rows('response')],['can_use_tool'])
        self.assertEqual(self.answers()[0]['behavior'],'allow')

    def test_tool_error(self):
        self.play('tool-error')
        self.assertEqual((self.st.receipt['completed'],self.st.receipt['errors']),(0,1))

    def test_late_tool_still_needs_current_user_approval(self):
        self.turn.ok=False
        self.denied_operation('unknown')
        self.assertEqual(self.turn.cards[0][0],'工具审批')
        self.assertEqual([r['sub'] for r in self.rows('response')],['can_use_tool'])

    def test_native_tools_are_not_a_fixed_list(self):
        self.play('bad-tools')
        self.assertIn('Unregistered',self.job.active)
        self.assertIn('Workflow',self.job.active)
        self.assertTrue(self.job._accept('mcp__later__tool'))

    def test_unverified_client_gets_no_tools(self):
        self.turn.desktop_proof=False
        self.play('bad-tools',m.Blocked)
        self.turn=Turn(self.st,self.bridge)
        self.turn.desktop_proof=False
        self.play('text')
        self.assertEqual(self.rows('args')[0]['tools'],['AskUserQuestion'])

    def test_background_tool(self):
        body=self.play('background')
        self.assertIn('run_in_background',body)
        self.assertEqual(self.answers()[0]['updatedInput'],dict(command='pwd',run_in_background=True))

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
        self.play('read')
        self.assertEqual([x[0] for x in self.turn.cards],['读取审批'])
        self.assertEqual(self.answers()[0]['behavior'],'allow')

    def test_native_read_denied(self):
        self.turn.ok=False
        self.denied_operation('read')
        self.assertEqual([x[0] for x in self.turn.cards],['读取审批'])

    def test_duplicate_control_cannot_interrupt_the_native_answer(self):
        for scenario in ('duplicate-id','duplicate-tool'):
            with self.subTest(scenario=scenario):
                self.turn=Turn(self.st,self.bridge)
                self.assertIn('synthetic-done',self.play(scenario))
                count=1 if scenario=='duplicate-id' else 2
                self.assertEqual(len(self.turn.cards),count)
                self.assertEqual(len(self.answers()),count)
                self.assertFalse(self.rows('interrupt'))


def check_failure(scenario):
    def test(self):
        if scenario in ('bad-mode','bad-folder','wrong-mode'):self.turn.desktop_proof=False  # Only checked for others.
        self.play(scenario,m.Blocked)
        self.assertFalse(self.turn.cards)
        self.assertFalse(self.answers())
        if scenario=='bad-mode':
            self.assertFalse(self.rows('user'))
    return test


def check_delegation(scenario,title):
    def test(self):
        self.play(scenario)
        self.assertEqual(self.turn.cards[0][0],title)
        self.assertEqual(self.rows('fixture-ok')[0]['name'],scenario.title())
    return test


for scenario in ('bad-mode','bad-folder','wrong-mode','pre-init','foreign-result'):
    setattr(Runtime,'test_'+scenario.replace('-','_'),check_failure(scenario))

for scenario,title in [('agent','子代理审批'),('task','子代理审批'),('skill','Skill 审批')]:
    setattr(Runtime,'test_'+scenario,check_delegation(scenario,title))


if __name__=='__main__':
    unittest.main()
