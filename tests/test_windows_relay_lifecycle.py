"""Exercise both sides of the stdio boundary, including out-of-order results."""
from io import BytesIO
from itertools import combinations, product
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_live_session as fixture

engine = fixture.engine
RESULT = dict(type='result', subtype='success', session_id=str(uuid4()))


class Reader(unittest.TestCase):
    def trace(self, packets, *submitted):
        source = BytesIO(b''.join(json.dumps(p).encode() + b'\n' for p in packets))
        channel = engine._CliChannel(SimpleNamespace(stdout=source))
        for uid in submitted:
            channel.submitting(uid)
        events = []
        def capture(event):
            if event:
                events.append((event, dict(channel.open_controls), set(channel.background_controls)))
        channel.put = capture
        channel.receive()
        return events

    def test_same_question_in_one_message_keeps_all_distinct_requests(self):
        data = dict(questions=[dict(question='Pick a colour', header='Colour', multiSelect=False,
                                    options=[dict(label=x, description=x) for x in ('Red', 'Blue')])])
        calls = [dict(type='tool_use', name='AskUserQuestion', id=f't{i}', input=data)
                 for i in range(4)]
        packets = [dict(type='assistant', user_message_uuid='u', message=dict(id='m', content=calls))]
        for i, call in enumerate(calls):
            request = dict(type='control_request', request_id=f'r{i}', request=dict(
                subtype='can_use_tool', tool_name=call['name'], tool_use_id=call['id'], input=data))
            packets.extend((request, dict(request)))  # Each control packet also arrives twice.
        frames = self.trace(packets, 'u')
        forwarded = [(e['request_id'], e['request']['tool_use_id']) for e, _, _ in frames
                     if e.get('type') == 'control_request']
        self.assertEqual(forwarded, [(f'r{i}', f't{i}') for i in range(4)])

    def test_retired_foreground_request_never_becomes_an_idle_card(self):
        for tagged in (False, True):
            with self.subTest(tagged=tagged):
                card = dict(type='control_request', user_message_uuid='a')
                frames = self.trace([
                    dict(RESULT, **(dict(user_message_uuid='a') if tagged else {})),
                    dict(card, request_id='stale'),
                    dict(card, request_id='task', origin=dict(kind='task-notification')),
                    dict(type='control_request', request_id='idle'),
                ], 'a')
                self.assertIsInstance(frames[1][0], engine._UnmatchedControl)
                self.assertEqual(frames[-1][2], {'task','idle'})

    def test_untagged_card_survives_an_unrelated_result(self):
        tool = dict(type='tool_use', id='only-B', name='Bash', input={})
        variants = [[], [dict(type='assistant', user_message_uuid='b', message=dict(content=[tool]))],
                    [dict(type='stream_event', user_message_uuid='b', event=dict(type='message_start')),
                     dict(type='stream_event', event=dict(type='content_block_start', content_block=tool))]]
        for packets in variants:
            with self.subTest(events=packets):
                starts = [dict(type='command_lifecycle', state='started', command_uuid=u) for u in 'ab']
                card = dict(type='control_request', request_id='r', request=dict(tool_use_id='only-B'))
                results = [dict(RESULT, user_message_uuid=u) for u in 'ab']
                frames = self.trace(starts+packets+[card]+results, 'a','b')
                self.assertIn('r', frames[-2][1])
                self.assertEqual(frames[-2][1]['r'], {'b'} if packets else set())
                self.assertFalse(frames[-1][1])


    def test_tagged_results_retire_only_their_own_cards_even_without_start(self):
        for background in (False, True):
            with self.subTest(background=background):
                fields = dict(origin=dict(kind='task-notification')) if background else {}
                packets = [dict(type='control_request', request_id=uid, user_message_uuid=uid, **fields)
                           for uid in ('a', 'b')]
                packets.extend(dict(RESULT, user_message_uuid=uid, **fields)
                               for uid in ('unrelated', 'a', 'b'))
                source = BytesIO(b''.join(json.dumps(p).encode() + b'\n' for p in packets))
                channel = engine._CliChannel(SimpleNamespace(stdout=source))
                channel.submitting('a', primary=True)
                channel.submitting('b')
                states = []
                def capture(event):
                    if event and event['type'] == 'result':
                        states.append((set(channel.open_controls), set(channel.withdrawn)))
                channel.put = capture
                channel.receive()
                expected = [({'b'}, {'a'}), (set(), {'a','b'})]
                if background:
                    expected.insert(0, ({'a','b'}, set()))
                self.assertEqual(states, expected)

    def test_background_streams_keep_their_own_text(self):
        channel = engine._CliChannel(None)
        box = engine._Activity()
        channel.activity_stream = engine._ActivityStream(box, None, None)
        sid = str(uuid4())
        def send(kind, uid=None, **data):
            if uid:
                data.update(user_message_uuid=uid, origin=dict(kind='task-notification'))
            channel.put(channel._classify(dict(type=kind, session_id=sid, **data)))
        def delta(text):
            send('stream_event', event=dict(type='content_block_delta', index=0,
                 delta=dict(type='text_delta', text=text)))
        send('stream_event', 'b', event=dict(type='message_start', message=dict(id='B')))
        delta('Public')
        send('result', 'a', subtype='success', result='PublicA')
        delta('B')
        send('result', 'b', subtype='success', result='')
        self.assertEqual([row['text'] for row in box.rows], ['PublicA','PublicB'])

    def test_interleaved_end_events_never_move_a_partial_response(self):
        # Preserve the order within each source, varying all 20 ways to
        # interleave A's ending frames and B's untagged deltas.
        schedules = combinations(range(6), 3)
        for a, b, split, slots in product((False, True), (False, True), range(1, 4), schedules):
            with self.subTest(background_a=a, background_b=b, split=split, end_events=slots):
                self.check_streams({'a':a, 'b':b}, split, slots)

    def check_streams(self, background, split, slots):
        channel = engine._CliChannel(None)
        sid = str(uuid4())
        box = engine._Activity()
        channel.activity_stream = engine._ActivityStream(box, None, None)
        text = []
        turn = SimpleNamespace(emit=text.append, check=lambda:None, progress=lambda *_:None)
        outputs = engine._MessageOutputs(lambda:engine.NativeEvents(turn))
        for uid in ('a', 'b'):
            if not background[uid]:
                channel.submitting(uid)

        def send(uid, kind, **fields):
            if uid:
                fields['user_message_uuid'] = uid
                if background[uid]:
                    fields['origin'] = dict(kind='task-notification')
            event = channel._classify(dict(type=kind, session_id=sid, **fields))
            self.assertIsNotNone(event)
            if isinstance(event, engine._BackgroundFrame) or engine._notification_result(event):
                channel.put(event)
                return
            current = outputs.select(event)
            current.feed(event)
            if kind == 'result':
                outputs.retire({uid}, current)
                text.append(current.finish(fields['result']))

        for uid in ('a', 'b'):
            send(uid, 'stream_event', event=dict(type='message_start', message=dict(id=uid)))
        end = iter([('stream_event', dict(event=dict(type='message_stop'))),
                    ('assistant', dict(message=dict(content='PublicA'))),
                    ('result', dict(subtype='success', result='PublicA'))])
        chunks = iter(['PublicB'[:split], 'PublicB'[split:split+2], 'PublicB'[split+2:]])
        for index in range(6):
            if index in slots:
                kind, fields = next(end)
                send('a', kind, **fields)
            else:
                send(None, 'stream_event', event=dict(type='content_block_delta', index=0,
                     delta=dict(type='text_delta', text=next(chunks))))
        send('b', 'result', subtype='success', result='')
        for idle, body in ((False, ''.join(text)), (True, ''.join(row['text'] for row in box.rows))):
            for uid, label in (('a','PublicA'), ('b','PublicB')):
                self.assertEqual(body.count(label), int(background[uid] == idle), body)
                body = body.replace(label, '')
            self.assertFalse(body.strip(), body)


