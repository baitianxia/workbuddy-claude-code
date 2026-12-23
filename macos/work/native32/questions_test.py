"""Native AskUserQuestion -> WorkBuddy card -> CLI updatedInput. No network or desktop."""
from pathlib import Path
from types import ModuleType
import copy
import json
import sys
import unittest

here=Path(__file__).resolve().parent
source=Path(sys.argv.pop(1)).resolve() if len(sys.argv)>1 and sys.argv[1].endswith('.command') else None
engine=source or here/'base.command'
m=ModuleType('question_engine')
m.__file__=str(engine)
exec(compile(engine.read_bytes(),str(engine),'exec'),m.__dict__)
if not source:
    exec(compile((here/'questions.py').read_bytes(),'questions.py','exec'),m.__dict__)

def group(count=2,multi=False,question='选择代码语言？'):
    return {'question':question,'header':'语言','multiSelect':multi,'options':[
        {'label':label,'description':'说明 '+label} for label in ['Python','Java','Go','Rust','C#'][:count]]}

def ask(turn,*questions,**extra):
    return m.native_question(turn,dict(questions=list(questions),**extra))


class Desktop:
    def __init__(self,*replies,structured=False,tampered=False):
        self.replies=list(replies)
        self.structured=structured
        self.tampered=tampered
        self.emitted=[]
        self.cards=[]
        self.refused=False
        self.can_ask=True

    def emit(self,text):
        self.emitted.append(text)

    def request(self,title,summary,options):
        assert self.can_ask and not self.refused
        assert 2<=len(options)<=4 and len(dict(options))==len(options)
        card=m.card(title,summary,options)
        spec=json.loads(card['function']['arguments'])['questions'][0]
        assert spec['multiSelect'] is False
        self.cards.append(spec)
        label=self.replies.pop(0)
        if type(label) is int:label=options[label][0]
        if label is None:return None
        if isinstance(label,Exception):raise label
        call=copy.deepcopy(card)
        if self.structured:
            args=json.loads(call['function']['arguments'])
            args['answers']={summary:label}
            call['function']['arguments']=args
        answer={'role':'tool','tool_call_id':card['id'],'content':' · '+summary+' → '+label}
        if self.tampered:answer['tool_call_id']='different_id'
        body={'messages':[{'role':'assistant','tool_calls':[call]},answer]}
        return m.chosen(card,body)


