from itertools import count as _tool_numbers


class _MessageOutputs:
    """Keep one output filter per native response, including idle notifications."""
    def __init__(self, create, uid=None, first=None):
        self.create = create
        self.active = {uid:first} if first is not None else {}
        self.current = uid
        self.stream = None

    def lookup(self, owners):
        if not owners:return self.active.get(self.current)
        matches = owners.intersection(self.active)
        return self.active[next(iter(matches))] if len(matches) == 1 else None

    def select(self, packet, awaiting=None, *, background=False):
        kind = packet.get('type')
        owners = _user_message_ids(packet)
        if awaiting is not None:owners.intersection_update(awaiting)
        if kind == 'command_lifecycle':
            owners = {packet['command_uuid']}
        # Only the stream itself can reassign the next untagged delta. An
        # assistant snapshot, tool or result for another owner cannot do so.
        if background and kind=='result' and not owners:
            # Tagged background replies may overlap an unrelated anonymous
            # notification. Give the latter only its own anonymous stream.
            uid = None
        elif len(owners) == 1:
            uid = next(iter(owners))
        elif owners:
            # A merged snapshot belongs to the stream it completes. If
            # none started, use the first live ID in the CLI's own order.
            uid = next(key for key in (self.stream, self.current, *self.active,
                       *packet['user_message_uuids']) if isinstance(key,str) and key in owners)
        elif self.current in self.active:
            uid = self.current
        else:
            uid = next(iter(awaiting)) if awaiting and len(awaiting) == 1 else None
        if kind == 'stream_event' and not packet.get('parent_tool_use_id'):
            event = packet.get('event')
            step = event.get('type') if isinstance(event,dict) else None
            if step == 'message_start':
                self.stream = uid
            elif self.stream is not None:
                if not owners:uid = self.stream
                if step == 'message_stop' and uid == self.stream:self.stream = None
        if uid not in self.active:
            self.active[uid] = self.create()
        if kind != 'result':
            self.current = uid
        return self.active[uid]

    def retire(self, answered, selected):
        settled = []
        for uid, events in list(self.active.items()):
            if uid in answered or events is selected:
                settled.append(self.active.pop(uid))
        if self.stream not in self.active:
            self.stream = None
        if self.current not in self.active:
            self.current = next(reversed(self.active), None)
        return settled


class _AnswerReplay:
    """Compare only public text from adjacent attempts in one CLI result."""
    def __init__(self, previous, retry):
        self.previous = previous
        self.retry = retry
        self.matched = 0
        self.thought = False

    def push(self, text, final=False):
        # A retry can replay a whole prefix before continuing. Without a retry
        # signal require both a second thinking phase and an exact full match.
        left = len(self.previous) - self.matched
        if (self.retry or self.thought) and self.previous.startswith(text[:left], self.matched):
            if len(text) >= left and (self.retry or (final and len(text) == left)):
                return text[left:]
            if not final and len(text) <= left:
                self.matched += len(text)
                return None  # Still ambiguous. No need to copy the matched prefix.
        different = self.previous[:self.matched] + text
        return '\n\n' + different if self.thought and different else different


