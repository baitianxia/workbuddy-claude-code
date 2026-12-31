"""A card can express a decision only for its own still-live request."""
import threading
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import test_windows_launch as launches
import test_windows_questions as questions

engine = launches.engine


class ChoiceIntent(TestCase):
    def test_withdrawal_after_stop_click_does_not_stop_or_decline_the_next_tool(self):
        for first in (['停止本轮'], [engine._FEEDBACK, '结束本轮']):
            with self.subTest(first=first):
                self.withdraw_before_claim(first)

    def withdraw_before_claim(self, first):
        fixture = launches.Launch()
        job = fixture.launch()
        job.initialize(fixture.event(job))
        job.st.io = threading.RLock()
        turn = job.turn = engine.Turn(job.b, job.st, 'test', 'test', True)
        turn.st.current = turn
        turn.desktop_proof, turn.job, turn.thread = True, job, threading.current_thread()
        job.send = Mock()
        claim = job._claim_response
        cards = []
        choices = iter(first)

        def display(event):
            if event[0] == 'question':
                cards.append(job.waiting_on)
                turn.wait.put(next(choices) if job.waiting_on == 'A' else engine.YES)

        def withdraw(rid, *args):
            if rid == 'A':
                with job.guard:
                    job.withdrawn.add(rid)
                    job.open_controls.pop(rid)
            return claim(rid, *args)

        job._claim_response = withdraw
        turn.events.put = display
        with patch.object(engine, '_scope', return_value=launches.APP), \
                patch.object(engine, '_activity_alert'), patch.object(engine, '_live_log'):
            for rid in ('A', 'B'):
                job.open_controls[rid] = {rid}
                job.control(dict(type='control_request', request_id=rid, request=dict(
                    subtype='can_use_tool', tool_name='Bash', tool_use_id='tool'+rid, input=dict(command='pwd'))))
                self.assertFalse(turn.refused)
        self.assertEqual(cards, ['A']*len(first)+['B'])
        job.send.assert_called_once_with(dict(type='control_response', response=dict(
            subtype='success', request_id='B', response=dict(
                behavior='allow', toolUseID='toolB', updatedInput=dict(command='pwd')))))

    def form(self):
        case = questions.Questions()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_invalid_internal_result_cannot_become_a_question_denial(self):
        case = self.form()
        for invalid in ([], [([1], '')], 'unknown'):
            with self.subTest(invalid=invalid):
                with patch.object(engine, '_nq_form', return_value=invalid):
                    with self.assertRaises(engine._ToolDenied):
                        engine.native_question(case.turn, case.data)

    def test_bare_row_markers_cannot_skip_a_questionnaire(self):
        case = self.form()
        for raw in (*engine._NQ_SKIP, 'SKIP_QUESTION', 'The user chose not to answer these questions.'):
            with self.subTest(raw=raw):
                self.assertEqual(case.callback([raw]), (None, False, None))
        self.assertTrue(case.callback([' · '+q+' → skip' for q in case.prompts])[1])

    def test_indented_duplicate_never_becomes_a_free_text_continuation(self):
        case = self.form()
        for pad in ('\t', '\u00a0', '\u3000', '   '):
            for bullet in ('', '· ', '·\t', '·\u00a0'):
                with self.subTest(pad=pad, bullet=bullet):
                    row = pad+bullet+case.prompts[0]+' → SDK'
                    lines = [case.lines[0], row, case.lines[1]]
                    self.assertEqual(case.callback(lines), (None, False, {1: None, 2: ([1], '')}))
                    answers = dict(case.answers)
                    answers[case.prompts[0]] += '\n'+row
                    self.assertEqual(case.callback(lines, answers=answers), (None, False, {1: None, 2: ([1], '')}))

    def test_explicit_text_draft_can_quote_skip_markers(self):
        case = self.form()
        labels = [[option['label'] for option in spec['options']] for spec in case.specs]
        draft = engine._QuestionDraft(case.specs, labels)
        draft.apply('暂存答案 '+draft.key+' 1 2')
        for text in (*engine._NQ_SKIP, 'SKIP'):
            with self.subTest(text=text):
                draft.apply('暂存答案 '+draft.key+' 2 文字 '+text)
                self.assertIsNotNone(draft.confirm)
                choice = draft.apply('提交答案 '+draft.confirm)
                reply = case.control(choice)
                self.assertEqual(list(reply['updatedInput']['answers'].values()), ['UI', text])

    def test_duplicate_with_changed_separator_never_becomes_a_continuation(self):
        case = self.form()
        for sep in ('\t→\t', '→', '\u3000→\u3000', ' →'):
            row = case.prompts[0]+sep+'skip'
            self.assertEqual(case.callback([case.lines[0], row, case.lines[1]]),
                             (None, False, {1: None, 2: ([1], '')}))
