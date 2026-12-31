"""User, session and background provenance on the live JSONL transport."""
from io import BytesIO
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_live_session as fixture

engine = fixture.engine
BACKGROUND = dict(kind='task-notification')


class Source(unittest.TestCase):
    def setUp(self):
        self.sid, self.other = str(uuid4()), str(uuid4())

    def read(self, *packets):
        # Sample before EOF, which independently retires all open cards.
        source = BytesIO(b''.join((p if isinstance(p, bytes) else json.dumps(p).encode())+b'\n'
                                  for p in packets))
        ch = engine._CliChannel(SimpleNamespace(stdout=source))
        ch.session = self.sid
        ch.submitting('a', primary=True)
        seen = []
        def put(event):
            if event:
                seen.append((event, set(ch.open_controls), set(ch.withdrawn), set(ch.submitted)))
        ch.put = put
        ch.receive()
        return seen

    def test_wrong_or_ambiguous_withdrawal_leaves_card_live(self):
        card = dict(type='control_request', request_id='r', session_id=self.sid, user_message_uuid='a')
        valid = dict(type='control_cancel_request', request_id='r', session_id=self.sid)
        for fields in (dict(session_id=self.other), dict(session_id=[]), dict(session_id=None),
                       dict(origin=BACKGROUND), dict(user_message_uuid='other')):
            with self.subTest(fields=fields):
                probe = dict(type='system', subtype='status')
                frames = self.read(card, dict(valid, **fields), probe, valid)
                self.assertEqual(frames[-2][1:3], ({'r'}, set()))
                self.assertEqual(frames[-1][1:3], (set(), {'r'}))

    def test_ambiguous_duplicate_keys_cannot_change_a_card_or_result(self):
        card = dict(type='control_request', request_id='r', user_message_uuid='a')
        withdraw = b'{"type":"control_cancel_request","request_id":"other","request_id":"r"}'
        valid = dict(type='result', session_id=self.sid, subtype='success', uuid='event',
                     user_message_uuid='a', result='valid')
        bad = json.dumps(dict(valid, result='invalid')).replace(
            '"subtype": "success"', '"subtype": "error", "subtype": "success"').encode()
        frames = self.read(card, withdraw, bad, dict(type='system', subtype='status'), valid)
        self.assertEqual(frames[-2][1:], ({'r'}, set(), {'a'}))
        self.assertEqual([e['result'] for e,*_ in frames if e.get('type')=='result'], ['valid'])
        self.assertEqual(frames[-1][1:], (set(), {'r'}, set()))

    def test_foreign_and_unnumbered_notifications_do_not_revoke_tagged_requests(self):
        cards = [dict(type='control_request', request_id=uid, session_id=self.sid,
                      origin=BACKGROUND, user_message_uuid=uid) for uid in ('x','y')]
        result = dict(type='result', subtype='success', origin=BACKGROUND, session_id=self.sid)
        for extra in (dict(result), dict(result, session_id=self.other, user_message_uuid='x')):
            with self.subTest(extra=extra):
                frames = self.read(*cards, extra, dict(type='system', subtype='status'),
                                   dict(result, user_message_uuid='x'), dict(result, user_message_uuid='y'))
                self.assertEqual(frames[-3][1:3], ({'x','y'}, set()))
                self.assertEqual(frames[-2][1:3], ({'y'}, {'x'}))
                self.assertEqual(frames[-1][1:3], (set(), {'x','y'}))

    def test_unnumbered_notification_cannot_finish_a_tagged_stream(self):
        ch = engine._CliChannel(None)
        ch.session = self.sid
        box = engine._Activity()
        ch.activity_stream = engine._ActivityStream(box, None, None)
        def emit(kind, **data):
            e = ch._classify(dict(type=kind, origin=BACKGROUND, session_id=self.sid, **data))
            if e:ch.put(e)
        emit('stream_event', user_message_uuid='x', event=dict(type='message_start', message=dict(id='m')))
        def delta(text):
            emit('stream_event', event=dict(type='content_block_delta', index=0,
                                           delta=dict(type='text_delta', text=text)))
        delta('first ')
        emit('result', subtype='success', result='independent')
        delta('last')
        emit('result', user_message_uuid='x', subtype='success', result='')
        self.assertEqual([row['text'] for row in box.rows], ['independent', 'first last'])

    def test_malformed_acknowledgements_cannot_accept_additions(self):
        good = dict(type='user', uuid='b', session_id=self.sid, isReplay=True)
        completed = dict(type='command_lifecycle', command_uuid='b', session_id=self.sid, state='completed')
        for invalid in (dict(good, isReplay='false'), dict(good,is_replay=False),
                        dict(good,user_message_uuid='a'), dict(good,user_message_uuids=[]),
                        dict(completed,user_message_uuid='a'), dict(completed,user_message_uuids=[False]),
                        dict(completed,origin=BACKGROUND),dict(good,origin=BACKGROUND)):
            with self.subTest(packet=invalid):
                q = engine._Additions()
                q.pending['b'] = [1,None]
                job = SimpleNamespace(session=self.sid, b=None)
                self.assertIsNone(q.observe(job, invalid))
                self.assertIn('b', q.pending)
                self.assertTrue(q.observe(job, good))

    def test_conflicting_start_cannot_change_the_lifecycle_boundary(self):
        ch = engine._CliChannel(None)
        ch.session = self.sid
        ch.submitting('a', primary=True)
        for fields in (dict(session_id=self.other),dict(user_message_uuid='b')):
            ch._classify(dict(type='command_lifecycle', state='started',command_uuid='a', **fields))
            self.assertFalse(ch.started)
            self.assertFalse(ch.idle)

    def test_no_input_means_no_unannounced_foreground_output_or_result(self):
        ch = engine._CliChannel(None)
        for packet in (dict(type='assistant', message=dict(content='stale')),
                       dict(type='stream_event', event=dict(type='content_block_delta',index=0,
                            delta=dict(type='text_delta',text='old'))),
                       dict(type='result',session_id=self.sid,subtype='success',uuid='same')):
            with self.subTest(packet=packet):self.assertIsNone(ch._classify(packet))
        self.assertFalse(ch.results)
        ch.submitting('a',primary=True)
        valid = dict(type='result',session_id=self.sid,subtype='success',uuid='same')
        self.assertEqual(ch._classify(valid),valid)

    def test_progress_cannot_switch_another_inputs_display_state(self):
        for packet in (dict(type='system',subtype='api_retry',attempt=1),
                       dict(type='system',subtype='compact_boundary'),
                       dict(type='system',subtype='task_started',task_id='stale'),
                       dict(type='tool_progress',tool_use_id='tool',elapsed_time_seconds=15),
                       dict(type='rate_limit_event',rate_limit_info=dict(status='rejected'))):
            with self.subTest(packet=packet):
                ch = engine._CliChannel(None)
                ch.session = self.sid
                self.assertIsNone(ch._classify(packet))
                ch.submitting('a',primary=True)
                self.assertIsNone(ch._classify(dict(packet,user_message_uuid='previous')))
                self.assertIsNone(ch._classify(dict(packet,user_message_uuids=[])))
                self.assertEqual(ch._classify(packet),packet)
                notice = ch._classify(dict(packet,origin=BACKGROUND))
                self.assertIsInstance(notice,engine._BackgroundFrame)
                ch._classify(dict(type='result',subtype='success',session_id=self.sid))
                self.assertIsNone(ch._classify(packet))

    def test_unlabelled_result_needs_exactly_one_possible_owner(self):
        # The CLI labels every foreground result. Guessing between two inputs
        # could settle the wrong one, so only a sole owner is accepted.
        result = dict(type='result',session_id=self.sid,subtype='success',result='A')
        ch = engine._CliChannel(None)
        ch.session = self.sid
        ch.submitting('first',primary=True)
        ch.submitting('second')
        self.assertIsInstance(ch._classify(result),engine._InvalidReceipt)
        self.assertEqual(ch.submitted,{'first','second'})
        ch._classify(dict(type='command_lifecycle',state='started',command_uuid='first'))
        self.assertEqual(engine._user_message_ids(ch._classify(result)),{'first'})
        self.assertEqual(ch.submitted,{'second'})
        self.assertTrue(ch.idle)

    def test_duplicate_control_input_is_a_protocol_error_with_no_card(self):
        duplicate = b'{"type":"control_request","request_id":"c","request":{"input":{"x":"a","x":"b"}}}'
        event, active, *_ = self.read(duplicate)[0]
        self.assertIsInstance(event,engine._UnmatchedControl)
        self.assertEqual(event.get('request_id'),'c')
        self.assertFalse(active)


