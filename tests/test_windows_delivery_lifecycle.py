"""HTTP retries must never decide for the user or consume a reply twice."""
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_delivery as http

engine = http.engine
PICKUP = '/wb 接回任务'


class Lifecycle(unittest.TestCase):
    setUp = http.Delivery.setUp
    post = http.Delivery.post

    def test_only_the_unflushed_pickup_can_be_retried(self):
        calls = []
        def run(turn):
            calls.append(turn.prompt)
            return 'native-output'
        with patch.object(engine.Turn, 'execute', run):
            for stream, broken in ((True, b'[DONE]'), (False, b'native-output')):
                for same_id in (True, False):
                    with self.subTest(stream=stream, same_id=same_id):
                        self.post('run', fail=b'[DONE]')
                        first = uuid4().hex
                        second = first if same_id else uuid4().hex
                        self.post(PICKUP, rid=first, stream=stream, fail=broken)
                        self.assertEqual(self.post(PICKUP, rid=second, stream=stream).count('native-output'), 1)
                        for rid in {first, second}:
                            self.assertNotIn('native-output', self.post(PICKUP, rid=rid, stream=stream))
                        self.assertIn('没有待接回', self.post(PICKUP))
        self.assertEqual(calls, ['run'] * 4)

    def test_one_pickup_writer_until_the_last_byte(self):
        original = engine.API.output
        for fail in (None, b'native-output'):
            with self.subTest(fail=fail):
                rid = uuid4().hex
                nested = []
                def delayed(handler, code, data, *args):
                    if isinstance(data, bytes) and b'native-output' in data:
                        for other in (rid, uuid4().hex):
                            nested.append(self.post(PICKUP, rid=other))
                    return original(handler, code, data, *args)
                with patch.object(engine.Turn, 'execute', lambda t: 'native-output'):
                    self.post('run', fail=b'[DONE]')
                    with patch.object(engine.API, 'output', delayed):
                        first = self.post(PICKUP, rid=rid, stream=False, fail=fail)
                    retry = self.post(PICKUP, rid=rid)
                    self.assertEqual(len(nested), 2)
                    self.assertNotIn('native-output', ''.join(nested))
                    self.assertEqual((first + retry).count('native-output'), 1)
                    self.assertIn('没有待接回', self.post(PICKUP))

    def test_unverified_control_cannot_cancel_a_verified_card(self):
        def run(turn):
            turn.approval('命令审批', 'fixture')
        with patch.object(engine.Turn, 'execute', run):
            self.assertIn('AskUserQuestion', self.post('run'))
            turn = self.state.current
            self.assertTrue(turn.desktop_proof)
            rid = uuid4().hex
            self.verdict.return_value = (False, None, '')
            unverified = self.post('/wb 取消当前审批', rid=rid)
            self.assertTrue(turn.waiting(), unverified)
            self.assertFalse(turn.cancel.is_set())
            self.verdict.return_value = (True, None, '')
            self.assertIn('已取消', self.post('/wb 取消当前审批', rid=rid))
            turn.thread.join(3)
            self.assertFalse(turn.thread.is_alive())
