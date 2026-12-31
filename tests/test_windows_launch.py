"""Exercise launch options and the permission handshake without starting an installed CLI."""
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from uuid import uuid4

APP = Path(__file__).resolve().parents[1] / 'windows/app'
sys.path.insert(0, str(APP))
import engine, winproc
sys.path.pop(0)


class Launch(unittest.TestCase):
    def launch(self, desktop=True, seen=None):
        state = SimpleNamespace(base=APP, origin=APP, session=None, pending_fork=None)
        turn = SimpleNamespace(st=state, rid='fixture', check=lambda: None, desktop_proof=desktop,
                               resume_thinking=lambda: None, end_thinking=lambda: None,
                               cancel=threading.Event(), refused=False,
                               bridge=SimpleNamespace(claude='claude.exe', model=engine.CLI, port=None, guard=threading.Lock()))
        turn.show_request = lambda text: turn.emit(text)
        with patch.object(winproc, 'cli_version', return_value='2.1.278'), \
                patch.object(engine, 'cli_env', return_value={}) as environment, \
                patch.object(engine, '_scope', return_value=APP), \
                patch.object(winproc, 'spawn') as spawn, \
                patch.object(engine.threading.Thread, 'start'):
            job = engine.Native(turn, APP)
        if seen is not None:
            seen.extend(environment.call_args_list)
        job.argv = spawn.call_args.args[0]
        job.env = spawn.call_args.kwargs['env']
        return job

    def handshake(self, job, init=None):
        job.rpc = Mock(return_value={'pid':123} if init is None else init)
        job.handshake()
        job.rpc.assert_called_once_with('initialize', sdkMcpServers=[])

    def play(self, job, *events):
        # Feed prepared events for one input. Like the CLI, name that input
        # on the terminal result.
        pending = iter(events)
        def following(*_):
            event = next(pending)
            return dict(event, user_message_uuid=job.prompt_uuid) if event['type'] == 'result' else event
        job.rpc = Mock(return_value={'commands':[]})
        job.send, job.stop, job.close = Mock(), Mock(), Mock()
        job.next = Mock(side_effect=following)

    def event(self, job, **changes):
        item = dict(type='system', subtype='init', session_id=str(uuid4()), cwd=str(APP),
                    tools=sorted(job.tools), mcp_servers=[], claude_code_version='2.1.278',
                    permissionMode='default')
        item.update(changes)
        return item

    def test_only_a_verified_task_inherits_the_environment(self):
        for desktop in (True, False):
            with self.subTest(desktop=desktop):
                calls = []
                self.launch(desktop=desktop, seen=calls)
                self.assertEqual(calls[0].args[1:], (desktop,))

    def test_native_permissions_are_not_overridden_or_queried(self):
        for mode in ('default','acceptEdits','plan','auto','dontAsk','bypassPermissions','a-future-mode'):
            with self.subTest(mode=mode):
                job = self.launch()
                self.assertNotIn('--permission-prompts',job.argv)
                self.assertNotIn('--permission-mode',job.argv)
                self.assertNotIn('--settings',job.argv)
                self.handshake(job, {'pid':123, 'current_permission_mode':mode})
                job.initialize(self.event(job,permissionMode=mode))
                self.assertTrue(job.st.session)

    def test_an_unverified_client_still_asks_when_the_user_normally_skips_permissions(self):
        job = self.launch(desktop=False)
        job.rpc = Mock(side_effect=[{'pid':123, 'current_permission_mode':'bypassPermissions'}, {'mode':'default'}])
        job.handshake()
        self.assertEqual(job.rpc.call_args_list[1:], [call('set_permission_mode', mode='default')])
        with self.assertRaises(engine.Blocked):
            job.initialize(self.event(job, permissionMode='bypassPermissions'))
        job.initialize(self.event(job))
        self.assertTrue(job.st.session)

    def test_shortcut_availability_is_decided_by_cli(self):
        for commands in (None, {}, [], [dict(name='other')]):
            with self.subTest(commands=commands):
                job = self.launch()
                job.st.inventory = dict(slash_commands=['brief'])
                job.rpc = Mock(return_value={'commands':commands})
                job.send = Mock()
                job.stop = Mock()
                job.close = Mock()
                job.next = Mock(side_effect=engine.Cancelled())
                with patch.object(engine,'_scope',return_value=APP), self.assertRaises(engine.Cancelled):
                    job.run('/brief')
                self.assertEqual(job.send.call_args.args[0]['message']['content'],'/brief')
                job.close.assert_called_once()

    def permission(self, choice, name='Bash', **fields):
        """Relay one request of Claude Code and return the reply it receives."""
        job = self.launch()
        job.initialize(self.event(job))
        turn = job.turn = engine.Turn(job.turn.bridge, job.st, 'fixture', 'prompt', True)
        turn.desktop_proof, turn.emit, job.send = True, Mock(), Mock()
        turn.request = Mock(side_effect=lambda title, detail, options: choice([label for label, _ in options]))
        request = dict(subtype='can_use_tool', tool_name=name, tool_use_id='tool', input=dict(command='npm run build'))
        with patch.object(engine, '_scope', return_value=APP):
            job.control(dict(request_id='id', request=dict(request, **fields)))
        return job.send.call_args.args[0]['response'], turn

    def test_whatever_claude_code_asks_is_shown_and_answered_by_the_user(self):
        bash = dict(command='export API_KEY=abc && curl -u a:b https://x', dangerouslyDisableSandbox=True, run_in_background=True)
        for name, data in (('Read', dict(file_path='/etc/hosts')), ('Write', dict(file_path='/elsewhere/.env', content='A=1')),
                           ('Edit', dict(file_path='../x', old_string='a', new_string='b')), ('Bash', bash),
                           ('mcp__a__b', dict(token='abc')), ('LaterTool', {})):
            for choice, behavior in ((engine.YES, 'allow'), (engine.NO, 'deny')):
                with self.subTest(name=name, behavior=behavior):
                    reply, turn = self.permission(lambda labels: choice, name, input=data)
                    self.assertEqual(reply['response']['behavior'], behavior)
                    if behavior == 'allow':
                        self.assertEqual(reply['response']['updatedInput'], data)
                    self.assertNotIn('updatedPermissions', reply['response'])
                    turn.request.assert_called_once()
                    for value in data.values():
                        if isinstance(value, str):self.assertIn(value, turn.emit.call_args.args[0])

    def test_permission_suggestions_are_offered_and_returned_unchanged(self):
        rule = [dict(type='addRules', rules=[dict(toolName='Bash', ruleContent='npm run *')], behavior='allow', destination='localSettings')]
        always = lambda labels: next(label for label in labels if '不再询问' in label)
        reply, _ = self.permission(always, permission_suggestions=rule)
        self.assertEqual(reply['response']['updatedPermissions'], rule)
        reply, _ = self.permission(lambda labels: engine.YES, permission_suggestions=rule)
        self.assertNotIn('updatedPermissions', reply['response'])
        with self.assertRaises(StopIteration):
            self.permission(always, permission_suggestions=rule, suppress_always_allow_rule=True)

    def test_mcp_request_for_input_is_answered_in_the_types_of_its_schema(self):
        job = self.launch()
        job.initialize(self.event(job))
        turn = job.turn = SimpleNamespace(can_ask=True, show_request=Mock(), check=Mock(), waited=0)
        job.send = Mock()
        fields = dict(env=dict(type='string', enum=['dev', 'prod']), count=dict(type='integer'), ok=dict(type='boolean'), note=dict(type='string'))
        request = dict(subtype='elicitation', mcp_server_name='deploy', message='请填写', mode='form',
                       requested_schema=dict(type='object', properties=fields, required=['env']))
        def ask(answers, **changes):
            with patch.object(engine, '_nq_form', return_value=answers):
                job.control(dict(request_id=str(uuid4()), request=dict(request, **changes)))
            return job.send.call_args.args[0]['response']['response']
        self.assertEqual(ask([([1], ''), ([], '3'), ([0], ''), ([0], '')]),
                         dict(action='accept', content=dict(env='prod', count=3, ok=True)))
        self.assertEqual(ask([([1], ''), ([1], ''), ([0], ''), ([0], '')])['action'], 'decline')
        self.assertEqual(ask(None)['action'], 'cancel')
        for picked, action in (('继续', 'accept'), ('拒绝', 'decline'), (None, 'cancel')):
            turn.request = Mock(return_value=picked)
            self.assertEqual(ask(None, mode='url', url='https://example.org')['action'], action)

    def test_invalid_session_is_never_bound(self):
        job = self.launch(desktop=False)
        self.handshake(job)
        for change in ({'permissionMode': 'bypassPermissions'}, {'permissionMode': None}, {'tools': ['Unknown']},
                       {'mcp_servers': [{'name': 'extra', 'status': 'connected'}]}):
            with self.subTest(change=change), self.assertRaises(engine.Blocked):
                job.initialize(self.event(job, **change))
            self.assertIsNone(job.st.session)

    def test_outdated_cli_stops_with_its_upgrade_hint(self):
        job = self.launch()
        hint = 'Claude Code 2.1.77 版本过旧，需要 2.1.278 或更高版本。'
        with patch.object(engine,'_scope',return_value=APP), patch.object(engine,'cli_env',return_value={}), \
                patch.object(winproc,'cli_version',side_effect=RuntimeError(hint)), \
                patch.object(winproc,'spawn') as spawn:
            with self.assertRaisesRegex(engine.Blocked,'2.1.77 版本过旧'):
                engine.Native(job.turn,APP)
            spawn.assert_not_called()

    def test_trusted_cli_needs_no_permission_overrides(self):
        job = self.launch()
        for flag in ('--safe-mode','--setting-sources','--strict-mcp-config','--no-chrome',
                     '--tools','--append-system-prompt','--dangerously-skip-permissions'):
            self.assertNotIn(flag,job.argv)
        for var in ('CLAUDE_CODE_DISABLE_BACKGROUND_TASKS','CLAUDE_CODE_DISABLE_AUTO_MEMORY',
                    'MAX_THINKING_TOKENS','CLAUDE_CODE_MAX_OUTPUT_TOKENS'):
            self.assertNotIn(var,job.env)
        self.assertNotIn('--settings', job.argv)
        self.assertEqual(job.argv[job.argv.index('--permission-prompt-tool') + 1], 'stdio')
        self.handshake(job, dict(pid=123, current_permission_mode='default'))

    def test_native_registration_and_late_tools_are_prompted(self):
        job=self.launch()
        self.assertFalse(job._accept('Workflow'))
        job.initialize(self.event(job,tools=['Workflow','mcp__db__list'],
                                  mcp_servers=[dict(name='db',status='connected'),dict(name='optional',status='failed')]))
        self.assertEqual(job.st.inventory['mcp'],['db','optional'])
        job.turn.emit=Mock()
        job.turn.approval=Mock(return_value=False)
        for name in ('Workflow','LateTool','mcp__db__list','mcp__another__late'):
            self.assertTrue(job._accept(name))
            with patch.object(engine,'_scope',return_value=APP):
                self.assertEqual(job._grant(name,{'example':'yes'},{}),(None,None))
        self.assertEqual(job.turn.approval.call_count,4)

    def test_an_unverified_client_only_gets_a_conversation(self):
        job=self.launch(desktop=False)
        for option in ('--safe-mode','--no-chrome','--strict-mcp-config'):self.assertIn(option,job.argv)
        self.assertEqual(job.argv[job.argv.index('--tools')+1],'AskUserQuestion')
        self.assertEqual(job.argv[job.argv.index('--setting-sources')+1],'user')
        self.assertFalse(job._accept('NewTool'))
        with self.assertRaises(engine.Blocked):
            job.initialize(self.event(job,tools=['Unknown']))
        with patch.object(engine,'_scope',return_value=APP), self.assertRaises(engine._ToolDenied):job._grant('Bash',{},{})

    def test_records_of_earlier_releases_keep_their_folder_and_session(self):
        pin,session=engine._identity(APP),str(uuid4())
        old=dict(native_trust=False,planning=False,extensions=True,config_ref={'binding':'x'},undo40=[session,session],
                 branch=dict(main=session,timeline=[],undo40=None),ts_known=True,timeline=[dict(i=1,n=2,p='a',pre='b',post='c',
                 before=[],after=[session,session],u=session,slim=False,replay=True,time=5)])
        for mode,row_pin in (('跟随 Claude Code',pin),('只读',pin),('仅对话',None),('未连接',None)):
            with self.subTest(mode=mode), patch.object(engine,'_real_root',return_value=APP):
                state=SimpleNamespace(meta=str(APP),origin=None,pin=None)
                engine.State.restore(state,None,dict(old,v=2,mode=mode,cli=session,pin=row_pin))
                self.assertEqual((state.session,state.origin,state.pin),(session,APP if row_pin else None,row_pin))
        with patch.object(engine,'_real_root',return_value=None), self.assertRaisesRegex(engine.Blocked,'原项目目录'):
            engine.State.restore(SimpleNamespace(meta=str(APP)),None,dict(old,cli=session,pin=pin))

    def test_changed_project_is_rejected_before_starting_native_hooks(self):
        job=self.launch()
        with patch.object(engine,'_scope',side_effect=engine.Blocked('已移动')), \
                patch.object(winproc,'cli_version',return_value='2.1.278'), \
                patch.object(engine,'cli_env',return_value={}), \
                patch.object(winproc,'spawn') as spawn:
            with self.assertRaisesRegex(engine.Blocked,'已移动'):
                engine.Native(job.turn,APP)
            spawn.assert_not_called()

    def test_dynamic_tool_list_still_requires_a_valid_protocol(self):
        job=self.launch()
        for names in ('Read', [None], [{}], ['New\nTool'], ['']):
            with self.subTest(names=names), self.assertRaises(engine.Blocked):
                job.initialize(self.event(job,tools=names))

    def test_native_init_io_error_keeps_session_but_security_error_still_blocks(self):
        job=self.launch()
        job.turn.emit=Mock()
        job.b.store=SimpleNamespace(save=Mock(side_effect=engine._SaveFailed('disk')))
        init=self.event(job)
        job.initialize(init)
        self.assertEqual(job.st.session,init['session_id'])
        self.assertIn('重启后请核对会话',job.turn.emit.call_args.args[0])
        job.b.store.save.side_effect=engine.Blocked('identity')
        with self.assertRaises(engine.Blocked):job.initialize(init)

    def test_unknown_command_keeps_cli_session_and_original_reply(self):
        for old in (str(uuid4()),None):
            with self.subTest(prior=bool(old)):
                job = self.launch()
                job.st.session = job.resume = old
                job.st.done = {'old': 1}
                job.turn.emit = Mock()
                sid = old or str(uuid4())
                self.play(job, self.event(job, session_id=sid),
                          dict(type='result',subtype='success',session_id=sid,result='Unknown command: /example'))
                with patch.object(engine,'_scope',return_value=APP):
                    job.run('/example')
                job.turn.emit.assert_called_once_with('Unknown command: /example')
                self.assertEqual(job.st.session,sid)
                self.assertEqual(job.st.done,{'old':1})

    def test_native_clear_requires_matching_reset_init_and_result(self):
        for case in ('success', 'fresh', 'native_trigger', 'wrong_old', 'bad_id', 'missing_reset', 'same_session',
                     'chat', 'plan', 'readonly', 'unverified',
                     'wrong_result', 'error', 'other_task', 'save_error'):
            with self.subTest(case=case):
                job = self.launch(desktop=case!='unverified')
                job.st.io = engine.threading.RLock()
                job.st.done = {'old': 1}
                job.turn.emit = Mock()
                old = None if case == 'fresh' else str(uuid4())
                job.st.session = job.resume = old
                sid = old if case=='same_session' else str(uuid4())
                reset = dict(type='conversation_reset', session_id=old or str(uuid4()),
                             new_conversation_id=str(uuid4()))
                init = self.event(job, session_id=sid)
                result = dict(type='result', subtype='success', session_id=sid, result='')
                if case == 'wrong_old':reset['session_id'] = str(uuid4())
                if case == 'bad_id':reset['new_conversation_id'] = 'invalid'
                if case == 'wrong_result':result['session_id'] = old
                if case == 'error':result['is_error'] = True
                if case == 'other_task':job.b.states = {'other':SimpleNamespace(session=sid)}
                if case == 'save_error':job.b.store = SimpleNamespace(save=Mock(side_effect=OSError))
                events = ([] if case == 'missing_reset' else [reset]) + [init, result]
                self.play(job, *events)
                with patch.object(engine,'_scope',return_value=APP):
                    if case in ('success','fresh','native_trigger','save_error','chat','plan','readonly'):
                        job.run({'native_trigger':'/example','chat':'/clear 记录','plan':'/new 名称','readonly':'/reset'}.get(case,'/clear'))
                        self.assertEqual(job.st.session,sid)
                        self.assertFalse(job.st.done)
                        self.assertTrue(job.st.receipt['ok'])
                        if case == 'save_error':
                            job.turn.emit.assert_called_with('Claude Code 已清空上下文。')
                            self.assertIn('重启后请核对会话',job.turn.emit.call_args_list[0].args[0])
                        else:job.turn.emit.assert_called_once_with('Claude Code 已清空上下文。')
                    else:
                        with self.assertRaises(engine.Blocked):
                            job.run('/clear')
                        self.assertEqual(job.st.session,old)
                        self.assertTrue(job.st.done)
                        job.turn.emit.assert_not_called()
