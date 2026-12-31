"""A desktop retry can finish its own delivery, never consume the next one."""
import json
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_journal as journal

engine = journal.engine
PICKUP = '/wb 接回任务'


class DeliveryOwnership(unittest.TestCase):
    setUp = journal.Restart.setUp
    post = journal.Restart.post
    close = journal.Restart.close
    reopen = journal.Restart.reopen
    journal = journal.Restart.journal

    def test_dropped_message_header_never_advances_to_next_reply(self):
        for restart in (False, True):
            for text in ('answer-two', 'answer-one'):  # The last one is read first.
                item = self.journal()
                item.public(text)
                item.note('result')
            rid = uuid4().hex
            self.assertIn('answer-one', self.post(PICKUP, rid=rid, mid=uuid4().hex))
            if restart:
                self.reopen()
            self.assertNotIn('answer-two', self.post(PICKUP, rid=rid))
            self.assertIn('answer-two', self.post(PICKUP, rid=rid, mid=uuid4().hex))
        self.spawn.assert_not_called()

    def test_in_memory_pickup_claims_fallback_id_even_after_failed_write(self):
        for broken in (True, False):
            rid, mid = uuid4().hex, uuid4().hex
            self.post('private-one', fail=b'[DONE]')
            self.post(PICKUP, rid=rid, mid=mid, fail=b'[DONE]' if broken else None)
            if broken:
                self.assertNotIn('private-one', self.post(PICKUP, rid=rid))
                self.assertIn('private-one', self.post(PICKUP, rid=rid, mid=mid))
            self.post('private-two', fail=b'[DONE]')
            self.assertNotIn('private-two', self.post(PICKUP, rid=rid))
            self.assertIn('private-two', self.post(PICKUP))

    def test_replies_stored_by_release_92_can_still_be_picked_up(self):
        for folder, mode in ((None, '仅对话'), (self.root, '跟随 Claude Code')):
            with self.subTest(mode=mode), patch.object(engine, '_real_root', return_value=folder):
                self.state.origin, self.state.pin = folder, folder and engine._identity(folder)
                old = engine.digest(json.dumps([self.state.binding, self.state.pin or engine._identity(self.state.workspace),
                    mode, engine.CLI, False, False, bool(folder), None], sort_keys=True))
                item = engine.DeliveryJournal(self.one.store, self.state, engine._delivery_scope(self.one, self.state, old))
                item.public('retained-body')
                item.note('result')
                self.one.store.save(self.state)
                self.reopen()
                self.assertIn('待接回', self.post('/wb 消息状态'))
                self.assertIn('retained-body', self.post(PICKUP))
                self.assertIn('没有待接回', self.post(PICKUP))
        self.spawn.assert_not_called()

    def _ready_realtime(self):
        # Hold the worker on the actual offer until HTTP has detached the reader.
        offered = Event()
        original = engine._front_offer
        worker = []
        def offer(job):
            original(job)
            if job.turn.rt_mode == 'main':
                worker.append(job.turn.thread)
                offered.wait(5)
        with patch.object(engine, '_front_offer', offer):
            try:
                self.assertIn('实时对话已开始', self.post('/wb 实时对话 ALPHA'))
            finally:
                offered.set()
            worker[0].join(5)
            self.assertFalse(worker[0].is_alive())
        self.assertIsNone(self.state.current)

    def test_merged_followup_recovery_acknowledges_both_journals_only_once(self):
        for stream, marker in ((False, b'ALPHA'), (True, b'[DONE]'), (True, b'ALPHA')):
            with self.subTest(stream=stream, marker=marker):
                self._ready_realtime()
                self.post('BETA', stream=stream, fail=marker)
                t = self.state.current
                if t:
                    t.thread.join(5)
                self.assertEqual(len(list(self.state.base.glob('pending-*.wbr'))), 2)
                self.post(PICKUP, fail=b'[DONE]')
                self.assertEqual(len(list(self.state.base.glob('pending-*.wbr'))), 2)
                replay = self.post(PICKUP)
                for value in ('ALPHA', 'BETA'):
                    self.assertEqual(replay.count(value), 1, replay)
                self.assertIn('没有待接回', self.post(PICKUP))
                self.assertFalse(list(self.state.base.glob('output-*.wbp')))
        self.assertEqual(self.spawn.call_count, 1)

    def test_successful_merged_followup_has_no_pending_body(self):
        self._ready_realtime()
        answer = self.post('BETA')
        self.assertLess(answer.index('ALPHA'), answer.index('BETA'))
        self.assertIn('没有待接回', self.post(PICKUP))
        self.assertFalse(list(self.state.base.glob('pending-*.wbr')))

    def test_replaced_private_workspace_cannot_take_live_reply(self):
        self.post('PRIVATE', fail=b'[DONE]')
        previous = self.state.base / 'original'
        directory = self.state.workspace
        directory.rename(previous)
        directory.mkdir(mode=0o700)
        self.assertNotIn('PRIVATE', self.post(PICKUP))
        directory.rmdir()
        previous.rename(directory)
        self.assertIn('PRIVATE', self.post(PICKUP))
        self.assertIn('没有待接回', self.post(PICKUP))

    def test_repeated_live_pickup_survives_a_new_turn_while_writing(self):
        # The first pickup takes ownership while the worker is still running.
        # Another input arrives after its result but before HTTP flush.
        offer, read, write = engine._front_offer, engine.One._read_reply, engine.API.output
        resume = Event()
        rid = uuid4().hex

        def wait_for_reader(job):
            offer(job)
            if job.turn.rt_mode == 'main':
                resume.wait(5)

        def on_read(bridge, *args):
            if args[-1]:
                resume.set()
            return read(bridge, *args)

        def overlap(handler, code, data, *args):
            if isinstance(data, bytes) and b'ALPHA' in data:
                response = self.post('BETA')
                self.assertIn('BETA', response)
                self.assertNotIn('ALPHA', response)
            return write(handler, code, data, *args)

        with patch.object(engine, '_front_offer', wait_for_reader), \
                patch.object(engine.One, '_read_reply', on_read), \
                patch.object(engine.API, 'output', overlap):
            try:
                self.assertIn('实时对话已开始', self.post('/wb 实时对话 ALPHA'))
                self.post(PICKUP, rid=rid, stream=False, fail=b'ALPHA')
            finally:
                resume.set()
        self.assertEqual(self.post(PICKUP, rid=rid).count('ALPHA'), 1)
        self.assertIn('没有待接回', self.post(PICKUP))
        self.assertEqual(self.spawn.call_count, 1)
