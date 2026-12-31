"""Exercise HTTP flush, process and store lifetime separately, without a live account."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_delivery as http
import test_windows_live_session as live

engine, winproc = live.engine, live.winproc


class Restart(unittest.TestCase):
    post = http.Delivery.post

    def setUp(self):
        # Keep the bundled DPAPI helper importable in a standalone Windows run.
        self.enterContext(patch.object(sys, 'path', [str(Path(engine.__file__).parent), *sys.path]))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(engine.Output, 'check', lambda out: None))
        self.verdict = self.enterContext(patch.object(
            engine.winorigin, 'desktop_request', return_value=(True, None, '')))
        env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
        env.update(HOME=str(self.root), USERPROFILE=str(self.root), CLAUDE_CONFIG_DIR=str(self.root))
        self.enterContext(patch.object(engine, 'cli_env', side_effect=lambda *a: env.copy()))
        self.enterContext(patch.object(winproc, 'cli_version', return_value='2.1.278'))
        self.enterContext(patch.object(winproc, 'claude_command', side_effect=lambda binary:
            [binary, '-I', '-S', '-X', 'utf8', '-c', live.CLI, '2.1.278']))
        self.spawn = self.enterContext(patch.object(winproc, 'spawn', wraps=winproc.spawn))
        self.one = None
        self.reopen()
        self.addCleanup(self.close)

    def close(self):
        if self.one:
            self.one.close()
            self.one.store.__exit__(None, None, None)
            self.one = None

    def reopen(self):
        self.close()
        self.one = engine.One(self.root, sys.executable, None, model=engine.CLI)
        store = self.one.store = engine.AcceptanceStore(self.root)
        store.__enter__()
        self.state = self.one.states['task'] = store.state(self.one, 'task', None)
        self.server = SimpleNamespace(one=self.one, key='fixture')

    def journal(self):
        scope = engine._delivery_scope(self.one, self.state)
        j = engine.DeliveryJournal(self.one.store, self.state, scope)
        j.note('sent')
        return j

    def test_entire_answer_survives_two_broken_connections_without_another_cli(self):
        rid = uuid4().hex
        self.post('transport-test', fail=b'[DONE]', rid=rid)
        self.assertEqual(self.spawn.call_count, 1)
        self.reopen()
        status = self.post('/wb 消息状态')
        for phrase in ('已写入 CLI', 'CLI 已确认接收', '已返回正文', 'CLI 已返回结果', '待接回'):
            self.assertIn(phrase, status)
        self.assertNotIn('transport-test', status)
        self.assertNotIn('transport-test', (self.state.base/'ledger.json').read_text())
        self.verdict.return_value = (False, None, '')
        self.assertNotIn('transport-test', self.post('/wb 接回任务'))
        self.verdict.return_value = (True, None, '')
        self.post('/wb 接回任务', fail=b'transport-test', stream=False)
        self.reopen()
        self.assertEqual(self.post('/wb 接回任务').count('1:transport-test'), 1)
        self.assertFalse(list(self.state.base.glob('output-*.wbp')))
        self.reopen()
        self.assertIn('没有待接回', self.post('/wb 接回任务'))
        self.assertIn('HTTP 已写完', self.post('/wb 消息状态'))
        self.assertIn('已处理', self.post('transport-test', rid=rid))
        self.assertEqual(self.spawn.call_count, 1)

    def test_flushed_normal_answer_is_not_a_pending_checkpoint(self):
        self.assertIn('1:hello', self.post('hello'))
        self.reopen()
        self.assertIn('没有待接回', self.post('/wb 接回任务'))
        self.assertIn('HTTP 已写完', self.post('/wb 消息状态'))
        self.assertFalse(list(self.state.base.glob('output-*.wbp')))

    def test_interrupted_output_does_not_resurrect_a_tool_or_private_data(self):
        j = self.journal()
        turn = SimpleNamespace(journal=j, check=lambda: None, emit=lambda text: None,
                               progress=lambda text: None)
        events = engine.NativeEvents(turn)
        events.feed(dict(type='assistant', message=dict(id='f', content=[
            dict(type='thinking', thinking='private-tag'),
            dict(type='text', text='partial answer'),
            dict(type='tool_use', name='Bash', id='x', input=dict(command='hidden-cmd'))])))
        self.reopen()
        result = self.post('/wb 接回任务')
        self.assertIn('partial answer', result)
        self.assertIn('未收到最终结果', result)
        for private in ('hidden-cmd', 'private-tag', 'tool_calls'):
            self.assertNotIn(private, result)
        self.spawn.assert_not_called()

    def test_an_old_acknowledgement_cannot_remove_a_later_revision(self):
        j = self.journal()
        j.public('public-first')
        first = dict(j.record)
        j.public(' and second')
        j.note('result')
        j.flushed(self.one.store, self.state, first)
        self.reopen()
        self.assertIn('public-first and second', self.post('/wb 接回任务'))
        self.spawn.assert_not_called()

    def test_chunks_order_and_cross_session_isolation(self):
        first = self.journal()
        first.public('hello-' + '汉' * 100000)
        first.note('result')
        other = self.journal()
        other.public('later')
        other.note('result')
        self.state.session = str(uuid4())
        self.assertIn('没有待接回', self.post('/wb 接回任务'))
        self.state.session = None
        self.one.store.save(self.state)
        self.reopen()
        latest = self.post('/wb 接回任务')
        self.assertIn('later', latest)
        self.assertIn('还有更早的回复', latest)
        self.assertNotIn('汉', latest)
        self.assertEqual(self.post('/wb 接回任务').count('汉'), 100000)
        self.assertIn('没有待接回', self.post('/wb 接回任务'))

    def test_replies_nobody_asks_for_do_not_accumulate_on_disk(self):
        keep = engine.DeliveryJournal._keep
        self.assertIn('1:first', self.post('first'))
        for number in range(keep+4):
            j = self.journal()
            j.public(f'reply-{number}.')
            j.note('interrupted')
            for path in self.state.base.glob('*'+j.record['token']+'*'):
                os.utime(path, ns=(number*10**9, number*10**9))
        with patch.object(engine.DeliveryJournal, 'prune', side_effect=PermissionError('in use')):
            self.assertIn('2:hello', self.post('hello'))
        self.assertEqual(len(list(self.state.base.glob('pending-*.wbr'))), keep+4)
        self.assertNotIn('未能保存', self.post('/wb 消息状态'))
        self.assertIn('3:again', self.post('again'))
        # The turn which cleaned up counted as one of them and has been delivered.
        self.assertEqual(len(list(self.state.base.glob('pending-*.wbr'))), keep-1)
        self.assertEqual(len(list(self.state.base.glob('output-*.wbp'))), keep-1)
        for number in range(keep+3, 4, -1):
            self.assertIn(f'reply-{number}.', self.post('/wb 接回任务'))
        self.assertIn('没有待接回', self.post('/wb 接回任务'))

    def test_corruption_is_not_returned_or_executed(self):
        j = self.journal()
        j.public('legitimate')
        j.note('result')
        part, = self.state.base.glob('output-*.wbp')
        part.write_bytes(b'foreign-data')
        self.reopen()
        body = self.post('/wb 接回任务')
        self.assertIn('未能核实', body)
        self.assertNotIn('foreign-data', body)
        self.spawn.assert_not_called()

    def test_unavailable_optional_storage_does_not_decide_the_turn(self):
        with patch.object(engine.DeliveryJournal, '_write', side_effect=OSError('storage-private')):
            self.assertIn('1:normal', self.post('normal'))
        report = self.post('/wb 消息状态')
        self.assertIn('未能保存或读取', report)
        self.assertNotIn('storage-private', report)
        self.assertEqual(self.spawn.call_count, 1)

    def test_overlapping_http_pickups_cannot_read_or_advance_the_journal(self):
        for text in ('reply-b', 'reply-a'):  # The last one is read first.
            journal = self.journal()
            journal.public(text)
            journal.note('result')
        original = engine.API.output
        nested = []
        rid = uuid4().hex

        def delayed(handler, code, data, *args):
            if isinstance(data, bytes) and b'reply-a' in data:
                nested.append(self.post('/wb 接回任务', rid=rid))
                nested.append(self.post('/wb 接回任务'))
            return original(handler, code, data, *args)

        with patch.object(engine.API, 'output', delayed):
            self.post('/wb 接回任务', rid=rid, stream=False, fail=b'reply-a')
        self.assertEqual(len(nested), 2)
        self.assertNotIn('reply-', ''.join(nested))
        self.reopen()
        self.assertEqual(self.post('/wb 接回任务', rid=rid).count('reply-a'), 1)
        self.assertNotIn('reply-', self.post('/wb 接回任务', rid=rid))
        self.assertEqual(self.post('/wb 接回任务').count('reply-b'), 1)
        self.spawn.assert_not_called()

    def test_chat_binding_lookup_uses_the_same_project_value_as_the_ledger(self):
        self.assertIsNone(self.one.project)
        self.assertTrue(self.one.store.chat_bound('task', self.one.model))
        self.assertFalse(self.one.store.chat_bound('task', 'another-model'))
        self.assertFalse(self.one.store.chat_bound('another-task', self.one.model))

    def test_retry_by_original_pickup_id_never_claims_the_next_message(self):
        for text in ('reply-b', 'reply-a'):  # The last one is read first.
            j = self.journal()
            j.public(text)
            j.note('result')
        rid = uuid4().hex
        self.post('/wb 接回任务', fail=b'reply-a', rid=rid)
        self.reopen()
        self.assertIn('reply-a', self.post('/wb 接回任务', rid=rid))
        self.assertIn('已处理', self.post('/wb 接回任务', rid=rid))
        self.assertIn('reply-b', self.post('/wb 接回任务'))
        self.spawn.assert_not_called()

    def test_successful_flush_after_checkpoint_failure_clears_saved_body(self):
        j = self.journal()
        j.public('first')
        j.public('second')
        write = j._write
        def fault(store, path, data):
            if path.suffix == '.wbr':
                raise OSError('metadata failed')
            write(store, path, data)
        with patch.object(j, '_write', side_effect=fault):
            j.note('result')
        self.assertTrue(j.broken)
        engine._delivery_ack(None, j)
        self.assertFalse(list(self.state.base.glob('output-*.wbp')))
        self.reopen()
        self.assertIn('没有待接回', self.post('/wb 接回任务'))

    def test_interrupted_followup_does_not_inherit_success_from_an_earlier_result(self):
        job = SimpleNamespace(turn=SimpleNamespace(desktop_proof=True), b=self.one,
                              st=self.state, _receipt_success=True)
        engine._journal_start(job)
        j = job.turn.journal
        engine._journal_finish(job, 'cancelled')
        self.assertIn('interrupted', j.record['events'])
        self.assertNotIn('result', j.record['events'])

    def test_another_folder_cannot_relabel_an_existing_reply(self):
        job = SimpleNamespace(turn=SimpleNamespace(desktop_proof=True), b=self.one,
                              st=self.state, _receipt_success=True)
        engine._journal_start(job)
        job.turn.journal.public('bound to the original folder')
        self.state.origin, self.state.pin = self.root, engine._identity(self.root)
        engine._journal_finish(job, 'complete')
        with patch.object(engine, '_scope', return_value=self.root):
            self.assertIn('没有待接回', self.post('/wb 接回任务'))
        self.state.origin = self.state.pin = None
        self.assertIn('bound to the original folder', self.post('/wb 接回任务'))
        self.spawn.assert_not_called()

    def test_replaced_chat_directory_cannot_retrieve_old_reply(self):
        j = self.journal()
        j.public('original workspace')
        j.note('result')
        self.state.workspace.rename(self.state.base/'previous-chat')
        self.state.workspace.mkdir(mode=0o700)
        self.reopen()
        self.assertIn('没有待接回', self.post('/wb 接回任务'))
        self.spawn.assert_not_called()

    def test_abrupt_exit_after_new_session_init_and_again_during_pickup(self):
        # Bypass all service and file finalizers twice. The engine gets an
        # absent executable, so recovery cannot silently make a model call.
        self.close()
        child = r"""
