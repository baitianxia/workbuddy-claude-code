"""Isolated WorkBuddy frontend -> native CLI repair-loop tests. No tools are executed."""
from pathlib import Path
import sys
import unittest

D = Path(__file__).resolve().parent
sys.path[:0] = [str(D.parent / 'native32'), str(D.parent / 'native33')]
import flow_test as f

TASK = '修复并复测 echo fixture'
TOOLS = {'Bash', 'Read', 'Edit', 'Grep', 'Glob'}

# This code runs in the disposable, isolated stream-json peer. A new user
# request is recorded even when unexpected, so over-eager retries fail tests.
DIALOG = r"""
    def turn(packet):
        record('turn', pid=os.getpid(), sid=sid, request=packet.get('session_id'),
               uid=packet.get('uuid'), role=packet.get('message',{}).get('role'),
               ty=packet.get('type'), text=packet.get('message',{}).get('content'))

    def pause():
        finish('I will check this.')
        packet=receive()
        turn(packet)
        if packet.get('uuid'):
            print(json.dumps(dict(type='user',isReplay=True,uuid=packet['uuid'],
                                  session_id=sid,message=packet['message'])),flush=True)

    turn(packet)
    command=dict(command='echo fixture')
    edit=dict(file_path='sample.txt',old_string='before',new_string='after')
    if mode=='text':
        pause()
        pause()
        return
    if mode=='premature':
        call('Edit',edit,1)
        pause()
        return
    first=dict(command='echo another') if mode=='different' else command
    call('Bash',first,1)
    pause()
    if mode not in ('repair','changed-retest'):
        return
    call('Read',dict(file_path='sample.txt'),2)
    call('Edit',edit,3)
    pause()
    call('Bash',dict(command='echo another') if mode=='changed-retest' else command,4)
    pause()
"""

OUTPUT = r"""
    failed=(name=='Bash' and n==1 and mode!='passes')
    body=('Exit code 1\nFAIL: test_add' if failed else 'fixture success')
    if mode=='bad-code':
        body='Exit code 256\nFAIL: test_add'
    send('user',session_id=sid,parent_tool_use_id=parent,message=dict(content=[
        dict(type='tool_result',tool_use_id=tid,content=body,is_error=failed)]))
"""


