"""Session choices survive transport loss without authorizing a new launch."""
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_branches as branches
import test_windows_journal as journal

engine = branches.engine


class SessionChoices(unittest.TestCase):
    setUp = branches.Branches.setUp
    task = branches.Branches.task
    chat = branches.Branches.chat
    main = branches.Branches.main
    transcript = branches.Branches.transcript

    def reload(self):
        engine.close_live_sessions(self.bridge)
        self.a = self.bridge.states['task-a'] = self.store.state(self.bridge, 'task-a', self.a.meta)

    def test_a_lost_idle_process_is_resumed_by_the_next_message(self):
        self.chat('start')
        sid = self.a.session
        proc = self.bridge.live_sessions[self.a].proc
        proc.stdin.close()
        proc.wait(timeout=8)
        self.assertIn('计划模式', self.chat('/cc-plan'))
        with patch.object(engine, '_hist_sessions', return_value={sid: None}):
            self.assertIn('可以直接继续', self.chat('/cc-resume '+sid))
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.chat('next only'), 'next only')
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(self.a.session, sid)

    def test_plan_mode_keeps_the_process_and_the_session(self):
        self.chat('start')
        sid = self.a.session
        self.assertIn('计划模式', self.chat('/cc-plan'))
        with patch.object(engine.Native, 'rpc') as rpc:
            self.assertEqual(self.chat('next'), 'next')
            rpc.assert_called_once_with('set_permission_mode', mode='plan')
        self.assertEqual((self.spawn.call_count, self.a.session), (1, sid))

    def test_failed_fork_keeps_the_selection_for_the_next_message(self):
        self.assertIn('还没有', self.chat('/cc-branch'))
        source = self.main().stem
        self.assertIn('已从当前位置分支', self.chat('/cc-branch 试验  版本'))
        fork = [source, None, '试验 版本']
        self.assertIn('退出', self.chat('exit-before-init'))
        self.assertEqual((self.a.session, self.a.pending_fork), (source, fork))
        with patch.object(branches.winproc, 'cli_version', side_effect=OSError()):
            self.chat('version failure')
        self.reload()
        self.assertEqual((self.a.session, self.a.pending_fork), (source, fork))
        self.assertIn('所选位置分支', self.chat('/wb 桥接状态'))
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(self.chat('new input'), 'new input')
        argv = self.spawn.call_args.args[0]
        self.assertEqual(argv[argv.index('--resume')+1], source)
        self.assertIn('--fork-session', argv)
        self.assertIn('--name=试验 版本', argv)
        self.assertEqual(self.spawn.call_count, 3)
        self.assertNotEqual(self.a.session, source)
        self.assertIsNone(self.a.pending_fork)
        self.assertEqual(self.chat('keep going'), 'keep going')
        self.assertEqual(self.spawn.call_count, 3)
        # The original stays available, also instead of a copy not yet begun.
        self.assertIn('已切换到会话', self.chat('/cc-resume '+source))
        self.assertIn('已从当前位置分支', self.chat('/branch'))
        self.assertIn('已切换到会话', self.chat('/resume '+source))
        self.assertEqual((self.a.session, self.a.pending_fork), (source, None))

    def test_a_reset_replaces_a_branch_that_was_not_yet_begun(self):
        source = self.main().stem
        self.assertIn('已从当前位置分支', self.chat('/cc-branch 试验'))
        fork = [source, None, '试验']
        # Until Claude Code has reset it, the branch is still to come.
        with patch.object(branches.winproc, 'spawn', side_effect=OSError()):
            self.assertIn('未完成', self.chat('/cc-clear'))
        self.assertEqual((self.a.session, self.a.pending_fork), (source, fork))
        with patch.object(engine, '_native_reset', side_effect=engine.Blocked('重置未完成')):
            self.assertIn('重置未完成', self.chat('/cc-clear'))
        self.assertEqual((self.a.session, self.a.pending_fork), (source, fork))
        self.assertIn(engine._RESET_DONE, self.chat('/cc-clear'))
        fresh = self.a.session
        self.assertNotEqual(fresh, source)
        self.assertIn('--fork-session', self.spawn.call_args.args[0])
        self.reload()
        self.assertEqual((self.a.session, self.a.pending_fork), (fresh, None))

    def test_the_start_waits_for_the_hooks_of_the_user(self):
        limits, read = [], engine.Native.next
        def wait(job, limit=None):
            limits.append(limit)
            return read(job, limit)
        with patch.object(engine.Native, 'next', wait):
            self.assertEqual(self.chat('start'), 'start')
        self.assertEqual(set(limits), {None})


