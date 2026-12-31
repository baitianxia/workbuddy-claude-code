"""WorkBuddy's stop button ends the running turn. A lost connection does not.

The rows follow the shape WorkBuddy 5.13.2 wrote for a real stop. Nothing here
reads the real profile of the user running the tests.
"""
import json
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import test_windows_live_session as live

engine = live.engine

SLOW = """
    if prompt in ('slow', 'finishes'):
        emit(type='stream_event', session_id=session, user_message_uuid=packet['uuid'],
             event=dict(type='message_start', message=dict(id='slow')))
        emit(type='stream_event', session_id=session, event=dict(type='content_block_delta',
             index=0, delta=dict(type='text_delta', text='partial ')))
        stop = json.loads(next(sys.stdin))
        if prompt == 'slow':
            assert stop['request']['subtype'] == 'interrupt', stop
            emit(type='control_response', response=dict(subtype='success', request_id=stop['request_id'], response={}))
            emit(type='result', subtype='error_during_execution', is_error=True, session_id=session,
                 uuid=str(uuid4()), user_message_uuid=packet['uuid'])
            emit(type='command_lifecycle', state='cancelled', command_uuid=packet['uuid'], session_id=session)
            continue
    if prompt == 'deaf':
        emit(type='stream_event', session_id=session, event=dict(type='content_block_delta',
             index=0, delta=dict(type='text_delta', text='partial ')))
        next(sys.stdin)
        continue
    if prompt in ('with-queue', 'with-background'):
        emit(type='stream_event', session_id=session, user_message_uuid=packet['uuid'],
             event=dict(type='message_start', message=dict(id='q')))
        emit(type='stream_event', session_id=session, event=dict(type='content_block_delta',
             index=0, delta=dict(type='text_delta', text='partial ')))
        queued, running = [], packet['uuid']
        while running:
            item = json.loads(next(sys.stdin))
            if item['type'] == 'user':
                queued.append(item['uuid'])
                emit(type='command_lifecycle', state='queued', command_uuid=item['uuid'], session_id=session)
                continue
            assert item['request']['subtype'] == 'interrupt', item
            if prompt == 'with-background':
                emit(type='control_request', request_id='agent-card', session_id=session,
                     origin=dict(kind='task-notification'), request=dict(subtype='can_use_tool', tool_name='Bash',
                     tool_use_id='agent-tool', input=dict(command='echo agent')))
            emit(type='control_response', response=dict(subtype='success', request_id=item['request_id'], response={}))
            emit(type='user', session_id=session, message=dict(role='user', content=[
                 dict(type='text', text='[Request interrupted by user]')]))
            emit(type='result', subtype='error_during_execution', is_error=True, session_id=session,
                 uuid=str(uuid4()), user_message_uuid=running)
            emit(type='command_lifecycle', state='cancelled', command_uuid=running, session_id=session)
            # Like the real CLI, go on with the message that was already queued.
            running = queued.pop(0) if queued else None
            if running:
                emit(type='command_lifecycle', state='started', command_uuid=running, session_id=session)
        continue
"""


