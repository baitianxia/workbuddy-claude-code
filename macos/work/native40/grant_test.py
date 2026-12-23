"""Exercise the actual HTTP and card parser with literal labels and fixture CLI.
No proposed command is executed by this suite.
"""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

D=Path(__file__).resolve().parent
if (D/'suite'/'work'/'native32').is_dir():
    D=D/'suite'/'work'/'native40'
sys.path.insert(0,str(D.parent/'native32'))
import flow_test as f
from flow_test import http

YES='仅允许本次'
class Grant(unittest.TestCase):
    setUp=f.Exchange.setUp
    send=f.Exchange.send
    answer=f.Exchange.answer
    rows=f.Exchange.rows
    fixture=f.Exchange.fixture
    def state(self):return self.f.m.one.states[self.s]
    def literal(self,card,text,**kw):
        return self.f.exchange(self.s,self.r,card=card,choice=text,**kw)
    def option(self,card,base=YES):
        spec=http.question(card)
        labels=[row['label'] for row in spec['options']]
        self.assertEqual(labels.count(base),1,labels)
        self.assertRegex(card['id'],r'^call_[0-9a-f]{24}$')
        self.assertNotIn(card['id'],str(spec))
        self.assertNotRegex(spec['question'],r'预览 [0-9a-f]{12}')
        self.assertIn('在卡内输入完整选项名也会生效。',spec['question'])
        self.assertNotRegex(spec['question'],r'反馈 [0-9a-f]{8}')
        return base
    def propose(self,job='bash'):
        self.fixture(job)
        text,card=self.send('请提出下一步。')
        self.assertIsNotNone(card,text)
        self.assertFalse(self.rows('fixture-ok'))
        self.option(card)
        return card
    def refused(self,card,label,**kw):
        msg,new=self.literal(card,label,**kw)
        self.assertIsNone(new,msg)
        self.assertIn('未授权',msg)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse((self.f.repo/'sample.txt').exists())
    def test_legacy_numbered_mode_is_not_a_grant(self):
        self.answer(self.send('选择模式')[1],'仅对话')
        for mode in ('跟随 Claude Code','只读'):
            _,q=self.send('连接项目')
            self.option(q,mode)
            text,card=self.literal(q,mode+'·AB12CD')
            self.assertIsNone(card)
            self.assertIn('未授权',text)
            self.assertIsNone(self.state().origin)
    def test_mode_labels_preserve_readonly(self):
        q=self.send('选择模式')[1]
        text,_=self.literal(q,self.option(q,'只读'),structured=True)
        self.assertIn('只读',text)
        self.assertEqual(self.state().mode,'只读')
        q=self.send('选择模式')[1]
        self.literal(q,'跟随 Claude Code·012ABC')
        self.assertEqual(self.state().mode,'只读')
    def test_old_approval_no_command(self):
        self.refused(self.propose(),YES+'·ABC123')
    def test_old_approval_no_edit(self):
        self.refused(self.propose('edit'),YES+'·ABC123',structured=True,stream=False)
    def test_feedback_text_never_approves(self):
        self.propose()
        key=self.state().current.reply_key
        self.assertTrue(key)
        msg,_=self.send('反馈 '+key+' '+YES)
        self.assertIn('未授权',msg)
        self.assertFalse(self.rows('fixture-ok'))
    def test_old_card_wrong_hidden_id(self):
        old=self.propose()
        old_rid=self.r
        self.answer(old,'拒绝')
        _,fresh=self.send('请提出下一步。')
        self.assertNotEqual(fresh['id'],old['id'])
        self.assertEqual(http.question(fresh),http.question(old))
        # Retry the complete old response, then present its ID under the new turn.
        self.f.exchange(self.s,old_rid,card=old,choice=YES)
        self.literal(old,YES,structured=True)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertEqual(self.state().current.pending['id'],fresh['id'])
        self.assertIn('synthetic-done',self.answer(fresh)[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)
    def test_chat_text_is_not_an_approval(self):
        q=self.propose()
        for text in (YES, '仅允许本次·AB12CD'):
            self.f.exchange(self.s,http.rid(),text=text)
            self.assertFalse(self.rows('fixture-ok'))
            self.assertTrue(self.state().current.waiting())
        self.answer(q,'拒绝')
        self.assertFalse(self.rows('fixture-ok'))
    def test_equal_labels_do_not_cross_sessions(self):
        another=http.task_id()
        self.f.task(another)
        _,left=self.send('选择模式')
        _,right=self.f.exchange(another,self.r,text='连接项目')
        self.assertNotEqual(left['id'],right['id'])
        self.f.exchange(another,self.r,card=left,choice='跟随 Claude Code')
        other=self.f.m.one.states[another]
        self.assertIsNone(other.origin)
        self.assertEqual(other.current.pending['id'],right['id'])
        self.f.exchange(another,self.r,card=right,choice='只读')
        self.assertEqual(other.mode,'只读')
        self.assertEqual(self.state().mode,'跟随 Claude Code')
        self.answer(left,'仅对话')
    def test_replay_callback_no_repeat(self):
        q=self.propose()
        active=self.option(q)
        self.assertIn('synthetic-done',self.literal(q,active)[0])
        self.literal(q,active)
        self.assertEqual([r['name'] for r in self.rows('fixture-ok')],['Bash'])
    def test_service_restart_denies_stale_answer(self):
        q=self.propose()
        active=self.option(q)
        self.f.m.close()
        self.f.start()
        self.literal(q,active)
        self.assertFalse(self.rows('fixture-ok'))
    def test_same_task_second_card(self):
        q=self.propose('twice')
        first=self.option(q)
        _,q2=self.literal(q,first)
        self.assertEqual(self.option(q2),first)
        self.assertNotEqual(q2['id'],q['id'])
        self.literal(q,first)
        self.assertEqual(len(self.rows('fixture-ok')),1)
        self.assertEqual(self.state().current.pending['id'],q2['id'])
        self.literal(q2,first,structured=True)
        self.assertEqual(len(self.rows('fixture-ok')),2)
    def test_old_label_cannot_clear_history(self):
        self.fixture('echo')
        self.send('你好')
        prior=self.state().session
        self.assertTrue(prior)
        _,q=self.send('新建会话')
        self.option(q)
        self.literal(q,YES+'·AB12CD')
        self.assertEqual(prior,self.state().session)
        _,q=self.send('新建会话')
        self.literal(q,self.option(q))
        self.assertIsNone(self.state().session)
    def test_structured_answer(self):
        q=self.propose('edit')
        self.literal(q,self.option(q),structured=True,stream=False)
        self.assertEqual([r['name'] for r in self.rows('fixture-ok')],['Edit'])
    def test_stale_number_cannot_become_feedback(self):
        q=self.propose()
        self.refused(q,'仅允许本次·0000000')
    def test_reply_after_cancel(self):
        q=self.propose()
        rid=self.r
        self.send('取消当前审批')
        self.f.exchange(self.s,rid,card=q,choice=self.option(q))
        self.assertFalse(self.rows('fixture-ok'))
    def test_modified_card_arguments(self):
        q=self.propose()
        before=self.option(q)
        bad=copy.deepcopy(q)
        a=json.loads(bad['function']['arguments'])
        a['questions'][0]['options'][1]['description']='替换'
        bad['function']['arguments']=json.dumps(a,ensure_ascii=False)
        self.refused(bad,before)
    def test_conflicting_raw_and_structured(self):
        q=self.propose()
        before=self.option(q)
        bridge=self.f.m.one
        previous=bridge.dispatch
        def modify(headers,body,out):
            body['messages'][-1]['content']=body['messages'][-1]['content'].replace(' → '+before,' → 拒绝')
            return previous(headers,body,out)
        with patch.object(bridge,'dispatch',modify):
            self.refused(q,before,structured=True)
    def test_duplicate_json_arguments(self):
        q=self.propose()
        label=self.option(q)
        bridge=self.f.m.one
        previous=bridge.dispatch
        def modify(headers,body,out):
            call=body['messages'][-2]['tool_calls'][0]['function']
            call['arguments']='{"questions":[],'+call['arguments'][1:]
            return previous(headers,body,out)
        with patch.object(bridge,'dispatch',modify):
            self.refused(q,label)
    def test_untrusted_peer_cannot_approve(self):
        q=self.propose()
        self.literal(q,self.option(q),client='unknown')
        self.assertFalse(self.rows('fixture-ok'))
    def test_non_authorizing_question(self):
        def ask(turn):
            return turn.request('Claude 提问','选择',[(YES,'这只是回答'),('拒绝','否')])
        with patch.object(self.f.mod.Turn,'execute',ask):
            _,q=self.send('请选择')
            self.assertEqual([o['label'] for o in http.question(q)['options']],[YES,'拒绝'])
            self.assertNotIn('在卡内输入完整选项名也会生效。',http.question(q)['question'])
            self.assertEqual(self.literal(q,YES)[0],YES)
    def test_approval_types_share_policy(self):
        def check(turn):
            return 'approved-fixture' if turn.approval(turn.prompt,'请核对') else 'denied-fixture'
        with patch.object(self.f.mod.Turn,'execute',check):
            for header in ('修改审批','命令审批','读取审批','配置审批','计划审批','会话回退','工具审批','扩展启动','技能加载'):
                with self.subTest(header=header):
                    _,card=self.send(header)
                    self.assertEqual(http.question(card)['header'],header)
                    self.assertEqual([o['label'] for o in http.question(card)['options']],['拒绝',YES])
                    self.assertEqual(self.literal(card,self.option(card))[0],'approved-fixture')

if __name__=='__main__':unittest.main(verbosity=2)
