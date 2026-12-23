"""Exercise real CLI message boundaries using memory-only desktop requests.

Every native prompt is /context, a CLI-local query. There is no model server,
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
        entries=deepcopy(self.state().timeline)
        self.assertEqual([e['n'] for e in entries],list(range(1,count+1)))
        self.assertEqual([e['i'] for e in entries],list(range(1,count+1)))
        self.assertEqual(len(set(e['after'][1] for e in entries)),count)
        for i,e in enumerate(entries):
            self.assertEqual(e['after'][0],original)
            self.assertIn(e['after'][1],self.ids(original))
            self.assertEqual(e['before'],entries[i-1]['after'] if i else [])
        return original,entries

    def cut(self,mode=None,replacement='/context'):
        sid,entries=self.seed()
        source=self.transcript(sid).read_bytes()
        history=self.ids(sid)
        boundary=entries[1]['before'][1]
        if mode=='hot':
            self.f.stage(flow.ENGINE)
            self.f.reload()
        elif mode=='cold':self.f.restart()
        self.history=self.history[:2]
        self.prompt(replacement)
        current=self.state().session
        self.assertNotEqual(sid,current)
        self.assertEqual(self.state().origin,self.f.repo)
        self.assertEqual(self.state().mode,'跟随 Claude Code')
        self.assertEqual(self.transcript(sid).read_bytes(),source)
        fresh=self.ids(current)
        kept=history[:history.index(boundary)+1]
        self.assertEqual(fresh[:len(kept)],kept)
        self.assertEqual([i for i in fresh if i in history],kept)
        self.assertTrue(set(fresh)-set(history))
        return current

    def test_repeated_prompts_create_distinct_boundaries(self):
        self.seed()

    def test_shorter_identical_prompt_is_a_new_branch(self):
        self.cut()

    def test_shorter_edited_prompt_is_a_new_branch(self):
        self.cut(replacement='上下文')

    def test_branch_survives_hot_swap(self):
        self.cut('hot')

    def test_branch_survives_cold_start(self):
        self.cut('cold')

    def test_retry_cannot_fork_twice(self):
        current=self.cut()
        old=self.transcript(current).read_bytes()
        before=deepcopy(self.state().timeline)
        files=set(self.transcript(current).parent.glob('*.jsonl'))
        self.history=self.history[:-2]
        response,q,_=self.bridge('/context',replay=True)
        self.assertIsNone(q,response[:200])
        self.assertEqual(self.state().session,current)
        self.assertEqual(self.state().timeline,before)
        self.assertEqual(self.transcript(current).read_bytes(),old)
        self.assertEqual(set(self.transcript(current).parent.glob('*.jsonl')),files)

    def test_denied_rewind_and_fork(self):
        original,entries=self.seed(2)
        old=self.transcript(original).read_bytes()
        for command in ('回退会话 1','分叉到 1'):
            msg,q,_=self.bridge(command)
            self.assertIsNotNone(q,msg[:250])
            option=http.question(q)['options'][1]['label']
            self.assertEqual(option,'仅允许本次')
            _,next_q,_=self.bridge(command,card=q,choice='拒绝')
            self.assertIsNone(next_q)
            self.assertEqual(self.state().session,original)
            self.assertEqual(self.state().timeline,entries)
            self.assertEqual(self.transcript(original).read_bytes(),old)
            self.bridge(command,card=q,choice=option)
            self.assertEqual(self.state().session,original)

    def test_timeline_display_is_read_only(self):
        original,entries=self.seed(2)
        old=self.transcript(original).read_bytes()
        msg,q,_=self.bridge('会话时间线')
        self.assertIsNone(q,msg[:200])
        self.assertIn('1',msg)
        self.assertIn('2',msg)
        self.assertEqual(self.state().session,original)
        self.assertEqual(self.state().timeline,entries)
        self.assertEqual(self.transcript(original).read_bytes(),old)

    def test_slash_replay_blocked(self):
        original,entries=self.seed(1)
        old=self.transcript(original).read_bytes()
        msg,q,_=self.bridge('重发消息 1')
        self.assertIsNone(q,msg[:200])
        self.assertTrue(msg)
        self.assertNotIn('qwen2.5:14b',msg)
        self.assertEqual(self.state().session,original)
        self.assertEqual(self.state().timeline,entries)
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
            self.assertEqual(self.state().timeline,entries)
            self.assertEqual(self.transcript(original).read_bytes(),old)

    def test_approved_fork_keeps_only_selected_prefix(self):
        original,entries=self.seed(2)
        old=self.transcript(original).read_bytes()
        cmd='分叉到 1'
        msg,q,_=self.bridge(cmd)
        self.assertIsNotNone(q,msg[:200])
        result,q,_=self.bridge(cmd,card=q,choice='仅允许本次')
        self.assertIsNone(q,result[:200])
        current=self.state().session
        self.assertNotEqual(current,original,result[:200])
        self.assertIn(entries[0]['after'][1],self.ids(current))
        self.assertNotIn(entries[1]['after'][1],self.ids(current))
        self.assertEqual(self.transcript(original).read_bytes(),old)

if __name__=='__main__':unittest.main(verbosity=2)