class NativeEvents:
    """Sort Claude Code events into answer text and collapsible progress."""
    def __init__(self, channel, *, tool_numbers=None):
        self.channel = channel
        # Each result owns its own CLI identifiers. Only the displayed number
        # continues across foreground results in one WorkBuddy turn.
        self._tool_numbers = tool_numbers if tool_numbers is not None else _tool_numbers(1)
        self.has_text = self.compacted = self._done = False
        self.uses, self.results, self._numbers = {}, {}, {}
        self.cancelled_questions = 0
        self._events, self._marks = collections.OrderedDict(), set()
        self._msg = ''
        self._parts, self._last, self._block = [], '', 0
        self._after_tool = 0
        self._kinds = {}
        self._thinking_block = None
        self._tool_gap = False
        self._display_tail = '\n\n'
        self.limited = False
        self._replay = None
        self._previous = ''
        self._retry = self._intervened = False
        self._tools41={}
        self._tasks41={}
        self._phase41='等待模型'
        self._compact41={}
        self.rate_status=''
        self._pending_tools={}

    @staticmethod
    def _id(value):
        return value if isinstance(value, str) and 0 < len(value) <= 256 else ''

    def compact_text(self):
        sizes=[label+f'{self._compact41[key]:,} tokens' for key,label in (('pre_tokens','压缩前 '),('post_tokens','压缩后 '))
               if key in self._compact41]
        return ' · '.join(['上下文已压缩',*sizes])+'。'

    def _note(self, key, text, *, error=False):
        if key in self._marks:
            return
        self._marks.add(key)
        # The CLI's public text never goes through this path. Only formatted
        # tool events and already filtered previews may be collapsed.
        if getattr(self.channel,'group_progress',False) is True:
            if key[0] in ('use','parameters'):
                self._pending_tools.setdefault(key[1],[]).append(text)
                return
            if key[0]=='result':
                # Request, parameters and outcome share a single row. Tools of
                # one message then keep the order in which they returned.
                pending=self._pending_tools.pop(key[1],[])
                # A failure is shown on its own, away from an earlier request row.
                params=self._tools41[key[1]].get('args','') if pending or error else ''
                if params:
                    label,separator,preview=text.partition('\n\n')
                    text=label+' · '+params+separator+preview
            elif key[0]=='progress':
                self._report_tool(key[1])
        progress = getattr(self.channel, 'progress', None)
        note = '\n\n' + text + '\n\n'
        # WorkBuddy can render the content of a tool_calls response twice.
        # Only our own failed-tool rows may move, never CLI text or previews
        # shown for an approval. Event identity was checked above.
        if error and key[0]=='result':
            failures=getattr(self.channel,'pending_tool_failures',None)
            if isinstance(failures,list):
                failures.append(note)
                return
        if error or not progress:
            self.channel.emit(note)
            self._display_tail, self._tool_gap = '\n\n', False
        else:
            progress(note)

    def _report_tool(self,tid):
        rows=self._pending_tools.pop(tid,None)
        if rows:self.channel.progress('\n\n'+' · '.join(rows)+'\n\n')

    def _display(self, text, final=False):
        if self._replay:
            text = self._replay.push(text, final)
            if text is None:
                return ''
            self._replay = None
        # Folded tools no longer supply line breaks in the answer. Separate
        # paragraphs after reconciliation, without changing the CLI prefix.
        if text:
            if self._tool_gap and text.strip('\r\n'):
                head = text[:4].replace('\r', '')
                before = len(self._display_tail) - len(self._display_tail.rstrip('\n'))
                after = len(head) - len(head.lstrip('\n'))
                text = '\n' * max(0, 2 - before - after) + text
                self._tool_gap = False
            self._display_tail = (self._display_tail + text[-4:].replace('\r', ''))[-2:]
        journal=getattr(self.channel,'journal',None)
        if journal:journal.public(text)
        return text

    def _flush_replay(self):
        pending = self._display('', final=True)
        if pending:
            self.channel.emit(pending)

    def _boundary(self):
        # Never compare answers across a user action, a tool or compaction.
        self._flush_replay()
        self._previous = ''
        self._intervened = True

    def _text(self, text):
        if text:
            self._phase41='正在输出正文'
            self._parts.append(text)
            self.has_text = self.has_text or bool(text.strip())
            visible = self._display(text)
            if visible:
                self.channel.emit(visible)

    def _next(self, key):
        retry = self._retry or bool(key and key == self._msg)
        if retry and self._replay:
            # Interrupted again while matching. Keep the original complete prefix.
            self._replay = _AnswerReplay(self._replay.previous, True)
        else:
            self._flush_replay()
            thought = any(k in ('thinking', 'redacted_thinking') for k in self._kinds.values())
            if self._parts and not self._intervened and (retry or thought):
                self._replay = _AnswerReplay(''.join(self._parts), retry)
        self._previous = self._replay.previous if retry and self._replay else ''
        self._retry = self._intervened = False
        self.limited = False
        if self._phase41=='思考中':self._phase41='等待模型'
        self._parts.clear()
        self._after_tool = 0
        self._kinds.clear()
        self._msg, self._block = key, 0

    def _reconcile(self, text):
        """Reconcile deltas, a block snapshot, a message snapshot and final result."""
        if not text:
            return ''
        current = ''.join(self._parts[self._after_tool:])
        if self._after_tool and current:
            # Only strip a cumulative preamble when the snapshot also
            # repeats text actually observed since the tool returned.
            previous = ''.join(self._parts[:self._after_tool])
            if len(text) > len(previous) and text.startswith(previous + current):
                return text[len(previous) + len(current):]
        block = ''.join(self._parts[max(self._block,self._after_tool):])
        if current.endswith(text) or self._last == text:
            return ''
        if self._previous and current and not current.startswith(self._previous) and text.startswith(self._previous + current):
            return text[len(self._previous)+len(current):]
        if current and text.startswith(current):
            return text[len(current):]
        if block and text.startswith(block):
            return text[len(block):]
        return text

    @staticmethod
    def _preview(name, content):
        # An excerpt for the collapsible row. Nothing is filtered.
        if isinstance(content, list):
            content = '\n'.join(b['text'] for b in content if isinstance(b, dict) and isinstance(b.get('text'), str))
        if name == 'AskUserQuestion' or not isinstance(content, str) or not content.strip():
            return ''
        excerpt = content.replace('\r\n', '\n').strip('\n')
        if len(excerpt) > 420:
            excerpt = excerpt[:160] + '\n…\n' + excerpt[-240:]
        return '\n\n\x60\x60\x60text\n' + excerpt.replace('\x60', 'ˋ') + '\n\x60\x60\x60'

    def _end_thinking(self):
        if self._thinking_block is None:
            return
        self._thinking_block = None
        if self._phase41 == '思考中':
            self._phase41 = '等待模型'
        notify = getattr(self.channel, 'end_thinking', None)
        if notify:
            notify()

    def _use(self, data, parent):
        if not parent:
            self._end_thinking()
        self._boundary()
        tid = self._id(data.get('id'))
        name = self._id(data.get('name'))
        if tid in self.uses and self.uses[tid]==name and tid not in self.results:
            _d41_params(self,tid,name,data.get('input'))
        if not tid or tid in self.uses:
            return
        name = name or 'Tool'
        if not parent:
            self._tool_gap = True
        self.uses[tid] = name
        self._numbers[tid] = next(self._tool_numbers)
        prefix = '子代理工具' if parent else '工具'
        self._phase41='工具请求 · '+name
        self._tools41[tid]=dict(start=time.monotonic(),waited=_d41_waited(self),name=name,label=f'{prefix} #{self._numbers[tid]} · {name}',status='等待结果')
        self._note(('use', tid), f'{prefix} #{self._numbers[tid]} · 请求 \x60{name}\x60')

        _d41_params(self,tid,name,data.get('input'))

    def question_cancelled(self, tid):
        if self.uses.get(tid)=='AskUserQuestion' and tid not in self.results:
            self._tools41[tid]['cancel_requested']=True

    def _result(self, data, parent=False):
        self._boundary()
        tid = self._id(data.get('tool_use_id'))
        if tid not in self.uses or tid in self.results:
            return
        # One assistant snapshot can contain both the preamble and tool
        # request. Its public text may have arrived after the request note.
        if not parent:
            self._tool_gap = True
            # A result-only response need not have a new message ID. Its
            # text may legitimately equal the last words before the tool.
            self._after_tool, self._last = len(self._parts), ''
        name = self.uses[tid]
        self.results[tid] = not data.get('is_error', False)
        meta=self._tools41[tid]
        # Keep the native boolean intact for receipts and checkpoints.
        cancelled=meta.get('cancel_requested',False) and data.get('is_error') is True
        if cancelled:
            self.cancelled_questions+=1
            outcome='用户已取消'
        else:outcome = '完成' if self.results[tid] else '未完成'
        code=_command_exit(data.get('content')) if not self.results[tid] and name in ('Bash','PowerShell') else None
        if code is not None:outcome+=' · 退出码 '+str(code)
        elapsed=_d41_elapsed(self,meta)
        if name!='AskUserQuestion':
            outcome+=(' · 不足 0.1 秒' if elapsed<.1 else f' · {elapsed:.1f} 秒')
        meta['status']=outcome
        self._phase41='已收到工具结果'
        preview = self._preview(name, data.get('content'))
        self._note(('result', tid), f'工具 #{self._numbers[tid]} · \x60{name}\x60 {outcome}' + preview,
                   error=not self.results[tid] and not cancelled)

    def _stream(self, ev, parent):
        ty, i = ev.get('type'), ev.get('index', 0)
        if type(i) is not int:
            return
        if not parent and ty in ('message_start', 'message_stop', 'content_block_start'):
            self._end_thinking()
        if ty == 'message_start' and not parent:
            msg = ev.get('message')
            self._next(self._id(msg.get('id')) if isinstance(msg, dict) else '')
            self._last = ''
        elif ty == 'message_delta' and not parent:
            delta = ev.get('delta')
            if isinstance(delta, dict) and delta.get('stop_reason') == 'max_tokens':
                self.limited = self._retry = True
        elif ty == 'content_block_start':
            b = ev.get('content_block')
            if not isinstance(b, dict):
                return
            kind = b.get('type')
            if kind in ('tool_use', 'server_tool_use'):
                self._use(b, parent)
            if parent:
                return
            self._kinds[i] = kind
            if kind == 'text':
                self._block = len(self._parts)
                self._stream_text(b.get('text'))
            elif kind in ('thinking', 'redacted_thinking'):
                self._phase41='思考中'
                self._thinking_block = i
                if self._replay:
                    self._replay.thought = True
                    notify = getattr(self.channel, 'resume_thinking', None)
                else:
                    notify = getattr(self.channel, 'thinking', None)
                if notify:notify()
                self._thought(i, b.get('thinking'))
        elif ty == 'content_block_delta' and not parent:
            delta = ev.get('delta')
            if isinstance(delta, dict) and delta.get('type') == 'thinking_delta':
                self._thought(i, delta.get('thinking'))
            if isinstance(delta, dict) and delta.get('type') == 'text_delta' and self._kinds.get(i, 'text') == 'text':
                self._stream_text(delta.get('text'))
        elif ty == 'content_block_stop' and not parent and i == self._thinking_block:
            self._end_thinking()

    def _thought(self, index, text):
        # Only the open block of this main response. A redacted block has no
        # readable text and a signature is never a thinking delta.
        if index != self._thinking_block or self._kinds.get(index) != 'thinking':
            return
        notify = getattr(self.channel, 'thought', None)
        if notify and isinstance(text, str) and text:
            notify(text)

    def _stream_text(self, raw):
        if isinstance(raw, str) and raw:
            self._text(raw)

    def _message(self, packet, parent):
        msg = packet.get('message')
        if not isinstance(msg, dict):
            return
        assistant = packet.get('type') == 'assistant'
        key = self._id(msg.get('id'))
        if assistant and not parent and key and self._msg and self._msg != key:
            self._next(key)
            self._last = ''
        if assistant and not parent and key:
            self._msg = key
        content = msg.get('content')
        if isinstance(content, str):
            content = [{'type':'text','text':content}]
        if not isinstance(content, list):
            return
        if not assistant and not parent:
            # CLI injects a synthetic user continuation after a broken stream,
            # sometimes before message_stop and with no api_retry notification.
            if (packet.get('isSynthetic') is True and content and
                    all(isinstance(b, dict) and b.get('type') == 'text' for b in content)):
                self._retry = True
            else:
                self._boundary()
        public = []
        for b in content:
            if not isinstance(b, dict):
                continue
            kind = b.get('type')
            if kind in ('tool_use', 'server_tool_use') and assistant:
                self._use(b, parent)
            elif kind == 'tool_result' and not assistant:
                self._result(b, parent)
            elif kind == 'text' and assistant and not parent and isinstance(b.get('text'), str):
                public.append(b['text'])
        if public:
            text = ''.join(public)
            self._text(self._reconcile(text))
            self._last = text

    def _status(self, e):
        subtype = e.get('subtype') if e.get('type') == 'system' else e.get('type')
        if subtype=='rate_limit_event':
            status=_rate_status(e)
            if status is not None and status!=self.rate_status:
                self.rate_status=status
                label=status or '用量限制已解除'
                progress=getattr(self.channel,'progress',None)
                if progress:progress('\n\nClaude Code · '+label+'\n\n')
                if status:_activity_alert(self.channel,'请求受限' if status.startswith('请求受限') else '用量预警')
            return
        if subtype == 'compact_boundary':
            self._boundary()
            self.compacted = True
            self._phase41='已压缩'
            md=e.get('compact_metadata')
            if type(md)==dict:
                self._compact41={key:md[key] for key in ('pre_tokens','post_tokens') if _d41_nat(md.get(key))}
            self._note(('compact', self._msg), self.compact_text())
        elif subtype == 'status' and e.get('status') == 'compacting':
            self._phase41='正在压缩上下文'
            self._note(('compacting', self._msg), '正在压缩上下文…')
        elif subtype == 'api_retry':
            if e.get('parent_tool_use_id') is None:
                self._retry = True
                self._phase41='Claude Code 正在重试请求'
            n = e.get('attempt')
            if _d41_nat(n) and n:
                self._note(('retry', self._msg, n), f'模型请求重试 · 第 {n} 次')
        elif subtype == 'tool_progress':
            tid = self._id(e.get('tool_use_id'))
            seconds = e.get('elapsed_time_seconds')
            if (tid in self.uses and tid not in self.results and type(seconds) in (int, float)
                    and 5 <= seconds < float('inf')):
                self._phase41='正在执行 · '+self.uses[tid]
                self._note(('progress', tid, int(seconds) // 10),
                           f'工具 #{self._numbers[tid]} · 正在执行 · {int(seconds)} 秒')
        elif subtype in ('task_started', 'task_progress', 'task_notification'):
            task = self._id(e.get('task_id'))
            if not task:
                return
            if ('end', task) in self._marks:
                return
            rec=self._tasks41.get(task)
            if rec is None:
                rec=dict(label=f'后台任务 #{len(self._tasks41)+1}',state='执行中')
                self._tasks41[task]=rec
            label=rec['label']
            usage=e.get('usage')
            if type(usage)==dict:
                for k in ('tool_uses','total_tokens','duration_ms'):
                    if _d41_nat(usage.get(k)):rec[k]=usage[k]
            if subtype == 'task_started':
                self._note(('start', task), f'{label} · 已启动')
            elif subtype == 'task_progress':
                calls = usage.get('tool_uses') if isinstance(usage, dict) else None
                if _d41_nat(calls):
                    self._note(('task', task, calls), f'{label} · 已调用工具 {calls} 次')
                else:
                    self._note(('task', task), f'{label} · 正在执行')
            else:
                status = self._id(e.get('status'))
                state = {'completed':'完成', 'failed':'失败', 'stopped':'停止', 'cancelled':'取消'}.get(status, '结束')
                rec['state']='已'+state
                self._note(('end', task), _d41_task(rec), error=status!='completed')

    def feed(self, e):
        if self._done or not isinstance(e, dict):
            return
        self.channel.check()
        ty = e.get('type')
        if ty in ('stream_event', 'assistant', 'user') and (e.get('isReplay') or e.get('is_replay')):
            return
        uid = self._id(e.get('uuid'))
        if uid:
            if uid in self._events:
                return
            self._events[uid]=None
            if len(self._events)>32768:self._events.popitem(last=False)
        parent = e.get('parent_tool_use_id') is not None
        if ty == 'stream_event' and isinstance(e.get('event'), dict):
            self._stream(e['event'], parent)
        elif ty in ('assistant', 'user'):
            self._message(e, parent)
        elif ty == 'control_request':
            req = e.get('request')
            if isinstance(req, dict) and req.get('subtype') == 'can_use_tool':
                self._use(dict(id=req.get('tool_use_id'), name=req.get('tool_name'), input=req.get('input')), parent)
                # A question is its own card. Its row waits for the outcome.
                if req.get('tool_name') != 'AskUserQuestion':
                    self._report_tool(self._id(req.get('tool_use_id')))
        else:
            self._status(e)

    def finish_error(self, event):
        if self._done:
            return ''
        self.channel.check()
        self._done = True
        self._end_thinking()
        separator = '\n' if self.has_text and not self._display_tail.endswith('\n') else ''
        return separator + _result_error(event, self)

    def finish(self, result_text):
        if self._done:
            return ''
        self.channel.check()
        self._done = True
        self._end_thinking()
        for tid in list(self._pending_tools):self._report_tool(tid)
        output = self._reconcile(result_text)
        self.has_text = self.has_text or bool(output.strip())
        return self._display(output, final=True)
