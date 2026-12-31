"""/rewind asks Claude Code which files changed and lets it restore them."""
import contextlib
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import engine
sys.path.pop(0)

NONE = dict(canRewind=False, error='No file checkpoint found for this message.')
SAME = dict(canRewind=True, filesChanged=[], insertions=0, deletions=0)
CHANGED = dict(canRewind=True, filesChanged=['C:\\p\\a.txt', 'D:\\other\\b.txt'], insertions=3, deletions=1)


class Rewind(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.sid, self.rows, self.tip = str(uuid4()), [], None
        self.first, self.old, self.new = (self.say(text) for text in ('你好', '先改 a\n再说', [dict(type='text', text='改 b')]))
        self.state = Mock(session=self.sid, origin=self.root, base=self.root, pending_fork=None)
        self.jump = self.enterContext(patch.object(engine, '_select_history'))
        self.enterContext(patch.object(engine, '_hist_root', return_value=self.root/'projects'))
        bridge = SimpleNamespace(guard=threading.Lock(), writes=contextlib.nullcontext(), live_sessions={})
        self.turn = Mock(st=self.state, bridge=bridge, desktop_proof=True, can_ask=True, background_prompt=None)
        self.answers = []
        self.turn.request.side_effect = lambda *card: self.answers.pop(0)
        self.reports = {}
        self.job = Mock(reused=True, interrupted=False)
        self.job.rpc.side_effect = self.rpc
        self.native = self.enterContext(patch.object(engine, 'Native', return_value=self.job))
        self.enterContext(patch.object(engine, '_scope', return_value=self.root))
        self.enterContext(patch.object(engine, '_activity_pending', return_value=False))
        self.enterContext(patch.object(engine, '_real_active', return_value=True))

    def row(self, kind, content=None, **more):
        """Add a row to the transcript, as Claude Code links them."""
        uid = str(uuid4())
        self.rows.append({**dict(type=kind, uuid=uid, parentUuid=self.tip, message=dict(content=content)), **more})
        self.tip = uid
        return uid

    def say(self, text, reply='好'):
        self.row('attachment', attachment=dict(type='date'))
        uid = self.row('user', text)
        self.row('attachment')
        self.answer = self.row('assistant', [dict(type='text', text=reply)])
        return uid

    def turns(self, session=None):
        file = self.root/'projects/any'/((session or self.state.session or self.sid)+'.jsonl')
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('\n'.join(map(json.dumps, self.rows)), encoding='utf-8')
        return engine._hist_turns(self.turn)

    def rpc(self, kind, *, user_message_id, dry_run):
        self.assertEqual(kind, 'rewind_files')
        return self.reports.get(user_message_id, NONE) if dry_run else dict(canRewind=True, skippedLinks=0)

    def restored(self):
        return [c.kwargs['user_message_id'] for c in self.job.rpc.call_args_list if not c.kwargs['dry_run']]

    def act(self, *answers, which=''):
        self.job.rpc.reset_mock()
        self.jump.reset_mock()
        self.turn.reset_mock()
        self.answers[:] = answers
        self.turns()
        text = engine.rewind_action(self.turn, which)
        self.assertEqual(self.answers, [])
        return text

    def cards(self):
        return [[label for label, _ in call.args[2]] for call in self.turn.request.call_args_list]

    def test_the_user_chooses_the_turn_and_what_to_restore(self):
        self.reports = {self.new: SAME, self.old: CHANGED}
        old, before = '第 2 轮 · 先改 a 再说', self.turns()[1].before
        for choice, files, talk in (('恢复文件和对话', [self.old], True), ('只恢复对话', [], True),
                                    ('只恢复文件', [self.old], False), ('取消', [], False)):
            with self.subTest(choice=choice):
                self.act(old, choice)
                self.assertEqual(self.cards(), [['第 3 轮 · 改 b', old, '第 1 轮 · 你好', '取消'], ['恢复文件和对话','只恢复对话','只恢复文件','取消']])
                self.assertEqual(self.restored(), files)
                self.assertEqual([call.args[1:3] for call in self.jump.call_args_list], [(self.sid, [self.sid, before, ''])]*talk)
        shown = self.turn.show_request.call_args.args[0]
        for part in ('第 2 轮', '+3 −1', *CHANGED['filesChanged']):
            self.assertIn(part, shown)

    def test_only_turns_of_the_current_conversation_are_offered(self):
        before = [turn.before for turn in self.turns()]
        self.assertEqual((before[0], len(set(before))), (None, 3))
        # Going back removes the later turns, before and after the next message.
        self.state.pending_fork = [self.sid, before[2], '']
        self.assertEqual([turn.uid for turn in self.turns()], [self.first, self.old])
        self.act('只恢复对话', which='2')
        self.assertEqual(self.jump.call_args.args[1:], (self.sid, [self.sid, before[1], '']))
        self.state.pending_fork, self.tip = None, before[2]
        later = self.say('换个办法')
        self.assertEqual([(turn.number, turn.uid) for turn in self.turns()], [(1, self.first), (2, self.old), (3, later)])
        # What came before a compaction only counts.
        kept, self.tip = self.tip, None
        self.row('system', subtype='compact_boundary', logicalParentUuid=kept)
        summary = self.row('user', 'This session is being continued', isCompactSummary=True)
        self.row('user', '<local-command-caveat>x', isMeta=True)
        self.row('user', '<command-name>/compact</command-name>')
        self.row('user', '<local-command-stdout>Compacted</local-command-stdout>')
        after = self.say('接着')
        self.assertEqual([(turn.number, turn.uid) for turn in self.turns()], [(4, after)])
        self.assertIn('压缩上下文之前', self.act(which='3'))
        self.assertIn('没有这一轮', self.act(which='5'))
        self.assertNotIn(self.turns()[0].before, (None, summary))
        self.state.pending_fork = [self.sid, str(uuid4()), '']
        with self.assertRaisesRegex(engine.Blocked, '没有找到'):
            self.turns()

    def test_a_message_is_a_turn_whatever_it_looks_like(self):
        texts = ['[Request interrupted by user]', '[Request interrupted by user] 是什么意思？', '<task-notification>x</task-notification>',
                 '<bash-input>ls</bash-input>', '<local-command-stdout>x</local-command-stdout> 怎么解析',
                 '<command-name>/context</command-name>', '<system-reminder>x</system-reminder>']
        for i, text in enumerate(texts):
            self.row('user', text, promptSource=('sdk', 'typed')[i % 2], **({'origin': dict(kind='human')} if i % 2 else {}))
            self.row('assistant', [dict(type='text', text='好')])
        for source, origin in (('system', None), (None, 'task-notification'), ('sdk', 'channel')):
            self.row('user', '不是用户发送的', **{k: v for k, v in dict(promptSource=source, origin=origin and dict(kind=origin)).items() if v})
        turns = self.turns()[3:]
        self.assertEqual([turn.number for turn in turns], list(range(4, 4+len(texts))))
        self.assertEqual([turn.text for turn in turns], [engine._hist_short(text) for text in texts])
        # A command can have more parts than its name and arguments.
        self.row('user', '<command-message>x</command-message>\n<command-name>/mine</command-name>\n<skill-format>true</skill-format>')
        self.assertEqual(self.turns()[-1].text, '/mine')
        # In a record without a source, only a whole notice is one.
        self.row('user', '[Request interrupted by user] 是什么意思？')
        self.row('user', '<bash-stdout>x</bash-stdout> 怎么解析')
        self.assertEqual(len(self.turns()), len(texts)+6)

    def test_only_what_the_user_sent_is_a_turn(self):
        self.row('user', [dict(type='tool_result', content='x')])
        self.row('user', [dict(type='text', text='[Request interrupted by user for tool use]')])
        self.row('user', '<task-notification>x</task-notification>')
        self.row('user', '别的代理', isSidechain=True)
        self.tip = self.rows[-2]['uuid']
        last = self.tip
        self.row('user', '<local-command-caveat>The command below was run', isMeta=True)
        self.row('user', '<command-name>/context</command-name>\n  <command-message>context</command-message>\n  <command-args></command-args>')
        shown = self.row('system', subtype='local_command', content='<local-command-stdout>x')
        self.row('user', '<command-message>mine</command-message>\n<command-name>/mine</command-name>\n<command-args>参数 <b></command-args>')
        self.row('user', [dict(type='text', text='展开的正文')], isMeta=True)
        self.row('assistant', [dict(type='text', text='好')])
        self.row('user', [dict(type='image')], timestamp='2026-01-02T03:04:05.000Z')
        turns = self.turns()[3:]
        self.assertEqual([turn.text for turn in turns[:2]], ['/context', '/mine 参数 <b>'])
        self.assertRegex(turns[2].text, r'^图片 · \d\d:\d\d:05$')
        self.row('user', '<bash-input>git status</bash-input>')
        self.row('user', '<bash-stdout>x</bash-stdout><bash-stderr></bash-stderr>')
        self.assertEqual([turn.text for turn in self.turns()[6:]], ['! git status'])
        # The note in front of a command goes with the command.
        self.assertEqual([turn.before for turn in turns[:2]], [last, shown])
        # After a reset there is nothing to go back to.
        self.rows, self.tip = [], None
        self.row('user', '<local-command-caveat>x', isMeta=True)
        self.row('user', '<command-name>/clear</command-name>')
        self.row('system', subtype='local_command')
        fresh = self.say('重新开始')
        self.assertEqual([turn[:3] for turn in self.turns()], [(1, fresh, None)])

    def test_long_histories_are_paged(self):
        for text in ('四', '五'):self.say(text)
        self.act('下一页', '下一页', '上一页', '第 2 轮 · 先改 a 再说', '取消')
        numbers = [[label.split(' · ')[0] for label in card] for card in self.cards()]
        self.assertEqual(numbers[:3], [['第 5 轮','第 4 轮','下一页','取消'], ['第 3 轮','第 2 轮','上一页','下一页'], ['第 1 轮','上一页','取消']])
        self.act('只恢复对话', which='1')
        self.assertEqual(self.jump.call_args.args[1:], (None, None))

    def test_without_file_changes_only_the_conversation_is_offered(self):
        self.reports = {self.new: SAME}
        self.assertIn('对话已回到第 3 轮之前', self.act('只恢复对话', which='3'))
        self.assertEqual(self.cards(), [['只恢复对话', '取消']])
        self.act('取消', which='2')
        self.assertIn(NONE['error'], self.turn.request.call_args.args[1])
        self.assertIn('没有这一轮', self.act(which='9'))
        self.assertIn('轮次编号', self.act(which='全部'))
        # A card only offers what it lists.
        self.assertIn('已取消', self.act('只恢复文件', which='3'))
        self.assertIn('已取消', self.act(SimpleNamespace(text='只恢复对话'), which='3'))
        self.assertEqual(self.restored(), [])

    def test_the_tasks_own_process_is_used_and_kept(self):
        self.reports = {self.new: CHANGED}
        self.act('只恢复文件', which='3')
        self.assertEqual((self.native.call_args.args[0], self.native.call_args.kwargs), (self.turn, dict(aside='files')))
        self.job.handshake.assert_not_called()
        self.assertTrue(self.job.interrupted)
        self.job._release_channel.assert_called_once()
        # Without one, a new process opens the same session and stays as well.
        self.job.reused, self.job.fork_id, self.job.resume = False, None, self.sid
        self.act('只恢复文件', which='3')
        self.job.handshake.assert_called_once()
        self.assertEqual(self.job.session, self.sid)


if __name__ == '__main__':
    unittest.main()
