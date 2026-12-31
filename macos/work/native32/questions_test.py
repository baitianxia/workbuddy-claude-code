"""Native AskUserQuestion -> WorkBuddy card -> CLI updatedInput. No network or desktop."""
from types import SimpleNamespace
import copy
import json
import unittest

from engine_fixture import load_engine

m=load_engine()

def group(count=2,multi=False,question='选择代码语言？'):
    return {'question':question,'header':'语言','multiSelect':multi,'options':[
        {'label':label,'description':'说明 '+label} for label in ['Python','Java','Go','Rust','C#'][:count]]}

def ask(turn,*questions,**extra):
    return m.native_question(turn,dict(questions=list(questions),**extra))


class Desktop:
    def __init__(self,*replies,structured=False,tampered=False):
        self.replies=list(replies)
        self.structured=structured
        self.tampered=tampered
        self.details=[]
        self.cards=[]
        self.refused=False
        self.can_ask=True

    def emit(self,text):
        raise AssertionError('question details must not enter public text')

    def request(self,title,summary,options,*,questions=None,details=None,draft_labels=None):
        self.details.append(details)
        assert self.can_ask and not self.refused
        if questions:
            assert title=='Claude 提问' and not options
            assert all(2<=len(q['options'])<=4 for q in questions)
            self.cards.append(questions)
            card=m._question_card(questions)
            values=self.replies.pop(0)
            if values is None:return None
            answers={q['question']:v for q,v in zip(questions,values)}
            call=copy.deepcopy(card)
            if self.structured:
                call['function']['arguments']=dict(questions=questions,answers=answers)
            raw='\n'.join(' · '+k+' → '+v for k,v in reversed(list(answers.items())))
            body=dict(messages=[dict(role='assistant',tool_calls=[call]),
                                dict(role='tool',tool_call_id='other' if self.tampered else card['id'],content=raw)])
            assert m.chosen(card,body) is None
            return m._card_choice(SimpleNamespace(pending=card,reply_kind='answer'),body)
        assert 2<=len(options)<=4 and len(dict(options))==len(options)
        card=m.card(title,summary,options)
        spec=json.loads(card['function']['arguments'])['questions'][0]
        assert spec['multiSelect'] is False
        self.cards.append(spec)
        label=self.replies.pop(0)
        if type(label) is int:label=options[label][0]
        if label is None:return None
        if isinstance(label,Exception):raise label
        call=copy.deepcopy(card)
        if self.structured:
            args=json.loads(call['function']['arguments'])
            args['answers']={summary:label}
            call['function']['arguments']=args
        answer={'role':'tool','tool_call_id':card['id'],'content':' · '+summary+' → '+label}
        if self.tampered:answer['tool_call_id']='different_id'
        body={'messages':[{'role':'assistant','tool_calls':[call]},answer]}
        return m._card_choice(SimpleNamespace(pending=card,reply_kind='answer'),body)


