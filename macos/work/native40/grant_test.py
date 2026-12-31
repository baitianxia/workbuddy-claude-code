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
    def feedback(self,card,label,**kw):
        notice,other=self.literal(card,label,**kw)
        self.assertIsNone(other)
        self.assertIn('接回任务',notice)
        self.assertFalse(self.rows('response'))
        _,picked=self.send('/wb 接回任务')
        _,feedback=self.literal(picked,'拒绝并反馈')
        msg,new=self.literal(feedback,label,**kw)
        self.assertIsNone(new,msg)
        self.assertIn('synthetic-done',msg)
        reply,=self.rows('response')
        result=reply['answer']['response']
        self.assertEqual(result['behavior'],'deny')
        self.assertEqual(result['message'],label)
        self.assertIs(result['interrupt'],False)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse((self.f.repo/'sample.txt').exists())
    def test_old_approval_no_command(self):
        self.feedback(self.propose(),YES+'·ABC123')
    def test_old_approval_no_edit(self):
        self.feedback(self.propose('edit'),YES+'·ABC123',structured=True,stream=False)
    def test_feedback_text_never_approves(self):
        for value in (YES,YES+'·请先只读核对','停止本轮','  👩‍💻 请先检查\r\n    只读  '):
            with self.subTest(value=value):
                self.propose()
                key=self.state().current.reply_key
                self.assertTrue(key)
                msg,card=self.send('/wb 反馈 '+key+' '+value)
                self.assertIsNone(card)
                self.assertIn('synthetic-done',msg)
                self.assertFalse(self.rows('fixture-ok'))
                self.assertFalse(self.rows('interrupt'))
                reply,=self.rows('response')
                result=reply['answer']['response']
                self.assertEqual(result['behavior'],'deny')
                self.assertIs(result['interrupt'],False)
                self.assertEqual(result['message'],value)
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
        left=self.propose()
        another=http.task_id()
        self.f.task(another)
        _,right=self.f.exchange(another,self.r,text='请提出下一步。')
        self.assertNotEqual(left['id'],right['id'])
        self.f.exchange(another,self.r,card=left,choice=YES)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertEqual(self.f.m.one.states[another].current.pending['id'],right['id'])
        self.f.exchange(another,self.r,card=right,choice=YES)
        self.assertEqual(len(self.rows('fixture-ok')),1)
        self.assertTrue(self.state().current.waiting())
        self.answer(left,'拒绝')
        self.assertEqual(len(self.rows('fixture-ok')),1)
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
    def test_structured_answer(self):
        q=self.propose('edit')
        self.literal(q,self.option(q),structured=True,stream=False)
        self.assertEqual([r['name'] for r in self.rows('fixture-ok')],['Edit'])
    def test_feedback_prefix_never_grants_or_asks_again(self):
        self.feedback(self.propose(),YES+'·请先只读核对')
    def test_reply_after_cancel(self):
        q=self.propose()
        rid=self.r
        msg,_=self.send('/wb 取消当前审批')
        self.assertNotIn('未收到当前卡片的有效选择',msg)
        self.f.exchange(self.s,rid,card=q,choice=self.option(q))
        self.assertFalse(self.rows('fixture-ok'))
    def reissued(self,old,result):
        msg,fresh=result
        self.assertIsNone(fresh,msg)
        self.assertIn('未授权',msg)
        self.assertIn('/wb 接回任务',msg)
        _,fresh=self.send('/wb 接回任务')
        self.assertIsNotNone(fresh,msg)
        self.assertNotEqual(old['id'],fresh['id'])
        self.assertEqual(http.question(old),http.question(fresh))
        self.literal(old,YES)
        self.assertFalse(self.rows('response'))
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('interrupt'))
        self.assertIn('synthetic-done',self.literal(fresh,YES)[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)

    def test_modified_card_arguments(self):
        q=self.propose()
        before=self.option(q)
        bad=copy.deepcopy(q)
        a=json.loads(bad['function']['arguments'])
        a['questions'][0]['options'][1]['description']='替换'
        bad['function']['arguments']=json.dumps(a,ensure_ascii=False)
        self.reissued(q,self.literal(bad,before))
    def test_conflicting_raw_and_structured(self):
        q=self.propose()
        before=self.option(q)
        bridge=self.f.m.one
        previous=bridge.dispatch
        def modify(headers,body,out):
            body['messages'][-1]['content']=body['messages'][-1]['content'].replace(' → '+before,' → 拒绝')
            return previous(headers,body,out)
        with patch.object(bridge,'dispatch',modify):
            result=self.literal(q,before,structured=True)
        self.reissued(q,result)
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
            result=self.literal(q,label)
        self.reissued(q,result)
    def test_storage_failure_cannot_consume_the_native_request(self):
        q=self.propose()
        current=self.state().current
        with patch.object(self.f.m.one.store,'save',side_effect=OSError('fixture')):
            text,card=self.literal(q,YES)
        self.assertIsNone(card)
        self.assertIn('接回任务',text)
        self.assertTrue(current.waiting())
        self.assertFalse(current.cancel.is_set())
        self.assertFalse(self.rows('response'))
        _,fresh=self.send('/wb 接回任务')
        self.assertIsNotNone(fresh)
        self.assertNotEqual(q['id'],fresh['id'])
        self.assertIn('synthetic-done',self.literal(fresh,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('interrupt'))
    def test_broken_reply_without_tool_channel_requires_pickup(self):
        q=self.propose()
        current=self.state().current
        text,card=self.literal(q,'',tools=False)
        self.assertIsNone(card,text)
        self.assertIn('接回任务',text)
        self.assertTrue(current.waiting())
        self.assertTrue(current.detached)
        self.assertFalse(self.rows('response'))
        self.assertFalse(self.rows('interrupt'))
        _,fresh=self.send('/wb 接回任务')
        self.assertNotEqual(q['id'],fresh['id'])
        self.assertIn('synthetic-done',self.literal(fresh,YES)[0])
        self.assertEqual(len(self.rows('fixture-ok')),1)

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