class Tests(unittest.TestCase):
    def test_origin(self):
        q=group()
        original=copy.deepcopy(q)
        turn=Desktop(1)
        self.assertEqual(ask(turn,q),{'questions':[original],'answers':{q['question']:'Java'}})
        self.assertEqual(original,q)
        self.assertIn('不授权',turn.cards[0]['question'])
        self.assertEqual(turn.cards[0]['header'],'Claude 提问')
    def test_structured(self):
        q=group()
        turn=Desktop(0,structured=True)
        self.assertEqual(ask(turn,q)['answers'][q['question']],'Python')
    def test_single_page3(self):
        q=group(3)
        self.assertEqual(ask(Desktop(2),q)['answers'][q['question']],'Go')
    def test_single_page4(self):
        q=group(4)
        self.assertEqual(ask(Desktop('下一页',1),q)['answers'][q['question']],'Rust')
    def test_previous(self):
        q=group(4)
        self.assertEqual(ask(Desktop('下一页','上一页',1),q)['answers'][q['question']],'Java')
    def test_group(self):
        items=[group(question='选择 '+str(i)) for i in range(4)]
        turn=Desktop(0,1,1,0)
        data=ask(turn,*items,metadata={'source':'choose'})
        self.assertEqual(data['metadata'],{'source':'choose'})
        self.assertEqual(list(data['answers'].values()),['Python','Java','Java','Python'])
        self.assertEqual(len(turn.cards),4)
    def test_multi(self):
        q=group(2,True)
        self.assertEqual(ask(Desktop(1,0,'核对选择','确认回答'),q)['answers'][q['question']],'Python, Java')
    def test_multi_navigation(self):
        q=group(4,True)
        turn=Desktop('下一页',0,1,'上一页',1,'核对选择','继续选择',0,'下一页',0,'核对选择','确认回答')
        self.assertEqual(ask(turn,q)['answers'][q['question']],'Python, Java, Rust')
        self.assertIn('已选编号 3、4',turn.cards[4]['question'])
    def test_multi_unselect(self):
        q=group(3,True)
        self.assertEqual(ask(Desktop(0,0,'下一页',0,'核对选择','确认回答'),q)['answers'][q['question']],'Go')
    def test_preview(self):
        turn=Desktop(0)
        q=group()
        preview='<img src=x>\n'+'\x60'*3+'html\ntext'
        q['options'][0]['preview']=preview
        result=ask(turn,q)
        self.assertEqual(result['annotations'][q['question']]['preview'],preview)
        self.assertEqual(len(turn.emitted),1)
        self.assertEqual(turn.emitted[0].count('\x60'*3),2)
        self.assertIn('text',turn.emitted[0])
    def test_summary_distinct(self):
        q=group()
        for i,opt in enumerate(q['options']):opt['label']='a'*32+str(i)
        turn=Desktop(1)
        self.assertEqual(ask(turn,q)['answers'][q['question']],'a'*32+'1')
        self.assertIn('a'*32+'1',turn.emitted[0])
    def test_control_label_collision(self):
        q=group(4)
        q['options'][0]['label']='下一页'
        self.assertEqual(ask(Desktop(0),q)['answers'][q['question']],'下一页')
    def test_abort_middle(self):
        self.assertIsNone(ask(Desktop(0,'取消回答'),group(),group(question='换一种语言？')))
    def test_abort_multi(self):
        self.assertIsNone(ask(Desktop(0,'核对选择','取消回答'),group(4,True)))
    def test_missing(self):
        self.assertIsNone(ask(Desktop(None),group()))
    def test_unknown(self):
        self.assertIsNone(ask(Desktop('不可选'),group()))
    def test_mismatched_call(self):
        self.assertIsNone(ask(Desktop(0,tampered=True),group()))
    def test_interrupt(self):
        with self.assertRaises(m.Cancelled):ask(Desktop(m.Cancelled()),group())
    def test_no_implicit(self):
        self.assertIsNone(ask(Desktop('确认回答'),group(2,True)))
    def test_refused(self):
        turn=Desktop()
        turn.refused=True
        self.assertIsNone(ask(turn,group()))
        self.assertFalse(turn.cards)
    def test_unavailable(self):
        turn=Desktop()
        turn.can_ask=False
        self.assertIsNone(ask(turn,group()))
        self.assertFalse(turn.cards)
    def test_card_count(self):
        turn=Desktop(*(['下一页','上一页']*16))
        self.assertIsNone(ask(turn,group(4)))
        self.assertEqual(len(turn.cards),32)
    def test_invalid_group(self):
        for questions in ([],[group() for _ in range(5)],[group(),group()],[group(),group(5,question='第二题')]):
            turn=Desktop()
            self.assertIsNone(ask(turn,*questions))
            self.assertFalse(turn.cards)
    def test_invalid_card(self):
        for q in (None,group(1),group(5),group(multi=1),group(question=''),group(question='__proto__'),
                  group(question='测试\u202e文本'),group(question='x'*1601),dict(group(),header=[]),dict(group(),answer='yes')):
            self.assertIsNone(ask(Desktop(),q))
    def test_invalid_options(self):
        for fields in ({'label':'Java'},{'label':'Ｊａｖａ'},{'label':''},{'label':'a, b'},
                       {'label':'abc\n'},{'preview':'a'*8193},{'description':None},{'url':'abc'}):
            q=group(multi=True)
            q['options'][0].update(fields)
            self.assertIsNone(ask(Desktop(),q))
    def test_premade_answers(self):
        for fields in ({'metadata':{'source':[]}}, {'answers':{'x':'Java'}}, {'annotations':{'x':{}}},
                       {'response':'yes'},{'answers':False}):
            self.assertIsNone(ask(Desktop(),group(),**fields))
    def test_empty_optional_fields(self):
        q=group()
        del q['multiSelect']
        self.assertEqual(ask(Desktop(0),q,answers={},annotations={})['answers'][q['question']],'Python')
    def test_total_size(self):
        questions=[group(4,question=str(i)) for i in range(2)]
        for q in questions:
            for o in q['options']:o['preview']='x'*8192
        self.assertIsNone(ask(Desktop(),*questions))

if __name__=='__main__':unittest.main()

