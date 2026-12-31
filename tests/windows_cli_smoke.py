"""One real Claude Code CLI (no desktop) calling a loopback-only API stub."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
APP = HERE.parent / 'windows/app'
MODEL = 'wb-local-fixture-v1'
FIRST, SECOND = 'WBCASE-001', 'WBCASE-002'
ATTACHMENT = 'WB-ATTACH-427'
WRITE_CASE, ALLOW_CASE = 'WBCASE-003-WRITE', 'WBCASE-004-WRITE'
USER_SERVER = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if 'id' not in message:continue
    result = {}
    if message['method'] == 'initialize':
        result = dict(protocolVersion=message['params']['protocolVersion'], capabilities=dict(tools={}),
                      serverInfo=dict(name='user-fixture', version='1'))
    if message['method'] == 'tools/list':
        result = dict(tools=[dict(name='ask', description='fixture', inputSchema=dict(type='object'))])
    if message['method'] == 'tools/call':
        fields = dict(target=dict(type='string', enum=['dev', 'prod']), count=dict(type='integer'))
        print(json.dumps(dict(jsonrpc='2.0', id='form', method='elicitation/create', params=dict(message='Deploy where?',
              requestedSchema=dict(type='object', properties=fields, required=['target'])))), flush=True)
        reply = json.loads(sys.stdin.readline())['result']
        result = dict(content=[dict(type='text', text='FORM '+json.dumps(reply, sort_keys=True))])
    print(json.dumps(dict(jsonrpc='2.0', id=message['id'], result=result)), flush=True)
"""
WRITE_DIRS = {WRITE_CASE:'Empty folder', ALLOW_CASE:'Preauthorized'}
WRITTEN = 'WB-WRITTEN-7824'
MCP_FORM_CASE, AFTER_MCP_FORM = 'WBCASE-012-MCP-FORM', 'WB-MCP-FORM-5518'
MCP_FORM = 'FORM '+json.dumps(dict(action='accept', content=dict(count=3, target='prod')), sort_keys=True)
AFTER_DENIAL = 'WB-CONTINUED-1736'
ANSWER1, ANSWER2 = 'WB-ALPHA-9124', 'WB-BETA-2743'
FORM_CASE, AFTER_FORM = 'WBCASE-005-QUESTIONS', 'WB-ANSWERS-6830'
SKIP_ONE_CASE, AFTER_SKIP_ONE = 'WBCASE-011-SKIP-ONE', 'WB-SKIP-ONE-3653'
SKIP_ONE_ID = 'toolu_'+uuid4().hex
BAD_STREAM, FALLBACK = 'WBCASE-006-BAD-STREAM', 'WB-FALLBACK-4913'
CANCEL_CASE, AFTER_CANCEL = 'WBCASE-007-CANCEL', 'WB-CANCELLED-9052'
SKIP_ALL_CASE = 'WBCASE-008-SKIP-ALL'
NO_CARD_CASE, AFTER_NO_CARD = 'WBCASE-010-NO-CARD', 'WB-CHANNEL-ERROR-6233'
FAILED_INPUT, ADDED_INPUT = 'CASE-A-400', 'CASE-B-OK'
FIRST_ERROR, ADDED_ANSWER = 'WB-A-ERROR', 'WB-B-OK'
REPAIR_CASE, AFTER_REPAIR = 'WBCASE-009-REPAIR', 'WB-REPAIRED-7451'
MOVE_CASE = 'WBCASE-010-MOVE'
REPAIR_IDS = tuple('toolu_'+uuid4().hex for _ in range(4))
BLOCK_ERROR = 'API Error: Content block is not a thinking block'
MALFORMED = 'API Error: The response stream was malformed.'
FORM_ANSWERS = ['Unit, UI, UI, version 3.12','Markdown','👩‍💻 Python, skip_question','Review, 👨‍🔬']
# What WorkBuddy sends back: the text on the buttons, not Claude Code's labels.
FORM_BUTTONS = ['Unit — Check Unit, UI, UI, version 3.12','Markdown — Use Markdown',
                '👩‍💻 Python — Use 👩‍💻 Python, skip_question','Review, 👨‍🔬']
FORM = [
    dict(header='Scope', question='Which checks?', multiSelect=True,
         options=[dict(label=x,description='' if x=='UI' else 'Check '+x) for x in ('Unit','API','UI','Types')]),
    dict(header='Report', question='Report format?', multiSelect=False,
         options=[dict(label=x,description='Use '+x,preview='') for x in ('Markdown','HTML')]),
    dict(header='', question='Languages?\r\nSelect any.', multiSelect=True,
         options=[dict(label=x,description='Use\r\n'+x) for x in ('👩‍💻 Python','Go')]),
    dict(header='Next', question='Next step?', multiSelect=True,
         options=[dict(label=x,description='') for x in ('Review','Build')])]