class Tests(unittest.TestCase):
    def test_a_skip_row_does_not_override_an_ambiguous_multiselect(self):
        specs=[group(multi=True),group(question='换一种语言？')]
        card=m._question_card(specs)
        turn=SimpleNamespace(pending=card,reply_kind='answer')
        first,last=[q['question'] for q in specs]
        for structured in (True,False):
            for other in (None,'Java','Java, Python','skip','Java, Java','Java, '):
                with self.subTest(structured=structured,other=other):
                    answers={last:'skip'}
                    if other is not None:answers[first]=other
                    call=copy.deepcopy(card)
                    if structured:call['function']['arguments']=dict(questions=specs,answers=answers)
                    raw='\n'.join(' · '+q+' → '+value for q,value in answers.items())
                    body=dict(messages=[dict(role='assistant',tool_calls=[call]),
                                        dict(role='tool',tool_call_id=card['id'],content=raw)])
                    reply=m._card_reply(turn,body)
                    if other is None:
                        self.assertEqual(reply,(None,False,{2:None}))
                    elif other in ('Java','Java, Python'):
                        indices=[1] if other=='Java' else [1,0]
                        self.assertEqual(reply,([(indices,''),None],False,None))
                    elif other=='skip':
                        self.assertEqual(reply,(None,True,None))
                    else:
                        self.assertEqual(reply,(None,False,{1:None,2:None}))

    def test_optional_preview_keeps_the_original_question_and_never_selects_for_the_user(self):
        for multi in (False,True):
            for preview in ('','  ','\r\n'):
                q=group(multi=multi)
                for o in q['options']:o['preview']=preview
                original=copy.deepcopy(q)
                turn=Desktop(['Java'] if multi else 1)
                result=ask(turn,q)
                self.assertEqual(len(turn.cards),1)
                self.assertEqual(result,dict(questions=[original],answers={q['question']:'Java'}))
                self.assertIsNone(ask(Desktop(None),q))

    def test_long_caption_preserves_full_graphemes_and_distinct_endings(self):
        for first,second in [('1'*25+'👩‍💻开发者','访客'),('a'*26+'e\u0301产品','其他'),
                             ('Ω'+'项目'*13+'甲版','Ω'+'项目'*13+'乙版'),('x'*26+'🇨🇳中文','English')]:
            q=group()
            description='长'*137+'👨‍👩‍👦家庭'
            q['options'][0].update(label=first,description=description)
            q['options'][1]['label']=second
            turn=Desktop(0,structured=True)
            self.assertEqual(ask(turn,q)['answers'],{q['question']:first})
            self.assertEqual(turn.cards[0]['options'][:2],q['options'])

    def test_invalid_question_is_a_display_error_not_a_user_skip(self):
        turn=Desktop()
        with self.assertRaisesRegex(m._ToolDenied,'未展示'):
            ask(turn,dict(group(),options=[]))
        self.assertFalse(turn.cards)

    def test_single_buttons_leave_numbering_to_workbuddy(self):
        for structured in (False,True):
            q=group()
            q['options'][0].update(label='茶',preview='原味')
            q['options'][1]['label']='2 · 咖啡'
            turn=Desktop(0,structured=structured)
            result=ask(turn,q)
            self.assertEqual([o['label'] for o in turn.cards[0]['options']],['茶 — 说明 Python','2 · 咖啡 — 说明 Java','取消回答'])
            self.assertEqual(result['answers'],{q['question']:'茶'})
            self.assertEqual(result['annotations'][q['question']],{'preview':'原味'})
            self.assertIsNone(ask(Desktop(2,structured=structured),q))
    def test_single_reserved_labels_are_not_controls(self):
        for name in ('取消回答','Skip','skip_question','skip_interview','chat_about_this'):
            q=group(3)
            for opt,label in zip(q['options'],(name,'「'+name+'」','咖啡')):
                opt['label']=label
            turn=Desktop(0)
            self.assertEqual(ask(turn,q)['answers'][q['question']],name)
            labels=[o['label'] for o in turn.cards[0]['options']]
            self.assertEqual([s.split(' — ')[0] for s in labels[1:]],['「'+name+'」','咖啡','取消回答'])
            self.assertNotEqual(labels[0].split(' — ')[0],name)
            self.assertIsNone(ask(Desktop(3),q))
    def test_grouped_single_skip_does_not_renumber_ordinary_options(self):
        q=group()
        q['options'][0]['label']='skip'
        other=group(question='另一题？')
        turn=Desktop(None)
        ask(turn,q,other)
        labels=[o['label'] for o in turn.cards[0][0]['options']]
        self.assertEqual(labels[1],'Java — 说明 Java')
        self.assertNotEqual(labels[0],'skip')
        result=ask(Desktop([labels[0],'Python']),q,other)
        self.assertEqual(result['answers'][q['question']],'skip')
        self.assertEqual(ask(Desktop(['skip','Python']),q,other)['answers'],{other['question']:'Python'})
    def test_origin(self):
        q=group()
        original=copy.deepcopy(q)
        turn=Desktop(1)
        self.assertEqual(ask(turn,q),{'questions':[original],'answers':{q['question']:'Java'}})
        self.assertEqual(original,q)
        self.assertIn('不授权',turn.cards[0]['question'])
        self.assertEqual(turn.cards[0]['header'],'Claude 提问')
    def test_structured(self):
        q=group()
        turn=Desktop(0,structured=True)
        self.assertEqual(ask(turn,q)['answers'][q['question']],'Python')
    def test_structured_multiselect_keeps_windows_lines(self):
        q=group(multi=True)
        text='Python, 第一行\r\n    第二行'
        turn=Desktop([text],structured=True)
        self.assertEqual(ask(turn,q)['answers'][q['question']],text)
    def test_single_page3(self):
        q=group(3)
        self.assertEqual(ask(Desktop(2),q)['answers'][q['question']],'Go')
    def test_single_page4(self):
        q=group(4)
        turn=Desktop(3)
        self.assertEqual(ask(turn,q)['answers'][q['question']],'Rust')
        self.assertEqual(len(turn.cards),1)
        self.assertEqual(len(turn.cards[0]['options']),4)
    def test_group(self):
        items=[group(question='选择 '+str(i)) for i in range(4)]
        turn=Desktop(['Python','Java','Java','Python'])
        data=ask(turn,*items,metadata={'source':'choose'})
        self.assertEqual(data['metadata'],{'source':'choose'})
        self.assertEqual(list(data['answers'].values()),['Python','Java','Java','Python'])
        self.assertEqual(len(turn.cards),1)
        self.assertEqual(len(turn.cards[0]),4)
    def test_multi(self):
        q=group(2,True)
        turn=Desktop(['Java, Python'],structured=True)
        self.assertEqual(ask(turn,q)['answers'][q['question']],'Java, Python')
        self.assertIs(turn.cards[0][0]['multiSelect'],True)
    def test_multi_custom_text(self):
        q=group(4,True)
        text='Java, 其他, 检查 A → B'
        self.assertEqual(ask(Desktop([text]),q)['answers'][q['question']],text)
    def test_custom_text_starting_with_a_checked_label(self):
        q=group(2,True)
        q['options'][0]['preview']='Python preview'
        for structured in (False,True):
            for custom in ('Python, version 3.12', 'Python, '+'字'*1992):
                value='Python, '+custom
                result=ask(Desktop([value],structured=structured),q)
                self.assertEqual(result['answers'][q['question']],value)
                self.assertNotIn('annotations',result)
            for bad in ('Python, Python','Python, Python, Java'):
                self.assertIsNone(ask(Desktop([bad],structured=structured),q))
    def test_empty_description_keeps_option_and_preview(self):
        for multi in (False,True):
            q=group(2,multi)
            q['options'][0].update(description='',preview='代码预览')
            turn=Desktop(['Python'] if multi else 0)
            result=ask(turn,q)
            self.assertEqual(result['annotations'][q['question']],{'preview':'代码预览'})
            self.assertEqual(result['questions'][0]['options'][0]['description'],'')
            self.assertIn('1 · Python\n代码预览',turn.details[0])
            del q['options'][0]['description']
            self.assertEqual(ask(Desktop(['Python'] if multi else 0),q)['answers'],{q['question']:'Python'})
    def test_empty_header_crlf_and_joined_emoji(self):
        for multi in (False,True):
            q=group(multi=multi,question='选择语言？\r\n请确认 👩‍💻')
            q['header']=''
            opt=q['options'][0]
            opt.update(label='👨🏽‍💻 Python',description='检查\r\n版本',preview='第一行\r\n第二行')
            original=copy.deepcopy(q)
            turn=Desktop([opt['label']] if multi else 0)
            value=ask(turn,q)
            self.assertEqual(value['questions'],[original])
            self.assertEqual(value['answers'],{q['question']:opt['label']})
            self.assertEqual(value['annotations'][q['question']]['preview'],opt['preview'])
            spec=turn.cards[0][0] if multi else turn.cards[0]
            self.assertEqual(spec['header'],'多选' if multi else 'Claude 提问')
            self.assertIn('选择语言？ 请确认 👩‍💻',spec['question'])
            self.assertFalse(spec['question'].startswith(' · '))
    def test_unicode_lookalikes_do_not_skip_native_questions(self):
        for multi in (True,False):
            for structured in (True,False):
                for text in ('ſkip','sKip','chat_about_thiſ'):
                    q=group(multi=multi)
                    value=ask(Desktop([text] if multi else text,structured=structured),q)
                    self.assertEqual(value['answers'],{q['question']:text})
    def test_skip_marker_after_real_checkbox_is_custom_text(self):
        q=group(multi=True)
        for structured in (True,False):
            for custom in ('skip','SKIP','skip_interview','skip_question','chat_about_this','👩‍💻','👩🏽‍🔬','❤️‍🔥'):
                answer='Python, '+custom
                result=ask(Desktop([answer],structured=structured),q)
                self.assertEqual(result['answers'],{q['question']:answer})
            for bad in ('skip','skip_question'):
                self.assertIsNone(ask(Desktop([bad],structured=structured),q))
    def test_numbered_emoji_answer_is_not_a_grant(self):
        t=SimpleNamespace(reply_kind='answer',reply_key='aabbccdd',waiting=lambda:True)
        self.assertEqual(m._note_for(t,'回答 aabbccdd 👩‍💻').text,'👩‍💻')
        q=group()
        self.assertEqual(ask(Desktop('👩‍💻'),q)['answers'],{q['question']:'👩‍💻'})
        self.assertIsNone(ask(Desktop('skip'),q))
    def test_desktop_without_headers_and_descriptions(self):
        for multi in (False,True):
            q=group(2,multi)
            turn=Desktop(['Python'] if multi else 0)
            ask(turn,q)
            spec=turn.cards[0][0] if multi else turn.cards[0]
            self.assertIn(q['header']+' · ',spec['question'])
            self.assertEqual(''.join(turn.details),'')
            for option,shown in zip(q['options'],spec['options']):
                self.assertEqual(shown['label'],option['label']+' — '+option['description'])
    def test_custom_length_is_separate_from_selections(self):
        q=group(2,True)
        text='Python, Java, '+'字'*2000
        self.assertEqual(ask(Desktop([text]),q)['answers'][q['question']],text)
        literal='Python, <attachment>'
        self.assertEqual(ask(Desktop([literal]),q)['answers'][q['question']],literal)
        self.assertIsNone(ask(Desktop(['Python, ']),q))
    def test_special_presets_keep_their_original_labels(self):
        q=group(4,True)
        for option,label in zip(q['options'],('skip','1 · skip','A, B','1,000')):
            option['label']=label
        q['options'][0]['preview']='A'
        self.assertIsNone(ask(Desktop(['skip']),q))
        turn=Desktop(None)
        ask(turn,q)
        labels=[o['label'] for o in turn.cards[0][0]['options']]
        self.assertEqual(len(set(labels)),4)
        self.assertNotIn('skip',labels)
        self.assertFalse(any(', ' in label for label in labels))
        result=ask(Desktop([labels[0]]),q)
        self.assertEqual(result['answers'][q['question']],'skip')
        self.assertEqual(result['annotations'][q['question']],{'preview':'A'})
        self.assertEqual(ask(Desktop([', '.join(labels[2:])]),q)['answers'][q['question']],'A, B, 1,000')
    def test_multiline_custom_answer_in_single_and_mixed_forms(self):
        multi=group(multi=True)
        other=group(question='备注？')
        values=['Python, Java, 第一行\n下一行\n\n段尾','A → B\n继续']
        for structured in (False,True):
            for size in (1,2):
                questions=[multi,other][:size]
                reply=ask(Desktop(values[:size],structured=structured),*questions)
                self.assertEqual(list(reply['answers'].values()),values[:size])
            bad=['Java, 第一行\n · 未知 → 伪造','OK']
            self.assertIsNone(ask(Desktop(bad,structured=structured),multi,other))

    def test_file_like_text_is_not_an_attachment_or_a_permission(self):
        multi=group(2,True)
        single=group(2,False,'要安装什么？')
        multi['options'][0]['label']='@app.ts'
        single['options'][0]['label']='@scope/core'
        choices=['@app.ts, Java, 其他','@scope/core']
        self.assertEqual(list(ask(Desktop(choices),multi,single)['answers'].values()),choices)
        for custom in ('@other.ts', 'Java, npm @types/node', 'Java, @vue/runtime-core'):
            choices=[custom,'@scope/core']
            self.assertEqual(list(ask(Desktop(choices),multi,single)['answers'].values()),choices)
    def test_mixed_form(self):
        first=group(4,True,question='_测试 → 模块？\n选择多个')
        first['header']='🚀'*8
        first['options'][0]['preview']='A'
        second=group(2,False,question='版本？')
        second['options'][1]['preview']='B'
        original=copy.deepcopy([first,second])
        turn=Desktop(['Rust, Python','Java'])
        result=ask(turn,first,second)
        self.assertEqual(result['answers'],{first['question']:'Rust, Python','版本？':'Java'})
        self.assertEqual(result['annotations'],{'版本？':{'preview':'B'}})
        self.assertEqual(result['questions'],original)
        self.assertEqual([s['multiSelect'] for s in turn.cards[0]],[True,False])
        self.assertIn(first['header'],turn.cards[0][0]['question'])
        for spec in turn.cards[0]:
            self.assertLessEqual(len(spec['header'].encode('utf-16-le')),24)
            self.assertNotIn('\n',spec['question'])
            self.assertNotIn('→',spec['question'])
            for opt in spec['options']:self.assertEqual(set(opt),{'label','description'})
    def test_text_shortcut_does_not_pick_a_preview(self):
        for multi in (True,False):
            q=group(multi=multi)
            q['options'][0]['preview']='Only when selected'
            turn=SimpleNamespace(emit=lambda text:None,request=lambda *a,**k:m._Answer('Python'))
            result=ask(turn,q)
            self.assertEqual(result['answers'],{q['question']:'Python'})
            self.assertNotIn('annotations',result)
    def test_preview(self):
        turn=Desktop(0)
        q=group()
        preview='<img src=x>\n'+'\x60'*3+'html\ntext'
        q['options'][0]['preview']=preview
        result=ask(turn,q)
        self.assertEqual(result['annotations'][q['question']]['preview'],preview)
        self.assertEqual(len(turn.details),1)
        self.assertEqual(turn.details[0].count('\x60'*3),2)
        self.assertIn('text',turn.details[0])
    def test_summary_distinct(self):
        q=group()
        for i,opt in enumerate(q['options']):opt['label']='a'*32+str(i)
        turn=Desktop(1)
        self.assertEqual(ask(turn,q)['answers'][q['question']],'a'*32+'1')
        self.assertEqual([item['label'] for item in turn.cards[0]['options'][:2]],
                         ['a'*32+'0 — 说明 Python','a'*32+'1 — 说明 Java'])
    def test_control_label_collision(self):
        q=group(4)
        q['options'][0]['label']='下一页'
        self.assertEqual(ask(Desktop(0),q)['answers'][q['question']],'下一页')
    def test_skip_middle_omits_only_the_skipped_answer(self):
        questions=[group(),group(question='换一种语言？'),group(question='最后一题？')]
        for structured in (False,True):
            result=ask(Desktop(['Python','skip','Java'],structured=structured),*questions)
            self.assertEqual(result,dict(questions=questions,answers={'选择代码语言？':'Python','最后一题？':'Java'}))
    def test_abort_multi(self):
        self.assertIsNone(ask(Desktop(None),group(4,True)))
    def test_missing(self):
        self.assertIsNone(ask(Desktop(None),group()))
    def test_text_outside_option_list_is_a_custom_answer(self):
        q=group()
        self.assertEqual(ask(Desktop('不可选'),q)['answers'][q['question']],'不可选')
    def test_mismatched_call(self):
        self.assertIsNone(ask(Desktop(0,tampered=True),group()))
    def test_interrupt(self):
        with self.assertRaises(m.Cancelled):ask(Desktop(m.Cancelled()),group())
    def test_no_implicit(self):
        for values in ([],[''],['skip'],['Python, Python']):
            self.assertIsNone(ask(Desktop(values),group(2,True)))
    def test_refused(self):
        turn=Desktop()
        turn.refused=True
        self.assertIsNone(ask(turn,group()))
        self.assertFalse(turn.cards)
    def test_unavailable(self):
        turn=Desktop()
        turn.can_ask=False
        with self.assertRaisesRegex(m._ToolDenied,'未展示'):ask(turn,group())
        self.assertFalse(turn.cards)
    def test_card_count(self):
        items=[group(4,True,str(i)) for i in range(4)]
        turn=Desktop(['Python, Java, Go, Rust']*4)
        self.assertEqual(len(ask(turn,*items)['answers']),4)
        self.assertEqual(len(turn.cards),1)
        self.assertEqual([len(spec['options']) for spec in turn.cards[0]],[4]*4)
    def test_no_partial_or_wrong_request(self):
        items=[group(4,True,'模块'),group(2,False,'语言')]
        self.assertIsNone(ask(Desktop(['Java']),*items))
        self.assertIsNone(ask(Desktop(['Java','Python'],tampered=True),*items))
    def test_empty_optional_fields(self):
        q=group()
        del q['multiSelect']
        self.assertEqual(ask(Desktop(0),q,answers={},annotations={})['answers'][q['question']],'Python')
if __name__=='__main__':unittest.main()
