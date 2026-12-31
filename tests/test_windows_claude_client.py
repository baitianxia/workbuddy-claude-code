"""Behaviour a daily Claude client needs: tools, ordinary code, exact answers and thinking."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import engine, winproc
sys.path.pop(0)


class ToolEnvironment(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.system = self.root / 'Windows'
        self.bash = self.root / 'Git/bin/bash.exe'
        self.node, self.late = self.root / 'nodejs', self.root / 'Python313'
        self.enterContext(patch.object(winproc, 'WINDOWS', True))
        self.enterContext(patch.object(winproc, 'binary', return_value=str(self.bash)))
        self.published = self.enterContext(patch.object(winproc, '_installed_path', return_value=str(self.late)))
        self.user = dict(SystemRoot=str(self.system), USERPROFILE=str(self.root), CLAUDE_CONFIG_DIR=str(self.root),
                         PATH=';'.join(map(str, (self.node, self.system/'System32', self.node))),
                         ProgramFiles='C:\\Program Files', PROCESSOR_ARCHITECTURE='AMD64', MY_PRIVATE_KEY='unrelated')

    def launch(self, follow=False, **extra):
        with patch.dict(os.environ, {**self.user, **extra}, clear=True):
            return engine.cli_env(str(self.root), follow)

    def test_trusted_project_receives_the_users_own_environment(self):
        profile = str(self.root/'profile')
        user = dict(JAVA_HOME='C:\\Java', GITHUB_TOKEN='fixture', AWS_ACCESS_KEY_ID='fixture', TEMP='C:\\Temp', DATABASE_URL='fixture',
                    USERPROFILE=profile, HTTPS_PROXY='http://proxy:1', CLAUDE_CODE_MAX_OUTPUT_TOKENS='9')
        del self.user['CLAUDE_CONFIG_DIR']
        launcher = dict(WB_PY='py', WB_ENTRY='install.py', NoDefaultCurrentDirectoryInExePath='1', CLAUDECODE='1',
                        CLAUDE_CODE_SESSION_ID='outer', CLAUDE_CODE_ENTRYPOINT='cli', __PYVENV_LAUNCHER__='python.exe')
        env = self.launch(True, **user, **launcher)
        self.assertEqual({key: env.get(key) for key in user}, user)
        self.assertEqual(env['MY_PRIVATE_KEY'], 'unrelated')
        self.assertFalse(set(launcher) & set(env))
        # Nothing is invented for the user either. A HOME of our own would hide
        # .gitconfig, and naming the default profile hides user MCP servers.
        added = set(env) - set(self.user) - set(user)
        self.assertEqual(added, {'CLAUDE_CODE_GIT_BASH_PATH'})
        self.assertEqual(self.launch(True, CLAUDE_CONFIG_DIR=str(self.root))['CLAUDE_CONFIG_DIR'], str(self.root))

    def test_trusted_project_keeps_the_order_of_the_users_path(self):
        share = '\\\\server\\tools'
        env = self.launch(True, PATH=';'.join(('C:\\First', share, str(self.system/'System32'))))
        self.assertEqual(env['PATH'].split(';'), ['C:\\First', share, str(self.system/'System32'), str(self.late)])
        with patch.object(winproc, 'binary', side_effect=RuntimeError('missing')):
            self.assertNotIn('CLAUDE_CODE_GIT_BASH_PATH', self.launch(True))

    def test_chat_without_a_project_still_finds_the_users_login(self):
        del self.user['CLAUDE_CONFIG_DIR']
        env = self.launch(USERPROFILE=str(self.root/'me'), JAVA_HOME='C:\\Java')
        self.assertEqual((env['HOME'], env['USERPROFILE']), (str(self.root/'me'),)*2)
        self.assertFalse({'JAVA_HOME', 'MY_PRIVATE_KEY', 'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_PROJECT_DIR_NAME'} & set(env))

    def test_user_tools_follow_the_system_and_git_folders(self):
        folders = self.launch()['PATH'].split(';')
        self.assertEqual(folders[0], str(self.system/'System32'))
        self.assertIn(str(self.bash.parent), folders)
        # Includes a program installed after the bridge process was started.
        self.assertEqual(folders[-2:], [str(self.node), str(self.late)])
        self.assertEqual(len(folders), len(set(folders)))

    def test_relative_network_and_empty_entries_are_dropped(self):
        folders = self.launch(PATH=';'.join(('.', 'tools', '', '../bin', str(self.root/'a/../b'), str(self.node))))['PATH'].split(';')
        self.assertEqual(folders[-2:], [str(self.node), str(self.late)])
        self.assertTrue(all(Path(p).is_absolute() and '..' not in Path(p).parts for p in folders))

    def test_system_locations_pass_without_the_rest_of_the_environment(self):
        env = self.launch()
        self.assertEqual((env['ProgramFiles'], env['PROCESSOR_ARCHITECTURE']), ('C:\\Program Files', 'AMD64'))
        self.assertNotIn('MY_PRIVATE_KEY', env)

    def test_isolated_probe_does_not_receive_user_tools(self):
        with patch.dict(os.environ, self.user, clear=True):
            self.assertNotIn(str(self.node), winproc.environment(str(self.root), cli=True)['PATH'])


class ApprovalView(unittest.TestCase):
    """The preview shows what Claude Code asked for. Nothing is hidden or refused."""
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / 'project'
        self.root.mkdir(mode=0o700)

    def view(self, name, **data):
        return engine.approval_view(self.root, name, data)

    def test_edits_and_commands_are_shown_as_written(self):
        path = self.root / 'auth.txt'
        for line in ("password = 'synthetic123'", '-----BEGIN PRIVATE KEY-----', 'mysql://local:sample@localhost/db',
                     '<dbPassword>value</dbPassword>', 'Authorization: Bearer synthetic'):
            path.write_text(line + '\nold = 1\n', encoding='utf-8')
            with self.subTest(line=line):
                view, _ = self.view('Edit', file_path='auth.txt', old_string='old = 1', new_string='old = 2')
                self.assertIn(line, view)
                self.assertIn('+old = 2', view)
                self.assertIn('export X="' + line + '"', self.view('Bash', command='export X="' + line + '"')[0])

    def test_a_target_the_bridge_cannot_read_still_reaches_the_user(self):
        # Another folder, a missing file, a directory, binary data or an
        # unusual argument only cost the diff, never the request.
        (self.root / 'binary').write_bytes(b'\0\xff')
        for path in (str(self.root.parent / 'other.txt'), 'missing.txt', str(self.root), 'binary', '.env', '../x', 'a\x00b'):
            with self.subTest(path=path):
                view, _ = self.view('Edit', file_path=path, old_string='needle-1', new_string='needle-2')
                self.assertIn('needle-2', view)
        self.assertIn('exotic', self.view('mcp__a__b', nested=dict(exotic=[1, None]))[0])

    def test_a_long_preview_is_marked_as_shortened(self):
        for size in (3 * engine._AV_MAX_ARG, 3 * engine._AV_MAX_SHOWN):
            view, _ = self.view('Write', file_path='new.txt', content='head\n' + 'n' * size + '\ntail')
            self.assertEqual('省略' in view, size > engine._AV_MAX_SHOWN)
            self.assertIn('head\n', view)
            self.assertIn('\ntail', view)


class Suggestions(unittest.TestCase):
    """「不再询问」 is Claude Code's own offer, named on the button and returned unchanged."""
    rule = dict(type='addRules', rules=[dict(toolName='Bash', ruleContent='npm run *')], behavior='allow', destination='localSettings')
    mode = dict(type='setMode', mode='acceptEdits', destination='session')
    folder = dict(type='addDirectories', directories=['/data'], destination='session')

    def choose(self, pick, always):
        turn = SimpleNamespace(st=SimpleNamespace(origin=None, mode='未连接'), feedback=None, cards=[])
        def request(title, detail, options):
            turn.cards.append([label for label, _ in options])
            return pick(turn.cards[-1])
        turn.request = request
        return engine._tool_approval(turn, '命令审批', 'Bash', always), turn

    def test_the_offer_is_named_and_returned_unchanged(self):
        for update, text in ((self.rule, '本项目 Bash(npm run *)'), (self.mode, '本会话 自动接受修改'), (self.folder, '本会话 目录 /data')):
            result, turn = self.choose(lambda labels: next(x for x in labels if '不再询问' in x), [update])
            self.assertEqual(result, [update])
            self.assertIn(text, turn.cards[0][2])
            self.assertLessEqual(len(turn.cards[0]), 4)
        result, _ = self.choose(lambda labels: engine.YES, [self.rule])
        self.assertIs(result, True)
        self.assertIs(self.choose(lambda labels: engine.NO, [self.rule])[0], False)

    def test_without_an_offer_nothing_is_invented(self):
        _, turn = self.choose(lambda labels: engine.YES, [])
        self.assertFalse(any('不再询问' in label for label in turn.cards[0]))
        long = dict(self.rule, rules=[dict(toolName='Bash', ruleContent='x' * 300)])
        self.assertEqual(self.choose(lambda labels: engine._ALWAYS_ABOVE, [long])[0], [long])