REPAIR_STEPS = [[], [], [FORM[1]], [
    dict(header='Direction', question='Which direction?', multiSelect=False,
         options=[dict(label=x,description='Choose '+x) for x in ('East','West')])]]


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
        # A CLI may deliver a referenced file in a message of its own.
        sent = json.dumps(req['messages'])
        self.server.delivered = (ATTACHMENT in sent, '"type": "image"' in sent)
        messages = [row for row in req['messages'] if row.get('role') in ('assistant','user')]
        last = json.dumps(messages[-1],ensure_ascii=False)
        history = json.dumps(messages[:-1])
        # A side question is sent together with the message still running.
        if FAILED_INPUT in last and ADDED_INPUT not in last and SECOND not in last and req.get('stream'):
            # Hold the first API request until the addition has actually
            # crossed the CLI's stdin, not just the bridge's HTTP queue.
            self.server.first_pending.set()
            assert self.server.addition_written.wait(15), 'addition never reached CLI stdin'
            body = json.dumps(dict(type='error',error=dict(type='invalid_request_error',
                                                           message=FIRST_ERROR))).encode()
            self.send_response(400)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        answer = ANSWER2 if SECOND in last else ANSWER1 if FIRST in last else 'A title'
        if ADDED_INPUT in last:
            answer = ADDED_ANSWER
        # Claude Code can combine consecutive user messages after an API
        # failure. The next, independent form request must get its own reply.
        if BAD_STREAM in last and FORM_CASE not in last:
            answer = FALLBACK
        if ALLOW_CASE in history and 'tool_result' in last:
            answer = WRITTEN
        if WRITE_CASE in history and 'tool_result' in last:
            answer = AFTER_DENIAL
        if 'FORM {' in last:
            answer = AFTER_MCP_FORM if json.dumps(MCP_FORM)[1:-1] in last else 'unexpected form'
        if FORM_CASE in history and 'tool_result' in last and all(v in last for v in FORM_ANSWERS):
            answer = AFTER_FORM
        if SKIP_ONE_CASE in history and 'tool_result' in last:
            for block in messages[-1]['content']:
                if (isinstance(block,dict) and block.get('type')=='tool_result'
                        and block.get('tool_use_id')==SKIP_ONE_ID and not block.get('is_error')):
                    content = block['content']
                    if (all(FORM_ANSWERS[i] in content for i in (0,2,3))
                            and FORM[1]['question'] not in content and FORM_ANSWERS[1] not in content):
                        answer = AFTER_SKIP_ONE
        # Two malformed calls followed by two separate cards. Advance only
        # after the CLI returns the matching error or actual selection.
        step = 0 if REPAIR_CASE in last and REPAIR_CASE not in history else None
        if REPAIR_CASE in history and 'tool_result' in last:
            for result in messages[-1]['content']:
                if not isinstance(result, dict) or result.get('type') != 'tool_result':
                    continue
                if result.get('tool_use_id') not in REPAIR_IDS:
                    continue
                index = REPAIR_IDS.index(result['tool_use_id'])
                if index < 2 and result.get('is_error') is True and 'InputValidationError' in result['content']:
                    step = index + 1
                elif index == 2 and not result.get('is_error') and 'Markdown' in result['content']:
                    step = 3
                elif index == 3 and not result.get('is_error') and 'West' in result['content']:
                    answer = AFTER_REPAIR
        if (CANCEL_CASE in history or SKIP_ALL_CASE in history or NO_CARD_CASE in history) and 'tool_result' in last:
            # Only the original CLI error result for this exact question
            # unlocks the continuation. A fabricated answer must not pass.
            ids = {b['id'] for b in messages[-2]['content'] if isinstance(b, dict)
                   and b.get('type') == 'tool_use' and b.get('name') == 'AskUserQuestion' and b['id'] not in REPAIR_IDS}
            if any(isinstance(b, dict) and b.get('type') == 'tool_result'
                   and b.get('tool_use_id') in ids and b.get('is_error') is True
                   for b in messages[-1]['content']):
                answer = AFTER_NO_CARD if NO_CARD_CASE in history else AFTER_CANCEL
        if step is not None:
            answer = ''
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
        if answer == FALLBACK:
            # A valid thought, then an invalid thinking delta addressed to
            # a text block. The real CLI decides whether to retry without SSE.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                event('content_block_start', index=0, content_block=dict(type='thinking', thinking='', signature=''))
                event('content_block_delta', index=0, delta=dict(type='thinking_delta', thinking='PRIVATE-FIXTURE'))
                event('content_block_delta', index=0, delta=dict(type='signature_delta', signature='TEST-SIGNATURE'))
                event('content_block_stop', index=0)
                event('content_block_start', index=1, content_block=dict(type='text', text=''))
                event('content_block_delta', index=1, delta=dict(type='thinking_delta', thinking='PRIVATE-FIXTURE'))
                event('content_block_stop', index=1)
                event('message_delta', delta=dict(stop_reason='end_turn'), usage=dict(output_tokens=10))
                event('message_stop')
            return
        if answer:
            event('content_block_start', index=0, content_block=dict(type='text', text=''))
            for token in (answer[:4], answer[4:]):
                event('content_block_delta', index=0, delta=dict(type='text_delta', text=token))
            event('content_block_stop', index=0)
        stop = 'end_turn'
        write = next((key for key in WRITE_DIRS if key in last and 'tool_result' not in last), None)
        question = next((key for key in (FORM_CASE, SKIP_ONE_CASE, CANCEL_CASE, SKIP_ALL_CASE, NO_CARD_CASE)
                         if key in last and key not in history), None)
        if step is not None:
            tool = dict(type='tool_use',id=REPAIR_IDS[step],name='AskUserQuestion',input={})
            args = dict(questions=REPAIR_STEPS[step])
        elif question:
            tid = SKIP_ONE_ID if question==SKIP_ONE_CASE else 'toolu_'+uuid4().hex
            tool = dict(type='tool_use',id=tid,name='AskUserQuestion',input={})
            args = dict(questions=[FORM[1]] if question == CANCEL_CASE else FORM)
        elif write:
            # Each case writes only in its own disposable workspace.
            # Never use text received from a caller as a filesystem path.
            tool = dict(type='tool_use',id='toolu_'+uuid4().hex,name='Write',input={})
            target = self.server.documents/WRITE_DIRS[write]/'fixture.txt'
            args = dict(file_path=str(target),content='fixture data')
        elif MOVE_CASE in last and 'tool_result' not in last:
            tool, args = dict(type='tool_use',id='toolu_'+uuid4().hex,name='Bash',input={}), dict(command='mkdir -p sub && cd sub',description='x')
        elif MCP_FORM_CASE in last and 'tool_result' not in last:
            tool, args = dict(type='tool_use',id='toolu_'+uuid4().hex,name='mcp__user-fixture__ask',input={}), {}
        else:
            tool = None
        if tool:
            index = 1 if answer else 0
            event('content_block_start', index=index, content_block=tool)
            event('content_block_delta', index=index, delta=dict(type='input_json_delta',partial_json=json.dumps(args)))
            event('content_block_stop', index=index)
            stop = 'tool_use'
        event('message_delta', delta=dict(stop_reason=stop, stop_sequence=None),
              usage=dict(input_tokens=318, output_tokens=10))
        event('message_stop')


def menu(name, args):
    """What WorkBuddy 5.13.2 sends for a command picked from its menu with arguments."""
    return (f'<command-message>cc-{name}</command-message> <command-name>/cc-{name}</command-name> '
            f'<command-args>{args}</command-args>\n命令 /{name}\n\nARGUMENTS: {args}')


class Channel:
    def __init__(self):
        self.sent = []
        self.until = time.monotonic()+45

    def emit(self, text):
        self.sent.append(text)

    def check(self):
        if time.monotonic() >= self.until:
            raise TimeoutError('fixture deadline')


