"""Separate WorkBuddy turns talking to a real, disposable stdio process."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import engine, winproc
sys.path.pop(0)


# Only one initialize RPC per child. The second turn deliberately omits
# system/init to exercise reuse without relying on a fresh inventory frame.
CLI = r"""
import json, os, sys
from uuid import uuid4

def emit(**fields):
    print(json.dumps(fields), flush=True)

def arg(name, default):
    return sys.argv[sys.argv.index(name)+1] if name in sys.argv else default

session = arg('--resume', str(uuid4()))
mode = arg('--permission-mode', 'default')
tools = list(filter(None, arg('--tools', 'Bash').split(',')))
initialized = False
count = 0
previous = None
for line in sys.stdin:
    packet = json.loads(line)
    if packet['type'] == 'control_request':
        kind = packet['request']['subtype']
        if kind == 'initialize':
            assert not initialized
            initialized = True
        emit(type='control_response', response=dict(subtype='success',
             request_id=packet['request_id'], response=dict(pid=os.getpid())))
        continue
    assert initialized and packet['type'] == 'user'
    count += 1
    prompt = packet['message']['content']
    for phase in ('queued', 'started'):
        emit(type='command_lifecycle', state=phase, command_uuid=packet['uuid'], session_id=session)
    if prompt == 'exit-before-result':
        sys.exit(0)
    if prompt == 'truncated-result':
        print('{"type":"result"', end='', flush=True)
        sys.exit(0)
    if prompt == 'non-object':
        # Keep stdin open. The reader must end the failed stream, not drain
        # a live process that is itself waiting for the next request.
        print('[]', flush=True)
        continue
    if prompt in ('/clear', 'exit-during-reset'):
        emit(type='conversation_reset', session_id=session, new_conversation_id=str(uuid4()))
        session = str(uuid4())
    if count == 1 or prompt in ('/clear', 'exit-during-reset'):
        emit(type='system', subtype='init', session_id=session, cwd=os.getcwd(),
             tools=tools, permissionMode=mode)
    if prompt == 'exit-during-reset':
        sys.exit(0)
    answer = str(count) + ':' + prompt
    if prompt == '/clear':
        answer = ''
    if prompt in ('withdraw', 'close-by-result'):
        request_id = str(uuid4())
        emit(type='control_request', request_id=request_id, request=dict(
             subtype='can_use_tool', tool_name='Bash', tool_use_id=str(uuid4()),
             input=dict(command='echo cancelled')))
        if prompt == 'withdraw':
            emit(type='control_cancel_request', request_id=request_id)
        # Continue without waiting for any response. An unsolicited reply will
        # violate the user-packet assertion at the top of the read loop.
        answer = 'cli-continued'
    if prompt == 'approve':
        request_id, tool_id = str(uuid4()), str(uuid4())
        emit(type='control_request', request_id=request_id, request=dict(
             subtype='can_use_tool', tool_name='Bash', tool_use_id=tool_id,
             input=dict(command='echo fixture')))
        emit(type='result', subtype='success', session_id=session, result='background finished',
             origin=dict(kind='task-notification'), uuid=str(uuid4()))
        reply = json.loads(next(sys.stdin))['response']
        assert reply['request_id'] == request_id and reply['response']['toolUseID'] == tool_id
        assert not reply['response'].get('interrupt')
        answer = 'cli-' + reply['response']['behavior']
    result = dict(type='result', subtype='success', session_id=session, result=answer, uuid=str(uuid4()),
                  user_message_uuid=packet['uuid'])
    if prompt == 'merged':
        # A CLI result may cover a previously settled message AND a new one.
        result['user_message_uuids'] = [previous, result.pop('user_message_uuid')]
    previous = packet['uuid']
    emit(**result)
    if prompt in ('rewrapped', 'merged'):
        emit(**dict(result, uuid=str(uuid4())))
    if prompt == 'repeat-result':
        emit(**result)
        emit(type='result', subtype='success', session_id=session, result='idle notification',
             origin=dict(kind='task-notification'), uuid=str(uuid4()))
    emit(type='command_lifecycle', state='completed', command_uuid=packet['uuid'], session_id=session)
    emit(type='keep_alive')
    if prompt == 'idle-control':
        # No lifecycle, init or task notification announces this request.
        emit(type='control_request', request_id=str(uuid4()), request=dict(
             subtype='can_use_tool', tool_name='Bash', tool_use_id=str(uuid4()),
             input=dict(command='echo stale')))
        emit(type='result', subtype='success', session_id=session, result='idle finished',
             origin=dict(kind='task-notification'), uuid=str(uuid4()))
    if prompt == 'background':
        # A complete idle response. Only its terminal result names the origin.
        emit(type='system', subtype='task_notification', session_id=session,
             status='completed', task_id='t-1')
        emit(type='system', subtype='init', session_id=session, cwd=os.getcwd(),
             tools=tools, permissionMode=mode)
        emit(type='stream_event', session_id=session, event=dict(
             type='message_start', message=dict(id='idle')))
        emit(type='stream_event', session_id=session, event=dict(type='content_block_delta',
             index=0, delta=dict(type='text_delta', text='background output')))
        emit(type='assistant', session_id=session,
             message=dict(id='idle', content=[dict(type='text', text='background output')]))
        emit(type='result', subtype='success', session_id=session, result='background output',
             uuid=str(uuid4()), origin=dict(kind='task-notification'))
