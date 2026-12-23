"""Exercise the 2.1.77 permission protocol without starting an installed CLI."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

APP = Path(__file__).resolve().parents[1] / 'windows/app'
sys.path.insert(0, str(APP))
import engine, winproc
sys.path.pop(0)


class CLICompatibility(unittest.TestCase):
    def launch(self, version='2.1.77', planning=False):
        state = SimpleNamespace(base=APP, origin=APP, mode='跟随 Claude Code', planning=planning,
                                session=None, legacy_sessions=[])
        turn = SimpleNamespace(st=state, rid='fixture', check=lambda: None,
                               bridge=SimpleNamespace(claude='claude.exe', model=engine.CLI, port=None))
        with patch.object(winproc, 'cli_version', return_value=version), \
                patch.object(engine, 'cli_env', return_value={}), \
                patch.object(winproc, 'spawn') as spawn, \
                patch.object(engine.threading.Thread, 'start'):
            job = engine.Native(turn, APP, None)
        job.argv = spawn.call_args.args[0]
        return job

    def handshake(self, job, init=None):
        job.rpc = Mock(return_value={'pid':123} if init is None else init)
        job.handshake()
        job.rpc.assert_called_once_with('initialize', sdkMcpServers=[])

    def event(self, job, **changes):
        item = dict(type='system', subtype='init', session_id=str(uuid4()), cwd=str(APP),
                    tools=sorted(job.tools), mcp_servers=[], claude_code_version='2.1.77',
                    permissionMode='plan' if job.st.planning else 'default')
        item.update(changes)
        return item

    def test_legacy_options_and_verified_session(self):
        for planning in (False, True):
            with self.subTest(planning=planning):
                job = self.launch(planning=planning)
                argv = job.argv
                for flag in ('--safe-mode', '--restricted', '--permission-prompts'):
                    self.assertNotIn(flag, argv)
                self.assertIn('--strict-mcp-config', argv)
                self.assertEqual(argv[argv.index('--permission-prompt-tool') + 1], 'stdio')
                if planning:
                    self.assertEqual(argv[argv.index('--permission-mode') + 1], 'plan')
                else:
                    self.assertNotIn('--permission-mode', argv)
                settings = json.loads(argv[argv.index('--settings') + 1])
                self.assertEqual(settings, {'disableAllHooks':True})
                self.assertIn('Read', job.tools)
                self.assertEqual('Write' in job.tools, not planning)
                self.assertNotIn('Agent', job.tools)
                self.handshake(job)
                event = self.event(job)
                job.initialize(event)
                self.assertEqual(job.st.legacy_sessions, [event['session_id']])
                self.assertEqual(job.st.session, event['session_id'])

    def test_native_permissions_are_not_overridden_or_queried(self):
        for version in ('2.1.77','2.1.278'):
            for mode in ('default','acceptEdits','plan','auto','dontAsk'):
                with self.subTest(version=version, mode=mode):
                    job = self.launch(version)
                    self.assertNotIn('--permission-prompts',job.argv)
                    self.assertNotIn('--permission-mode',job.argv)
                    self.assertNotIn('permissions',job.settings)
                    self.handshake(job, {'pid':123, 'current_permission_mode':mode})
                    job.initialize(self.event(job,claude_code_version=version,permissionMode=mode))
                    self.assertTrue(job.st.session)

    def test_explicit_plan_is_read_only_and_incompatible_mode_stops(self):
        for version in ('2.1.77','2.1.278'):
            job = self.launch(version,planning=True)
            self.assertFalse({'Write','Edit','Bash'} & job.tools)
            with self.assertRaises(engine.Blocked):
                self.handshake(job, {'pid':123,'current_permission_mode':'acceptEdits'})
            with self.assertRaises(engine.Blocked):
                job.initialize(self.event(job,permissionMode='default'))

    def test_older_project_grant_cannot_enable_automatic_writes(self):
        state = self.launch().st
        state.mode = '未连接'
        state.origin = None
        engine.State.restore(state, None, dict(v=2,mode='逐次审批',cli=str(uuid4())))
        self.assertEqual(state.mode,'未连接')
        self.assertIsNone(state.origin)
        self.assertIsNone(state.session)

    def test_native_read_request_is_never_auto_approved(self):
        job = self.launch()
        job.turn.desktop_proof = True
        job.turn.emit = Mock()
        job.turn.approval = Mock(return_value=False)
        with patch.object(engine, '_scope', return_value=APP), patch.object(engine,'_target_stamp'):
            self.assertIsNone(job._grant('Read',{'file_path':'sample.txt'}))
        job.turn.approval.assert_called_once()
        self.assertEqual(job.turn.approval.call_args.args[0],'读取审批')

    def test_invalid_session_never_updates_legacy_history(self):
        job = self.launch()
        self.handshake(job)
        for change in ({'permissionMode': 'bypassPermissions'}, {'permissionMode': None}, {'claude_code_version': '2.1.78'},
                       {'claude_code_version': None}, {'tools': ['Agent']},
                       {'mcp_servers': [{'name': 'extra', 'status': 'connected'}]}):
            with self.subTest(change=change), self.assertRaises(engine.Blocked):
                job.initialize(self.event(job, **change))
            self.assertEqual(job.st.legacy_sessions, [])
            self.assertIsNone(job.st.session)

    def test_modern_cli_needs_no_permission_overrides(self):
        for version in ('2.1.76', '2.1.78', '2.1.278'):
            with self.subTest(version=version):
                job = self.launch(version)
                self.assertIn('--safe-mode', job.argv)
                self.assertNotIn('--settings', job.argv)
                self.assertEqual(job.argv[job.argv.index('--permission-prompt-tool') + 1], 'stdio')
                self.handshake(job, dict(pid=123, current_permission_mode='default'))