class Conversation(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        bridge = engine.One(self.root, 'unused', None, model=engine.CLI)
        self.addCleanup(bridge.close)
        self.turn = engine.Turn(bridge, engine.State(bridge, None), 'r', 'hi', True)
        self.turn.desktop_proof = True
        self.turn.pending_tool_failures = None
        self.events = engine.NativeEvents(self.turn)

    def stream(self, kind, **fields):
        self.events.feed(dict(type='stream_event', event=dict(type=kind, **fields), uuid=uuid4().hex))

    def block(self, index, kind, *chunks, close=True):
        self.stream('content_block_start', index=index, content_block=dict(type=kind, text='', thinking='', data='PRIVATE'))
        for text in chunks:
            self.stream('content_block_delta', index=index, delta=dict(type='text_delta', text=text) if kind == 'text'
                        else dict(type='thinking_delta', thinking=text))
        if kind == 'thinking':
            self.stream('content_block_delta', index=index, delta=dict(type='signature_delta', signature='PRIVATE'))
        if close:
            self.stream('content_block_stop', index=index)

    def rows(self):
        rows = []
        while not self.turn.events.empty():
            rows.append(self.turn.events.get_nowait())
        return rows

    def answer(self, model, text, *, partial=True, size=3):
        message = dict(id=uuid4().hex, model=model)
        if partial:
            self.stream('message_start', message=message)
            self.block(0, 'text', *(text[i:i+size] for i in range(0, len(text), size)))
        self.events.feed(dict(type='assistant', message=dict(message, content=[dict(type='text', text=text)])))
        if partial:
            self.stream('message_stop')
        tail = self.events.finish(text)
        return ''.join(v for k, v in self.rows() if k == 'text') + tail

    def test_text_with_tags_is_delivered_exactly_once_for_every_model(self):
        samples = ('把推理放进 <thinking> 里，再输出答案。\n第一步\n第二步', '<analysis>\n模板\n</analysis>\n正文',
                   'Use <analysis>...</analysis> and <summary>.', 'a <think> b', '结尾 <thi')
        for model in ('claude-opus-5-5', 'qwen2.5:14b', None):
            for text in samples:
                for partial in (True, False):
                    with self.subTest(model=model, text=text, partial=partial):
                        self.events = engine.NativeEvents(self.turn)
                        self.assertEqual(self.answer(model, text, partial=partial), text)

    def test_thinking_reaches_only_the_live_collapsible_channel(self):
        self.stream('message_start', message=dict(id='m', model='claude-opus-5-5'))
        self.block(0, 'thinking', '先看', '配置')
        self.block(1, 'redacted_thinking', 'PRIVATE')
        self.block(2, 'text', '答案')
        rows = self.rows()
        self.assertEqual([v for k, v in rows if k == 'thought'], ['先看', '配置'])
        self.assertEqual(''.join(v for k, v in rows if k == 'text'), '答案')
        self.assertNotIn('PRIVATE', str(rows))

    def test_subagent_thinking_is_not_shown_as_the_main_reply(self):
        for event in (dict(type='content_block_start', index=0, content_block=dict(type='thinking', thinking='')),
                      dict(type='content_block_delta', index=0, delta=dict(type='thinking_delta', thinking='child'))):
            self.events.feed(dict(type='stream_event', event=event, parent_tool_use_id='task'))
        self.assertEqual(self.rows(), [])

    def test_thinking_is_never_buffered_for_a_later_pickup(self):
        self.turn.detached = True
        self.turn.thought('late')
        self.turn.detached = False
        self.turn.shown_tool = object()
        self.turn.thought('behind a card')
        self.assertEqual(self.rows(), [])
        self.turn.shown_tool = None
        self.turn.thought('live')
        self.turn.events.put(('text', '答案'))
        self.assertEqual(engine._pending_reply(self.turn.events), ('答案', ''))

    def test_each_thinking_block_is_a_paragraph_and_does_not_fill_the_answer(self):
        out = engine.Output(Mock(), True)
        frames = []
        out.frame = lambda delta, reason=None: frames.append(delta)
        for text in ('first', 'second'):
            out.thinking()
            for part in ('\n', text, ' step'):
                out.thought(part)
            out.end_thinking()
        out.emit('答案')
        folded = ''.join(f.get('reasoning_content', '') for f in frames)
        self.assertEqual(folded, 'Claude Code 正在思考…\n\nfirst step\n\nsecond step')
        self.assertEqual(out.parts, ['答案'])
        plain = engine.Output(Mock(), False)
        plain.thought('hidden')
        plain.h.wfile.write.assert_not_called()


if __name__ == '__main__':
    unittest.main()
