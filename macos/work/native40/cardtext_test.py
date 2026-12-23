"""In-memory desktop callbacks and synthetic native requests. No desktop or tool execution."""
import copy, json, runpy, sys, unittest
from pathlib import Path
from types import SimpleNamespace
D=Path(__file__).resolve().parent
sys.path.insert(0,str(D))
import steering_test as harness
from steering_test import http
m=SimpleNamespace(**runpy.run_path(str(harness.flow.ENGINE)))

class CardText(unittest.TestCase):
    def setUp(self):
        self.bind('Claude 提问','answer',[('1 · 中文','中文'),('2 · 英语','英语')])
    def bind(self,title,kind,options):
        self.turn=SimpleNamespace(reply_kind=kind,pending=m.card(title,'当前选项 → 请选择？',options))
        self.prompt=http.question(self.turn.pending)['question']
        self.prefix=' · '+self.prompt+' → '
    def pair(self,value='自选答案',structured=False):
        call=copy.deepcopy(self.turn.pending)
        if structured:
            args=json.loads(call['function']['arguments'])
            args['answers']={self.prompt:value}
            call['function']['arguments']=args
        return dict(messages=[dict(role='assistant',tool_calls=[call]),
            dict(role='tool',tool_call_id=call['id'],content=self.prefix+value)])
    def choice(self,*a,**kw):
        return m._card_choice(self.turn,self.pair(*a,**kw))
    def answer(self,item,expected):
        self.assertIsInstance(item,m._Answer)
        self.assertEqual(item.text,expected)
    def denied(self,body):
        self.assertIsNone(m._card_choice(self.turn,body))
    def test_visible_only(self):
        self.answer(self.choice('另一个选项'),'另一个选项')
    def test_structured(self):
        self.answer(self.choice('新答案',True),'新答案')
    def test_structured_serialized(self):
        b=self.pair('冗长文字',True)
        f=b['messages'][0]['tool_calls'][0]['function']
        f['arguments']=json.dumps(f['arguments'],ensure_ascii=False)
        self.answer(m._card_choice(self.turn,b),'冗长文字')
    def test_freeform_delimiters(self):
        value='两项都做，先 A, B → C。\n保留空行\n\n再检查 👋'
        self.answer(self.choice(value),value)
    def test_regular_buttons(self):
        for structured in (True,False):
            self.assertEqual(self.choice('1 · 中文',structured),'1 · 中文')
    def test_skip_and_cancel(self):
        for value in ('skip','SKIP','skip_question','skip_interview','chat_about_this'):
            self.assertIsNone(self.choice(value))
        for text in ('Permission denied by SDK','User declined to answer questions',
                     'The user chose not to answer these questions.',''):
            b=self.pair()
            b['messages'][-1]['content']=text
            self.denied(b)
    def test_conflicting_answer(self):
        b=self.pair(structured=True)
        b['messages'][-1]['content']=self.prefix+'不同'
        self.denied(b)
    def test_extra_keys(self):
        for field,value in [('answers',{self.prompt:'自选答案','其他':'无'}),('answers',{self.prompt:['自选答案']}),
                            ('other',True),('answers',{}),('answers',None)]:
            b=self.pair(structured=True)
            b['messages'][0]['tool_calls'][0]['function']['arguments'][field]=value
            self.denied(b)
    def test_changed_result(self):
        for field,value in [('name','Edit'),('is_error',True),('role','user'),('tool_call_id','other'),
                            ('content',None),('content',self.prefix[1:]+'自选答案'),('content',' · 另一题 → 自选答案')]:
            b=self.pair()
            b['messages'][-1][field]=value
            self.denied(b)
    def test_changed_card(self):
        for field,value in [('question','替换'),('options',[]),('header','替换'),('multiSelect',True)]:
            b=self.pair(structured=True)
            b['messages'][0]['tool_calls'][0]['function']['arguments']['questions'][0][field]=value
            self.denied(b)
    def test_wrong_call(self):
        for change in ('sender','many','tool','type','id'):
            b=self.pair()
            prev=b['messages'][0]
            call=prev['tool_calls'][0]
            if change=='sender':prev['role']='user'
            elif change=='many':prev['tool_calls'].append(copy.deepcopy(call))
            elif change=='tool':call['function']['name']='Read'
            elif change=='type':call['type']='custom'
            else:call['id']=b['messages'][-1]['tool_call_id']='other'
            self.denied(b)
    def test_text_check(self):
        for value in ('',' ','\n','前缀\u202e',' 开头空格','结尾空格 ','\0','行\n · 第二题 → 其他',
                      '长'*2001,'<attachment>','<system-reminder>','<image_local_path>'):
            self.assertIsNone(self.choice(value))
        self.answer(self.choice('长'*2000),'长'*2000)
    def test_no_text_on_administrative_card(self):
        self.bind('项目授权','',[('只读','读取'),('跟随 Claude Code','审批')])
        self.assertIsNone(self.choice('自选答案'))
        self.assertEqual(self.choice('只读'),'只读')
    def test_no_text_on_confirmation(self):
        self.bind('核对回答','',[('确认回答','提交'),('取消','取消')])
        self.assertIsNone(self.choice('同意'))
    def test_wrong_kind(self):
        for kind in ('feedback','other',''):
            self.turn.reply_kind=kind
            self.assertIsNone(self.choice())
    def test_direct_review_text(self):
        self.bind('命令审批','feedback',[(m.NO,'拒绝'),(m.YES,'同意'),(m._FEEDBACK,'反馈')])
        for text in ('yes','同意','允许','好','仅允许本次!','先分析，不运行命令'):
            self.answer(self.choice(text),text)
        for structured in (True,False):
            for label in (m.NO,m.YES,m._FEEDBACK):
                self.assertEqual(self.choice(label,structured),label)
            # The same answer must not cross over to an identical fresh card.
            previous=self.pair(m.YES,structured)
            old_id=self.turn.pending['id']
            self.bind('命令审批','feedback',[(m.NO,'拒绝'),(m.YES,'同意'),(m._FEEDBACK,'反馈')])
            self.assertNotEqual(old_id,self.turn.pending['id'])
            self.denied(previous)
    def test_preset_and_custom_feedback(self):
        self.bind('反馈意见','feedback',list(m._ADVICE.items()))
        self.assertEqual(self.choice('缩小改动'),'缩小改动')
        self.answer(self.choice(m.YES),m.YES)

