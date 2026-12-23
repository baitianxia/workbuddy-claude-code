"""Replay late tool proposals in a synthetic, isolated CLI. No command or edit is executed."""
import unittest

import repair_test as rt


# Only change the disposable copy created by Repair.fixture. Keep the same
# handshake, stream-json event order, tool IDs, hooks and permission callbacks.
EXTRA = r"""
    if n >= 5:
        assert decision['permissionDecision']=='ask'
        assert a['behavior']=='deny' and 'updatedInput' not in a
        assert a.get('interrupt') is (n==6)
        record('declined-extra',name=name,tid=tid,stop=a['interrupt'])
        if n==6 or mode=='missing':
            return
        body=dict(type='tool_result',tool_use_id='other-id' if mode=='foreign' else tid,
                  content='Tool not permitted',is_error=mode!='fake-success')
        send('user',session_id=sid,parent_tool_use_id=None,message=dict(content=[body]))
        return
"""

SCENARIO = r"""
    turn(packet)
    cmd=dict(command='echo fixture')
    data=dict(file_path='sample.txt')
    patch=dict(data,old_string='before',new_string='after')
    call('Bash',cmd,1)
    if mode!='passes':
        pause()
        call('Read',data,2)
        call('Edit',patch,3)
        pause()
        call('Bash',cmd,4)
    if mode=='extra-read':
        call('Read',data,5)
    elif mode=='extra-edit':
        call('Edit',patch,5)
    else:
        call('Bash',cmd,5)
    if mode=='twice':
        call('Read',data,6)
    if mode=='cli-error':
        send('result',subtype='error_during_execution',session_id=sid,is_error=True,result='error')
    else:
        finish('peer done')
    receive()
"""


class Finish(unittest.TestCase):
    setUp = rt.Repair.setUp
    send = rt.Repair.send
    answer = rt.Repair.answer
    rows = rt.Repair.rows
    approved = rt.Repair.approved
    begin = rt.Repair.begin
    edit_card = rt.Repair.edit_card

    def fixture(self, mode):
        rt.Repair.fixture(self, mode)
        path = self.root / 'fixture.py'
        src = path.read_text()
        i = src.index('    turn(packet)\n    command=')
        j = src.index("sid=option('--resume')", i)
        src = src[:i] + SCENARIO + src[j:]
        i = src.index("    if a['behavior']!='allow':")
        src = src[:i] + EXTRA + src[i:]
        old = "    failed=(name=='Bash' and n==1 and mode!='passes')"
        self.assertEqual(src.count(old), 1)
        src = src.replace(old, old + " or (n==4 and mode=='retest-failed')")
        compile(src, str(path), 'exec')
        path.write_text(src)

    def status(self):
        receipt = dict(self.f.m.one.states[self.s].receipt)
        text, card = self.send('任务进度')
        self.assertIsNone(card, text)
        return receipt, text

    def finish(self, mode):
        if mode == 'passes':
            last = self.begin(mode)
            allowed = ['Bash']
        else:
            text, last = self.answer(self.edit_card(mode))
            self.assertIsNotNone(last, text)
            allowed = ['Bash', 'Read', 'Edit', 'Bash']
        text, card = self.answer(last)
        self.assertIsNone(card, text)
        self.assertEqual(self.approved(), allowed)
        self.assertFalse(self.rows('error'))
        denied = self.rows('declined-extra')
        expected = {'extra-read': 'Read', 'extra-edit': 'Edit'}.get(mode, 'Bash')
        attempts = [(expected, 'use-5', False)]
        if mode == 'twice':
            attempts.append(('Read', 'use-6', True))
        self.assertEqual([(d['name'], d['tid'], d['stop']) for d in denied], attempts)
        return self.status()

    def counts(self, r, expected):
        self.assertEqual(tuple(r[k] for k in ('tools', 'completed', 'errors')), expected)

    def verified(self, mode):
        r, text = self.finish(mode)
        self.assertTrue(r['ok'], text)
        self.assertNotIn('未完成', text)
        if mode == 'passes':
            self.counts(r, (1, 1, 0))
            self.assertIn('初测命令成功', text)
            self.assertNotIn('原命令复测成功', text)
        else:
            self.counts(r, (4, 3, 1))
            self.assertIn('原命令复测成功', text)

    def test_initial_success_no_second_run(self):
        self.verified('passes')

    def test_retest_success_no_third_run(self):
        self.verified('extra-bash')

    def test_retest_success_no_extra_read(self):
        self.verified('extra-read')

    def test_retest_success_no_extra_edit(self):
        self.verified('extra-edit')

    def test_second_extra_hard_stop(self):
        r, text = self.finish('twice')
        self.counts(r, (4, 3, 1))
        self.assertIn('原命令复测成功', text)

    def test_failed_retest_stays_failed(self):
        r, text = self.finish('retest-failed')
        self.assertFalse(r['ok'])
        self.counts(r, (4, 2, 2))
        self.assertIn('复测命令仍失败', text)
        self.assertNotIn('原命令复测成功', text)

    def test_no_fake_success_for_denied_tool(self):
        r, text = self.finish('fake-success')
        self.assertFalse(r['ok'], text)

    def test_wrong_tool_result_id(self):
        r, text = self.finish('foreign')
        self.assertFalse(r['ok'], text)

    def test_missing_denial_receipt(self):
        r, text = self.finish('missing')
        self.assertFalse(r['ok'], text)

    def test_cli_error_is_preserved(self):
        r, text = self.finish('cli-error')
        self.assertFalse(r['ok'], text)

    def test_user_rejects_retest(self):
        text, last = self.answer(self.edit_card('extra-bash'))
        self.assertIsNotNone(last, text)
        text, card = self.answer(last, '拒绝')
        self.assertIsNone(card, text)
        self.assertFalse(self.rows('declined-extra'))
        self.assertEqual(self.approved(), ['Bash', 'Read', 'Edit'])
        r, status = self.status()
        self.assertFalse(r['ok'])
        self.assertNotIn('原命令复测成功', status)


if __name__ == '__main__':
    unittest.main(verbosity=2)
