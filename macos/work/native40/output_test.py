"""In-memory checks for command output and exit status in the WorkBuddy bridge."""
from pathlib import Path
from types import SimpleNamespace
import io
import json
import threading
from unittest.mock import Mock, patch
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'native32'))
from engine_fixture import load_engine

module = load_engine()
NativeEvents = module.NativeEvents
Output = module.Output
COMMANDS = ('Bash', 'PowerShell')


class CommandOutput(unittest.TestCase):
    def result_text(self, tool, content, failed=True):
        text = []
        events = NativeEvents(SimpleNamespace(emit=text.append))
        events._use(dict(id='probe', name=tool), None)
        events._result(dict(tool_use_id='probe', content=content, is_error=failed))
        self.assertEqual(events.results, {'probe': not failed})
        return ''.join(text)

    def test_full_separator_lines(self):
        for name in COMMANDS:
            for sep in ('-', '='):
                for width in (32, 70, 256):
                    for newline in ('\n', '\r\n'):
                        with self.subTest(name=name, sep=sep, width=width, newline=newline):
                            raw = newline.join(('test_add ... ok', sep * width, 'Ran 1 test', 'OK'))
                            view = NativeEvents._preview(name, raw)
                            self.assertIn('test_add ... ok', view)
                            self.assertIn('Ran 1 test', view)
                            self.assertNotIn('已隐藏输出', view)

    def test_text_block_failure_summary(self):
        raw = '\r\n'.join(('Exit code 1', '=' * 70, 'FAIL: test_add',
                            '-' * 70, 'AssertionError: 3 != 11', '-' * 70,
                            'Ran 1 test', 'FAILED (failures=1)'))
        view = NativeEvents._preview('Bash', [dict(type='text', text=raw)])
        for phrase in ('AssertionError: 3 != 11', 'Ran 1 test', 'FAILED (failures=1)'):
            self.assertIn(phrase, view)

    def test_exit_code_range_and_line_endings(self):
        for name in COMMANDS:
            for code in (1, 9, 10, 127, 255):
                for suffix in ('', '\nFAILED', '\r\nFAILED'):
                    with self.subTest(name=name, code=code, suffix=suffix):
                        text = self.result_text(name, 'Exit code ' + str(code) + suffix)
                        self.assertIn('退出码 ' + str(code), text)
                        self.assertIn('未完成', text)

    def test_exit_code_is_shown_with_the_original_output(self):
        for name in COMMANDS:
            raw = 'Exit code 17\r\n' + '-' * 40 + '\r\n/home/fixture/hidden.log'
            text = self.result_text(name, raw)
            self.assertIn('退出码 17', text)
            self.assertIn('/home/fixture/hidden.log', text)

    def test_malformed_exit_code_ignored(self):
        for line in ('Exit code 0', 'Exit code 01', 'Exit code 256', 'Exit code 1234',
                     'Exit code -1', 'Exit code +2', 'Exit code ２', 'Exit code 1x',
                     'exit code 1', 'Exit code  1', ' Exit code 1', 'Exit code 1 '):
            with self.subTest(line=line):
                self.assertNotIn('退出码', self.result_text('Bash', line + '\nfailed'))

    def test_only_failed_commands_with_exact_first_line(self):
        for name in COMMANDS:
            self.assertNotIn('退出码', self.result_text(name, 'Exit code 3\nOK', failed=False))
            for prefix in ('\n', 'prefix\n', 'test\r\n', 'unexpected '):
                self.assertNotIn('退出码', self.result_text(name, prefix + 'Exit code 3\nfailed'))
        for name in ('Grep', 'Glob', 'Read', 'Write', 'mcp__demo__run'):
            self.assertNotIn('退出码', self.result_text(name, 'Exit code 3\nfailed'))

    def test_result_is_not_repeated_or_overwritten(self):
        out = []
        events = NativeEvents(SimpleNamespace(emit=out.append))
        events._use(dict(id='a', name='Bash'), None)
        for tid, code in (('unknown', 99), ('a', 23), ('a', 55)):
            events._result(dict(tool_use_id=tid, is_error=True, content='Exit code ' + str(code)))
        text = ''.join(out)
        self.assertEqual(text.count('退出码'), 1)
        self.assertIn('退出码 23', text)
        self.assertEqual(events.results, {'a': False})


class ToolPresentation(unittest.TestCase):
    def test_tool_boundary_separates_public_text_only_once(self):
        for before, after in [('先检查。','## 结果'),('先检查。\n','\n## 结果'),
                              ('先检查。\n\n','## 结果'),('先检查。','\n\n## 结果')]:
            for final_only in (False,True):
                with self.subTest(before=before,after=after,final_only=final_only):
                    text, notes = [], []
                    ev = NativeEvents(SimpleNamespace(emit=text.append, progress=notes.append, check=lambda:None))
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
        ev = NativeEvents(SimpleNamespace(emit=text.append, progress=lambda note:None, check=lambda:None))
        ev.feed(dict(type='assistant',message=dict(id='first',content=[
            dict(type='text',text='先检查。'),dict(type='tool_use',name='Bash',id='run')])))
        ev.feed(dict(type='user',message=dict(content=[dict(type='tool_result',tool_use_id='run',content='ok')])))
        ev.feed(dict(type='assistant',message=dict(id='next',content='## 结果')))
        text.append(ev.finish('## 结果'))
        self.assertEqual(''.join(text),'先检查。\n\n## 结果')

    def test_no_padding_for_tool_first_or_concurrent_progress(self):
        text = []
        ev = NativeEvents(SimpleNamespace(emit=text.append, progress=lambda note:None, check=lambda:None))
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
                out = Output(Mock(wfile=io.BytesIO()),True)
                out.frame = Mock()
                ev = NativeEvents(out)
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

class NativeWait(unittest.TestCase):
    def test_full_queue_preserves_order_and_cli_withdrawal(self):
        for end in ('control_cancel_request','result','eof'):
            with self.subTest(end=end):
                st=SimpleNamespace(io=threading.RLock(),origin=None)
                turn=module.Turn(SimpleNamespace(),st,'rid','test',True)
                job=turn.job=module.Native.__new__(module.Native)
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
                job._bind(module._CliChannel(SimpleNamespace(stdout=io.BytesIO(wire))))
                job.channel.submitting('foreground',primary=True)
                job.open_controls['card']=set()
                def wait_for_reply():
                    try:turn.request('Claude 提问','test',[('A','one'),('B','two')])
                    except (module._ControlEnded,module.Cancelled):pass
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

if __name__ == '__main__':
    unittest.main(verbosity=2)