class ClientStop(unittest.TestCase):
    task = live.LiveSession.task

    def setUp(self):
        marker = "    answer = str(count) + ':' + prompt"
        self.assertEqual(live.CLI.count(marker), 1)
        self.enterContext(patch.object(live, 'CLI', live.CLI.replace(marker, SLOW + marker)))
        live.LiveSession.setUp(self)
        proof = self.root/'.workbuddy/file-tree-manifests'
        proof.mkdir(parents=True, mode=0o700)
        self.enterContext(patch.object(engine, 'REAL_PROOF_ROOT', proof))
        self.enterContext(patch.object(engine, '_STOP_POLL', .02))
        self.enterContext(patch.object(engine.winorigin, 'desktop_request', return_value=(True, self.a.meta, '')))
        self.enterContext(patch.object(engine, 'project_meta', return_value=self.a.meta))
        self.sid = str(uuid4())
        self.state = self.task(self.sid)
        self.record = proof.parent/'projects/any-group'/(self.sid+'.jsonl')
        self.record.parent.mkdir(parents=True, mode=0o700)
        self.record.write_bytes(b'')
        self.enterContext(patch.object(engine.Output, 'check', self.check_connection))
        self.closed = threading.Event()

    def check_connection(self, *_):
        if self.closed.is_set():
            raise engine.Cancelled()

    def ended(self, rid, **changes):
        row = dict(id=str(uuid4()), timestamp=int(time.time()*1000), type='acp-terminal-state', requestId=rid,
                   rootRequestId=rid, attempt=1, stopReason='cancelled', cwd=str(self.project),
                   providerData=dict(skipRun=True, acpTerminalState=True, finishReason='aborted'))
        row.update(changes)
        with self.record.open('ab') as history:
            history.write(json.dumps(row).encode()+b'\n')

    def send(self, prompt, *, rid=None, card=None, choice=None):
        messages = [dict(role='user', content=prompt)]
        if card:
            question, = json.loads(card['function']['arguments'])['questions']
            messages += [dict(role='assistant', tool_calls=[card]), dict(role='tool', tool_call_id=card['id'],
                              content=' · '+question['question']+' → '+choice)]
        out = engine.Output(Mock(), True)
        body = dict(model=engine.LABEL, messages=messages, tools=[dict(function=dict(name='AskUserQuestion'))])
        reply = self.bridge.dispatch({'x-conversation-id':self.sid, 'x-conversation-request-id':rid or uuid4().hex}, body, out)
        out.delivered()
        return reply

    def disconnect(self, prompt='slow'):
        """Submit, wait for the first text and lose the reply stream."""
        rid = uuid4().hex
        threading.Thread(target=self.wait_for_text, daemon=True).start()
        with self.assertRaises(engine.Cancelled):
            self.send(prompt, rid=rid)
        self.closed.clear()
        turn = self.state.current
        self.assertTrue(turn.detached and turn.thread.is_alive())
        return rid, turn

    def wait_for_text(self):
        deadline = time.monotonic()+6
        while time.monotonic() < deadline:
            turn = self.state.current
            if turn and turn.job and turn.job.ev.has_text:break
            time.sleep(.01)
        self.closed.set()

    def test_stop_interrupts_and_the_next_message_needs_no_pickup(self):
        self.assertEqual(self.send('first')[0], '1:first')
        session = self.state.session
        rid, turn = self.disconnect()
        self.ended(rid)
        turn.thread.join(6)
        self.assertFalse(turn.thread.is_alive(), 'the recorded stop was ignored')
        self.assertTrue(turn.cancel.is_set())
        self.assertTrue(turn.job.interrupt_ack, 'the CLI was not asked to interrupt')
        self.assertEqual(self.state.receipt['status'], 'cancelled')
        # Same conversation. The unread rest can still be fetched on request.
        self.assertTrue(self.send('next')[0].endswith(':next'))
        self.assertEqual(self.state.session, session)
        text = self.send('/wb 接回任务')[0]
        self.assertEqual(text.count('partial'), 1, text)
        self.assertIn('当前轮已停止', text)

    def channel(self):
        return self.bridge.live_sessions[self.state]

    def stop(self, prompt='slow', before=None):
        rid, turn = self.disconnect(prompt)
        if before:before(turn)
        self.ended(rid)
        turn.thread.join(8)
        self.assertFalse(turn.thread.is_alive())
        self.assertTrue(turn.cancel.is_set())
        return turn

    def test_stop_keeps_the_process_with_its_background_commands(self):
        self.assertEqual(self.send('first')[0], '1:first')
        proc = self.channel().proc
        for count in (3, 5):
            turn = self.stop()
            self.assertTrue(turn.job.interrupted)
            self.assertIs(self.channel().proc, proc)
            self.assertIsNone(proc.poll())
            # Nothing of the interrupted turn reaches the next answer.
            self.assertEqual(self.send('next')[0], f'{count}:next')
        self.assertEqual(self.spawn.call_count, 1)

    def test_stop_also_ends_a_message_which_was_already_queued(self):
        self.send('first')
        proc = self.channel().proc
        def queue(turn):
            self.assertIn('已排队', turn.job.additions.offer('later'))
            deadline = time.monotonic()+3
            while any(text is not None for _, text in turn.job.additions.pending.values()):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
        turn = self.stop('with-queue', queue)
        self.assertTrue(turn.job.interrupted, 'the queued message kept running')
        self.assertIs(self.channel().proc, proc)
        self.assertEqual(self.send('next')[0], '3:next')

    def test_stop_while_the_result_is_being_read_does_not_wait_for_another(self):
        self.send('first')
        proc = self.channel().proc
        finish = engine.NativeEvents.finish
        def stopped(events, *args):
            self.state.current.cancel.set()
            self.state.current.check()
            return finish(events, *args)
        start = time.monotonic()
        with patch.object(engine.NativeEvents, 'finish', stopped):
            self.assertIn('当前轮已停止', self.send('second')[0])
        self.assertLess(time.monotonic()-start, 3)
        self.assertIs(self.channel().proc, proc)
        self.assertEqual(self.send('next')[0], '3:next')

    def test_cli_that_does_not_confirm_the_stop_is_replaced(self):
        self.send('first')
        proc, session = self.channel().proc, self.state.session
        with patch.object(engine, '_STOP_WAIT', .3):
            turn = self.stop('deaf')
        self.assertFalse(turn.job.interrupted or turn.job.interrupt_ack)
        self.assertIsNotNone(proc.poll())
        self.assertNotIn(self.state, self.bridge.live_sessions)
        self.assertEqual(self.send('next')[0], '1:next')
        self.assertEqual(self.state.session, session)

    def test_card_of_a_background_agent_outlives_both_stops(self):
        self.send('first')
        proc = self.channel().proc
        self.stop('with-background')
        self.assertIs(self.channel().proc, proc)
        # Stopping the view of that card must not end the agent either.
        rid = uuid4().hex
        _, card = self.send('/wb 接回后台卡片', rid=rid)
        self.assertIsNotNone(card)
        turn = self.state.current
        self.ended(rid)
        turn.thread.join(6)
        self.assertFalse(turn.thread.is_alive())
        self.assertIs(self.channel().proc, proc)
        self.assertIsNone(proc.poll())
        self.assertEqual(self.channel().background_controls, {'agent-card'})
        self.assertIsNotNone(self.send('/wb 接回后台卡片')[1], 'the unanswered card was lost')

    def test_pickup_starts_with_the_last_stopped_reply_and_old_ones_expire(self):
        self.send('first')
        for number in range(10):
            self.stop(before=lambda turn: turn.events.put(('text', f'[{number}]')))
        inbox, index = engine._inbox(self.bridge, self.state)
        self.assertEqual(len(inbox[('stopped', index)]), 8)
        text = self.send('/wb 接回任务')[0]
        self.assertIn('[9]', text)
        self.assertIn('还有 7 条更早的回复', text)
        for number in range(8, 1, -1):
            self.assertIn(f'[{number}]', self.send('/wb 接回任务')[0])
        with self.assertRaisesRegex(engine.Blocked, '没有待接回'):
            self.send('/wb 接回任务')

    def test_stop_with_nothing_unread_leaves_no_reply_behind(self):
        self.send('first')
        rid = uuid4().hex
        self.assertIsNotNone(self.send('approve', rid=rid)[1])
        turn = self.state.current
        self.ended(rid)
        turn.thread.join(6)
        self.assertIsNone(self.state.current)
        with self.assertRaisesRegex(engine.Blocked, '没有待接回'):
            self.send('/wb 接回任务')
        self.assertTrue(self.send('next')[0].endswith(':next'))

    def test_lost_connection_and_unrelated_records_keep_the_task_running(self):
        self.send('first')
        rid, turn = self.disconnect()
        for changes in (dict(requestId=uuid4().hex), dict(timestamp=turn.created-1), dict(stopReason='end_turn'),
                        dict(type='message'), dict(providerData=dict(finishReason='error')), dict(timestamp=True)):
            self.ended(rid, **changes)
        with self.record.open('ab') as history:
            history.write(b'{"type":"acp-terminal-state","requestId":"'+rid.encode())  # still being written
        time.sleep(.3)
        self.assertTrue(turn.thread.is_alive() and turn.detached and not turn.cancel.is_set())
        with self.assertRaisesRegex(engine.Blocked, '接回任务'):
            self.send('next')
        self.assertIn('中断', self.send('/wb 停止任务')[0])
        turn.thread.join(6)
        # The command is as final as the button. The rest stays available.
        self.assertEqual(self.send('next')[0], '3:next')
        self.assertIn('partial', self.send('/wb 接回任务')[0])

    def test_second_record_during_the_turn_makes_the_stop_ambiguous(self):
        self.send('first')
        rid, turn = self.disconnect()
        time.sleep(.1)  # The first record is already in use.
        other = self.record.parent.parent/'second'
        other.mkdir(mode=0o700)
        copy = other/self.record.name
        copy.write_bytes(b'{}\n')
        self.ended(rid)
        time.sleep(.3)
        self.assertTrue(turn.thread.is_alive() and not turn.cancel.is_set(), 'an ambiguous record ended the task')
        copy.write_bytes(self.record.read_bytes())
        time.sleep(.3)
        self.assertFalse(turn.cancel.is_set(), 'two equal records are still ambiguous')
        copy.unlink()
        turn.thread.join(6)
        self.assertTrue(turn.cancel.is_set() and not turn.thread.is_alive(), 'a unique record must work again')

    def test_moved_record_is_found_again(self):
        self.send('first')
        rid, turn = self.disconnect()
        time.sleep(.1)
        moved = self.record.parent.parent/'moved'
        self.record.parent.rename(moved)
        self.record = moved/self.record.name
        self.ended(rid)
        turn.thread.join(6)
        self.assertTrue(turn.cancel.is_set() and not turn.thread.is_alive())

    def test_rewrite_of_the_same_size_and_time_is_noticed(self):
        self.send('first')
        rid, turn = self.disconnect()
        self.ended(rid, stopReason='completed', providerData=dict(finishReason='stopped'))
        before = self.record.stat()
        old = self.record.read_bytes()
        time.sleep(.2)
        self.assertFalse(turn.cancel.is_set())
        new = old.replace(b'"completed"', b'"cancelled"').replace(b'"stopped"', b'"aborted"')
        self.assertTrue(new != old and len(new) == len(old))
        with self.record.open('r+b') as history:
            history.write(new)
        os.utime(self.record, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual((self.record.stat().st_size, self.record.stat().st_mtime_ns), (before.st_size, before.st_mtime_ns))
        turn.thread.join(6)
        self.assertTrue(turn.cancel.is_set() and not turn.thread.is_alive(), 'the rewritten record was skipped')

    def test_stop_on_a_waiting_card_withdraws_it(self):
        self.send('first')
        rid = uuid4().hex
        _, card = self.send('approve', rid=rid)
        self.assertIsNotNone(card)
        turn = self.state.current
        self.ended(rid)
        turn.thread.join(6)
        self.assertFalse(turn.thread.is_alive())
        with self.assertRaises(engine.Blocked):
            self.send('approve', rid=rid, card=card, choice='仅允许本次')
        self.assertTrue(self.send('next')[0].endswith(':next'))

    def test_stop_seen_before_the_closed_stream(self):
        self.send('first')
        rid, results = uuid4().hex, []
        def run():
            try:results.append(self.send('slow', rid=rid))
            except engine.Cancelled as exc:results.append(exc)
        with patch.object(engine.Output, 'emit', lambda out, text:self.check_connection()):
            worker = threading.Thread(target=run)
            worker.start()
            while not (self.state.current and self.state.current.job and self.state.current.job.ev.has_text):
                time.sleep(.01)
            turn = self.state.current
            self.closed.set()
            with self.state.io:
                self.assertTrue(turn.stopped_by_client())
            worker.join(6)
            turn.thread.join(6)
        self.closed.clear()
        self.assertFalse(worker.is_alive() or turn.thread.is_alive())
        self.assertTrue(self.send('next')[0].endswith(':next'))
        self.assertIn('partial', self.send('/wb 接回任务')[0])

    def test_answer_that_finished_first_does_not_block_the_next_message(self):
        self.send('first')
        rid, turn = self.disconnect('finishes')
        turn.job.send(dict(type='keep_alive'))
        turn.thread.join(6)
        self.assertFalse(turn.thread.is_alive())
        with self.assertRaisesRegex(engine.Blocked, '接回任务'):
            self.send('too early')
        self.ended(rid)
        deadline = time.monotonic()+3
        while not turn.client_stopped and time.monotonic() < deadline:time.sleep(.01)
        self.assertEqual(self.send('next')[0], '3:next')
        self.assertIn('2:finishes', self.send('/wb 接回任务')[0])

    def test_only_a_task_id_can_name_a_record(self):
        turn = Mock()
        with patch.object(engine.threading, 'Thread') as thread:
            for sid in ('a', '../'+self.sid, self.sid+'x', self.sid.upper()+'/'):
                engine._watch_client_stop(turn, sid)
            thread.assert_not_called()
            engine._watch_client_stop(turn, self.sid)
            thread.assert_called_once()
        self.assertEqual(engine._task_record(self.sid), self.record)
        other = self.record.parent.parent/'second'
        other.mkdir(mode=0o700)
        (other/self.record.name).write_bytes(b'{}\n')
        self.assertIsNone(engine._task_record(self.sid), 'an ambiguous task must not be guessed')


class UserTime(unittest.TestCase):
    def test_tool_time_leaves_out_the_time_the_user_spent_on_cards(self):
        now = [100.]
        turn = Mock(group_progress=True, pending_tool_failures=[], journal=None)
        turn.waited = lambda: waited[0]
        waited = [0.]
        with patch.object(engine.time, 'monotonic', side_effect=lambda: now[0]):
            events = engine.NativeEvents(turn)
            events._use(dict(id='r', name='Read', input=dict(file_path='missing.txt')), False)
            events._use(dict(id='q', name='AskUserQuestion', input=dict(questions=[{}])), False)
            self.assertIn('等待回答', engine._d41_rows(events)[1])
            now[0], waited[0] = 118., 17.8
            self.assertIn('等待结果 · 0.2 秒', engine._d41_rows(events)[0])
            events._result(dict(tool_use_id='r', is_error=True, content='missing'))
            events._result(dict(tool_use_id='q', content='A'))
        self.assertEqual([row.strip() for row in turn.pending_tool_failures],
                         ['工具 #1 · `Read` 未完成 · 0.2 秒 · `missing.txt`\n\n```text\nmissing\n```'])
        turn.progress.assert_called_once_with('\n\n工具 #2 · `AskUserQuestion` 完成 · 共 1 题\n\n')


if __name__ == '__main__':
    unittest.main()
