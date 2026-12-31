"""Replay recorded CLI events through a child, the real reader and the native driver."""
import ast
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

import test_windows_live_session as live
from windows_cli_smoke import AFTER_DENIAL, ANSWER2, SECOND, WRITE_CASE

ROOT = Path(__file__).resolve().parents[1]

# Supply the new process identity and cwd, preserving the native ordering and
# packet shapes. This peer never opens a real CLI or executes a recorded tool.
PEER = r"""
import json, os, sys
from pathlib import Path
events = iter(json.loads(line) for line in Path(sys.argv[1]).read_text(encoding='utf-8').splitlines())
def emit(event):
    print(json.dumps(event), flush=True)
def read():
    return json.loads(next(sys.stdin))
init = read()
assert init['request']['subtype'] == 'initialize'
emit(dict(type='control_response', response=dict(subtype='success', request_id=init['request_id'],
          response=dict(pid=os.getpid()))))
for line in sys.stdin:
    user = json.loads(line)
    assert user['type'] == 'user'
    for e in events:
        if e['type'] == 'system':
            e['cwd'] = os.getcwd()
        if e.get('state') in ('queued', 'started'):
            e['command_uuid'] = user['uuid']
        if e.get('isReplay'):
            e['uuid'] = user['uuid']
        if 'user_message_uuid' in e:
            e['user_message_uuid'] = user['uuid']
            e['user_message_uuids'] = [user['uuid']]
        emit(e)
        if e['type'] == 'control_request':
            answer = read()['response']
            assert answer['request_id'] == e['request_id']
            reply = answer['response']
            assert reply['behavior'] == 'deny' and reply['interrupt'] is False
            assert reply['toolUseID'] == e['request']['tool_use_id']
        if e['type'] == 'result':
            break
"""


class RecordedCLI(unittest.TestCase):
    setUp = live.LiveSession.setUp
    task = live.LiveSession.task
    run_turn = live.LiveSession.run_turn

    def test_native_history_approval_and_reset(self):
        path = ROOT/'tests/fixtures/claude-2.1.278.ndjson'
        self.enterContext(patch.object(live.winproc, 'claude_command',
                side_effect=lambda exe:[exe, '-I', '-S', '-X', 'utf8', '-c', PEER, str(path)]))
        st = self.a
        proc, first = self.run_turn(SECOND, state=st)
        self.assertEqual(first, ANSWER2)
        old = st.session
        second, answer = self.run_turn(WRITE_CASE, state=st, approve=False)
        self.assertIs(second, proc)
        self.assertEqual(answer.count(AFTER_DENIAL), 1)
        self.assertFalse((self.project/'fixture.txt').exists())
        same, reset = self.run_turn('/clear', state=st)
        self.assertIs(same, proc)
        self.assertEqual(reset, live.engine._RESET_DONE)
        self.assertNotEqual(st.session, old)
        self.assertEqual(self.run_turn(SECOND, state=st), (proc, ANSWER2))
        self.assertEqual(self.spawn.call_count, 1)


class EmbeddedSources(unittest.TestCase):
    def test_engines_ship_identical_shared_modules(self):
        runpy.run_path(str(ROOT/'tools/sync_core.py'))['sync']()

    def test_platform_engines_do_not_duplicate_shared_implementations(self):
        core = runpy.run_path(str(ROOT/'tools/sync_core.py'))

        def platform_functions(path):
            source = core['BLOCK'].sub('', path.read_text(encoding='utf-8'))
            tree = ast.parse(source, filename=str(path))
            funcs = {node.name: ast.dump(node) for node in tree.body
                     if isinstance(node, ast.FunctionDef)}
            for cls in tree.body:
                if isinstance(cls, ast.ClassDef):
                    funcs.update({f'{cls.name}.{node.name}': ast.dump(node)
                                  for node in cls.body if isinstance(node, ast.FunctionDef)})
            return funcs

        win, mac = map(platform_functions, core['ENGINES'])
        duplicates = sorted(name for name in win.keys() & mac.keys() if win[name] == mac[name])
        self.assertEqual(duplicates, [], 'Move identical implementations into shared/')

    def test_fixtures_only_contain_anonymized_local_protocol_fields(self):
        for path in (ROOT/'tests/fixtures').glob('claude-*.ndjson'):
            text = path.read_text(encoding='utf-8')
            for value in ('/Users/', 'PROJECT_DIR', 'ANTHROPIC_', 'sk-', 'apiKey', 'cwd', 'thinking'):
                self.assertNotIn(value, text)
            rows = [json.loads(line) for line in text.splitlines()]
            self.assertEqual(sum(e['type']=='result' for e in rows),4)
            self.assertEqual(sum(e['type']=='control_request' for e in rows),1)
