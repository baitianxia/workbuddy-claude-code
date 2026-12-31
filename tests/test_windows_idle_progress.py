"""A burst of idle events must not obstruct a later card, result or reuse."""
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_activity as activity


BURST = """
        for n in range(520):
            emit(type='system', subtype='task_progress', task_id='job', session_id=session,
                 usage=dict(tool_uses=n))
            emit(type='tool_progress', tool_use_id='tool', elapsed_time_seconds=n, session_id=session)
"""


class IdleProgress(unittest.TestCase):
    setUp = activity.Activity.setUp
    task = activity.Activity.task
    run_turn = activity.Activity.run_turn
    send = activity.Activity.send

    def test_idle_approval_and_notifications_after_progress_bursts(self):
        # The CLI sends a notification first and marks its final result.
        peer = activity.IDLE_CARD.replace('        rid=str(uuid4())', BURST + '        rid=str(uuid4())')
        peer = peer.replace('        answer=', BURST + '        answer=')
        self.assertEqual(peer.count(BURST), 2)
        self.enterContext(patch.object(activity.fixture, 'CLI', activity.fixture.CLI + peer))
        state = self.task('fixture')
        self.got_card.clear()
        self.got_reply.clear()
        proc, text = self.run_turn('pending', state=state)
        self.assertEqual(text, '1:pending')
        self.assertTrue(self.got_card.wait(timeout=4), 'idle progress hid a real card')
        prompt, rid = '/wb 接回后台卡片', uuid4().hex
        self.assertIn(prompt, self.send('/wb 后台通知', sid='fixture')[0])
        text, card = self.send(prompt, sid='fixture', rid=rid)
        self.assertIsNotNone(card, text)
        self.assertFalse(self.got_reply.is_set())
        text, more = self.send(prompt, sid='fixture', rid=rid, card=card, selected='拒绝')
        self.assertIsNone(more, text)
        self.assertTrue(self.got_reply.wait(timeout=4), 'idle progress hid the CLI result')
        self.assertIn('background-deny', self.send('/wb 后台通知', sid='fixture')[0])
        notes = []
        self.assertEqual(self.run_turn('next', state=state, progress=notes.append), (proc, '2:next'))
        self.assertNotIn('已调用工具', ''.join(notes))
        self.assertEqual(self.spawn.call_count,1)


if __name__ == '__main__':
    unittest.main()
