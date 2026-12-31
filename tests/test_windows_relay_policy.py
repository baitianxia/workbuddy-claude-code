"""Only a native event or a verified user choice can change a running turn."""
from types import SimpleNamespace
import unittest

import test_windows_live_session as fixture
import test_windows_relay_lifecycle as lifecycle

engine = fixture.engine


class RelayPolicy(unittest.TestCase):
    def test_command_name_is_not_a_reset_receipt(self):
        case = fixture.LiveSession()
        self.addCleanup(case.doCleanups)
        case.setUp()
        proc, output = case.run_turn('/new')
        self.assertIn('/new', output)
        self.assertIsNotNone(case.a.session)
        self.assertIs(case.run_turn('next')[0], proc)

    def test_known_tool_has_priority_over_the_idle_interval(self):
        for background in (True, False):
            with self.subTest(background=background):
                tag = dict(origin=dict(kind='task-notification')) if background else {}
                owner = dict(user_message_uuid='b', **tag)
                packets = [
                    dict(type='command_lifecycle', state='started', command_uuid='a'),
                    dict(type='assistant', **owner, message=dict(content=[dict(type='tool_use', id='t')])),
                    dict(lifecycle.RESULT, user_message_uuid='a'),
                    dict(type='control_request', request_id='r', request=dict(tool_use_id='t')),
                    dict(lifecycle.RESULT, **owner),
                ]
                events = lifecycle.Reader().trace(packets, 'a', 'b')
                self.assertEqual(events[-2][1], {'r': {'b'}})
                self.assertEqual('r' in events[-2][2], background)
                self.assertNotIn('r', events[-1][1])

    def test_unverified_write_failure_is_not_a_stop(self):
        case = fixture.LiveSession()
        self.addCleanup(case.doCleanups)
        case.setUp()
        turn = engine.Turn(case.bridge, case.a, 'test', 'hello', True)
        turn.desktop_proof = False
        case.a.current = turn
        engine._recover_stream(turn, 'private')
        self.assertFalse(turn.cancel.is_set())
        self.assertFalse(turn.can_ask)
        self.assertFalse(turn.detached)
        self.assertTrue(turn.events.empty())
        turn.job = SimpleNamespace(waiting_on='ctl')
        with self.assertRaises(engine._ToolDenied):
            turn.request('Claude 提问', 'q', [])
