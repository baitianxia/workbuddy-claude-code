"""Synthetic CLI error and subagent packets through the Windows stdio driver."""
import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_windows_live_session as live

engine = live.engine
ERROR = 'API Error: Content block is not a thinking block'

# Keep synthetic API errors separate from public assistant quotes. A child
# failure is followed by another tool and finally a result from the main CLI.
EVENTS = r"""
    if prompt=='/clear':
        emit(type='result',subtype='success',session_id=session,is_error=True,result='reset failed')
        continue
    if prompt.startswith('scenario-'):
        error = 'API Error: Content block is not a thinking block'
        for n, name in enumerate(('EnterPlanMode','Agent','Agent')):
            tid = 'tool-' + str(n)
            emit(type='assistant', session_id=session, message=dict(id='msg-'+tid,
                 content=[dict(type='tool_use', name=name, id=tid, input={})]))
            if n:
                emit(type='system', subtype='task_started', task_id=tid, session_id=session)
                emit(type='assistant', session_id=session, parent_tool_use_id=tid, error='unknown',
                     message=dict(model='<synthetic>', content=[dict(type='text',text='private child error')]))
                emit(type='system', subtype='task_notification', task_id=tid, status='failed',session_id=session)
            emit(type='user', session_id=session, message=dict(content=[
                 dict(type='tool_result',tool_use_id=tid,is_error=bool(n),content='')]))
        if prompt=='scenario-quote':
            emit(type='assistant',session_id=session,message=dict(id='quote',
                 content=[dict(type='text',text=error)]))
            emit(type='result',subtype='success',session_id=session,is_error=False,result=error)
            continue
        if prompt=='scenario-private':
            error = 'API Error: 400 ' + json.dumps(dict(error=dict(message='public failure'),
                                                         headers=dict(authorization='private-header')))
        if prompt!='scenario-result-only':
            fields=dict(is_api_error_message=True)
            pieces=[error]
            if prompt=='scenario-private':
                cut=error.index('authorization')+4
                pieces=[error[:cut],error[cut:]]
            emit(type='assistant',session_id=session, error='unknown',parent_tool_use_id=None,
                 message=dict(id='api',model='<synthetic>',role='assistant',
                 content=[dict(type='text',text=piece) for piece in pieces]),**fields)
        emit(type='result',subtype='success',session_id=session,is_error=True,result=error)
        continue
"""


class ProviderFailure(unittest.TestCase):
    task = live.LiveSession.task
    run_turn = live.LiveSession.run_turn

    def setUp(self):
        live.LiveSession.setUp(self)
        marker = "    answer = str(count) + ':' + prompt"
        self.enterContext(patch.object(live, 'CLI', live.CLI.replace(marker, EVENTS + marker)))

    def relay(self, scenario):
        st = self.task(uuid4().hex)
        turn = engine.Turn(self.bridge, st, uuid4().hex, 'scenario-' + scenario, True)
        turn.desktop_proof = True
        deadline = time.monotonic() + 8
        turn.check = lambda: self.assertLess(time.monotonic(), deadline, 'fixture CLI stalled')
        output = []
        turn.emit = output.append
        turn.progress = lambda text: None
        turn.job = engine.Native(turn, self.project)
        try:
            turn.job.run(turn.prompt)
        except engine.Blocked as exc:
            output.append(str(exc))
        self.assertTrue(turn.job.native_result_received)
        self.last_job = turn.job
        self.assertEqual((st.receipt['tools'], st.receipt['completed'], st.receipt['errors']), (3,1,2))
        text = ''.join(output)
        self.assertNotIn('private child error', text)
        return st.receipt['status'], text

    def test_final_result_owns_failure_not_two_agent_errors(self):
        status, text = self.relay('paired')
        self.assertEqual(status, 'failed')
        self.assertEqual(text.count(ERROR), 1, text)
        self.assertIn('Claude Code 本轮未完成（error）', text)
        self.assertNotIn('登录', text)
        job = self.last_job
        sid = job.st.session
        self.assertEqual(self.run_turn('next', state=job.st), (job.proc, '2:next'))
        self.assertEqual(job.st.session, sid)
        self.assertEqual(self.spawn.call_count,1)

    def test_a_failed_reset_must_not_reuse_the_unconfirmed_session(self):
        self.run_turn('first')
        original = self.a.session
        with self.assertRaisesRegex(engine.Blocked, 'reset failed'):
            self.run_turn('/clear')
        self.assertNotIn(self.a, self.bridge.live_sessions)
        self.assertEqual(self.a.session, original)
        self.assertEqual(self.a.receipt['status'], 'failed')

    def test_settings_change_after_failure_requires_a_fresh_process(self):
        self.relay('paired')
        job = self.last_job
        self.env['CLAUDE_CODE_DISABLE_THINKING'] = '1'
        proc, text = self.run_turn('next', state=job.st)
        self.assertIsNot(proc, job.proc)
        self.assertEqual(text, '1:next')
        self.assertEqual(job.st.session, job.session)

    def test_public_quote_after_failed_children_stays_successful(self):
        status, text = self.relay('quote')
        self.assertEqual(status, 'complete')
        self.assertIn(ERROR, text)
        self.assertNotIn('本轮未完成', text)

    def test_unpaired_failure_keeps_the_original_error(self):
        status, text = self.relay('result-only')
        self.assertEqual(status, 'failed')
        self.assertEqual(text.count(ERROR), 1)
        self.assertIn('Claude Code 本轮未完成（error）', text)

    def test_synthetic_assistant_and_result_show_the_original_error_once(self):
        status, text = self.relay('private')
        self.assertEqual(status, 'failed')
        self.assertIn('private-header', text)
        self.assertEqual(text.count('public failure'), 1)


class ThinkingEnvironment(unittest.TestCase):
    def test_user_thinking_options_are_passed_verbatim_or_omitted(self):
        root = Path(__file__).resolve().parent
        keys = ('CLAUDE_CODE_DISABLE_THINKING','CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING',
                'MAX_THINKING_TOKENS','CLAUDE_CODE_SUBAGENT_MODEL')
        choices = [{},dict(zip(keys, ('0','1','1024','fixture'))),{keys[0]:'1'},{keys[1]:'false'}]
        for values in choices:
            with self.subTest(values=values), patch.dict(os.environ, dict(values, CLAUDE_CONFIG_DIR=str(root),
                    CLAUDE_CODE_UNRELATED='private'), clear=True), patch.object(engine,'environment',return_value={}):
                child = engine.cli_env(root)
                self.assertEqual({k:child[k] for k in keys if k in child}, values)
                self.assertNotIn('CLAUDE_CODE_UNRELATED',child)
