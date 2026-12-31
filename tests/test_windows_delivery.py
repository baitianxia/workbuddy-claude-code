"""No socket or CLI. Exercise the actual request handler with broken output streams."""
import io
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


class Delivery(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.one = engine.One(self.base, 'unused', None, model=engine.CLI)
        self.addCleanup(self.one.close)
        self.enterContext(patch.object(engine.Output, 'check', lambda out: None))
        self.verdict = self.enterContext(patch.object(
            engine.winorigin, 'desktop_request', return_value=(True, None, '')))
        self.state = self.one.states['task'] = engine.State(self.one, None)
        self.server = SimpleNamespace(one=self.one, key='fixture')

    def post(self, text=None, *, stream=True, fail=None, rid=None, mid=None, messages=None):
        if messages is None:
            messages = [dict(role='user', content=text)]
        payload = json.dumps(dict(model=engine.LABEL, stream=stream,
            tools=[dict(type='function', function=dict(name='AskUserQuestion'))],
            messages=messages)).encode()
        headers = ['POST /v1/chat/completions HTTP/1.1', 'Host: 127.0.0.1:18468',
                   'Authorization: Bearer fixture', 'Content-Type: application/json',
                   f'Content-Length: {len(payload)}', 'X-Conversation-ID: task',
                   f'X-Conversation-Request-ID: {rid or uuid4().hex}']
        if mid is not None:
            headers.append('X-Conversation-Message-ID: '+mid)
        conn = Mock()
        conn.makefile.return_value = io.BytesIO(('\r\n'.join(headers)+'\r\n\r\n').encode()+payload)
        sent, failures = bytearray(), []

        def write(data):
            if fail and fail in data:
                failures.append(fail)
                raise BrokenPipeError()
            sent.extend(data)

        conn.sendall.side_effect = write
        engine.API(conn, ('127.0.0.1', 50911), self.server)
        self.assertEqual(failures, [fail] if fail else [])
        return sent.decode()

    def completion(self, messages, *, stream, rid, mid=None):
        wire = self.post(messages=messages, stream=stream, rid=rid, mid=mid)
        headers, body = wire.split('\r\n\r\n', 1)
        self.assertIn(' 200 ', headers.splitlines()[0])
        if stream:
            data = [line[6:] for line in body.splitlines() if line.startswith('data: ')]
            self.assertEqual(data[-1], '[DONE]')
            choices = [json.loads(line)['choices'][0] for line in data[:-1]]
            chunks = [choice['delta'] for choice in choices]
        else:
            choices = json.loads(body)['choices']
            chunks = [choices[0]['message']]
        calls = [call for chunk in chunks for call in chunk.get('tool_calls', [])]
        self.assertEqual(choices[-1]['finish_reason'], 'tool_calls' if calls else 'stop')
        return ''.join(chunk.get('content') or '' for chunk in chunks), calls

    @staticmethod
    def complete_turn(turn, result):
        turn.st.session = turn.st.session or str(uuid4())
        turn.job = SimpleNamespace(session=turn.st.session, native_result_received=True)
        turn.st.receipt = dict(status='complete', ok=True, tools=0, completed=0, errors=0)
        return result

    def test_input_envelope_keeps_the_payload_and_does_not_reinterpret_it(self):
        payload = '    if ok:\r\n        return 42  \r\n'
        lane = engine._Additions()
        lane.ready = True
        lane.offer('old')
        lane.manage('修改追加 '+lane.key+'-1\r\n'+payload)
        with self.subTest(channel='edit'):
            self.assertEqual(next(iter(lane.pending.values()))[1], payload)
        for prefix in ('后台任务', '可插话', '连续插话'):
            with self.subTest(channel=prefix):
                task = engine._task_input(prefix+'\r\n'+payload)
                self.assertEqual(engine._front_prompt(task.text), payload)
        for text in ('压缩上下文 保留A', '上下文', '启用扩展', payload):
            with self.subTest(channel='plan', text=text), patch.object(engine, 'Native') as job:
                turn = engine.Turn(self.one, self.state, 'rid', '/plan '+text, True)
                turn.desktop_proof = True
                turn.execute()
                job.return_value.run.assert_called_once_with(text)
                self.assertTrue(turn.plain)
                self.assertEqual(self.state.next_mode, 'plan')
                self.state.next_mode = None

    def test_delivery_identity_is_independent_of_desktop_history(self):
        calls = []
        rid = uuid4().hex

        def run(turn):
            calls.append(turn.prompt)
            return self.complete_turn(turn, 'A'+str(len(calls)))

        def send(*lines, request=rid, mid=None):
            items = [dict(role='assistant' if i%2 else 'user', content=line) for i,line in enumerate(lines)]
            return self.completion(items, stream=False, rid=request, mid=mid or uuid4().hex)[0]

        with patch.object(engine.Turn, 'execute', run):
            original = uuid4().hex
            self.assertEqual(send('Q1', mid=original), 'A1')
            self.assertEqual(send('Q1', 'A1', 'Q2'), 'A2')
            self.assertEqual(send('Q2', 'wrong', 'Q1'), 'A3')
            self.assertEqual(send('Q2', 'wrong', '/wb 追加指令 Q3', request=uuid4().hex), 'A4')
            self.assertNotIn('A1', send('Q2', 'A2', 'different', mid=original))
            self.assertEqual(send('Q2', 'A2', '    /wb 停止任务'), 'A5')
            self.assertEqual(calls, ['Q1', 'Q2', 'Q1', 'Q3', '    /wb 停止任务'])

    def test_request_id_only_cannot_replay_an_answer_or_infer_a_followup(self):
        calls = []
        def run(turn):
            calls.append(turn.prompt)
            return self.complete_turn(turn, 'original-answer')

        with patch.object(engine.Turn, 'execute', run):
            rid = uuid4().hex
            first = [dict(role='user', content='Q1')]
            history = first + [dict(role='assistant', content='original-answer'), dict(role='user', content='Q2')]
            self.assertEqual(self.completion(first, stream=False, rid=rid), ('original-answer', []))
            self.assertEqual(self.completion(first, stream=True, rid=rid), ('', []))
            self.assertNotIn('original-answer', self.completion(history, stream=False, rid=rid)[0])
            self.assertEqual(calls, ['Q1'])

    def test_retry_during_final_write_cannot_take_the_answer(self):
        rid, mid = uuid4().hex, uuid4().hex
        original = engine.API.output
        retry = []

        def delayed(handler, code, data, *args):
            if isinstance(data, bytes) and b'original-answer' in data and not retry:
                retry.append(self.post('Q1', rid=rid, mid=mid, stream=True))
            return original(handler, code, data, *args)

        with patch.object(engine.Turn, 'execute', return_value='original-answer') as run, \
                patch.object(engine.API, 'output', delayed):
            self.assertIn('original-answer', self.post('Q1', rid=rid, mid=mid, stream=False))
            self.assertEqual(len(retry), 1)
            self.assertNotIn('original-answer', retry[0])
            run.assert_called_once()

    def test_durable_message_id_also_reserves_the_request_fallback(self):
        rid = uuid4().hex
        keys = [(rid, 'user', 'message-'+engine.digest(uuid4().hex)) for _ in range(2)]
        root = self.base/'ledger'
        with engine.AcceptanceStore(root) as store:
            one = engine.One(root, 'unused', None, model=engine.CLI)
            self.addCleanup(one.close)
            st = store.state(one, 'fixture', None)
            for key in keys:
                engine._claim_input(st, key)
            restored = store.state(one, 'fixture', None)
            for key in [*keys, (rid, 'user', '')]:
                self.assertIn(key, restored.seen)
                with self.assertRaises(engine.Blocked):
                    engine._claim_input(restored, key)
            self.assertEqual(len(restored.seen), 3)

    def test_unexpected_delivery_error_detaches_instead_of_cancelling(self):
        for card in (False, True):
            with self.subTest(card=card):
                rid = uuid4().hex
                turn = engine.Turn(self.one, self.state, rid, 'Q', True)
                turn.desktop_proof = True
                self.state.current = turn
                try:
                    if card:
                        turn.front_card = dict(id='front')
                        headers = {'X-Conversation-ID':'task', 'X-Conversation-Request-ID':rid}
                        body = dict(model=engine.LABEL, messages=[dict(role='tool', tool_call_id='front', content='')])
                        with patch.object(self.one, '_verify_origin', return_value=True), \
                                patch.object(engine, '_front_reply', side_effect=RuntimeError('transport')), \
                                self.assertRaisesRegex(RuntimeError, 'transport'):
                            self.one.dispatch(headers, body)
                    else:
                        out = SimpleNamespace(check=lambda:None, emit=Mock(side_effect=RuntimeError('transport')))
                        turn.events.put(('text','partial'))
                        with self.assertRaisesRegex(RuntimeError, 'transport'):
                            self.one._read_reply(self.state,turn,(rid,'user',''),'mark','',out,False)
                        self.assertEqual(turn.events.get_nowait(), ('text','partial'))
                    self.assertFalse(turn.cancel.is_set())
                    self.assertTrue(turn.detached and turn.recovering)
                finally:
                    self.state.current = None

    def test_same_request_followup_accepts_split_or_repeated_delivered_answer(self):
        first = dict(role='user', content='出五道题')
        last = dict(role='user', content='再换一批')
        answer = '完成。\n\n已生成新题。'
        variants = ([answer[:4], answer[4:]], [answer, answer], [answer+'\n\n'+answer])
        for stream in (True, False):
            for parts in variants:
                with self.subTest(stream=stream, parts=parts):
                    prompts = []
                    rid = uuid4().hex

                    def run(turn):
                        prompts.append(turn.prompt)
                        return self.complete_turn(turn, answer if len(prompts) == 1 else '第二批完成。')

                    with patch.object(engine.Turn, 'execute', run):
                        self.assertEqual(self.completion([first], stream=stream, rid=rid), (answer, []))
                        history = [dict(role='assistant', content=part) for part in parts]
                        chain = [first, *history, last]
                        mid = uuid4().hex
                        text, calls = self.completion(chain, stream=stream, rid=rid, mid=mid)
                        self.assertEqual('第二批完成。', text)
                        self.assertFalse(calls)
                        self.assertEqual(self.completion(chain, stream=stream, rid=rid, mid=mid), ('', []))
                        self.assertEqual(prompts, [first['content'], last['content']])

    def test_same_request_new_message_can_repeat_question_once(self):
        question = dict(role='user', content='再来一批')
        for stream in (True, False):
            with self.subTest(stream=stream):
                prompts = []
                rid, first, second = (uuid4().hex for _ in range(3))

                def run(turn):
                    prompts.append(turn.prompt)
                    return self.complete_turn(turn, f'第 {len(prompts)} 批')

                with patch.object(engine.Turn, 'execute', run):
                    text, _ = self.completion([question], stream=stream, rid=rid, mid=first)
                    self.assertEqual(text, '第 1 批')
                    chain = [question, dict(role='assistant', content=text), question]
                    reply, _ = self.completion(chain, stream=stream, rid=rid, mid=second)
                    self.assertEqual('第 2 批', reply)
                    self.assertNotIn('第 1 批', reply)
                    self.assertEqual(self.completion(chain, stream=stream, rid=rid, mid=second), ('', []))
                    self.assertEqual(prompts, [question['content']] * 2)

    def test_verified_message_id_keeps_repeated_prompts_distinct_without_history(self):
        for stream in (True, False):
            with self.subTest(stream=stream):
                prompts = []
                rid, first, second, third = (uuid4().hex for _ in range(4))

                def run(turn):
                    prompts.append(turn.prompt)
                    return self.complete_turn(turn, 'A'+str(len(prompts)))

                def send(mid, *lines):
                    messages = [dict(role='assistant' if i%2 else 'user', content=line)
                                for i,line in enumerate(lines)]
                    return self.completion(messages, stream=stream, rid=rid, mid=mid)[0]

                with patch.object(engine.Turn, 'execute', run):
                    self.assertEqual(send(first, 'Q1'), 'A1')
                    self.assertEqual(send(second, 'Q1', 'A1', 'Q2'), 'A2')
                    self.assertNotIn('A1', send(None, 'Q1'))
                    self.assertNotIn('A1', send('invalid id', 'Q1'))
                    self.assertEqual(send(third, 'Q1'), 'A3')
                    self.assertEqual(send(third, 'Q1'), '')
                    self.assertEqual(send(first, 'Q1'), '')
                    self.assertEqual(send(uuid4().hex, 'Q1'), 'A4')
                    self.assertEqual(prompts, ['Q1', 'Q2', 'Q1', 'Q1'])

    def test_same_request_diagnostics_and_side_channels_use_their_own_delivery_ids(self):
        rid = uuid4().hex
        def send(text, mid):
            return self.completion([dict(role='user',content=text)], stream=False, rid=rid, mid=mid)[0]
        with patch.object(engine.Turn,'execute',return_value='native'):
            self.assertEqual(send('Q', uuid4().hex), 'native')
        self.assertIn(engine.VERSION, send('/wb 桥接状态', uuid4().hex))
        for command in ('任务进度','后台通知','并行任务','消息状态','队列','追加指令 补充','停止任务'):
            with self.subTest(command=command):
                mid = uuid4().hex
                first = send('/wb '+command, mid)
                self.assertNotIn('已处理', first)
                self.assertIn('已处理', send('/wb '+command, mid))
                self.assertEqual(first, send('/wb '+command, uuid4().hex))

    def test_delivered_card_retry_is_quiet_and_followup_accepts_full_tool_history(self):
        first = dict(role='user', content='运行测试')
        last = dict(role='user', content='解释结果')
        for stream in (True, False):
            with self.subTest(stream=stream):
                prompts, approvals = [], []
                rid = uuid4().hex

                def run(turn):
                    prompts.append(turn.prompt)
                    if turn.prompt == first['content']:
                        approvals.append(turn.approval('命令审批', '允许本次测试吗？'))
                        return self.complete_turn(turn, '执行完成。')
                    return self.complete_turn(turn, '这是结果说明。')

                with patch.object(engine.Turn, 'execute', run):
                    mid = uuid4().hex
                    _, (card,) = self.completion([first], stream=stream, rid=rid, mid=mid)
                    self.assertEqual(self.completion([first], stream=stream, rid=rid, mid=mid)[1], [card])
                    args = json.loads(card['function']['arguments'])
                    title = args['questions'][0]['question']
                    call = dict(role='assistant', tool_calls=[card])
                    result = dict(role='tool', tool_call_id=card['id'], content=f' · {title} → {engine.YES}')
                    submitted = [first, call, result]
                    answer, calls = self.completion(submitted, stream=stream, rid=rid, mid=mid)
                    self.assertEqual((answer, calls), ('执行完成。', []))
                    display = dict(call, content='', reasoning_content='进度')
                    args['answers'] = {title: engine.YES}
                    structured = dict(card, function=dict(card['function'], arguments=args))
                    normalized = [first, dict(display, tool_calls=[structured]), result]
                    for variant in (submitted, [first, display, result], normalized):
                        with self.subTest(retry=variant[1]):
                            text, calls = self.completion(variant, stream=stream, rid=rid)
                            self.assertEqual((text.strip(), calls), ('', []))
                    changed = dict(result, content=f' · {title} → {engine.NO}')
                    text, calls = self.completion([first, call, changed], stream=stream, rid=rid)
                    self.assertNotIn(answer, text)
                    self.assertFalse(calls)
                    self.assertEqual(approvals, [True])
                    chain = [*normalized, dict(role='assistant', content=answer), last]
                    text, calls = self.completion(chain, stream=stream, rid=rid, mid=uuid4().hex)
                    self.assertEqual('这是结果说明。', text)
                    self.assertFalse(calls)
                    self.assertEqual(prompts, [first['content'], last['content']])
                    self.assertEqual(approvals, [True])

    def test_delivered_identified_message_is_not_echoed_but_broken_card_is_recoverable(self):
        for stream in (True, False):
            with self.subTest(stream=stream):
                rid, mid = uuid4().hex, uuid4().hex
                calls = []

                def run(turn):
                    calls.append(turn.prompt)
                    if turn.prompt == 'ask':
                        calls.append(turn.request('Claude 提问', '请选择', [('甲','a'), ('乙','b')]))
                    return self.complete_turn(turn, 'native-result')

                with patch.object(engine.Turn, 'execute', run):
                    prompt = [dict(role='user',content='ordinary')]
                    self.assertEqual(self.completion(prompt, stream=stream, rid=rid, mid=mid), ('native-result', []))
                    self.assertEqual(self.completion(prompt, stream=stream, rid=rid, mid=mid), ('', []))
                    rid = uuid4().hex
                    prompt = [dict(role='user',content='ask')]
                    _, (card,) = self.completion(prompt, stream=stream, rid=rid)
                    title = json.loads(card['function']['arguments'])['questions'][0]['question']
                    submitted = [*prompt, dict(role='assistant',tool_calls=[card]),
                                 dict(role='tool',tool_call_id=card['id'],content=f' · {title} → 甲')]
                    self.post(messages=submitted, stream=stream, rid=rid, fail=b'[DONE]' if stream else b'native-result')
                    pickup = [dict(role='user',content='/wb 接回任务')]
                    self.assertEqual(self.completion(pickup, stream=stream, rid=uuid4().hex), ('native-result', []))
                    self.assertEqual(calls, ['ordinary', 'ask', '甲'])

    def ask(self, turn):
        self.chosen.append(turn.prompt)
        turn.emit('先说明一下。')
        # Like a native request, which outlives the stream that showed it.
        turn.job = SimpleNamespace(waiting_on='q', guard=threading.Lock(), withdrawn=set(), session=None, native_result_received=False)
        self.chosen.append(turn.request('Claude 提问', '请选择', [('甲','a'), ('乙','b')]))
        turn.job.waiting_on = None
        return self.complete_turn(turn, 'native-result')

    def reply(self, prompt, card, choice='甲'):
        title = json.loads(card['function']['arguments'])['questions'][0]['question']
        return [*prompt, dict(role='assistant', tool_calls=[card]), dict(role='tool', tool_call_id=card['id'], content=f' · {title} → {choice}')]

    def test_a_repeated_request_continues_with_its_own_broken_reply(self):
        prompt = [dict(role='user', content='ask')]
        with patch.object(engine.Turn, 'execute', lambda turn: self.ask(turn)):
            for broken in ('说明'.encode(), b'tool_calls', b'[DONE]'):
                with self.subTest(broken=broken):
                    self.chosen = []
                    rid, mid = uuid4().hex, uuid4().hex
                    self.post(messages=prompt, rid=rid, mid=mid, fail=broken)
                    # Another message does not take it over.
                    self.assertIn('待接回', self.post('other'))
                    self.assertIn('已处理', self.post('changed', rid=rid, mid=mid))
                    text, (card,) = self.completion(prompt, stream=True, rid=rid, mid=mid)
                    self.assertEqual(text, '先说明一下。')
                    answer = self.reply(prompt, card)
                    self.post(messages=answer, rid=rid, fail=b'native-result')
                    self.assertEqual(self.completion(answer, stream=True, rid=rid), ('native-result', []))
                    self.assertIn('已处理', self.post(messages=answer, rid=rid))
                    self.assertEqual(self.chosen, ['ask', '甲'])

    def test_a_card_that_arrived_can_be_answered_after_its_stream_broke(self):
        self.chosen, prompt, rid = [], [dict(role='user', content='ask')], uuid4().hex
        with patch.object(engine.Turn, 'execute', lambda turn: self.ask(turn)):
            self.post(messages=prompt, rid=rid, fail=b'[DONE]')
            turn = self.state.current
            self.assertTrue(turn.detached)
            card = turn.pending
            self.assertIn('接回任务', self.post(messages=self.reply(prompt, dict(card, id='call_other')), rid=rid))
            self.assertEqual(self.completion(self.reply(prompt, card), stream=True, rid=rid), ('native-result', []))
        self.assertEqual(self.chosen, ['ask', '甲'])

    def test_an_unusable_answer_returns_the_card_without_the_text_before_it(self):
        self.chosen, prompt, rid = [], [dict(role='user', content='ask')], uuid4().hex
        with patch.object(engine.Turn, 'execute', lambda turn: self.ask(turn)):
            text, (card,) = self.completion(prompt, stream=True, rid=rid)
            self.assertEqual(text, '先说明一下。')
            lost = self.reply(prompt, card)
            lost[-1]['content'] = '无法识别'
            self.assertIn('接回任务', self.post(messages=lost, rid=rid))
            self.assertIn('已处理', self.post(messages=self.reply(prompt, card), rid=rid))
            rid = uuid4().hex
            text, (again,) = self.completion([dict(role='user', content='/wb 接回任务')], stream=True, rid=rid)
            self.assertEqual(text, '')
            self.assertNotEqual(again['id'], card['id'])
            self.assertEqual(self.completion(self.reply(prompt, again, '乙'), stream=True, rid=rid), ('native-result', []))
        self.assertEqual(self.chosen, ['ask', '乙'])

    def test_new_request_does_not_cancel_an_existing_live_turn(self):
        old = self.state.current = engine.Turn(self.one, self.state, 'old', 'first', True)
        old.thread = Mock()
        old.thread.is_alive.return_value = True
        self.assertIn('本条未发送', self.post('second'))
        self.assertIs(self.state.current, old)
        self.assertFalse(old.cancel.is_set())
        old.thread.join.assert_not_called()
        self.state.current = None

    def test_spooled_text_follows_event_order_with_multiple_drains(self):
        turn = engine.Turn(self.one, self.state, 'rid', 'prompt', True)
        text = '中' * (100 * 1024)
        turn.detached = True
        for _ in range(2):
            turn.emit(text)
            self.assertEqual(turn.events.get_nowait(), ('text', text))
        turn.detached = False
        for attr in ('front_card', 'shown_tool'):
            setattr(turn, attr, object())
            for _ in range(20000):
                turn.emit('一二三四五六七八九十')
            self.assertEqual(turn.events.qsize(), 1)
            record = turn.events.queue[0][1]
            self.assertGreater(record.saved, 0)
            self.assertLessEqual(len(record.tail), engine._BG_LIMIT)
            turn.events.put(('question', 'marker'))
            turn.emit('tail')
            self.assertEqual(turn.events.get_nowait(), ('text', '一二三四五六七八九十'*20000))
            self.assertEqual(turn.events.get_nowait(), ('question', 'marker'))
            self.assertEqual(turn.events.get_nowait(), ('text', 'tail'))
            self.assertTrue(turn.events.empty())
            del record
            setattr(turn, attr, None)

    def test_tempfile_failure_falls_back_without_interrupt(self):
        turn = engine.Turn(self.one, self.state, 'rid', 'prompt', True)
        turn.detached = True
        with patch.object(engine, '_BG_LIMIT', 2), patch.object(
                engine.tempfile, 'TemporaryFile', side_effect=OSError()):
            turn.emit('准备')
            turn.emit('就绪')
            self.assertEqual(turn.events.get_nowait(), ('text', '准备就绪'))
            self.assertFalse(turn.cancel.is_set())

    def test_broken_stream_during_generation_then_failed_and_successful_pickup(self):
        release = threading.Event()
        self.addCleanup(release.set)
        turns = []

        def run(turn):
            turns.append(turn)
            turn.emit('first')
            turn.emit('second')
            release.wait(4)
            turn.check()
            return 'third'

        with patch.object(engine.Turn, 'execute', run):
            self.post('run', fail=b'second')
            turn, = turns
            self.assertTrue(turn.detached)
            self.assertFalse(turn.cancel.is_set())
            release.set()
            turn.thread.join(3)
            self.assertFalse(turn.thread.is_alive())
            self.verdict.return_value = (False, None, '')
            self.assertNotIn('first', self.post('/wb 接回任务'))
            self.verdict.return_value = (True, None, '')
            self.post('/wb 接回任务', stream=False, fail=b'firstsecondthird')
            self.assertIn('firstsecondthird', self.post('/wb 接回任务'))
            self.assertIn('没有待接回', self.post('/wb 接回任务'))
            self.assertEqual(turns, [turn])

    def test_tool_failure_survives_disconnect_and_two_pickup_attempts(self):
        turns = []
        release = threading.Event()
        self.addCleanup(release.set)

        def run(turn):
            turns.append(turn)
            events = engine.NativeEvents(turn)
            events._use(dict(id='probe', name='Bash'), False)
            events._result(dict(tool_use_id='probe', is_error=True, content='Exit code 7\nprobe failed'))
            turn.emit('public-output')
            release.wait(4)
            return 'tail'

        with patch.object(engine.Turn, 'execute', run):
            first = self.post('run', fail=b'public-output')
            self.assertNotIn('未完成', first)
            turn, = turns
            self.assertTrue(turn.detached)
            release.set()
            turn.thread.join(3)
            self.assertFalse(turn.thread.is_alive())
            self.post('/wb 接回任务', stream=False, fail=b'probe failed')
            reply = self.post('/wb 接回任务')
            self.assertIn('public-outputtail', reply)
            self.assertEqual(reply.count('未完成'), 1)
            self.assertEqual(reply.count('退出码 7'), 1)
            self.assertEqual(reply.count('probe failed'), 1)
            self.assertIn('没有待接回', self.post('/wb 接回任务'))
            self.assertEqual(turns, [turn])

    def test_tool_failure_preserves_public_text_and_terminal_errors(self):
        for failure,marker in ((engine.Blocked('native-failure'),'native-failure'),
                               (engine.Cancelled(),'当前轮已停止')):
            def run(turn):
                events = engine.NativeEvents(turn)
                events._text('before')
                events._use(dict(id='probe', name='Read'), False)
                events._result(dict(tool_use_id='probe', is_error=True))
                events._text('after')
                if isinstance(failure,engine.Cancelled):
                    turn.cancel.set()
                raise failure
            with self.subTest(error=marker), patch.object(engine.Turn, 'execute', run):
                body,cards = self.completion([dict(role='user',content='run')],stream=True,rid=uuid4().hex)
                self.assertFalse(cards)
                self.assertIn('before\n\nafter',body)
                self.assertEqual(body.count(marker),1)
                self.assertEqual(body.count('未完成'),1)
                self.assertLess(body.index(marker),body.index('工具 #1'))

    def test_card_requires_verified_pickup_and_explicit_stop(self):
        answers = []

        def run(turn):
            turn.emit('preview')
            answers.append(turn.approval('命令审批', 'fixture'))

        with patch.object(engine.Turn, 'execute', run):
            self.post('run', fail=b'AskUserQuestion')
            turn = self.state.current
            self.assertTrue(turn.detached)
            self.assertFalse(turn.cancel.is_set())
            self.assertTrue(turn.waiting())
            result = self.post('/wb 接回任务')
            self.assertIn('preview', result)
            self.assertIn(turn.pending['id'], result)
            self.assertIn('中断', self.post('/wb 停止任务'))
            turn.thread.join(3)
            self.assertTrue(turn.cancel.is_set())
            self.assertFalse(answers)

    def test_question_details_survive_disconnect_and_repeat_without_entering_body(self):
        def run(turn):
            question = dict(header='形式',question='选择一种格式',multiSelect=False,options=[
                dict(label='HTML',description='页面',preview='full-preview'),
                dict(label='Python',description='脚本')])
            engine.native_question(turn,dict(questions=[question]))

        with patch.object(engine.Turn,'execute',run):
            self.post('run',fail=b'full-preview')
            turn = self.state.current
            self.assertTrue(turn.waiting() and turn.detached)
            rid = uuid4().hex
            for _ in range(2):
                wire = self.post('/wb 接回任务',rid=rid)
                frames = [json.loads(line[6:])['choices'][0]['delta'] for line in wire.splitlines()
                          if line.startswith('data: {')]
                self.assertEqual(''.join(d.get('reasoning_content','') for d in frames).count('full-preview'),1)
                self.assertNotIn('full-preview',''.join(d.get('content','') for d in frames))
                self.assertEqual([c['id'] for d in frames for c in d.get('tool_calls',[])],[turn.pending['id']])
            self.assertIn('中断', self.post('/wb 停止任务'))
            turn.thread.join(3)

    def test_folded_tool_and_truncated_stream_deliver_answer_only_once(self):
        runs = []

        def run(turn):
            runs.append(turn)
            events = engine.NativeEvents(turn)
            events.feed(dict(type='assistant',message=dict(id='first',content=[
                dict(type='text',text='正在检查。'),dict(type='tool_use',id='run',name='Bash')])))
            events.feed(dict(type='user',message=dict(content=[
                dict(type='tool_result',tool_use_id='run',content=r'C:\Users\fixture\sample.txt')])))
            events.feed(dict(type='stream_event',event=dict(type='message_start',message=dict(id='last'))))
            events.feed(dict(type='stream_event',event=dict(type='content_block_delta',
                delta=dict(type='text_delta',text='## 结'))))
            return events.finish('## 结果\n完成。')

        with patch.object(engine.Turn,'execute',run):
            for live in (True,False):
                rid = uuid4().hex
                for stream in (live,not live):
                    wire = self.post('run',rid=rid,stream=stream)
                    if stream:
                        chunks = [json.loads(line[6:])['choices'][0]['delta'] for line in wire.splitlines()
                                  if line.startswith('data: {')]
                        text = ''.join(d.get('content','') for d in chunks)
                        folded = ''.join(d.get('reasoning_content','') for d in chunks)
                        self.assertEqual('sample.txt' in folded,live)
                        self.assertNotIn('sample.txt',text)
                    else:
                        text = json.loads(wire.split('\r\n\r\n',1)[1])['choices'][0]['message']['content']
                    self.assertEqual(text,'正在检查。\n\n## 结果\n完成。' if stream==live else '')
        self.assertEqual(len(runs),2)

    def test_success_with_only_tool_events_has_a_visible_receipt(self):
        def run(turn):
            turn.job = SimpleNamespace(native_result_received=True)
            turn.st.receipt = dict(status='complete',ok=True,tools=1,completed=1,errors=0,compact=False)
            turn.progress('tool-progress')

        with patch.object(engine.Turn,'execute',run):
            wire = self.post('run')
            deltas = [json.loads(line[6:])['choices'][0]['delta'] for line in wire.splitlines()
                      if line.startswith('data: {')]
            self.assertEqual(''.join(d.get('reasoning_content','') for d in deltas),'tool-progress')
            body = ''.join(d.get('content','') for d in deltas)
            self.assertEqual(body.count('工具完成 1 / 1'),1)
            self.assertNotIn('tool-progress',body)

    def test_tool_only_reply_with_whitespace_and_recovery_shows_one_receipt(self):
        runs = []

        def run(turn):
            runs.append(turn)
            turn.job = SimpleNamespace(native_result_received=True)
            turn.st.receipt = dict(status='complete',ok=True,tools=1,completed=1,errors=0)
            turn.emit(' \n\n')
            turn.progress('tool-progress')

        with patch.object(engine.Turn, 'execute', run):
            for stream, token in ((True, None), (False, None), (True, b'1 / 1'),
                                  (True, b'[DONE]'), (False, b'1 / 1')):
                with self.subTest(stream=stream, token=token):
                    rid = uuid4().hex
                    wire = self.post('run', stream=stream, fail=token, rid=rid)
                    prompt = 'run'
                    if token:
                        prompt, rid = '/wb 接回任务', uuid4().hex
                        wire = self.post(prompt, rid=rid)
                    self.assertEqual(wire.count('工具完成 1 / 1'), 1)
                    # A flushed result is acknowledged once, including pickups.
                    replay = self.post(prompt, rid=rid, stream=False)
                    self.assertNotIn('工具完成 1 / 1', replay)
                    self.assertIn('没有待接回', self.post('/wb 接回任务'))
            self.assertEqual(len(runs), 5)

    def test_failed_card_save_after_preview_reports_pickup_and_preserves_card(self):
        self.one.store = object.__new__(engine.AcceptanceStore)
        self.one.store.save = Mock(side_effect=OSError('private path'))
        approvals = []

        def run(turn):
            turn.emit('review-preview')
            approvals.append(turn.approval('命令审批', 'fixture'))

        with patch.object(engine.Turn, 'execute', run):
            wire = self.post('run')
            turn = self.state.current
            self.assertTrue(turn.waiting() and turn.detached)
            self.assertEqual(wire.count('review-preview'), 1)
            self.assertEqual(wire.count('桥接未能保存本次状态'), 1)
            self.assertIn('/wb 接回任务', wire)
            self.assertNotIn('private path', wire)
            self.assertNotIn('AskUserQuestion', wire)
            self.one.store.save.side_effect = None
            recovered = self.post('/wb 接回任务')
            self.assertEqual(recovered.count('review-preview'), 1)
            self.assertIn(turn.pending['id'], recovered)
            self.assertIn('中断', self.post('/wb 停止任务'))
            turn.thread.join(3)
            self.assertFalse(approvals)

    def test_broken_save_warning_preserves_result_and_warning_for_pickup(self):
        self.one.store = object.__new__(engine.AcceptanceStore)
        self.one.store.save = Mock()
        runs = []

        def run(turn):
            runs.append(turn)
            turn.job = SimpleNamespace(native_result_received=True)
            turn.st.receipt = dict(status='complete',ok=True,tools=1,completed=1,errors=0)
            turn.emit(text)

        with patch.object(engine.Turn, 'execute', run):
            for text in ('native-answer', ''):
                self.one.store.save.side_effect = OSError('private path')
                self.post('run', fail='桥接未能保存本轮状态'.encode())
                self.one.store.save.side_effect = None
                recovered = self.post('/wb 接回任务')
                if text:
                    self.assertEqual(recovered.count(text), 1)
                self.assertEqual(recovered.count('工具完成 1 / 1'), 0 if text else 1)
                self.assertEqual(recovered.count('桥接未能保存本轮状态'), 1)
                self.assertNotIn('private path', recovered)
                self.assertIn('没有待接回', self.post('/wb 接回任务'))
            self.assertEqual(len(runs), 2)

    def test_unverified_card_save_failure_does_not_offer_an_unavailable_pickup(self):
        self.verdict.return_value = (False, None, '')
        self.one.store = object.__new__(engine.AcceptanceStore)
        self.one.store.save = Mock(side_effect=OSError())

        def run(turn):
            turn.emit('preview')
            turn.approval('命令审批', 'fixture')

        with patch.object(engine.Turn, 'execute', run):
            wire = self.post('run')
            self.assertIn('桥接未能保存本次状态', wire)
            self.assertNotIn('/wb 接回任务', wire)
            self.assertNotIn('AskUserQuestion', wire)
            self.assertFalse(self.state.current.detached)

    def test_status_can_finish_while_original_http_body_fails(self):
        original = engine.API.output
        normal = engine.Turn.execute
        runs = []

        def run(turn):
            if turn.prompt != 'run':
                return normal(turn)
            runs.append(turn)
            return 'native-output'

        def delayed(handler, code, data, *args):
            if isinstance(data, bytes) and b'native-output' in data:
                # Even eviction from the replay cache isn't a new native turn.
                for _ in range(33):
                    self.assertIn(engine.VERSION, self.post('/wb 桥接状态'))
            return original(handler, code, data, *args)

        with patch.object(engine.Turn, 'execute', run), patch.object(engine.API, 'output', delayed):
            wire = self.post('run', stream=False, fail=b'native-output')
            self.assertNotIn('native-output', wire)
            self.assertEqual(self.post('/wb 接回任务').count('native-output'), 1)
            self.assertIn('没有待接回', self.post('/wb 接回任务'))
            self.assertEqual(len(runs), 1)

    def test_status_disconnect_cannot_take_pending_native_pickup(self):
        original = engine.API.output
        normal = engine.Turn.execute
        status_id = uuid4().hex

        def delayed(handler, code, data, *args):
            if isinstance(data, bytes) and b'native-output' in data:
                self.post('/wb 桥接状态', rid=status_id, fail=b'[DONE]')
            return original(handler, code, data, *args)

        def run(turn):
            return 'native-output' if turn.prompt == 'run' else normal(turn)

        with patch.object(engine.Turn, 'execute', run), patch.object(engine.API, 'output', delayed):
            self.post('run', stream=False, fail=b'native-output')
            self.assertEqual(self.post('/wb 接回任务').count('native-output'), 1)
            self.assertIn(engine.VERSION, self.post('/wb 桥接状态', rid=status_id))
            self.assertIn('没有待接回', self.post('/wb 接回任务'))
            # Once the answer is flushed a standalone diagnostic can be recovered normally.
            self.assertIn('native-output', self.post('run'))
            self.post('/wb 桥接状态', fail=b'[DONE]')
            self.assertIn(engine.VERSION, self.post('/wb 接回任务'))

    def test_new_turn_does_not_erase_an_inflight_answer_or_replay_it_automatically(self):
        original = engine.API.output

        def delayed(handler, code, data, *args):
            if isinstance(data, bytes) and b'first-output' in data:
                new = self.post('new')
                self.assertIn('new-output', new)
                self.assertNotIn('first-output', new)
                self.assertIn('正在写出', self.post('/wb 接回任务'))
            return original(handler, code, data, *args)

        with patch.object(engine.Turn, 'execute', lambda t:t.prompt+'-output'), \
                patch.object(engine.API, 'output', delayed):
            self.post('first', stream=False, fail=b'first-output')
        self.assertIn('first-output', self.post('/wb 接回任务'))
        self.assertIn('没有待接回', self.post('/wb 接回任务'))

    def test_recovered_management_reply_does_not_append_prior_task_receipt(self):
        previous = self.state.receipt = dict(status='complete',ok=True,tools=4,completed=3,errors=1)
        for prompt, count in (('/wb 桥接状态',1),('/wb 断开项目',0)):
            self.post(prompt, fail=b'[DONE]')
            self.assertEqual(self.post('/wb 接回任务').count('工具完成 3 / 4'), count)
            self.assertIs(self.state.receipt, previous)

    def test_unreadable_spool_reports_error_and_allows_same_request_retry(self):
        value = 'buffered-answer'
        with patch.object(engine, '_BG_LIMIT', 4), patch.object(engine.Turn, 'execute', return_value=value) as run:
            for stream in (True,False):
                self.post('run', fail=b'[DONE]')
                inbox, index = engine._inbox(self.one, self.state)
                record = inbox[index]['events'].queue[0][1]
                self.assertTrue(record.saved)
                rid = uuid4().hex
                fault = Mock(wraps=record.file)
                fault.read.side_effect = OSError('private path')
                with patch.object(record, 'file', fault):
                    wire = self.post('/wb 接回任务', rid=rid, stream=stream)
                self.assertIn('暂存回复', wire)
                self.assertNotIn('private path', wire)
                self.assertIn('/wb 接回任务', wire)
                self.assertNotIn((rid,'user',''), self.state.seen)
                self.assertIn(value, self.post('/wb 接回任务', rid=rid))
                self.assertIn('没有待接回', self.post('/wb 接回任务'))
            self.assertEqual(run.call_count, 2)

    def test_completed_reply_survives_final_frame_failure(self):
        runs = []

        def run(turn):
            runs.append(turn)
            return 'final-output'

        with patch.object(engine.Turn, 'execute', run):
            for stream, token in ((True, b'[DONE]'), (False, b'final-output')):
                self.post('run', stream=stream, fail=token)
                rid = uuid4().hex
                self.post('/wb 接回任务', rid=rid, fail=b'[DONE]')
                self.assertIn('final-output', self.post('/wb 接回任务', rid=rid))
                self.assertIn('没有待接回', self.post('/wb 接回任务'))
            self.assertEqual(len(runs), 2)


if __name__ == '__main__':
    unittest.main()