class Conversation(unittest.TestCase):
    setUp = fixture.LiveSession.setUp
    task = fixture.LiveSession.task
    run_turn = fixture.LiveSession.run_turn

    def test_result_observed_on_an_idle_connection_cannot_answer_the_next_message(self):
        peer = fixture.CLI.replace("    if prompt == 'repeat-result':", """
    if prompt == 'idle':
        result.pop('user_message_uuid',None)
        emit(**dict(result,uuid=str(uuid4()),result='idle result'))
    if prompt == 'repeat-result':""")
        seen = threading.Event()
        classify = engine._CliChannel._classify
        def observe(ch, event):
            frame = classify(ch, event)
            if event.get('result') == 'idle result':seen.set()
            return frame
        with patch.object(fixture,'CLI',peer), patch.object(engine._CliChannel,'_classify',observe):
            seen.clear()
            st = self.task('fixture')
            proc, _ = self.run_turn('idle',state=st)
            self.assertTrue(seen.wait(3))
            self.assertEqual(self.run_turn('next',state=st), (proc,'2:next'))
            self.assertEqual(self.run_turn('again',state=st), (proc,'3:again'))

    def test_foreign_snapshot_and_stream_do_not_enter_the_bound_session(self):
        marker = "\n    previous = packet['uuid']\n"
        peer = fixture.CLI.replace(marker, """
    if prompt=='first':prior=session
    if prompt=='check':
        assert session!=prior
        emit(type='assistant',session_id=prior,message=dict(id='old',content='old answer'))
        emit(type='stream_event',session_id=prior,event=dict(type='message_start',message=dict(id='old')))
        for fields in (dict(session_id=prior),{}):
            emit(type='stream_event',event=dict(type='content_block_delta',index=0,
                 delta=dict(type='text_delta',text='old text')),**fields)
        emit(type='stream_event',session_id=prior,event=dict(type='message_stop'))
""" + marker)
        with patch.object(fixture,'CLI',peer):
            st = self.task('fixture')
            proc, _ = self.run_turn('first',state=st)
            self.run_turn('/clear',state=st)
            self.assertEqual(self.run_turn('check',state=st), (proc,'3:check'))
            self.assertEqual(self.run_turn('next',state=st), (proc,'4:next'))


if __name__=='__main__':
    unittest.main()
