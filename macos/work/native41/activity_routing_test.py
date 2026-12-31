"""Exercise CLI channel ownership using only in-memory protocol frames."""
from io import BytesIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'native32'))
from engine_fixture import load_engine

m = load_engine()

START = dict(type='command_lifecycle', state='started', command_uuid='new')
NOTICE = dict(type='system', subtype='task_notification', task_id='background')
REQUEST = dict(type='control_request', request_id='old')
CANCEL = dict(type='control_cancel_request', request_id='old')
TEXT = dict(type='stream_event', event=dict(type='content_block_delta', index=0,
                                           delta=dict(type='text_delta', text='public')))
RESULT = dict(type='result', subtype='success', session_id='00000000-0000-4000-8000-000000000001')
DONE = dict(RESULT, user_message_uuid='new')
OLDER = dict(RESULT, origin=dict(kind='task-notification'))


class Routing(unittest.TestCase):
    def replay(self, *events):
        # Actions run between reads, independent of thread timing.
        source = BytesIO(b''.join(json.dumps(e).encode() + b'\n' for e in events if isinstance(e,dict)))
        channel = m._CliChannel(SimpleNamespace(stdout=source))
        job = SimpleNamespace(channel=channel, guard=channel.guard, open_controls=channel.open_controls,
                              withdrawn=channel.withdrawn, background_controls=channel.background_controls)
        channel.submitting('new',primary=True)
        steps = iter(events)
        captured = []
        def put(e):
            if e is None:return
            captured.append(e)
            for step in steps:
                if isinstance(step, dict):break
                if step == 'submit':channel.submitting('new',primary=True)
                elif step == 'reply':self.assertTrue(m.Native._claim_response(job,'old'))
                else:self.fail(step)
        channel.put = put
        next(steps)
        channel.receive()
        return [isinstance(e,m._BackgroundFrame) or m._notification_result(e)
                for e in captured if e['type'] in ('result','stream_event','user')]

    def test_foreign_result_cannot_retire_live_card_or_claim_current_user_id(self):
        channel = m._CliChannel(None)
        channel.submitting('sent',primary=True)
        channel.open_controls['current']=set()
        late = dict(RESULT,uuid='result',user_message_uuid='other')
        self.assertIsNone(channel._classify(late))
        self.assertEqual(set(channel.open_controls),{'current'})
        self.assertFalse(channel.withdrawn)
        current = dict(RESULT,uuid='result',user_message_uuids=['other','sent'])
        self.assertEqual(channel._classify(current),current)
        self.assertEqual(channel.withdrawn,{'current'})
        self.assertIsNone(channel._classify(dict(current,uuid='duplicate')))

    def test_idle_withdrawal_does_not_claim_the_next_turn(self):
        self.assertEqual(self.replay(START, DONE, NOTICE, REQUEST, CANCEL, 'submit', START, TEXT, DONE),
                         [False, False, False])
        self.assertEqual(self.replay(START, DONE, NOTICE, REQUEST, 'submit', CANCEL, START, TEXT, DONE),
                         [False, False, False])

    def test_withdrawn_card_can_still_have_an_idle_result(self):
        self.assertEqual(self.replay(START, DONE, NOTICE, REQUEST, CANCEL, TEXT, OLDER, 'submit', START, DONE),
                         [False, True, True, False])

    def test_withdrawal_does_not_retire_other_background_work(self):
        # Submission is not a boundary. Until the CLI starts the next input,
        # unlabelled output still belongs to the background work.
        other = dict(REQUEST, request_id='other')
        for events in [(other,CANCEL), (dict(CANCEL,request_id='other'),), (CANCEL,NOTICE)]:
            with self.subTest(events=events):
                self.assertEqual(self.replay(START, DONE, NOTICE, REQUEST, *events, 'submit', TEXT, OLDER, START, DONE),
                                 [False, True, True, False])

    def test_late_response_cannot_override_foreground_start(self):
        for events in [(START,'reply'), ('reply',START)]:
            with self.subTest(events=events):
                self.assertEqual(self.replay(START, DONE, NOTICE, REQUEST, 'submit', *events, TEXT, DONE, OLDER),
                                 [False, False, False, True])

    def test_answered_card_keeps_its_result_after_submission(self):
        self.assertEqual(self.replay(START, DONE, NOTICE, REQUEST, 'submit', 'reply', TEXT, OLDER, START, DONE),
                         [False, True, True, False])


if __name__ == '__main__':
    unittest.main()