@contextlib.contextmanager
def chat_api(engine, bridge):
    """Test the real HTTP handler on loopback. Only desktop identity is simulated."""
    with ThreadingHTTPServer(('127.0.0.1', 0), engine.API) as api, \
            patch.object(engine, 'PORT', api.server_port), \
            patch.object(engine, '_wb_peer_install', return_value='workbuddy'):
        api.one, api.key = bridge, uuid4().hex
        sid = str(uuid4())
        worker = threading.Thread(target=api.serve_forever, daemon=True)
        worker.start()

        def post(body, rid, mid=None):
            headers = {'Authorization': 'Bearer '+api.key, 'Content-Type': 'application/json',
                       'X-Agent-Type':'main', 'X-Conversation-ID':sid, 'X-Conversation-Request-ID':rid}
            if mid:headers['X-Conversation-Message-ID']=mid
            with contextlib.closing(HTTPConnection(*api.server_address, timeout=45)) as conn:
                conn.request('POST', '/v1/chat/completions', json.dumps(dict(body,stream=True)), headers)
                response = conn.getresponse()
                assert response.status == 200 and response.headers.get_content_type() == 'text/event-stream'
                wire = response.read().decode('utf-8')
            assert wire.rstrip().endswith('data: [DONE]') and wire.count('data: [DONE]') == 1
            assert api.key not in wire
            choices = [json.loads(line[6:])['choices'][0] for line in wire.splitlines() if line.startswith('data: {')]
            deltas = [choice['delta'] for choice in choices]
            cards = [card for delta in deltas for card in delta.get('tool_calls', [])]
            assert len(cards) <= 1
            assert [c['finish_reason'] for c in choices if c.get('finish_reason')] == ['tool_calls' if cards else 'stop']
            return ''.join(d.get('content','') for d in deltas), cards[0] if cards else None, deltas

        try:
            yield sid, post
        finally:
            api.shutdown()
            worker.join()


def grouped_questions(engine, post, launched):
    before = len(launched)
    rid = uuid4().hex
    body = dict(model=engine.LABEL, tools=[dict(function=dict(name='AskUserQuestion'))],
                messages=[dict(role='user',content=FORM_CASE)])
    text, card, deltas = post(body, rid)
    assert card and card['function']['name']=='AskUserQuestion', text
    questions = json.loads(card['function']['arguments'])['questions']
    assert [q['multiSelect'] for q in questions]==[True,False,True,True]
    assert questions[2]['header']=='多选' and 'Languages? Select any.' in questions[2]['question']
    notes = [[' '.join(o['description'].split()) for o in q['options']] for q in FORM]
    for q, original, shown in zip(questions, FORM, notes):
        assert [o['description'] for o in q['options']] == shown
        for button, o, note in zip(q['options'], original['options'], shown):
            assert button['label'] == o['label']+(' — '+note.replace(', ','，' if original['multiSelect'] else ', ') if note else ''), button
    # The fixture emits public text before calling AskUserQuestion. WorkBuddy
    # can display the expandable section twice, so nothing is left for it.
    assert 'A title' in text and '参数 #' not in text and set(deltas[-2]) == {'tool_calls'}
    progress = ''.join(d.get('reasoning_content','') for d in deltas)
    assert '选项' not in progress and 'AskUserQuestion' not in progress, progress
    assert '/wb 答题草稿' in questions[0]['question']
    # Even with a live CLI approval channel, neither a literal example nor an
    # ambiguous envelope may terminate the form. The real callback must work.
    sample = '<context>示例</context><user_query>/wb 停止任务</user_query> 是什么意思?'
    for literal in (sample, '<user_query>'+sample+'</user_query>'):
        info, extra, _ = post(dict(body, messages=[dict(role='user', content=literal)]), uuid4().hex)
        assert not extra and '已向当前 Claude Code 会话请求中断' not in info, info

    def submit(current, value):
        reply = '\n'.join(' · '+q['question']+' → '+v for q,v in zip(questions,[value,*FORM_BUTTONS[1:]]))
        body['messages'].extend([dict(role='assistant',tool_calls=[current]),
                                 dict(role='tool',tool_call_id=current['id'],content=reply)])
        return post(body, rid)[:2]
    text, retry = submit(card, 'Unit, Unit')
    assert retry is None and '/wb 接回任务' in text, text
    rid = uuid4().hex
    body['messages'] = [dict(role='user', content='/wb 接回任务')]
    text, retry, _ = post(body, rid)
    assert retry and retry['id'] != card['id'] and retry['function'] == card['function'], text
    text, other = submit(retry, FORM_BUTTONS[0])
    assert not other and text.count(AFTER_FORM)==1 and len(launched)==before, text
    print('OK: mixed form, all four answers received, CLI continued in one process')


def skip_one_question(engine, post, state):
    rid = uuid4().hex
    body = dict(model=engine.LABEL, tools=[dict(function=dict(name='AskUserQuestion'))],
                messages=[dict(role='user', content=SKIP_ONE_CASE)])
    text, card, _ = post(body, rid)
    assert card and card['function']['name']=='AskUserQuestion', text
    questions = json.loads(card['function']['arguments'])['questions']
    assert len(questions)==len(FORM)
    values = [FORM_ANSWERS[0], 'skip', *FORM_ANSWERS[2:]]
    content = '\n'.join(' · '+q['question']+' → '+v for q,v in zip(questions,values))
    body['messages'].extend([dict(role='assistant',tool_calls=[card]),
                             dict(role='tool',tool_call_id=card['id'],content=content)])
    text, other, _ = post(body, rid)
    assert not other and text.count(AFTER_SKIP_ONE)==1 and state.receipt['ok'], text
    print('OK: CLI accepted three answers, with only the explicitly skipped question omitted')


def cancelled_question(engine, post, state, case):
    rid = uuid4().hex
    body = dict(model=engine.LABEL, tools=[dict(function=dict(name='AskUserQuestion'))],
                messages=[dict(role='user', content=case)])
    text, card, _ = post(body, rid)
    assert card and card['function']['name'] == 'AskUserQuestion', text
    questions = json.loads(card['function']['arguments'])['questions']
    if case == CANCEL_CASE:
        question, = questions
        assert [o['label'] for o in question['options']] == ['Markdown — Use Markdown', 'HTML — Use HTML', '取消回答']
        content = ' · '+question['question']+' → 取消回答'
    else:
        assert len(questions) == len(FORM)
        content = ('The user chose not to answer these questions.\n'
                   'Continue the current task using the information already available.\n\nQuestions skipped:')
        for question in questions:
            content += '\n- "'+question['question']+'"\n  (No answer provided)'
    body['messages'].extend([dict(role='assistant', tool_calls=[card]),
                             dict(role='tool', tool_call_id=card['id'], content=content)])
    text, other, _ = post(body, rid)
    assert not other and text.count(AFTER_CANCEL) == 1 and state.receipt['ok'], text
    details, other, _ = post(dict(model=engine.LABEL,
                                  messages=[dict(role='user', content='/wb 工具详情')]), uuid4().hex)
    assert not other and 'AskUserQuestion' in details and '用户已取消' in details, details
    assert '错误 1' not in details and '未完成' not in details + text, (details, text)


