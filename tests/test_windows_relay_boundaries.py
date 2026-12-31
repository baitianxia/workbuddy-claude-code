"""A transport event must not make a choice for either endpoint."""
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_windows_activity as activity
import test_windows_live_session as fixture

engine = fixture.engine


class RelayBoundaries(unittest.TestCase):
    setUp = activity.Activity.setUp
    send = activity.Activity.send
    task = fixture.LiveSession.task
    run_turn = fixture.LiveSession.run_turn

    def test_stale_project_binding_never_converts_to_a_fresh_chat(self):
        record = dict(pin='former', cli=str(uuid4()))
        state = engine.State(self.bridge, str(self.project))
        with self.assertRaisesRegex(engine.Blocked, '目录|项目'):
            state.restore(self.bridge, record)
        self.spawn.assert_not_called()

    def test_missing_card_capability_cannot_discard_a_waiting_request(self):
        self.enterContext(patch.object(fixture, 'CLI', fixture.CLI + activity.IDLE_CARD))
        self.got_card.clear()
        self.got_reply.clear()
        state = self.task('fixture')
        p, _ = self.run_turn('pending', state=state)
        self.assertTrue(self.got_card.wait(4))
        prior = self.spawn.call_count
        body = dict(model=engine.LABEL, messages=[dict(role='user', content='new request')])
        headers = {'x-conversation-id': 'fixture', 'x-conversation-request-id': uuid4().hex}
        text, card = self.bridge.dispatch(headers, body)
        self.assertIsNone(card)
        self.assertIn('/wb 接回后台卡片', text)
        self.assertFalse(self.got_reply.is_set())
        self.assertEqual(self.spawn.call_count, prior)
        self.assertTrue(engine._activity_pending(self.bridge, state))
        rid = uuid4().hex
        _, card = self.send('/wb 接回后台卡片', rid=rid, sid='fixture')
        self.assertIsNotNone(card)
        self.send('/wb 接回后台卡片', rid=rid, sid='fixture', card=card, selected='拒绝')
        self.assertTrue(self.got_reply.wait(4))
        self.assertEqual(self.run_turn('next', state=state), (p, '2:next'))

    def test_changing_card_capability_alone_does_not_restart(self):
        p, _ = self.run_turn('first')
        self.assertEqual(self.run_turn('second', can_ask=False), (p, '2:second'))
        self.assertEqual(self.run_turn('third'), (p, '3:third'))

    def test_fault_on_live_pipe_resumes_the_confirmed_session(self):
        cli = fixture.CLI.replace('\n    emit(**result)\n', '''
    if prompt == "wrong-session":
        result["session_id"] = str(uuid4())
    elif prompt == "failed-reset":
        emit(type="conversation_reset", session_id=session, new_conversation_id=str(uuid4()))
        session = str(uuid4())
        emit(type="system", subtype="init", session_id=session, cwd=os.getcwd(),
             tools=tools, permissionMode=mode)
        result.update(session_id=session, subtype="error_during_execution", is_error=True, result="failed")
    emit(**result)
''')
        self.enterContext(patch.object(fixture, 'CLI', cli))
        for prompt in ('wrong-session', 'failed-reset'):
            with self.subTest(prompt=prompt):
                self.a = self.task(uuid4().hex)
                self.run_turn('start')
                sid, count = self.a.session, self.spawn.call_count
                with self.assertRaises(engine.Blocked):
                    self.run_turn(prompt)
                self.assertEqual(self.a.session, sid)
                self.assertEqual(self.spawn.call_count, count)
                self.assertEqual(self.run_turn('next')[1], '1:next')
                self.assertEqual(self.a.session, sid)

    def test_failed_message_with_unsent_serial_item_keeps_original_process(self):
        cli = fixture.CLI.replace('\n    emit(**result)\n', '''
    if prompt == 'approve':
        result.update(subtype='error_during_execution', is_error=True, result='failed')
    emit(**result)
''')
        self.enterContext(patch.object(fixture, 'CLI', cli))
        self.a = self.task('fixture')
        p, _ = self.run_turn('start')
        with self.assertRaisesRegex(engine.Blocked, 'failed'):
            self.run_turn('approve', approve=False, followup='only on success')
        receipt = self.a.receipt
        self.assertEqual((receipt['status'], receipt['unconfirmed'], receipt['unsent']), ('failed', 0, 1))
        self.assertIn('未提交 1 条', engine._receipt_text(receipt))
        self.assertIn('追加已接收 0 / 1', engine._receipt_text(receipt))
        self.assertEqual(self.run_turn('next'), (p, '3:next'))
