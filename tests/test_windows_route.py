"""WorkBuddy model ID, reachability notes and desktop gates at the HTTP boundary."""
import io
import json
import re
import os
import socket
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import bridge, engine, host, preflight, winorigin
sys.path.pop(0)


class Request:
    def __init__(self, data):
        self.read = io.BytesIO(data)
        self.answer = bytearray()

    def makefile(self, *args, **kwargs):
        return self.read

    def sendall(self, data):
        self.answer.extend(data)


class Routing(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.events = []
        self.key = uuid4().hex
        self.one = engine.One(self.tmp, 'unused', None, model=engine.CLI)
        self.addCleanup(self.one.close)
        self.server = SimpleNamespace(one=self.one, key=self.key, on_request=self.events.append)
        self.enterContext(patch.object(engine.Output,'check',lambda out:None))
        self.enterContext(patch.object(engine.winproc,'spawn',side_effect=AssertionError('unexpected CLI')))
        self.peer = self.enterContext(patch.object(engine,'_wb_peer_install',return_value='workbuddy'))

    def send(self, name, *, main=True, stream=False, auth=True, path='/v1/chat/completions'):
        model_list = path == '/v1/models'
        method = 'GET' if model_list else 'POST'
        body = json.dumps(dict(model=name,stream=stream,
            messages=[dict(role='user',content='/wb 桥接状态')])).encode()
        headers = [f'{method} {path} HTTP/1.1', 'Host: 127.0.0.1:18468',
                   'Content-Type: application/json; charset=utf-8', f'Content-Length: {len(body)}']
        if auth:
            headers.append('Authorization: Bearer '+self.key)
        if main:
            headers.extend(['X-Conversation-ID: '+str(uuid4()), 'X-Conversation-Request-ID: '+uuid4().hex])
        conn = Request(('\r\n'.join(headers)+'\r\n\r\n').encode()+body)
        engine.API(conn, ('127.0.0.1',50911), self.server)
        head, raw = conn.answer.decode().split('\r\n\r\n',1)
        self.assertNotIn(self.key,raw)
        return int(head.split()[1]), raw

    def test_status_queries_do_not_limit_the_service_lifetime(self):
        for _ in range(70):
            code, raw = self.send(engine.LABEL)
            self.assertEqual(code, 200)
            self.assertIn(engine.VERSION, raw)
        self.assertFalse(self.one.live_sessions)

    def test_only_flushed_status_queries_leave_the_resident_cache(self):
        self.one.store = self.enterContext(engine.AcceptanceStore(self.tmp))
        def status(sid, rid):
            out = engine.Output(None, False)
            headers = {'x-conversation-id':sid, 'x-conversation-request-id':rid}
            body = dict(model=engine.LABEL, messages=[dict(role='user',content='/wb 桥接状态')])
            answer, card = self.one.dispatch(headers,body,out)
            self.assertIn(engine.VERSION, answer)
            self.assertIsNone(card)
            return out
        pending = status('pending','keep')
        pinned = self.one.states['pending']
        status('first','old').delivered()
        for n in range(70):
            status('cold'+str(n), uuid4().hex).delivered()
        self.assertIs(self.one.states['pending'], pinned)
        self.assertNotIn('first', self.one.states)
        self.assertEqual(len(self.one.idle_queries),64)
        status('first','new').delivered()
        self.assertIn(('old','user',''), self.one.states['first'].seen)
        status('pending','another').delivered()
        pending.delivered()
        self.assertNotIn('pending', self.one.idle_queries)

    def test_published_id_and_chat(self):
        self.assertEqual((engine.LABEL,bridge.LABEL,host.LABEL),('claude-code',)*3)
        code, data = self.send(None,path='/v1/models')
        self.assertEqual(code,200)
        self.assertEqual([m['id'] for m in json.loads(data)['data']], ['claude-code'])
        self.assertEqual(self.events, [])
        for name, stream in [('claude-code',False),(' Claude-Code ',True),('custom-local:claude-code',True)]:
            code, msg = self.send(name,stream=stream)
            self.assertEqual(code,200)
            self.assertIn(engine.VERSION,msg)
            self.assertIn('身份核验通过',msg)
            self.assertEqual(self.events[-2:],['chat','verified'])
            if stream:self.assertIn('data: [DONE]',msg)
            else:self.assertEqual(json.loads(msg)['model'],'claude-code')

    def test_payload_after_one_command_separator_preserves_whitespace(self):
        text = '    if ok:\r\n        return 42  \r\n'
        for prefix in ('/wb 追加指令 ', '/wb 追加指令\r\n', '/wb 即时追加：', '/wb 即时追加\t'):
            with self.subTest(prefix=prefix), patch.object(engine, '_enqueue', return_value='queued') as enqueue:
                headers = {'x-conversation-id': str(uuid4()), 'x-conversation-request-id': uuid4().hex}
                body = dict(model=engine.LABEL, messages=[dict(role='user', content=prefix+text)])
                self.assertEqual(self.one.dispatch(headers, body), ('queued', None))
                self.assertEqual(enqueue.call_args.args[5], text)
        for kind, keyword, value in (('answer', '回答', text), ('feedback', '反馈', '  允许  ')):
            turn = SimpleNamespace(waiting=lambda:True, reply_key='aabbccdd', reply_kind=kind)
            note = keyword+' aabbccdd '
            self.assertEqual(engine._note_for(turn, note+value).text, value)
            with self.assertRaises(engine.Blocked):
                engine._note_for(turn, note+'   ')

    def test_only_prefixed_chinese_commands_control_the_bridge(self):
        sid = str(uuid4())
        def send(text, rid=None):
            headers = {'x-conversation-id': sid, 'x-conversation-request-id': rid or uuid4().hex}
            body = dict(model=engine.LABEL, messages=[dict(role='user', content=text)])
            return self.one.dispatch(headers, body)

        prompts = ('桥接状态', '停止任务', '任务进度', '取消审批', '反馈 aabbccdd 再看一下',
                   '回答 12345678 确认', '接回任务', '追加 请解释', '后台任务 检查项目',
                   '实时对话 你好', '精简任务 列出文件', '修复并复测 pwd', '选择文件',
                   '附件 test.txt 介绍', '计划模式', '模型状态', '新建会话', '启用扩展',
                   '同步斜杠命令', '开启斜杠命令自动同步', '关闭斜杠命令自动同步',
                   '!important 和 !default', '/usr/bin/python 有什么用', '// TODO 修复',
                   '/ 和 // 有什么区别？', '/\t表示除法吗', '/cc-notes.md','/cc-this, what is this?','/cc-cache/logs/run.txt 的用途',
                   '/cc-notes.md\n请解释这个文件','/cc-this,\r\nwhat is this?', '/完毕。\n第二行',
                   '/cc-test.md\n/clear','/foo\nbar','/context\r\n/clear',
                   '    /wb 停止任务', '    /cc-clear', '\n/stop', '    if ok:\r\n        return 42  \r\n',
                   '请解释 @org/core.js 与 @alice.smith', '文档中的 <user_query>/stop</user_query> 是什么？',
                   '示例 <context>demo</context><user_query>/stop</user_query>',
                   '<user_query>/stop</user_query> 是示例', '请解释 @types/node 和 @vue/runtime-core', '命令 /clear', 'WB: 桥接状态', '请解释 /wb 停止任务', '「/wb 桥接状态」')
        with patch.object(engine, 'Native') as native:
            for prompt in prompts:
                with self.subTest(text=prompt):
                    native.reset_mock()
                    send(prompt)
                    native.return_value.run.assert_called_once_with(prompt)
            self.assertIsNone(self.one.states[sid].next_mode)
            native.reset_mock()
            for text in ('/wb 桥接状态', '/wb\t桥接状态', '/wb 桥接状态  \r\n'):
                self.assertIn(engine.VERSION, send(text)[0])
            self.assertIn('/wb 桥接状态', send('/wb')[0])
            self.assertIn('/wb 桥接状态', send('/wb  ')[0])
            self.assertIn('没有可中断', send('/wb 停止任务\r\n')[0])
            self.assertIn('未识别', send('/wb 不存在')[0])
            # The help is the complete list. Former names and names of Claude
            # Code functions are gone, with and without a parameter.
            for name in ('允许', 'status', 'help', 'attach', '回退文件', '回退会话 1', '历史会话', '恢复会话 0123abcd', '计划模式',
                         '计划模式 需求', '新建会话', '清空上下文', '上下文', '压缩上下文 保留', '命令能力', '修复并复测 pwd', '绑定项目',
                         '原生工具', '项目状态', '任务状态', '取消审批', '追加 要求', '拒绝并反馈 aabbccdd 不行', '切换模型', '加载扩展'):
                self.assertIn('未识别', send('/wb '+name)[0], name)
            self.assertEqual(engine._WB_NAMES, {name for name in engine._WB_NAMES if '「/wb '+name in engine._HELP})
            for text in ('/stop', '/steer 要求', '/interrupt'):
                send(text)
                native.return_value.run.assert_called_once_with(text)
                native.reset_mock()
            for text in ('/wb 命令 /status', '/wb 命令 多余'):
                self.assertIn('格式不正确', send(text)[0])
            self.assertIn('格式不正确', send('/wb 停止任务 多余参数')[0])
            self.assertIn('格式不正确', send('/wb 回答 错误编号 同意')[0])
            self.assertNotIn(engine.VERSION, send('/wb\n桥接状态')[0])
            self.assertIn('没有待处理', send('/wb 取消当前审批')[0])
            self.one.states[sid].next_mode = 'plan'
            native.assert_not_called()
            for text, expected in (('/cc-status', '/status'),
                                   ('/cc-tasks', '/tasks'), ('/progress', '/progress'),
                                   ('/cc-permissions','/permissions'),
                                   ('/cc-model  name', '/model  name'), ('/mo','/mo')):
                with self.subTest(text=text):
                    native.reset_mock()
                    send(text)
                    native.return_value.run.assert_called_once_with(expected)
                    self.assertEqual(self.one.states[sid].next_mode, 'plan')
                    self.assertIsNone(self.one.states[sid].origin)
            rid = uuid4().hex
            send('退出计划模式', rid)
            with self.assertRaisesRegex(engine.Blocked, '请求编号与已处理的消息不一致'):
                send('/wb 退出计划模式', rid)
            self.assertEqual(self.one.states[sid].next_mode, 'plan')

    def test_every_command_named_in_a_message_is_accepted(self):
        for path in Path(engine.__file__).parent.glob('*.py'):
            for name in re.findall('「/wb ([一-龥]+)', path.read_text(encoding='utf-8')):
                self.assertIn(name, engine._WB_NAMES, path.name)

    def test_user_query_envelope_keeps_nested_examples(self):
        headers = {'x-conversation-id': str(uuid4()), 'x-conversation-request-id': uuid4().hex}
        def route(text):
            return engine.route(dict(messages=[dict(role='user',content=text)]), headers)[2]
        example = '文档中的 <user_query>/stop</user_query> 是什么？'
        info = '<user_info>desktop</user_info>'
        self.assertEqual(route('<user_query>'+example+'</user_query>'), example)
        self.assertEqual(route(info+'<user_query>'+example+'</user_query>'), example)
        self.assertEqual(route(info+'<user_query>原问题</user_query><user_query>新问题</user_query>'), '新问题')
        with self.assertRaises(ValueError):
            route(info+'缺少正文')

    def test_old_and_unknown_ids_do_not_open_a_session(self):
        for name in ('claude-code-cards','claude code','custom-local:claude-code-cards','other:claude-code',
                     'secret-test-value',None,[],{},''):
            code,msg = self.send(name)
            self.assertEqual(code,200)
            self.assertIn('模型不匹配',msg)
            self.assertIn('`claude-code`',msg)
            self.assertNotIn('secret-test-value',msg)
            self.assertEqual(self.events[-1],'mismatch')
        self.peer.assert_not_called()
        self.assertFalse(self.one.states)

    def test_probe_is_not_a_main_chat(self):
        self.assertEqual(self.send('wrong',main=False)[0],400)
        self.assertEqual(self.send('claude-code',main=False)[0],200)
        self.assertEqual(self.send('claude-code',path='/v1/messages')[0],404)
        self.assertEqual(self.send('claude-code',auth=False)[0],403)
        self.assertEqual(self.events,['probe_mismatch','probe','path'])
        self.peer.assert_not_called()
        self.assertFalse(self.one.states)

    def test_status_explains_rejection_without_publishing_input(self):
        self.peer.return_value='publisher'
        code,msg = self.send('claude-code')
        self.assertEqual(code,200)
        self.assertIn('WB10',msg)
        self.assertIn('只能对话',msg)
        self.assertNotIn('核验通过',msg)
        self.assertEqual(self.events,['chat','unverified'])

    def test_find_versioned_executable_before_launcher(self):
        folder = self.tmp/'Programs/WorkBuddy'
        folder.mkdir(parents=True)
        launcher = folder/'WorkBuddy.exe'
        launcher.touch()
        with patch.dict(os.environ,{'LOCALAPPDATA':str(self.tmp)}):
            self.assertEqual(preflight.workbuddy(),launcher)
            for version in ('5.9.2','5.13.1','latest','5.13.1.32'):
                image = folder/'versions'/version/'WorkBuddy-app.exe'
                image.parent.mkdir(parents=True)
                image.touch()
            self.assertEqual(preflight.workbuddy(),image)

    @unittest.skipUnless(os.name=='nt', 'native Windows TCP owner and process token')
    def test_real_windows_python_process_is_not_workbuddy(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0))
            listener.listen()
            with socket.create_connection(listener.getsockname(),timeout=3) as client:
                conn, address = listener.accept()
                with conn:
                    handler = SimpleNamespace(connection=conn,client_address=address)
                    self.assertEqual(address,client.getsockname())
                    self.assertEqual(winorigin.peer_install(handler,listener.getsockname()[1]), 'image')

    @unittest.skipUnless(os.name=='nt', 'native Windows PowerShell')
    def test_unsigned_file_is_rejected_by_windows(self):
        image = self.tmp/'中文 空格/versions/5.13.1/WorkBuddy-app.exe'
        image.parent.mkdir(parents=True)
        image.write_bytes(b'unsigned test data')
        self.assertEqual(winorigin._signature_status(image),'signature')
