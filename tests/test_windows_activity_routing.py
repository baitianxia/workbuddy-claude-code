"""Idle and foreground turns sharing the same disposable stdio connection."""
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_activity as activity

engine = activity.engine
fixture = activity.fixture

AFTER_FIRST = """
    if count == 1:
        emit(type='system',subtype='task_notification',session_id=session,status='completed',task_id='older')
        key=str(uuid4())
        emit(type='control_request',request_id=key,request=dict(subtype='can_use_tool',
             tool_name='Bash',tool_use_id=str(uuid4()),input=dict(command='echo fixture')))
    if count == 2:
        emit(type='result',origin=dict(kind='task-notification'),subtype='success',
             session_id=session,result='older background',uuid=str(uuid4()))
"""

BEFORE_SECOND_RESULT = """
    if count == 2:
        reply=json.loads(next(sys.stdin))['response']
        assert reply['request_id']==key and reply['response']['behavior']=='deny'
        emit(type='stream_event',session_id=session,event=dict(type='content_block_delta',
             index=0,delta=dict(type='text_delta',text=answer)))
        emit(type='user',isReplay=True,session_id=session,uuid=packet['uuid'],
             message=dict(role='user',content=prompt))
        emit(type='assistant',session_id=session,message=dict(
             id='m2',content=[dict(type='text',text=answer)]))
        answer=''
"""


class Routing(unittest.TestCase):
    task = activity.Activity.task
    run_turn = activity.Activity.run_turn
    send = activity.Activity.send

    def setUp(self):
        activity.Activity.setUp(self)
        line = "    result = dict(type='result'"
        peer = fixture.CLI.replace(line, BEFORE_SECOND_RESULT + line) + AFTER_FIRST
        self.enterContext(patch.object(fixture, 'CLI', peer))
        self.started = threading.Event()
        put = engine._CliChannel.put
        def observe(channel, event):
            put(channel, event)
            if event and event.get('type') == 'command_lifecycle' and event.get('state') == 'started':
                self.started.set()
        self.enterContext(patch.object(engine._CliChannel, 'put', observe))

    def test_responding_to_older_card_after_started_keeps_foreground_stream(self):
        proc, _ = self.run_turn('first')
        self.assertTrue(self.got_card.wait(4))
        self.started.clear()
        rid = uuid4().hex
        text, card = self.send('next', rid=rid)
        self.assertIsNotNone(card, text)
        self.assertTrue(self.started.wait(4))
        text, card = self.send('next', rid=rid, card=card, selected='拒绝')
        self.assertIsNone(card)
        self.assertEqual(text.count('2:next'), 1, text)
        self.assertTrue(self.got_reply.wait(4))
        self.assertEqual(self.a.receipt['tools'], 0, self.a.receipt)
        notification = self.send('/wb 后台通知')[0]
        self.assertIn('older background', notification)
        self.assertNotIn('2:next', notification)
        self.assertEqual(self.run_turn('again'), (proc, '3:again'))
