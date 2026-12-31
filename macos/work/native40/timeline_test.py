"""Exercise real CLI message boundaries using memory-only desktop requests.

Native prompts use only local CLI commands, including /context and /clear. There is no model server,
no network listener and no user project, home, transcript or desktop involved.
"""
from pathlib import Path
from unittest.mock import patch
from copy import deepcopy
import json,sys,unittest
D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native32'))
import flow_test as flow
from flow_test import http

class Timeline(unittest.TestCase):
    def setUp(self):
        flow.Exchange.setUp(self)
        self.history=[]
        self.r=self.mid=None
    send=flow.Exchange.send
    answer=flow.Exchange.answer

    def state(self):
        return self.f.m.one.states[self.s]

    def turns(self):
        """What /cc-rewind offers, read from Claude Code's transcript."""
        view=type('View',(),dict(st=self.state(),bridge=self.f.m.one,check=lambda _:None))()
        return self.f.m.current._hist_turns(view)

    def bridge(self,text,*,card=None,choice=None,replay=False,stream=True,**opts):
        # Preserve the complete WorkBuddy user query envelope, past assistant
        # turns, and the desktop's independent request and message identifiers.
        if card is None and not replay:
            self.r,self.mid=http.rid(),http.rid()
        agent=self.f.m.one
        original=agent.dispatch
        envelope=[]
        def submit(headers,body,out):
            headers['X-Conversation-Message-ID']=self.mid
            messages=body['messages']
            envelope.append(deepcopy(messages[1]))
            messages[1:1]=deepcopy(self.history)
            return original(headers,body,out)
        with patch.object(agent,'dispatch',submit):
            result,q=self.f.exchange(self.s,self.r,text=text,card=card,choice=choice,stream=stream,**opts)
        self.assertEqual(len(envelope),1)
        return result,q,envelope[0]

    def prompt(self,text='/context',stream=True):
        result,q,sent=self.bridge(text,stream=stream)
        self.assertIsNone(q,result[:200])
        self.assertIn('qwen2.5:14b',result,result[:240])
        self.history.extend([sent,dict(role='assistant',content=result)])
        self.assertTrue(self.state().session)
        return result

    def transcript(self,sid):
        path,=(self.state().base/'claude/projects').glob('*/'+sid+'.jsonl')
        self.assertTrue(self.root in path.resolve().parents)
        self.assertFalse(path.is_symlink())
        return path

    def ids(self,sid):
        return [record['uuid'] for record in map(json.loads,self.transcript(sid).read_bytes().splitlines())
                if record.get('uuid') and record.get('type') in ('user','assistant','system')]

    def seed(self,count=3):
        original=None
        for i in range(count):
            self.prompt(stream=i%2==0)
            if not original:original=self.state().session
            self.assertEqual(self.state().session,original)
        entries=self.turns()
        self.assertEqual([(e.number,e.text) for e in entries],[(i,'/context') for i in range(1,count+1)])
        self.assertIsNone(entries[0].before)
        ids=self.ids(original)
        for earlier,e in zip(entries,entries[1:]):
            self.assertLess(ids.index(earlier.uid),ids.index(e.before))
            self.assertLess(ids.index(e.before),ids.index(e.uid))
        return original,entries

    def cut(self,mode=None,replacement='/context',keep=2):
        sid,entries=self.seed()
        history=self.ids(sid)
        if mode=='hot':
            self.f.stage(flow.ENGINE)
            self.f.reload()
        elif mode=='cold':
            self.f.restart()
        self.history=self.history[:keep]
        self.prompt(replacement)
        self.assertEqual(self.state().session,sid)
        self.assertEqual(self.state().origin,self.f.repo)
        self.assertEqual(self.turns()[:-1],entries)
        self.assertEqual(self.ids(sid)[:len(history)],history)
        self.assertEqual(list(self.transcript(sid).parent.glob('*.jsonl')),[self.transcript(sid)])
        return sid

    def test_current_message_alone_keeps_native_session(self):
        self.cut(keep=0,replacement='/context')

    def test_native_clear_follows_cli_reset_and_stays_after_restart(self):
        old,_=self.seed(1)
        result,q,sent=self.bridge('/cc-clear')
        self.assertIsNone(q,result)
        self.assertIn('Claude Code 已清空上下文。',result)
        new=self.state().session
        self.assertTrue(new)
        self.assertNotEqual(old,new)
        self.assertTrue(self.transcript(old).exists())
        self.history.extend([sent,dict(role='assistant',content=result)])
        self.f.restart()
        self.prompt()
        self.assertEqual(self.state().session,new)
        self.assertEqual([(e.number,e.before) for e in self.turns()],[(1,None)])

    def test_native_named_resets(self):
        for command in ('/cc-clear 旧名称','/cc-reset','/new 旧名称'):
            with self.subTest(command=command):
                self.prompt()
                st=self.state()
                old=st.session
                text,q,_=self.bridge(command)
                self.assertIsNone(q,text)
                self.assertIn('Claude Code 已清空上下文。',text)
                self.assertTrue(st.session and st.session!=old)
                self.assertTrue(self.transcript(old).exists())
                self.assertEqual(st.origin,self.f.repo)

    def test_shorter_identical_prompt_keeps_session(self):
        self.cut()

    def test_session_survives_hot_swap(self):
        self.cut('hot')

    def test_session_survives_cold_start(self):
        self.cut('cold')

    def test_retry_cannot_repeat_prompt(self):
        current=self.cut()
        old=self.transcript(current).read_bytes()
        before=self.turns()
        files=set(self.transcript(current).parent.glob('*.jsonl'))
        self.history=self.history[:-2]
        response,q,_=self.bridge('/context',replay=True)
        self.assertIsNone(q,response[:200])
        self.assertEqual(self.state().session,current)
        self.assertEqual(self.turns(),before)
        self.assertEqual(self.transcript(current).read_bytes(),old)
        self.assertEqual(set(self.transcript(current).parent.glob('*.jsonl')),files)

    def test_denied_rewind(self):
        original,entries=self.seed(2)
        old=self.transcript(original).read_bytes()
        msg,q,_=self.bridge('/cc-rewind 1')
        self.assertIsNotNone(q,msg[:250])
        self.assertEqual({o['label'] for o in http.question(q)['options']},{'只恢复对话','取消'})
        for choice in ('取消','只恢复对话'):  # A card is used once.
            self.assertIsNone(self.bridge('/cc-rewind 1',card=q,choice=choice)[1])
            self.assertEqual(self.state().session,original)
            self.assertEqual(self.turns(),entries)
            self.assertEqual(self.transcript(original).read_bytes(),old)

    def test_untrusted_shorter_history_cannot_switch(self):
        original,entries=self.seed(2)
        old=self.transcript(original).read_bytes()
        self.history=[]
        for options in [dict(project=self.f.other),dict(client='unknown')]:
            msg,q,_=self.bridge('/context',**options)
            self.assertIsNone(q,msg[:200])
            self.assertNotIn('qwen2.5:14b',msg)
            self.assertEqual(self.state().session,original)
            self.assertEqual(self.turns(),entries)
            self.assertEqual(self.transcript(original).read_bytes(),old)

    def select(self,cmd,choice='仅允许本次'):
        # Asking for changed files is no message to the model.
        send=self.f.mod.Native.send
        def observe(job,frame,*args,**kwargs):
            self.assertNotEqual(frame['type'],'user')
            return send(job,frame,*args,**kwargs)
        with patch.object(self.f.mod.Native,'send',observe):
            msg,q,_=self.bridge(cmd)
            self.assertIsNotNone(q,msg[:200])
            result,q,_=self.bridge(cmd,card=q,choice=choice)
            self.assertIsNone(q,result[:200])
        return result

    def test_pending_and_empty_rewind_are_local(self):
        original,entries=self.seed(2)
        self.select('/cc-rewind 2','只恢复对话')
        self.assertEqual(self.state().pending_fork,[original,entries[1].before,''])
        self.assertEqual(self.state().session,original)
        self.assertIn('已切换到会话',self.bridge('/resume '+original)[0])
        self.assertEqual((self.state().session,self.state().pending_fork),(original,None))
        self.select('/cc-rewind 1','只恢复对话')
        self.assertEqual((self.state().session,self.state().pending_fork),(None,None))
        self.assertIn('已切换到会话',self.bridge('/resume '+original)[0])
        self.assertEqual(self.state().session,original)

    def test_rewind_keeps_only_the_selected_prefix(self):
        original,entries=self.seed(2)
        old=self.transcript(original).read_bytes()
        self.select('/cc-rewind 2','只恢复对话')
        self.assertIn('已从当前位置分支',self.bridge('/cc-branch 试验')[0])
        point=[original,entries[1].before,'试验']
        self.assertEqual((self.state().session,self.state().pending_fork),(original,point))
        self.assertEqual(list(self.transcript(original).parent.glob('*.jsonl')),[self.transcript(original)])
        self.f.restart()
        with patch.object(self.f.mod.Native,'send',side_effect=AssertionError('no message yet')):
            self.assertIn('所选位置分支',self.bridge('/wb 桥接状态')[0])
        self.assertEqual((self.state().session,self.state().pending_fork),(original,point))
        sent=[]
        send=self.f.mod.Native.send
        def observe(job,frame,*args,**kwargs):
            if frame.get('type')=='user':sent.append(frame['message']['content'])
            return send(job,frame,*args,**kwargs)
        with patch.object(self.f.mod.Native,'send',observe):
            self.prompt()
        self.assertEqual(sent,['/context'])
        self.assertIsNone(self.state().pending_fork)
        current=self.state().session
        self.assertNotEqual(current,original)
        self.assertIn(entries[1].before,self.ids(current))
        self.assertNotIn(entries[1].uid,self.ids(current))
        saved=self.transcript(original).read_bytes()
        self.assertTrue(saved.startswith(old))
        for row in saved[len(old):].splitlines():
            self.assertIn(json.loads(row)['type'],('last-prompt','cost-state'))

if __name__=='__main__':unittest.main(verbosity=2)
