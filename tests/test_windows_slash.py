"""Slash completion in disposable projects and a private WorkBuddy profile."""
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

APP = Path(__file__).resolve().parents[1] / 'windows/app'
sys.path.insert(0, str(APP))
import engine, host, winfs
sys.path.pop(0)


REAL_PROBE = engine._cc_probe
NATIVE = {'cc-'+name+'.md' for name in ('rewind', 'resume', 'branch', 'plan', 'btw')}


def declared(*names, **project):
    """A command list as the CLI reports it."""
    return ([dict(name=name, description='说明 '+name, argumentHint='') for name in names]
            +[dict(name=name, description=text+' (project)', argumentHint='') for name, text in project.items()])


class SlashCommands(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = tmp / '测试 项目'
        self.root.mkdir(mode=0o700)
        self.commands = self.root / '.codebuddy/commands'
        self.st = SimpleNamespace(origin=self.root, pin=engine._identity(self.root), meta=str(self.root),
                                  base=self.root, workspace=tmp/'chat', session=str(uuid4()), pending_fork=None,
                                  receipt=None, cli_mode=None, next_mode=None, plan_from=None, inventory={})
        self.enterContext(patch.object(engine, '_real_root', return_value=self.root))
        self.turn = engine.Turn(SimpleNamespace(
            model=engine.CLI, temp='.', store=None, cc_rows={}, cc_notice='', cc_lock=threading.Lock(), closed=False), self.st, uuid4().hex, '同步斜杠命令', True)
        self.turn.desktop_proof = True
        self.turn.approval = Mock(return_value=True)
        self.probe = self.enterContext(patch.object(engine, '_cc_probe', return_value=declared('model', brief='项目简报')))
        self.spawn = self.enterContext(patch.object(engine.winproc, 'spawn', side_effect=AssertionError))
        self.headers = {'x-conversation-id': str(uuid4()), 'x-conversation-request-id': uuid4().hex}

    def test_menu_files_follow_the_declared_commands(self):
        folder = self.root / 'commands'
        folder.mkdir(mode=0o700)
        personal = {'cc-notes.md': b'mine', 'cc-model.md': b'---\ndescription: "mine"\n---\nhello\n', 'other.md': b'x'}
        for name, data in personal.items():
            (folder / name).write_bytes(data)
        # Written by an earlier version, for a command the CLI rejects.
        old = ('---\ndescription: "Claude Code · /help · 查看命令帮助"\ndisable-model-invocation: true\n---\n命令 /help\n').encode()
        (folder / 'cc-help.md').write_bytes(old)
        (folder / 'cc-clear.md').write_bytes(old.replace(b'/help', b'/clear'))
        rows = engine._cc_rows(declared('model','clear','__private','../Outside','plugin:Do-It','user\\folder','abc\nxyz',
                                        'wb','x'*97)
            +[None,{},dict(name='long',description='one "two"\n\\three '+'长'*200,argumentHint='<a|b>')])
        write = lambda rows: engine._cc_write(self.root, engine._identity(self.root), rows, user=True)
        write(rows)
        files = {p.name: p.read_bytes() for p in folder.iterdir()}
        self.assertEqual(set(files), {*personal, 'cc-clear.md','cc-plugin--do-it.md','cc-long.md',*NATIVE})
        self.assertEqual({name: files[name] for name in personal}, personal)
        self.assertEqual(files['cc-clear.md'].decode(),
            '---\ndescription: "Claude Code · /clear · 说明 clear"\ndisable-model-invocation: true\n---\n命令 /clear\n')
        self.assertTrue(files['cc-plugin--do-it.md'].endswith('命令 /plugin:Do-It\n'.encode()))
        label = files['cc-long.md'].decode().split('\n')[1]
        self.assertTrue(label.startswith("description: \"Claude Code · /long <a|b> · one 'two' /three 长"))
        self.assertLess(len(label), 180)
        # A native command of the same name replaces what the bridge offers.
        write(engine._cc_rows([dict(name='rewind',description='native')]))
        self.assertEqual({p.name for p in folder.iterdir()}, {*personal, *NATIVE})
        self.assertIn(b'native', (folder / 'cc-rewind.md').read_bytes())
        self.assertEqual(engine._cc_rows([]), {})
        self.assertEqual(engine._cc_rows(None), {})

    def test_names_that_share_a_menu_file_reach_the_command_that_was_chosen(self):
        names = ('Tools:Run', 'tools:run', 'tools--run', 'a--b', 'a:b')
        for rows in (names, names[::-1]):
            self.turn.bridge.cc_rows = listed = engine._cc_rows(declared(*rows))
            engine._cc_write(self.root, engine._identity(self.root), listed, user=True)
            files = {p.name[3:-3]: p.read_text(encoding='utf-8').rsplit('命令 ', 1)[1].strip() for p in (self.root/'commands').glob('cc-*')}
            self.assertEqual({files['tools--run'], files['a--b']}, {'/'+rows[0], '/'+next(n for n in rows if n[0] == 'a')} if rows is names
                             else {'/a:b', '/tools--run'})
            for slug, name in files.items():
                # As a file writes it, and as a shortcut that was typed.
                raw = f'<command-message>cc-{slug}</command-message> <command-name>/cc-{slug}</command-name>\n命令 {name}'
                text = engine.route(dict(messages=[dict(role='user',content=raw)]), self.headers)[2]
                self.assertEqual(engine.slash41_route(self.turn, text), (name, None))
            for name in rows:
                self.assertEqual(engine.slash41_route(self.turn, '/cc-'+name), ('/'+name, None))
        self.turn.bridge.cc_rows = engine._cc_rows(declared('a:b'))
        self.assertEqual(engine.slash41_route(self.turn, '/cc-a--b x'), ('/a:b x', None))

    def test_a_failed_menu_update_is_reported(self):
        self.turn.bridge.store = object()
        self.probe.return_value = declared('model')
        with patch.object(engine, '_cc_profile', return_value=(self.root, 'pin')), patch.object(engine, '_cc_write') as write:
            self.assertIn('已按 Claude Code', self.turn.execute())
            write.side_effect = PermissionError
            text = self.turn.execute()
            self.assertNotIn('已按 Claude Code', text)
            self.assertIn('无法写入用户命令目录', text)
        self.probe.return_value = []
        with self.assertRaisesRegex(engine.Blocked, '没有返回命令清单'):
            self.turn.execute()

    def test_project_commands_need_a_project_and_an_approval(self):
        for field in ('desktop_proof', 'can_ask'):
            with self.subTest(field=field), patch.object(self.turn,field,False):
                self.assertIn('已核验', self.turn.execute())
        self.probe.assert_not_called()
        with patch.object(self.st, 'origin', None), patch.object(self.turn, 'enter_folder'):
            self.assertIn('不更新', self.turn.execute())
        self.turn.approval.return_value = False
        self.assertEqual(self.turn.execute(), '')
        self.assertIsNone(self.probe.call_args.args[1].session)
        self.assertIsNotNone(self.st.session)
        self.assertIn(str(self.commands), self.turn.approval.call_args.args[1])
        self.assertFalse(self.commands.parent.exists())
        self.turn.approval.return_value = True
        self.assertIn('共 1 个', self.turn.execute())
        self.assertEqual([p.name for p in self.commands.iterdir()], ['cc-brief.md'])
        # The project no longer has it.
        self.probe.return_value = declared('model')
        self.assertIn('共 0 个', self.turn.execute())
        self.assertEqual(list(self.commands.iterdir()), [])
        self.assertIn('没有专属命令', self.turn.execute())
        self.spawn.assert_not_called()

    def test_probe_has_no_user_message_and_closes_even_on_failure(self):
        for failure in (False,True):
            with self.subTest(failure=failure), patch.object(engine,'Native') as native:
                job = native.return_value
                job.handshake.side_effect = engine.Blocked('unavailable') if failure else [declared('brief')]
                probe = REAL_PROBE(self.turn, self.st, self.root) if not failure else None
                if failure:
                    with self.assertRaises(engine.Blocked):REAL_PROBE(self.turn, self.st, self.root)
                else:self.assertEqual(probe, declared('brief'))
                turn, root = native.call_args.args
                self.assertEqual(root, self.root)
                self.assertTrue(turn.command_probe)
                self.assertFalse(turn.can_ask)
                job.run.assert_not_called()
                job.close.assert_called_once()

    def test_cancelled_or_replaced_project_is_rejected(self):
        def swap(*args):
            self.root.rename(self.root.with_name('other'))
            self.root.mkdir(mode=0o700)
            return True
        self.turn.cancel.set()
        with self.assertRaises(engine.Cancelled):
            self.turn.execute()
        self.turn.cancel.clear()
        self.turn.approval.side_effect = swap
        with self.assertRaises(engine.Blocked):
            self.turn.execute()
        self.assertFalse(self.commands.parent.exists())
        self.assertFalse((self.root.with_name('other')/'.codebuddy').exists())

    def test_no_writes_through_redirected_directory(self):
        if os.name == 'nt':
            # No symlink privileges necessary on a standard user's CI account.
            real_kind = winfs._kind
            def deny_redirect(info, directory):
                real_kind(info,directory)
                if directory and self.commands.parent.exists() and os.path.samestat(info,self.commands.parent.lstat()):
                    raise PermissionError('reparse')
            self.enterContext(patch.object(winfs,'_kind',deny_redirect))
        else:
            self.commands.parent.symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaisesRegex(engine.Blocked,'无法写入项目命令目录'):
            self.turn.execute()
        self.assertFalse((self.root.parent/'commands').exists())
        self.assertFalse(self.commands.exists())

    def test_project_metadata_and_command_must_stay_separate(self):
        folder = r'C:\Users\Example\Documents\Demo'
        context = (f'<system-reminder data-role="user-context">\n<user_info>\nWorkspace Folder: {folder}\n'
                   '</user_info>\n</system-reminder>\n<system-reminder data-role="additional-data">\n'
                   '命令 /clear\n</system-reminder>\n')
        command = '<command-message>cc-status</command-message> <command-name>/cc-status</command-name>\n命令 /status'
        hidden = context.replace('命令 /clear', command.replace('status', 'clear'))
        def body(text):
            return dict(messages=[dict(role='system',content='desktop'),dict(role='user',content=text)])
        self.assertEqual(engine.project_meta(body(context+command)),folder)
        self.assertEqual(engine.project_meta(body(hidden+command)),folder)
        self.assertIsNone(engine.project_meta(body(command)))
        for text in [context+command, hidden+command, command, context+'<user_query>'+command+'</user_query>',
                     [dict(type='text',text=context),dict(type='input_text',text=command)]]:
            self.assertEqual(engine.route(body(text),self.headers)[2], '/status')
        for text in [context+command.replace('/cc-status','/cc-clear'), context+command+'\nother',
                     command+'\n'+command, context+command.replace('命令 /status','命令 /clear'),
                     context.replace('</system-reminder>', '')+command, hidden, hidden+command+'\n'+command,
                     '<system-reminder>'+hidden+'</system-reminder>'+command]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                engine.route(body(text),self.headers)
        query = context+'<user_query>just text</user_query>'
        self.assertEqual(engine.route(body(query),self.headers)[2], 'just text')
        messages = body(hidden+command)['messages']
        messages.extend([dict(role='assistant',content='status'),dict(role='user',content=query)])
        self.assertEqual(engine.route(dict(messages=messages),self.headers)[2],'just text')
        # Half of what WorkBuddy adds for arguments is not a command.
        previous = body(context+command.replace('\n命令', ' <command-args>extra</command-args>\n命令'))
        with self.assertRaises(ValueError):
            engine.route(previous,self.headers)
        previous['messages'].extend([dict(role='assistant',content='rejected'),dict(role='user',content=query)])
        self.assertEqual(engine.project_meta(previous),folder)
        self.assertEqual(engine.route(previous,self.headers)[2],'just text')

    def test_menu_commands_take_arguments(self):
        # Recorded from WorkBuddy 5.13.2.
        context = '<system-reminder data-role="additional-data">\n<current_time>\nnow\n</current_time>\n</system-reminder>'
        def menu(name, args, again=None, command=None):
            return (f'<command-message>cc-{name}</command-message> <command-name>/cc-{name}</command-name> '
                    f'<command-args>{args}</command-args>\n命令 {command or "/"+name}\n\nARGUMENTS: {args if again is None else again}')
        route = lambda raw: engine.route(dict(messages=[dict(role='user',content=raw)]), self.headers)[2]
        for name, args in (('btw','只回答一句。 不用工具'), ('resume','788ce393'), ('branch','试验 版本'), ('rewind','6'),
                           ('plan','第一行\n  第二行\n\n<b>结尾</b>'), ('compact','ARGUMENTS: x\n命令 /clear'), ('mine','a</command-args>b'), ('model','$1 \\1')):
            for raw in (menu(name, args), context+menu(name, args), context+'\n'+menu(name, args)+'\n'):
                with self.subTest(raw=raw):
                    self.assertEqual(route(raw), '/'+name+' '+args)
        self.assertEqual(route(menu('tools--check', 'now', command='/tools:check')), '/tools:check now')
        self.assertEqual(route(menu('btw', '')), '/btw')
        self.assertEqual(route(menu('cc-x', '1', command='/cc-x')), '/cc-cc-x 1')
        for raw in (menu('btw','甲','乙'), menu('btw','甲',command='/clear'), menu('btw','甲')+'\n多余',
                    menu('btw','甲').replace('\n\nARGUMENTS: 甲',''), menu('btw','甲')+menu('btw','甲')):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, '没有识别'):
                route(raw)

    def test_indented_expanded_command_is_literal_user_text(self):
        marker = '<command-message>cc-clear</command-message> <command-name>/cc-clear</command-name>\n命令 /clear'
        context = '<system-reminder data-role="additional-data">hidden</system-reminder>\r\n'
        for indent in ('    ', '\t', '\r\n'):
            text = indent+marker+'  \n'
            for raw in (text, '<user_query>'+text+'</user_query>', context+'<user_query>'+text+'</user_query>'):
                with self.subTest(raw=raw):
                    self.assertEqual(engine.route(dict(messages=[dict(role='user',content=raw)]), self.headers)[2], text)
        for indent in ('    ', '\t'):
            raw = context+indent+marker
            self.assertEqual(engine.route(dict(messages=[dict(role='user',content=raw)]), self.headers)[2], indent+marker)
        for raw in (marker, context+marker, context+'\n'+marker, context+'<user_query>'+marker+'</user_query>'):
            self.assertEqual(engine.route(dict(messages=[dict(role='user',content=raw)]), self.headers)[2], '/clear')

    def test_authorized_slash_commands_reach_cli_without_bridge_decisions(self):
        for raw in ('/cc-wb','/cc-status\n/clear','/cc-','/wb\n/login','/wb'):
            self.assertIsNotNone(engine.slash41_route(self.turn,raw)[1])
        self.turn.bridge.cc_rows = engine._cc_rows(declared('tools:Check'))
        for raw,expected in [('/cc-status','/status'),('/cc-tools--check now','/tools:Check now'),('/cc-tools:Check','/tools:Check'),('/cc-clear','/clear'),('/cc-model custom','/model custom'),
                             ('/cc-not-cached','/not-cached'),('/cc-brief','/brief'),('/config','/config'),
                             ('/permissions','/permissions'),('/stop','/stop'),('! ls','! ls'),
                             ('/compact  @types/node','/compact  @types/node'),('/clear','/clear'),
                             ('/cc-compact  first\r\n  next  \n','/compact  first\r\n  next  \n'),
                             ('/cc-compact-report','/compact-report'),('/cc-context-lookup','/context-lookup'),
                             ('/clear\n/login','/clear\n/login'),('/context\r\n/clear','/context\r\n/clear'),
                             ('/foo\n/clear','/foo\n/clear'), ('/wb-local:badge\nhello','/wb-local:badge\nhello'),
                             ('/login','/login'),('/theme','/theme'),('/model','/model'),
                             ('/usr/bin/python 怎么用','/usr/bin/python 怎么用'),('// TODO','// TODO'),
                             ('!important','!important'),('npm i @types/node','npm i @types/node')]:
            with self.subTest(raw=raw), patch.object(engine, 'Native') as job:
                turn = engine.Turn(self.turn.bridge, self.st, uuid4().hex, raw, True)
                turn.desktop_proof = True
                turn.approval = Mock(side_effect=AssertionError)
                turn.execute()
                job.return_value.run.assert_called_once_with(expected)
                self.assertNotIn('正在压缩',str(list(turn.events.queue)))

    def test_native_commands_keep_scope_and_arguments_without_a_bridge_confirmation(self):
        old = self.st.session
        for folder in (None, self.root):
            self.st.origin = folder
            for raw, expected in [('/cc-clear', '/clear'), ('/cc-reset  文档 @foo.md', '/reset  文档 @foo.md'),
                                  ('/clear  保留  名称', '/clear  保留  名称'), ('/new 旧名称', '/new 旧名称'),
                                  ('/cc-status', '/status'), ('/status', '/status'), ('/cc-help','/help'),
                                  ('/cc-usage','/usage'),('/cc-permissions','/permissions'),
                                  ('/cc-progress','/progress'), ('/login','/login'),
                                  ('/cc-add-dir other','/add-dir other'), ('/steer x','/steer x'),
                                  ('/cc-file note.txt', '/file note.txt'), ('/cc-files','/files'),
                                  ('/cc-fork', '/fork'),
                                  ('/config  foo=bar', '/config  foo=bar'),
                                  ('/cc-wb-local:brief  @src/code.py', '/wb-local:brief  @src/code.py'),
                                  ('/not-cached', '/not-cached'), ('/co extra','/co extra'),
                                  ('/clear-history','/clear-history'), ('/new-project','/new-project')]:
                with self.subTest(folder=folder,raw=raw), patch.object(engine, 'Native') as job:
                    turn = engine.Turn(self.turn.bridge, self.st, uuid4().hex, raw, True)
                    turn.desktop_proof = True
                    turn.request = Mock(side_effect=AssertionError)
                    turn.execute()
                    job.return_value.run.assert_called_once_with(expected)
                    self.assertEqual(job.call_args.args[1],self.st.origin or self.st.workspace)
                    self.assertEqual((self.st.session,self.st.origin),(old,folder))

    def test_commands_of_the_control_protocol(self):
        def run(raw, **state):
            turn = engine.Turn(self.turn.bridge, self.st, uuid4().hex, raw, True)
            turn.desktop_proof = True
            for name, value in state.items():
                setattr(turn, name, value)
            with patch.object(engine,'Native') as job:
                return turn.execute(), [call.args[0] for call in job.return_value.run.call_args_list]
        with patch.object(engine,'rewind_action',return_value='R') as rewind, patch.object(engine,'btw_action',return_value='W') as btw, \
                patch.object(engine,'branch_action',return_value='B') as branch, patch.object(engine,'resume_action',return_value='H') as resume:
            for raw, args in (('/cc-rewind',''),('/rewind 3','3'),('/undo',''),('/checkpoint','')):
                self.assertEqual(run(raw), ('R', []))
                self.assertEqual(rewind.call_args.args[1], args)
            self.assertEqual((run('/cc-resume'), run('/continue 0123abcd')), (('H', []), ('H', [])))
            self.assertEqual([call.args[1:] for call in resume.call_args_list], [('',),('0123abcd',)])
            self.assertEqual((run('/cc-branch  新 方案 '), run('/btw  a\n b ')), (('B', []), ('W', [])))
            self.assertEqual((branch.call_args.args[1], btw.call_args.args[1]), ('新 方案', ' a\n b '))
            # A CLI that declares the command handles it itself. So does the
            # CLI for a client without cards: its own answer is shown.
            for state in (dict(desktop_proof=False), dict(can_ask=False)):
                self.assertEqual(run('/rewind', **state), ('', ['/rewind']))
            self.st.inventory = dict(slash_commands=['rewind','resume','plan','branch','btw'])
            for raw in ('/rewind','/undo','/resume','/plan 需求','/branch','/btw x'):
                self.assertEqual(run(raw), ('', [raw]))
            self.st.inventory = {}

    def test_plan_mode_belongs_to_the_cli(self):
        job = object.__new__(engine.Native)
        job.st, job.rpc = self.st, Mock()
        def send(raw):
            turn = engine.Turn(self.turn.bridge, self.st, uuid4().hex, raw, True)
            turn.desktop_proof = True
            with patch.object(engine,'Native') as native:
                note = turn.execute()
            job._switch_mode()
            calls, job.rpc.mock_calls = [call.kwargs['mode'] for call in job.rpc.mock_calls], []
            return note, [call.args[0] for call in native.return_value.run.call_args_list], calls
        self.st.cli_mode = 'acceptEdits'
        self.assertEqual(send('退出计划模式'), ('当前不在计划模式。', [], []))
        self.assertEqual(send('/cc-plan')[1:], ([], ['plan']))
        self.assertEqual(self.st.cli_mode, 'plan')
        self.assertEqual(send('退出计划模式')[1:], ([], ['acceptEdits']))
        self.assertEqual(send('/plan 先看\n  代码')[1:], (['先看\n  代码'], ['plan']))
        self.assertEqual(send('/plan 再看')[1:], (['再看'], []))
        # The user approved the plan and the CLI left plan mode.
        self.st.cli_mode = 'default'
        self.assertEqual(send('/plan 改')[1:], (['改'], ['plan']))
        self.st.plan_from = None
        self.assertEqual(send('退出计划模式')[1:], ([], ['default']))
        # What was asked for applies to the next message, also after a failure.
        job.rpc.side_effect = engine.Blocked('未接受')
        with self.assertRaises(engine.Blocked):send('/cc-plan')
        self.assertEqual((self.st.cli_mode, self.st.next_mode), ('default', 'plan'))

    def test_reset_requires_desktop_proof_before_cli_launch(self):
        self.turn.prompt = '/cc-clear'
        self.turn.desktop_proof = False
        old = self.st.session
        with patch.object(engine, 'Native') as cli, self.assertRaises(engine.Blocked):
            self.turn.execute()
        cli.assert_not_called()
        self.turn.approval.assert_not_called()
        self.assertEqual(self.st.session,old)

    def test_workbuddy_chips_become_native_references(self):
        image = r'<image_local_path>C:\Users\我\图 1.png</image_local_path>'
        native = r'@"C:\Users\我\图 1.png" '
        for text, expected in (('看 @//报告 v2.md/ 说明', '看 @"报告 v2.md" 说明'), ('@//a.py/:10-20 解释', '@"a.py#L10-20" 解释'),
                               (image + '\n@image#1:图 1.png 这是什么', native + '这是什么'),
                               ('@image#1:图 1.png ' + image + ' 问题', native + '问题'),
                               ('<attachment>/a/x.pdf</attachment>总结', '@"/a/x.pdf" 总结')):
            with self.subTest(text=text):
                self.assertEqual(engine._a41_mentions(text), expected)
                job = SimpleNamespace(send=Mock(), session=None)
                engine._write_user(job, 'id', text)
                self.assertEqual(job.send.call_args.args[0]['message']['content'], expected)
        # The user's own references and examples in code are left alone.
        for text in ('@src/main.py 与 @alice', '请解释 <attachment> 标签', '这里的 @// 表示什么？', '<attachment>broken',
                     '请解释 `<attachment>file.txt</attachment>` 与 `@//abc/foo`', '~~~text\r\n@//never.py/\r\n~~~\r\n保留原文',
                     '示例\n```xml\n<attachment>file.txt</attachment>\n@//never.py/\n```'):
            with self.subTest(text=text):
                self.assertEqual(engine._a41_mentions(text), text)


