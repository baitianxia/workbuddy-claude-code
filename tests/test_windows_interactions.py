"""Unsent message management and user-owned question drafts, using synthetic data."""
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4
import threading
import unittest

from test_windows_questions import engine, form


class Queue(unittest.TestCase):
    def setUp(self):
        self.lane = engine._Additions()
        self.lane.ready = True
        self.job = SimpleNamespace(turn=SimpleNamespace(check=Mock(), refused=False),
                                   st=SimpleNamespace(origin=None, workspace='work'), folder='work',
                                   b=SimpleNamespace(), session='s', send=Mock(), _recheck_settings=Mock())

    def add(self, text, serial=True):
        self.assertIn('已排队', self.lane.offer(text, serial))
        return f'{self.lane.key}-{self.lane.seq}'

    def acknowledge(self, text):
        self.lane.drain(self.job)
        self.job.send.assert_called_once()
        item = self.job.send.call_args.args[0]
        self.assertEqual(item['message']['content'], text)
        event = dict(type='user', isReplay=True, uuid=item['uuid'], session_id='s')
        self.assertTrue(self.lane.observe(self.job, event))
        self.assertIsNone(self.lane.observe(self.job, event))
        self.job.send.reset_mock()

    def test_result_ids_cannot_acknowledge_unwritten_text(self):
        self.add('later')
        self.add('now', False)
        later, now = self.lane.pending
        self.lane.drain(self.job)
        self.assertFalse(self.lane.finish_result(True, {later,now}))
        self.assertEqual(list(self.lane.pending), [later])
        self.assertEqual(self.lane.pending[later][1], 'later')
        self.job.send.reset_mock()
        self.acknowledge('later')

    def test_failure_releases_immediate_messages_but_not_success_only_queue(self):
        self.lane.awaiting.add('primary')
        self.add('after success')
        self.add('now', False)
        self.assertFalse(self.lane.finish_result(False, {'primary'}))
        self.assertNotIn('已排队', self.lane.offer('also after success', True))
        self.add('also now', False)
        self.lane.drain(self.job)
        packets = [call.args[0] for call in self.job.send.call_args_list]
        self.assertEqual([p['message']['content'] for p in packets], ['now', 'also now'])
        self.assertFalse(self.lane.finish_result(True, {packets[0]['uuid']}))
        self.assertTrue(self.lane.finish_result(True, {packets[1]['uuid']}))
        self.lane.drain(self.job)
        self.assertEqual(self.job.send.call_count, 2)
        self.assertNotIn('已排队', self.lane.offer('too late'))
        self.lane.close(self.job.turn)
        self.assertEqual((self.lane.unconfirmed, self.lane.unsent), (0, 1))

    def test_reset_holds_queued_messages_until_the_owning_success(self):
        self.lane.awaiting.add('reset')
        self.add('immediate', False)
        self.lane.begin_reset()
        self.assertNotIn('已排队', self.lane.offer('other'))
        self.lane.drain(self.job)
        self.job.send.assert_not_called()
        self.lane.commit_reset()
        self.assertFalse(self.lane.finish_result(True, {'reset'}))
        self.acknowledge('immediate')

    def test_realtime_input_rejected_during_reset_is_not_delayed_to_a_new_session(self):
        # The reset can arrive between the scope check and the enqueue.
        t = SimpleNamespace(cancel=threading.Event(), front_finished=threading.Event(),
                            thread=Mock(), st=SimpleNamespace(receipt=None), job=SimpleNamespace(additions=self.lane))
        def start_reset(turn):
            self.lane.begin_reset()
            return True
        with patch.object(engine, '_front_matches', side_effect=start_reset):
            _, text = engine._rt_update(t, 'old context', True, None)
        t.thread.join.assert_not_called()
        self.assertIn('重置', text)
        self.assertEqual(self.lane.seq, 0)

    def test_failed_reset_never_writes_into_a_provisional_context(self):
        self.lane.awaiting.add('reset')
        self.add('immediate', False)
        self.add('only on success')
        self.lane.begin_reset()
        self.assertTrue(self.lane.finish_result(False, {'reset'}))
        self.lane.drain(self.job)
        self.job.send.assert_not_called()
        self.lane.close(self.job.turn)
        self.assertEqual((self.lane.unconfirmed, self.lane.unsent), (0, 2))

    def test_withdrawing_last_immediate_after_failure_preserves_serial_gate(self):
        self.add('after success')
        key = self.add('now', False)
        self.assertFalse(self.lane.finish_result(False, set(self.lane.awaiting)))
        self.assertIn('已撤回', self.lane.manage(f'撤回追加 {key}'))
        self.assertIs(self.lane.drain(self.job), engine._QUEUE_FINISHED)
        self.assertTrue(self.lane.settled())
        self.job.send.assert_not_called()

    def test_move_only_unsent_items_in_one_lane_and_preserve_ids(self):
        a = self.add('first')
        b = self.add('immediate', False)
        c = self.add('last')
        d = self.add('withdraw')
        self.assertIn('未移动', self.lane.manage(f'移动追加 {b} 2'))
        self.assertIn('已移动', self.lane.manage(f'移动追加 {c} 1'))
        self.assertIn('已修改', self.lane.manage(f'修改追加 {a} edited\ntext'))
        self.assertIn('已撤回', self.lane.manage(f'撤回追加 {d}'))
        summary = self.lane.manage('队列')
        self.assertLess(summary.index(c), summary.index(a))
        self.assertIn('已撤回 1 条', summary)
        self.acknowledge('immediate')
        self.assertFalse(self.lane.finish_result(True, set(self.lane.awaiting)))
        self.acknowledge('last')
        self.assertFalse(self.lane.finish_result(True, set(self.lane.awaiting)))
        self.acknowledge('edited\ntext')
        self.assertTrue(self.lane.finish_result(True, set(self.lane.awaiting)))
        self.assertIn('已接收 3 条', self.lane.manage('队列'))

    def test_move_and_edit_during_preflight_affect_the_next_write(self):
        a, b = self.add('one'), self.add('two')
        def change():
            self.assertIn('已修改', self.lane.manage(f'修改追加 {b} replacement'))
            self.assertIn('已移动', self.lane.manage(f'移动追加 {b} 1'))
        self.job.turn.check.side_effect = change
        self.assertFalse(self.lane.finish_result(True, set(self.lane.awaiting)))
        self.acknowledge('replacement')
        self.assertIn(a, self.lane.manage('队列'))

    def test_plain_additions_and_edits_keep_windows_lines_and_joined_emoji(self):
        first = '第一行\r\n第二行'
        second = '👩🏽‍💻 审查代码\r\n回复 👨‍👩‍👦'
        self.add(first, False)
        key = self.add('检查 ❤️‍🔥')
        self.assertIn('已修改', self.lane.manage(f'修改追加 {key} {second}'))
        self.assertIn('👩🏽‍💻', self.lane.manage('队列'))
        self.acknowledge(first)
        self.assertFalse(self.lane.finish_result(True, set(self.lane.awaiting)))
        self.acknowledge(second)

    def test_quoted_native_examples_have_the_same_bytes_on_the_followup_paths(self):
        for text in (' /clear', '\t/reset', '\n/new', '/Clear', ' /context', '/context', '  /login',
                     '/cc-notes.md', '/cc-info, really?'):
            with self.subTest(text=text):
                self.assertTrue(engine._late_text(text))
                self.assertEqual(engine._front_prompt(text), text)
                self.add(text, False)
                self.acknowledge(text)
        for command in ('/clear', '/reset\targ', '/new\ufeffarg', '/cc-clear'):
            with self.subTest(command=command):
                self.assertFalse(engine._late_text(command))
                self.assertNotIn('已排队',self.lane.offer(command))
                with self.assertRaises(engine.Blocked):
                    engine._front_prompt(command)

    def test_additions_keep_any_text_and_only_reject_commands(self):
        for text in ('a\rb', 'a\u200db', '👩‍💻 @//file.py/', '<attachment>', 'a' * 200000 + '👩‍💻'):
            with self.subTest(text=text[:20]):
                self.add(text, False)
                self.acknowledge(engine._a41_mentions(text))
        for text in ('/clear\r\n👩‍💻', '/wb 停止任务', '  '):
            with self.subTest(text=text):
                self.assertNotIn('已排队', self.lane.offer(text))

    def test_withdraw_last_after_result_does_not_wait_for_a_nonexistent_turn(self):
        key = self.add('drop')
        self.assertFalse(self.lane.finish_result(True, set(self.lane.awaiting)))
        self.job.turn.check.side_effect = lambda: self.lane.manage(f'撤回追加 {key}')
        self.assertIs(self.lane.drain(self.job), engine._QUEUE_FINISHED)
        self.assertTrue(self.lane.settled())
        self.job.send.assert_not_called()

    def test_withdrawals_only_retain_a_count_and_repeats_do_not_count_twice(self):
        for number in range(1, 257):
            key = self.add('withdraw', serial=bool(number % 2))
            self.assertIn('已撤回', self.lane.manage(f'撤回追加 {key}'))
            self.assertIn('未修改', self.lane.manage(f'撤回追加 {key}'))
        self.assertEqual(self.lane.removed, 256)
        self.assertFalse(self.lane.pending)
        self.assertFalse(self.lane.serial)
        self.assertIn('已接收 0 条，已撤回 256 条', self.lane.manage('队列'))
        self.add('next', False)
        self.acknowledge('next')
        self.assertIn('已接收 1 条，已撤回 256 条', self.lane.manage('队列'))

    def test_an_empty_queue_after_a_replay_is_not_a_result(self):
        self.add('live', False)
        self.assertFalse(self.lane.finish_result(True, set(self.lane.awaiting)))
        self.acknowledge('live')
        self.assertIsNone(self.lane.drain(self.job))
        self.assertTrue(self.lane.ready)
        self.assertTrue(self.lane.finish_result(True, set(self.lane.awaiting)))

    def test_beginning_write_blocks_changes_even_when_transport_fails(self):
        key = self.add('once')
        self.assertFalse(self.lane.finish_result(True, set(self.lane.awaiting)))
        def fail(item):
            self.assertIn('已交写入', self.lane.manage('队列'))
            for command in (f'修改追加 {key} no', f'撤回追加 {key}', f'移动追加 {key} 1'):
                self.assertIn('未修改', self.lane.manage(command))
            raise BrokenPipeError
        self.job.send.side_effect = fail
        with self.assertRaises(BrokenPipeError):
            self.lane.drain(self.job)
        self.lane.drain(self.job)
        self.job.send.assert_called_once()
        self.lane.close(self.job.turn)
        self.assertEqual(self.lane.unconfirmed, 1)
        self.assertIn('已接收 0 条', self.lane.manage('队列'))

    def test_foreign_ids_and_nontext_edits_are_rejected(self):
        key = self.add('original')
        self.assertIn('未修改', self.lane.manage('撤回追加 stale-1'))
        for raw in ('/wb 停止任务', '/clear'):
            self.assertNotIn('已修改', self.lane.manage(f'修改追加 {key} {raw}'))
        self.assertIn('original', self.lane.manage('队列'))
        self.assertIn('已撤回', self.lane.manage(f'撤回追加 {key}'))
        self.assertIsNone(self.lane.drain(self.job))
        self.assertTrue(self.lane.ready)

    def test_dispatch_when_stream_owns_lock_deduplicates_and_requires_proof(self):
        root = self.enterContext(TemporaryDirectory())
        bridge = engine.One(root, 'unused', None, model=engine.CLI)
        self.addCleanup(bridge.close)
        state = bridge.states['fixture'] = engine.State(bridge, None)
        turn = state.current = SimpleNamespace(cancel=threading.Event(), desktop_proof=False,
                  thread=SimpleNamespace(is_alive=lambda: True, join=Mock()), job=SimpleNamespace(additions=self.lane))
        key = self.add('original')
        def send(msg, rid):
            headers = {'x-conversation-id': 'fixture', 'x-conversation-request-id': rid}
            body = dict(model=engine.LABEL, messages=[dict(role='user', content='/wb '+msg)])
            return bridge.dispatch(headers, body)[0]
        with state.lock:
            self.assertIn(key, send('队列', uuid4().hex))
            rid = uuid4().hex
            self.assertIn('已修改', send(f'修改追加 {key} edited', rid))
            self.assertIn('已处理', send(f'撤回追加 {key}', rid))
            turn.desktop_proof = True
            with patch.object(engine, '_real_desktop', return_value=False), self.assertRaises(engine.Blocked):
                send(f'撤回追加 {key}', uuid4().hex)
        self.assertIn('edited', self.lane.manage('队列'))

    def test_management_requires_an_exact_namespace(self):
        for name in engine._QUEUE_COMMANDS | engine._DRAFT_COMMANDS:
            self.assertEqual(engine._bridge_command(name), '')
            self.assertEqual(engine._bridge_command('/wb '+name), name)
            self.assertNotEqual(engine._bridge_command('/wb '+name+'是啥'), name+'是啥')


