"""Exercise the Windows HTTP dispatcher with an interrupted card and a broken pickup."""
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_delivery as http

engine = http.engine


class StoppedCard(unittest.TestCase):
    setUp = http.Delivery.setUp
    post = http.Delivery.post

    def test_failed_pickup_keeps_stopped_card_output_until_http_flush(self):
        runs = []

        def run(turn):
            runs.append(turn.prompt)
            events = engine.NativeEvents(turn)
            turn.job = SimpleNamespace(ev=events, waiting_on='request', guard=threading.RLock(),
                                       withdrawn=set(), native_result_received=False)
            events._use(dict(id='probe', name='Bash'), False)
            events._result(dict(tool_use_id='probe', is_error=True, content='Exit code 7\nprobe failed'))
            turn.approval('命令审批', 'fixture')

        with patch.object(engine.Turn, 'execute', run):
            for stream, broken in ((True, b'[DONE]'), (False, b'probe failed')):
                with self.subTest(stream=stream):
                    card = self.post('run', stream=stream)
                    self.assertIn('AskUserQuestion', card)
                    self.assertNotIn('probe failed', card)
                    turn = self.state.current
                    self.assertTrue(turn.waiting())
                    self.assertIn('中断', self.post('/wb 停止任务'))
                    turn.thread.join(3)
                    self.assertFalse(turn.thread.is_alive())
                    rid = uuid4().hex
                    self.post('/wb 接回任务', stream=stream, rid=rid, fail=broken)
                    original_session = self.state.session
                    self.state.session = str(uuid4())
                    other = self.post('/wb 接回任务', stream=stream, rid=rid)
                    self.assertNotIn('probe failed', other)
                    self.state.session = original_session
                    reply = self.post('/wb 接回任务', stream=stream, rid=rid)
                    self.assertEqual(reply.count('当前轮已停止'), 1, reply)
                    self.assertEqual(reply.count('退出码 7'), 1, reply)
                    self.assertEqual(reply.count('probe failed'), 1, reply)
                    self.assertNotIn('tool_calls', reply)
                    self.assertNotIn('probe failed', self.post('/wb 接回任务', stream=stream, rid=rid))
                    self.assertIn('没有待接回', self.post('/wb 接回任务'))
        self.assertEqual(runs, ['run', 'run'])


if __name__ == '__main__':
    unittest.main()