class BridgeCommands(unittest.TestCase):
    def test_only_the_bridges_own_commands_start_with_wb(self):
        """What Claude Code does itself is a /cc- command, never a second way under /wb."""
        kept = {'桥接状态', '消息状态', '接回任务', '停止任务', '取消当前审批', '任务进度', '追加指令', '即时追加', '队列',
                '修改追加', '移动追加', '撤回追加', '实时对话', '连续插话', '可插话', '开启插话', '关闭插话', '查看回复',
                '停止本轮', '后台任务', '后台通知', '接回后台卡片', '并行任务', '答题草稿', '暂存答案', '提交答案', '清除答案',
                '回答', '反馈', '工具详情', '退出计划模式', '命令', '同步斜杠命令', '关闭斜杠命令自动同步', '开启斜杠命令自动同步'}
        self.assertEqual(engine._WB_NAMES, kept)
        turn = engine.Turn(SimpleNamespace(cc_rows={}), SimpleNamespace(), 'r', '', True)
        for name in ('连接项目', '选择模式', '断开项目', '分叉会话', '会话时间线', '旁支讨论 x', '原生配置', '启用扩展',
                     '模型状态', '用量统计', '精简任务 x', '附件 a.txt x', '选择文件'):
            self.assertIn('未识别', engine.slash41_route(turn, engine._bridge_command('/wb '+name))[1])


