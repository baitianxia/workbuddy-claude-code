"""One real Claude Code CLI (no desktop) calling a loopback-only API stub."""
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from uuid import uuid4

HERE = Path(__file__).resolve().parent
APP = HERE.parent / 'windows/app'
MODEL = 'wb-local-fixture-v1'
FIRST, SECOND = 'WBCASE-001', 'WBCASE-002'
ANSWER1, ANSWER2 = 'WB-ALPHA-9124', 'WB-BETA-2743'


class Api(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        import gzip
        raw = self.rfile.read(int(self.headers['Content-Length']))
        if self.headers.get('Content-Encoding') == 'gzip':
            raw = gzip.decompress(raw)
        req = json.loads(raw)
        if '/count_tokens' in self.path:
            body = b'{"input_tokens":123}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            # The client cancels speculative token counts once streaming starts.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.end_headers()
                self.wfile.write(body)
            return
        if self.path.split('?',1)[0] != '/v1/messages':
            self.send_error(404)
            return
        messages = [row for row in req['messages'] if row.get('role') in ('assistant','user')]
        last = json.dumps(messages[-1])
        history = json.dumps(messages[:-1])
        answer = ANSWER2 if SECOND in last else ANSWER1 if FIRST in last else 'A title'
        self.server.requests.append((req.get('model'), answer, bool(req.get('stream')),
                                     FIRST in history and ANSWER1 in history,
                                     self.headers.get('x-api-key') == 'local-fixture'))
        initial = dict(id='msg_' + uuid4().hex, type='message', role='assistant', model=req['model'],
                       content=[], stop_reason=None, stop_sequence=None,
                       usage=dict(input_tokens=318, output_tokens=1))
        self.send_response(200)
        if not req.get('stream'):
            initial.update(content=[dict(type='text', text=answer)], stop_reason='end_turn')
            body = json.dumps(initial).encode()
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self.end_headers()
        def event(name, **fields):
            packet = json.dumps(dict(type=name, **fields))
            self.wfile.write(f'event: {name}\ndata: {packet}\n\n'.encode())
            self.wfile.flush()
        event('message_start', message=initial)
        event('content_block_start', index=0, content_block=dict(type='text', text=''))
        for token in (answer[:4], answer[4:]):
            event('content_block_delta', index=0, delta=dict(type='text_delta', text=token))
        event('content_block_stop', index=0)
        event('message_delta', delta=dict(stop_reason='end_turn', stop_sequence=None),
              usage=dict(input_tokens=318, output_tokens=10))
        event('message_stop')


class Channel:
    def __init__(self):
        self.sent = []
        self.until = time.monotonic()+45

    def emit(self, text):
        self.sent.append(text)

    def check(self):
        if time.monotonic() >= self.until:
            raise TimeoutError('fixture deadline')


def exercise(root, exe, url, requests):
    expected = os.environ.get('WB_EXPECTED_CLI')
    home = root/'home'
    home.mkdir(mode=0o700)
    cfg = home/'.claude'
    cfg.mkdir(mode=0o700)
    settings = cfg/'settings.json'
    cfg_fields = dict(env=dict(ANTHROPIC_API_KEY='local-fixture', ANTHROPIC_BASE_URL=url))
    if '--env-settings' in sys.argv:
        cfg_fields['env']['ANTHROPIC_MODEL'] = MODEL
    else:
        cfg_fields['model'] = MODEL
    settings.write_text(json.dumps(cfg_fields))
    original = settings.read_bytes()
    # Deliberately use a closed loopback endpoint and wrong token as the process
    # default; the stub can only be reached using values from settings.json.
    env = dict(HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(cfg),
               PATH='/usr/local/bin:/bin:/usr/bin', TMPDIR=str(root), TMP=str(root), TEMP=str(root),
               ANTHROPIC_BASE_URL='http://127.0.0.1:1', ANTHROPIC_API_KEY='invalid-fixture',
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', DISABLE_AUTOUPDATER='1',
               DISABLE_TELEMETRY='1', DISABLE_ERROR_REPORTING='1',
               HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1',
               NO_PROXY='localhost,127.0.0.1')
    if os.name=='nt':
        for name in ('SystemRoot','WINDIR','ProgramFiles','ProgramW6432','ComSpec','PATH','PATHEXT'):
            if name in os.environ:env[name]=os.environ[name]
        env.update(APPDATA=str(home/'AppData/Roaming'),LOCALAPPDATA=str(home/'AppData/Local'))
        for name in ('APPDATA','LOCALAPPDATA'):Path(env[name]).mkdir(parents=True,exist_ok=True)
    with patch.dict(os.environ, env, clear=True), contextlib.chdir(root):
        sys.path.insert(0, str(APP))
        import winproc, engine
        real_spawn = winproc.spawn
        import subprocess
        version = subprocess.check_output(winproc.claude_command(exe)+['--version'], text=True, timeout=12).strip()
        print('CLI',version,flush=True)
        if expected:
            assert version.split()[0] == expected, version
        calls = []
        def checked(args, **options):
            child = options['env']
            assert args[:len(winproc.claude_command(exe))] == winproc.claude_command(exe)
            assert Path(options['cwd']).is_relative_to(root)
            assert Path(child['HOME']).is_relative_to(root)
            assert Path(child['CLAUDE_CONFIG_DIR']) == cfg
            assert child['ANTHROPIC_BASE_URL'] == 'http://127.0.0.1:1'
            assert child['ANTHROPIC_API_KEY'] == 'invalid-fixture'
            assert child['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'] == '1'
            assert '--model' not in args and 'ANTHROPIC_MODEL' not in child
            assert all('qwen' not in arg.lower() for arg in args)
            assert '--strict-mcp-config' in args
            assert args[args.index('--setting-sources')+1] == 'user'
            calls.append('--resume' in args)
            return real_spawn(args, **options)
        sessions = root/'bridge'
        sessions.mkdir(mode=0o700)
        bridge = engine.One(sessions, exe, port=None, model='Claude Code')
        def talk(i, text):
            channel = Channel()
            headers = {'X-Conversation-ID':'fixture', 'X-Conversation-Request-ID':f'turn-{i}'}
            body = {'model':engine.LABEL,'messages':[dict(role='user',content=text)],
                    'tools':[dict(function=dict(name='AskUserQuestion'))]}
            result, ask = bridge.dispatch(headers, body, channel)
            print(f'turn {i}: {result[:220]}', flush=True)
            assert not ask and result
            assert 'qwen' not in result.lower()
            return result
        with patch.object(winproc, 'spawn', checked):
            try:
                assert ANSWER1 in talk(1, FIRST)
                state = bridge.states['fixture']
                sid = state.session
                assert sid
                assert ANSWER2 in talk(2, SECOND)
                assert state.session == sid
                assert MODEL in talk(3, '模型状态')
                assert MODEL in talk(4, '/context')
                assert state.session == sid
                assert calls[:2] == [False, True], calls
                assert any(m == MODEL and a == ANSWER1 and streamed and key
                           for m,a,streamed,prior,key in requests),requests
                assert any(m == MODEL and a == ANSWER2 and streamed and prior and key
                           for m,a,streamed,prior,key in requests),requests
                assert settings.read_bytes() == original
                if version.split()[0] == '2.1.77':
                    assert sid in state.legacy_sessions
                    (transcript,) = (cfg/'projects').glob('*/'+sid+'.jsonl')
                else:
                    transcript = cfg/'projects'/engine.project_key(state.base)/(sid+'.jsonl')
                assert transcript.is_file() and ANSWER2 in transcript.read_text(encoding='utf-8')
                assert '已在该会话中' in talk(5, '/resume '+sid)
                print('OK: real CLI, loopback stub, settings, streaming, resume with prior turns, status and /context')
            finally:
                print('Loopback requests:',len(requests),flush=True)
                bridge.close()


def main():
    if os.name=='nt':
        sys.path.insert(0,str(APP))
        import winproc
        exe = winproc.binary('claude')
    else:
        exe = shutil.which('claude')
    assert exe and Path(exe).is_absolute()
    with ThreadingHTTPServer(('127.0.0.1',0), Api) as server, tempfile.TemporaryDirectory() as tmp:
        server.requests = []
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            exercise(Path(tmp).resolve(), exe, f'http://127.0.0.1:{server.server_port}', server.requests)
        finally:
            server.shutdown()
            worker.join()


if __name__ == '__main__':
    main()
