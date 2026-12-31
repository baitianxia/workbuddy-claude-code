"""WorkBuddy native question cards and Claude Code permission replies, entirely in memory."""
from copy import deepcopy
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_windows_launch as launches
from test_windows_route import Request

engine = launches.engine


def form():
    return dict(metadata={'source': 'fixture'}, questions=[
        dict(header='选择检查的模块和覆盖的范围', question='检查 A → B？\n可多选', multiSelect=True,
             options=[dict(label=name, description='检查 '+name) for name in ('API', 'UI', 'SDK', 'CLI')]),
        dict(header='报告', question='报告格式？', multiSelect=False,
             options=[dict(label='简报', description='仅摘要'), dict(label='详情', description='详细', preview='示例')])])


class Questions(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(engine, '_scope', return_value=launches.APP))
        self.log = self.enterContext(patch.object(engine, '_live_log'))
        self.data = form()
        desktop = SimpleNamespace(emit=Mock(), request=Mock(return_value=None))
        engine.native_question(desktop, self.data)
        desktop.request.assert_called_once()
        desktop.emit.assert_not_called()
        self.details = desktop.request.call_args.kwargs['details']
        self.specs = desktop.request.call_args.kwargs['questions']
        self.card = engine._question_card(self.specs)
        self.turn = SimpleNamespace(pending=self.card, reply_kind='answer')
        self.prompts = [q['question'] for q in self.specs]
        self.answers = dict(zip(self.prompts, ('CLI, API', '详情')))
        self.lines = [' · '+q+' → '+a for q, a in self.answers.items()]

    def callback(self, lines=None, **extra):
        call = deepcopy(self.card)
        args = dict(questions=self.specs)
        args.update(extra)
        call['function']['arguments'] = json.dumps(args, ensure_ascii=False)
        content = '\r\n'.join(self.lines if lines is None else lines)
        body = dict(messages=[dict(role='assistant', tool_calls=[call]),
                              dict(role='tool', tool_call_id=call['id'], content=content)])
        self.assertIsNone(engine.chosen(self.card, body))
        return engine._card_reply(self.turn, body)

    def submit(self, lines=None, **extra):
        return self.callback(lines, **extra)[0]

    def control(self, choice):
        fixture = launches.Launch()
        job = fixture.launch()
        job.initialize(fixture.event(job))
        job.turn.emit = Mock()
        job.turn.request = Mock(return_value=choice)
        job.send = Mock()
        job.control(dict(request_id='rid', request=dict(subtype='can_use_tool', tool_name='AskUserQuestion',
                                                       tool_use_id='tool', input=deepcopy(self.data))))
        job.turn.request.assert_called_once_with('Claude 提问', '', [], questions=self.specs, details=self.details,
            draft_labels=[[o['label'] for o in q['options']] for q in self.data['questions']])
        job.send.assert_called_once()
        return job.send.call_args.args[0]['response']['response']

    def test_mixed_form_returns_one_complete_answer_in_original_order(self):
        self.assertEqual([q['multiSelect'] for q in self.specs], [True, False])
        for original, q in zip(self.data['questions'], self.specs):
            # WorkBuddy's pending panel drops header and option descriptions,
            # so they are part of the question and of each button.
            self.assertIn(original['header'], q['question'])
            self.assertLessEqual(len(q['header'].encode('utf-16-le')), 24)
            self.assertNotIn('→', q['question'])
            self.assertNotIn('\n', q['question'])
            for option in q['options']:
                self.assertEqual(set(option), {'label', 'description'})
                self.assertTrue(option['label'].endswith(' — '+option['description']))
                self.assertNotIn(option['description'], self.details)
        self.assertIn('2 · 详情\n示例\n', self.details)
        choice = self.submit(self.lines[::-1], answers=self.answers)
        expected = dict(self.data, answers={'检查 A → B？\n可多选': 'CLI, API', '报告格式？': '详情'},
                        annotations={'报告格式？': {'preview': '示例'}})
        self.assertEqual(self.control(choice),
                         dict(behavior='allow', toolUseID='tool', updatedInput=expected))
        self.assertNotIn('CLI, API', str(self.log.call_args_list))

    def test_a_line_break_in_a_heading_does_not_break_the_answer(self):
        options = [dict(label='甲', description=''), dict(label='乙', description='')]
        rows = [dict(header='发布\n范围', question='选\n哪个？', options=options), dict(header=' 目标\r\n环境 ', question='哪些？', multiSelect=True, options=options)]
        for questions in (rows[:1], rows):
            with self.subTest(count=len(questions)):
                turn = object.__new__(engine.Turn)
                turn.st, turn.bridge, turn.job = SimpleNamespace(io=threading.RLock()), None, None
                turn.can_ask, turn.output_lost, turn.card_text = True, False, ''
                turn.check, turn.waited, turn.events = Mock(), lambda: 0, Mock()
                def reply(event):
                    specs = json.loads(event[1]['function']['arguments'])['questions']
                    self.assertNotIn('\n', ''.join(q['question']+q['header'] for q in specs))
                    text = '\n'.join(' · '+q['question']+' → '+q['options'][1]['label'] for q in specs)
                    body = dict(messages=[dict(role='assistant', tool_calls=[event[1]]), dict(role='tool', tool_call_id=event[1]['id'], content=text)])
                    turn.wait.put(engine._card_reply(turn, body)[0])
                turn.events.put.side_effect = reply
                answer = engine.native_question(turn, dict(questions=questions))
                self.assertEqual(answer, dict(questions=questions, answers={q['question']: '乙' for q in questions}))

    def test_custom_text_and_approval_labels_are_only_answers(self):
        typed = 'API, 自定义 A → B, C'
        lines = [' · '+self.prompts[0]+' → '+typed, ' · '+self.prompts[1]+' → 仅允许本次']
        reply = self.control(self.submit(lines))
        self.assertEqual(list(reply['updatedInput']['answers'].values()), [typed, '仅允许本次'])
        self.assertNotIn('updatedPermissions', reply)
        for kind in ('', 'front', 'feedback'):
            self.turn.reply_kind = kind
            self.assertIsNone(self.submit(lines))

    def test_numbered_feedback_returns_literal_text_and_never_grants_or_stops(self):
        for text in (engine.YES, engine.YES+'·请先只读核对', '停止本轮', '  请检查 👩‍💻\r\n    只读  '):
            with self.subTest(text=text):
                fixture = launches.Launch()
                job = fixture.launch()
                job.initialize(fixture.event(job))
                turn = job.turn
                turn.emit = Mock()
                turn.output_lost = False
                turn.st.io = threading.RLock()
                turn.can_ask,turn.job,turn.waiting,turn.waited = True,None,lambda:True,lambda:0
                turn.events = Mock()
                def reply(event):
                    self.assertEqual(event[0],'question')
                    turn.wait.put(engine._note_for(turn,'反馈 '+turn.reply_key+' '+text))
                turn.events.put.side_effect = reply
                turn.approval = engine.Turn.approval.__get__(turn)
                turn.request = engine.Turn.request.__get__(turn)
                job.send = Mock()
                job.control(dict(request_id='rid',request=dict(subtype='can_use_tool',tool_name='Bash',
                            tool_use_id='tool',input={'command':'pwd'})))
                job.send.assert_called_once()
                self.assertEqual(job.send.call_args.args[0]['response']['response'],
                                 dict(behavior='deny',toolUseID='tool',interrupt=False,message=text))

    def test_structured_custom_answers_keep_their_own_line_endings_and_indentation(self):
        answers = dict(zip(self.prompts, ('API, 第一行\r\n    第二行\r\n\t第三行', '  第一行\r\n第二行  ')))
        lines = [' · '+q+' → '+v.replace('\r\n','\n') for q,v in answers.items()]
        choice = self.submit(lines, answers=answers)
        self.assertIsNotNone(choice)
        reply = self.control(choice)
        self.assertEqual(list(reply['updatedInput']['answers'].values()), list(answers.values()))
        self.assertIsNone(self.submit([lines[0].replace('    ','   '),lines[1]], answers=answers))

    def test_single_structured_text_matches_only_equivalent_visible_lines(self):
        card = engine.card('Claude 提问','格式？',[('简报','摘要'),('详情','全部')])
        turn = SimpleNamespace(pending=card,reply_kind='answer')
        value = '    第一行\r\n\t下一行  '
        call = deepcopy(card)
        args = json.loads(call['function']['arguments'])
        call['function']['arguments'] = dict(args,answers={'格式？':value})
        result = dict(role='tool',tool_call_id=call['id'],content=' · 格式？ → '+value.replace('\r\n','\n'))
        body = dict(messages=[dict(role='assistant',tool_calls=[call]),result])
        self.assertEqual(engine._card_choice(turn,body).text,value)
        result['content'] = result['content'].replace('\t',' ')
        self.assertIsNone(engine._card_choice(turn,body))

    def test_ambiguous_single_rows_are_never_decisions_or_custom_text(self):
        for title, kind, options in (
                ('Claude 提问', 'answer', ['甲', '乙', '取消回答']),
                ('命令审批', 'feedback', [engine.NO, engine.YES, engine._FEEDBACK, '停止本轮']),
                ('反馈意见', 'feedback', [*engine._ADVICE, '结束本轮']),
                ('前台插话', 'front', ['继续等待', '停止本轮'])):
            prompt = '原题 → 请选择'
            card = engine.card(title, prompt, [(label, '') for label in options])
            turn = SimpleNamespace(pending=card, reply_kind=kind)
            for structured in (True, False):
                for marker in ('', ' · ', '· ', '    '):
                    with self.subTest(title=title, structured=structured, marker=marker):
                        value = options[1]+'\r\n'+marker+prompt+' → '+options[-1]
                        call = deepcopy(card)
                        if structured:
                            args = json.loads(call['function']['arguments'])
                            call['function']['arguments'] = dict(args, answers={prompt:value})
                        body = dict(messages=[dict(role='assistant',tool_calls=[call]),
                                   dict(role='tool',tool_call_id=call['id'],content=' · '+prompt+' → '+value)])
                        self.assertEqual(engine._card_reply(turn, body), (None, False, None))

    def test_only_question_cards_interpret_complete_ascii_skip_markers(self):
        for title,kind in (('Claude 提问','answer'),('前台插话','front'),('反馈意见','feedback'),('命令审批','feedback')):
            card=engine.card(title,'原题',[('甲',''),('乙','')])
            turn=SimpleNamespace(pending=card,reply_kind=kind)
            for structured in (False,True):
                for value in ('ſkip','sKip','chat_about_thiſ','skip','SKIP','skip_question','skip_interview','chat_about_this'):
                    with self.subTest(title=title,value=value,structured=structured):
                        call=deepcopy(card)
                        if structured:
                            args=json.loads(call['function']['arguments'])
                            call['function']['arguments']=dict(args,answers={'原题':value})
                        result=dict(role='tool',tool_call_id=card['id'],content=' · 原题 → '+value)
                        body=dict(messages=[dict(role='assistant',tool_calls=[call]),result])
                        choice,skipped,_=engine._card_reply(turn,body)
                        self.assertEqual(skipped,kind=='answer' and value.isascii())
                        if skipped or title=='命令审批':self.assertIsNone(choice)
                        else:self.assertEqual(choice.text,value)
                        result['content']=value
                        self.assertIsNone(engine._card_choice(turn,body))
                        if kind!='answer' or not value.isascii() or structured:
                            self.assertEqual(engine._card_reply(turn,body),(None,False,None))

    def test_lookalikes_are_answers_on_both_fields_of_a_questionnaire(self):
        for value in ('ſkip','sKip','chat_about_thiſ'):
            answers=dict.fromkeys(self.prompts,value)
            rows=[' · '+q+' → '+value for q in self.prompts]
            for fields in ({},{'answers':answers}):
                choice=self.submit(rows,**fields)
                self.assertEqual(choice,[([],value),([],value)])
                original={q['question']:value for q in self.data['questions']}
                self.assertEqual(self.control(choice)['updatedInput']['answers'],original)

    def test_front_card_preserves_custom_text_and_never_executes_it_as_a_button(self):
        prompt = '发送插话'
        card = engine.card('前台插话', prompt, [('继续等待', ''), ('停止本轮', '')])
        turn = SimpleNamespace(pending=card, reply_kind='front')
        for structured in (True, False):
            for value in ('    /wb 停止任务  ', '  停止本轮 ', '👩‍💻\r\n\tA → B  '):
                with self.subTest(structured=structured, value=value):
                    call = deepcopy(card)
                    rendered = value
                    if structured:
                        args = json.loads(call['function']['arguments'])
                        call['function']['arguments'] = dict(args, answers={prompt:value})
                        rendered = value.replace('\r\n','\n')
                    body = dict(messages=[dict(role='assistant',tool_calls=[call]),
                               dict(role='tool',tool_call_id=call['id'],content=' · '+prompt+' → '+rendered)])
                    self.assertEqual(engine._card_choice(turn,body).text, value)

    def test_history_matches_equivalent_rendering_without_rewriting_the_answer(self):
        answers = dict(zip(self.prompts, ('API, 第一行\r\n    第二行', '详情')))
        call = deepcopy(self.card)
        call['function']['arguments'] = dict(questions=self.specs,answers=answers)
        raw = '\n'.join(' · '+q+' → '+v.replace('\r\n','\n') for q,v in answers.items())
        result = dict(role='tool',tool_call_id=call['id'],content=raw)
        def mark(card):
            return engine._callback_mark([dict(role='assistant',tool_calls=[card]),result])
        self.assertEqual(mark(call),mark(self.card))
        result['content'] = raw.replace('    ','  ')
        self.assertNotEqual(mark(call),mark(self.card))

    def test_custom_response_is_text_even_when_it_looks_like_a_file_or_package(self):
        for value in ('API, npm @types/node', 'UI, @vue/runtime-core', 'UI, @custom.txt', 'UI, <attachment>',
                      'API, API, <attachment>', 'API, API, <attachment>/tmp/sample.txt</attachment>'):
            lines = [' · '+self.prompts[0]+' → '+value, self.lines[1]]
            reply = self.control(self.submit(lines))
            self.assertEqual(list(reply['updatedInput']['answers'].values()), [value, '详情'])

    def test_custom_text_can_start_with_a_checked_label(self):
        prefix = ' · '+self.prompts[0]+' → '
        custom = 'API, version 3.12, UI'
        value = 'API, CLI, '+custom
        for fields in ({}, {'answers':dict(zip(self.prompts, (value, '详情')))}):
            choice = self.submit([prefix+value, self.lines[1]], **fields)
            self.assertEqual(choice[0], ([0, 3], custom))
            reply = self.control(choice)
            self.assertEqual(list(reply['updatedInput']['answers'].values()), [value, '详情'])
            self.assertNotIn('updatedPermissions', reply)
        for invalid in ('API, API', 'API, API, CLI'):
            self.assertIsNone(self.submit([prefix+invalid, self.lines[1]]))

    def test_blank_preview_round_trip_and_no_spurious_annotations(self):
        for preview in ('', '  ', '\r\n'):
            self.data['questions'][0]['options'][0]['preview'] = preview
            original = deepcopy(self.data)
            result = engine.native_question(SimpleNamespace(request=Mock(return_value=[([0],''),([1],'')])),self.data)
            self.assertEqual(result['questions'],original['questions'])
            self.assertEqual(list(result['answers'].values()),['API','详情'])
            self.assertEqual(result['annotations'],{'报告格式？':{'preview':'示例'}})

    def test_unavailable_card_is_a_transport_error_and_not_a_user_decision(self):
        fixture = launches.Launch()
        job = fixture.launch()
        job.initialize(fixture.event(job))
        job.turn.emit, job.turn.request, job.send = Mock(), Mock(), Mock()
        invalid = deepcopy(self.data)
        invalid['questions'][0]['options'] = None
        for rid, data in [('invalid', invalid), ('no-channel', self.data)]:
            job.turn.can_ask = rid != 'no-channel'
            job.control(dict(request_id=rid,request=dict(subtype='can_use_tool',tool_name='AskUserQuestion',
                                                          tool_use_id='tool-'+rid,input=data)))
            job.turn.request.assert_not_called()
            reply = job.send.call_args.args[0]['response']
            self.assertEqual(set(reply), {'request_id', 'subtype', 'error'})
            self.assertEqual((reply['request_id'],reply['subtype']), (rid,'error'))
            self.assertIn('未展示',reply['error'])
            self.assertIn('未展示',job.turn.emit.call_args.args[0])
            self.assertIsNone(job.waiting_on)
        job.turn.can_ask = True
        job.turn.request.return_value = self.submit()
        job.control(dict(request_id='ok',request=dict(subtype='can_use_tool',tool_name='AskUserQuestion',
                                                     tool_use_id='tool-ok',input=self.data)))
        self.assertEqual(job.send.call_args.args[0]['response']['response']['behavior'], 'allow')

    def test_long_button_and_description_are_forwarded_in_full(self):
        label = '1'*161+'👩‍💻Developer'
        q = self.data['questions'][1]
        q['options'][0].update(label=label,description='a'*137+'👨‍👩‍👦 Family',preview='')
        desk = SimpleNamespace(request=Mock(return_value=label))
        result = engine.native_question(desk,dict(questions=[q]))
        self.assertEqual(result,dict(questions=[q],answers={q['question']:label}))
        self.assertEqual(desk.request.call_args.args[2][0],(label,q['options'][0]['description']))

    def test_buttons_carry_descriptions_and_answers_keep_original_labels(self):
        first, second = self.data['questions']
        first['options'][0]['description'] = 'REST, GraphQL\n和 gRPC'
        desktop = SimpleNamespace(request=Mock(return_value=None))
        engine.native_question(desktop, self.data)
        self.specs = desktop.request.call_args.kwargs['questions']
        self.card = self.turn.pending = engine._question_card(self.specs)
        buttons = [o['label'] for o in self.specs[0]['options']]
        self.assertEqual(buttons, ['API — REST，GraphQL 和 gRPC', 'UI — 检查 UI', 'SDK — 检查 SDK', 'CLI — 检查 CLI'])
        for picked in (buttons[3]+', '+buttons[0], 'CLI, API', buttons[3]+', API'):
            with self.subTest(picked=picked):
                choice = self.submit([' · '+self.prompts[0]+' → '+picked,
                                      ' · '+self.prompts[1]+' → 详情 — 详细'])
                self.assertEqual(choice, [([3,0],''), ([1],'')])
                reply = engine.native_question(SimpleNamespace(request=Mock(return_value=choice)), self.data)
                self.assertEqual(reply['answers'], {first['question']:'CLI, API', second['question']:'详情'})
                self.assertEqual(reply['annotations'], {second['question']:{'preview':'示例'}})
        single = SimpleNamespace(request=Mock(return_value=None))
        engine.native_question(single, dict(questions=[second]))
        title, summary, options = single.request.call_args.args
        card = engine.card(title, summary, options)
        for typed in ('详情', '详情 — 详细'):
            body = dict(messages=[dict(role='assistant',tool_calls=[card]),
                                  dict(role='tool',tool_call_id=card['id'],content=' · '+summary+' → '+typed)])
            self.assertEqual(engine._card_choice(SimpleNamespace(pending=card,reply_kind='answer'),body), '详情 — 详细')

    def test_long_or_ambiguous_descriptions_stay_above_the_card(self):
        for changes in ([dict(description='长'*170)], [dict(label='X',description='Y'), dict(label='X — Y',description='')]):
            with self.subTest(changes=changes):
                question = deepcopy(self.data['questions'][0])
                for option, change in zip(question['options'], changes):
                    option.update(change)
                desktop = SimpleNamespace(request=Mock(return_value=None))
                engine.native_question(desktop, dict(questions=[question]))
                fields = desktop.request.call_args.kwargs
                self.assertEqual([o['label'] for o in fields['questions'][0]['options']],
                                 [o['label'] for o in question['options']])
                for option in question['options']:
                    self.assertIn(option['label']+(' — '+option['description'] if option['description'] else ''), fields['details'])

    def test_unusual_fields_never_keep_a_question_from_the_user(self):
        option = self.data['questions'][0]['options'][0]
        for changes in (dict(description=''), dict(description=None), dict(description='x\u202e'), dict(description='x'*5000),
                        dict(preview=None), dict(preview=42), dict(preview='x\u200dy'), dict(label='多行\n标签'), dict(label='字'*300)):
            with self.subTest(changes=str(changes)[:40]):
                data = deepcopy(self.data)
                data['questions'][0]['options'][0].update(changes)
                data['questions'][1].pop('header')
                desktop = SimpleNamespace(request=Mock(return_value=[([0],''),([0],'')]))
                result = engine.native_question(desktop, data)
                self.assertEqual(result['questions'], data['questions'])
                self.assertEqual(result['answers'][self.data['questions'][0]['question']], data['questions'][0]['options'][0]['label'])
        many = dict(questions=[dict(question=f'第 {i} 题？', options=[dict(label=str(n)) for n in range(6)]) for i in range(6)])
        desktop = SimpleNamespace(request=Mock(return_value=None))
        self.assertIsNone(engine.native_question(desktop, many))
        desktop.request.assert_called()

    def test_empty_header_crlf_and_joined_emoji_preserve_native_values(self):
        first = self.data['questions'][0]
        first.update(header='',question='检查什么？\r\n可以多选 👩‍💻')
        option = first['options'][0]
        option.update(label='👨🏽‍💻 编程',description='第一行\r\n第二行',preview='预览\r\n👩‍🔬')
        original = deepcopy(self.data)
        desktop = SimpleNamespace(request=Mock(return_value=[([0],''),([0],'')]))
        value = engine.native_question(desktop,self.data)
        self.assertEqual(value['questions'],original['questions'])
        self.assertEqual(value['answers'][first['question']],option['label'])
        self.assertEqual(value['annotations'][first['question']]['preview'],option['preview'])
        spec = desktop.request.call_args.kwargs['questions'][0]
        self.assertEqual(spec['header'],'多选')
        self.assertEqual(spec['question'],'1. 多选 · 检查什么？ 可以多选 👩‍💻')
        self.assertEqual(spec['options'][0]['description'],'第一行 第二行')

    def test_skip_marker_is_literal_only_after_a_selected_option(self):
        prefix = ' · '+self.prompts[0]+' → '
        for custom in ('skip','SKIP','skip_question','skip_interview','chat_about_this','👩‍💻','a\u200db','x\u202ey'):
            answer = 'API, '+custom
            for fields in ({},{'answers':dict(zip(self.prompts,(answer,'详情')))}):
                choice = self.submit([prefix+answer,self.lines[1]],**fields)
                self.assertEqual(choice[0],([0],custom))
                reply = self.control(choice)
                self.assertEqual(list(reply['updatedInput']['answers'].values()),[answer,'详情'])
                self.assertNotIn('updatedPermissions',reply)

    def test_single_answer_and_shortcut_keep_emoji_out_of_grants(self):
        q = dict(self.data['questions'][1],header='',question='报告\r\n格式？')
        desktop = SimpleNamespace(request=Mock(return_value='简报 — 仅摘要'))
        result = engine.native_question(desktop,dict(questions=[q]))
        title,summary,options = desktop.request.call_args.args
        self.assertEqual([label for label,_ in options],['简报 — 仅摘要','详情 — 详细','取消回答'])
        self.assertEqual(result['answers'],{q['question']:'简报'})
        self.assertTrue(summary.startswith('报告 格式？'))
        card = engine.card(title,summary,options)
        text = '报告 👩‍💻'
        body = dict(messages=[dict(role='assistant',tool_calls=[card]),
                              dict(role='tool',tool_call_id=card['id'],content=' · '+summary+' → '+text)])
        turn = SimpleNamespace(pending=card,reply_kind='answer',reply_key='aabbccdd',waiting=lambda:True)
        self.assertEqual(engine._card_choice(turn,body).text,text)
        self.assertIsNone(engine.chosen(card,body))
        self.assertEqual(engine._note_for(turn,'回答 aabbccdd '+text).text,text)
        for value in ('skip','SKIP'):
            body['messages'][-1]['content']=' · '+summary+' → '+value
            self.assertEqual(engine._card_reply(turn,body),(None,True,None))
            self.assertIsNone(engine.chosen(card,body))

    def test_question_answers_are_not_logged_as_permission_choices(self):
        for label in (engine.NO,engine.YES):
            engine._log_card_return(None,self.turn,label)
            self.assertIsNone(self.log.call_args.kwargs['choice'])
            self.assertTrue(self.log.call_args.kwargs['matched'])
            engine._log_card_return(None,SimpleNamespace(reply_kind=''),label)
            self.assertEqual(self.log.call_args.kwargs['choice'],label)

    def test_single_reserved_option_and_cancel_have_different_callbacks(self):
        q = deepcopy(self.data['questions'][1])
        q['options'][0]['label'] = '取消回答'
        q['options'][1]['label'] = 'skip'
        def pick(title, summary, options, *, details):
            labels = [name for name,_ in options]
            self.assertEqual(len(set(labels)),3)
            self.assertEqual(labels[-1],'取消回答')
            self.assertNotIn('skip',labels)
            card = engine.card(title,summary,options)
            body = dict(messages=[dict(role='assistant',tool_calls=[card]),
                                  dict(role='tool',tool_call_id=card['id'],content=' · '+summary+' → '+labels[index])])
            return engine._card_choice(SimpleNamespace(pending=card,reply_kind='answer'),body)
        for index,expected in enumerate(('取消回答','skip',None)):
            result = engine.native_question(SimpleNamespace(request=pick),dict(questions=[q]))
            if expected is None:
                self.assertIsNone(result)
            else:
                self.assertEqual(result['answers'],{q['question']:expected})

    def test_multi_select_and_multiple_questions_keep_custom_lines(self):
        value = 'CLI, API, 第一段\n第二段 → 说明\n\n最后一行'
        other = '第一行\n第二行'
        answers = dict(zip(self.prompts, (value, other)))
        lines = [' · '+q+' → '+v.replace('\n', '\r\n') for q,v in answers.items()][::-1]
        for fields in ({}, {'answers':answers}):
            reply = self.control(self.submit(lines, **fields))
            expected = [value, other] if fields else [s.replace('\n','\r\n') for s in (value, other)]
            self.assertEqual(list(reply['updatedInput']['answers'].values()), expected)
        self.assertIsNone(self.submit(lines, answers=self.answers))
        self.assertIsNone(self.submit(lines+[' · 不明题目 → 允许']))
        self.assertIsNone(self.submit(lines+[lines[-1]]))

    def test_long_custom_text_is_submitted_in_full(self):
        text = 'UI, API, '+('字'*20000)
        first = ' · '+self.prompts[0]+' → '+text
        choice = self.submit([first, self.lines[1]])
        reply = self.control(choice)
        self.assertEqual(list(reply['updatedInput']['answers'].values()), [text, '详情'])
        self.assertIsNone(self.submit([' · '+self.prompts[0]+' → API, ', self.lines[1]]))

    def test_skip_label_and_separator_in_options_are_distinct_from_control_markers(self):
        original = ['Skip', 'A, B', 'A，B (另一个)', '1 · Skip']
        for option, label in zip(self.data['questions'][0]['options'], original):
            option['label'] = label
        self.data['questions'][1]['options'][0]['label'] = '@scope/core'
        def answer(title, summary, options, *, questions, details, draft_labels):
            self.specs = questions
            self.card = self.turn.pending = engine._question_card(questions)
            labels = [o['label'] for o in questions[0]['options']]
            self.assertEqual(len(set(labels)), 4)
            self.assertFalse(any(', ' in s for s in labels))
            first, second = [' · '+q['question']+' → ' for q in questions]
            self.assertEqual(self.submit([first+'skip', second+'@scope/core']), [None, ([0], '')])
            return self.submit([first+', '.join(labels), second+'@scope/core'])
        desktop = SimpleNamespace(emit=Mock(), request=answer)
        result = engine.native_question(desktop, self.data)
        self.assertEqual(list(result['answers'].values()), [', '.join(original), '@scope/core'])

    def test_desktop_skip_all_matches_only_the_complete_issued_questionnaire(self):
        heading = ('The user chose not to answer these questions.\n'
                   'Continue the current task using the information already available.\n\nQuestions skipped:')
        first, last = ['\n- "'+p+'"\n  (No answer provided)' for p in self.prompts]
        raw = heading+first+last
        def reply(text, **extra):
            call = deepcopy(self.card)
            call['function']['arguments'] = dict(questions=self.specs, **extra)
            body = dict(messages=[dict(role='assistant', tool_calls=[call]),
                                  dict(role='tool', tool_call_id=call['id'], content=text)])
            return engine._card_reply(self.turn, body)
        for text in (raw, raw.replace('\n','\r\n')):
            self.assertEqual(reply(text), (None,True,None))
        for text in (heading, heading+first, heading+last+first, heading+first+first,
                     raw.replace(self.prompts[0],'其他题目'), raw+'\n额外内容', raw+'\n'+self.lines[0],
                     raw.replace('(No answer provided)','CLI')):
            self.assertFalse(reply(text)[1])
        self.assertFalse(reply(raw, answers=self.answers)[1])
        self.turn.reply_kind='feedback'
        self.assertFalse(reply(raw)[1])

    def test_sdk_denial_and_question_only_signals_do_not_decide_approvals(self):
        body = dict(messages=[dict(role='assistant', tool_calls=[self.card]),
                              dict(role='tool', tool_call_id=self.card['id'], content='Permission denied by SDK')])
        self.assertEqual(engine._card_reply(self.turn, body), (None, False, None))
        for kind in ('feedback', ''):
            self.turn.reply_kind = kind
            for raw in ('Permission denied by SDK', 'User declined to answer questions',
                        'skip', ' · '+self.prompts[0]+' → skip'):
                body['messages'][-1]['content'] = raw
                self.assertEqual(engine._card_reply(self.turn, body), (None, False, None))

    def post(self, data, handler, *, control=False, extra_headers=''):
        path = '/v1/chat/completions'+('/control' if control else '')
        header = (f'POST {path} HTTP/1.1\r\nHost: 127.0.0.1:18468\r\n'
                  'X-Conversation-ID: task\r\nX-Conversation-Request-ID: step\r\n'
                  'Authorization: Bearer test\r\nContent-Type: application/json\r\n'
                  f'Content-Length: {len(data)}\r\n{extra_headers}\r\n')
        conn = Request(header.encode()+data)
        server = SimpleNamespace(key='test', one=SimpleNamespace(dispatch=handler, interrupt=handler))
        engine.API(conn, ('127.0.0.1', 50911), server)
        return int(conn.answer.split()[1])

    def test_ambiguous_routing_does_not_consume_a_request(self):
        dispatch = Mock(return_value=('', None))
        data = json.dumps(dict(model=engine.LABEL, messages=[dict(role='tool', tool_call_id=self.card['id'])]))
        for key in ('messages', 'tool_call_id', 'role'):
            field = json.dumps(key)+': '
            with self.subTest(key=key):
                self.assertEqual(self.post(data.replace(field, field+'null, '+field).encode(), dispatch), 400)
        dispatch.assert_not_called()

    def test_ambiguous_control_cannot_stop_a_turn(self):
        interrupt = Mock(return_value=True)
        for raw in (b'{"action":"continue","action":"stop"}',
                    b'{"request":{"subtype":"continue","subtype":"interrupt"}}',
                    b'{"action":"stop","type":"continue"}',
                    b'{"action":"cancel","request":{"subtype":"continue"}}',
                    b'{"type":"abort","request":{"subtype":"resume"}}',
                    b'{"action":"","request":{"subtype":"interrupt"}}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.post(raw, interrupt, control=True), 400)
        self.assertEqual(self.post(b'{"action":"stop"}', interrupt, control=True,
                                   extra_headers='Content-Length: 0\r\n'), 400)
        interrupt.assert_not_called()
        for raw in (b'{"action":"stop"}', b'{"type":"abort"}', b'{"request":{"subtype":"interrupt"}}',
                    b'{"action":"stop","type":"cancel","request":{"subtype":"interrupt"}}'):
            with self.subTest(raw=raw):
                interrupt.reset_mock()
                self.assertEqual(self.post(raw, interrupt, control=True), 200)
                interrupt.assert_called_once()

    def test_invalid_past_answers_do_not_consume_a_new_card_or_next_turn(self):
        old = engine._question_card(self.specs)
        old['function']['arguments'] = 'previous-args'
        messages = [dict(role='assistant', tool_calls=[old]),
                    dict(role='tool', tool_call_id=old['id'], content=self.lines[0]),
                    dict(role='assistant', tool_calls=[self.card]),
                    dict(role='tool', tool_call_id=self.card['id'], content='\n'.join(self.lines))]
        def send():
            body = json.dumps(dict(model=engine.LABEL, messages=messages))
            duplicate = '{"answers":{"q":"skip","q":"yes"}}'
            handler = Mock(return_value=('', None))
            self.assertEqual(self.post(body.replace('"previous-args"', duplicate).encode(), handler), 200)
            handler.assert_called_once()
            return handler.call_args.args[1]
        self.assertEqual(engine._card_reply(self.turn, send()), ([([3, 0], ''), ([1], '')], False, None))
        messages.append(dict(role='user', content='继续'))
        self.assertEqual(send()['messages'][-1], messages[-1])

    def test_ambiguous_assistant_routing_does_not_consume_a_request(self):
        messages = [dict(role='assistant', tool_calls=[self.card]),
                    dict(role='tool', tool_call_id=self.card['id'], content='\n'.join(self.lines))]
        raw = json.dumps(dict(model=engine.LABEL, messages=messages))
        dispatch = Mock(return_value=('', None))
        for key in ('tool_calls', 'id', 'function', 'arguments'):
            field = json.dumps(key)+': '
            with self.subTest(key=key):
                data = raw.replace(field, field+'null, '+field)
                self.assertNotEqual(data, raw)
                self.assertEqual(self.post(data.encode(), dispatch), 400)
        dispatch.assert_not_called()

    def test_http_rejects_duplicate_members_in_both_argument_encodings(self):
        def dispatch(headers, body, out):
            self.assertEqual(engine._card_reply(self.turn, body), (None, False, None))
            return '', None
        handler = Mock(side_effect=dispatch)
        call = deepcopy(self.card)
        body = dict(model=engine.LABEL, messages=[dict(role='assistant', tool_calls=[call]),
                    dict(role='tool', tool_call_id=call['id'], content='\n'.join(self.lines))])
        for encoded in (False, True):
            for key in ('answers', self.prompts[0]):
                with self.subTest(encoded=encoded, key=key):
                    args = json.dumps(dict(questions=self.specs, answers=self.answers))
                    field = json.dumps(key)+': '
                    duplicate = args.replace(field, field+'"skip", '+field)
                    self.assertNotEqual(duplicate, args)
                    call['function']['arguments'] = duplicate if encoded else 'placeholder'
                    data = json.dumps(body).replace('"placeholder"', duplicate).encode()
                    self.assertEqual(self.post(data, handler), 200)
        self.assertEqual(handler.call_count, 4)

    def test_explicit_skip_omits_only_that_answer_with_no_draft_or_default(self):
        for i, marker in enumerate(('skip','skip_question')):
            answers = dict(self.answers)
            answers[self.prompts[i]] = marker
            remaining = self.data['questions'][1-i]['question']
            expected = dict(self.data,answers={remaining:answers[self.prompts[1-i]]})
            if i == 0:
                expected['annotations'] = {remaining:{'preview':'示例'}}
            rows = [' · '+p+' → '+a for p,a in reversed(answers.items())]
            for fields in ({}, {'answers':answers}):
                with self.subTest(i=i, structured=bool(fields)):
                    choice, cancelled, partial = self.callback(rows, **fields)
                    self.assertFalse(cancelled)
                    self.assertIsNone(partial)
                    self.assertEqual(self.control(choice),
                                     dict(behavior='allow',toolUseID='tool',updatedInput=expected))

    def test_partial_duplicate_unknown_and_conflicting_rows_stay_pending(self):
        first, last = self.lines
        for rows in ([first], [first, first], [first, last, last], [first, ' · 未知 → 详情'],
                     [first, last[:-2]], [last[:-2]+'skip'], [first.replace('CLI', 'API'), last],
                     [first, last, last[:-2]+'skip'], [first.replace('CLI', 'API'), last[:-2]+'skip']):
            with self.subTest(rows=rows):
                self.assertEqual(self.callback(rows)[:2], (None,False))
        self.assertEqual(self.callback([first,last[:-2]+'skip'], answers=self.answers),
                         (None,False,{1:([3,0],''),2:None}))

    def test_only_complete_skip_or_explicit_cancellation_declines_the_question(self):
        rows = [' · '+q+' → skip' for q in self.prompts]
        for fields in ({}, {'answers':dict.fromkeys(self.prompts, 'skip')}):
            self.assertEqual(self.callback(rows, **fields), (None,True,None))
        self.assertEqual(self.callback(['User declined to answer questions']), (None,True,None))
        reply = self.control(None)
        self.assertEqual(reply['behavior'], 'deny')
        self.assertIs(reply['interrupt'], False)
        self.assertNotIn('updatedInput', reply)
        self.assertIn('未提交答案', reply['message'])

    def test_incomplete_card_parsed_once_and_never_reused_for_another_callback(self):
        body = dict(messages=[dict(role='assistant', tool_calls=[self.card]),
                              dict(role='tool', tool_call_id=self.card['id'], content=self.lines[0])])
        with patch.object(engine, '_card_payload', wraps=engine._card_payload) as payload, \
                patch.object(engine, '_nq_rows', wraps=engine._nq_rows) as rows, \
                patch.object(engine, '_nq_parse', wraps=engine._nq_parse) as parse:
            selected, cancelled, partial = engine._card_reply(self.turn, body)
            self.assertIsNone(selected)
            self.assertFalse(cancelled)
            self.assertEqual(partial, {1: ([3, 0], '')})
            self.assertEqual((payload.call_count, rows.call_count, parse.call_count), (1, 1, 1))
            self.turn.pending = engine._question_card(self.specs)
            self.assertEqual(engine._card_reply(self.turn, body), (None, False, None))
            self.assertEqual((payload.call_count, rows.call_count, parse.call_count), (2, 1, 1))

    def test_changed_card_or_conflicting_structured_answers_are_rejected(self):
        self.assertIsNone(self.submit(answers={self.prompts[0]: 'CLI, API'}))
        self.assertIsNone(self.submit(answers={**self.answers, self.prompts[1]: '简报'}))
        for change in (dict(header='其他'), dict(multiSelect=1), dict(options=[])):
            altered = deepcopy(self.specs)
            altered[0].update(change)
            self.assertIsNone(self.submit(questions=altered))
        self.turn.pending = engine._question_card(self.specs)
        self.assertIsNone(self.submit())


if __name__ == '__main__':
    unittest.main()
