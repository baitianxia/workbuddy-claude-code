"""In-memory checks for command output and exit status in the WorkBuddy bridge."""
from pathlib import Path
from types import SimpleNamespace
import runpy
import sys
import unittest

engine = Path(sys.argv.pop(1)).resolve(strict=True)
NativeEvents = runpy.run_path(str(engine))['NativeEvents']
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

    def test_non_separator_long_runs_remain_hidden(self):
        for value in ('-' * 257, '=' * 257, 'a' * 32, '-' * 45 + 'end', 'abc' + '=' * 40):
            with self.subTest(value=value):
                self.assertIn('已隐藏输出', NativeEvents._preview('Bash', 'test\n' + value + '\nOK'))

    def test_private_line_still_hides_the_whole_preview(self):
        for value in ('/home/fixture/test.py', 'password=hidden', 'Authorization: hidden',
                      'A' * 64, 'name@example.invalid', 'https://example.invalid'):
            with self.subTest(value=value):
                raw = '-' * 70 + '\r\n' + value + '\r\nRan 1 test'
                view = NativeEvents._preview('PowerShell', raw)
                self.assertIn('已隐藏输出', view)
                self.assertNotIn(value, view)
                self.assertNotIn('Ran 1 test', view)

    def test_size_and_tool_limits(self):
        raw = ('-' * 70 + '\n') * 116 + 'test summary'
        self.assertGreater(len(raw), 8192)
        self.assertIn('已隐藏输出', NativeEvents._preview('Bash', raw))
        for name in ('Read', 'Edit', 'Write', 'Agent', 'mcp__example__read'):
            self.assertEqual(NativeEvents._preview(name, 'result'), '')
        for name in ('Grep', 'Glob'):
            self.assertIn('已隐藏输出', NativeEvents._preview(name, '-' * 70 + '\nresult'))
        for value in ([dict(type='image')], [dict(type='text', text='a')] * 2, None):
            self.assertEqual(NativeEvents._preview('Bash', value), '')

    def test_exit_code_range_and_line_endings(self):
        for name in COMMANDS:
            for code in (1, 9, 10, 127, 255):
                for suffix in ('', '\nFAILED', '\r\nFAILED'):
                    with self.subTest(name=name, code=code, suffix=suffix):
                        text = self.result_text(name, 'Exit code ' + str(code) + suffix)
                        self.assertIn('退出码 ' + str(code), text)
                        self.assertIn('未完成', text)

    def test_exit_code_survives_redaction(self):
        for name in COMMANDS:
            raw = 'Exit code 17\r\n' + '-' * 40 + '\r\n/home/fixture/hidden.log'
            text = self.result_text(name, raw)
            self.assertIn('退出码 17', text)
            self.assertIn('已隐藏输出', text)
            self.assertNotIn('fixture', text)
            self.assertNotIn('hidden.log', text)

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


if __name__ == '__main__':
    unittest.main(verbosity=2)
