"""A result belongs to the submitted messages, not just the session."""
from io import BytesIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_activity as activity

fixture = activity.fixture
engine = fixture.engine

INJECT = """
    if prompt == 'interleave':
        emit(type='result', subtype='success', session_id=session, result='orphan',
             user_message_uuid=str(uuid4()), uuid=str(uuid4()))
    if prompt in ('late', 'late-notice'):
        emit(type='assistant', session_id=session, user_message_uuid=previous,
             message=dict(id='late', content=[dict(type='text', text='old assistant')]))
        emit(type='stream_event', session_id=session, user_message_uuids=[previous],
             event=dict(type='message_start', message=dict(id='late-stream', content=[])))
        if prompt == 'late-notice':
            emit(type='result', origin=dict(kind='task-notification'), session_id=session,
                 uuid=str(uuid4()), subtype='success', result='mid-stream notice')
        emit(type='stream_event', session_id=session, event=dict(type='content_block_delta',
             index=0, delta=dict(type='text_delta', text='old delta')))
        emit(type='stream_event', session_id=session, event=dict(type='message_stop'))
    if prompt == 'tagged':
        emit(type='assistant', session_id=session, origin=dict(kind='task-notification'),
             message=dict(id='notice', content=[dict(type='text', text='background only')]))
        emit(type='result', subtype='success', session_id=session, result='background only',
             origin=dict(kind='task-notification'), uuid=str(uuid4()))
    if prompt == 'tagged-card':
        key = str(uuid4())
        emit(type='control_request', session_id=session, request_id=key, origin=dict(kind='task-notification'),
             request=dict(subtype='can_use_tool', tool_name='Bash', tool_use_id=str(uuid4()),
                          input=dict(command='echo fixture')))
        reply = json.loads(next(sys.stdin))['response']
        assert reply['request_id'] == key and reply['response']['behavior'] == 'deny'
        emit(type='result', subtype='success', session_id=session, result='background only',
             origin=dict(kind='task-notification'), uuid=str(uuid4()))
"""


