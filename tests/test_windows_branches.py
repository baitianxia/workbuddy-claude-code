"""Sessions, copies and folders of tasks, using real disposable stdio peers."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import engine, winproc
sys.path.pop(0)


# The two peers cannot complete sequentially. Each must see the marker written by
# the other running process before either may report its own PID and directory.
PEER = r"""
from pathlib import Path
import json, os, sys, time, uuid

def emit(**data):
    print(json.dumps(data), flush=True)

def arg(key, default):
    return sys.argv[sys.argv.index(key)+1] if key in sys.argv else default

old = arg('--resume', None)
session = arg('--session-id', old or str(uuid.uuid4()))
if '--fork-session' in sys.argv:
    assert old and session != old
else:
    assert session == old or not old
folder = Path.cwd()
for line in sys.stdin:
    packet = json.loads(line)
    if packet['type'] == 'control_request':
        emit(type='control_response', response=dict(subtype='success',
             request_id=packet['request_id'], response=dict(pid=os.getpid())))
        continue
    text = packet['message']['content']
    if text == 'exit-before-init':
        sys.exit(1)
    for phase in ('queued', 'started'):
        emit(type='command_lifecycle', state=phase, command_uuid=packet['uuid'], session_id=session)
    if text == '/clear':
        emit(type='conversation_reset', session_id=session, new_conversation_id=str(uuid.uuid4()))
        session = str(uuid.uuid4())
    emit(type='system', subtype='init', session_id=session, cwd=str(folder),
         permissionMode=arg('--permission-mode', 'default'), tools=[],
         slash_commands=['fixture'], claude_code_version='2.1.278')
    if text == 'exit-after-init':
        sys.exit(1)
    if text.startswith('parallel-'):
        (folder/'ready').write_text(text)
        until = time.monotonic()+8
        sibling = 'task-b' if folder.name=='task-a' else 'task-a'
        while not (folder.parent/sibling/'ready').exists():
            assert time.monotonic() < until, 'tasks did not overlap'
            time.sleep(.01)
        text = str(os.getpid())+':'+folder.name
    result = dict(type='result', subtype='success', session_id=session, result=text,
                  user_message_uuid=packet['uuid'], uuid=str(uuid.uuid4()))
    if text == '/fixture':
        result['local_command'] = 'fixture'
    if text == '/clear':
        result.update(local_command='clear', result='')
    if text == '/unavailable':
        result.update(result='Unknown skill: unavailable')
    emit(**result)
