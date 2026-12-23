"""Exercise the 2.1.77 permission protocol without starting an installed CLI."""
from copy import deepcopy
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
        state = SimpleNamespace(base=APP, origin=APP, mode='逐次审批', planning=planning,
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

    def handshake(self, job, init=None, effective=None):
        if init is None:
            init = {'pid': 123}
        if effective is None:
            effective = deepcopy(job.settings)
        job.rpc = Mock(side_effect=[init, {'effective': effective}])
        job.handshake()
        self.assertEqual([call.args[0] for call in job.rpc.call_args_list],
                         ['initialize', 'get_settings'])
        hooks = job.rpc.call_args_list[0].kwargs['hooks']
        self.assertEqual(hooks['PreToolUse'][0]['hookCallbackIds'], ['wb-permissions'])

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
                self.assertEqual(argv[argv.index('--permission-mode') + 1],
                                 'plan' if planning else 'default')
                settings = json.loads(argv[argv.index('--settings') + 1])
                self.assertIs(settings['disableAllHooks'], True)
                self.assertEqual(set(settings['permissions']['ask']), job.tools)
                self.assertIn('Read', job.tools)
                self.assertEqual('Write' in job.tools, not planning)
                self.assertNotIn('Agent', job.tools)
                self.handshake(job)
                event = self.event(job)
                job.initialize(event)
                self.assertEqual(job.st.legacy_sessions, [event['session_id']])
                self.assertEqual(job.st.session, event['session_id'])

    def test_legacy_missing_or_overridden_tool_permissions(self):
        job = self.launch()
        for field, value in [('ask', []), ('ask', ['Read']), ('ask', 'Write'),
                             ('allow', ['Write']), ('allow', ['Bash(*)'])]:
            with self.subTest(field=field, value=value), self.assertRaises(engine.Blocked):
                effective = deepcopy(job.settings)
                effective['permissions'][field] = value
                self.handshake(job, effective=effective)
        with self.assertRaises(engine.Blocked):
            self.handshake(job, effective={'disableAllHooks': True})

    def test_legacy_every_enabled_tool_must_prompt_even_if_echoed_by_cli(self):
        job = self.launch()
        job.ask.remove('Write')
        with self.assertRaises(engine.Blocked):
            self.handshake(job)

    def test_legacy_hook_policy_must_be_acknowledged(self):
        job = self.launch()
        for value in (False, None, 1, 'true'):
            with self.subTest(value=value), self.assertRaises(engine.Blocked):
                effective = deepcopy(job.settings)
                if value is None:
                    del effective['disableAllHooks']
                else:
                    effective['disableAllHooks'] = value
                self.handshake(job, effective=effective)

    def test_legacy_conflicting_initialize_response_is_blocked(self):
        job = self.launch()
        for init in ({}, {'pid': 123, 'hooks_applied': False},
                     {'pid': 123, 'current_permission_mode': 'plan'},
                     {'pid': 123, 'current_permission_mode': 'bypassPermissions'}):
            with self.subTest(init=init), self.assertRaises(engine.Blocked):
                self.handshake(job, init)

    def test_invalid_session_never_updates_legacy_history(self):
        job = self.launch()
        self.handshake(job)
        for change in ({'permissionMode': 'manual'}, {'permissionMode': 'bypassPermissions'},
                       {'permissionMode': 'plan'}, {'claude_code_version': '2.1.78'},
                       {'claude_code_version': None}, {'tools': ['Agent']},
                       {'mcp_servers': [{'name': 'extra', 'status': 'connected'}]}):
            with self.subTest(change=change), self.assertRaises(engine.Blocked):
                job.initialize(self.event(job, **change))
            self.assertEqual(job.st.legacy_sessions, [])
            self.assertIsNone(job.st.session)

    def test_only_exact_legacy_version_may_omit_modern_proofs(self):
        for version in ('2.1.76', '2.1.78', '2.1.278'):
            with self.subTest(version=version):
                job = self.launch(version)
                self.assertIn('--safe-mode', job.argv)
                self.assertIn('--permission-prompts', job.argv)
                self.assertEqual(job.argv[job.argv.index('--permission-mode') + 1], 'manual')
                verified = dict(pid=123, hooks_applied=True, current_permission_mode='manual')
                for init in ({'pid': 123}, {'pid': 123, 'hooks_applied': True},
                             dict(verified, hooks_applied=False),
                             dict(verified, current_permission_mode='bypassPermissions')):
                    with self.subTest(init=init), self.assertRaises(engine.Blocked):
                        self.handshake(job, init)
                with self.assertRaises(engine.Blocked):
                    self.handshake(job, verified, dict(job.settings, disableAllHooks=True))
                self.handshake(job, verified)