class DesktopText(unittest.TestCase):
    setUp=harness.Interaction.setUp
    send=harness.Interaction.send
    answer=harness.Interaction.answer
    rows=harness.Interaction.rows
    fixture=harness.Interaction.fixture
    def test_direct_answer(self):
        self.fixture('question')
        _,q=self.send('选择语言')
        self.assertIn('synthetic-done',self.answer(q,'自选答案')[0])
        self.assertEqual([x['name'] for x in self.rows('fixture-ok')],['AskUserQuestion'])
    def test_direct_structured(self):
        self.fixture('question')
        _,q=self.send('选择语言')
        msg,_=self.f.exchange(self.s,self.r,card=q,choice='自选答案',structured=True)
        self.assertIn('synthetic-done',msg)
    def reject_as_feedback(self,text):
        self.fixture('twice')
        _,q=self.send('运行测试')
        msg,new=self.answer(q,text)
        self.assertIn('拒绝',msg)
        self.assertNotEqual(new['id'],q['id'])
        self.assertTrue(self.rows('denied')[0]['reason'].endswith(text))
        self.answer(q)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('拒绝',self.answer(new,'拒绝')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_direct_rejection(self):
        self.reject_as_feedback('允许')
    def test_wrong_label_one_character(self):
        self.reject_as_feedback('仅允许本回')
    def test_no_prefix_matching(self):
        self.reject_as_feedback('仅允许本次请勿执行')
    def test_feedback_card_text(self):
        self.fixture('twice')
        _,q=self.send('运行测试')
        _,follow=self.answer(q,'拒绝并反馈')
        value='保留已有代码。先解释失败原因。'
        _,fresh=self.f.exchange(self.s,self.r,card=follow,choice=value,structured=True)
        self.assertTrue(self.rows('denied')[0]['reason'].endswith(value))
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(fresh)[0])
        self.assertEqual([x['name'] for x in self.rows('fixture-ok')],['Bash'])
    def test_skip_is_not_answer(self):
        self.fixture('question')
        _,q=self.send('选择语言')
        self.assertIn('拒绝',self.answer(q,'skip')[0])
        self.assertFalse(self.rows('fixture-ok'))
    def test_stale_card_cannot_answer(self):
        self.fixture('question')
        _,q=self.send('选择语言')
        old=self.r
        self.send('取消审批')
        _,fresh=self.send('再次选择语言')
        self.f.exchange(self.s,old,card=q,choice='自选答案')
        self.assertFalse(self.rows('fixture-ok'))
        self.assertIn('synthetic-done',self.answer(fresh,'自选答案')[0])

if __name__=='__main__':unittest.main(verbosity=2)
