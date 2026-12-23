"""WorkBuddy model ID, reachability notes and desktop gates at the HTTP boundary."""
import io
import json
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
        self.enterContext(patch.object(engine,'_WIN_ORIGIN',True))
        self.enterContext(patch.object(engine.Output,'check',lambda out:None))
        self.enterContext(patch.object(engine.winproc,'spawn',side_effect=AssertionError('unexpected CLI')))
        self.peer = self.enterContext(patch.object(engine,'_wb_peer_install',return_value='workbuddy'))

    def send(self, name, *, main=True, stream=False, auth=True, path='/v1/chat/completions'):
        model_list = path == '/v1/models'
        method = 'GET' if model_list else 'POST'
        body = json.dumps(dict(model=name,stream=stream,
            messages=[dict(role='user',content='桥接状态')])).encode()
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
        self.assertIn('仅对话',msg)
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