class Ownership(unittest.TestCase):
    task = activity.Activity.task
    run_turn = activity.Activity.run_turn
    send = activity.Activity.send

    def setUp(self):
        activity.Activity.setUp(self)
        where = "    if prompt == 'exit-before-result':"
        self.assertIn(where, fixture.CLI)
        self.enterContext(patch.object(fixture, 'CLI', fixture.CLI.replace(where, INJECT + where)))

    def test_orphan_cannot_advance_current_or_next_turn(self):
        proc, _ = self.run_turn('first')
        for n, word in enumerate(('interleave', 'next', 'last'), 2):
            self.assertEqual(self.run_turn(word), (proc, f'{n}:{word}'))

    def test_late_message_and_its_untagged_deltas_are_not_public_answers(self):
        proc, _ = self.run_turn('first')
        self.assertEqual(self.run_turn('late'), (proc, '2:late'))

    def test_background_result_does_not_reset_an_unrelated_stream(self):
        proc, _ = self.run_turn('first')
        self.assertEqual(self.run_turn('late-notice'), (proc, '2:late-notice'))
        self.assertIn('mid-stream notice', self.send('/wb 后台通知')[0])

    def test_immediate_addition_waits_for_its_own_or_merged_result(self):
        # Only an identifier in a result confirms which inputs it covers.
        # Receipt ordering varies, including a replay before the first result.
        peer = """
    if prompt == 'approve':
        addition = json.loads(next(sys.stdin))
        assert addition['type'] == 'user'
        uid = addition['uuid']
        case = addition['message']['content']
        if case == 'merged-only':
            result['user_message_uuids'] = [packet['uuid'], uid]
            result['result'] = 'merged A+B'
        elif case == 'both-started':
            emit(type='command_lifecycle', state='started', command_uuid=uid, session_id=session)
            emit(type='user', isReplay=True, uuid=uid, session_id=session, message=addition['message'])
            other = dict(result, uuid=str(uuid4()), user_message_uuid=uid, result='answer B')
            emit(**other)
        elif case in ('overlap', 'overlap-merged', 'overlap-reversed', 'overlap-stop'):
            a, b = packet['uuid'], uid
            emit(type='command_lifecycle', state='started', command_uuid=b, session_id=session)
            def send(owner, kind, **data):
                emit(type=kind, user_message_uuid=owner, session_id=session, **data)
            # The two native responses can reuse a tool ID. Only message_start
            # needs to carry the owner of the following untagged deltas.
            for owner in (b, a):
                send(owner, 'assistant', message=dict(content=[dict(type='tool_use', id='same', name='Read')]))
            for owner in (a, b):
                send(owner, 'user', message=dict(content=[dict(type='tool_result', tool_use_id='same')]))
            send(b, 'stream_event', event=dict(type='message_start', message=dict(id='streamB')))
            def delta(text):
                emit(type='stream_event', session_id=session, event=dict(type='content_block_delta',
                     index=0, delta=dict(type='text_delta', text=text)))
            delta('ans')
            if case in ('overlap','overlap-stop'):
                if case=='overlap-stop':
                    send(a, 'stream_event', event=dict(type='message_stop'))
                    delta('we')
                emit(**result)
            elif case == 'overlap-reversed':
                send(a, 'assistant', message=dict(content=answer))
            delta('r B' if case == 'overlap-stop' else 'wer B')
            other = dict(result, uuid=str(uuid4()), user_message_uuid=b, result='answer B')
            if case == 'overlap-reversed':
                emit(**other)
            else:
                result = other
                if case == 'overlap-merged':
                    result['user_message_uuids'] = [a,b]
        else:
            if case == 'early-replay':
                emit(type='user', isReplay=True, uuid=uid, session_id=session, message=addition['message'])
            started = dict(type='command_lifecycle', state='started', command_uuid=uid, session_id=session)
            if case == 'early-start':
                emit(**started)
            emit(**result)
            if case != 'early-start':
                emit(**started)
            if case == 'early-completion':
                emit(type='command_lifecycle', state='completed', command_uuid=uid, session_id=session)
            result = dict(result, uuid=str(uuid4()), user_message_uuid=uid, result='answer B')
            if case == 'early-start':
                emit(type='stream_event', session_id=session, event=dict(type='content_block_delta',
                     index=0, delta=dict(type='text_delta', text=result.pop('result'))))
    emit(**result)
"""
        marker = '\n    emit(**result)\n'
        self.assertEqual(fixture.CLI.count(marker), 1)
        offer = engine._Additions.offer
        def immediate(lane, text, sequential=False):
            return offer(lane, text, sequential=False)
        with patch.object(fixture, 'CLI', fixture.CLI.replace(marker, peer)), \
                patch.object(engine._Additions, 'offer', immediate):
            for case in ('both-started', 'early-replay', 'early-completion', 'early-start', 'merged-only',
                         'overlap', 'overlap-merged', 'overlap-reversed', 'overlap-stop'):
                with self.subTest(case=case):
                    st = self.task(case)
                    proc, _ = self.run_turn('first', state=st)
                    notes = []
                    _, text = self.run_turn('approve', state=st, approve=False, followup=case, progress=notes.append)
                    if case == 'merged-only':
                        self.assertEqual(text.count('merged A+B'), 1)
                    else:
                        if case != 'overlap-merged':
                            self.assertEqual(text.count('cli-deny'), 1, text)
                        if case.startswith('overlap'):
                            # Two answers at once are relayed as they arrive.
                            text = text.replace('cli-deny', '').replace('\n', '')
                        self.assertEqual(text.count('answer B'), 1, text)
                    if case.startswith('overlap'):
                        self.assertEqual((st.receipt['tools'], st.receipt['completed']), (3, 2))
                        for n in (2,3):
                            self.assertEqual(''.join(notes).count(f'工具 #{n} · `Read` 完成'), 1, notes)
                    self.assertEqual(st.receipt['unconfirmed'], 0)
                    self.assertEqual(self.run_turn('next', state=st), (proc, '3:next'))

    def test_explicit_background_output_during_foreground(self):
        notes = []
        self.run_turn('first')
        _, answer = self.run_turn('tagged', progress=notes.append)
        self.assertEqual(answer, '2:tagged')
        self.assertEqual(''.join(notes).count('background only'), 1)
        self.assertEqual(self.send('/wb 后台通知')[0].count('background only'), 1)

    def test_explicit_background_card_routes_the_choice_without_counting_a_foreground_tool(self):
        proc, _ = self.run_turn('first')
        _, answer = self.run_turn('tagged-card', approve=False)
        self.assertIn('2:tagged-card', answer)
        self.assertEqual(self.a.receipt['tools'], 0)
        self.assertEqual(self.send('/wb 后台通知')[0].count('background only'), 1)
        self.assertEqual(self.run_turn('next'), (proc, '3:next'))

    def test_background_lifecycle_cannot_claim_an_idle_stream(self):
        channel = engine._CliChannel(None)
        channel.submitting('primary', primary=True)
        channel._classify(dict(type='command_lifecycle', state='started', command_uuid='primary'))
        channel._classify(dict(type='result', user_message_uuid='primary', subtype='success', session_id=str(uuid4())))
        channel._classify(dict(type='command_lifecycle', state='started', command_uuid='task',
                               origin=dict(kind='task-notification')))
        frame = channel._classify(dict(type='stream_event', event=dict(type='message_start')))
        self.assertIsInstance(frame, engine._BackgroundFrame)

    def test_result_only_retires_cards_for_the_answered_messages(self):
        packets = []
        sid = str(uuid4())
        for uid in ('first', 'addition'):
            packets.append(dict(type='command_lifecycle', state='started', command_uuid=uid))
            packets.append(dict(type='control_request', request_id='card-' + uid, user_message_uuid=uid))
        for uid in ('first', 'addition'):
            packets.append(dict(type='result', subtype='success', session_id=sid, user_message_uuid=uid))
        source = BytesIO(b''.join(json.dumps(packet).encode() + b'\n' for packet in packets))
        channel = engine._CliChannel(SimpleNamespace(stdout=source))
        channel.submitting('first', primary=True)
        channel.submitting('addition')
        snapshots = []
        def capture(packet):
            if packet and packet['type'] == 'result':
                snapshots.append(set(channel.open_controls))
        channel.put = capture
        channel.receive()
        self.assertEqual(snapshots, [{'card-addition'}, set()])

    def test_orphan_does_not_withdraw_current_card(self):
        where = "        reply = json.loads(next(sys.stdin))['response']"
        orphan = """        emit(type='result', subtype='success', session_id=session,
             user_message_uuids=[str(uuid4())], uuid=str(uuid4()), result='orphan')
"""
        with patch.object(fixture, 'CLI', fixture.CLI.replace(where, orphan + where)):
            _, answer = self.run_turn('approve', approve=False)
            self.assertTrue(answer.endswith('cli-deny'), answer)

    def test_idle_notifications_never_fill_foreground_inbox(self):
        burst = """
        for n in range(300):
            emit(type='system', subtype='task_notification', session_id=session, task_id=str(n))
            origin = dict(origin=dict(kind='task-notification'))
            emit(type='result', subtype='success', session_id=session, result='note_'+str(n),
                 uuid=str(uuid4()), **origin)
"""
        peer = activity.IDLE_CARD.replace('        rid=str(uuid4())', burst + '        rid=str(uuid4())')
        self.enterContext(patch.object(fixture, 'CLI', fixture.CLI + peer))
        st = self.task('fixture')
        self.got_card.clear()
        proc, _ = self.run_turn('pending', state=st)
        self.assertTrue(self.got_card.wait(4), 'notification backlog hid the card')
        self.assertLess(self.bridge.live_sessions[st].inbox.qsize(), 8)
        rid = uuid4().hex
        prompt = '/wb 接回后台卡片'
        _, card = self.send(prompt, sid='fixture', rid=rid)
        self.assertIsNotNone(card)
        self.send(prompt, sid='fixture', rid=rid, card=card, selected='拒绝')
        notes = []
        self.assertEqual(self.run_turn('next', state=st, progress=notes.append), (proc, '2:next'))
        self.assertEqual(''.join(notes).count('note_299'), 1)
        self.assertNotIn('note_100', ''.join(notes))
        self.assertLessEqual(len(st.activity.rows), 16)


if __name__ == '__main__':
    unittest.main()