class Relay(unittest.TestCase):
    setUp = fixture.LiveSession.setUp
    task = fixture.LiveSession.task
    run_turn = fixture.LiveSession.run_turn

    def test_stale_control_cannot_request_permission_in_a_new_turn(self):
        marker = "    if prompt == 'exit-before-result':"
        packet = """
    if prompt in ('stale', 'foreign'):
        rid = str(uuid4())
        fields = dict(user_message_uuid=previous) if prompt=='stale' else dict(session_id=str(uuid4()))
        emit(type='control_request', request_id=rid, **fields, request=dict(
             subtype='can_use_tool', tool_name='Bash', tool_use_id=str(uuid4()), input=dict(command='echo stale')))
        response = json.loads(next(sys.stdin))['response']
        assert response['request_id'] == rid and response['subtype'] == 'error' and 'response' not in response
"""
        with patch.object(fixture, 'CLI', fixture.CLI.replace(marker, packet + marker)):
            proc, _ = self.run_turn('first')
            self.assertEqual(self.run_turn('stale'), (proc, '2:stale'))
            self.assertEqual(self.a.receipt['tools'], 0)
            self.assertEqual(self.run_turn('foreign'), (proc, '3:foreign'))
            self.assertEqual(self.a.receipt['tools'], 0)
            self.assertEqual(self.run_turn('next'), (proc, '4:next'))

    def test_independent_approvals_may_reuse_a_tool_id(self):
        for tagged in (True, False):
            with self.subTest(tagged=tagged):
                self.reused_tool(tagged)

    def reused_tool(self, tagged):
        script = fixture.CLI.replace("    if prompt == 'approve':", "    if prompt in ('approve', 'second'):")
        script = script.replace("request_id, tool_id = str(uuid4()), str(uuid4())",
                                "request_id, tool_id = str(uuid4()), 'same-tool'")
        if tagged:script = script.replace("request_id=request_id, request=dict(",
                                "request_id=request_id, user_message_uuid=packet['uuid'], request=dict(")
        with patch.object(fixture, 'CLI', script):
            turn = engine.Turn(self.bridge, self.a, uuid4().hex, 'approve', True)
            turn.desktop_proof = True
            output = []
            cards = []
            turn.emit = output.append
            deadline = time.monotonic()+6
            turn.check = lambda: self.assertLess(time.monotonic(), deadline, 'fixture stalled')
            job = turn.job = engine.Native(turn, engine._scope(self.a, self.bridge))
            def decide(*args):
                cards.append(args)
                if len(cards)==1:
                    self.assertIn('已排队', job.additions.offer('second', sequential=True))
                    return False
                return True
            turn.approval = decide
            job.run('approve')
            self.assertEqual(len(cards), 2)
            self.assertEqual(''.join(output).count('cli-allow'), 1)
            self.assertEqual(''.join(output).count('cli-deny'), 1)

    def test_retransmission_before_and_after_answer_uses_one_card_one_response(self):
        start = "        emit(type='control_request', request_id=request_id, request=dict(\n             subtype='can_use_tool', tool_name='Bash', tool_use_id=tool_id,"
        end = "        emit(type='result', subtype='success', session_id=session, result='background finished',"
        src = fixture.CLI
        packet = src[src.index(start):src.index(end)].replace('emit(', 'card = dict(')
        script = src[:src.index(start)] + packet + '        emit(**card)\n        emit(**card)\n' + src[src.index(end):]
        script = script.replace("        answer = 'cli-'", "        emit(**dict(card, uuid=str(uuid4())))\n        answer = 'cli-'")
        with patch.object(fixture, 'CLI', script):
            proc, answer = self.run_turn('approve', approve=True)
            self.assertTrue(answer.endswith('cli-allow'), answer)
            self.assertEqual(self.run_turn('next'), (proc, '2:next'))

    def test_failure_keeps_reading_an_already_submitted_addition(self):
        body = """
    if prompt == 'approve':
        pending = json.loads(next(sys.stdin))
        assert pending['type'] == 'user' and pending['message']['content'] == 'B'
        result.update(is_error=True, subtype='error_during_execution', result='A failed')
        emit(**result)
        emit(type='user', isReplay=True, uuid=pending['uuid'], session_id=session, message=pending['message'])
        emit(type='result', subtype='success', session_id=session, result='PublicB', uuid=str(uuid4()),
             user_message_uuid=pending['uuid'])
    else:
        emit(**result)
"""
        with patch.object(fixture, 'CLI', fixture.CLI.replace('\n    emit(**result)\n', body)):
            proc, _ = self.run_turn('first')
            turn = engine.Turn(self.bridge, self.a, uuid4().hex, 'approve', True)
            turn.desktop_proof = True
            output = []
            turn.emit = output.append
            deadline = time.monotonic() + 6
            turn.check = lambda: self.assertLess(time.monotonic(), deadline, 'fixture stalled')
            job = turn.job = engine.Native(turn, engine._scope(self.a, self.bridge))
            def decide(*args):
                self.assertIn('已排队', job.additions.offer('B'))
                return False
            turn.approval = decide
            try:
                job.run('approve')
            except engine.Blocked as exc:
                output.append(str(exc))
            self.assertEqual(''.join(output).count('PublicB'), 1, output)
            self.assertFalse(self.a.receipt['ok'])
            self.assertEqual(self.a.receipt['unconfirmed'], 0)
            self.assertEqual(self.run_turn('next'), (proc, '3:next'))
