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
NATIVE='synthetic-done'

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
    def follow(self,text,**opts):
        return self.exchange_with_history(text,mid=http.rid(),**opts)
    def history(self,text=SECOND,previous=FIRST,response=None,mid=None):
        history=[dict(role='user',content=previous),
                 dict(role='assistant',content=[dict(type='text',text=self.prior if response is None else response)])]
        return self.exchange_with_history(text,history,mid or http.rid())
    def check(self,reply):
        msg,card=reply
        self.assertIsNone(card)
        self.assertIn(NATIVE,msg)
        self.assertEqual(self.rows('args')[-1]['resume'],self.session)
        self.assertEqual(self.rows('user')[-1]['prompt'],SECOND)
        self.assertEqual(len(self.rows('user')),2)
    def test_same_id_immediate(self):
        self.start()
        self.check(self.follow('/wb 即时追加：'+SECOND))
    def test_same_id_serial_json(self):
        self.start()
        self.check(self.follow('/wb 追加指令 '+SECOND,stream=False))
    def test_new_id_explicit(self):
        self.start()
        self.check(self.send('/wb 即时追加 '+SECOND))
        self.repeat('/wb 即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),2)
    def test_plain_history(self):
        self.start()
        mid=http.rid()
        self.check(self.history(mid=mid))
        self.assertEqual(self.history(mid=mid),('',None))
        self.assertEqual(len(self.rows('user')),2)
    def test_indentation_is_part_of_the_delivered_user_message(self):
        first='    return 42  \r\n'
        self.start(first)
        self.check(self.history(previous=first.strip()))
        self.assertEqual([r['prompt'] for r in self.rows('user')],[first,SECOND])
    def test_delayed_addition_preserves_payload_after_the_separator(self):
        self.start()
        text='    if ok:\r\n        return 42  \r\n'
        self.assertEqual((NATIVE,None),self.follow('/wb 即时追加 '+text))
        self.assertEqual(self.rows('user')[-1]['prompt'],text)
    def exchange_with_history(self,text,history=(),mid=None,**opts):
        bridge=self.f.m.one
        dispatch=bridge.dispatch
        def modify(headers,body,out):
            if mid:headers['X-Conversation-Message-ID']=mid
            if history:
                info=body['messages'][-1]['content'].partition('<user_query>')[0]
                user=dict(role='user',content=info+'<user_query>'+history[0]['content']+'</user_query>')
                body['messages'][1:1]=[user,*history[1:]]
            return dispatch(headers,body,out)
        with patch.object(bridge,'dispatch',modify):
            return self.repeat(text,**opts)

    def test_late_history_conflict_and_indented_control(self):
        self.r=http.rid()
        original=http.rid()
        answer,_=self.exchange_with_history(FIRST,mid=original)
        history=[dict(role='user',content=FIRST),dict(role='assistant',content=answer)]
        self.assertIn(NATIVE,self.exchange_with_history(SECOND,history,http.rid())[0])
        history[0]['content']=SECOND
        history[1]['content']=NATIVE
        wrong=[history[0],dict(role='assistant',content='wrong')]
        self.assertIn(NATIVE,self.exchange_with_history(FIRST,wrong,http.rid())[0])
        self.assertIn(NATIVE,self.exchange_with_history('/wb 追加指令 第三条',wrong,http.rid())[0])
        self.assertNotIn(NATIVE,self.exchange_with_history('新内容',history,original)[0])
        text='    /wb 停止任务'
        self.assertIn(NATIVE,self.exchange_with_history(text,history,http.rid())[0])
        self.assertEqual([r['prompt'] for r in self.rows('user')],[FIRST,SECOND,FIRST,'第三条',text])

    def test_wrapped_text_is_passed_once(self):
        body='    if ok:\r\n        return 42  \r\n'
        for prefix,text in (('/plan ','启用扩展'), ('/plan ',body)):
            with self.subTest(prefix=prefix,text=text):
                self.assertIn(NATIVE,self.send(prefix+text)[0])
                self.assertEqual(self.rows('user')[-1]['prompt'],text)
        self.assertEqual(self.state().cli_mode,'plan')

    def test_desktop_message_id_distinguishes_a_repeat_question_from_a_retry(self):
        self.r=http.rid()
        original,second=http.rid(),http.rid()
        answer,_=self.exchange_with_history(FIRST,mid=original)
        self.session=self.state().session
        history=[dict(role='user',content=FIRST),dict(role='assistant',content=answer)]
        self.assertEqual(self.exchange_with_history(FIRST,mid=original),('',None))
        self.assertEqual(self.exchange_with_history(FIRST,history,original),('',None))
        followup=self.exchange_with_history(FIRST,history,second)
        self.assertIn(NATIVE,followup[0])
        self.assertEqual(self.rows('args')[-1]['resume'],self.session)
        self.assertEqual(self.exchange_with_history(FIRST,history,second,stream=False),('',None))
        self.assertEqual([r['prompt'] for r in self.rows('user')],[FIRST,FIRST])

    def test_new_desktop_message_id_without_previous_messages(self):
        self.r=http.rid()
        first=http.rid()
        self.exchange_with_history(FIRST,mid=first)
        self.session=self.state().session
        for mid in (first,'invalid id'):
            self.assertNotIn(NATIVE,self.exchange_with_history(SECOND,mid=mid)[0])
        self.assertNotIn(NATIVE,self.exchange_with_history(SECOND,mid=http.rid(),client='unknown')[0])
        self.check(self.exchange_with_history(SECOND,mid=http.rid()))
        third=http.rid()
        self.assertIn(NATIVE,self.exchange_with_history(FIRST,mid=third)[0])
        self.assertEqual(self.exchange_with_history(FIRST,mid=third),('',None))
        self.assertIn(NATIVE,self.exchange_with_history(FIRST,mid=http.rid())[0])
        self.assertEqual([r['prompt'] for r in self.rows('user')],[FIRST,SECOND,FIRST,FIRST])

    def test_split_and_duplicated_history_preserves_the_latest_user(self):
        self.start()
        previous,reply=FIRST,self.prior
        for n in range(3):
            parts=([reply[:6],reply[6:]],[reply,reply],[reply+'\r\n'+reply])[n]
            history=[dict(role='user',content=previous)]
            history.extend(dict(role='assistant',content=[dict(type='text',text=text)]) for text in parts)
            previous='第 '+str(n)+' 条追问'
            reply,q=self.exchange_with_history(previous,history,http.rid(),stream=bool(n%2))
            self.assertIn(NATIVE,reply)
            self.assertIsNone(q)
            self.assertEqual(self.rows('user')[-1]['prompt'],previous)
        self.assertEqual(len(self.rows('user')),4)

    def test_card_history_retries_and_changed_choices(self):
        self.fixture('bash')
        _,card=self.send(FIRST)
        answer,_=self.answer(card,'拒绝')
        self.session=self.state().session
        self.assertIn('synthetic-done',answer)
        # After a successful flush, neither a retransmission nor equivalent
        # re-encoding appends another copy of the completed answer.
        self.assertEqual(self.answer(card,'拒绝'),('',None))
        self.assertEqual(self.f.exchange(self.s,self.r,text=FIRST,card=card,choice='拒绝',
                                         structured=True,stream=False),('',None))
        self.assertNotIn(answer,self.answer(card,self.f.mod.YES)[0])
        self.assertFalse(self.rows('fixture-ok'))
        title=http.question(card)['question']
        tool=dict(role='tool',tool_call_id=card['id'],content=' · '+title+' → 拒绝')
        history=[dict(role='user',content=FIRST),dict(role='assistant',content=None,tool_calls=[card]),
                 tool,dict(role='assistant',content=answer)]
        (self.root/'scenario').write_text('echo')
        for bad in (dict(tool,tool_call_id='unrelated'),dict(tool,content=tool['content']+'x')):
            self.assertNotIn(NATIVE,self.exchange_with_history(SECOND,[*history[:2],bad,history[-1]])[0])
        self.assertEqual(len(self.rows('user')),1)
        self.check(self.exchange_with_history(SECOND,history,http.rid()))
        self.assertEqual(len(self.rows('response')),1)
        self.assertFalse(self.rows('interrupt'))

    def test_plain_mismatch(self):
        self.start()
        self.assertIn('不一致',self.repeat(SECOND)[0])
        for previous in (FIRST,'其他需求'):
            history=[dict(role='user',content=previous),dict(role='assistant',content=self.prior)]
            self.assertIn('不一致',self.exchange_with_history(SECOND,history)[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_replay(self):
        self.start()
        self.assertEqual(self.repeat(FIRST),('',None))
        self.check(self.follow('/wb 追加指令 '+SECOND))
        self.repeat('/wb 追加指令 '+SECOND)
        self.repeat('/wb 即时追加 再追加')
        self.assertEqual(self.repeat(FIRST),('',None))
        self.assertEqual(len(self.rows('user')),2)
    def test_specials_blocked(self):
        self.start()
        for tail in ('/clear',
                     '/wb 开启插话','/wb 可插话 改要求','/wb 后台任务 解释','/wb 追加指令 说明','/cc-plan 测试','/wb 工具详情',
                     '/wb 回答 11223344 abc'):
            with self.subTest(tail=tail):
                self.assertNotIn(NATIVE,self.follow('/wb 即时追加 '+tail)[0])
        self.assertEqual(len(self.rows('user')),1)
        self.assertIsNone(self.state().next_mode)
        self.assertFalse(getattr(self.state(),'front_auto',False))
    def test_no_aliases(self):
        self.start()
        for prefix in ('/wb 追加 ','/wb 即时 '):
            self.assertNotIn(NATIVE,self.repeat(prefix+SECOND)[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_trust(self):
        self.start()
        for kwargs in [dict(client='unverified'),dict(tools=False),dict(project=self.f.other)]:
            self.assertNotIn(NATIVE,self.follow('/wb 即时追加 '+SECOND,**kwargs)[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_previous_result_still_verified_after_a_day(self):
        self.start()
        self.f.advance(86400)
        self.check(self.follow('/wb 追加指令 '+SECOND))

    def test_plain_chinese_after_delayed_delivery(self):
        self.start()
        for text in ('确认 生产环境是否可用','桥接状态 这个词怎么翻译','说明 npm @types/node',
                     '仅允许本次','确认','允许','!important','!pwd','说明\n /compact','修复并复测 pwd'):
            answer,card=self.send('/wb 追加指令 '+text)
            self.assertIsNone(card,answer)
            self.assertIn(NATIVE,answer)
            self.assertEqual(self.rows('user')[-1]['prompt'],text)
    def test_long_delayed_text_is_forwarded_in_full(self):
        self.start()
        text='长'*40000+'ab'
        self.assertEqual(NATIVE,self.send('/wb 追加指令 '+text)[0])
        self.assertEqual(self.rows('user')[-1]['prompt'],text)
    def test_binding_changes(self):
        self.start()
        for field,value in [('session',http.task_id()),('pin','bad'),
                            ('receipt',dict(self.state().receipt))]:
            with self.subTest(field=field),patch.object(self.state(),field,value):
                self.assertNotIn(NATIVE,self.follow('/wb 追加指令 '+SECOND)[0])
        self.assertEqual(len(self.rows('user')),1)
    def test_intervening_status(self):
        self.start()
        for command in ('任务进度','桥接状态'):
            self.f.exchange(self.s,http.rid(),text='/wb '+command)
        self.check(self.follow('/wb 追加指令 '+SECOND))

    def test_intervening_action(self):
        self.start()
        self.f.exchange(self.s,http.rid(),text='/cc-plan')
        self.repeat('/wb 追加指令 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
    def test_after_restart(self):
        self.start()
        self.f.restart()
        self.fixture('echo')
        self.repeat('/wb 即时追加 '+SECOND)
        self.send('/wb 追加指令 '+SECOND)
        self.assertFalse(self.rows('user'))
    def test_no_resume_after_failure(self):
        self.fixture('foreign-result')
        self.send(FIRST)
        self.repeat('/wb 即时追加 '+SECOND)
        self.send('/wb 追加指令 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
    def test_confirmed_failure_allows_only_immediate_followup(self):
        self.fixture('api-errors')
        self.assertIn('public failure',self.send('modern')[0])
        self.assertEqual(self.state().receipt['status'],'failed')
        self.assertIn('未追加',self.send('/wb 追加指令 不应发送')[0])
        self.assertIn(SECOND,self.send('/wb 即时追加 '+SECOND)[0])
        self.assertEqual([row['prompt'] for row in self.rows('user')],['modern',SECOND])
        self.assertEqual(len(self.rows('args')),1)

    def test_native_auto_compaction_does_not_disallow_late_additions(self):
        for command in ('即时追加','追加指令'):
            with self.subTest(command=command):
                self.fixture('compact')
                self.send(FIRST)
                self.assertTrue(self.state().receipt['compact'])
                self.session=self.state().session
                (self.root/'scenario').write_text('echo')
                self.check(self.follow('/wb '+command+' '+SECOND))
    def test_resume_after_completed_card(self):
        self.fixture('bash')
        _,card=self.send(FIRST)
        self.assertEqual(http.question(card)['header'],'命令审批')
        self.assertIn('先处理卡片',self.f.exchange(self.s,http.rid(),text='/wb 即时追加 '+SECOND)[0])
        self.assertIn('synthetic-done',self.answer(card,'拒绝')[0])
        self.session=self.state().session
        (self.root/'scenario').write_text('echo')
        self.check(self.follow('/wb 即时追加 '+SECOND))
        self.repeat('/wb 即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),2)
        self.assertFalse(self.rows('fixture-ok'))
    def test_followup_permissions(self):
        self.start()
        (self.root/'scenario').write_text('bash')
        text,card=self.follow('/wb 即时追加 '+SECOND)
        self.assertNotIn('上一轮结束后才送达',text)
        self.assertEqual(http.question(card)['header'],'命令审批')
        self.assertFalse(self.rows('fixture-ok'))
        self.repeat('/wb 即时追加 仅允许本次')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(card,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_no_reuse_after_background(self):
        self.send('/wb 后台任务 '+FIRST)
        self.f.idle()
        self.send('/wb 接回任务')
        self.repeat('/wb 追加指令 '+SECOND)
        self.send('/wb 即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)

    def test_followups_have_no_depth_limit(self):
        self.start()
        previous,answer=FIRST,self.prior
        for n in range(1,9):
            text='说明第 '+str(n)+' 个问题'
            answer,card=self.history(text,previous,answer)
            self.assertIsNone(card)
            self.assertIn(NATIVE,answer)
            self.assertEqual(self.rows('args')[-1]['resume'],self.session)
            self.assertEqual(self.rows('user')[-1]['prompt'],text)
            previous=text
        answer=self.history('第九个问题',previous,answer)[0]
        self.assertIn(NATIVE,answer)
        self.assertIn(NATIVE,self.history('/wb 即时追加 再追问','第九个问题',answer)[0])
        self.assertEqual(len(self.rows('user')),11)
        self.assertIn('synthetic-done',self.send('开启新的一轮')[0])
        self.assertEqual(len(self.rows('user')),12)
    def test_repeated_question_uses_message_identity_even_after_cache_eviction(self):
        self.start()
        mid=http.rid()
        second=self.history(mid=mid)[0]
        self.assertIn(NATIVE,second)
        self.assertEqual(self.history(mid=mid),('',None))
        self.state().done.clear()
        self.assertNotIn(NATIVE,self.history(mid=mid)[0])
        self.assertIn(NATIVE,self.history(FIRST,SECOND,'edited desktop history')[0])
        self.assertEqual([r['prompt'] for r in self.rows('user')],[FIRST,SECOND,FIRST])
        self.assertEqual(self.rows('args')[-1]['resume'],self.session)
    def test_chain_after_new_id_explicit(self):
        self.start()
        second=self.send('/wb 即时追加 '+SECOND)[0]
        self.assertIn(NATIVE,second)
        self.assertIn(NATIVE,self.history('继续分析',SECOND,second)[0])
        self.assertEqual(len(self.rows('user')),3)
        self.assertEqual(self.rows('args')[-1]['resume'],self.session)
    def test_chain_failed_turn_ends_eligibility(self):
        self.start()
        (self.root/'scenario').write_text('foreign-result')
        second=self.history()[0]
        self.assertIn('结果会话不匹配',second)
        (self.root/'scenario').write_text('echo')
        self.history('/wb 即时追加 继续',SECOND,second)
        self.assertEqual(len(self.rows('user')),2)
    def test_embedded_slash_first(self):
        text='比较 /tmp/a 和 /tmp/b，说明 x / y 中的除法。'
        self.start(text)
        self.check(self.history(previous=text))
    def test_command_first_is_ineligible(self):
        self.start('/context')
        self.follow('/wb 即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)
        self.check(self.history(previous='/context'))
    def test_old_grant_ineligible(self):
        self.start()
        self.state()._late39=(0,)+self.state()._late39
        self.follow('/wb 即时追加 '+SECOND)
        self.assertEqual(len(self.rows('user')),1)

if __name__=='__main__':unittest.main(verbosity=2)