"""


class LiveSession(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / '项目 fixture'
        self.project.mkdir(mode=0o700)
        data = self.root / 'data'
        data.mkdir(mode=0o700)
        self.bridge = engine.One(data, sys.executable, None, model=engine.CLI)
        self.env = {k:os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
        self.env.update(HOME=str(self.root), USERPROFILE=str(self.root), CLAUDE_CONFIG_DIR=str(self.root))
        self.enterContext(patch.object(engine, 'cli_env', side_effect=lambda *a: self.env.copy()))
        self.enterContext(patch.object(engine, '_real_root', return_value=self.project))
        self.enterContext(patch.object(winproc, 'cli_version', return_value='2.1.278'))
        self.enterContext(patch.object(winproc, 'claude_command', side_effect=lambda binary:
            [binary, '-I', '-S', '-X', 'utf8', '-c', CLI]))
        self.spawn = self.enterContext(patch.object(winproc, 'spawn', wraps=winproc.spawn))
        self.addCleanup(self.bridge.close)
        self.a = self.task('a')

    def task(self, name):
        state = self.bridge.states[name] = engine.State(self.bridge, str(self.project))
        state.origin, state.pin = self.project, engine._identity(self.project)
        return state

    def run_turn(self, prompt, *, state=None, approve=None, followup=None, real_card=False, **flags):
        state = state or self.a
        turn = engine.Turn(self.bridge, state, uuid4().hex, prompt, True)
        turn.desktop_proof = True
        for key, value in flags.items():
            setattr(turn, key, value)
        until = time.monotonic() + 8
        def check():
            if time.monotonic() > until:
                self.fail('fixture CLI stalled')
        turn.check = check
        out = []
        turn.emit = out.append
        def decide(*_):
            if followup:
                self.assertIn('已排队', turn.job.additions.offer(followup, sequential=True))
            return approve
        if not real_card:
            turn.approval = Mock(side_effect=decide)
        job = turn.job = engine.Native(turn, engine._scope(state, self.bridge))
        job.run(prompt)
        if real_card:
            self.assertIsNone(turn.pending)
            self.assertIsNone(job.waiting_on)
            self.assertFalse(job.open_controls)
        elif approve is None:
            turn.approval.assert_not_called()
        else:
            turn.approval.assert_called_once()
        self.assertTrue(state.receipt['ok'])
        return job.proc, ''.join(out)

    def test_tasks_in_same_directory_have_independent_persistent_processes(self):
        b = self.task('b')
        proc, text = self.run_turn('第一条')
        self.assertEqual(text, '1:第一条')
        first = self.a.session
        other, text = self.run_turn('other', state=b)
        self.assertEqual(text, '1:other')
        self.assertIsNot(other, proc)
        self.assertNotEqual(first, b.session)
        self.assertEqual(self.run_turn('原样 / text'), (proc, '2:原样 / text'))
        self.assertEqual(self.run_turn('second', state=b), (other, '2:second'))
        self.assertEqual(self.a.session, first)
        self.assertEqual(self.spawn.call_count, 2)
        self.bridge.close()
        for child in (proc, other):
            self.assertEqual(child.wait(timeout=5), 0)
            self.assertTrue(child.stdin.closed)

    def test_reuse_never_carries_over_an_approval_or_refusal(self):
        state = self.task('fixture')
        proc, answer = self.run_turn('approve', state=state, approve=False)
        self.assertTrue(answer.endswith('cli-deny'), answer)
        for allow in (True, False):
            same, answer = self.run_turn('approve', state=state, approve=allow)
            self.assertIs(same, proc)
            self.assertTrue(answer.endswith('cli-allow' if allow else 'cli-deny'), answer)
        self.assertEqual(self.run_turn('continue', state=state), (proc, '4:continue'))

    def test_queued_turn_completes_before_next_independent_message(self):
        proc, _ = self.run_turn('first')
        same, answer = self.run_turn('approve', approve=False, followup='queued')
        self.assertIs(same, proc)
        self.assertIn('cli-deny', answer)
        self.assertTrue(answer.endswith('3:queued'), answer)
        self.assertEqual(self.run_turn('next'), (proc, '4:next'))

    def test_withdrawn_request_cannot_authorize_a_future_turn(self):
        proc, _ = self.run_turn('first')
        for prompt in ('withdraw', 'close-by-result'):
            same, text = self.run_turn(prompt, real_card=True)
            self.assertIs(same, proc)
            self.assertTrue(text.endswith('cli-continued'), text)
            same, text = self.run_turn('approve', approve=True)
            self.assertIs(same, proc)
            self.assertTrue(text.endswith('cli-allow'), text)

    def test_cli_owns_clear_and_subsequent_session(self):
        state = self.task('fixture')
        proc, _ = self.run_turn('first', state=state)
        old = state.session
        same, text = self.run_turn('/clear', state=state)
        self.assertIs(same, proc)
        self.assertEqual(text, engine._RESET_DONE)
        self.assertNotEqual(state.session, old)
        after = state.session
        self.assertEqual(self.run_turn('next', state=state), (proc, '3:next'))
        self.assertEqual(state.session, after)

    def test_duplicate_result_and_background_notice_do_not_answer_next_turn(self):
        state = self.task('fixture')
        proc, text = self.run_turn('repeat-result', state=state)
        self.assertEqual(text, '1:repeat-result')
        self.assertEqual(self.run_turn('second', state=state), (proc, '2:second'))
        self.assertEqual(self.run_turn('third', state=state), (proc, '3:third'))

    def test_idle_background_stream_does_not_become_new_answer(self):
        finished = threading.Event()
        put = engine._CliChannel.put
        def observe(channel, event):
            put(channel, event)
            if event and event.get('result') == 'background output':
                finished.set()
        state = self.task('fixture')
        finished.clear()
        with patch.object(engine._CliChannel, 'put', observe):
            proc, text = self.run_turn('background', state=state)
            self.assertEqual(text, '1:background')
            self.assertTrue(finished.wait(timeout=5))
        notes = []
        self.assertEqual(self.run_turn('second', state=state, progress=notes.append), (proc, '2:second'))
        self.assertEqual(self.run_turn('third', state=state, progress=notes.append), (proc, '3:third'))
        self.assertEqual(''.join(notes).count('background output'), 1)

    def test_new_envelope_does_not_replay_a_settled_user_message(self):
        proc, text = self.run_turn('rewrapped')
        self.assertEqual(text, '1:rewrapped')
        self.assertEqual(self.run_turn('second'), (proc, '2:second'))
        self.assertEqual(self.run_turn('third'), (proc, '3:third'))

    def test_merged_result_with_one_new_user_message_is_returned_once(self):
        proc, _ = self.run_turn('first')
        self.assertEqual(self.run_turn('merged'), (proc, '2:merged'))
        self.assertEqual(self.run_turn('third'), (proc, '3:third'))

    def test_idle_result_retires_only_its_own_approval(self):
        # Establish that the reader saw the background result *before* the
        # next user turn. An outstanding CLI request would still be valid.
        finished = threading.Event()
        classify = engine._CliChannel._classify
        def observe(channel, event):
            frame = classify(channel, event)
            if event.get('type') == 'result' and event.get('result') == 'idle finished':
                finished.set()
            return frame
        state = self.task('fixture')
        finished.clear()
        with patch.object(engine._CliChannel, '_classify', observe):
            proc, text = self.run_turn('idle-control', state=state)
            self.assertEqual(text, '1:idle-control')
            self.assertTrue(finished.wait(timeout=5))
        self.assertEqual(self.run_turn('second', state=state), (proc, '2:second'))
        same, text = self.run_turn('approve', state=state, approve=True)
        self.assertIs(same, proc)
        self.assertTrue(text.endswith('cli-allow'), text)

    def test_restarts_on_session_change(self):
        proc, _ = self.run_turn('first')
        self.a.session = selected = str(uuid4())
        fresh, text = self.run_turn('selected')
        self.assertEqual(text, '1:selected')
        self.assertEqual(self.a.session, selected)
        self.assertIsNot(fresh, proc)
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertIn(selected, self.spawn.call_args.args[0])

    def test_new_launch_environment_does_not_reuse_old_profile(self):
        proc, _ = self.run_turn('first')
        self.env['ANTHROPIC_BASE_URL'] = 'http://127.0.0.1:1'
        fresh, text = self.run_turn('second')
        self.assertIsNot(fresh, proc)
        self.assertEqual(text, '1:second')
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertEqual(self.run_turn('third'), (fresh, '2:third'))

    def test_changed_settings_start_a_new_process_but_permission_rules_do_not(self):
        proc, _ = self.run_turn('first')
        sid = self.a.session
        folder = self.project / '.claude'
        folder.mkdir()
        # The CLI itself writes this after 「不再询问」, and applies it at once.
        local = folder / 'settings.local.json'
        local.write_text('{"permissions":{"allow":["Bash(npm run *)"]}}', encoding='utf-8')
        self.assertEqual(self.run_turn('second')[0], proc)
        # It keeps its model until it is started again.
        (folder / 'settings.json').write_text('{"model":"opus"}', encoding='utf-8')
        fresh, text = self.run_turn('third')
        self.assertIsNot(fresh, proc)
        self.assertEqual(text, '1:third')
        self.assertEqual(self.a.session, sid)
        self.assertEqual(self.run_turn('fourth'), (fresh, '2:fourth'))

    def test_idle_exit_and_mid_turn_exit_resume_without_replay(self):
        proc, _ = self.run_turn('first')
        sid = self.a.session
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=5), 0)
        resumed, text = self.run_turn('second')
        self.assertIsNot(resumed, proc)
        self.assertEqual(text, '1:second')
        self.assertEqual(self.a.session, sid)
        argv = self.spawn.call_args.args[0]
        self.assertEqual(argv[argv.index('--resume')+1], sid)
        with self.assertRaisesRegex(engine.Blocked, '退出'):
            self.run_turn('exit-before-result')
        self.assertEqual(self.spawn.call_count, 2)
        self.assertFalse(self.a.receipt['ok'])
        fresh, text = self.run_turn('third')
        self.assertIsNot(fresh, resumed)
        self.assertEqual(text, '1:third')
        self.assertEqual(self.a.session, sid)
        self.assertEqual(self.spawn.call_count, 3)
        self.assertEqual(self.run_turn('fourth'), (fresh, '2:fourth'))

    def test_lost_stream_on_reused_channel_is_resumed_without_replay(self):
        for prompt in ('truncated-result', 'non-object'):
            with self.subTest(prompt=prompt):
                state = self.task(prompt)
                self.run_turn('first', state=state)
                sid, count = state.session, self.spawn.call_count
                with self.assertRaisesRegex(engine.Blocked, '数据格式异常'):
                    self.run_turn(prompt, state=state)
                self.assertEqual(self.spawn.call_count, count)
                self.assertEqual(self.run_turn('next', state=state)[1], '1:next')
                self.assertEqual(state.session, sid)

    def test_eof_during_reset_keeps_the_previous_session(self):
        self.run_turn('first')
        old = self.a.session
        with self.assertRaisesRegex(engine.Blocked, '退出'):
            self.run_turn('exit-during-reset')
        self.assertEqual(self.a.session, old)
        self.assertEqual(self.run_turn('next')[1], '1:next')
        self.assertEqual(self.a.session, old)

    def test_cold_start_continues_the_saved_session(self):
        old = str(uuid4())
        record = dict(cli=old, pin=None)
        self.a = self.bridge.states['a'] = engine.State(self.bridge, None)
        self.a.restore(self.bridge, record)
        proc, text = self.run_turn('new input')
        self.assertEqual(text, '1:new input')
        self.assertEqual(self.a.session, old)
        self.assertEqual(self.run_turn('next'), (proc, '2:next'))

    def test_a_side_question_uses_the_idle_process_and_leaves_no_turn(self):
        self.enterContext(patch.object(sys.modules[__name__], 'CLI', CLI.replace("        kind = packet['request']['subtype']\n", """        kind = packet['request']['subtype']
        if kind == 'side_question':
            answer = dict(response='旁答 ' + packet['request']['question'], synthetic=False)
            emit(type='control_response', response=dict(subtype='success', request_id=packet['request_id'], response=answer))
            continue