def repaired_question(engine, post, state):
    rid = uuid4().hex
    body = dict(model=engine.LABEL, tools=[dict(function=dict(name='AskUserQuestion'))],
                messages=[dict(role='user', content=REPAIR_CASE)])
    calls = set()
    for labels, selected in ((['Markdown','HTML'],'Markdown'), (['East','West'],'West')):
        text, card, before = post(body, rid)
        assert card and card['function']['name'] == 'AskUserQuestion', (text, before)
        assert card['id'] not in calls
        calls.add(card['id'])
        question, = json.loads(card['function']['arguments'])['questions']
        assert [o['label'].split(' — ')[0] for o in question['options']] == labels + ['取消回答']
        progress = ''.join(d.get('reasoning_content', '') for d in before)
        assert '选项' not in progress and '未完成' not in text + progress, (text, progress)
        # Keep the original CLI tool request open across an ambiguous desktop
        # callback. Only a new, explicit selection should reach the model.
        pending = state.current.job.waiting_on
        assert pending
        returned = json.loads(json.dumps(card))
        invalid = 'Permission denied by SDK'
        if selected == 'West':
            args = returned['function']['arguments']
            answer = json.dumps({question['question']:'取消回答'}, ensure_ascii=False)
            returned['function']['arguments'] = args[:-1]+',"answers":{},"answers":'+answer+'}'
            invalid = ' · '+question['question']+' → 取消回答'
        body['messages'].extend([dict(role='assistant', tool_calls=[returned]),
                                 dict(role='tool', tool_call_id=card['id'], content=invalid)])
        notice, fresh, _ = post(body, rid)
        assert fresh is None and '/wb 接回任务' in notice, notice
        assert state.current.detached and state.current.job.waiting_on == pending
        rid = uuid4().hex
        body['messages'] = [dict(role='user', content='/wb 接回任务')]
        notice, fresh, _ = post(body, rid)
        assert fresh and fresh['id'] not in calls, notice
        assert '未完成' not in notice and state.current.job.waiting_on == pending
        assert json.loads(fresh['function']['arguments'])['questions'] == [question]
        calls.add(fresh['id'])
        card = fresh
        body['messages'].extend([dict(role='assistant', tool_calls=[card]),
                                 dict(role='tool', tool_call_id=card['id'],
                                      content=' · '+question['question']+' → '+selected)])
    reply, other, after = post(body, rid)
    assert not other and reply.count(AFTER_REPAIR) == 1 and state.receipt['ok'], (reply, after)
    # WorkBuddy can render public text beside a card twice. Only the final
    # response should carry these two failures, once each in native order.
    assert not any('未完成' in d.get('reasoning_content','') for d in after)
    failures = [f'工具 #{i} · `AskUserQuestion` 未完成' for i in (1, 2)]
    assert reply.count('未完成') == 2 and all(reply.count(row) == 1 for row in failures), reply
    assert reply.index(AFTER_REPAIR) < reply.index(failures[0]) < reply.index(failures[1]), reply
    details, other, _ = post(dict(model=engine.LABEL,
                                  messages=[dict(role='user', content='/wb 工具详情')]), uuid4().hex)
    assert not other and '错误 2' in details and '工具完成 2 / 4' in details, details
    assert details.count('未完成') == 2 and '用户已取消' not in details, details
    print('OK: two CLI validation errors, two explicit pickups after invalid callbacks, one final answer')


