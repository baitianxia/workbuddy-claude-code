"""In-memory Claude Code JSONL, WorkBuddy SSE and ordinary HTTP responses."""
import tempfile
import io
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import engine
sys.path.pop(0)


def choices(raw):
    return [json.loads(line[6:])['choices'][0] for line in raw.splitlines() if line.startswith('data: {')]


def thinking(events, kind='thinking'):
    def chunk(name, **fields):
        events.feed(dict(type='stream_event', event=dict(type=name, index=0, **fields)))
    # Readable thinking is shown in the client's collapsible channel. Its
    # signature, a redacted block and text on the wrong channel never are.
    body = 'visible-thought' if kind == 'thinking' else 'private-sample'
    chunk('content_block_start', content_block=dict(type=kind, thinking='', data='private-sample'))
    for delta in ('thinking_delta', 'signature_delta', 'text_delta'):
        chunk('content_block_delta', delta=dict(type=delta, text='private-sample',
              thinking=body, signature='private-sample'))
    chunk('content_block_stop')


class NativeReplies(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        bridge = engine.One(root, 'unused', None, model=engine.CLI)
        self.addCleanup(bridge.close)
        bridge.states['chat'] = engine.State(bridge, None)
        self.server = SimpleNamespace(one=bridge, key='fixture')
        self.enterContext(patch.object(engine.winorigin, 'desktop_request', return_value=(True, None, '')))
        self.enterContext(patch.object(engine.Output, 'check', lambda out: None))

    def post(self, rid, stream, delivered=None, *, card=False, acknowledgement=False):
        body = json.dumps(dict(model=engine.LABEL, stream=stream,
            tools=[dict(type='function', function=dict(name='AskUserQuestion'))] if card else [],
            messages=[dict(role='user', content='Who are you?')])).encode()
        headers = ['POST /v1/chat/completions HTTP/1.1', 'Host: 127.0.0.1:18468',
                   'Authorization: Bearer fixture', 'Content-Type: application/json',
                   f'Content-Length: {len(body)}', 'X-Conversation-ID: chat',
                   f'X-Conversation-Request-ID: {rid}']
        conn = Mock()
        conn.makefile.return_value = io.BytesIO(('\r\n'.join(headers)+'\r\n\r\n').encode()+body)
        wire = bytearray()

        def send(data):
            wire.extend(data)
            if delivered is not None and b'First part' in data:
                delivered.set()

        conn.sendall.side_effect = send
        engine.API(conn, ('127.0.0.1', 50911), self.server)
        head, raw = wire.decode().split('\r\n\r\n', 1)
        self.assertIn(' 200 ', head)
        self.assertNotIn('private-sample', raw)
        if not stream:
            message = json.loads(raw)['choices'][0]['message']
            self.assertNotIn('reasoning_content', message)
            return message['content'], [], []
        self.assertEqual(raw.count('data: [DONE]'), 1)
        self.assertTrue(raw.rstrip().endswith('data: [DONE]'))
        frames = choices(raw)
        self.assertEqual([row['finish_reason'] for row in frames if row.get('finish_reason')],
                         ['tool_calls' if card else 'stop'])
        self.assertTrue(frames[-1]['finish_reason'])
        deltas = [row['delta'] for row in frames]
        if acknowledgement:
            self.assertEqual(deltas, [{}])
            return '', [], []
        self.assertEqual([d['role'] for d in deltas if 'role' in d], ['assistant'])
        self.assertEqual(deltas[0]['role'], 'assistant')
        stages = [d['reasoning_content'] for d in deltas if 'reasoning_content' in d]
        for d in deltas:
            if 'reasoning_content' in d:
                self.assertTrue(d['reasoning_content'].strip())
                self.assertFalse(d.get('content') or d.get('tool_calls'))
        if stages:
            self.assertLess(next(i for i, d in enumerate(deltas) if 'reasoning_content' in d),
                            next(i for i, d in enumerate(deltas) if d.get('content') or d.get('tool_calls')))
        calls = [call for d in deltas for call in d.get('tool_calls', [])]
        return ''.join(d.get('content', '') for d in deltas), stages, calls

    def check_retry(self, stream):
        delivered = threading.Event()
        executions = []
        answer = 'First part and the rest.'

        def execute(turn):
            events = engine.NativeEvents(turn)

            def feed(kind, **fields):
                events.feed(dict(type=kind, uuid=uuid4().hex, parent_tool_use_id=None, **fields))

            def chunk(kind, **fields):
                feed('stream_event', event=dict(type=kind, **fields))

            for mid in ('first', 'retry'):
                if mid == 'retry':
                    feed('user', isSynthetic=True,
                         message=dict(role='user', content=[dict(type='text', text='…')]))
                    feed('system', subtype='status', status='requesting')
                chunk('message_start', message=dict(id=mid))
                thinking(events)
                chunk('content_block_start', index=1, content_block=dict(type='text', text=''))
                chunk('content_block_delta', index=1, delta=dict(type='text_delta', text='First part'))
                if mid == 'first':
                    # Do not produce the next token until the client gets the first one.
                    executions.append((turn.rid, not stream or delivered.wait(3)))
                chunk('content_block_delta', index=1, delta=dict(type='text_delta', text=' and the rest.'))
                chunk('content_block_stop', index=1)
                feed('assistant', message=dict(id=mid, role='assistant', content=[dict(type='text', text=answer)]))
                chunk('message_stop')
            feed('result', subtype='success', result=answer)
            return events.finish(answer)

        with patch.object(engine.Turn, 'execute', execute):
            for rid, cached in [('a', False), ('a', True), ('b', False)]:
                delivered.clear()
                text, stages, calls = self.post(rid, stream, delivered, acknowledgement=cached)
                self.assertEqual(text, '' if cached else answer)
                # The waiting label appears once, then each attempt's thinking.
                self.assertEqual(stages, ['Claude Code 正在思考…', '\n\nvisible-thought', '\n\nvisible-thought']
                                 if stream and not cached else [])
                self.assertFalse(calls)
        self.assertEqual(executions, [('a', True), ('b', True)])

    def test_stream_retry(self):
        self.check_retry(True)

    def test_json_retry(self):
        self.check_retry(False)

    def test_thinking_then_approval_before_any_answer(self):
        def execute(turn):
            thinking(engine.NativeEvents(turn), 'redacted_thinking')
            turn.approval('命令审批', 'fixture')
        with patch.object(engine.Turn, 'execute', execute):
            text, stages, calls = self.post('approval', True, card=True)
        self.assertEqual(text, '')
        self.assertEqual(len(stages), 1)
        self.assertEqual([call['function']['name'] for call in calls], ['AskUserQuestion'])
        self.assertTrue(self.server.one.states['chat'].current.waiting())

    def test_two_question_card_only_folds_previews(self):
        questions = [
            dict(header='形式', question='用哪种格式？', multiSelect=False,
                 options=[dict(label='HTML',description='浏览器页面',preview='preview-only'),
                          dict(label='Python',description='命令行脚本')]),
            dict(header='主题', question='哪类题目？', multiSelect=False,
                 options=[dict(label='随机',description='程序设计'),dict(label='指定',description='业务知识')])]
        def execute(turn):
            turn.job = SimpleNamespace(waiting_on='q', guard=threading.Lock(), withdrawn=set())
            events = engine.NativeEvents(turn)
            events._use(dict(name='AskUserQuestion',id='q',input=dict(questions=questions)),False)
            engine.native_question(turn,dict(questions=questions))
        with patch.object(engine.Turn,'execute',execute):
            text, stages, calls = self.post('form',True,card=True)
        self.assertEqual(text,'')
        self.assertEqual(len(calls),1)
        info = ''.join(stages)
        # WorkBuddy can display this section twice. Everything else needed for
        # the answer is on the card, and the tool gets one row with its result.
        self.assertEqual(info.strip(), '**第 1 题 · 选项预览**\n\n```text\n1 · HTML\npreview-only\n```')
        for marker in ('HTML — 浏览器页面','指定 — 业务知识','仅提交已答题，全部跳过将取消回答'):
            self.assertEqual(calls[0]['function']['arguments'].count(marker),1,marker)
        self.assertNotIn('preview-only',str(calls))
        turn = self.server.one.states['chat'].current
        initial = turn.pending
        prompt = json.loads(calls[0]['function']['arguments'])['questions'][0]['question']
        body = dict(model=engine.LABEL, tools=[dict(type='function', function=dict(name='AskUserQuestion'))],
                    messages=[dict(role='assistant', tool_calls=calls),
                              dict(role='tool', tool_call_id=initial['id'], content=' · '+prompt+' → HTML')])
        headers = {'X-Conversation-ID':'chat', 'X-Conversation-Request-ID':'form'}
        with patch.object(engine, '_card_payload', wraps=engine._card_payload) as payload:
            # The next card must return through the same verified desktop path.
            with self.assertRaisesRegex(engine.Blocked,'接回任务'):
                self.server.one.dispatch(headers, body, engine.Output(Mock(), False))
            payload.assert_called_once()
        self.assertTrue(turn.detached)
        self.assertIs(initial, turn.pending)
        headers['X-Conversation-Request-ID']='pickup'
        body['messages']=[dict(role='user', content='/wb 接回任务')]
        _, replacement = self.server.one.dispatch(headers, body, engine.Output(Mock(), False))
        self.assertIs(replacement, turn.pending)
        self.assertEqual(turn.draft.answers, {1: ([0], '')})
        self.assertNotEqual(initial['id'],turn.pending['id'])
        for issued in (initial,turn.pending):
            _, wire = engine.response('',issued,True)
            frames = [r['delta'] for r in choices(wire.decode())]
            self.assertFalse(any(d.get('content') for d in frames))
            self.assertIn('preview-only',frames[-3]['reasoning_content'])
            self.assertIn('tool_calls',frames[-2])
            _, wire = engine.response('',issued,False)
            message = json.loads(wire)['choices'][0]['message']
            self.assertEqual(message['content'].count('preview-only'),1)
            self.assertNotIn('reasoning_content',message)
            self.assertEqual(set(message['tool_calls'][0]),{'id','type','function'})

    def test_folded_progress_does_not_hide_answer_or_error(self):
        def execute(turn):
            events = engine.NativeEvents(turn)
            events._use(dict(name='Bash',id='a',input={'command':'echo x'}),False)
            events._result(dict(tool_use_id='a',content='safe-output'))
            events._use(dict(name='Read',id='b'),False)
            events._result(dict(tool_use_id='b',is_error=True))
            return '最终答复'
        with patch.object(engine.Turn,'execute',execute):
            text, stages, calls = self.post('tools',True)
            cached, replay, _ = self.post('tools',True,acknowledgement=True)
        self.assertFalse(calls)
        self.assertIn('safe-output',''.join(stages))
        self.assertIn('未完成',text)
        self.assertIn('最终答复',text)
        self.assertNotIn('safe-output',text)
        self.assertNotIn('参数 #',text)
        self.assertEqual(cached,'')
        # A tool that needed an approval was reported before its card.
        lines, rows = [], []
        channel = SimpleNamespace(emit=lines.append, progress=rows.append, check=lambda: None, group_progress=True)
        events = engine.NativeEvents(channel)
        events.feed(dict(type='control_request', request=dict(subtype='can_use_tool', tool_use_id='a', tool_name='Bash', input={'command':'make test'})))
        self.assertIn('make test', ''.join(rows))
        events._result(dict(tool_use_id='a', is_error=True, content='Exit code 2\nfailed'))
        self.assertRegex(''.join(lines), r'`Bash` 未完成 · 退出码 2 · .* · `make test`\n\n')
        self.assertFalse(replay)

    def test_background_task_numbers_match_details_through_late_progress(self):
        output = []
        events = engine.NativeEvents(SimpleNamespace(emit=output.append, check=lambda: None))
        def send(task, kind, **fields):
            events.feed(dict(type='system', subtype='task_'+kind, task_id=task, **fields))
        send('a', 'progress', usage=dict(tool_uses=2))
        send('b', 'started')
        send('a', 'notification', status='completed')
        send('a', 'progress', usage=dict(tool_uses=3))
        send('b', 'notification', status='failed')
        send('c', 'started')
        text = ''.join(output)
        self.assertIn('后台任务 #1 · 已调用工具 2 次', text)
        self.assertNotIn('3 次', text)
        self.assertIn('后台任务 #2 · 已失败', text)
        self.assertIn('后台任务 #3 · 已启动', text)
        self.assertEqual(engine._d41_rows(events), [
            '后台任务 #1 · 已完成 · 工具 2 次', '后台任务 #2 · 已失败', '后台任务 #3 · 执行中'])

    def continuation(self, parts, retry=True):
        out = []
        events = engine.NativeEvents(SimpleNamespace(emit=out.append, check=lambda: None))
        def stream(kind, **fields):
            events.feed(dict(type='stream_event', event=dict(type=kind, **fields)))
        for i, part in enumerate(parts):
            if i and retry:
                stream('message_delta', delta=dict(stop_reason='max_tokens'))
            stream('message_start', message=dict(id=str(i)))
            stream('content_block_start', content_block=dict(type='text', text=''))
            for char in part:
                stream('content_block_delta', delta=dict(type='text_delta', text=char))
            stream('content_block_stop')
            events.feed(dict(type='assistant', message=dict(id=str(i), content=part)))
        out.append(events.finish(parts[-1]))
        return ''.join(out)

    def test_tags_in_the_text_are_relayed_as_written(self):
        # Whatever the model writes is Claude Code's answer, also when it is
        # split between a stream, its snapshot, a continuation and the result.
        for raw in ('开头<think>内容</think>结尾', '示例 XML：<analysis>参考</analysis>。', '孤立 <thi',
                    '代码\n```xml\n<analysis>x</analysis>\n```\n结论'):
            for retry in (False, True):
                for split in range(1, len(raw)):
                    with self.subTest(raw=raw, split=split, retry=retry):
                        self.assertEqual(self.continuation([raw[:split], raw[split:]], retry), raw)

class PublicPresentation(unittest.TestCase):
    def test_truncated_delta_is_completed_by_snapshot_or_result(self):
        raw = '前文<think>内容</think>答案'
        for split in range(1, len(raw)):
            first, tail = raw[:split], raw[split:]
            for snapshot in (None, raw, tail):
                for result in (raw, tail):
                    with self.subTest(first=first, snapshot=snapshot, result=result):
                        out = []
                        events = engine.NativeEvents(SimpleNamespace(emit=out.append, check=lambda: None))
                        events.feed(dict(type='stream_event', event=dict(type='content_block_delta',
                            delta=dict(type='text_delta', text=first))))
                        if snapshot:
                            events.feed(dict(type='assistant', message=dict(content=snapshot)))
                            self.assertEqual(''.join(out), raw)
                        out.append(events.finish(result))
                        self.assertEqual(''.join(out), raw)

    def test_answer_after_tool_does_not_match_the_previous_suffix(self):
        for mode in ('result','snapshot','delta','cumulative'):
            with self.subTest(mode=mode):
                out = []
                events = engine.NativeEvents(SimpleNamespace(emit=out.append, progress=lambda text:None, check=lambda:None))
                events.feed(dict(type='assistant',message=dict(id='a',content='检查未通过')))
                events.feed(dict(type='assistant',message=dict(id='a',content=[dict(type='tool_use',id='u',name='Bash')])))
                events.feed(dict(type='user',message=dict(content=[dict(type='tool_result',tool_use_id='u',content='ok')])))
                if mode in ('delta','cumulative'):
                    events.feed(dict(type='stream_event',event=dict(type='content_block_delta',
                        delta=dict(type='text_delta',text='通'))))
                if mode != 'result':
                    events.feed(dict(type='assistant',message=dict(content='检查未通过通过' if mode=='cumulative' else '通过')))
                out.append(events.finish('通过'))
                self.assertEqual(''.join(out),'检查未通过\n\n通过')

    def test_restart_after_open_code_does_not_repeat_it(self):
        for marker in (chr(96)*3, '~~~'):
            first = marker+'python\nprint(1)'
            replay = first+'\n'+marker+'\n答案'
            for retry in ('same-id','api_retry','max_tokens'):
                for step in (0,1,len(replay)):
                    with self.subTest(marker=marker,retry=retry,step=step):
                        out = []
                        ev = engine.NativeEvents(SimpleNamespace(emit=out.append,progress=lambda text:None,check=lambda:None))
                        ev.feed(dict(type='assistant',message=dict(id='a',content=first)))
                        if retry=='api_retry':ev.feed(dict(type='system',subtype='api_retry',attempt=1))
                        if retry=='max_tokens':
                            ev.feed(dict(type='stream_event',event=dict(type='message_delta',delta=dict(stop_reason='max_tokens'))))
                        mid = 'a' if retry=='same-id' else 'b'
                        ev.feed(dict(type='stream_event',event=dict(type='message_start',message=dict(id=mid))))
                        if step:
                            for i in range(0,len(replay),step):
                                ev.feed(dict(type='stream_event',event=dict(type='content_block_delta',
                                    delta=dict(type='text_delta',text=replay[i:i+step]))))
                            ev.feed(dict(type='assistant',message=dict(id=mid,content=replay)))
                        out.append(ev.finish(replay))
                        self.assertEqual(''.join(out),replay)

    def test_matching_plain_fence_close_after_xml_is_a_continuation(self):
        for marker in (chr(96)*3,'~~~'):
            first, second = marker+'\n','<analysis>示例</analysis>\n'+marker+'\n完成'
            out = []
            ev = engine.NativeEvents(SimpleNamespace(emit=out.append,check=lambda:None))
            ev.feed(dict(type='assistant',message=dict(id='a',content=first)))
            ev.feed(dict(type='stream_event',event=dict(type='message_delta',delta=dict(stop_reason='max_tokens'))))
            ev.feed(dict(type='assistant',message=dict(id='b',content=second)))
            out.append(ev.finish(second))
            self.assertEqual(''.join(out),first+second)

    def test_inline_markup_survives_continuation_within_code(self):
        for width in (1,2):
            mark = chr(96)*width
            raw = '示例 '+mark+'XML <analysis>标签示例</analysis>'+mark+'。'
            for split in range(raw.index('X'),raw.index('<')+1):
                with self.subTest(width=width,split=split):
                    out = []
                    ev = engine.NativeEvents(SimpleNamespace(emit=out.append,check=lambda:None))
                    ev.feed(dict(type='assistant',message=dict(id='a',content=raw[:split])))
                    ev.feed(dict(type='stream_event',event=dict(type='message_delta',delta=dict(stop_reason='max_tokens'))))
                    ev.feed(dict(type='assistant',message=dict(id='b',content=raw[split:])))
                    out.append(ev.finish(raw[split:]))
                    self.assertEqual(''.join(out),raw)

    def test_retry_arms_a_silent_wait_timer(self):
        with patch('time.monotonic',return_value=100.) as clock, patch('select.select',return_value=([],[],[])):
            out = engine.Output(Mock(),True)
            out.frame = Mock()
            ev = engine.NativeEvents(out)
            def stream(kind,**fields):
                ev.feed(dict(type='stream_event',event=dict(type=kind,**fields)))
            stream('message_start',message=dict(id='first'))
            stream('content_block_start',index=0,content_block=dict(type='thinking'))
            stream('content_block_stop',index=0)
            stream('content_block_start',index=1,content_block=dict(type='text',text='开头'))
            stream('message_delta',delta=dict(stop_reason='max_tokens'))
            stream('message_start',message=dict(id='retry'))
            clock.return_value = 115.
            stream('content_block_start',index=0,content_block=dict(type='thinking'))
            clock.return_value = 175.
            out.check()
            stream('content_block_stop',index=0)
            clock.return_value += 120.
            out.check()
            frames = str(out.frame.call_args_list)
            self.assertEqual(frames.count('正在思考'),1)
            self.assertEqual(frames.count('等待 Claude Code 回复 · 1 分钟'),1)
            self.assertEqual(frames.count('等待 Claude Code 回复'),1)

    def test_long_task_still_shows_last_tool_and_failure(self):
        output=[]
        events=engine.NativeEvents(SimpleNamespace(emit=output.append,check=lambda:None))
        for i in range(1100):
            events._use(dict(name='Read',id=str(i)),False)
            events._result(dict(tool_use_id=str(i),is_error=i==1099))
        self.assertEqual(len(events.results),1100)
        self.assertEqual(len(output),2200)
        self.assertIn('#1100',output[-1])
        self.assertIn('未完成',output[-1])
        self.assertIn('23 tokens total',events._preview('Bash','23 tokens total'))
        self.assertIn('api_token=shown',events._preview('Read','23 tokens total\napi_token=shown'))

class StreamingStatus(unittest.TestCase):
    def test_wait_updates_stop_at_first_answer(self):
        stream = io.BytesIO()
        handler = Mock(wfile=stream)
        with patch.object(engine.select, 'select', return_value=([], [], [])), \
                patch.object(engine.time, 'monotonic', return_value=100.) as clock:
            out = engine.Output(handler, True)
            out.start()
            out.thinking()
            for elapsed, count in [(1.5, 1), (59.9, 1), (60., 2), (60.1, 2), (119.9, 2), (120., 3)]:
                clock.return_value = 100. + elapsed
                out.check()
                frames = choices(stream.getvalue().decode())
                self.assertEqual(sum('reasoning_content' in row['delta'] for row in frames), count)
                self.assertEqual(out.parts, [])
            self.assertIn(b': ping', stream.getvalue())
            out.emit('正文')
            clock.return_value += 120.
            out.check()
        frames = choices(stream.getvalue().decode())
        self.assertEqual(sum('role' in row['delta'] for row in frames), 1)
        stages = [row['delta']['reasoning_content'] for row in frames if 'reasoning_content' in row['delta']]
        self.assertIn('1 分钟', stages[1])
        self.assertIn('2 分钟', stages[2])
        self.assertEqual(frames[-1]['delta'], {'content': '正文'})
        self.assertEqual(out.parts, ['正文'])


class NativeProtocol(unittest.TestCase):
    def setUp(self):
        # Exercise the real receiver, event loop and receipt without a process or socket.
        self.st = SimpleNamespace(session=str(uuid4()), origin=None, workspace=Path('.'), cli_mode=None)
        bridge = SimpleNamespace(model=engine.CLI, store=None)
        self.turn = engine.Turn(bridge, self.st, 'test', 'test', True)
        job = self.turn.job = self.job = engine.Native.__new__(engine.Native)
        job.b, job.st, job.turn = bridge, self.st, self.turn
        job.session, job.folder, job.label = self.st.session, self.st.workspace, 'fixture'
        job.ev, job.additions = engine.NativeEvents(self.turn), engine._Additions()
        job._bind(engine._CliChannel(SimpleNamespace(stdout=None)))
        job.channel.submitting('fixture',primary=True)  # send() is replaced below
        job.handshake, job.close, job.stop, job.send = Mock(), Mock(), Mock(), Mock()

    def question(self, choice, *, withdraw=False):
        job = self.job
        self.st.io = threading.RLock()
        job.ids, job.seen, job.tools = set(), set(), {'AskUserQuestion'}
        job._accept = lambda name: name in job.tools
        job.open_controls['request']=set()
        data = dict(questions=[dict(header='测试', question='要哪一种？', multiSelect=False,
                                    options=[dict(label=x, description='') for x in ('取消回答','两种')])])
        packet = dict(type='control_request', request_id='request', request=dict(
            subtype='can_use_tool',tool_name='AskUserQuestion',tool_use_id='question',input=data))
        job.ev.feed(packet)
        def respond(row):
            self.assertEqual(row[0],'question')
            self.turn.resume_card('answer',choice)
            if withdraw:job.withdrawn.add('request')
        with patch.object(self.turn.events,'put',side_effect=respond):
            job.control(packet)

    def test_cancel_is_scoped_to_one_returned_question_and_collapsed(self):
        self.question('取消回答')
        ev = self.job.ev
        ev._use(dict(name='AskUserQuestion',id='other'),False)
        for tid in ('other','question','question'):
            ev._result(dict(tool_use_id=tid,is_error=True,content='用户已取消'))
        text = ''.join(v for k,v in self.turn.events.queue if k=='text')
        progress = ''.join(v for k,v in self.turn.events.queue if k=='progress')
        self.assertEqual(progress.count('用户已取消'),1)
        self.assertNotIn('用户已取消',text)
        self.assertEqual(text.count('未完成'),1)
        self.assertIn('工具 #2',text)
        self.assertEqual(ev.results,{'other':False,'question':False})
        self.assertEqual(ev.cancelled_questions,1)

    def test_same_named_real_answer_and_free_text_are_not_cancellations(self):
        for choice in ('「取消回答」',engine._Answer('取消回答')):
            with self.subTest(kind=type(choice)):
                self.job.ev = engine.NativeEvents(self.turn)
                self.question(choice)
                response = self.job.send.call_args.args[0]['response']['response']
                self.assertEqual(response['updatedInput']['answers'],{'要哪一种？':'取消回答'})
                self.job.ev._result(dict(tool_use_id='question',is_error=True))
                self.assertEqual(self.job.ev.cancelled_questions,0)
                self.assertIn('未完成',engine._d41_rows(self.job.ev)[0])

    def test_withdrawn_question_does_not_claim_a_later_error(self):
        self.question('取消回答',withdraw=True)
        self.job.send.assert_not_called()
        self.job.ev._result(dict(tool_use_id='question',is_error=True))
        self.assertEqual(self.job.ev.cancelled_questions,0)

    def test_idle_cancel_only_marks_the_background_stream_before_reply(self):
        job = self.job
        job.background_controls.add('request')
        stream = job.channel.activity_stream = engine._ActivityStream(engine._Activity(),None,None)
        stream.capture(dict(type='assistant',session_id=job.session,message=dict(content=[
            dict(type='tool_use',name='AskUserQuestion',id='question')])))
        def immediate_result(reply):
            stream.capture(dict(type='user',session_id=job.session,message=dict(content=[
                dict(type='tool_result',tool_use_id='question',is_error=True)])))
        job.send.side_effect = immediate_result
        self.question(None)
        self.assertEqual(stream.outputs.lookup(None).cancelled_questions,1)
        self.assertNotIn('未完成',''.join(stream.outputs.lookup(None).channel.parts))
        job.ev._result(dict(tool_use_id='question',is_error=True))
        self.assertEqual(job.ev.cancelled_questions,0)

    def test_cleanup_is_independent_of_result(self):
        def fail():
            raise OSError('private filename')
        job = self.job
        job.close = fail
        job.next = lambda deadline: dict(type='result',subtype='success',result='native answer',
                                          session_id=job.session,user_message_uuid=job.prompt_uuid)
        job.run('fixture')
        self.assertTrue(job.st.receipt['ok'])
        self.assertTrue(job.st.receipt['cleanup_failed'])
        text = ''.join(value for kind,value in job.turn.events.queue if kind=='text')
        self.assertIn('native answer',text)
        self.assertIn('清理进程',text)
        self.assertNotIn('private filename',text)

    def test_progress_storage_failure_never_cancels_running_job(self):
        st = self.st
        st.current = self.job.turn
        st.current.thread = SimpleNamespace(ident=1)
        st.meta = None
        st.io = threading.RLock()
        def fail(state):
            raise OSError('simulated full disk')
        st.seen = engine._Consumed(SimpleNamespace(save=fail),st,[])
        with self.assertRaises((OSError,engine.Blocked)):
            engine._task_progress(self.job.b,'task','query',None,st)
        self.assertFalse(st.current.cancel.is_set())
        self.assertIs(st.current,self.job.turn)
        self.assertIn(('query','user',''),st.seen)

    def test_merged_result_alone_acknowledges_the_submitted_addition(self):
        job = self.job
        lane = job.additions
        lane.ready = True
        lane.offer('immediate')
        uid, = lane.pending
        def receive(deadline):
            lane.drain(job)
            self.assertEqual(job.send.call_count, 2)
            self.assertFalse(getattr(job, '_receipt_last', None), 'waited for a second result')
            return dict(type='result',subtype='success',session_id=job.session,
                        user_message_uuids=[job.prompt_uuid,uid],result='one answer')
        job.next = receive
        job.run('fixture')
        self.assertEqual(job.st.receipt['added'], 1)
        self.assertEqual(job.st.receipt['unconfirmed'], 0)
        self.assertEqual(self.text(), 'one answer')

    def check_addition_tool_numbers(self, sequential, first_failed=False):
        job = self.job
        lane = job.additions
        lane.ready = True
        lane.offer('second', sequential=sequential)
        uid, = lane.pending

        def packets():
            for tid, message in (('first-tool', job.prompt_uuid), ('second-tool', uid)):
                yield dict(type='assistant', message=dict(content=[
                    dict(type='tool_use', id=tid, name='Bash', input={'command':'test-only'})]))
                for _ in range(2):
                    yield dict(type='user', message=dict(content=[
                        dict(type='tool_result', tool_use_id=tid, is_error=True, content='Exit code 9')]))
                if first_failed and message == job.prompt_uuid:
                    yield dict(type='assistant', message=dict(content='first <'))
                    yield dict(type='result', subtype='error_during_execution',
                               user_message_uuids=[message], errors=['native-failure'])
                else:
                    yield dict(type='result', subtype='success', user_message_uuids=[message], result='answer')
        events = packets()
        def receive(deadline):
            lane.drain(job)
            return dict(next(events), session_id=job.session)
        job.next = receive
        self.turn.execute = lambda: job.run('first')
        self.turn.run()
        delivered = []
        while not self.turn.events.empty():
            delivered.append(self.turn.events.get_nowait())
        text = ''.join(value for kind, value in delivered if kind == 'text')
        self.assertEqual(job.send.call_count, 2)
        self.assertEqual(self.st.receipt['ok'], not first_failed)
        if first_failed:
            self.assertEqual(self.st.receipt['status'], 'failed')
            self.assertIn('first <\n', text)
            self.assertLess(text.index('native-failure'), text.index('answer'))
        self.assertEqual((self.st.receipt['tools'], self.st.receipt['errors']), (2, 2))
        progress = ''.join(value for kind, value in delivered if kind == 'progress')
        details = '\n'.join(self.st._detail41['rows'])
        for number in (1, 2):
            label = f'工具 #{number} · '
            self.assertEqual(text.count(label), 1, text)
            self.assertEqual(progress.count(label), 0, progress)
            self.assertEqual(details.count(label), 1, details)
        self.assertLess(text.rindex('answer'), text.index('工具 #1'))

    def test_immediate_addition_keeps_tool_numbers(self):
        self.check_addition_tool_numbers(False)

    def test_sequential_addition_keeps_tool_numbers(self):
        self.check_addition_tool_numbers(True)

    def test_in_flight_addition_keeps_tool_numbers_after_failed_result(self):
        self.check_addition_tool_numbers(False, first_failed=True)

    def test_failed_result_follows_the_streamed_text_in_its_own_words(self):
        job = self.job
        packets = iter([
            dict(type='stream_event', event=dict(type='content_block_delta', index=0,
                 delta=dict(type='text_delta', text='正文<think>标签</think> a <'))),
            dict(type='result', subtype='success', is_error=True, result='token: rejected by provider',
                 errors=['native-failure', 'x'*3000+' end of a long error'])])
        job.next = lambda deadline: dict(next(packets), session_id=job.session, user_message_uuid=job.prompt_uuid)
        self.turn.execute = lambda: job.run('fixture')
        self.turn.run()
        self.assertEqual(self.st.receipt['status'], 'failed')
        self.assertRegex(self.text(), r'^正文<think>标签</think> a <\n+Claude Code 本轮未完成')
        for text in ('native-failure', 'token: rejected by provider', 'x end of a long error'):
            self.assertEqual(self.text().count(text), 1)
        job.send.assert_called_once()

    def test_failed_background_notifications_keep_their_own_public_tail(self):
        job = self.job
        box = engine._Activity()
        idle = engine._ActivityStream(box, None, None)
        for event in (dict(type='assistant', message=dict(content='通知 <th')),
                      dict(type='result', subtype='error_during_execution', errors=['native-failure'])):
            event['session_id'] = job.session
            job._notification(event)
            idle.capture(event)
        progress = ''.join(value for kind, value in self.turn.events.queue if kind == 'progress')
        self.assertEqual(self.text(), '')
        self.assertEqual(len(box.rows), 1)
        for text in (progress, box.rows[0]['text']):
            self.assertTrue(text.startswith('通知 <th\n'), text)
            self.assertEqual(text.count('native-failure'), 1)

    def receive(self, separator=b'', answer='final answer', stop='end_turn'):
        def line(kind, **fields):
            return (json.dumps(dict(type=kind, **fields))+'\n').encode()
        data = line('stream_event', event=dict(type='content_block_start', index=0,
                    content_block=dict(type='thinking', thinking='private-sample')))
        data += separator
        data += line('stream_event', event=dict(type='content_block_stop', index=0))
        data += line('assistant', message=dict(content=[dict(type='text', text=answer)]))
        data += line('stream_event', event=dict(type='message_delta', delta=dict(stop_reason=stop)))
        data += line('result', session_id=self.job.session, subtype='success', result=answer, stop_reason=stop)
        self.read(data)

    def read(self, data):
        self.job.proc.stdout = io.BytesIO(data)
        self.job.channel.receive()
        # The prepared stream is read before run() chooses its message ID.
        following = self.job.next
        def renamed(deadline):
            event = following(deadline)
            if isinstance(event, engine._OwnedFrame) and event['type'] == 'result':
                event.owners = {self.job.prompt_uuid}
            return event
        self.job.next = renamed

    def text(self):
        return ''.join(value for kind, value in self.turn.events.queue if kind == 'text')

    def test_blank_lines_between_thinking_and_answer(self):
        self.receive(b'\r\n \t\r\n\n')
        self.job.run('fixture')
        self.assertEqual(self.text(), 'final answer')
        self.assertTrue(self.st.receipt['ok'])
        self.job.send.assert_called_once()

    def test_result_before_card_display_retires_request_without_a_decision(self):
        job = self.job
        job.ids, job.seen = set(), set()
        job._grant = Mock(side_effect=AssertionError('must not display an obsolete card'))
        request = dict(type='control_request', request_id='first', request=dict(
            subtype='can_use_tool', tool_name='Bash', tool_use_id='one', input=dict(command='example')))
        def put(packet):
            if packet and packet['type'] == 'result':
                self.assertIn('first', job.withdrawn)
            job.inbox.put_nowait(packet)
        job.channel.put = put
        self.receive((json.dumps(request)+'\n').encode() + b'{"type":"keep_alive"}\n'*600)
        self.assertEqual(job.withdrawn, {'first'})
        self.assertFalse(job.open_controls)
        self.assertFalse(any(p and p['type'] == 'keep_alive' for p in job.inbox.queue))
        job.run('fixture')
        self.assertEqual(self.text().count('final answer'), 1)
        self.assertTrue(self.st.receipt['ok'])
        job.send.assert_called_once()
        job._grant.assert_not_called()

    def test_eof_without_result_retires_unanswered_request(self):
        job = self.job
        job.proc.stdout = io.BytesIO(b'{"type":"control_request","request_id":"open"}\n')
        job.channel.receive()
        self.assertEqual(job.withdrawn, {'open'})
        self.assertFalse(job.open_controls)
        self.assertEqual(job.next(None)['request_id'], 'open')
        with self.assertRaisesRegex(engine.Blocked, '已退出'):
            job.next(None)
        job.send.assert_not_called()

    def test_malformed_data_does_not_authorize_later_output(self):
        self.receive(b'private-sample invalid JSON\n')
        with patch.object(engine, '_live_log') as log, self.assertRaises(engine.Blocked) as failure:
            self.job.run('fixture')
        log.assert_any_call(self.job.b, 'native_stream_ended', task='fixture', reason='malformed')
        self.assertNotIn('private-sample', str(log.call_args_list))
        self.assertNotIn('private-sample', str(failure.exception))
        self.assertNotIn('final answer', self.text())
        self.assertFalse(self.st.receipt['ok'])
        self.job.close.assert_called_once()

    def check_missing_answer(self, answer, stop='end_turn'):
        self.receive(answer=answer, stop=stop)
        self.job.run('fixture')
        if stop == 'max_tokens':
            self.assertIn('上限', self.text())
        self.assertEqual(self.text().count('未返回正文'), 1)
        self.assertNotIn('private-sample', self.text())
        self.assertTrue(self.st.receipt['ok'])
        self.assertEqual(self.st.receipt['status'], 'complete')
        self.assertIn('未返回正文', engine._receipt_text(self.st.receipt))
        self.job.send.assert_called_once()
        self.job.close.assert_called_once()

    def test_only_thinking(self):
        self.check_missing_answer('')

    def test_compaction_with_and_without_answer(self):
        boundary = b'{"type":"system","subtype":"compact_boundary"}\n'
        for prompt, answer, expected in [('fixture', '', '未返回正文'),
                                         ('fixture', 'reply', 'reply'),
                                         ('/compact keep notes', '', '上下文已压缩')]:
            with self.subTest(prompt=prompt, answer=answer):
                self.setUp()
                self.receive(boundary, answer=answer)
                self.job.run(prompt)
                self.assertTrue(self.st.receipt['ok'] and self.st.receipt['compact'])
                self.assertEqual(self.text().count(expected), 1)
                self.assertEqual('no_text' in self.st.receipt, expected == '未返回正文')
                self.assertEqual(self.text().count('未返回正文'), int(expected == '未返回正文'))
                self.job.send.assert_called_once()

    def test_result_only_whitespace_is_not_an_answer(self):
        packet = dict(type='result', session_id=self.job.session, subtype='success', result=' \n')
        self.read((json.dumps(packet)+'\n').encode())
        self.job.run('fixture')
        self.assertTrue(self.st.receipt['ok'] and self.st.receipt.get('no_text'))
        self.assertEqual(self.text().count('未返回正文'), 1)

    def test_only_whitespace_after_thinking(self):
        self.check_missing_answer(' \n\t ')
