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
WRITE_CASE, ALLOW_CASE = 'WBCASE-003-WRITE', 'WBCASE-004-WRITE'
WRITE_DIRS = {WRITE_CASE:'Empty folder', ALLOW_CASE:'Preauthorized'}
WRITTEN = 'WB-WRITTEN-7824'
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
        if ALLOW_CASE in history and 'tool_result' in last:
            answer = WRITTEN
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
        stop = 'end_turn'
        write = next((key for key in WRITE_DIRS if key in last and key not in history), None)
        if write:
            # Each case writes only in its own disposable workspace.
            # Never use text received from a caller as a filesystem path.
            tool = dict(type='tool_use',id='toolu_'+uuid4().hex,name='Write',input={})
            target = self.server.documents/WRITE_DIRS[write]/'fixture.txt'
            args = dict(file_path=str(target),content='fixture data')
            event('content_block_start', index=1, content_block=tool)
            event('content_block_delta', index=1, delta=dict(type='input_json_delta',partial_json=json.dumps(args)))
            event('content_block_stop', index=1)
            stop = 'tool_use'
        event('message_delta', delta=dict(stop_reason=stop, stop_sequence=None),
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


def workspaces(engine, bridge, home, launched, *, preauthorized=False):
    """Synthetic WorkBuddy requests, genuine CLI, and independent empty folders."""
    from types import SimpleNamespace
    import winorigin
    work = home/'.workbuddy'
    proof = work/'file-tree-manifests'
    handler = SimpleNamespace(allowed=lambda:True, server=SimpleNamespace(key='x'*43))
    def send(headers,body):
        out = engine.Output(handler, False)
        out.check = lambda: None
        return bridge.dispatch(headers, body, out)
    with contextlib.ExitStack() as stack:
        for name,value in (('_WIN_ORIGIN',True),('REAL_HOME',home),('REAL_PROOF_ROOT',proof),
                           ('_wb_peer_install',lambda handler:'workbuddy')):
            stack.enter_context(patch.object(engine, name, value))
        cases = [(WRITE_DIRS[ALLOW_CASE],ALLOW_CASE,WRITTEN)] if preauthorized else [
            ('会议记录',FIRST,ANSWER1), (WRITE_DIRS[WRITE_CASE],SECOND,ANSWER2)]
        folders = [home/'Documents'/label for label,_,_ in cases]
        if os.name != 'nt':
            # The Windows CI job uses the real Windows path and ACL checks.
            paths = {str(folder):folder for folder in folders}
            stack.enter_context(patch.object(winorigin,'windows_path',lambda s:s if s in paths else None))
            stack.enter_context(patch.object(engine,'_real_root',lambda s,b:paths.get(s)))
        before = len(launched)
        session_ids = set()
        for folder, (_,text,expected) in zip(folders,cases):
            folder.mkdir(parents=True,mode=0o700)
            sid, rid = str(uuid4()), uuid4().hex
            (work/'workspace/sessions'/sid).mkdir(parents=True,mode=0o700)
            log = work/'projects'/folder.name/(sid+'.jsonl')
            log.parent.mkdir(parents=True,mode=0o700)
            record = dict(type='message',role='user',cwd=str(folder),sessionId=sid,
                          providerData=dict(startsNewUserRequest=True,conversationRequestId=rid))
            log.write_bytes(json.dumps(record).encode()+b'\n')
            headers = {'x-conversation-id':sid,'x-conversation-request-id':rid}
            body = dict(model=engine.LABEL,tools=[dict(function=dict(name='AskUserQuestion'))],
                        messages=[dict(role='system',content=f'<env>\nWorking directory: {folder}\n</env>'),
                                  dict(role='user',content=text)])
            result,card = send(headers,body)
            assert card and len(launched)==before, result
            question, = json.loads(card['function']['arguments'])['questions']
            assert question['header']=='项目授权' and str(folder) in question['question']
            assert [o['label'] for o in question['options']] == ['仅对话','只读','跟随 Claude Code']
            mode = '只读' if text == FIRST else '跟随 Claude Code'
            target = folder/'fixture.txt'
            assert not target.exists()
            body['messages'].extend([dict(role='assistant',tool_calls=[card]),
                dict(role='tool',tool_call_id=card['id'],content=' · '+question['question']+' → '+mode)])
            result,card = send(headers,body)
            assert not card and expected in result, result
            assert launched[before:]==[folder], launched[before:]
            assert bridge.states[sid].session
            assert bridge.states[sid].mode == mode
            session_ids.add(bridge.states[sid].session)
            before = len(launched)
            if text == ALLOW_CASE:
                assert target.read_text(encoding='utf-8').strip() == 'fixture data'
                print('OK: CLI preauthorized Write completed without another WorkBuddy card')
            elif text == SECOND:
                assert not target.exists()
                rid = uuid4().hex
                headers['x-conversation-request-id'] = rid
                record['providerData']['conversationRequestId'] = rid
                with log.open('ab') as history:
                    history.write(json.dumps(record).encode()+b'\n')
                body['messages'] = [body['messages'][0],dict(role='user',content=WRITE_CASE)]
                preview,card = send(headers,body)
                assert card and target.name in preview, preview
                assert launched[before:]==[folder] and not target.exists()
                question, = json.loads(card['function']['arguments'])['questions']
                assert question['header']=='修改审批', question
                assert [o['label'] for o in question['options']] == ['拒绝','仅允许本次','拒绝并反馈']
                body['messages'].extend([dict(role='assistant',tool_calls=[card]),
                    dict(role='tool',tool_call_id=card['id'],content=' · '+question['question']+' → 拒绝')])
                result,card = send(headers,body)
                assert not card and '拒绝' in result, result
                assert not target.exists()
                print('OK: CLI requested Write approval, refusal left no file')
        assert len(session_ids)==len(cases)
        if not preauthorized:
            print('OK: separate WorkBuddy tasks, approval before CLI spawn, exact working directories and separate sessions')


def exercise(root, exe, url, requests):
    expected = os.environ.get('WB_EXPECTED_CLI')
    home = root/'home'
    home.mkdir(mode=0o700)
    cfg = home/'.claude'
    cfg.mkdir(mode=0o700)
    settings = cfg/'settings.json'
    cfg_fields = dict(env=dict(ANTHROPIC_API_KEY='local-fixture', ANTHROPIC_BASE_URL=url))
    cfg_fields['permissions'] = dict(allow=['Bash','Read'])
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
        calls, launched = [], []
        active_cfg = cfg
        def checked(args, **options):
            child = options['env']
            assert args[:len(winproc.claude_command(exe))] == winproc.claude_command(exe)
            assert Path(options['cwd']).is_relative_to(root)
            assert Path(child['HOME']).is_relative_to(root)
            assert Path(child['CLAUDE_CONFIG_DIR']) == active_cfg
            assert child['ANTHROPIC_BASE_URL'] == 'http://127.0.0.1:1'
            assert child['ANTHROPIC_API_KEY'] == 'invalid-fixture'
            assert child['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'] == '1'
            assert '--model' not in args and 'ANTHROPIC_MODEL' not in child
            assert all('qwen' not in arg.lower() for arg in args)
            assert '--strict-mcp-config' in args
            assert args[args.index('--setting-sources')+1] == 'user'
            if Path(options['cwd']).name in WRITE_DIRS.values():
                assert '--permission-mode' not in args
                if '--settings' in args:
                    overrides = json.loads(args[args.index('--settings')+1])
                    assert not overrides.get('permissions',{}).get('ask')
            calls.append('--resume' in args)
            launched.append(Path(options['cwd']))
            return real_spawn(args, **options)
        sessions = root/'bridge/state'
        sessions.mkdir(mode=0o700,parents=True)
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
                first_request = len(requests)
                workspaces(engine, bridge, home, launched)
                assert any(a==ANSWER2 and not prior for m,a,streamed,prior,key in requests[first_request:])
                # Use an independent CLI profile so neither case can inherit
                # permission decisions from an earlier conversation.
                active_cfg = home/'allow-write'
                active_cfg.mkdir(mode=0o700)
                allowed = active_cfg/'settings.json'
                profile = dict(cfg_fields,permissions=dict(allow=['Bash','Read','Write']))
                allowed.write_text(json.dumps(profile))
                initial = allowed.read_bytes()
                with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR':str(active_cfg)}):
                    workspaces(engine, bridge, home, launched, preauthorized=True)
                assert allowed.read_bytes() == initial
                assert settings.read_bytes() == original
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
        server.documents = Path(tmp).resolve()/'home/Documents'
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            exercise(Path(tmp).resolve(), exe, f'http://127.0.0.1:{server.server_port}', server.requests)
        finally:
            server.shutdown()
            worker.join()


if __name__ == '__main__':
    main()