def workspaces(engine, bridge, home, launched, requests, *, preauthorized=False, project_settings=False):
    """Synthetic WorkBuddy requests, genuine CLI, and independent empty folders."""
    import winorigin
    work = home/'.workbuddy'
    proof = work/'file-tree-manifests'
    handler = SimpleNamespace(allowed=lambda:True, server=SimpleNamespace(key='x'*43))
    def send(headers,body):
        out = engine.Output(handler, False)
        out.check = lambda: None
        return bridge.dispatch(headers, body, out)
    with contextlib.ExitStack() as stack:
        for name,value in (('REAL_HOME',home),('REAL_PROOF_ROOT',proof),
                           ('_wb_peer_install',lambda handler:'workbuddy')):
            stack.enter_context(patch.object(engine, name, value))
        cases = [(WRITE_DIRS[ALLOW_CASE],ALLOW_CASE,WRITTEN)] if preauthorized else [
            ('会议记录',FIRST,ANSWER1), (WRITE_DIRS[WRITE_CASE],SECOND,ANSWER2)]
        if project_settings:
            # The CLI decides effective settings and permissions. Observe only
            # the synthetic language field, without sending it to bridge logs.
            handshake = engine.Native.handshake
            inherited = {}
            def checked_handshake(job):
                result = handshake(job)
                effective = job.rpc('get_settings')['effective']
                inherited[job.folder] = effective.get('language')
                return result
            stack.enter_context(patch.object(engine.Native,'handshake',checked_handshake))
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
            if project_settings:
                project_file=folder/'.claude/settings.json'
                project_file.parent.mkdir(mode=0o700)
                project_file.write_text(json.dumps({'language':'Chinese'}))
                original_settings=project_file.read_bytes()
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
            def followup(prompt):
                rid = uuid4().hex
                headers['x-conversation-request-id'] = rid
                record['providerData']['conversationRequestId'] = rid
                with log.open('ab') as history:
                    history.write(json.dumps(record).encode()+b'\n')
                body['messages'] = [body['messages'][0], dict(role='user',content=prompt)]
                return send(headers,body)
            target = folder/'fixture.txt'
            assert not target.exists()
            result,card = send(headers,body)
            assert not card and expected in result, result
            assert launched[before:]==[folder], launched[before:]
            assert bridge.states[sid].session
            assert bridge.states[sid].origin == folder
            session_ids.add(bridge.states[sid].session)
            before = len(launched)
            if project_settings:
                assert project_file.read_bytes() == original_settings
                assert inherited[folder] == 'Chinese'
            if text == ALLOW_CASE:
                assert target.read_text(encoding='utf-8').strip() == 'fixture data'
                print('OK: CLI preauthorized Write completed without another WorkBuddy card')
            elif text == SECOND:
                assert not target.exists()
                preview,card = followup(WRITE_CASE)
                assert card and target.name in preview, preview
                assert len(launched)==before and not target.exists()
                question, = json.loads(card['function']['arguments'])['questions']
                assert question['header']=='修改审批', question
                labels = [o['label'] for o in question['options']]
                assert labels[:2] == ['拒绝','仅允许本次'] and labels[2].startswith('允许且不再询问 · 本会话'), labels
                def choose(card, pick):
                    question, = json.loads(card['function']['arguments'])['questions']
                    label = next(o['label'] for o in question['options'] if o['label'].startswith(pick))
                    body['messages'].extend([dict(role='assistant',tool_calls=[card]),
                        dict(role='tool',tool_call_id=card['id'],content=' · '+question['question']+' → '+label)])
                    return send(headers,body)
                result,card = choose(card, '拒绝')
                assert not card and '已通知 Claude Code' not in result and result.count(AFTER_DENIAL)==1, result
                assert len(launched)==before and bridge.states[sid].receipt['ok']
                assert not target.exists()
                print('OK: CLI continued after denied Write in the same process and left no file')
                _,card = followup(WRITE_CASE)
                result,card = choose(card, '允许且不再询问')
                assert not card and target.is_file(), result
                target.unlink()
                # Later rows of the transcript name the subfolder.
                assert not followup(MOVE_CASE)[1]
                result,card = followup(WRITE_CASE)
                assert not card and target.is_file() and len(launched)==before, result
                print('OK: 「不再询问」 was remembered by the CLI itself')
                _,card = followup('/cc-rewind')
                preview,card = choose(card, '第 ')
                assert card and str(target) in preview and '恢复文件和对话' in card['function']['arguments'], (preview, card)
                result,card = choose(card, '只恢复文件')
                assert not card and '已恢复 1 个文件' in result and not target.exists(), result
                assert len(launched) == before, 'a rewind must use the task\'s own process'
                print('OK: file changes restored from the native checkpoint')
                # Leaving returns to the mode that 「不再询问」 selected above.
                for command, plan in (('/cc-plan', 'plan'), ('/wb 退出计划模式', 'acceptEdits')):
                    assert '计划模式，从下一条消息开始生效' in followup(command)[0]
                    assert ANSWER2 in followup(SECOND)[0]
                    assert bridge.states[sid].cli_mode == plan, bridge.states[sid].cli_mode
                assert len(launched) == before, 'plan mode is a mode of the running process'
                listing,_ = followup('/wb 命令')
                assert '`/compact' in listing and '`/rewind' in listing and '`/help' not in listing, listing
                assert "isn't available" in followup('/help')[0]
                print('OK: plan mode and the command list come from the running CLI')
                _,card = followup(MCP_FORM_CASE)
                preview,card = choose(card, '仅允许本次')
                assert card and 'Deploy where?' in preview, preview
                rows = json.loads(card['function']['arguments'])['questions']
                assert len(rows) == 2 and [o['label'] for o in rows[0]['options']] == ['dev','prod'], rows
                body['messages'].extend([dict(role='assistant',tool_calls=[card]), dict(role='tool',tool_call_id=card['id'],
                    content='\n'.join(' · '+q['question']+' → '+v for q,v in zip(rows,('prod','3'))))])
                result,card = send(headers,body)
                assert not card and AFTER_MCP_FORM in result, result
                print('OK: an MCP server received the form filled in WorkBuddy')
            if text in (FIRST, SECOND):
                # Exercise the real desktop shortcut on the same authenticated task.
                st = bridge.states[sid]
                previous = st.session
                version = st.inventory['version']
                shortcut = '<command-message>cc-clear</command-message> <command-name>/cc-clear</command-name>\n命令 /clear'
                count = len(launched)
                result,card = followup(shortcut)
                assert not card and len(launched)==count, result
                assert result==engine._RESET_DONE and st.session and st.session!=previous, result
                # The same live process must follow the CLI's choice of session.
                current = st.session
                first_request = len(requests)
                result,card = followup(SECOND)
                assert not card and ANSWER2 in result and st.session==current and len(launched)==count, result
                if text == FIRST:
                    contexts = [prior for _,a,streamed,prior,_ in requests[first_request:]
                                if streamed and a==ANSWER2]
                    assert contexts == [False], contexts
                print('OK: /cc-clear and next turn reused CLI', version, 'changed session:', st.session!=previous)
                if text == FIRST:
                    main = st.session
                    result,card = followup(menu('btw', FIRST))
                    assert not card and result.count(ANSWER1)==1 and st.session==main and len(launched)==count, result
                    result,card = followup(menu('branch', '试验'))
                    assert '已从当前位置分支' in result, result
                    result,card = followup(SECOND)
                    assert not card and ANSWER2 in result and st.session!=main and launched[count:]==[folder], result
                    copy = st.session
                    assert '已切换到会话' in followup(menu('resume', main[:8]))[0] and st.session==main
                    _,card = followup('/cc-resume')
                    question, = json.loads(card['function']['arguments'])['questions']
                    labels = [o['label'] for o in question['options']]
                    label = next(label for label in labels if '试验' in label)
                    body['messages'].extend([dict(role='assistant',tool_calls=[card]),
                        dict(role='tool',tool_call_id=card['id'],content=' · '+question['question']+' → '+label)])
                    result,card = send(headers,body)
                    assert '已切换到会话' in result and st.session==copy, result
                    print('OK: a side question left the conversation alone, a named copy and its original are both in /resume')
                    quoted = '[Request interrupted by user] '+SECOND
                    result,card = followup(quoted)
                    assert not card and ANSWER2 in result, result
                    points = engine._hist_turns(SimpleNamespace(st=st, bridge=bridge, check=lambda: None))
                    assert [p.text for p in points][-1].startswith('[Request interrupted') and [p.number for p in points] == [1, 2, 3], points
                    assert '已从当前位置分支' in followup('/cc-branch')[0]
                    assert followup('/cc-clear')[0]==engine._RESET_DONE and st.session not in (main, copy) and not st.pending_fork
                    print('OK: a quoted notice is a turn of its own, and /clear replaces a branch that was not yet begun')
                before = len(launched)
        assert len(session_ids)==len(cases)
        if project_settings:
            print('OK: the CLI loaded the settings of the folder')
        if not preauthorized:
            print('OK: separate WorkBuddy tasks, exact working directories and separate sessions')


