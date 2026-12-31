"""Permission requests, refusals and withdrawals without starting a CLI."""
from pathlib import Path, PureWindowsPath
import queue
import sys
import unittest
from unittest.mock import Mock, patch

import test_windows_launch as launches

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
import engine
sys.path.pop(0)


class Local(PureWindowsPath):
    def resolve(self, strict=False):
        return self


PROJECT = Local(r'C:\Users\测试账号\工作 空间\示例项目')
SOURCE = PROJECT / '源 代码'


class Requests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(engine, '_scope', return_value=PROJECT))
        self.enterContext(patch.object(engine, '_live_log'))

    def launch(self):
        fixture = launches.Launch()
        job = fixture.launch()
        job.initialize(fixture.event(job))
        job.folder = job.st.origin = PROJECT
        job.turn.desktop_proof = True
        job.turn.refused = False
        job.turn.approval = Mock(return_value=True)
        job.turn.emit = Mock()
        job.send = Mock()
        return job

    def request(self, job, name, data, *, stops=False, error=False):
        index = len(job.seen)
        rid, tid = 'request-'+str(index), 'tool-'+str(index)
        packet = dict(type='control_request', request_id=rid,
                      request=dict(subtype='can_use_tool', tool_name=name, tool_use_id=tid, input=data))
        job.send.reset_mock()
        if stops:
            with self.assertRaises(engine.Blocked):
                job.control(packet)
        else:
            job.control(packet)
        job.send.assert_called_once()
        reply, = job.send.call_args.args
        self.assertEqual(reply['type'], 'control_response')
        envelope = reply['response']
        if error:
            self.assertEqual(set(envelope), {'request_id','subtype','error'})
            self.assertEqual((envelope['request_id'], envelope['subtype']), (rid, 'error'))
            self.assertTrue(envelope['error'])
            self.assertIsNone(job.waiting_on)
            return envelope['error']
        self.assertEqual((envelope['request_id'], envelope['subtype']), (rid, 'success'))
        answer = envelope['response']
        self.assertEqual(answer['toolUseID'], tid)
        self.assertIsNone(job.waiting_on)
        return answer

    def test_an_unusable_request_only_ends_itself(self):
        job = self.launch()
        for name, data in ((None, {}), ('Read', 'not an object')):
            self.request(job, name, data, error=True)
        job.turn.approval.assert_not_called()
        self.assertFalse(job.turn.refused)
        self.assertEqual(self.request(job, 'Read', dict(file_path='说明.txt'))['behavior'], 'allow')

    def test_missing_approval_channel_does_not_emit_a_preview_or_decision(self):
        job=self.launch()
        job.turn.can_ask=False
        for name,data in [('Grep',dict(pattern='private-pattern')),('Bash',dict(command='echo private-command'))]:
            self.request(job,name,data,error=True)
            job.turn.approval.assert_not_called()
            self.assertNotIn('private-',str(job.turn.emit.call_args_list))
        job.turn.can_ask=True
        self.assertEqual(self.request(job,'Grep',dict(pattern='next'))['behavior'],'allow')

    def test_background_and_large_requests_are_presented_in_full(self):
        job=self.launch()
        for name,data in [('Grep',dict(pattern='a'*5500+'tail')),
                          ('Bash',dict(command='echo '+'b'*23000+'tail',run_in_background=True)),
                          ('Agent',dict(prompt='tail',run_in_background=True)),
                          ('Task',dict(prompt='tail',run_in_background=True))]:
            job.turn.emit.reset_mock()
            job.turn.approval.reset_mock()
            answer=self.request(job,name,data)
            self.assertEqual(answer['behavior'],'allow')
            self.assertEqual(answer['updatedInput'],data)
            job.turn.approval.assert_called_once()
            self.assertIn(next(iter(data.values())),job.turn.emit.call_args.args[0])
            if data.get('run_in_background'):
                self.assertIn('run_in_background',job.turn.emit.call_args.args[0])

    def test_replaced_project_still_invalidates_the_whole_binding(self):
        job = self.launch()
        def replace_project(*args):
            engine._scope.return_value = PROJECT.parent
            return True
        job.turn.approval.side_effect = replace_project
        with self.assertRaisesRegex(engine.Blocked, '许可已失效'):
            self.request(job, 'Read', dict(file_path='说明.txt'))
        job.send.assert_not_called()

    def test_single_refusal_does_not_approve_or_block_the_next_request(self):
        job = self.launch()
        job.turn.approval.return_value = False
        answer = self.request(job, 'Read', dict(file_path='说明.txt'))
        job.turn.approval.assert_called_once()
        self.assertEqual(answer['behavior'], 'deny')
        self.assertIs(answer['interrupt'], False)
        self.assertNotIn('updatedInput', answer)
        self.assertFalse(job.turn.refused)
        job.turn.approval.return_value = True
        answer = self.request(job, 'Read', dict(file_path='其他.txt'))
        self.assertEqual(answer['behavior'], 'allow')
        self.assertEqual(job.turn.approval.call_count, 2)

    def test_only_stop_option_interrupts_the_turn(self):
        job = self.launch()
        job.turn.request = Mock(return_value='停止本轮')
        job.turn.approval = lambda *args: engine._tool_approval(job.turn, *args, job.turn.always)
        answer = self.request(job, 'Read', dict(file_path='说明.txt'), stops=True)
        self.assertTrue(answer['interrupt'])
        self.assertTrue(job.turn.refused)

    def test_previously_withdrawn_control_does_not_end_generation(self):
        job = self.launch()
        job.withdrawn.add('withdrawn')
        job.control(dict(type='control_request', request_id='withdrawn',
                         request=dict(subtype='can_use_tool', tool_name='Read', tool_use_id='old',
                                      input=dict(file_path='说明.txt'))))
        job.send.assert_not_called()
        job.turn.approval.assert_not_called()
        self.assertIsNone(job.waiting_on)
        self.assertEqual(self.request(job, 'Read', dict(file_path='说明.txt'))['behavior'], 'allow')

    def test_cli_ends_request_while_the_card_is_open_without_a_permission_reply(self):
        job = self.launch()
        job.open_controls['pending']=set()
        def withdrawn(*args):
            job.channel._end_controls()
            return True
        job.turn.approval.side_effect = withdrawn
        job.control(dict(type='control_request', request_id='pending',
                         request=dict(subtype='can_use_tool', tool_name='Bash', tool_use_id='one',
                                      input=dict(command='example'))))
        job.turn.approval.assert_called_once()
        job.send.assert_not_called()
        self.assertIsNone(job.waiting_on)
        self.assertFalse(job.turn.refused)
        job.turn.approval.side_effect = None
        self.assertEqual(self.request(job, 'Read', dict(file_path='说明.txt'))['behavior'], 'allow')

    def test_long_generation_waits_for_native_result_and_still_checks_stop(self):
        job = self.launch()
        job.handshake, job.stop, job.close = Mock(), Mock(), Mock()
        job.turn.check = Mock()
        clock = [0.]
        def received(timeout):
            if clock[0] == 0:
                clock[0] = 7200.
                return dict(type='stream_event', event=dict(type='message_stop'))
            return dict(type='result', session_id=job.session, subtype='success', result='完成',
                        user_message_uuid=job.prompt_uuid)
        job.inbox.get = received
        with patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]):
            job.run('fixture')
        job.stop.assert_not_called()
        self.assertTrue(job.st.receipt['ok'])
        job.turn.check.side_effect = engine.Cancelled()
        with self.assertRaises(engine.Cancelled):
            job.next(None)

    def test_queued_turn_does_not_inherit_a_missing_receipt_timeout(self):
        job = self.launch()
        job.handshake, job.stop, job.close = Mock(), Mock(), Mock()
        job.additions.ready = True
        job.additions.offer('follow up', sequential=True)
        uid, = job.additions.serial
        clock = [0.]
        result = dict(type='result', session_id=job.session, subtype='success')
        packets = iter([dict(result, result='first'), None, dict(type='keep_alive'),
                        dict(type='user', isReplay=True, uuid=uid, session_id=job.session),
                        None, dict(result, result='second', user_message_uuid=uid)])
        def received(timeout):
            packet = next(packets)
            if packet is None:
                clock[0] += 3600.
                raise queue.Empty()
            if packet.get('result') == 'first':
                packet['user_message_uuid'] = job.prompt_uuid
            return packet
        job.inbox.get = received
        with patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]):
            job.run('fixture')
        job.stop.assert_not_called()
        self.assertTrue(job.st.receipt['ok'])
        self.assertEqual(job.st.receipt['unconfirmed'], 0)
        self.assertEqual([call.args[0]['message']['content'] for call in job.send.call_args_list],
                         ['fixture', 'follow up'])