import os, sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
sys.path.insert(0, sys.argv[1])
import engine
root = Path(sys.argv[2])
b = engine.One(root, str(root/'no-cli'), None, model=engine.CLI)
with engine.AcceptanceStore(root) as store:
    b.store = store
    st = store.state(b, 'task', None)
    if sys.argv[3] == 'write':
        turn = SimpleNamespace(desktop_proof=True)
        job = SimpleNamespace(turn=turn, b=b, st=st)
        engine._journal_start(job)
        st.session = str(uuid4())
        engine._save_native_session(job)
        engine._journal_event(job, dict(type='system', subtype='init'))
        turn.journal.public('committed fragment')
    else:
        out = engine.Output(None, True)
        reply, _ = engine._durable_pickup(b, st, True, ('first-pickup','user',''), out)
        assert 'committed fragment' in reply
    os._exit(0)
"""
        for phase in ('write', 'read'):
            subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', child,
                            str(Path(engine.__file__).parent), str(self.root), phase],
                           check=True, timeout=20)
        self.reopen()
        body = self.post('/wb 接回任务', rid='first-pickup')
        self.assertIn('未收到最终结果', body)
        self.assertIn('committed fragment', body)
        self.assertIn('没有待接回', self.post('/wb 接回任务'))
        self.spawn.assert_not_called()
