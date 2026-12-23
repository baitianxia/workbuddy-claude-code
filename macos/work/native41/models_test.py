"""Task-level model choices, real local CLI /context and simulated Ollama metadata."""
import sys,json,unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

D=Path(__file__).resolve().parent
sys.path.insert(0,str((D/'suite'/'work' if (D/'suite'/'work').is_dir() else D.parent)/'native32'))
import flow_test as flow
from flow_test import http
SMALL='qwen2.5:7b'
BASE='qwen2.5:14b'

class Models(unittest.TestCase):
    send=flow.Exchange.send
    answer=flow.Exchange.answer
    fixture=flow.Exchange.fixture
    rows=flow.Exchange.rows
    def setUp(self):
        flow.Exchange.setUp(self)
        self.requests=[]
        self.override={}
        self.bind()
    def bind(self):
        self.m=self.f.m.current
        self.b=self.f.m.one
        def metadata(port,path,data=None):
            self.assertEqual(port,1)
            self.requests.append((path,data))
            if path=='/api/status':return self.override.get('status',{'cloud':{'disabled':True}})
            self.assertEqual(path,'/api/show')
            self.assertIn(data['model'],(SMALL,BASE))
            return self.override.get('info',dict(capabilities=['completion','tools'],model_info={'general.architecture':'qwen2'}))
        self.m.api=metadata
        self.m.local_weights=lambda name:123
    def state(self):return self.b.states[self.s]
    def current(self):return self.m._model41(self.state(),self.b)
    def switch(self):
        text,q=self.send('/model 7b')
        self.assertIsNotNone(q,text)
        self.assertIn(SMALL,self.answer(q)[0])
        self.assertEqual(self.current(),SMALL)
    def test_list_card_and_dedup(self):
        _,q=self.send('切换模型')
        rows=http.question(q)['options']
        self.assertEqual([row['label'] for row in rows],['拒绝','14B','7B'])
        self.assertIn(SMALL,self.answer(q,'7B')[0])
        self.assertEqual(self.current(),SMALL)
        self.answer(q,'7B')
        self.assertEqual(len(self.requests),2)
        self.assertEqual(self.b.model,BASE)
        self.assertIn(SMALL,self.send('模型状态')[0])
        self.assertIn(SMALL,self.send('桥接状态')[0])
    def test_deny(self):
        for cmd in ('/model','切换模型 7b'):
            _,q=self.send(cmd)
            self.answer(q,'拒绝')
            self.assertEqual(self.current(),BASE)
            self.assertFalse(self.requests)
    def test_old_card_cannot_switch(self):
        _,old=self.send('切换模型')
        self.answer(old,'拒绝')
        _,fresh=self.send('切换模型')
        self.assertNotEqual(old['id'],fresh['id'])
        self.assertEqual(http.question(old),http.question(fresh))
        self.answer(old,'7B')
        self.assertTrue(self.state().current.waiting())
        self.assertEqual(self.current(),BASE)
        self.answer(fresh,'7B·AB12CD')
        self.assertEqual(self.current(),BASE)
        self.assertFalse(self.requests)
    def test_real_cli_resume_and_restore(self):
        self.assertIn(BASE,self.send('/context')[0])
        session=self.state().session
        self.assertTrue(session)
        self.switch()
        self.assertIn(SMALL,self.send('/context')[0])
        self.assertEqual(session,self.state().session)
        self.f.restart()
        self.bind()
        self.assertIn(SMALL,self.send('模型状态')[0])
        self.assertEqual(self.current(),SMALL)
        self.assertEqual(session,self.state().session)
        _,q=self.send('切换模型 默认')
        self.answer(q)
        self.assertEqual(self.current(),BASE)
        self.assertIn(BASE,self.send('/context')[0])
        self.assertEqual(session,self.state().session)
    def test_task_isolation(self):
        self.switch()
        other=http.task_id()
        self.f.task(other)
        status,_=self.f.exchange(other,http.rid(),text='模型状态')
        self.assertIn(BASE,status)
        self.assertEqual(self.m._model41(self.b.states[other],self.b),BASE)
        self.assertEqual(self.current(),SMALL)
    def test_cloud_disabled_required(self):
        self.override['status']={'cloud':{'disabled':False}}
        msg,_=self.answer(self.send('切换模型 7b')[1])
        self.assertIn('云功能',msg)
        self.assertEqual(self.current(),BASE)
        self.assertEqual(len(self.requests),1)
    def test_no_remote_or_invalid_info(self):
        for info in ({},{'remote_model':'other'},{'remote_host':'remote'},{'model_info':{'name':'qwen2'},'capabilities':['completion']}):
            self.override['info']=info
            self.answer(self.send('切换模型 7b')[1])
            self.assertEqual(self.current(),BASE)
    def test_removed_weights(self):
        with patch.object(self.m,'local_weights',side_effect=FileNotFoundError):
            self.assertIn('不下载',self.answer(self.send('切换模型 7b')[1])[0])
        self.assertEqual(self.current(),BASE)
        self.assertFalse(self.requests)
    def test_unavailable_after_switch(self):
        self.switch()
        with patch.object(self.m,'local_weights',side_effect=RuntimeError):
            self.assertIn('不下载',self.send('/context')[0])
        self.assertEqual(self.current(),SMALL)
        self.assertIsNone(self.state().session)
    def test_invalid_model(self):
        for cmd in ('切换模型 cloud','/model 7b --extra','/model /other','/model 7b\nother'):
            text,q=self.send(cmd)
            self.assertIsNone(q,text)
            self.assertEqual(self.current(),BASE)
        self.assertFalse(self.requests)
    def test_unsupported_effort(self):
        for command in ('/effort','/effort high','推理强度 低','思考强度'):
            msg,q=self.send(command)
            self.assertIsNone(q)
            self.assertIn('不支持',msg)
        self.assertFalse(self.requests)
    def test_approval_required(self):
        msg,q=self.f.exchange(self.s,http.rid(),text='切换模型 7b',tools=False)
        self.assertIsNone(q)
        self.assertIn('选择卡',msg)
        self.assertFalse(self.requests)
    def test_no_implicit_model(self):
        self.switch()
        self.fixture('bad-model')
        msg,_=self.send('测试')
        self.assertIn('不一致',msg)
        self.assertEqual(self.current(),SMALL)
    def test_bad_usage_and_message(self):
        job=SimpleNamespace(model41=SMALL,session='session',st=self.state(),label='task',b=self.b)
        for e in (dict(type='result',subtype='success',modelUsage={BASE:{}}),dict(type='assistant',message=dict(model=BASE)),
                  dict(type='stream_event',event=dict(type='message_start',message=dict(model=BASE)))):
            with self.assertRaises(self.m.Blocked):self.m._model41_event(job,e)
        self.m._model41_event(job,dict(type='assistant',message=dict(model=BASE),isReplay=True))
        self.m._model41_event(job,dict(type='assistant',message=dict(model=SMALL)))
        self.m._model41_event(job,dict(type='result',subtype='success',modelUsage={SMALL:{}}))
        self.assertEqual(self.state().last_model41,('session',SMALL))
    def test_invalid_ledger(self):
        path=self.state().base/'ledger.json'
        self.f.m.close()
        data=json.loads(path.read_bytes())
        data['model41']='unexpected'
        path.write_text(json.dumps(data))
        self.f.start()
        self.bind()
        self.assertIn('不完整',self.send('模型状态')[0])
        self.assertFalse(self.requests)
    def test_readonly_remains(self):
        self.answer(self.send('选择模式')[1],'只读')
        self.send('计划模式')
        self.switch()
        self.assertEqual(self.state().mode,'只读')
        self.assertTrue(self.state().planning)
        self.assertNotIn('Bash',self.m._allowed(self.state()))
        self.assertFalse(self.state().extensions)
    def test_noop(self):
        self.assertIn('无需',self.send('/model qwen2.5:14b')[0])
        self.assertIn('无需',self.answer(self.send('模型')[1],'14B')[0])
        self.assertFalse(self.requests)
    def test_user_not_model_switch(self):
        self.assertIsNone(self.m.model41_action(None,'模型好不好？'))
        self.assertIsNone(self.m.model41_action(None,'请切换模型 7B'))
        self.assertIsNone(self.m.model41_action(None,'/modelize'))
        self.assertFalse(self.requests)

if __name__=='__main__':unittest.main(verbosity=2)
