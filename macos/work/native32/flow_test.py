"""One path from in-memory WorkBuddy HTTP to native CLI stdio and back.
Only the loopback client signature and explicitly indicated CLI tool events are doubles."""
import unittest, json, sys, time
from pathlib import Path
from unittest.mock import patch
import desktop_test as http
D=Path(__file__).resolve().parent
ENGINE=http.ENGINE
CLAUDE=str(Path.home()/'.local/bin/claude')

class Wire(http.Desktop):
    def bind(self):
        self.mod=self.m.current
        self.mod._wb_peer_install=lambda h:self.peer
        self.m.one.claude=CLAUDE
        self.m.one.port=1

class Exchange(unittest.TestCase):
    def setUp(self):
        ctx=http.private_home()
        self.root,fake=ctx.__enter__()
        self.addCleanup(ctx.__exit__,None,None,None)
        self.f=Wire(self.root,fake,ENGINE)
        self.addCleanup(lambda:self.f.m.close())
        self.s=http.task_id()
        self.f.task(self.s)
    def send(self,text,stream=True):
        self.r=http.rid()
        return self.f.exchange(self.s,self.r,text=text,stream=stream)
    def answer(self,card,choice=None):
        return self.f.exchange(self.s,self.r,card=card,choice=choice)
    def fixture(self,mode):
        script=(D/'fake_cli.py').read_text()
        # Restrict execution to the HTTP fixture's folders.
        script=script.replace("root/'fake-home/project/repo'","root/'private-home/project/repo-a'").replace(
           "root.name[:10]!='wb-native-'","not (root/'private-home/.workbuddy').is_dir()").replace(
           "root/'bridge/work/live/state'","root/'watcher/work/live/state'")
        cli=self.root/'fixture.py'
        cli.write_text('#!'+sys.executable+' -I\n'+script.partition('\n')[2])
        cli.chmod(0o700)
        self.log=self.root/'observed.jsonl'
        self.log.write_text('')
        (self.root/'scenario').write_text(mode)
        self.f.m.one.claude=str(cli)
    def rows(self,kind):
        return [x for x in map(json.loads,self.log.read_text().splitlines()) if x['kind']==kind]
    def test_real_session(self):
        result,q=self.send('/context')
        self.assertIsNone(q)
        self.assertIn('qwen2.5:14b',result)
        sid=self.f.m.one.states[self.s].session
        self.assertTrue(sid)
        self.f.restart()
        self.assertIn('qwen2.5:14b',self.send('/context',stream=False)[0])
        self.assertEqual(self.f.m.one.states[self.s].session,sid)
        for marker in ('Skill','Read','Edit','Task','AskUserQuestion','Bash'):
            self.assertIn(marker,self.send('/wb 桥接状态')[0])
    def test_bash(self):
        self.fixture('bash')
        prompt='请使用 Bash 工具运行 pwd，查询当前工作目录。'
        body,card=self.send(prompt)
        self.assertIsNotNone(card,body)
        self.assertIn('pwd',body)
        self.assertEqual('命令审批',http.question(card)['header'])
        self.assertFalse(self.rows('fixture-ok'))
        msg,next_card=self.answer(card)
        self.assertIsNone(next_card)
        self.assertEqual(msg.count('synthetic-done'),1,msg)
        self.assertEqual([x['name'] for x in self.rows('fixture-ok')],['Bash'])
        self.assertEqual([x['prompt'] for x in self.rows('user')],[prompt])
        self.answer(card)
        self.assertEqual(len(self.rows('fixture-ok')),1)
    def test_native_decision_no_card(self):
        for mode in ('cli-allowed','cli-denied'):
            with self.subTest(mode=mode):
                self.fixture(mode)
                body,card=self.send('请查看当前目录')
                self.assertIsNone(card,body)
                self.assertIn('synthetic-done',body)
                self.assertFalse(self.rows('response'))
                self.assertFalse(self.rows('get_settings'))
                self.assertFalse(self.rows('error'))
                args,=self.rows('args')
                self.assertIsNone(args['perm'])
                decision,=self.rows('native-decision')
                self.assertEqual(decision['denied'],mode=='cli-denied')
                receipt=self.f.m.one.states[self.s].receipt
                self.assertEqual((receipt['completed'],receipt['errors']),
                                 (0,1) if mode=='cli-denied' else (1,0))
    def test_native_read_confirmation(self):
        self.fixture('read')
        _,q=self.send('请读取样例')
        self.assertEqual(http.question(q)['header'],'读取审批')
        self.assertEqual([o['label'] for o in http.question(q)['options']],
                         ['拒绝','仅允许本次','拒绝并反馈','停止本轮'])
        self.assertFalse(self.rows('response'))
        body,card=self.answer(q,'拒绝')
        self.assertIsNone(card)
        self.assertNotIn('已通知 Claude Code',body)
        self.assertEqual(body.count('synthetic-done'),1)
        response,=self.rows('response')
        self.assertEqual(response['sub'],'can_use_tool')
        self.assertEqual(response['answer']['response']['behavior'],'deny')
        self.assertIs(response['answer']['response']['interrupt'],False)
        self.assertFalse(self.rows('interrupt'))
        self.assertFalse(self.rows('fixture-ok'))
    def withdrawn(self,pickup,reload=False):
        self.fixture('withdraw')
        _,card=self.send('请执行测试')
        old=self.r
        self.assertIsNotNone(card)
        (self.root/'release-card').touch()
        self.f.idle()
        state=self.f.m.one.states[self.s]
        self.assertFalse(state.current.waiting())
        self.assertTrue(state.receipt['ok'])
        self.assertEqual(len(self.rows('withdrawn')),1)
        if reload:
            self.f.stage(ENGINE)
            self.assertFalse(self.f.m.scan(),'reload discarded the result behind a withdrawn card')
        text,more=self.send('/wb 接回任务') if pickup else self.answer(card)
        self.assertIsNone(more)
        self.assertEqual(text.count('synthetic-done'),1)
        if reload:
            self.f.reload()
            self.assertNotIn('synthetic-done',self.send('/wb 接回任务')[0])
        self.f.exchange(self.s,old,card=card)
        self.assertFalse(self.rows('response'))
        self.assertFalse(self.rows('interrupt'))
        self.assertFalse(self.rows('error'))
        self.assertFalse(self.rows('fixture-ok'))
    def test_withdrawn_card(self):
        self.withdrawn(False)
    def test_pickup_after_withdrawal(self):
        self.withdrawn(True)
    def test_reload_waits_for_reply_to_withdrawn_card(self):
        self.withdrawn(False,reload=True)
    def test_stop_command_while_card_is_open_does_not_block_the_next_turn(self):
        self.fixture('bash')
        _,card=self.send('检查目录')
        old=self.r
        self.assertIn('中断',self.send('/wb 停止任务')[0])
        self.f.idle()
        self.assertTrue(self.rows('interrupt'))
        self.fixture('echo')
        self.assertIn('synthetic-done',self.send('新问题')[0])
        self.f.exchange(self.s,old,card=card)
        self.assertFalse(self.rows('fixture-ok'))

    def stopped_question(self,stream):
        self.fixture('failed-then-cards')
        text,card=self.send('请让我选择。',stream)
        original=self.r
        self.assertEqual(http.question(card)['header'],'Claude 提问')
        self.assertNotIn('未完成',text)
        turn=self.f.m.one.states[self.s].current
        self.assertTrue(turn.waiting())
        notice,more=self.send('/wb 停止任务',stream)
        self.assertIsNone(more,notice)
        self.assertIn('中断',notice)
        turn.thread.join(6)
        self.assertFalse(turn.thread.is_alive())
        self.assertEqual(len(self.rows('interrupt')),1)
        self.assertFalse(self.rows('response'))
        return original,card

    def test_stopped_question_retains_terminal_text_for_one_pickup(self):
        for stream in (True,False):
            with self.subTest(stream=stream):
                original,card=self.stopped_question(stream)
                status,_=self.send('/wb 消息状态',stream)
                self.assertNotIn('传输中',status)
                self.assertIn('待接回',status)
                text,more=self.send('/wb 接回任务',stream)
                self.assertIsNone(more,text)
                self.assertEqual(text.count('当前轮已停止'),1,text)
                self.assertEqual(text.count('未完成'),2,text)
                self.assertLess(text.index('当前轮已停止'),text.index('工具 #1'))
                self.assertLess(text.index('工具 #1'),text.index('工具 #2'))
                self.assertIn('没有待接回',self.send('/wb 接回任务',stream)[0])
                self.assertNotIn('待接回',self.send('/wb 消息状态',stream)[0])
                stale,more=self.f.exchange(self.s,original,card=card,choice='中文',stream=stream)
                self.assertIsNone(more,stale)
                self.assertNotIn('未完成',stale)
                self.assertFalse(self.rows('response'))
                self.assertFalse(self.rows('fixture-ok'))
                self.assertEqual(len(self.rows('user')),1)

    def test_stopped_question_does_not_require_pickup_to_continue(self):
        self.stopped_question(True)
        self.fixture('echo')
        text,more=self.send('新问题')
        self.assertIsNone(more,text)
        self.assertIn('synthetic-done',text)
        self.assertEqual([r['prompt'] for r in self.rows('user')],['新问题'])
        receipt=self.f.m.one.states[self.s].receipt
        stopped,more=self.send('/wb 接回任务')
        self.assertIsNone(more,stopped)
        self.assertEqual(stopped.count('未完成'),2,stopped)
        self.assertNotIn('synthetic-done',stopped)
        self.assertIs(self.f.m.one.states[self.s].receipt,receipt)
        self.assertIn('没有待接回',self.send('/wb 接回任务')[0])

    def test_withdrawn_approval_cannot_grant_another_request(self):
        self.fixture('withdraw-twice')
        _,first=self.send('请查看工作目录。')
        turn=self.f.m.one.states[self.s].current
        (self.root/'release-card').touch()
        deadline=time.monotonic()+5
        while not (turn.waiting() and turn.pending['id']!=first['id']):
            if time.monotonic()>deadline:self.fail('missing second approval')
            time.sleep(.02)
        text,fresh=self.answer(first)
        self.assertNotIn('撤回或结束本次请求',text)
        self.assertIsNotNone(fresh,text)
        self.assertNotEqual(first['id'],fresh['id'])
        self.assertEqual(fresh['id'],turn.pending['id'])
        self.answer(first)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertEqual(self.answer(fresh)[0].count('synthetic-done'),1)
        answers=[r['answer']['response'] for r in self.rows('response')]
        self.assertEqual([a['toolUseID'] for a in answers if a['behavior']=='allow'],['use-2'])
        self.assertFalse([a for a in answers if a['behavior']=='deny'])
        self.assertFalse(self.rows('interrupt'))
        self.assertFalse(self.rows('error'))
    def end_during_approval(self,mode,pickup):
        self.fixture(mode)
        body,card=self.send('请检查目录。')
        self.assertIsNotNone(card,body)
        old=self.r
        turn=self.f.m.one.states[self.s].current
        with patch.object(turn.job,'reply',wraps=turn.job.reply) as reply:
            (self.root/'release-card').touch()
            self.f.idle()
            self.assertFalse(turn.waiting())
            text,more=self.send('/wb 接回任务') if pickup else self.answer(card)
            self.assertIsNone(more,text)
            self.f.exchange(self.s,old,card=card)
            reply.assert_not_called()
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('error'))
        return text
    def test_native_result_retires_unanswered_card(self):
        text=self.end_during_approval('approval-result',False)
        self.assertEqual(text.count('synthetic-done'),1,text)
        self.assertFalse(self.rows('interrupt'))
    def test_native_eof_retires_unanswered_card(self):
        text=self.end_during_approval('approval-eof',True)
        self.assertIn('退出',text)
        self.assertNotIn('synthetic-done',text)
    def test_result_arrives_while_desktop_submits_approval(self):
        self.fixture('approval-result')
        _,card=self.send('请检查目录。')
        turn=self.f.m.one.states[self.s].current
        waiting=turn.waiting
        def concurrent_result():
            live=waiting()
            if live:
                # Hold the desktop receipt at the point where it has matched
                # the card, then let the real reader process the CLI result.
                (self.root/'release-card').touch()
                deadline=time.monotonic()+4
                while True:
                    with turn.job.guard:
                        if 'permit-1' in turn.job.withdrawn:break
                    if time.monotonic()>deadline:self.fail('CLI result did not retire the request')
                    time.sleep(.01)
            return live
        with patch.object(turn,'waiting',concurrent_result), patch.object(turn.job,'reply') as reply:
            text,more=self.answer(card,'仅允许本次')
            reply.assert_not_called()
        self.assertIsNone(more,text)
        self.assertEqual(text.count('synthetic-done'),1,text)
        self.assertFalse(turn.cancel.is_set())
        self.assertFalse(self.rows('interrupt'))
    def test_refusal(self):
        self.fixture('twice')
        _,card=self.send('请执行当前项目测试。')
        self.assertEqual([o['label'] for o in http.question(card)['options']],
                         ['拒绝','仅允许本次','拒绝并反馈','停止本轮'])
        body,fresh=self.answer(card,'拒绝')
        self.assertNotIn('已通知 Claude Code',body)
        self.assertIsNotNone(fresh,body)
        self.assertNotEqual(fresh['id'],card['id'])
        self.answer(card)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.f.m.one.states[self.s].current.refused)
        self.assertEqual(self.answer(fresh)[0].count('synthetic-done'),1)
        denied,allowed=[r['answer']['response'] for r in self.rows('response')]
        self.assertEqual((denied['behavior'],denied['toolUseID'],denied['interrupt']),('deny','use-1',False))
        self.assertEqual((allowed['behavior'],allowed['toolUseID']),('allow','use-2'))
        self.assertEqual(len(self.rows('user')),1)
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual([r['name'] for r in self.rows('fixture-ok')],['Bash'])
        result=self.f.m.one.states[self.s].receipt
        self.assertEqual((result['status'],result['completed'],result['errors']),('complete',1,1))
    def test_cancel_approval_keeps_receiving(self):
        self.fixture('bash')
        _,q=self.send('请查看工作目录。')
        old=self.r
        text,card=self.send('/wb 取消当前审批')
        self.assertIsNone(card)
        self.assertEqual(text.count('synthetic-done'),1)
        self.f.exchange(self.s,old,card=q)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('interrupt'))
        reply,=self.rows('response')
        self.assertIs(reply['answer']['response']['interrupt'],False)
    def test_no_card_support_does_not_grant_or_stop(self):
        self.fixture('bash')
        text,card=self.f.exchange(self.s,http.rid(),text='请查看工作目录。',tools=False)
        self.assertIsNone(card)
        self.assertEqual(text.count('synthetic-done'),1)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('interrupt'))
        response,=self.rows('response')
        answer=response['answer']
        self.assertEqual(answer['subtype'],'error')
        self.assertIn('交互通道',answer['error'])
        self.assertNotIn('response',answer)
    def explicit_stop(self,feedback):
        self.fixture('twice')
        _,card=self.send('请查看工作目录。')
        if feedback:_,card=self.answer(card,'拒绝并反馈')
        text,more=self.answer(card,'结束本轮' if feedback else '停止本轮')
        self.assertIsNone(more)
        self.assertNotIn('synthetic-done',text)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('result'))
        self.assertTrue(self.rows('interrupt'))
        self.assertFalse(self.f.m.one.states[self.s].receipt['ok'])
        self.assertFalse(self.rows('error'))
    def test_explicit_stop(self):
        self.explicit_stop(False)
    def test_stop_from_feedback_card(self):
        self.explicit_stop(True)
    def test_choice(self):
        self.fixture('question')
        _,card=self.send('请让我选择。')
        spec=http.question(card)
        self.assertEqual('Claude 提问',spec['header'])
        self.assertEqual([o['label'] for o in spec['options']],['中文 — 第一项','英语 — 第二项','取消回答'])
        msg,q=self.answer(card,spec['options'][0]['label'])
        self.assertFalse(q,msg)
        self.assertIn('synthetic-done',msg)
        self.assertEqual([v['name'] for v in self.rows('fixture-ok')],['AskUserQuestion'])
    def test_failures_are_sent_once_after_the_last_card(self):
        self.fixture('failed-then-cards')
        for stream in (True,False):
            with self.subTest(stream=stream):
                text,first=self.send('请让我选择。',stream)
                self.assertIsNotNone(first,text)
                self.assertNotIn('未完成',self.f.last_wire.decode())
                progress,_=self.f.exchange(self.s,http.rid(),text='/wb 任务进度')
                self.assertEqual(progress.count('未完成'),2,progress)
                text,second=self.f.exchange(self.s,self.r,card=first,choice='中文',stream=stream)
                self.assertIsNotNone(second,text)
                self.assertNotEqual(first['id'],second['id'])
                self.assertNotIn('未完成',self.f.last_wire.decode())
                answer,card=self.f.exchange(self.s,self.r,card=second,choice='中文',stream=stream)
                self.assertIsNone(card)
                self.assertEqual(answer.count('synthetic-done'),1)
                self.assertEqual(answer.count('未完成'),2,answer)
                self.assertLess(answer.index('synthetic-done'),answer.index('工具 #1'))
                self.assertLess(answer.index('工具 #1'),answer.index('工具 #2'))
                self.assertEqual(self.f.exchange(self.s,self.r,card=second,choice='中文',stream=stream),('',None))
                details,_=self.send('/wb 工具详情')
                self.assertIn('工具完成 2 / 4 · 错误 2',details)
        self.assertEqual(len(self.rows('response')),4)
        self.assertFalse(self.rows('interrupt'))

    def test_question_cancel_keeps_native_result_and_separates_display_counts(self):
        self.fixture('question')
        _,card=self.send('请让我选择。')
        text,more=self.answer(card,'取消回答')
        self.assertIsNone(more)
        self.assertEqual(text.count('synthetic-done'),1)
        self.assertNotIn('未完成',text)
        self.assertFalse(self.rows('interrupt'))
        self.assertEqual(self.rows('response')[0]['answer']['response'],
                         dict(behavior='deny',toolUseID='use-1',interrupt=False,
                              message='未收到完整回答，本次提问未提交答案。'))
        receipt=self.f.m.one.states[self.s].receipt
        self.assertEqual((receipt['ok'],receipt['completed'],receipt['errors']),(True,0,1))
        for cmd in ('工具详情','任务进度','桥接状态'):
            view,_=self.send('/wb '+cmd)
            self.assertIn('用户已取消 1',view)
            self.assertNotIn('错误 1',view)
            self.assertNotIn('未完成',view)
            if cmd=='工具详情':self.assertIn('AskUserQuestion · 共 1 题 · 用户已取消',view)
        _,fresh=self.send('请再次选择。')
        self.assertIn('synthetic-done',self.answer(fresh,'中文')[0])
        self.assertNotIn('用户已取消',self.send('/wb 工具详情')[0])
    def test_unmodified_user_text(self):
        self.fixture('echo')
        for msg in ('测试并修复 tests/test_math.py','继续修复','终端 ls','验证 编辑','修复进度','git status','Maven 执行全部单测','帮我定位这个项目里出错的模块'):
            body,card=self.send(msg)
            self.assertFalse(card)
            self.assertIn('synthetic-done',body)
            self.assertEqual(self.rows('user')[-1]['prompt'],msg)
        self.assertFalse(self.rows('fixture-ok'))
    def test_edit(self):
        self.fixture('edit')
        body,card=self.send('修改代码')
        self.assertIn('before',body)
        self.assertIn('after',body)
        self.assertEqual(http.question(card)['header'],'修改审批')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(card)[0])
        self.assertEqual(self.rows('fixture-ok')[0]['name'],'Edit')
        self.assertFalse((self.f.repo/'sample.txt').exists())

