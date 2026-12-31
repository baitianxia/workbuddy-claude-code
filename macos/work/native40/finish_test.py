"""Result and replay boundaries, with a private stream-json peer and ledger."""
import json
import unittest
from types import SimpleNamespace

import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'native32'))
import flow_test as f

class Finish(unittest.TestCase):
    setUp=f.Exchange.setUp
    send=f.Exchange.send
    answer=f.Exchange.answer
    rows=f.Exchange.rows

    def scenario(self,body):
        f.Exchange.fixture(self,'finish')
        path=self.root/'fixture.py'
        src=path.read_text()
        start=src.index("    if mode=='cancel':")
        path.write_text(src[:start]+body+"\n"+src[src.index("sid=option('--resume')",start):])
        return self.send('运行 echo fixture')

    def test_final_result_closes_without_auto_continue(self):
        text,q=self.scenario("""    finish('I will check this.')
    item=receive()
    record('unexpected',kind_received=item.get('type'))""")
        self.assertIsNone(q,text)
        self.assertIn('I will check this.',text)
        self.assertFalse(self.rows('unexpected'))
        self.assertFalse(self.rows('interrupt'))
        self.assertTrue(self.f.m.one.states[self.s].receipt['ok'])

    def test_repeated_requests_remain_ordinary_independent_approvals(self):
        text,q=self.scenario("""    for n in range(1,27):
        call('Bash',dict(command='echo fixture'),n)
    finish('peer done')""")
        seen=set()
        for n in range(1,27):
            self.assertIsNotNone(q,text)
            self.assertNotIn(q['id'],seen)
            seen.add(q['id'])
            text,q=self.answer(q,'拒绝' if n%2 else '仅允许本次')
        self.assertIsNone(q,text)
        self.assertIn('peer done',text)
        self.assertEqual(len(self.rows('fixture-ok')),13)
        self.assertEqual(len(self.rows('denied')),13)
        self.assertEqual(len(self.rows('user')),1)
        self.assertFalse(self.rows('interrupt'))

    def test_explicit_stop(self):
        text,q=self.scenario("""    call('Bash',dict(command='echo fixture'),1)
    finish('unexpected')""")
        text,q=self.answer(q,'停止本轮')
        self.assertIsNone(q,text)
        self.assertNotIn('unexpected',text)
        self.assertFalse(self.rows('fixture-ok'))
        self.assertEqual(len(self.rows('interrupt')),1)

    def test_cli_error_subtype_and_original_reason(self):
        text,q=self.scenario("""    send('result',subtype='error_during_execution',session_id=sid,is_error=True,
         result='Provider quota exceeded',errors=['429 rate limit','api_key=example-secret-value'])""")
        self.assertIsNone(q,text)
        self.assertIn('Provider quota exceeded',text)
        self.assertIn('429 rate limit',text)
        self.assertIn('error_during_execution',text)
        self.assertIn('api_key=example-secret-value',text)
        r=self.f.m.one.states[self.s].receipt
        self.assertEqual(r['status'],'failed')
        self.assertNotIn('quota',str(r))
        self.assertFalse(self.rows('interrupt'))

    def test_stop_and_replay_after_legacy_ledger_is_full(self):
        m=self.f.mod
        self.send('/wb 桥接状态')
        st=self.f.m.one.states[self.s]
        first=('old','user','')
        ids=[m.digest(json.dumps(first,separators=(',',':')))]+[m.digest(str(i)) for i in range(4095)]
        st.seen=m._Consumed(st.seen.store,st,ids)
        st.current=m.Turn(self.f.m.one,st,'turn','fixture',True)
        st.current.desktop_proof=True
        st.current.thread=SimpleNamespace(is_alive=lambda:True)
        try:
            from unittest.mock import patch
            with patch.object(m,'_real_desktop',return_value=True):
                self.f.m.one.stop_message(self.s,'new-stop',None,st)
            self.assertTrue(st.current.cancel.is_set())
        finally:st.current=None
        self.f.restart()
        f.Exchange.fixture(self,'echo')
        text,q=self.send('ordinary text')
        self.assertIsNone(q,text)
        self.assertIn('synthetic-done',text)
        st=self.f.m.one.states[self.s]
        self.assertIn(first,st.seen)
        self.assertIn(('new-stop','user',''),st.seen)
        self.assertGreater(len(st.seen),4096)
        self.assertEqual(len(st.seen.pages),2)
        page=st.base/('consumed-'+st.seen.pages[0]+'.json')
        page.write_bytes(b'[]')
        with self.assertRaises(self.f.mod.Blocked):
            st.seen.store.state(self.f.m.one,self.s,st.meta)

if __name__=='__main__':unittest.main(verbosity=2)