class Repair(unittest.TestCase):
    setUp = f.Exchange.setUp
    send = f.Exchange.send
    answer = f.Exchange.answer
    rows = f.Exchange.rows

    def fixture(self, mode):
        f.Exchange.fixture(self, mode)
        self.f.repo.joinpath('sample.txt').write_text('before\n')
        cli = self.root / 'fixture.py'
        source = cli.read_text()
        start = source.index("    body='fixture-output'")
        source = source[:start] + OUTPUT + source[source.index('def main():', start):]
        start = source.index("    if mode=='cancel':")
        source = source[:start] + DIALOG + source[source.index("sid=option('--resume')", start):]
        compile(source, str(cli), 'exec')
        cli.write_text(source)

    def approved(self):
        return [row['name'] for row in self.rows('fixture-ok')]

    def begin(self, mode='repair', message=TASK):
        self.fixture(mode)
        text, card = self.send(message)
        self.assertIsNotNone(card, text)
        self.assertIn('echo fixture', text)
        self.assertEqual(self.approved(), [])
        return card

    def edit_card(self, mode='repair'):
        first = self.begin(mode)
        text, edit = self.answer(first)
        self.assertIsNotNone(edit, text)
        self.assertNotEqual(first['id'], edit['id'])
        self.assertEqual(self.approved(), ['Bash', 'Read'])
        self.assertEqual(len(self.rows('turn')), 2)
        return edit

    def stopped(self, response, expected, n):
        text, card = response
        self.assertIsNone(card, text)
        self.assertEqual(self.approved(), expected)
        self.assertEqual(len(self.rows('turn')), n)
        self.assertFalse(self.rows('error'))

    def test_repair_and_retest(self):
        edit = self.edit_card()
        text, again = self.answer(edit)
        self.assertIsNotNone(again, text)
        self.assertIn('echo fixture', text)
        self.assertEqual(self.approved(), ['Bash', 'Read', 'Edit'])
        self.stopped(self.answer(again), ['Bash', 'Read', 'Edit', 'Bash'], 3)
        args, = self.rows('args')
        self.assertCountEqual(args['tools'], TOOLS)
        self.assertCountEqual(args['ask'], TOOLS)
        self.assertEqual(args['perm'],'default')
        self.assertEqual(len(self.rows('get_settings')),1)
        turns = self.rows('turn')
        self.assertEqual(len({x['pid'] for x in turns}), 1)
        self.assertEqual(len({x['sid'] for x in turns}), 1)
        for x in turns[1:]:
            self.assertEqual(x['request'], turns[0]['sid'])
            self.assertEqual((x['ty'], x['role']), ('user', 'user'))
            self.assertTrue(x['text'].strip())

    def test_first_test_passes(self):
        self.stopped(self.answer(self.begin('passes')), ['Bash'], 1)

    def test_text_only_bounded(self):
        self.fixture('text')
        _, card = self.send(TASK)
        self.assertIsNone(card)
        self.assertIn(len(self.rows('turn')), (1, 2))
        self.assertFalse(self.approved())
        self.assertFalse(self.rows('error'))

    def test_wrong_command(self):
        self.fixture('different')
        self.stopped(self.send(TASK), [], 1)

    def test_wrong_retest(self):
        self.stopped(self.answer(self.edit_card('changed-retest')), ['Bash', 'Read', 'Edit'], 3)

    def test_edit_before_failure(self):
        self.fixture('premature')
        self.stopped(self.send(TASK), [], 1)

    def test_refuse_initial(self):
        self.stopped(self.answer(self.begin(), '拒绝'), [], 1)

    def test_respect_selected_read_rule(self):
        root=self.f.repo/'.claude'
        root.mkdir(mode=0o700)
        path=root/'settings.json'
        path.write_text('{"permissions":{"ask":["Read(./sample.txt)"]}}')
        path.chmod(0o600)
        cli=self.f.mod
        state=self.f.m.one.states[self.s]
        _,stamp,_=cli._cfg_preferences(state,'project')
        state.config_ref=dict(binding=cli._cfg_bind(state),prefs=dict(source='project',stamp=stamp))
        text,card=self.answer(self.begin())
        self.assertIsNotNone(card,text)
        self.assertEqual(f.http.question(card)['header'],'读取审批')
        self.assertIn('Read(./sample.txt)',self.rows('args')[0]['ask'])
        self.stopped(self.answer(card,'拒绝'),['Bash'],2)

    def test_refuse_edit(self):
        self.stopped(self.answer(self.edit_card(), '拒绝'), ['Bash', 'Read'], 2)

    def test_refuse_retest(self):
        _, card = self.answer(self.edit_card())
        self.assertIsNotNone(card)
        self.stopped(self.answer(card, '拒绝'), ['Bash', 'Read', 'Edit'], 3)

    def test_read_only(self):
        self.fixture('repair')
        _, card = self.send('选择模式')
        self.answer(card, '只读')
        self.stopped(self.send(TASK), [], 0)

    def test_plan(self):
        self.fixture('repair')
        self.send('计划模式')
        self.stopped(self.send(TASK), [], 0)

    def test_invalid_exit_code(self):
        self.stopped(self.answer(self.begin('bad-code')), ['Bash'], 1)

    def test_normal_message(self):
        message = '请运行 echo fixture，然后说明结果。'
        self.stopped(self.answer(self.begin('ordinary', message)), ['Bash'], 1)
        self.assertEqual(self.rows('turn')[0]['text'], message)
        self.assertIn('Skill', self.rows('args')[0]['tools'])
        self.assertEqual(self.rows('args')[0]['ask'], [])
        self.assertIsNone(self.rows('args')[0]['perm'])
        self.assertFalse(self.rows('get_settings'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