""")))
        ask = lambda text: engine.btw_action(turn, text)
        turn = engine.Turn(self.bridge, self.a, uuid4().hex, '', True)
        turn.desktop_proof = True
        proc, _ = self.run_turn('first')
        receipt = self.a.receipt
        self.assertEqual(ask('还剩什么？'), '旁答 还剩什么？')
        self.assertIs(self.a.receipt, receipt)
        self.assertEqual(self.run_turn('second'), (proc, '2:second'))
        self.assertIn('写下问题', ask('  '))
        # Without a process one is started, and the next message continues in it.
        proc.stdin.close()
        proc.wait(timeout=5)
        self.assertEqual(ask('在吗'), '旁答 在吗')
        self.assertEqual(self.spawn.call_count, 2)
        fresh, text = self.run_turn('third')
        self.assertEqual((text, self.spawn.call_count), ('1:third', 2))
        # A question beside a running turn has its own connection.
        self.a.current = turn
        turn.job = Mock(channel=self.bridge.live_sessions[self.a], session=self.a.session)
        turn.job.send = lambda frame: fresh.stdin.write((engine.json.dumps(frame)+'\n').encode()) and fresh.stdin.flush()
        with patch.object(engine, '_real_desktop', return_value=True):
            self.assertEqual(engine._btw_beside(self.bridge, 'a', 'r1', None, self.a, '进度？'), '旁答 进度？')
            self.assertIn('已处理', engine._btw_beside(self.bridge, 'a', 'r1', None, self.a, '进度？'))
            # Stopping the task also ends the wait for an answer.
            turn.job.send = lambda frame: turn.cancel.set()
            with self.assertRaisesRegex(engine.Blocked, '任务已停止'):
                engine._btw_beside(self.bridge, 'a', 'r3', None, self.a, '进度？')
            self.assertFalse(turn.job.channel.asides)
        with patch.object(engine, '_real_desktop', return_value=False), self.assertRaises(engine.Blocked):
            engine._btw_beside(self.bridge, 'a', 'r2', None, self.a, '进度？')
