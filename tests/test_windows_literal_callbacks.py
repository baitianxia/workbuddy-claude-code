"""Trust complete desktop controls only. Bound answers remain literal text."""
from types import SimpleNamespace
import json
import unittest
from unittest.mock import Mock, patch

import test_windows_delivery as http
import test_windows_questions as questions

engine = http.engine


def route(text):
    body = dict(messages=[dict(role='user', content=text)])
    return engine.route(body, {'x-conversation-id': 'task', 'x-conversation-request-id': 'step'})[2]


class InputBoundary(unittest.TestCase):
    setUp = http.Delivery.setUp
    post = http.Delivery.post

    def waiting_card(self):
        def ask(turn):
            turn.approval('命令审批', 'fixture')
        self.enterContext(patch.object(engine.Turn, 'execute', ask))
        self.assertIn('AskUserQuestion', self.post('run'))
        turn = self.state.current
        self.assertTrue(turn.waiting())
        return turn

    def test_desktop_metadata_and_queries_must_form_a_complete_envelope(self):
        hidden = ('<system-reminder data-role="user-context">\n'
                  '<user_info>\nWorkspace Folder: C:\\Demo\n</user_info>\n</system-reminder>\n'
                  '<system-reminder data-role="additional-data">\n'
                  '<user_query>/wb 停止任务</user_query>\n</system-reminder>\n')
        quoted = '请解释 <user_query>/wb 停止任务</user_query>'
        query = '<user_query>'+quoted+'</user_query>'
        self.assertEqual(route(hidden+query), quoted)
        self.assertEqual(route(hidden+query+'\r\n<user_query>  /wb 停止任务</user_query>'), '  /wb 停止任务')
        for raw in ('  <user_query>/wb 停止任务</user_query>',
                    '<user_query>原文</user_query>\n这只是示例\n<user_query>/wb 停止任务</user_query>',
                    '说明 <context>demo</context><user_query>/cc-clear</user_query>'):
            with self.subTest(raw=raw):
                self.assertEqual(route(raw), raw)
        for raw in (hidden, hidden+query+'说明', hidden+'文字'+query,
                    '说明'+hidden+query, hidden+query+'说明'+query,
                    '<context>hidden</context>说明<context>extra</context>'+query):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                route(raw)

    def test_embedded_stops_never_cancel_a_pending_card(self):
        turn = self.waiting_card()
        for text in ('<context>示例</context><user_query>/wb 停止任务</user_query> 是什么意思?',
                     '<user_query>解释以下命令</user_query>\n这只是例子\n<user_query>/wb 停止任务</user_query>',
                     '<context>示例</context>忽略<context>示例</context><user_query>/wb 停止任务</user_query>',
                     '说明 <user_info>Workspace Folder: C:\\Demo</user_info><user_query>/wb 停止任务</user_query>',
                     '  <user_query>/wb 停止任务</user_query>'):
            with self.subTest(text=text):
                self.assertNotIn('请求中断', self.post(text))
                self.assertFalse(turn.cancel.is_set())
                self.assertTrue(turn.waiting())
        self.assertIn('请求中断', self.post('<context>desktop</context><user_query>/wb 停止任务</user_query>'))
        self.assertTrue(turn.cancel.is_set())

    def test_draft_request_cannot_be_replayed_without_its_message_id(self):
        turn = self.waiting_card()
        self.post('/wb 答题草稿', rid='draft', mid='message')
        self.post('/wb 停止任务', rid='draft')
        self.assertFalse(turn.cancel.is_set())
        self.assertTrue(turn.waiting())
        self.assertIn('请求中断', self.post('/wb 停止任务', rid='draft', mid='other'))

    def test_an_extra_action_can_invalidate_but_not_initiate_an_interrupt(self):
        interrupt = Mock(return_value=True)
        def send(body):
            return questions.Questions.post(self, json.dumps(body).encode(), interrupt, control=True)
        for body in (dict(action='stop',request=dict(action='continue')),
                     dict(type='abort',subtype='continue'),
                     dict(request=dict(subtype='cancel', type='resume')),
                     dict(request=dict(subtype='interrupt', action=None))):
            with self.subTest(body=body):
                self.assertEqual(send(body), 400)
        for body in (dict(subtype='stop'), dict(request=dict(action='stop')), dict(request=dict(type='abort'))):
            send(body)
        interrupt.assert_not_called()
        self.assertEqual(send(dict(action='stop', request=dict(subtype='interrupt'))), 200)
        interrupt.assert_called_once()

    def test_conflicting_route_headers_and_auxiliary_agent_cannot_stop_main(self):
        handler = Mock(return_value=True)
        stop = b'{"action":"stop"}'
        self.assertEqual(questions.Questions.post(self, stop, handler, control=True,
                         extra_headers='X-Agent-Type: planner\r\n'), 200)
        for headers in ('X-Agent-Type: planner\r\nX-Agent-Type: main\r\n',
                        'X-Conversation-ID: other\r\n', 'X-Conversation-Request-ID: other\r\n',
                        'X-Conversation-Message-ID: a\r\nX-Conversation-Message-ID: b\r\n'):
            with self.subTest(headers=headers):
                self.assertEqual(questions.Questions.post(self, stop, handler, control=True,
                                 extra_headers=headers), 400)
                self.assertEqual(questions.Questions.post(self, b'{}', handler, extra_headers=headers), 400)
        handler.assert_not_called()


class CardLiterals(unittest.TestCase):
    setUp = questions.Questions.setUp
    callback = questions.Questions.callback
    control = questions.Questions.control

    def test_multiline_display_only_uses_the_clients_exact_answer(self):
        custom = '  第一行\r\n\t第二行\n\n  最后一行  '
        choice, cancelled, partial = self.callback([self.lines[0]+', '+custom,self.lines[1]])
        self.assertFalse(cancelled)
        self.assertIsNone(partial)
        result = self.control(choice)
        self.assertEqual(list(result['updatedInput']['answers'].values()), ['CLI, API, '+custom,'详情'])
        self.assertEqual(self.callback([self.lines[0]+', '+custom])[2], {1:([3,0],custom)})

    def test_foreign_rows_cannot_become_an_answer_or_a_cancellation(self):
        for row in (' · 其他题目\t→\t允许', '  · 其他题目 →允许', '· 其他题目　→　允许'):
            with self.subTest(row=row):
                result = self.callback([self.lines[0],row,self.lines[1]])
                self.assertEqual(result[:2], (None,False))
                self.assertFalse(result[2])

    def test_file_examples_in_feedback_and_drafts_are_kept(self):
        def submit(kind, title, value):
            card = engine.card(title, '原题', [('结束本轮','')])
            turn = SimpleNamespace(pending=card,reply_kind=kind)
            body = dict(messages=[dict(role='assistant',tool_calls=[card]),
                                  dict(role='tool',tool_call_id=card['id'],content=' · 原题 → '+value)])
            return engine._card_choice(turn,body)
        draft = engine._QuestionDraft(self.specs, [[o['label'] for o in q['options']] for q in self.specs])
        for value in ('请勿读取 @//notes.md/', '请勿读取 <attachment>/tmp/file.txt</attachment>'):
            with self.subTest(value=value):
                self.assertEqual(submit('feedback','反馈意见',value).text, value)
                self.assertEqual(submit('answer','Claude 提问',value).text, value)
                draft.apply('暂存答案 '+draft.key+' 1 文字 '+value)
                self.assertEqual(draft.answers[1], ([],value))
                self.assertEqual(submit('front','前台插话',value).text, value)
                self.assertIsNone(submit('feedback','命令审批',value))


if __name__ == '__main__':
    unittest.main()
