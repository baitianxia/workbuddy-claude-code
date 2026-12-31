"""Synthetic Claude Code SDK events. No model, socket, credentials or project needed."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from engine_fixture import load_engine

bridge = load_engine()
NativeEvents, Output = bridge.NativeEvents, bridge.Output


class Presentation(unittest.TestCase):
    def setUp(self):
        self.out = []
        self.thinking = Mock()
        self.events = NativeEvents(SimpleNamespace(emit=self.out.append, check=lambda: None,
                                                   thinking=self.thinking))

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

    def thinking_answer(self, mid, *chunks):
        self.start(mid)
        self.stream('content_block_start', index=0, content_block=dict(type='thinking', thinking='hidden'))
        self.stream('content_block_stop', index=0)
        self.stream('content_block_start', index=1, content_block=dict(type='text', text=''))
        for chunk in chunks:
            self.delta(chunk, 1)
        self.text(''.join(chunks), mid)
        self.stream('content_block_stop', index=1)

    def resume(self):
        # CLI can inject the continuation before the interrupted message_stop.
        self.feed('user', isSynthetic=True, message=dict(content=[dict(type='text', text='resume')]))
        self.feed('system', subtype='status', status='requesting')
        self.stream('message_delta', delta=dict(stop_reason=None))
        self.stream('message_stop')

    def test_stream_recovery_after_complete_answer(self):
        self.thinking_answer('a', 'first', ' answer\n\nsecond paragraph')
        first = ''.join(self.out)
        self.assertEqual(first, 'first answer\n\nsecond paragraph')
        self.thinking.assert_called_once_with()
        self.resume()
        self.thinking_answer('b', 'first answer\n', '\nsecond ', 'paragraph')
        self.assertEqual(''.join(self.out), first)
        self.assertEqual(self.visible('first answer\n\nsecond paragraph'), first)
        self.thinking.assert_called_once_with()

    def test_unmarked_adjacent_thinking_replay(self):
        self.thinking_answer('a', '第一段\n\n第二段')
        first = ''.join(self.out)
        self.thinking_answer('b', '第一段', '\n\n第二段')
        self.assertEqual(self.visible('第一段\n\n第二段'), first)
        self.thinking.assert_called_once_with()

    def test_adjacent_thinking_without_message_ids(self):
        self.thinking_answer(None, '一份回答')
        first = ''.join(self.out)
        self.thinking_answer(None, '一份回答')
        self.assertEqual(self.visible('一份回答'), first)

    def test_adjacent_thinking_without_retry_requires_exact_match(self):
        self.thinking_answer('a', '方案')
        self.thinking_answer('b', '方案', '二')
        answer = self.visible('方案二')
        self.assertEqual(answer, '方案\n\n方案二')
        self.assertEqual(answer.count('方案'), 2)

    def test_retry_extends_previous_answer(self):
        self.thinking_answer('a', '第一段')
        first = ''.join(self.out)
        self.stream('message_delta', delta=dict(stop_reason='max_tokens'))
        self.stream('message_stop')
        self.thinking_answer('b', '第', '一段和第二段')
        self.assertEqual(''.join(self.out), first+'和第二段')
        self.assertEqual(self.visible('第一段和第二段。'), first+'和第二段。')
        self.thinking.assert_called_once_with()

    def test_retry_with_changed_answer_releases_prefix(self):
        self.thinking_answer('a', '第一种方案')
        self.resume()
        self.thinking_answer('b', '第', '一条建议')
        self.assertEqual(''.join(self.out), '第一种方案\n\n第一条建议')
        self.assertEqual(self.visible('第一条建议'), '第一种方案\n\n第一条建议')

    def test_retry_final_only_extends_visible_text(self):
        self.start()
        self.delta('回答')
        self.feed('system', subtype='api_retry', attempt=1)
        self.start('b')
        answer = self.visible('回答问题')
        self.assertEqual(answer.count('回答'), 1)
        self.assertTrue(answer.endswith('问题'))
        self.assertIn('模型请求重试', answer)

    def test_retry_with_shorter_final_only_answer(self):
        self.start()
        self.delta('完整答案')
        self.resume()
        self.start('b')
        self.delta('完')
        self.assertEqual(self.visible('完整'), '完整答案完整')

    def test_interrupted_retry_does_not_replace_original_answer(self):
        self.thinking_answer('a', '完整答案')
        first = ''.join(self.out)
        self.resume()
        self.thinking_answer('b', '完整')
        self.resume()
        self.thinking_answer('c', '完整答案')
        self.assertEqual(self.visible('完整答案'), first)

    def test_same_id_restarts_after_partial_stream(self):
        self.start()
        self.delta('前半句')
        self.start()
        self.delta('前半')
        self.text('前半句和后半句')
        self.assertEqual(self.visible('前半句和后半句'), '前半句和后半句')

    def test_new_answer_after_tool_is_independent(self):
        self.thinking_answer('a', '已列出要点')
        self.use()
        self.result('ok')
        self.thinking_answer('b', '已列出要点')
        answer = self.visible('已列出要点')
        self.assertNotIn('思考', answer)
        self.assertEqual(answer.count('已列出要点'), 2)
        self.assertIn('工具 #1', answer)

    def test_new_answer_after_user_input_or_compaction_is_independent(self):
        self.thinking_answer('a', '回答')
        self.feed('user', message=dict(content='再说一次'))
        self.thinking_answer('b', '回答')
        self.feed('system', subtype='compact_boundary')
        self.thinking_answer('c', '回答')
        self.assertEqual(self.visible('回答').count('回答'), 3)

    def test_marked_replay_does_not_consume_live_uuid_or_reset_text(self):
        self.start()
        self.delta('开始')
        for flag in ('isReplay', 'is_replay'):
            self.feed('stream_event', **{flag:True}, event=dict(type='message_start',message=dict(id='old')))
            self.feed('stream_event', **{flag:True}, event=dict(type='content_block_start',content_block=dict(type='thinking')))
            self.feed('stream_event', **{flag:True}, uuid='live',
                      event=dict(type='content_block_delta',delta=dict(type='text_delta',text='hidden')))
        self.feed('stream_event', uuid='live', event=dict(type='content_block_delta',delta=dict(type='text_delta',text='结束')))
        self.assertEqual(''.join(self.out), '开始结束')
        self.assertEqual(self.visible('开始结束'), '开始结束')
        self.thinking.assert_not_called()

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
        self.thinking.assert_called_once_with()
        self.assertEqual(self.events._phase41, '思考中')
        self.assertFalse(self.out)
        for kind in ('thinking_delta','signature_delta','text_delta'):
            self.stream('content_block_delta',index=0,delta=dict(type=kind,text='hidden',signature='hidden',thinking='hidden'))
        self.stream('content_block_stop',index=0)
        self.assertNotEqual(self.events._phase41, '思考中')
        self.assertFalse(self.events.has_text)
        self.feed('assistant',message=dict(content=[
            {'type':'thinking','thinking':'hidden','signature':'hidden'},
            {'type':'redacted_thinking','data':'hidden'},
            {'type':'text','text':'公开回答'}]))
        answer = self.visible('公开回答')
        self.thinking.assert_called_once_with()
        self.assertEqual(answer, '公开回答')
        self.assertNotIn('hidden',answer)
        self.assertEqual(answer.count('公开回答'),1)

    def test_long_redacted_thinking_is_not_answer_text(self):
        self.start()
        with patch('time.monotonic', return_value=10.) as clock:
            self.stream('content_block_start', index=0, content_block=dict(type='redacted_thinking',data='hidden'))
            clock.return_value=15.
            self.stream('content_block_stop', index=0)
        self.thinking.assert_called_once_with()
        self.assertFalse(self.out)
        self.assertNotEqual(self.events._phase41, '思考中')
        self.assertEqual(self.visible('最终答案'), '最终答案')

    def test_thinking_without_status_channel_never_falls_back_to_text(self):
        self.events = NativeEvents(SimpleNamespace(emit=self.out.append, check=lambda: None))
        self.thinking_answer('a', '回答')
        self.thinking_answer('b', '回答')
        self.assertEqual(self.visible('回答'), '回答')

    def test_nested_thinking_does_not_change_main_status(self):
        self.start()
        self.stream('content_block_start', 'outer', index=0, content_block=dict(type='thinking',thinking='hidden'))
        self.stream('content_block_stop', 'outer', index=0)
        self.thinking.assert_not_called()
        self.assertNotEqual(self.events._phase41, '思考中')
        self.assertEqual(self.visible('正文'), '正文')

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
        self.assertEqual(self.events.uses,{'t1':'Bash'})
        self.assertEqual(self.events.results,{'t1':True})

    def test_out_of_order_tool_results(self):
        self.use('Bash','a')
        self.use('Read','b')
        self.result('file text',False,'b')
        self.result('command failed',True,'a')
        out=self.visible()
        self.assertIn('未完成',out)
        self.assertLess(out.index('file text'),out.index('command failed'))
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
        self.result([{'type':'image','data':'BASE64'}])
        self.assertNotIn('BASE64',self.visible())

    def test_bounded_text(self):
        self.use()
        self.result('start\n'+'item\n'*1000+'end')
        msg=self.visible()
        self.assertLess(len(msg),600)
        self.assertIn('start',msg)
        self.assertIn('end',msg)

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

    def test_answer_after_tool_does_not_match_the_previous_suffix(self):
        for mode in ('result','snapshot','delta','cumulative'):
            with self.subTest(mode=mode):
                out = []
                events = NativeEvents(SimpleNamespace(emit=out.append, progress=lambda text:None, check=lambda:None))
                events.feed(dict(type='assistant',message=dict(id='a',content='检查未通过')))
                events.feed(dict(type='assistant',message=dict(id='a',content=[dict(type='tool_use',id='u',name='Bash')])))
                events.feed(dict(type='user',message=dict(content=[dict(type='tool_result',tool_use_id='u',content='ok')])))
                if mode in ('delta','cumulative'):
                    events.feed(dict(type='stream_event',event=dict(type='content_block_delta',
                        delta=dict(type='text_delta',text='通'))))
                if mode != 'result':
                    events.feed(dict(type='assistant',message=dict(content='检查未通过通过' if mode=='cumulative' else '通过')))
                out.append(events.finish('通过'))
                self.assertEqual(''.join(out),'检查未通过\n\n通过')

    def test_new_conclusion_can_start_with_the_entire_pre_tool_paragraph(self):
        for snapshot in (True, False):
            with self.subTest(snapshot=snapshot):
                out = []
                events = NativeEvents(SimpleNamespace(emit=out.append, progress=lambda text:None, check=lambda:None))
                events.feed(dict(type='assistant',message=dict(content='不要')))
                events.feed(dict(type='assistant',message=dict(content=[dict(type='tool_use',id='u',name='Read')])))
                events.feed(dict(type='user',message=dict(content=[dict(type='tool_result',tool_use_id='u')])))
                if snapshot:
                    events.feed(dict(type='assistant',message=dict(content='不要删除')))
                out.append(events.finish('不要删除'))
                self.assertEqual(''.join(out),'不要\n\n不要删除')

    def test_matching_plain_fence_close_after_xml_is_a_continuation(self):
        for marker in (chr(96)*3,'~~~'):
            first, second = marker+'\n','<analysis>示例</analysis>\n'+marker+'\n完成'
            out = []
            ev = NativeEvents(SimpleNamespace(emit=out.append,check=lambda:None))
            ev.feed(dict(type='assistant',message=dict(id='a',content=first)))
            ev.feed(dict(type='stream_event',event=dict(type='message_delta',delta=dict(stop_reason='max_tokens'))))
            ev.feed(dict(type='assistant',message=dict(id='b',content=second)))
            out.append(ev.finish(second))
            self.assertEqual(''.join(out),first+second)

    def test_inline_markup_survives_continuation_within_code(self):
        for width in (1,2):
            mark = chr(96)*width
            raw = '示例 '+mark+'XML <analysis>标签示例</analysis>'+mark+'。'
            for split in range(raw.index('X'),raw.index('<')+1):
                with self.subTest(width=width,split=split):
                    out = []
                    ev = NativeEvents(SimpleNamespace(emit=out.append,check=lambda:None))
                    ev.feed(dict(type='assistant',message=dict(id='a',content=raw[:split])))
                    ev.feed(dict(type='stream_event',event=dict(type='message_delta',delta=dict(stop_reason='max_tokens'))))
                    ev.feed(dict(type='assistant',message=dict(id='b',content=raw[split:])))
                    out.append(ev.finish(raw[split:]))
                    self.assertEqual(''.join(out),raw)

    def test_retry_arms_a_silent_wait_timer(self):
        with patch('time.monotonic',return_value=100.) as clock, patch('select.select',return_value=([],[],[])):
            out = Output(Mock(),True)
            out.frame = Mock()
            ev = NativeEvents(out)
            def stream(kind,**fields):
                ev.feed(dict(type='stream_event',event=dict(type=kind,**fields)))
            stream('message_start',message=dict(id='first'))
            stream('content_block_start',index=0,content_block=dict(type='thinking'))
            stream('content_block_stop',index=0)
            stream('content_block_start',index=1,content_block=dict(type='text',text='开头'))
            stream('message_delta',delta=dict(stop_reason='max_tokens'))
            stream('message_start',message=dict(id='retry'))
            clock.return_value = 115.
            stream('content_block_start',index=0,content_block=dict(type='thinking'))
            clock.return_value = 175.
            out.check()
            stream('content_block_stop',index=0)
            clock.return_value += 120.
            out.check()
            frames = str(out.frame.call_args_list)
            self.assertEqual(frames.count('正在思考'),1)
            self.assertEqual(frames.count('等待 Claude Code 回复 · 1 分钟'),1)
            self.assertEqual(frames.count('等待 Claude Code 回复'),1)

    def test_long_task_still_shows_last_tool_and_failure(self):
        output=[]
        events=NativeEvents(SimpleNamespace(emit=output.append,check=lambda:None))
        for i in range(1100):
            events._use(dict(name='Read',id=str(i)),False)
            events._result(dict(tool_use_id=str(i),is_error=i==1099))
        self.assertEqual(len(events.results),1100)
        self.assertEqual(len(output),2200)
        self.assertIn('#1100',output[-1])
        self.assertIn('未完成',output[-1])
        self.assertIn('23 tokens total',events._preview('Bash','23 tokens total'))

if __name__ == '__main__':
    unittest.main()
