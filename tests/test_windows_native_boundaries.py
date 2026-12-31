"""Exercise native receipt and reset ownership at the actual stdio boundary."""
from io import BytesIO
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_live_session as fixture

engine = fixture.engine


class NativeBoundaries(unittest.TestCase):
    setUp = fixture.LiveSession.setUp
    task = fixture.LiveSession.task
    run_turn = fixture.LiveSession.run_turn

    def inject(self, body):
        marker = "\n    previous = packet['uuid']\n"
        self.assertEqual(fixture.CLI.count(marker), 1)
        self.enterContext(patch.object(fixture, 'CLI', fixture.CLI.replace(marker, body + marker)))

    def test_malformed_result_neither_retires_a_card_nor_consumes_its_id(self):
        sid = str(uuid4())
        invalid = [
            {}, dict(subtype=[]), dict(subtype='unknown'), dict(subtype=''),
            dict(subtype='success', is_error='false'), dict(subtype='success', uuid=1),
            dict(subtype='success', user_message_uuid='other', user_message_uuids=['a']),
        ]
        for key, values in [('session_id', ('', 'bogus', None, [])),
                            ('user_message_uuid', ('', ' ', 42, None, [])),
                            ('user_message_uuids', ('a', [], ['a', False], ['a', ''], None))]:
            invalid.extend(dict(subtype='success', **{key: value}) for value in values)
        for fields in invalid:
            with self.subTest(fields=fields):
                channel = engine._CliChannel(None)
                channel.submitting('a')
                channel._classify(dict(type='command_lifecycle', command_uuid='a', state='started'))
                channel._register(dict(type='control_request', user_message_uuid='a'), 'card')
                channel._classify(dict(dict(type='result', uuid='same', session_id=sid), **fields))
                self.assertEqual(channel.submitted, {'a'})
                self.assertEqual(channel.started, {'a'})
                self.assertIn('card', channel.open_controls)
                self.assertNotIn('same', channel.results)
                good = dict(type='result', subtype='success', session_id=sid, uuid='same', user_message_uuid='a')
                self.assertEqual(channel._classify(good), good)
                self.assertIn('card', channel.withdrawn)

    def test_invalid_receipts_cannot_shadow_a_later_valid_result(self):
        self.inject("""
    if prompt == 'check':
        missing_session = dict(result)
        del missing_session['session_id']
        emit(**missing_session)
        emit(**dict(result, user_message_uuid=42, result='invalid ID'))
        emit(type='result', uuid=result['uuid'], session_id=session)
        emit(**dict(result, subtype='unknown', result='invalid subtype'))
""")
        state = self.task('fixture')
        proc, _ = self.run_turn('first', state=state)
        self.assertEqual(self.run_turn('check', state=state), (proc, '2:check'))
        self.assertEqual(self.run_turn('next', state=state), (proc, '3:next'))

    def test_invalid_card_owner_never_borrows_a_live_input(self):
        channel = engine._CliChannel(None)
        channel.submitting('a')
        for n, fields in enumerate((dict(user_message_uuid=3), dict(user_message_uuids=['a', None]))):
            packet = channel._register(dict(type='control_request', **fields), str(n))
            self.assertIsInstance(packet, engine._UnmatchedControl)
            self.assertFalse(channel.open_controls)

    def test_conflicting_withdrawal_does_not_consume_a_card(self):
        card = dict(type='control_request', request_id='card', user_message_uuid='a')
        cancel = dict(type='control_cancel_request', request_id='card', user_message_uuid='a')
        frames = [card, dict(cancel, user_message_uuid='b'), dict(cancel, user_message_uuid=[]), cancel]
        data = BytesIO(b''.join(json.dumps(frame).encode() + b'\n' for frame in frames))
        channel = engine._CliChannel(SimpleNamespace(stdout=data))
        channel.submitting('a')
        channel.submitting('b')
        withdrawals = []
        channel.put = lambda e: withdrawals.append(e) if e and e['type']=='control_cancel_request' else None
        channel.receive()
        self.assertEqual(withdrawals, [cancel])
        self.assertIn('card', channel.withdrawn)

    def test_stale_or_background_reset_cannot_switch_session(self):
        self.inject("""
    if prompt == 'check':
        for fields in (dict(user_message_uuid=previous), dict(user_message_uuids=[]),
                       dict(origin=dict(kind='task-notification'))):
            emit(type='conversation_reset', session_id=session, new_conversation_id=str(uuid4()), **fields)
        emit(type='conversation_reset', session_id=str(uuid4()), new_conversation_id=str(uuid4()))
        emit(type='system', subtype='init', session_id=str(uuid4()), cwd=os.getcwd(),
             tools=tools, permissionMode=mode, origin=dict(kind='task-notification'))
""")
        proc, _ = self.run_turn('first')
        before = self.a.session
        self.assertEqual(self.run_turn('check'), (proc, '2:check'))
        self.assertEqual(self.a.session, before)
        self.assertEqual(self.run_turn('next'), (proc, '3:next'))

    def test_reset_must_be_confirmed_by_its_own_success(self):
        self.inject("""
    if prompt == 'approve':
        addition = json.loads(next(sys.stdin))
        assert addition['type'] == 'user'
        case, uid = addition['message']['content'], addition['uuid']
        emit(type='command_lifecycle', state='started', command_uuid=uid, session_id=session)
        fields = {} if case == 'ambiguous' else dict(user_message_uuid=packet['uuid'])
        reset = dict(type='conversation_reset', session_id=session, new_conversation_id=str(uuid4()), **fields)
        emit(**reset)
        emit(**reset)
        if case != 'ambiguous':
            session = str(uuid4())
            emit(type='system', subtype='init', session_id=session, cwd=os.getcwd(),
                 tools=tools, permissionMode=mode)
        a = dict(result, session_id=session, result='A')
        b = dict(a, uuid=str(uuid4()), user_message_uuid=uid, result='only B')
        if case == 'A fails':
            a.update(is_error=True, subtype='error_during_execution', result='A failed')
        elif case == 'B fails':
            b.update(is_error=True, subtype='error_during_execution', result='B failed')
        if case in ('B first', 'B fails'):
            a, b = b, a
        emit(**a)
        result = b
""")
        for case in ('A fails', 'B fails', 'B first', 'ambiguous'):
            with self.subTest(case=case):
                state = self.task(case)
                self.run_turn('first', state=state)
                old = state.session
                turn = engine.Turn(self.bridge, state, uuid4().hex, 'approve', True)
                turn.desktop_proof = True
                output = []
                turn.emit = output.append
                until = time.monotonic() + 5
                turn.check = lambda: self.assertLess(time.monotonic(), until, 'fixture stalled')
                job = turn.job = engine.Native(turn, engine._scope(state, self.bridge))
                def decide(*args):
                    self.assertIn('已排队', job.additions.offer(case))
                    return False
                turn.approval = decide
                job.run('approve')
                text = ''.join(output)
                self.assertEqual(state.session != old, case in ('B first', 'B fails'))
                self.assertIn('B failed' if case == 'B fails' else 'only B', text)
                self.assertEqual(state.receipt['ok'], 'fails' not in case)
                if case == 'A fails':
                    self.assertIn('A failed', text)
                    self.assertNotIn(engine._RESET_DONE, text)


if __name__ == '__main__':
    unittest.main()