class DesktopBinding(unittest.TestCase):
    setUp = journal.Restart.setUp
    post = journal.Restart.post
    close = journal.Restart.close
    reopen = journal.Restart.reopen

    def test_idle_chat_does_not_downgrade_or_consume_input_on_lost_proof(self):
        self.assertIn('1:hello', self.post('hello'))
        sid = self.state.session
        channel = self.one.live_sessions[self.state]
        rid = uuid4().hex
        self.verdict.return_value = (False, None, '')
        self.assertIn('未核实', self.post('next', rid=rid))
        self.assertIs(self.one.live_sessions[self.state], channel)
        self.assertTrue(channel.alive())
        self.verdict.return_value = (True, None, '')
        self.assertIn('2:next', self.post('next', rid=rid))
        self.assertEqual(self.state.session, sid)
        self.assertEqual(self.spawn.call_count, 1)

    def test_lost_proof_cannot_manage_a_reloaded_chat(self):
        self.assertIn('1:hello', self.post('hello'))
        sid = self.state.session
        self.reopen()
        self.verdict.return_value = (False, None, '')
        for text in ('/cc-plan', '/cc-resume', '/cc-branch', 'next'):
            self.assertIn('未核实', self.post(text))
            self.assertEqual(self.state.session, sid)
            self.assertIsNone(self.state.next_mode)
        self.verdict.return_value = (True, None, '')
        self.assertEqual(self.spawn.call_count, 1)
        self.assertIn('1:next', self.post('next'))
        self.assertEqual(self.state.session, sid)

    def test_reset_requires_origin_before_launch_or_plan_change(self):
        self.verdict.return_value = (False, None, '')
        self.assertIn('1:hello', self.post('hello'))
        sid = self.state.session
        proc = self.one.live_sessions[self.state].proc
        for text in ('/clear', '/cc-clear', '/cc-reset', '/clear　arg',
                     '/clear\ufeffarg', '/cc-clear keep\nthis', '/new\u00a0name', '/clear\n/context', '/new\r\n/clear'):
            with self.subTest(text=text):
                self.assertIn('无法核实本次 WorkBuddy 请求', self.post(text))
                self.assertIsNone(self.state.next_mode)
                self.assertEqual(self.state.session, sid)
                self.assertIs(self.one.live_sessions[self.state].proc, proc)
        self.assertIn('2:next', self.post('next'))
        self.assertEqual(self.spawn.call_count, 1)

    def test_literal_reset_examples_are_not_rewritten(self):
        self.verdict.return_value = (False, None, '')
        for n, text in enumerate((' /clear', '/Clear', '/clear.txt', '/clear/foo',
                                  '/reset:arg', '/clear\x85args', '/new-test', '/clear?'), 1):
            with self.subTest(text=text):
                self.assertIn(f'{n}:'+text, self.post(text,stream=False))

    def test_verified_plan_can_forward_a_native_reset_once(self):
        self.post('hello')
        old = self.state.session
        with patch.object(engine.Native, '_switch_mode', autospec=True) as switch:
            self.assertIn(engine._RESET_DONE, self.post('/plan /clear'))
            switch.assert_called_once()
        self.assertEqual(self.state.next_mode, 'plan')
        self.state.next_mode = None
        self.assertNotEqual(self.state.session, old)
        self.assertIn('3:next', self.post('next'))

    def test_unverified_standalone_chat_is_still_usable(self):
        self.verdict.return_value = (False, None, '')
        self.assertIn('1:hello', self.post('hello'))
        self.assertIn('2:next', self.post('next'))
        self.assertEqual(self.spawn.call_count, 1)

    def test_ledger_rejects_malformed_source_constraint(self):
        path = self.state.base/'ledger.json'
        data = json.loads(path.read_bytes())
        data['desktop_bound'] = 'false'
        path.write_bytes(json.dumps(data).encode())
        with self.assertRaises(engine.Blocked):
            self.one.store.state(self.one, 'task', None)
        self.spawn.assert_not_called()
