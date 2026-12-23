"""Synthetic Claude Code SDK events. No model, socket, credentials or project needed."""
from pathlib import Path
import runpy
import sys
import unittest
from types import SimpleNamespace

D = Path(__file__).resolve().parent
source = Path(sys.argv.pop(1)) if len(sys.argv) > 1 and sys.argv[1].endswith('.command') else D/'events.py'
NativeEvents = runpy.run_path(str(source))['NativeEvents']


class Presentation(unittest.TestCase):
    def setUp(self):
        self.out = []
        self.events = NativeEvents(SimpleNamespace(emit=self.out.append, check=lambda: None))

    def visible(self, text=''):
        tail = self.events.finish(text)
        if tail:
            self.out.append(tail)
        return ''.join(self.out)

    def feed(self, kind, **values):
        self.events.feed(dict(type=kind, **values))

    def stream(self, kind, parent=None, **values):
        self.feed('stream_event', event=dict(type=kind, **values), parent_tool_use_id=parent)

    def delta(self, text, i=0, parent=None):
        self.stream('content_block_delta', parent, index=i, delta=dict(type='text_delta', text=text))

    def start(self, mid='a'):
        self.stream('message_start', message=dict(id=mid))

    def text(self, words, mid='a'):
        self.feed('assistant', message=dict(id=mid, content=[dict(type='text',text=words)]))

    def use(self, name='Bash', tid='t1', parent=None):
        self.feed('assistant', parent_tool_use_id=parent,
                  message=dict(content=[dict(type='tool_use', id=tid, name=name, input={'arg':'hidden'})]))

    def result(self, body, error=False, tid='t1'):
        self.feed('user', message=dict(content=[dict(type='tool_result', tool_use_id=tid, content=body, is_error=error)]))

    def test_delta_streamed_immediately(self):
        self.delta('局部')
        self.assertEqual(self.out, ['局部'])
        self.delta('内容')
        self.text('局部内容')
        self.assertEqual(self.visible('局部内容'), '局部内容')

    def test_nonstreaming(self):
        self.text('你好')
        self.text('你好')
        self.assertEqual(self.visible('你好'), '你好')

    def test_final_only(self):
        self.feed('result', result='最终答案')
        self.assertEqual(self.out, [])
        self.assertEqual(self.visible('最终答案'), '最终答案')
        self.assertTrue(self.events.has_text)
        self.assertEqual(self.events.finish('最终答案'), '')
        self.delta('late')
        self.assertEqual(''.join(self.out), '最终答案')

    def test_repeated_delta_without_uuid(self):
        self.delta('哈')
        self.delta('哈')
        self.assertEqual(self.visible('哈哈'), '哈哈')

    def test_dedup_uuid(self):
        for _ in range(2):
            self.feed('stream_event', uuid='same',event=dict(type='content_block_delta', delta=dict(type='text_delta',text='A')))
        self.assertEqual(self.visible('A'), 'A')

    def test_partial(self):
        self.delta('工')
        self.text('工程')
        self.assertEqual(self.visible('工程师'), '工程师')

    def test_cumulative_blocks(self):
        self.start()
        self.stream('content_block_start', index=0, content_block=dict(type='text', text='a'))
        self.delta('b')
        self.text('ab')
        self.stream('content_block_start', index=1, content_block=dict(type='text', text=''))
        self.delta('c',1)
        self.text('abcd')
        self.assertEqual(self.visible('abcd'), 'abcd')

    def test_individual_blocks(self):
        self.start()
        self.stream('content_block_start', index=0, content_block=dict(type='text', text=''))
        self.delta('A')
        self.text('A')
        self.stream('content_block_start', index=1, content_block=dict(type='text', text=''))
        self.delta('B',1)
        self.text('BC')
        self.assertEqual(self.visible('ABC'), 'ABC')

    def test_multiple_messages(self):
        for mid in ('a','b'):
            self.start(mid)
            self.delta('同一句')
            self.text('同一句',mid)
        self.assertEqual(self.visible('同一句'), '同一句同一句')

    def test_metadata_not_streamed(self):
        self.feed('system', subtype='init', session_id='hidden',system_prompt='hidden')
        self.feed('user', message={'content':'hidden'})
        self.feed('assistant', isReplay=True, message={'content':'hidden'})
        self.feed('assistant', is_replay=True, message={'content':'hidden'})
        self.feed('assistant', message={'content':[{'type':'image','source':'hidden'}]})
        self.feed('control_response', response={'result':'hidden'})
        self.feed('control_request', request={'subtype':'other','input':'hidden'})
        self.assertEqual(self.visible(), '')
        self.assertFalse(self.events.has_text)

    def test_thinking_private(self):
        self.start()
        self.stream('content_block_start', index=0, content_block=dict(type='thinking', thinking='hidden'))
        for kind in ('thinking_delta','signature_delta','text_delta'):
            self.stream('content_block_delta',index=0,delta=dict(type=kind,text='hidden',signature='hidden',thinking='hidden'))
        self.stream('content_block_stop',index=0)
        self.feed('assistant',message=dict(content=[
            {'type':'thinking','thinking':'hidden','signature':'hidden'},
            {'type':'redacted_thinking','data':'hidden'},
            {'type':'text','text':'公开回答'}]))
        answer = self.visible('公开回答')
        self.assertIn('思考',answer)
        self.assertNotIn('hidden',answer)
        self.assertEqual(answer.count('公开回答'),1)

    def test_local_reasoning_envelope(self):
        raw='预告<think>hidden</think>答<analysis>hidden</analysis>案'
        for char in raw:
            self.delta(char)
        self.text(raw)
        self.assertEqual(self.visible(raw),'预告答案')

    def test_unclosed_envelope(self):
        raw='公开<THINKING>hidden'
        self.delta(raw)
        self.assertEqual(self.visible(raw),'公开')

    def test_hidden_stream_never_replayed(self):
        self.delta('可见<think>hidden')
        self.text('hidden')
        self.assertEqual(self.visible('hidden'), '可见')

    def test_full_unclosed_hidden(self):
        self.text('可见<analysis>hidden')
        self.assertEqual(self.visible('hidden'), '可见')

    def test_pending_literal_only_once(self):
        self.delta('a<')
        self.text('a<')
        self.assertEqual(self.visible('a<'), 'a<')

    def test_angle_brackets(self):
        for c in 'a < b、x<y、p>q':
            self.delta(c)
        self.assertEqual(self.visible('a < b、x<y、p>q'), 'a < b、x<y、p>q')

    def test_tool_lifecycle(self):
        self.stream('content_block_start',index=1,content_block=dict(type='tool_use',id='t1',name='Bash',input={'hidden':True}))
        self.stream('content_block_delta',index=1,delta=dict(type='input_json_delta',partial_json='hidden'))
        self.feed('control_request',request=dict(subtype='can_use_tool',tool_use_id='t1',tool_name='Bash',input={'hidden':123}))
        self.use()
        self.result('4 passed')
        self.result('duplicated')
        out=self.visible()
        self.assertEqual(out.count('请求'),1)
        self.assertEqual(out.count('完成'),1)
        self.assertEqual(out.count('4 passed'),1)
        self.assertNotIn('duplicated',out)
        self.assertNotIn('hidden',out)
        self.assertEqual(self.events.uses,{'t1':'Bash'})
        self.assertEqual(self.events.results,{'t1':True})

    def test_out_of_order_tool_results(self):
        self.use('Bash','a')
        self.use('Read','b')
        self.result('hidden',False,'b')
        self.result('command failed',True,'a')
        out=self.visible()
        self.assertIn('未完成',out)
        self.assertNotIn('hidden',out)
        self.assertEqual(self.events.results,{'b':True,'a':False})

    def test_unmatched_result(self):
        self.result('hidden')
        self.assertEqual(self.visible(),'')

    def test_tool_typed_preview(self):
        self.use()
        self.result([{'type':'text','text':'2 tests run'}])
        self.assertIn('2 tests run',self.visible())

    def test_hidden_media(self):
        self.use()
        self.result([{'type':'image','data':'hidden'}])
        self.assertNotIn('hidden',self.visible())

    def test_sensitive_markers(self):
        for i,s in enumerate(('Bearer hidden','Cookie=hidden','password=hidden','API_KEY=hidden','令牌 hidden',
                              'https://hidden.invalid','key@hidden.invalid','hidden'+'x'*8300,'hidden\x1b[31m',
                              '<analysis>hidden','/'+'Users/hidden/path','signature=hidden')):
            self.use('Bash',str(i))
            self.result(s,False,str(i))
        self.assertNotIn('hidden',self.visible())

    def test_bounded_text(self):
        self.use()
        self.result('start\n'+'item\n'*1000+'end')
        msg=self.visible()
        self.assertLess(len(msg),600)
        self.assertIn('start',msg)
        self.assertIn('end',msg)

    def test_mcp_skill_progress(self):
        for name in ('mcp__demo__list','Skill','Agent','AskUserQuestion','Read','Write','Edit'):
            self.use(name,name)
            self.result('hidden',False,name)
        msg=self.visible()
        for name in self.events.uses.values():
            self.assertIn(name,msg)
        self.assertNotIn('hidden',msg)

    def test_nested_agent(self):
        self.use('Agent','outer')
        self.stream('message_start','outer',message={'id':'hidden'})
        self.delta('hidden',0,'outer')
        self.feed('assistant',parent_tool_use_id='outer',message={'content':'hidden'})
        self.use('Read','inner','outer')
        self.result('hidden',False,'inner')
        self.result('hidden',False,'outer')
        self.delta('结束')
        msg=self.visible('结束')
        self.assertIn('子代理工具',msg)
        self.assertNotIn('hidden',msg)
        self.assertEqual(msg.count('结束'),1)

    def test_task_dedup(self):
        for kind in ('task_started','task_progress','task_progress','task_notification','task_started'):
            self.feed('system',subtype=kind,task_id='a',description='hidden',summary='hidden',status='completed',
                      usage={'tool_uses':3})
        msg=self.visible()
        self.assertEqual(msg.count('后台任务'),3)
        self.assertIn('已完成',msg)
        self.assertNotIn('hidden',msg)

    def test_progress_throttled(self):
        self.use()
        for t in range(1,31):
            self.feed('tool_progress', tool_use_id='t1',elapsed_time_seconds=t)
        self.result('done')
        self.feed('tool_progress', tool_use_id='t1',elapsed_time_seconds=60)
        self.assertEqual(self.visible().count('正在执行'),4)

    def test_compaction(self):
        self.feed('system',subtype='status',status='compacting')
        self.feed('system',subtype='compact_boundary')
        self.assertTrue(self.events.compacted)
        self.assertIn('上下文已压缩',self.visible())

    def test_cancellation(self):
        def stop():
            raise InterruptedError()
        self.events.channel.check=stop
        with self.assertRaises(InterruptedError):
            self.delta('hidden')
        self.assertFalse(self.out)

    def test_malformed(self):
        for bad in [None,False,1,[],{},'bad']:
            self.events.feed(bad)
            self.feed('assistant',message=bad)
            self.feed('stream_event',event=bad)
            self.feed('system',subtype=bad)
            self.feed('control_request',request=bad)
            self.feed('assistant',message={'content':[{'type':bad},bad]})
        self.assertFalse(self.out)

    def test_budget(self):
        for n in range(500):
            self.use('Read',str(n))
        self.assertLessEqual(len(self.out),128)


if __name__ == '__main__':
    unittest.main()