def attachment_turns(engine, bridge, home, server):
    """WorkBuddy's own markers for a file and a picture. The CLI reads both."""
    import base64
    folder = home/'Documents'/'Attachments'
    folder.mkdir(parents=True, mode=0o700)
    (folder/'sample.txt').write_text(ATTACHMENT, encoding='utf-8')
    (folder/'sample.png').write_bytes(base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='))
    for marker, expected in (('@//sample.txt/ ', (True, False)), (f'<image_local_path>{folder/"sample.png"}</image_local_path>\n', (False, True))):
        state = engine.State(bridge, str(folder))
        turn = engine.Turn(bridge, state, uuid4().hex, marker+SECOND, True)
        turn.desktop_proof = True
        with patch.object(engine, '_real_root', return_value=folder), patch.object(turn, 'request', side_effect=AssertionError):
            assert not turn.execute()
        assert state.receipt['ok'] and server.delivered == expected, (marker, server.delivered)
    print('OK: a file and a picture chosen in WorkBuddy were read by the CLI itself')


def realtime_turns(engine, bridge, server, winproc, launched):
    # This uses the same real-CLI failure fixture as explicit /wb additions.
    # Inspect writes on the actual pipe as well as what the desktop receives.
    server.first_pending.clear()
    server.addition_written.clear()
    before = len(launched)
    sent = []
    write = winproc.write

    def observe(proc, data, deadline, check):
        packet = json.loads(bytes(data))
        write(proc, data, deadline, check)
        if packet['type'] == 'user':
            sent.append(packet['message']['content'])
            if sent[-1] == ADDED_INPUT:
                server.addition_written.set()
        if packet.get('request', {}).get('subtype') == 'interrupt':
            sent.append('unexpected interrupt')

    def body(text):
        return dict(model=engine.LABEL, messages=[dict(role='user', content=text)],
                    tools=[dict(function=dict(name='AskUserQuestion'))])

    with chat_api(engine, bridge) as (chat, post), patch.object(winproc, 'write', observe):
        assert engine.VERSION in post(body('/wb 桥接状态'), uuid4().hex)[0]
        state = bridge.states[chat]
        rid = uuid4().hex
        mids = [uuid4().hex for _ in range(3)]
        for mid, text, expected in zip(mids, [FIRST, SECOND, FIRST], [ANSWER1, ANSWER2, ANSWER1]):
            reply, card, _ = post(body(text), rid, mid)
            assert not card and reply.count(expected) == 1, reply
        reply, card, _ = post(body(FIRST), rid, mids[0])
        assert not card and not reply and sent == [FIRST, SECOND, FIRST], (reply, sent)
        sid = state.session
        assert '实时对话已开始' in post(body('/wb 实时对话 '+FAILED_INPUT), uuid4().hex)[0]
        assert server.first_pending.wait(15)
        aside, card, _ = post(body('/cc-btw '+SECOND), uuid4().hex)
        assert not card and aside.count(ANSWER2) == 1 and sent == [FIRST, SECOND, FIRST, FAILED_INPUT], (aside, sent)
        rid = uuid4().hex
        addition = body(ADDED_INPUT)
        response, card, _ = post(addition, rid)
        if card:
            q = json.loads(card['function']['arguments'])['questions'][0]
            assert q['header'] == '前台插话'
            addition['messages'].extend([dict(role='assistant', tool_calls=[card]),
                dict(role='tool', tool_call_id=card['id'], content=' · '+q['question']+' → 继续看回复')])
            tail, again, _ = post(addition, rid)
            assert not again
            response += tail
        assert server.addition_written.is_set()
        assert response.count(FIRST_ERROR) == 1 and response.count(ADDED_ANSWER) == 1, response
        assert post(body(SECOND), uuid4().hex)[0].count(ANSWER2) == 1
        assert sent == [FIRST, SECOND, FIRST, FAILED_INPUT, ADDED_INPUT, SECOND], sent
        assert state.session == sid and len(launched) == before+1
        print('OK: repeated text, redelivery, a side question beside a running turn, realtime addition, failure and follow-up in one CLI')


def exercise(root, exe, server):
    url = f'http://127.0.0.1:{server.server_port}'
    requests = server.requests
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
    # A server the user added in a terminal. Claude Code looks for it beside the
    # default profile, and no longer when that profile is named explicitly.
    (home/'.claude.json').write_text(json.dumps(dict(hasCompletedOnboarding=True, mcpServers={
        'user-fixture': dict(type='stdio', command=sys.executable, args=['-I', '-c', USER_SERVER])})))
    # Deliberately use a closed loopback endpoint and wrong token as the process
    # default; the stub can only be reached using values from settings.json.
    env = dict(HOME=str(home), USERPROFILE=str(home), USER_FIXTURE='inherited',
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
        calls, launched, processes = [], [], []
        def checked(args, **options):
            child = options['env']
            assert args[:len(winproc.claude_command(exe))] == winproc.claude_command(exe)
            assert Path(options['cwd']).is_relative_to(root)
            assert Path(child['HOME']).is_relative_to(root)
            # Named only if the user did. It would hide the user's own servers.
            assert child.get('CLAUDE_CONFIG_DIR') == os.environ.get('CLAUDE_CONFIG_DIR')
            assert 'CLAUDE_CODE_PROJECT_DIR_NAME' not in child
            followed = '--tools' not in args
            catalog = '{"disableAllHooks":true}' in args
            assert not followed or Path(options['cwd']).name in (*WRITE_DIRS.values(), '会议记录', 'Attachments', 'chat')
            assert (child.get('USER_FIXTURE') == 'inherited') == (followed or catalog)
            assert child['ANTHROPIC_BASE_URL'] == 'http://127.0.0.1:1'
            assert child['ANTHROPIC_API_KEY'] == 'invalid-fixture'
            assert child['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'] == '1'
            assert '--model' not in args and 'ANTHROPIC_MODEL' not in child
            assert all('qwen' not in arg.lower() for arg in args)
            if followed:
                assert not {'--tools','--strict-mcp-config','--setting-sources','--safe-mode','--no-chrome'}.intersection(args)
            else:
                assert '--strict-mcp-config' in args
                assert catalog or args[args.index('--setting-sources')+1] == 'user'
            if Path(options['cwd']).name in WRITE_DIRS.values():
                assert '--permission-mode' not in args
                if '--settings' in args:
                    overrides = json.loads(args[args.index('--settings')+1])
                    assert not overrides.get('permissions',{}).get('ask')
            calls.append('--resume' in args)
            launched.append(Path(options['cwd']))
            process = real_spawn(args, **options)
            processes.append(process)
            return process
        sessions = root/'bridge/state'
        sessions.mkdir(mode=0o700,parents=True)
        bridge = engine.One(sessions, exe, port=None, model='Claude Code')
        def talk(i, text):
            body = {'model':engine.LABEL,'messages':[dict(role='user',content=text)],
                    'tools':[dict(function=dict(name='AskUserQuestion'))]}
            result, ask, _ = post(body, uuid4().hex)
            print(f'turn {i}: {result[:220]}', flush=True)
            assert not ask and result
            assert 'qwen' not in result.lower()
            return result
        with patch.object(winproc, 'spawn', checked), chat_api(engine, bridge) as (chat, post):
            try:
                with patch.object(engine.winorigin, 'desktop_request', return_value=(False,None,'')):
                    for raw in ('/cc-clear', '/new\u3000name', '/reset\ufeffarg', '/clear one\ntwo'):
                        assert '无法核实本次 WorkBuddy 请求' in talk('unverified',raw)
                    assert not calls and not bridge.states[chat].next_mode
                print('OK: unverified reset did not launch a CLI or change the plan')
                (cfg/'commands').mkdir()
                (cfg/'commands/user-note.md').write_text('---\ndescription: 我的命令\n---\nhello')
                before = json.loads((home/'.claude.json').read_text())
                rows = engine._cc_rows(engine._cc_global_catalog(engine.Turn(bridge, None, uuid4().hex, '', False)))
                assert rows['/user-note'][0].startswith('我的命令') and '/compact' in rows and '/help' not in rows, rows
                assert not requests and not any('cc-probe-' in p for p in json.loads((home/'.claude.json').read_text()).get('projects',{}))
                print('OK: the menu comes from the CLI, including the user\'s own commands:', len(rows))
                with chat_api(engine, bridge) as (other, ask), patch.object(engine.winorigin, 'desktop_request', return_value=(False,None,'WB07')):
                    result, card, _ = ask(dict(model=engine.LABEL, messages=[dict(role='user',content=FIRST)]), uuid4().hex)
                    assert not card and '本次只能对话' in result and ANSWER1 in result, result
                    limited = bridge.states[other]
                    assert limited.inventory['tools'] == ['AskUserQuestion'] and not limited.inventory['mcp'], limited.inventory
                    assert '--safe-mode' in processes[-1].args and not limited.origin
                print('OK: an unverified client got a conversation without tools')
                calls.clear(); launched.clear(); processes.clear(); requests.clear()
                assert engine.VERSION in talk(0, '/wb 桥接状态') and not calls
                assert talk(1, FIRST).count(ANSWER1) == 1
                state = bridge.states[chat]
                sid = state.session
                assert sid
                assert talk(2, SECOND).count(ANSWER2) == 1
                assert state.session == sid
                assert MODEL in talk(3, '/wb 桥接状态')
                assert MODEL in talk(4, '/context')
                assert state.session == sid
                assert calls == [False], calls
                foreground = [(m,a,prior,key) for m,a,streamed,prior,key in requests
                              if streamed and a in (ANSWER1, ANSWER2)]
                assert foreground == [(MODEL,ANSWER1,False,True), (MODEL,ANSWER2,True,True)], requests
                # Deliberately end this idle CLI, allowing its transcript to
                # flush. The next message continues this session, without replay.
                processes[0].stdin.close()
                assert processes[0].wait(timeout=12) == 0
                assert settings.read_bytes() == original
                transcript = engine._hist_path(SimpleNamespace(st=state, bridge=bridge), sid)
                assert ANSWER2 in transcript.read_text(encoding='utf-8')
                before = len(requests)
                assert '已进入' in talk('4a', '/cc-plan')
                assert '已退出' in talk('5a', '/wb 退出计划模式')
                assert state.session == sid and calls == [False] and len(requests) == before
                assert ANSWER2 in talk(6, SECOND)
                assert state.session == sid and calls == [False, True], calls
                assert [prior for _,a,streamed,prior,_ in requests[before:]
                        if streamed and a == ANSWER2] == [True]
                print('OK: real CLI reused across turns and /context, resumed by the next message after idle exit')
                result = talk(7, BAD_STREAM)
                assert calls == [False, True], calls
                assert 'PRIVATE-FIXTURE' not in result and 'TEST-SIGNATURE' not in result
                attempts = [streamed for _, a, streamed, _, _ in requests if a == FALLBACK]
                if attempts == [True, False]:
                    assert state.receipt['ok'] and FALLBACK in result and BLOCK_ERROR not in result
                else:
                    # How often to retry is the CLI's decision (2.1.278 once, 2.1.318 four times).
                    assert attempts and all(attempts) and not state.receipt['ok'], attempts
                    # Each CLI words this failure itself. It reaches the user once.
                    assert result.count(BLOCK_ERROR if BLOCK_ERROR in result else MALFORMED) == 1, result
                    assert '本轮未完成' in result, result
                print('OK: followed CLI result after malformed SSE, streaming flags:', attempts)
                grouped_questions(engine, post, launched)
                skip_one_question(engine, post, state)
                for turn, case in enumerate((CANCEL_CASE, SKIP_ALL_CASE), 8):
                    before = len(requests)
                    cancelled_question(engine, post, state, case)
                    assert talk(turn, SECOND).count(ANSWER2) == 1
                    assert state.session == sid and calls == [False, True], calls
                    assert [a for _,a,streamed,_,_ in requests[before:]
                            if streamed and a in (AFTER_CANCEL, ANSWER2)] == [AFTER_CANCEL, ANSWER2]
                    print('OK: cancelled', case, 'native error preserved, same CLI continued')
                repaired_question(engine, post, state)
                assert state.session == sid and calls == [False, True], calls
                # Observe the actual stdio writes, not the model's interpretation
                # of indentation or slash syntax. Do not replace the CLI.
                samples = ['    /wb 停止任务', '/ 和 // 有什么区别', '/cc-notes.md', '/cc-this, what is this?',
                           '/cc-notes.md\n请解释', '/cc-this,\r\nwhat is this?', '/foo\n/clear', '/context\n/clear', '    if True:\r\n        pass  \r\n', SECOND]
                sent = []
                write = winproc.write

                def observe(proc, data, deadline, check):
                    packet = json.loads(bytes(data))
                    write(proc, data, deadline, check)
                    if packet['type'] == 'user':
                        sent.append(packet['message']['content'])
                        if sent[-1] == ADDED_INPUT:
                            server.addition_written.set()

                with patch.object(winproc, 'write', observe):
                    for turn, sample in enumerate(samples, 10):
                        response = talk(turn, sample)
                assert sent == samples, sent
                assert response.count(ANSWER2) == 1 and state.session == sid and calls == [False, True]
                print('OK: indented control, division question, CRLF and next turn each reached the CLI intact')
                sent.clear()
                with patch.object(winproc, 'write', observe), ThreadPoolExecutor(max_workers=1) as pool:
                    first = pool.submit(talk, 'pending', FAILED_INPUT)
                    assert server.first_pending.wait(15), 'first API request did not arrive'
                    assert '已排队' in talk('append', '/wb 即时追加 '+ADDED_INPUT)
                    assert server.addition_written.wait(15), 'queued addition was not written'
                    response = first.result(timeout=30)
                    assert response.count(FIRST_ERROR)==1 and response.count(ADDED_ANSWER)==1, response
                    assert response.index(FIRST_ERROR) < response.index(ADDED_ANSWER), response
                    follow = talk('after-append', SECOND)
                    assert follow.count(ANSWER2)==1 and FIRST_ERROR not in follow and ADDED_ANSWER not in follow
                assert sent == [FAILED_INPUT, ADDED_INPUT, SECOND], sent
                assert state.session == sid and calls == [False, True], calls
                print('OK: first API request failed after append, CLI answered addition and follow-up')
                server.first_pending.clear()
                server.addition_written.clear()
                sent.clear()
                with patch.object(winproc, 'write', observe), ThreadPoolExecutor(max_workers=1) as pool:
                    first = pool.submit(talk, 'serial-pending', FAILED_INPUT)
                    assert server.first_pending.wait(15)
                    assert '已排队' in talk('serial', '/wb 追加指令 only-after-success')
                    server.addition_written.set()
                    response = first.result(timeout=30)
                    assert FIRST_ERROR in response and '未提交' in response, response
                    assert state.receipt['unsent']==1 and not state.receipt['unconfirmed']
                    assert ADDED_ANSWER in talk('after-serial', ADDED_INPUT)
                assert sent == [FAILED_INPUT, ADDED_INPUT], sent
                assert state.session == sid and calls == [False, True], calls
                print('OK: unsent conditional message did not replace the CLI')
                text, card, _ = post(dict(model=engine.LABEL,
                    messages=[dict(role='user',content=NO_CARD_CASE)]), uuid4().hex)
                assert not card and '未展示' in text and text.count(AFTER_NO_CARD)==1, text
                assert state.receipt['ok'] and state.session == sid
                before = len(calls)
                follow, card, _ = post(dict(model=engine.LABEL,
                    messages=[dict(role='user',content=SECOND)]), uuid4().hex)
                assert not card and follow.count(ANSWER2)==1 and state.session == sid and len(calls)==before
                print('OK: no card channel, native tool error, same CLI continued')
                realtime_turns(engine, bridge, server, winproc, launched)
                attachment_turns(engine, bridge, home, server)
                first_request = len(requests)
                workspaces(engine, bridge, home, launched, requests, project_settings=True)
                assert any(a==ANSWER2 and not prior for m,a,streamed,prior,key in requests[first_request:])
                servers = [s.inventory['mcp'] for s in bridge.states.values() if s.inventory and s is not limited]
                assert servers and all(names == ['user-fixture'] for names in servers), servers
                print('OK: every task inherited the environment and the user MCP server')
                # Use an independent CLI profile so neither case can inherit
                # permission decisions from an earlier conversation.
                active_cfg = home/'allow-write'
                active_cfg.mkdir(mode=0o700)
                allowed = active_cfg/'settings.json'
                profile = dict(cfg_fields,permissions=dict(allow=['Bash','Read','Write']))
                allowed.write_text(json.dumps(profile))
                initial = allowed.read_bytes()
                with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR':str(active_cfg)}):
                    workspaces(engine, bridge, home, launched, requests, preauthorized=True)
                assert allowed.read_bytes() == initial
                assert settings.read_bytes() == original
            finally:
                print('Loopback requests:',len(requests),flush=True)
                bridge.close()
                for process in processes:
                    process.wait(timeout=12)


def main():
    if not __debug__:
        raise SystemExit('此测试需要启用 Python 断言。')
    # On Windows these files are private to the user by default.
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as tmp:
        if '--package' in sys.argv:
            global APP
            packages = HERE.parent/'packages'
            archive, = packages.glob('WorkBuddy-ClaudeCode-Windows-x64-*.zip')
            checksum = sha256(archive.read_bytes()).hexdigest()
            assert checksum+'  '+archive.name in (packages/'SHA256SUMS').read_text('utf-8').splitlines()
            with ZipFile(archive) as release:
                assert len(release.namelist()) == len(set(release.namelist()))
                release.extractall(tmp)
            source = HERE.parent/'windows'
            bundle = Path(tmp).resolve()/'WorkBuddy-Windows'
            manifest = (source/'manifest.json').read_bytes()
            assert (bundle/'manifest.json').read_bytes() == manifest
            for name, digest in json.loads(manifest).items():
                data = (bundle/name).read_bytes()
                assert data == (source/name).read_bytes() and sha256(data).hexdigest() == digest, name
            APP = bundle/'app'
            assert {p.name for p in APP.iterdir()} == {p.name for p in (source/'app').glob('*.py')}
            print('ZIP', archive.name, checksum, flush=True)
        run_cli()


def run_cli():
    if os.name=='nt':
        sys.path.insert(0,str(APP))
        import winproc
        exe = winproc.binary('claude')
    else:
        exe = shutil.which('claude')
    assert exe and Path(exe).is_absolute()
    with ThreadingHTTPServer(('127.0.0.1',0), Api) as server, tempfile.TemporaryDirectory() as tmp:
        server.requests = []
        server.first_pending = threading.Event()
        server.addition_written = threading.Event()
        server.documents = Path(tmp).resolve()/'home/Documents'
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            exercise(Path(tmp).resolve(), exe, server)
        finally:
            server.shutdown()
            worker.join()


if __name__ == '__main__':
    main()