class Draft(unittest.TestCase):
    def setUp(self):
        desktop = SimpleNamespace(request=Mock(return_value=None))
        engine.native_question(desktop, form())
        self.specs = desktop.request.call_args.kwargs['questions']
        self.d = engine._QuestionDraft(self.specs, desktop.request.call_args.kwargs['draft_labels'])

    def save(self, answer):
        return self.d.apply(f'暂存答案 {self.d.key} {answer}')

    def recover(self, draft, raw, **kwargs):
        card = engine._question_card(draft.specs)
        args = dict(questions=draft.specs, **kwargs)
        call = dict(card, function=dict(card['function'], arguments=args))
        body = dict(messages=[dict(role='assistant', tool_calls=[call]),
                              dict(role='tool', tool_call_id=card['id'], content=raw)])
        turn = SimpleNamespace(pending=card, reply_kind='answer')
        selected, cancelled, partial = engine._card_reply(turn, body)
        self.assertIsNone(selected)
        self.assertFalse(cancelled)
        draft.preserve(partial)

    def test_only_reviewed_complete_answers_can_be_submitted(self):
        self.assertIn('0 / 2', self.d.show())
        self.assertIn('1 / 2', self.save('1 4，2 extra'))
        self.assertIsNone(self.d.confirm)
        self.assertIn('不完整', self.d.apply('提交答案 invalid'))
        self.assertIn('2 / 2', self.save('2 2'))
        first = self.d.confirm
        self.assertIn(first, self.d.show())
        self.save('2 文字 详细, 再核对')
        self.assertIn('已失效', self.d.apply('提交答案 '+first))
        second = self.d.confirm
        self.assertEqual(self.d.apply('提交答案 '+second), [([3,1], 'extra'), ([], '详细, 再核对')])
        self.assertIn('1 / 2', self.d.apply('清除答案 '+self.d.key+' 2'))
        self.assertIn('已失效', self.d.apply('提交答案 '+second))

    def test_no_defaults_and_invalid_or_cross_question_edits_do_not_mutate(self):
        self.d.apply('暂存答案 stale 1 1')
        for text in ('1 1,1', '1 0', '1 5', '2 3', '2 1,2', '2 1 extra', '3 1',
                     '1 文字'):
            self.save(text)
        self.assertEqual(self.d.answers, {})
        self.assertIsNone(self.d.confirm)
        self.save('2 文字 <attachment>')
        self.assertEqual(self.d.answers, {2:([], '<attachment>')})

    def test_recovered_and_manual_draft_text_preserve_indent_and_windows_lines(self):
        prompt = self.specs[0]['question']
        custom = '  第一行\r\n\t下一行  '
        answer = 'API, '+custom
        self.recover(self.d, ' · '+prompt+' → '+answer.replace('\r\n','\n'), answers={prompt:answer})
        self.assertEqual(self.d.answers, {1:([0],custom)})
        self.save('2 文字\r\n'+custom)
        self.assertEqual(self.d.apply('提交答案 '+self.d.confirm), [([0],custom),([],custom)])
        self.save('1 2 '+custom)
        self.assertEqual(self.d.answers[1], ([1],custom))

    def test_ambiguous_rows_are_never_imported_and_manual_edits_win(self):
        line = ' · '+self.specs[0]['question']+' → API, UI'
        for raw in (line+'\n'+line, line+'\n · unknown → 1', line.replace('UI','API')):
            self.recover(self.d, raw)
            self.assertEqual(self.d.answers, {})
        self.recover(self.d, line)
        self.assertEqual(self.d.answers, {1: ([0,1],'')})
        self.save('1 3')
        self.recover(self.d, line)
        self.assertEqual(self.d.answers, {1: ([2],'')})

    def test_new_partial_reply_replaces_only_previous_automatic_entries(self):
        self.save('2 2')
        prompt = self.specs[0]['question']
        def recover(value):
            self.recover(self.d, ' · '+prompt+' → '+value, answers={prompt: value})
        recover('API')
        self.assertIn('已填 · API', self.d.show())
        old = self.d.confirm
        recover('UI, CLI')
        self.assertIsNone(self.d.confirm)
        self.assertIn('已失效', self.d.apply('提交答案 '+old))
        self.assertIn('已填 · UI, CLI', self.d.show())
        self.assertEqual(self.d.apply('提交答案 '+self.d.confirm), [([1,3], ''), ([1], '')])
        recover('UI, UI')
        self.assertNotIn(1, self.d.answers)
        self.save('1 3')
        recover('UI')
        self.assertEqual(self.d.answers[1], ([2], ''))
        self.d.apply('清除答案 '+self.d.key+' 1')
        recover('UI')
        self.assertNotIn(1, self.d.answers)

    def test_conflicting_replies_revoke_only_the_affected_automatic_answer(self):
        prompt, other = (q['question'] for q in self.specs)
        first = ' · '+prompt+' → '
        self.recover(self.d, ' · '+other+' → 详情')
        for raw, fields in ((first+'UI\n'+first+'UI', {}),
                            (first+'UI\n'+first+'skip', {}),
                            (first+'UI', {'answers': {prompt:'CLI'}}),
                            (first+'skip', {'answers': {prompt:'UI'}}),
                            (first+'UI', {'answers': {}})):
            with self.subTest(raw=raw, fields=fields):
                self.recover(self.d, first+'API')
                self.assertIn('2 / 2', self.d.show())
                old = self.d.confirm
                self.recover(self.d, raw, **fields)
                self.assertEqual(self.d.answers, {2: ([1], '')})
                self.assertIn('1 / 2', self.d.show())
                self.assertIsNone(self.d.confirm)
                self.assertIn('已失效', self.d.apply('提交答案 '+old))
        self.save('1 1')
        self.recover(self.d, first+'UI', answers={prompt:'CLI'})
        self.assertEqual(self.d.answers, {1: ([0], ''), 2: ([1], '')})

    def test_draft_uses_original_labels_and_keeps_emoji_in_an_inert_fence(self):
        data = form()
        first, second = data['questions']
        for o, label in zip(first['options'], ['API, UI', 'skip', '👩‍💻', 'code```']):
            o['label'] = label
        second['options'][0]['label'] = '取消回答'
        def answer(title, summary, options, *, questions, details, draft_labels):
            draft = engine._QuestionDraft(questions, draft_labels)
            self.assertEqual(questions[0]['options'][0]['label'], '1 · API，UI — 检查 API')
            line = ' · '+questions[0]['question']+' → 1 · API，UI, 2 · skip, 3 · 👩‍💻, 👨‍👩‍👦'
            self.recover(draft, line)
            text = draft.apply('暂存答案 '+draft.key+' 2 1')
            self.assertIn('  1 · API, UI\n', text)
            self.assertIn('  1 · 取消回答\n', text)
            self.assertIn('  已填 · API, UI, skip, 👩‍💻, 👨‍👩‍👦\n', text)
            self.assertIn('  已填 · 取消回答\n', text)
            self.assertIn('````text\n', text)
            self.assertNotIn('1 · 1 · ', text)
            self.assertIn('\\u200d', engine._literal('👩‍💻'))
            return draft.apply('提交答案 '+draft.confirm)
        result = engine.native_question(SimpleNamespace(request=answer), data)
        self.assertEqual(list(result['answers'].values()), ['API, UI, skip, 👩‍💻, 👨‍👩‍👦', '取消回答'])

    def test_partial_skip_never_cancels_the_current_card(self):
        card = engine._question_card(self.specs)
        turn = SimpleNamespace(pending=card, reply_kind='answer')
        prompt = self.specs[0]['question']
        row = ' · '+prompt+' → skip'
        def cancelled(raw, **kwargs):
            args = dict(questions=self.specs, **kwargs)
            call = dict(card, function=dict(card['function'], arguments=args))
            body = dict(messages=[dict(role='assistant', tool_calls=[call]),
                                  dict(role='tool', tool_call_id=card['id'], content=raw)])
            return engine._card_reply(turn, body)[1]
        self.assertFalse(cancelled(row))
        self.assertFalse(cancelled(row, answers={prompt: 'skip'}))
        self.assertFalse(cancelled(row, answers={prompt: 'API'}))
        self.assertFalse(cancelled(row+'\n'+row))
        self.assertFalse(cancelled(row+'\n · unknown → skip'))
        self.assertFalse(cancelled(row.replace(' → skip', ' → API, skip')))
        turn.pending = engine._question_card(self.specs)
        self.assertFalse(cancelled(row))

    def test_never_resumes_approval_or_unverified_question(self):
        self.save('1 1')
        self.save('2 2')
        submit = '提交答案 '+self.d.confirm
        card = object()
        turn = SimpleNamespace(draft=self.d, desktop_proof=True, waiting=lambda: True, reply_kind='approval',
                detached=False, pending=card, shown_tool=card, job=SimpleNamespace(waiting_on='id'), resume_card=Mock())
        state = SimpleNamespace(meta=True, origin=None, workspace='work', current=turn, seen=set(), io=threading.RLock())
        def apply(proof=True, can_ask=True):
            return engine._draft_action(None, state, turn, proof, can_ask, (uuid4().hex,'user',''), submit)
        with self.assertRaises(engine.Blocked):
            apply(proof=False)
        self.assertIn('没有可编辑', apply())
        turn.reply_kind = 'answer'
        self.assertIn('草稿已保留', apply(can_ask=False))
        turn.shown_tool = None
        self.assertIn('没有可编辑', apply())
        turn.resume_card.assert_not_called()
        turn.shown_tool = card
        self.assertIsNone(apply())
        turn.resume_card.assert_called_once()


if __name__ == '__main__':
    unittest.main()
