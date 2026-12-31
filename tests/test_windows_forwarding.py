"""Public result delivery and replay protection using only private fixtures."""
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import engine
sys.path.pop(0)


class Forwarding(unittest.TestCase):
    def test_structured_provider_error_only_shows_public_message(self):
        event = dict(result='API Error: 429 {"error":{"message":"Quota exceeded"},"headers":{"X":"private"}}',
                     errors=[{"message":"Please retry","secret":"never"}, {"message":"api_key=never"}])
        text = engine._result_error(event)
        for original in ('API Error: 429', 'Quota exceeded', 'Please retry', '"headers"', 'api_key=never'):
            self.assertIn(original, text)

    def test_followup_preserves_paths_and_punctuation(self):
        lane = engine._Additions()
        lane.ready = True
        for text in ('/usr/bin/env 是什么', '// sample', 'x / y', 'CSS !important', '@types/node',
                     '/tmp 有什么用', '/3+1 的含义', '/custom:action  测试', '/context', '/add-dir other', '/permissions', '    /cc-clear',
                     '    /wb 停止任务', '　　全角缩进\r\n10\u00a0000 元', '请解释 `<attachment>` 和 `@//abc/foo`', '! pwd'):
            with self.subTest(text=text):
                self.assertIn('排队', lane.offer(text, True))
                self.assertEqual(engine._front_prompt(text), text)
                self.assertTrue(engine._late_text(text))
        for text in ('/clear', '/wb 停止任务', '/cc-clear', '/reset'):
            self.assertNotIn('排队', lane.offer(text, True))
            with self.assertRaises(engine.Blocked):
                engine._front_prompt(text)
            self.assertFalse(engine._late_text(text))

    def test_reply_and_feedback_preserve_unicode_spacing(self):
        for command, kind in (('回答', 'answer'), ('反馈', 'feedback')):
            turn = SimpleNamespace(waiting=lambda: True, reply_key='aabbccdd', reply_kind=kind)
            prefix = command+' aabbccdd '
            text = '　　保留缩进\r\n总计 10\u00a0000 元\u202f含税　'
            self.assertEqual(engine._note_for(turn, prefix+text).text, text)
            for char in ('\u202e', '\u200d', '\r', '\u2028'):
                self.assertEqual(engine._note_for(turn, prefix+'x'+char+'y').text, 'x'+char+'y')

    def test_unsupported_bridge_records_are_left_intact(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'state'
            with engine.AcceptanceStore(root) as store:
                bridge = engine.One(root, 'unused', None, model=engine.CLI)
                ledger = store.state(bridge, 'test', None).base / 'ledger.json'
                current = json.loads(ledger.read_bytes())
                for change in (dict(v=1), dict(v=True), dict(pending_fork=['x', None])):
                    with self.subTest(change=change):
                        original = json.dumps({**current, **change}).encode()
                        ledger.write_bytes(original)
                        with self.assertRaisesRegex(engine.Blocked, '请新建任务'):
                            store.state(bridge, 'test', None)
                        self.assertEqual(ledger.read_bytes(), original)

    def test_v2_replay_ledger_rolls_over_and_stop_is_still_available(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'state'
            with engine.AcceptanceStore(root) as store:
                b = engine.One(root, 'unused', None, model=engine.CLI)
                st = store.state(b, 'test', None)
                # A full unpaged ledger must retain replay protection after paging.
                ledger = st.base / 'ledger.json'
                obj = json.loads(ledger.read_bytes())
                first = ('old', 'user', '')
                ids = [engine.digest(json.dumps(first, separators=(',', ':')))]
                ids.extend(engine.digest(str(n)) for n in range(4095))
                obj['consumed'] = ids
                ledger.write_bytes(json.dumps(obj).encode())
                st = store.state(b, 'test', None)
                turn = engine.Turn(b, st, 'turn', 'fixture', True)
                turn.desktop_proof = False
                turn.thread = SimpleNamespace(is_alive=lambda: True)
                st.current = turn
                b.stop_message('test', 'stop', None, st)
                self.assertTrue(turn.cancel.is_set())
                reloaded = store.state(b, 'test', None)
                self.assertEqual(len(reloaded.seen), 4097)
                self.assertIn(first, reloaded.seen)
                self.assertIn(('stop', 'user', ''), reloaded.seen)
                with self.assertRaises(engine.Blocked):
                    reloaded.seen.add(first)
                self.assertLess(ledger.stat().st_size, 4096)
                page = next(reloaded.base.glob('consumed-*.json'))
                page.write_bytes(b'[]')
                with self.assertRaises(engine.Blocked):
                    store.state(b, 'test', None)

    def test_native_failure_is_reported_in_its_own_words(self):
        errors = ['429 rate limited', 'C:\\Users\\me\\file', '<think>text</think>', dict(code=7)]
        text = engine._result_error(dict(subtype='error_during_execution', result='Provider quota exceeded', errors=errors))
        self.assertIn('error_during_execution', text)
        for original in ('Provider quota exceeded', *errors[:3], '{"code": 7}'):
            self.assertEqual(text.count(original), 1, text)
        self.assertNotIn('None', engine._result_error(dict(subtype='error', result=None)))

    def test_approval_does_not_impose_next_step_or_cancel_fifo(self):
        j = engine.Native.__new__(engine.Native)
        j.b = SimpleNamespace()
        j.turn = engine.Turn(j.b, SimpleNamespace(), 'x', 'test', True)
        j.label, j.tools = 'fixture', {'Bash'}
        j.ids, j.seen = set(), set()
        j._bind(engine._CliChannel(Mock()))
        j.open_controls['r']=set()
        j.reply = Mock()
        j._accept = Mock(return_value=True)
        j.additions = engine._Additions()
        j.additions.ready = True
        j.additions.offer('独立问题', True)
        feedback = '请解释风险后再次申请原命令'
        def decline(*args):
            j.turn.feedback = feedback
            return None, None
        j._grant = decline
        j.control(dict(request_id='r', request=dict(subtype='can_use_tool', tool_name='Bash',
                       input=dict(command='fixture'), tool_use_id='u')))
        j.reply.assert_called_once_with('r', dict(behavior='deny', toolUseID='u',
                                                 interrupt=False, message=feedback))
        self.assertFalse(j.additions.finish_result(True, set(j.additions.awaiting)))
        self.assertTrue(j.additions.ready)
        self.assertEqual(len(j.additions.pending), 1)


class ToolPresentation(unittest.TestCase):
    def test_tool_boundary_separates_public_text_only_once(self):
        for before, after in [('先检查。','## 结果'),('先检查。\n','\n## 结果'),
                              ('先检查。\n\n','## 结果'),('先检查。','\n\n## 结果')]:
            for final_only in (False,True):
                with self.subTest(before=before,after=after,final_only=final_only):
                    text, notes = [], []
                    ev = engine.NativeEvents(SimpleNamespace(emit=text.append, progress=notes.append, check=lambda:None))
                    ev.feed(dict(type='assistant',message=dict(id='first',content=before)))
                    ev.feed(dict(type='assistant',message=dict(id='first',content=[
                        dict(type='tool_use',name='Bash',id='run')])))
                    ev.feed(dict(type='user',message=dict(content=[
                        dict(type='tool_result',tool_use_id='run',content='done')])))
                    if not final_only:
                        ev.feed(dict(type='stream_event',event=dict(type='message_start',message=dict(id='next'))))
                        for char in after:
                            ev.feed(dict(type='stream_event',event=dict(type='content_block_delta',
                                delta=dict(type='text_delta',text=char))))
                    text.append(ev.finish(after))
                    self.assertEqual(''.join(text),'先检查。\n\n## 结果')
                    self.assertIn('Bash',''.join(notes))

    def test_preamble_and_tool_in_one_snapshot(self):
        text = []
        ev = engine.NativeEvents(SimpleNamespace(emit=text.append, progress=lambda note:None, check=lambda:None))
        ev.feed(dict(type='assistant',message=dict(id='first',content=[
            dict(type='text',text='先检查。'),dict(type='tool_use',name='Bash',id='run')])))
        ev.feed(dict(type='user',message=dict(content=[dict(type='tool_result',tool_use_id='run',content='ok')])))
        ev.feed(dict(type='assistant',message=dict(id='next',content='## 结果')))
        text.append(ev.finish('## 结果'))
        self.assertEqual(''.join(text),'先检查。\n\n## 结果')

    def test_no_padding_for_tool_first_or_concurrent_progress(self):
        text = []
        ev = engine.NativeEvents(SimpleNamespace(emit=text.append, progress=lambda note:None, check=lambda:None))
        ev._use(dict(name='Bash',id='run'),False)
        ev._result(dict(tool_use_id='run',content='ok'))
        ev._text('一段')
        ev.feed(dict(type='task_progress',task_id='side-task'))
        ev._text('文字')
        self.assertEqual(''.join(text),'一段文字')

    def test_thinking_clock_ends_before_tool_and_restarts(self):
        for stop in ('content_block_stop','message_stop',None):
            with self.subTest(stop=stop), patch('select.select',return_value=([],[],[])), \
                    patch('time.monotonic',return_value=100.) as clock:
                out = engine.Output(Mock(wfile=io.BytesIO()),True)
                out.frame = Mock()
                ev = engine.NativeEvents(out)
                def stream(kind, **fields):
                    ev.feed(dict(type='stream_event',event=dict(type=kind,index=0,**fields)))
                stream('content_block_start',content_block=dict(type='thinking'))
                self.assertEqual(out.wait_started,100.)
                clock.return_value = 101.
                if stop:
                    stream(stop)
                    self.assertIsNone(out.wait_started)
                ev._use(dict(name='Bash',id='run'),False)
                clock.return_value = 163.
                ev.feed(dict(type='tool_progress',tool_use_id='run',elapsed_time_seconds=62))
                self.assertNotIn('等待 Claude Code 回复',str(out.frame.call_args_list))
                ev._result(dict(tool_use_id='run',content='ok'))
                stream('content_block_start',content_block=dict(type='redacted_thinking'))
                self.assertEqual(out.wait_started,163.)
                clock.return_value += 60
                out.check()
                self.assertIn('等待 Claude Code 回复 · 1 分钟',str(out.frame.call_args_list))

    def test_tool_output_is_shown_as_an_excerpt(self):
        path = r'C:\Users\sample\Desktop\report.txt'
        for name in ('Bash','Read','Edit','Grep','mcp__a__b'):
            self.assertIn(path, engine.NativeEvents._preview(name,'output '+path))
        preview = engine.NativeEvents._preview('Bash','head '+'x'*2000+' tail')
        self.assertLess(len(preview), 500)
        self.assertTrue('head' in preview and 'tail' in preview and '…' in preview)
        self.assertEqual(engine.NativeEvents._preview('AskUserQuestion','answer'),'')


class NativeWait(unittest.TestCase):
    def test_full_queue_preserves_order_and_cli_withdrawal(self):
        for end in ('control_cancel_request','result','eof'):
            with self.subTest(end=end):
                st=SimpleNamespace(io=threading.RLock(),origin=None)
                turn=engine.Turn(SimpleNamespace(),st,'rid','test',True)
                job=turn.job=engine.Native.__new__(engine.Native)
                job.turn,job.session=turn,None
                job.waiting_on='card'
                packets=[dict(type='tool_progress',tool_use_id='worker',elapsed_time_seconds=i)
                         for i in range(1050)]
                packets.insert(100,dict(type='assistant',message=dict(content='preserve order')))
                if end=='control_cancel_request':
                    packets.append(dict(type=end,request_id='card'))
                if end!='eof':
                    packets.append(dict(type='result',subtype='success',session_id='00000000-0000-4000-8000-000000000001',result='done'))
                wire=''.join(json.dumps(p)+'\n' for p in packets).encode()
                job._bind(engine._CliChannel(SimpleNamespace(stdout=io.BytesIO(wire))))
                job.channel.submitting('foreground',primary=True)
                job.open_controls['card']=set()
                def wait_for_reply():
                    try:turn.request('Claude 提问','test',[('A','one'),('B','two')])
                    except (engine._ControlEnded,engine.Cancelled):pass
                worker=turn.thread=threading.Thread(target=wait_for_reply,daemon=True)
                reader=job.reader
                worker.start()
                try:
                    self.assertEqual(turn.events.get(timeout=2)[0],'question')
                    reader.start()
                    worker.join(2)
                    self.assertFalse(worker.is_alive(),'a full inbox hid the CLI withdrawal')
                    self.assertIn('card',job.withdrawn)
                    self.assertIsNone(turn.pending)
                    self.assertFalse(turn.cancel.is_set())
                    self.assertFalse(turn.refused)
                    self.assertEqual([job.next(None) for _ in packets],packets)
                    reader.join(2)
                    self.assertFalse(reader.is_alive())
                    self.assertIsNone(job.inbox.get_nowait())
                finally:
                    job.channel.closing.set()
                    turn.cancel.set()
                    worker.join(2)
                    if reader.ident is not None:reader.join(2)