class FormExchange(unittest.TestCase):
    """A whole native questionnaire crosses the desktop boundary only once."""
    setUp=Exchange.setUp
    send=Exchange.send
    answer=Exchange.answer
    fixture=Exchange.fixture
    rows=Exchange.rows

    def show(self,mode='form-group',stream=True):
        self.fixture(mode)
        text,card=self.send('请选择检查范围。',stream=stream)
        self.assertIsNotNone(card,text)
        self.assertEqual(card['function']['name'],'AskUserQuestion')
        specs=json.loads(card['function']['arguments'])['questions']
        count={'form-multi':1,'form-pair':2,'form-trio':3}.get(mode,4)
        if stream:
            frames=[json.loads(row[6:])['choices'][0]['delta'] for row in self.f.last_wire.splitlines()
                    if row.startswith(b'data: {')]
            info=''.join(d.get('reasoning_content','') for d in frames)
            self.assertTrue(all(not (d.get('tool_calls') or d.get('content'))
                                for d in frames if d.get('reasoning_content')))
            self.assertLess(max((i for i,d in enumerate(frames) if d.get('reasoning_content')),default=-1),
                            next(i for i,d in enumerate(frames) if d.get('tool_calls')))
            for marker in ('选项预览','参数 #','工具 #','/wb 回答','跳过任一题'):
                self.assertNotIn(marker,text)
        else:
            info=text
        # Only a preview is left for the expandable section, which WorkBuddy
        # can display twice. The guidance is on the card.
        self.assertEqual(info.count('选项预览'),int(count>1))
        self.assertNotIn('工具 #',info)
        prompt=specs[0]['question']
        if count>1:
            self.assertIn('仅提交已答题，全部跳过将取消回答',prompt)
            self.assertNotIn('/wb 回答',prompt)
        else:
            self.assertIn('/wb 回答',prompt)
        self.assertEqual([q['multiSelect'] for q in specs],[True,False,True,False][:count])
        self.assertEqual([o['label'] for o in specs[0]['options']],[lang+' — 检查 '+lang for lang in ('Python','Java','Go','Rust')])
        for spec in specs:
            for option in spec['options']:
                self.assertEqual(set(option),{'label','description'})
        self.assertFalse(self.rows('response'))
        values=['Rust, Python, Go','详情','日志, 补充 A → B, C','仅允许本次']
        lines=[' · '+q['question']+' → '+value for q,value in zip(specs,values)]
        return card,lines

    def submit(self,card,lines,stream=True):
        return self.f.exchange(self.s,self.r,card=card,form_result='\n'.join(lines),stream=stream)

    def pickup_invalid(self,card,lines):
        msg,other=self.submit(card,lines)
        self.assertIsNone(other)
        self.assertIn('/wb 接回任务',msg)
        self.assertFalse(self.rows('response'))
        return self.send('/wb 接回任务')

    def completed(self,result,allowed=True):
        body,more=result
        self.assertIsNone(more,body)
        self.assertEqual(body.count('synthetic-done'),1,body)
        self.assertEqual(len(self.rows('user')),1)
        self.assertFalse(self.rows('interrupt'))
        self.assertFalse(self.rows('error'))
        response,=self.rows('response')
        reply=response['answer']['response']
        self.assertEqual(reply['toolUseID'],'use-1')
        self.assertNotIn('updatedPermissions',reply)
        if allowed:
            self.assertEqual(reply['behavior'],'allow')
            self.assertEqual([v['name'] for v in self.rows('fixture-ok')],['AskUserQuestion'])
        else:
            self.assertEqual(reply['behavior'],'deny')
            self.assertIs(reply['interrupt'],False)
            self.assertNotIn('updatedInput',reply)
            self.assertFalse(self.rows('fixture-ok'))

    def test_one_multiselect_one_receipt(self):
        card,lines=self.show('form-multi')
        self.completed(self.submit(card,lines))

    def test_incomplete_callback_restores_only_matching_rows_until_explicit_submit(self):
        card,lines=self.show()
        _,updated=self.pickup_invalid(card,[lines[0],lines[2]])
        self.assertNotEqual(card['id'],updated['id'])
        draft=self.f.m.one.states[self.s].current.draft
        text=self.send('/wb 答题草稿')[0]
        self.assertIn('已暂存 2 / 4',text)
        self.assertIn('Rust, Python, Go',text)
        self.assertIn('日志, 补充 A → B, C',text)
        self.assertIsNone(draft.confirm)
        self.assertIn('3 / 4',self.send('/wb 暂存答案 '+draft.key+' 2 2')[0])
        before=self.send('/wb 暂存答案 '+draft.key+' 4 文字 仅允许本次')[0]
        code=draft.confirm
        self.assertIn('提交答案 '+code,before)
        self.assertIn('3 / 4',self.send('/wb 清除答案 '+draft.key+' 2')[0])
        self.send('/wb 暂存答案 '+draft.key+' 2 2')
        self.assertIn('失效',self.send('/wb 提交答案 '+code)[0])
        self.assertFalse(self.rows('response'))
        command='/wb 提交答案 '+draft.confirm
        self.completed(self.send(command))
        self.assertIn('没有可编辑',self.send(command)[0])
        self.assertEqual(len(self.rows('response')),1)

    def test_draft_does_not_override_native_form_or_a_later_approval(self):
        card,lines=self.show('form-approval')
        original_request=self.r
        draft=self.f.m.one.states[self.s].current.draft
        for entry in ('1 2,3','2 1','3 文字 测试','4 1'):
            self.send('/wb 暂存答案 '+draft.key+' '+entry)
        key=draft.confirm
        self.assertTrue(key)
        self.r=original_request
        _,approval=self.submit(card,lines)
        self.assertEqual(http.question(approval)['header'],'命令审批')
        self.assertIn('没有可编辑',self.send('/wb 提交答案 '+key)[0])
        self.assertEqual(len(self.rows('response')),1)
        self.r=original_request
        self.assertIn('synthetic-done',self.answer(approval,'拒绝')[0])
        self.assertEqual([v['name'] for v in self.rows('fixture-ok')],['AskUserQuestion'])

    def test_reissued_form_updates_recovered_answers_and_requires_a_fresh_review(self):
        card,lines=self.show('form-pair')
        rid=self.r
        _,card=self.pickup_invalid(card,[lines[0].replace('Rust, Python, Go','Java')])
        _,card=self.pickup_invalid(card,[lines[1]])
        rid=self.r
        draft=self.f.m.one.states[self.s].current.draft
        self.assertIn('已填 · Java',self.send('/wb 答题草稿')[0])
        code=draft.confirm
        self.assertTrue(code)
        self.r=rid
        _,card=self.pickup_invalid(card,[lines[0]])
        self.assertIsNotNone(card)
        self.assertIn('已失效',self.send('/wb 提交答案 '+code)[0])
        review=self.send('/wb 答题草稿')[0]
        self.assertIn('已填 · Rust, Python, Go',review)
        self.assertIn('已填 · 详情',review)
        self.assertFalse(self.rows('response'))
        self.completed(self.send('/wb 提交答案 '+draft.confirm))

    def test_partial_explicit_skip_never_submits_or_cancels_a_draft(self):
        card,lines=self.show('form-pair')
        _,card=self.pickup_invalid(card,[lines[0]])
        turn=self.f.m.one.states[self.s].current
        self.assertTrue(turn.draft.answers)
        _,card=self.pickup_invalid(card,[lines[1].removesuffix('详情')+'skip'])
        self.completed(self.submit(card,lines))
        self.assertIsNone(turn.draft)
        self.assertIn('没有可编辑',self.send('/wb 答题草稿')[0])

    def test_mixed_form_preserves_original_keys_and_preview(self):
        for mode in ('form-pair','form-trio','form-group'):
            with self.subTest(mode=mode):
                card,lines=self.show(mode,stream=False)
                lines.reverse()
                result=self.submit(card,lines,stream=False)
                self.assertEqual(self.submit(card,lines,stream=False),('',None))
                self.completed(result)

    def test_answer_matching_an_approval_label_cannot_approve_next_tool(self):
        card,lines=self.show('form-approval')
        text,prompt=self.submit(card,lines)
        self.assertIsNotNone(prompt,text)
        self.assertEqual(http.question(prompt)['header'],'命令审批')
        self.assertNotEqual(card['id'],prompt['id'])
        self.submit(card,lines)
        self.assertEqual(len(self.rows('response')),1)
        self.assertIn('synthetic-done',self.answer(prompt,'拒绝')[0])
        self.assertEqual([v['name'] for v in self.rows('fixture-ok')],['AskUserQuestion'])
        self.assertFalse(self.rows('interrupt'))

    def test_skipped_or_cancelled_form_does_not_submit_partial_answers(self):
        for kind in ('skip','cancel'):
            with self.subTest(kind=kind):
                card,lines=self.show()
                if kind=='cancel':lines=['User declined to answer questions']
                else:
                    specs=json.loads(card['function']['arguments'])['questions']
                    lines=[' · '+q['question']+' → skip' for q in specs]
                result=self.submit(card,lines)
                self.assertNotIn('已通知 Claude Code',result[0])
                self.assertIn('未提交答案',self.rows('denied')[-1]['reason'])
                self.completed(result,allowed=False)
                self.assertIn('用户已取消 1',self.send('/wb 工具详情')[0])

    def test_desktop_skip_all_returns_one_cancellation_without_any_answers(self):
        card,_=self.show('form-pair')
        first,last=json.loads(card['function']['arguments'])['questions']
        reply=['The user chose not to answer these questions.',
               'Continue the current task using the information already available.',
               '', 'Questions skipped:', '- "'+first['question']+'"', '  (No answer provided)',
               '- "'+last['question']+'"', '  (No answer provided)']
        self.completed(self.submit(card,reply),allowed=False)
        details,_=self.send('/wb 工具详情')
        self.assertIn('用户已取消 1 · 错误 0',details)

    def test_bad_callback_keeps_same_question_open_under_a_fresh_id(self):
        for kind in ('missing','duplicate','empty','changed','garbled'):
            with self.subTest(kind=kind):
                card,lines=self.show()
                original=lines.copy()
                if kind=='missing':lines.pop(1)
                elif kind=='duplicate':lines[1]=lines[0]
                elif kind=='empty':lines[1]=lines[1].removesuffix('详情')
                elif kind=='garbled':lines=['unexpected protocol data']
                else:
                    args=json.loads(card['function']['arguments'])
                    args['questions'][-1]['options'][0]['label']='已替换'
                    card['function']['arguments']=json.dumps(args,ensure_ascii=False)
                msg,fresh=self.pickup_invalid(card,lines)
                self.assertNotEqual(fresh['id'],card['id'])
                self.assertNotIn('已替换',fresh['function']['arguments'])
                self.assertIsNone(self.submit(card,lines)[1])
                self.submit(card,original)
                self.assertFalse(self.rows('response'))
                self.assertFalse(self.rows('interrupt'))
                self.completed(self.submit(fresh,original))

    def test_cancel_command_discards_form_without_stopping_conversation(self):
        card,lines=self.show()
        old=self.r
        self.completed(self.send('/wb 取消当前审批'),allowed=False)
        self.assertIn('用户已取消 1',self.send('/wb 任务进度')[0])
        self.f.exchange(self.s,old,card=card,form_result='\n'.join(lines))
        self.assertEqual(len(self.rows('response')),1)
        self.assertFalse(self.rows('fixture-ok'))

    def test_reload_waits_for_form_answer_after_hours(self):
        card,lines=self.show()
        turn=self.f.m.one.states[self.s].current
        self.f.advance(7200)
        self.f.stage(ENGINE)
        self.assertFalse(self.f.m.scan(),'reload discarded the open form')
        self.assertTrue(turn.waiting())
        self.assertFalse(self.rows('response'))
        self.completed(self.submit(card,lines))
        self.f.reload()
        self.assertNotIn('synthetic-done',self.send('/wb 接回任务')[0])
        self.assertEqual(len(self.rows('response')),1)

    def recover_with_card_channel(self,withdrawn):
        card,_=self.show('form-withdraw' if withdrawn else 'form-approval')
        turn=self.f.m.one.states[self.s].current
        command='/wb 接回任务' if withdrawn else '/wb 取消当前审批'
        if withdrawn:
            (self.root/'release-card').touch()
            deadline=time.monotonic()+4
            while not (turn.waiting() and turn.pending is not turn.shown_tool):
                if time.monotonic()>deadline:self.fail('missing follow-up permission')
                time.sleep(.015)
        pending=turn.pending
        text,more=self.f.exchange(self.s,http.rid(),text=command,tools=False)
        self.assertIsNone(more,text)
        self.assertIn('审批通道',text)
        self.assertIs(turn.pending,pending)
        self.assertEqual(turn.shown_tool['id'],card['id'])
        self.assertFalse(self.rows('response'))
        text,approval=self.send(command)
        self.assertIsNotNone(approval,text)
        self.assertEqual(http.question(approval)['header'],'命令审批')
        self.assertNotEqual(approval['id'],card['id'])
        self.assertIn('synthetic-done',self.answer(approval,'拒绝')[0])
        replies=[row['answer']['response'] for row in self.rows('response')]
        self.assertEqual([r['toolUseID'] for r in replies],['use-2'] if withdrawn else ['use-1','use-2'])
        for reply in replies:
            self.assertEqual(reply['behavior'],'deny')
            self.assertIs(reply['interrupt'],False)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertFalse(self.rows('interrupt'))

    def test_cancel_without_card_channel_leaves_form_pending(self):
        self.recover_with_card_channel(False)

    def test_pickup_without_card_channel_leaves_next_approval_pending(self):
        self.recover_with_card_channel(True)

if __name__=='__main__':unittest.main(verbosity=2)