"""


class Branches(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        data = self.root/'state'
        self.store = self.enterContext(engine.AcceptanceStore(data))
        self.bridge = engine.One(data, sys.executable, None, model=engine.CLI)
        self.bridge.store = self.store
        env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
        env.update(HOME=str(self.root), USERPROFILE=str(self.root), CLAUDE_CONFIG_DIR=str(self.root))
        self.enterContext(patch.object(engine, 'cli_env', side_effect=lambda *a: env.copy()))
        self.enterContext(patch.object(engine, 'user_config', return_value=self.root))
        self.enterContext(patch.object(engine, '_real_root', side_effect=lambda meta, _: Path(meta)))
        self.enterContext(patch.object(engine, '_real_desktop', return_value=True))
        self.enterContext(patch.object(engine, 'project_meta', side_effect=lambda body: body['folder']))
        self.enterContext(patch.object(winproc, 'cli_version', return_value='2.1.278'))
        self.enterContext(patch.object(winproc, 'claude_command', side_effect=lambda binary:
            [binary, '-I', '-S', '-X', 'utf8', '-c', PEER]))
        self.spawn = self.enterContext(patch.object(winproc, 'spawn', wraps=winproc.spawn))
        self.addCleanup(self.bridge.close)
        self.a = self.task('task-a')

    def task(self, key, folder=None):
        folder = folder or self.root/key
        folder.mkdir(mode=0o700, exist_ok=True)
        s = self.bridge.states[key] = self.store.state(self.bridge, key, str(folder))
        s.origin, s.pin = folder, engine._identity(folder)
        self.store.save(s)
        return s

    def chat(self, text, key='task-a'):
        headers = {'X-Conversation-ID':key, 'X-Conversation-Request-ID':uuid4().hex}
        body = dict(model=engine.LABEL, folder=self.bridge.states[key].meta,
                    messages=[dict(role='user', content=text)],
                    tools=[dict(type='function', function=dict(name='AskUserQuestion'))])
        answer, card = self.bridge.dispatch(headers, body)
        self.assertIsNone(card)
        return answer

    def main(self):
        self.assertIn('main text', self.chat('main text'))
        return self.transcript(Path(self.a.meta), self.a.session)

    def transcript(self, folder, session, *rows, name=None):
        """A session which Claude Code saved in this folder."""
        group = self.root/'projects'/(name or engine.re.sub('[^a-zA-Z0-9]', '-', str(folder)))
        group.mkdir(parents=True, exist_ok=True)
        file = group/(session+'.jsonl')
        rows = rows or (dict(type='user', message=dict(content='text')),)
        file.write_text(''.join(json.dumps(dict(sessionId=session, cwd=str(folder), **row), ensure_ascii=False)+'\n' for row in rows),
                        encoding='utf-8')
        return file

    def sessions(self, state):
        return engine._hist_sessions(SimpleNamespace(st=state, bridge=self.bridge, check=lambda: None))

    def test_history_is_the_one_of_claude_code_in_this_folder(self):
        folder = Path(self.a.meta)
        name = engine.re.sub('[^a-zA-Z0-9]', '-', str(folder))
        terminal, earlier, below, foreign, side = (str(uuid4()) for _ in range(5))
        self.transcript(folder, terminal)
        self.transcript(folder, earlier, name='wb-'+engine.digest(str(Path(self.a.base)))[:32])
        # A tool had moved on to a subfolder. The rest of a file never matters.
        self.transcript(folder/'src', below, name=name)
        # Another path can map to the same name. The record itself decides.
        self.transcript(self.root/'elsewhere', foreign, name=name)
        self.transcript(folder, side, dict(type='user', isSidechain=True), name=name)
        (self.root/'projects'/name/'notes.jsonl').write_text('{}')
        self.assertEqual(set(self.sessions(self.a)), {terminal, earlier, below})

    def test_history_does_not_depend_on_permissions_links_or_later_folders(self):
        folder = Path(self.a.meta)
        real = self.root/'真实目录'
        real.mkdir()
        link = self.root/'link'
        try:link.symlink_to(real, target_is_directory=True)
        except OSError:self.skipTest('links are not available')
        s = self.task('linked', link)
        sid = str(uuid4())
        file = self.transcript(real, sid, dict(type='user', uuid='1', message=dict(content='一')),
                               dict(type='user', uuid='2', parentUuid='1', message=dict(content='二')))
        with file.open('a', encoding='utf-8') as more:
            more.write(json.dumps(dict(type='user', uuid='3', parentUuid='2', cwd=str(real/'sub'), message=dict(content='三')))+'\n{"type":')
        file.chmod(0o644)
        file.parent.chmod(0o755)
        self.assertEqual(list(self.sessions(s)), [sid])
        s.session = sid
        turn = SimpleNamespace(st=s, bridge=self.bridge, check=lambda: None)
        self.assertEqual([(t.number, t.before, t.text) for t in engine._hist_turns(turn)], [(1,None,'一'),(2,'1','二'),(3,'2','三')])

    def test_transcript_folder_follows_the_cli_naming(self):
        projects = self.root/'projects'
        for name in ('-tmp-a-b--', '-tmp---', '-'+'d'*199+'-1x2y3z', '-'+'d'*199+'x'):
            (projects/name).mkdir(parents=True)
        for path, expected in ((Path('/tmp/a b/项'), ['-tmp-a-b--']), (Path('/tmp/\U0001f469'), ['-tmp---']),
                               (Path('/'+'d'*250), ['-'+'d'*199+'-1x2y3z'])):
            with self.subTest(path=path), patch.object(engine, '_hist_folders', return_value=[path]):
                self.assertEqual([place.name for place in engine._hist_places(SimpleNamespace(st=self.a))], expected)

    def test_two_tasks_never_work_in_one_session(self):
        folder = Path(self.a.meta)
        other = self.task('task-b', folder)
        self.assertEqual(self.chat('one', 'task-b'), 'one')
        source = other.session
        self.transcript(folder, source)
        self.assertIn('另一个 WorkBuddy 任务正在使用', self.chat('/cc-resume '+source))
        self.assertIsNone(self.a.session)
        # After a restart the bridge has not loaded the other task.
        engine.close_live_sessions(self.bridge)
        del self.bridge.states['task-b']
        self.assertIn('已切换到会话', self.chat('/cc-resume '+source))
        self.assertEqual((self.chat('two'), self.a.session), ('two', source))
        other = self.bridge.states['task-b'] = self.store.state(self.bridge, 'task-b', str(folder))
        self.assertEqual(other.session, source)
        count = self.spawn.call_count
        self.assertIn('另一个 WorkBuddy 任务正在使用', self.chat('three', 'task-b'))
        self.assertEqual(self.spawn.call_count, count)
        # A session that began in the running turn has no process waiting yet.
        channel = self.bridge.live_sessions.pop(self.a)
        self.assertFalse(engine._session_taken(self.bridge, other, source))
        self.a.current = SimpleNamespace(thread=threading.current_thread(), job=SimpleNamespace(session=source))
        self.a.using = None
        self.assertTrue(engine._session_taken(self.bridge, other, source))
        self.a.current, self.bridge.live_sessions[self.a] = None, channel
        # A copy is free, and so is the session once the first task has left it.
        self.assertIn('分支', self.chat('/cc-branch', 'task-b'))
        self.assertEqual(self.chat('four', 'task-b'), 'four')
        self.assertNotEqual(other.session, source)
        self.transcript(folder, other.session)
        self.assertIn('另一个 WorkBuddy 任务正在使用', self.chat('/cc-resume '+other.session))
        engine.close_live_sessions(self.bridge)
        self.assertIn('已切换到会话', self.chat('/cc-resume '+other.session))

    def test_the_mode_stays_with_its_session(self):
        folder, first, second = Path(self.a.meta), str(uuid4()), str(uuid4())
        for sid in (first, second):self.transcript(folder, sid)
        self.a.session, self.a.cli_mode, self.a.plan_from = first, 'plan', 'acceptEdits'
        self.chat('/cc-plan')
        self.assertIn('已切换到会话', self.chat('/cc-resume '+second))
        self.assertEqual((self.a.cli_mode, self.a.next_mode, self.a.plan_from), (None, None, None))
        with patch.object(engine.Native, 'rpc', side_effect=AssertionError):
            # The new session is not in plan mode, so there is nothing to leave.
            self.chat('/wb 退出计划模式')
            job = SimpleNamespace(st=self.a, rpc=Mock())
            self.a.cli_mode = 'acceptEdits'
            engine.Native._switch_mode(job)
        job.rpc.assert_not_called()
        self.assertEqual((self.a.cli_mode, self.a.next_mode), ('acceptEdits', None))

    def test_sessions_are_listed_by_title_or_first_message(self):
        folder = Path(self.a.meta)
        user = lambda content, **more: dict(type='user', message=dict(content=content), **more)
        command = lambda name: user(f'<command-name>{name}</command-name>\n<command-message>x</command-message>')
        made = dict(type='ai-title', aiTitle='自动 标题')
        rows = []
        for i, lines in enumerate(([user('内部', isMeta=True), command('/x'), user([dict(type='text', text='修复\n登录'), dict(type='image')])],
                                   [user('原话'), made, dict(type='custom-title', customTitle='发布 计划')], [user('原话'), made],
                                   [command('/clear'), command('/context')], [user('同样的话')], [user('同样的话')], [command('/clear')])):
            rows.append(str(uuid4()))
            os.utime(self.transcript(folder, rows[-1], *lines), (6000-i, 6000-i))
        cards = []
        def pick(turn, title, text, options):
            cards.append([label for label, _ in options])
            return '下一页' if '下一页' in cards[-1] else cards[-1][0]
        with patch.object(engine.Turn, 'request', pick):
            self.assertIn('已切换到会话 '+rows[6][:8], self.chat('/cc-resume'))
        names = [label.split(' · ', 1)[1] for card in cards for label in card if ' · ' in label]
        # WorkBuddy numbers the options. Two that look the same show their ID.
        self.assertEqual(names, ['修复 登录', '发布 计划', '自动 标题', '/context', '同样的话 · '+rows[4][:8], '同样的话 · '+rows[5][:8], '空会话'])
        self.assertEqual(self.a.session, rows[6])
        with patch.object(engine.Turn, 'request', return_value='取消'):
            self.assertIn('已取消', self.chat('/cc-resume'))
        self.assertIn('可以直接继续', self.chat('/resume '+rows[6][:8]))

    def test_forged_reset_cannot_claim_the_session_of_another_task(self):
        main = self.main().stem
        other = self.task('task-b')
        job = SimpleNamespace(st=other, b=self.bridge, folder=other.origin, session=main,
                              turn=SimpleNamespace(check=lambda: None), _reset_binding=other.session)
        with self.assertRaises(engine.Blocked):
            engine._native_reset(job)
        self.assertIsNone(other.session)

    def test_a_task_uses_the_folder_from_workbuddy_from_the_first_message_on(self):
        folder = self.root/'新项目'
        folder.mkdir()
        s = self.bridge.states['new'] = self.store.state(self.bridge, 'new', str(folder))
        for text in ('/wb 桥接状态', '/cc-plan', '/wb'):
            self.chat(text, 'new')
        self.assertIsNone(s.origin)
        self.assertIn(str(folder), self.chat('/wb 桥接状态', 'new'))
        self.assertEqual(self.chat('/fixture', 'new'), '/fixture')
        self.assertEqual((s.origin, s.pin), (folder, engine._identity(folder)))
        self.assertEqual(self.spawn.call_args.kwargs['cwd'], folder)
        self.assertEqual(self.store.state(self.bridge, 'new', str(folder)).origin, folder)
        # An older task may already have a conversation elsewhere. It stays there.
        old = self.bridge.states['old'] = self.store.state(self.bridge, 'old', str(folder))
        old.session = str(uuid4())
        self.chat('continue', 'old')
        self.assertIsNone(old.origin)
        self.assertEqual(self.spawn.call_args.kwargs['cwd'], old.workspace)
        # A folder which has gone is reported, never replaced by another one.
        lost = self.bridge.states['lost'] = self.store.state(self.bridge, 'lost', str(self.root/'lost'))
        count = self.spawn.call_count
        with patch.object(engine, '_real_root', return_value=None):
            self.assertIn('打不开', self.chat('hello', 'lost'))
        self.assertIsNone(lost.origin)
        self.assertEqual(self.spawn.call_count, count)

    def test_the_command_list_is_the_one_of_the_cli(self):
        self.assertIn('尚未取得命令清单', self.chat('/wb 命令'))
        self.bridge.cc_rows = engine._cc_rows([dict(name='effort',description='Set effort',argumentHint='<low|high>')])
        listing = self.chat('/wb 命令')
        self.assertIn('- `/effort <low|high>`　Set effort', listing)
        self.assertIn('`/rewind [轮次]`', listing)
        self.assertNotIn('/tasks', listing)
        self.spawn.assert_not_called()
        # Commands outside the list still go to the CLI.
        self.assertEqual('/undeclared', self.chat('/undeclared'))
        self.assertEqual('Unknown skill: unavailable', self.chat('/unavailable'))
        self.assertEqual(1, self.spawn.call_count)

    def test_independent_project_tasks_can_actually_run_in_parallel(self):
        b = self.task('task-b')
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.chat, 'parallel-'+key, key) for key in ('task-a','task-b')]
            results = [task.result(timeout=15).split(':') for task in futures]
        self.assertEqual([r[-1] for r in results], ['task-a', 'task-b'])
        self.assertNotEqual(results[0][0], results[1][0])
        self.assertNotEqual(self.a.session, b.session)
        self.assertEqual('parallel-task-a', (self.a.origin/'ready').read_text())
        self.assertEqual('parallel-task-b', (b.origin/'ready').read_text())
        self.assertIn('重叠 0 个', self.chat('/wb 并行任务'))
        self.task('private', self.a.origin/'hidden-subfolder')
        report = self.chat('/wb 并行任务')
        self.assertIn('重叠 1 个', report)
        for secret in (b.session, 'task-b', 'hidden-subfolder', str(self.root)):
            self.assertNotIn(secret, report)
        self.assertEqual(2, self.spawn.call_count)


if __name__ == '__main__':
    unittest.main()
