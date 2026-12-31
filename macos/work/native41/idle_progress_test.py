"""Replay idle status bursts on the real CLI reader, without a desktop or model."""
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from uuid import uuid4


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'native32'))
from engine_fixture import load_engine

engine = load_engine()


class IdleProgress(unittest.TestCase):
    def read(self, packets, *submitted):
        wire = b''.join(json.dumps(packet).encode() + b'\n' for packet in packets)
        channel = engine._CliChannel(SimpleNamespace(stdout=io.BytesIO(wire)))
        channel.activity_stream = engine._ActivityStream(engine._Activity(), (), None)
        for uid in submitted:
            channel.submitting(uid)
        channel.reader.start()
        try:
            channel.reader.join(3)
            self.assertFalse(channel.reader.is_alive(), 'idle progress blocked the CLI reader')
        finally:
            channel.closing.set()
            channel.reader.join(1)
        return [channel.inbox.get_nowait() for _ in range(channel.inbox.qsize())]

    def test_idle_notices_keep_one_wakeup_and_bounded_previews(self):
        sid = str(uuid4())
        done = dict(type='result', subtype='success', session_id=sid, result='primary')
        card = dict(type='control_request', request_id='later', request=dict(subtype='can_use_tool'))
        packets = [done]
        for i in range(300):
            packets.extend([dict(type='system', subtype='task_notification', session_id=sid),
                            dict(done, result=str(i), uuid=str(uuid4()), origin=dict(kind='task-notification'))])
        first, wakeup, last, eof = self.read([*packets,card], 'first')
        self.assertEqual((first,last,eof), (done,card,None))
        self.assertFalse(hasattr(wakeup,'body'))
        self.assertEqual([r['text'] for r in wakeup.mailbox.box.rows],list(map(str,range(284,300))))

    def test_idle_progress_cannot_hide_a_control_withdrawal_or_notification(self):
        sid = str(uuid4())
        started = dict(type='command_lifecycle', state='started', session_id=sid, command_uuid='first')
        resumed = dict(started, command_uuid='next')
        progress = dict(type='system', subtype='task_progress', session_id=sid, task_id='a')
        tool = dict(type='tool_progress', session_id=sid, tool_use_id='t')
        done = dict(type='result', subtype='success', session_id=sid, result='foreground',
                    user_message_uuid='first')
        notice = dict(type='system', subtype='task_notification', session_id=sid, task_id='a')
        card = dict(type='control_request', request_id='q', request=dict(subtype='can_use_tool'))
        cancel = dict(type='control_cancel_request', request_id='q')
        answer = dict(type='result', subtype='success', session_id=sid,
                      origin=dict(kind='task-notification'), result='background')
        burst = [progress, tool] * 520
        frames = self.read([started, progress, tool, done, notice, *burst, card,
                            *burst, cancel, *burst, answer, resumed, progress, tool], 'first', 'next')
        self.assertEqual(frames[:6], [started, progress, tool, done, card, cancel])
        self.assertEqual(frames[6].mailbox.box.rows[-1]['text'], 'background')
        self.assertEqual(frames[7:], [resumed, progress, tool, None])


if __name__ == '__main__':
    unittest.main()