class AutomaticSlashCommands(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.work = self.home / '.workbuddy'
        self.work.mkdir(mode=0o700)
        self.commands = self.work / 'commands'
        self.enterContext(patch.object(engine, 'REAL_HOME', self.home))
        self.enterContext(patch.object(engine, 'REAL_PROOF_ROOT', self.work / 'file-tree-manifests'))
        if os.name != 'nt':
            # Only adapt the drive syntax of this fixture. Keep the Windows
            # project boundary, directory identity and permission checks.
            self.enterContext(patch.object(engine.winorigin, 'windows_path',
                side_effect=lambda value: value if Path(value).parent == self.home else None))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                     CLAUDE_CONFIG_DIR=str(self.home / '.claude')))
        for key in ('CODEBUDDY_CONFIG_DIR','WORKBUDDY_CONFIG_DIR'):
            os.environ.pop(key, None)
        self.enterContext(patch.object(engine.winproc, 'spawn', side_effect=AssertionError))
        self.store = self.enterContext(engine.AcceptanceStore(self.home / 'bridge' / 'state'))
        self.marker = self.store.root / 'cc-auto-v1'
        self.turn = self.project_turn('项目 A', '开启斜杠命令自动同步')

    def new_bridge(self):
        bridge = engine.One(self.store.root, 'unused', None, model=engine.CLI)
        bridge.store = self.store
        bridge.live = True
        self.addCleanup(bridge.close)
        return bridge

    def wait_for_catalog(self, bridge):
        self.assertIsNotNone(bridge.cc_thread)
        bridge.cc_thread.join(3)
        self.assertFalse(bridge.cc_thread.is_alive())

    def project_turn(self, name, prompt):
        project = self.home / name
        project.mkdir(mode=0o700)
        bridge = self.new_bridge()
        state = self.store.state(bridge, str(uuid4()), str(project))
        state.origin, state.pin = project, engine._identity(project)
        turn = engine.Turn(bridge, state, uuid4().hex, prompt, True)
        turn.desktop_proof = True
        return turn

    def test_startup_needs_no_task_or_existing_workbuddy_directory(self):
        self.work.rmdir()
        fresh = self.new_bridge()
        with patch.object(engine.Turn, 'request', side_effect=AssertionError), \
                patch.object(engine, '_cc_global_catalog', return_value=declared('brief')) as probe:
            engine._cc_startup(fresh)
            self.wait_for_catalog(fresh)
            probe.assert_called_once()
        self.assertEqual((fresh.states, fresh.cc_notice), ({}, ''))
        self.assertEqual(self.marker.read_bytes(), engine._identity(self.work).encode('ascii'))
        self.assertEqual({p.name for p in self.commands.iterdir()}, {'cc-brief.md',*NATIVE})
        self.assertFalse((self.turn.st.origin / '.codebuddy').exists())

    def test_every_list_from_a_running_cli_updates_the_menu(self):
        bridge = self.turn.bridge
        names = lambda: {p.name[3:-3] for p in self.commands.iterdir()} - {name[3:-3] for name in NATIVE}
        def packets(*items):
            reader = engine._ChannelReader(SimpleNamespace(stdout=io.BytesIO(b''.join(json.dumps(item).encode()+b'\n' for item in items))))
            reader.on_commands = lambda commands: engine._cc_feed(bridge, commands)
            reader.receive()
        answer = lambda *rows: dict(type='control_response', response=dict(subtype='success',request_id='1',response=dict(pid=1,commands=declared(*rows,**dict(mine='只属于项目')))))
        packets(answer('early'))
        self.assertFalse(self.commands.exists())  # Only after the resident launcher ran.
        with patch.object(engine, '_cc_global_catalog', side_effect=engine.Blocked('private')):
            engine._cc_startup(bridge)
            self.wait_for_catalog(bridge)
        self.assertIn('菜单未更新', bridge.cc_notice)
        self.assertNotIn('private', bridge.cc_notice)
        packets(answer('one','two'))
        self.assertEqual((names(), bridge.cc_notice), ({'one','two'}, ''))
        self.assertIn('/mine', bridge.cc_rows)
        packets(answer('one','two'), dict(type='system',subtype='commands_changed',commands=declared('two','three')))
        self.assertEqual(names(), {'two','three'})
        with patch.object(engine, '_cc_write', side_effect=AssertionError):
            packets(answer('two','three'), dict(type='system',subtype='status',commands=None))
        with patch.object(engine, '_cc_write', side_effect=PermissionError('private')):
            packets(answer('four'))
        self.assertIn('无法写入用户命令目录', bridge.cc_notice)
        self.turn.prompt = '命令'
        self.assertIn('- `/four`　说明 four', self.turn.execute())

    def test_incomplete_command_is_not_published_and_can_be_retried(self):
        target = self.commands / 'cc-brief.md'
        pin = engine._identity(self.work)
        fdopen = os.fdopen

        def interrupt(fd, mode):
            with fdopen(fd, mode) as stream:
                stream.write(b'---\ndescripti')
            raise OSError('interrupted write')

        rows = {'/brief': ('说明', '', False)}
        with patch.object(os, 'fdopen', side_effect=interrupt), self.assertRaises(OSError):
            engine._cc_write(self.work, pin, rows, user=True)
        self.assertEqual(list(self.commands.iterdir()), [])
        for rows in (rows, {'/brief': ('新说明', '', False)}):
            engine._cc_write(self.work, pin, rows, user=True)
            self.assertEqual(target.read_bytes(), engine._cc_template('/brief', *rows['/brief'][:2]))
            self.assertEqual(list(self.commands.iterdir()), [target])
        self.assertEqual(target.stat().st_nlink, 1)

    def test_command_created_during_publish_wins(self):
        target = self.commands / 'cc-brief.md'
        operation = 'rename' if os.name == 'nt' else 'link'
        publish = getattr(os, operation)

        def race(*args, **kwargs):
            with target.open('xb') as f:
                f.write(b'personal command')
            return publish(*args, **kwargs)

        with patch.object(os, operation, side_effect=race) as attempt:
            engine._cc_write(self.work, engine._identity(self.work), {'/brief': ('', '', False)}, user=True)
            attempt.assert_called_once()
        self.assertEqual(list(self.commands.iterdir()), [target])
        self.assertEqual(target.read_bytes(), b'personal command')

    def test_a_failure_never_ends_the_reader_and_a_new_profile_just_works(self):
        bridge = self.turn.bridge
        with patch.object(engine, '_cc_global_catalog', return_value=declared('brief')):
            engine._cc_startup(bridge)
            self.wait_for_catalog(bridge)
        self.work.rename(self.home / 'previous')
        engine._cc_feed(bridge, declared('later'))
        self.assertIn('菜单未更新', bridge.cc_notice)
        self.work.mkdir(mode=0o700)
        # The same service after a hot reload.
        bridge = self.new_bridge()
        engine._cc_feed(bridge, declared('later'))
        self.assertTrue((self.commands / 'cc-later.md').is_file())
        self.assertFalse((self.home / 'previous/commands/cc-later.md').exists())
        self.assertFalse(bridge.cc_notice)

    def test_the_user_can_stop_and_resume_the_updates(self):
        self.work.rmdir()
        bridge = self.turn.bridge
        def send(prompt):
            self.turn.prompt = prompt
            return self.turn.execute()
        with patch.object(engine, '_cc_global_catalog', return_value=declared('brief')) as probe:
            for field in ('can_ask','desktop_proof'):
                with patch.object(self.turn, field, False):
                    self.assertIn('主聊天框', send(engine._CC_OFF))
            self.assertIn('已停止更新', send(engine._CC_OFF))
            for item in (bridge, self.new_bridge()):
                engine._cc_startup(item)
                engine._cc_feed(item, declared('late'))
            probe.assert_not_called()
            self.assertEqual(self.marker.read_bytes(), b'off')
            self.assertFalse(self.work.exists())
            self.assertIn('已开启', send(engine._CC_ON))
            self.wait_for_catalog(bridge)
        self.assertTrue((self.commands / 'cc-brief.md').is_file())

    def test_slow_startup_does_not_duplicate_the_probe(self):
        bridge = self.turn.bridge
        manager = SimpleNamespace(active=0, one=bridge)
        entered, release = threading.Event(), threading.Event()
        def slow(task):
            entered.set()
            release.wait(5)
            return declared('brief')
        with patch.object(engine, '_cc_global_catalog', side_effect=slow) as probe:
            try:
                engine._cc_startup(bridge)
                self.assertTrue(entered.wait(2))
                self.assertTrue(host.Manager.busy(manager))
                self.assertIn('后台', bridge.cc_notice)
                self.assertIn('已开启', engine._cc_sync(self.turn, engine._CC_ON))
                probe.assert_called_once()
            finally:
                release.set()
            self.wait_for_catalog(bridge)
        self.assertFalse(host.Manager.busy(manager))
        self.assertTrue((self.commands / 'cc-brief.md').is_file())
        self.assertFalse(bridge.cc_notice)

    def test_a_timeout_is_retried_once(self):
        for errors, notice in (([engine._CatalogTimeout('version'), declared('brief')], ''),
                               ([engine._CatalogTimeout('version'), engine._CatalogTimeout('initialize')], '读取命令清单超时'),
                               ([[]], '无法读取 Claude Code 的命令清单')):
            bridge = self.new_bridge()
            with self.subTest(notice=notice), patch.object(engine, '_cc_global_catalog', side_effect=errors) as probe:
                engine._cc_startup(bridge)
                self.wait_for_catalog(bridge)
                self.assertEqual(probe.call_count, len(errors))
                self.assertEqual(notice in bridge.cc_notice, True)
        self.assertTrue((self.commands / 'cc-brief.md').is_file())

    def test_disable_cancels_inflight_probe_without_stopping_the_service(self):
        bridge = self.turn.bridge
        stop, entered = threading.Event(), threading.Event()
        def slow(task):
            entered.set()
            task.cancel.wait(5)
            return declared('late')
        with patch.object(engine, '_cc_global_catalog', side_effect=slow):
            engine._cc_startup(bridge, stop)
            self.assertTrue(entered.wait(2))
            engine._cc_sync(self.turn, engine._CC_OFF)
            self.wait_for_catalog(bridge)
        self.assertFalse(stop.is_set())
        self.assertTrue(bridge.cc_cancel.is_set())
        self.assertEqual(self.marker.read_bytes(), b'off')
        self.assertFalse(bridge.cc_notice)
        self.assertFalse((self.commands / 'cc-late.md').exists())

    def test_shutdown_cancels_and_joins_the_probe(self):
        bridge = self.turn.bridge
        entered = threading.Event()
        def slow(task):
            entered.set()
            task.cancel.wait(5)
            return declared('late')
        with patch.object(engine, '_cc_global_catalog', side_effect=slow) as probe:
            engine._cc_startup(bridge)
            self.assertTrue(entered.wait(2))
            bridge.close()
            self.assertFalse(bridge.cc_thread.is_alive())
            engine._cc_startup(bridge)
            probe.assert_called_once()
        self.assertFalse(self.commands.exists())

    def test_nonstandard_profile_never_receives_default_commands(self):
        self.work.rmdir()
        with patch.dict(os.environ, WORKBUDDY_CONFIG_DIR=str(self.turn.st.origin)), \
                patch.object(engine, '_cc_global_catalog') as probe:
            bridge = self.new_bridge()
            engine._cc_startup(bridge)
            probe.assert_not_called()
            self.assertIn('用户命令目录', bridge.cc_notice)
        self.assertFalse(self.work.exists())
        self.assertFalse((self.turn.st.origin / 'commands').exists())

    def test_catalog_timeout_counts_only_initialization(self):
        # Exercise the real RPC loop as well as the outer probe. A second,
        # shorter deadline inside rpc() must not cut off the 60s budget.
        now = [100.]
        for startup, handshake in [(1.55, 2.), (29., 59.), (1., 60.)]:
            def start(job, turn, root):
                now[0] += startup
                turn.check()
                job.turn, job.st, job.session, job.native_tools = turn, turn.st, None, False
                job.request = Mock(return_value='init')
                def receive(timeout):
                    if job.inbox.get.call_count == 1:
                        now[0] += handshake
                        raise engine.queue.Empty()
                    return dict(type='control_response', response=dict(request_id='init',
                                subtype='success', response=dict(commands=[dict(name='brief')])))
                job.inbox = Mock()
                job.inbox.get.side_effect = receive

            with self.subTest(startup=startup, handshake=handshake), \
                    patch.object(engine.time, 'monotonic', side_effect=lambda: now[0]), \
                    patch.object(engine.Native, '__init__', start), \
                    patch.object(engine.Native, 'close') as close:
                if handshake >= 60:
                    with self.assertRaisesRegex(engine._CatalogTimeout, '60 秒') as result:
                        engine._cc_global_catalog(self.turn)
                    self.assertEqual(result.exception.stage, 'initialize')
                else:
                    self.assertEqual(engine._cc_global_catalog(self.turn), [dict(name='brief')])
                close.assert_called_once()

    def test_catalog_has_the_commands_of_the_user_and_of_no_project(self):
        self.turn.st.session = str(uuid4())
        with patch.object(engine, 'cli_env', return_value={}) as env, \
                patch.object(engine.winproc, 'cli_version', return_value='2.1.278') as version, \
                patch.object(engine.winproc, 'claude_command', return_value=['unused']), \
                patch.object(engine.winproc, 'spawn') as spawn, \
                patch.object(engine.threading.Thread, 'start'), patch.object(engine.Native, 'close'), \
                patch.object(engine.Native, 'handshake', return_value=declared('brief')):
            self.assertEqual(engine._cc_global_catalog(self.turn), declared('brief'))
        self.assertTrue(env.call_args.args[1])  # The same environment as a trusted project.
        self.assertEqual(version.call_args.kwargs['timeout'], 30)
        argv, cwd = spawn.call_args.args[0], spawn.call_args.kwargs['cwd']
        for option in ('--resume','--safe-mode','--setting-sources'):
            self.assertNotIn(option, argv)
        self.assertEqual(argv[argv.index('--tools') + 1], '')
        self.assertEqual(json.loads(argv[argv.index('--settings') + 1]), dict(disableAllHooks=True))
        self.assertIn('--strict-mcp-config', argv)
        self.assertIn(self.store.root, cwd.parents)
        self.assertFalse(cwd.exists())


if __name__ == '__main__':
    unittest.main()
