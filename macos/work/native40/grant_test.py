"""Exercise the actual HTTP and card parser with literal labels and fixture CLI.
No proposed command is executed by this suite.
"""
import copy
import json
from pathlib import Path
import re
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
        return self.f.exchange(self.s,self.r,card=card,choice=text,literal=True,**kw)
    def option(self,card,base=YES):
        labels=[row['label'] for row in http.question(card)['options']]
        self.assertNotIn(base,labels)
        matches=[x for x in labels if re.fullmatch(re.escape(base)+r'·[0-9A-F]{6}',x)]
        self.assertEqual(len(matches),1,labels)
        self.assertLessEqual(len(matches[0]),12)
        return matches[0]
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
    def test_static_mode_is_not_a_grant(self):
        self.answer(self.send('选择模式')[1],'仅对话')
        for mode in ('逐次审批','只读'):
            _,q=self.send('连接项目')
            self.option(q,mode)
            text,card=self.literal(q,mode)
            self.assertIsNone(card)
            self.assertIn('未授权',text)
            self.assertIsNone(self.state().origin)
    def test_mode_labels_preserve_readonly(self):
        q=self.send('选择模式')[1]
        text,_=self.literal(q,self.option(q,'只读'),structured=True)
        self.assertIn('只读',text)
        self.assertEqual(self.state().mode,'只读')
        q=self.send('选择模式')[1]
        self.literal(q,'逐次审批')
        self.assertEqual(self.state().mode,'只读')
    def test_old_approval_no_command(self):
        self.refused(self.propose(),YES)
    def test_old_approval_no_edit(self):
        self.refused(self.propose('edit'),YES,structured=True,stream=False)
    def test_wrong_label_one_character(self):
        q=self.propose()
        label=self.option(q)
        self.refused(q,label[:-1]+('1' if label[-1]=='0' else '0'))
    def test_no_prefix_matching(self):
        q=self.propose()
        self.refused(q,self.option(q)+'请勿执行')
    def test_wrong_card_label(self):
        q=self.propose()
        stale=self.option(q)
        self.answer(q,'拒绝')
        _,new=self.send('请提出下一步。')
        self.assertNotEqual(self.option(new),stale)
        self.refused(new,stale)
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
        self.assertNotEqual(self.option(q2),first)
        self.literal(q2,first)
        self.assertEqual(len(self.rows('fixture-ok')),1)
    def test_old_label_cannot_clear_history(self):
        self.fixture('echo')
        self.send('你好')
        prior=self.state().session
        self.assertTrue(prior)
        _,q=self.send('新建会话')
        self.option(q)
        self.literal(q,YES)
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
        self.f.exchange(self.s,rid,card=q,choice=self.option(q),literal=True)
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
            body['messages'][-1]['content']=body['messages'][-1]['content'].replace(before,YES)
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
        labels=[(YES,'这是普通答题文本'),('拒绝','否')]
        summary,options,grants=self.f.mod._grant_options('Claude 提问','选择',labels)
        self.assertEqual(options,labels)
        self.assertFalse(grants)
    def test_approval_types_share_policy(self):
        m=self.f.mod
        for header in ('修改审批','命令审批','读取审批','配置审批','计划审批','会话回退','工具审批','扩展启动','技能加载'):
            _,options,mapping=m._grant_options(header,'请核对',[(m.NO,'否'),(m.YES,'是')])
            self.assertEqual(options[0][0],m.NO)
            key=options[1][0]
            self.assertRegex(key,r'^仅允许本次·[0-9A-F]{6}$')
            self.assertEqual(mapping,{key:YES})
            self.assertEqual(m._grant_reply(None,key,mapping),YES)

if __name__=='__main__':unittest.main(verbosity=2)
