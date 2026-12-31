# A CLI ends an interrupted turn within milliseconds, even while a tool runs.
_STOP_WAIT=5.


class _NativeControl:
    """One WorkBuddy exchange with a new or previously initialized CLI channel."""
    @_receipt_start
    def __init__(self,turn,folder,*,aside=''):
        # 「aside」 names a control request that needs a process, but no turn.
        self.turn,self.b,self.st=turn,turn.bridge,turn.st
        self.folder,self.aside=Path(folder),aside
        _native_source(self)
        self.additions=getattr(turn,'lane',None) or _Additions()
        self.session=None
        # A verified WorkBuddy task runs like a terminal in the same folder. Any
        # other client only gets a conversation, and the catalog runs no turn.
        self.catalog=getattr(turn,'command_probe',False)
        self.native_tools=bool(turn.desktop_proof and not self.catalog)
        self.tools=() if self.catalog else _INTERACTIVE  # Without native tools.
        self.active=set()
        self.seen=set()
        self.waiting_on=None
        self.ev=NativeEvents(turn)
        self.stopped=self.interrupted=self.reused=False
        self.label=digest(turn.rid)[:10]
        opts,env=self._profile()
        if not self.native_tools:
            opts+=['--tools',','.join(self.tools)]
            env.update(CLAUDE_CODE_DISABLE_AUTO_MEMORY='1',CLAUDE_CODE_DISABLE_BACKGROUND_TASKS='1',CLAUDE_CODE_ATTRIBUTION_HEADER='0')
        # Needed for /rewind. It changes nothing else.
        env.update(CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING='1')
        opts+=['--permission-prompt-tool','stdio','--replay-user-messages',
               '--input-format','stream-json','--output-format','stream-json',
               '--verbose','--include-partial-messages']
        self.live_key=_live_key(self,opts,env)
        if self.resume:opts+=['--resume',self.resume]
        if self.fork_at:opts+=['--resume-session-at',self.fork_at]
        if self.fork_id:opts+=['--fork-session','--session-id',self.fork_id]
        if self.fork_name:opts+=['--name='+self.fork_name]
        turn.check()
        if self.native_tools and _scope(self.st,self.b)!=self.folder:
            raise Blocked('工作目录已改变，未启动 Claude Code。')
        if self.resume and not self.fork_id:_claim_session(self.b,self.st,self.resume)
        if self._take_channel():return
        if getattr(turn,'activity_only',False):
            raise Blocked('后台连接已退出或启动条件已改变，未启动新会话。')
        self._bind(self._spawn(opts+['-p'],env))
        try:self._listen()
        except BaseException:
            self.channel.close()
            if self.reader.ident is None:self.proc.stdout.close()
            raise

    def handshake(self):
        # The user's own start-up hooks run first and can take minutes.
        self.turn.resume_thinking()
        init=self.rpc('initialize',sdkMcpServers=[])
        self.turn.end_thinking()
        # A peer without a process identity may be a one-shot adapter.
        # Keep the original request/response contract for those peers.
        if type(init.get('pid')) is not int or init['pid']<=0:self.live_key=None
        mode=init.get('current_permission_mode')
        if not self.native_tools and mode=='bypassPermissions':
            # An unverified client must keep asking.
            self.rpc('set_permission_mode',mode='default')
            mode='default'
        self.st.cli_mode=mode
        if mode is not None and not self._mode_ok(mode):
            raise Blocked('Claude Code 返回的权限模式与本次请求不符。')
        return init.get('commands')

    def initialize(self,e):
        names=e.get('tools',[])
        if type(names) is not list or any(type(name) is not str or not name or not name.isprintable() for name in names):
            raise Blocked('CLI 工具清单格式无效。')
        active=set(names)
        if ((self.session and self.session!=e.get('session_id'))
            or (not self.native_tools and Path(e.get('cwd','')).resolve()!=self.folder)  # A tool can enter a worktree.
            or not self._mode_ok(e.get('permissionMode'))
            or not e.get('session_id') or not AcceptanceStore._valid_session(e['session_id'])
            or e['session_id']==getattr(self,'_reset_pending',None)
            or (self.resume and (self.fork_id or self.resume)!=e['session_id'] and not getattr(self,'_reset_pending',False))):
            raise Blocked('Claude Code 的目录、会话或模式不一致。')
        servers=e.get('mcp_servers',[])
        if (type(servers) is not list or any(type(r) is not dict or type(r.get('name')) is not str
                or not r['name'] or not r['name'].isprintable() for r in servers)):
            raise Blocked('CLI 工具清单格式无效。')
        if not self.native_tools and (servers or not active<=set(self.tools)):
            raise Blocked('CLI 注册了授权范围外的工具。')
        self.active=active
        self.session=e['session_id']
        self.st.cli_mode=e.get('permissionMode')
        self.st.inventory={k:[v for v in e.get(k,[]) if type(v) is str and v.isprintable()]
            for k in ('tools','skills','agents','slash_commands')}
        self.st.inventory.update(mcp=sorted(r['name'] for r in servers),version=str(e.get('claude_code_version','')),
                                 model=_shapes(e.get('model')))
        if not getattr(self,'_reset_pending',False):
            _fork_entered(self)
            self.st.session=self.session
            _save_native_session(self)
        _live_log(self.b,'cli_init',task=self.label,mode=e.get('permissionMode'),tools=len(active),resumed=bool(self.resume))

    def _bind(self,channel):
        self.channel=channel
        if (getattr(self,'live_key',None) and not channel.activity_stream
                and getattr(self.turn,'desktop_proof',False)):
            channel.activity_stream=_ActivityStream(self.st.activity,_live_binding(self.st),
                                                    getattr(self.b,'activity_notify',None))
        self.proc=channel.proc
        self.reader=channel.reader
        self.inbox=channel.inbox
        self.guard=channel.guard
        self.open_controls=channel.open_controls
        self.background_controls=channel.background_controls
        self.withdrawn=channel.withdrawn
        self._card_backlog=channel.backlog

    def _listen(self):
        # An unverified client gets another set of commands.
        if self.native_tools:
            bridge=self.b
            self.channel.on_commands=lambda commands:_cc_feed(bridge,commands)
        self.reader.start()

    def _take_channel(self):
        b=self.b
        if not hasattr(b,'live_sessions') or not isinstance(self.st,State):return False
        with b.guard:
            if b.closed:raise Cancelled()
            channel=b.live_sessions.get(self.st)
            if not channel:return False
            reuse=(not self.fork_id and self.live_key is not None and channel.key==self.live_key
                   and channel.session==self.resume)
            if getattr(self.turn,'activity_only',False) and not reuse:return False
            # HTTP card support is per request. Losing it does not revoke an
            # earlier native request, and replacing the pipe would lose it.
            with channel.guard:
                if not reuse or not self.turn.can_ask:_require_replaceable(channel)
                del b.live_sessions[self.st]
        if not channel.alive():
            _close_channel(b,channel)
            return False
        if not reuse:
            _close_channel(b,channel)
            return False
        self._bind(channel)
        self.session=channel.session
        self.active=channel.active
        self.reused=True
        _live_log(b,'native_reused',task=self.label)
        return True

    def _park_channel(self):
        if (getattr(self,'live_key',None) is None or not self.session or self.st.session!=self.session
                or getattr(self,'_reset_pending',False) or not self.channel.alive()):
            return False
        # An interrupted turn is over once the CLI has said so. Its process
        # still owns the background commands the user did not stop.
        ended=self.interrupted
        if not ended and getattr(self.additions,'unconfirmed',None):return False
        if (not ended and not getattr(self,'native_result_received',False)
                and (self.stopped or self.turn.cancel.is_set() or self.turn.refused)):return False
        # Success and failure both settle a submitted message.
        if not getattr(self.turn,'activity_only',False) and not ended and not self.native_result_received:return False
        channel=self.channel
        channel.key=self.live_key
        channel.binding=_live_binding(self.st)
        channel.session=self.session
        channel.active=self.active
        channel.drain_after_result=self.native_tools
        with self.b.guard:
            if self.b.closed or self.st in self.b.live_sessions:return False
            self.b.live_sessions[self.st]=channel
        return True

    def _release_channel(self):
        # Without its process the next message resumes the same session.
        if not self._park_channel():self.close()

    def _notification(self,event):
        # Background activity cannot finish the foreground turn or satisfy
        # its pending user input. Only expose public text for the bound session.
        if isinstance(event,_BackgroundFrame) and hasattr(event,'mailbox'):
            visible=(self.session and self.session==self.st.session and not self.turn.detached
                     and not self.turn.front_card and not self.turn.shown_tool)
            for text in event.mailbox.take(self.st,visible):
                self.turn.progress('\n\n'+text+'\n\n')
            return
        if not self.session or event.get('session_id',self.session)!=self.session:return
        if getattr(self,'_notice',None) is None:
            channel=SimpleNamespace(check=self.turn.check,emit=self.turn.progress,progress=self.turn.progress)
            self._notice=_MessageOutputs(lambda:NativeEvents(channel))
        _background_event(self._notice,event)

    def _make_room_for_control(self):
        # The card waiter is the sole consumer of the CLI inbox. Leave room
        # for the reader to observe a withdrawal, result or EOF even when
        # progress events fill the inbox. Defer processing in FIFO order,
        # in memory only. Never dispatch a second control on this call stack.
        if not self.inbox.full():
            return
        if not hasattr(self, '_card_backlog'):
            self._card_backlog = collections.deque()
        for _ in range(self.inbox.qsize()):
            self._card_backlog.append(self.inbox.get_nowait())

    def request(self,subtype,**fields):
        rid=uuid.uuid4().hex
        self.send(dict(type='control_request',request_id=rid,request=dict(subtype=subtype,**fields)),subtype=='interrupt')
        return rid

    def reply(self,rid,data):
        self.send(dict(type='control_response',response=dict(subtype='success',request_id=rid,response=data)))

    def stop(self):
        if self.stopped:return
        self.stopped=True
        self.interrupted=self.interrupt_ack=False
        if self.proc.poll() is None:
            with contextlib.suppress(OSError,Blocked,ValueError):self.interrupted=self._interrupt()
        _live_log(self.b,'interrupted',task=self.label,ack=self.interrupt_ack,ended=self.interrupted)

    def _interrupt(self):
        """End every submitted input. Return whether the CLI confirmed all of them."""
        channel=self.channel
        with self.additions.lock:waiting=self.additions.awaiting.copy()
        with channel.guard:seen=channel.started.copy()
        requests={self.request('interrupt')}
        earlier=collections.deque(self._card_backlog)
        self._card_backlog.clear()
        end=time.monotonic()+_STOP_WAIT
        while waiting or not self.interrupt_ack:
            if time.monotonic()>=end:return False
            with channel.guard:late=channel.started-seen
            if late:
                # The CLI goes on with a message that was already queued.
                # The user stopped the whole turn, so end that one as well.
                seen|=late
                requests.add(self.request('interrupt'))
            if earlier:item=earlier.popleft()
            else:
                try:item=self.inbox.get(timeout=.05)
                except queue.Empty:
                    if not channel.alive():return False
                    # The result may have been read just before the stop, or
                    # the stop may have come before the message was written.
                    with channel.guard:idle=not channel.submitted
                    if idle and self.interrupt_ack:break
                    continue
            if item is None or item.get('type')=='conversation_reset':return False
            if isinstance(item,(_BackgroundFrame,_BackgroundControl,_UnmatchedControl)) or _notification_result(item):
                # Not part of this turn. Leave it for the next reader.
                self._card_backlog.append(item)
            elif item.get('type')=='control_response':
                response=item.get('response')
                if (isinstance(response,dict) and response.get('request_id') in requests
                        and response.get('subtype')=='success'):self.interrupt_ack=True
            elif item.get('type')=='result':
                if item.get('session_id')!=self.session:return False
                waiting-=_user_message_ids(item)
        self._card_backlog.extend(earlier)
        return True

    def close(self):
        self.channel.drain_after_result=bool(self.native_tools and not self.stopped
                                     and getattr(self,'native_result_received',False))
        self.channel.close()

    def _grant(self,name,data,request):
        """Relay one permission request. Return the input to run and what to remember."""
        t=self.turn
        if _scope(self.st,self.b)!=self.folder:raise Blocked('授权目录已改变。')
        if name=='AskUserQuestion':return native_question(t,data),None
        if not getattr(t,'can_ask',True):
            raise _ToolDenied('客户端未提供交互通道，审批卡未展示，用户未作选择。')
        # Everything else is Claude Code's decision, which it has made by asking.
        if not self.native_tools:raise _ToolDenied('未核实本次请求来自 WorkBuddy，本轮只能对话。')
        view,brief=approval_view(self.folder,name,data)
        label=request.get('display_name')
        label=label if type(label) is str and label.strip() else name
        reason=request.get('decision_reason')
        t.show_request('**Claude Code 请求 '+_shapes(label)+'**'+(' · '+_shapes(reason) if type(reason) is str and reason else '')+view)
        always=request.get('permission_suggestions')
        always=([row for row in always if isinstance(row,dict)] if isinstance(always,list)
                and not request.get('suppress_always_allow_rule') else [])
        if always and _always_label(always)==_ALWAYS_ABOVE:t.show_request(_av_block(json.dumps(always,ensure_ascii=False,indent=2),'json'))
        title=('修改审批' if name in _FILES else '命令审批' if name in ('Bash','PowerShell') else '读取审批' if name in _READ else
               '子代理审批' if name in ('Task','Agent') else 'Skill 审批' if name=='Skill' else
               'MCP 审批' if name.startswith('mcp__') else '工具审批')
        t.in_review,t.always=True,always
        t.feedback=None
        try:choice=t.approval(title,_shapes(label)+(' · '+brief if brief else ''))
        finally:t.in_review=False
        t.check()
        if not choice:return None,None
        if _scope(self.st,self.b)!=self.folder:raise Blocked('许可已失效。')
        return data,choice if type(choice) is list else None

    def _accept(self,name):
        return bool(self.session) if self.native_tools else name in self.active and name in self.tools

    def _claim_response(self,rid,cancelled_tool=None):
        # Check again after the user reply and any file/permission rechecks.
        with self.guard:
            self.waiting_on=None
            owners=self.open_controls.pop(rid,None)
            if cancelled_tool and rid not in self.withdrawn:
                # A background result can reach the reader as soon as we
                # write the reply. Annotate only its own display stream.
                events=self.ev
                if rid in self.background_controls:
                    stream=self.channel.activity_stream
                    outputs=stream.outputs if stream else getattr(self,'_notice',None)
                    events=outputs.lookup(owners) if outputs and (not stream or stream.sid==self.session) else None
                if events is not None:events.question_cancelled(cancelled_tool)
            self.background_controls.discard(rid)
            if rid not in self.withdrawn:return True
        _live_log(self.b,'tool_withdrawn',task=self.label)
        return False

    def _control_error(self,rid,message,*,visible=True):
        # A failure to obtain a decision is not a permission response.
        self.turn.check()
        if not self._claim_response(rid):return
        self.send(dict(type='control_response',response=dict(request_id=rid,subtype='error',error=message)))
        if visible:self.turn.emit('\n\n'+message+'\n\n')

    def control(self,e):
        r=e.get('request')
        rid=e.get('request_id')
        if not isinstance(rid,str) or not rid:
            _live_log(self.b,'invalid_control_id',task=self.label)
            return
        if type(r) is dict and r.get('subtype')=='elicitation':return self._elicit(rid,r)
        if type(r) is not dict or r.get('subtype')!='can_use_tool':
            return self._control_error(rid,'Unsupported control request')
        name=r.get('tool_name')
        tid=r.get('tool_use_id')
        data=r.get('input')
        if not isinstance(tid,str) or not tid:
            return self._control_error(rid,'工具调用编号缺失，无法关联本次请求。')
        # The reader deduplicates request IDs. Tool IDs only link display events.
        self.seen.add(rid)
        with self.guard:
            if rid in self.withdrawn:
                self.open_controls.pop(rid,None)
                return
            self.waiting_on=rid
        cancelled_tool=None
        self.turn.feedback=None
        stop=False
        if type(name) is not str or not self._accept(name) or type(data) is not dict:
            return self._control_error(rid,'桥接无法核验本次工具注册状态或请求格式。')
        if getattr(self.turn,'refused',False):
            return self._control_error(rid,'本轮已停止，未取得本次请求的选择。')
        remember=None
        try:approved,remember=self._grant(name,data,r)
        except _StopTool:
            approved=None
            stop=True
        except _ControlEnded:
            self._claim_response(rid)
            return
        except _ToolDenied as exc:
            if _scope(self.st,self.b)!=self.folder:raise Blocked('授权目录已改变。')
            return self._control_error(rid,str(exc))
        self.turn.check()
        if approved is not None:
            answer=dict(behavior='allow',toolUseID=tid,updatedInput=approved)
            if remember:answer['updatedPermissions']=remember
        else:
            # A denial applies to this tool ID. It carries no instruction
            # about retries, the rest of the turn or other user messages.
            if stop:
                message='本次操作未获批准，本轮已停止。'
            elif self.turn.feedback:
                message=self.turn.feedback
            elif name=='AskUserQuestion':
                message='未收到完整回答，本次提问未提交答案。'
                if getattr(self,'cancelled_question',None)==rid:
                    cancelled_tool=tid
            else:
                message='本次操作未获批准。'
            answer=dict(behavior='deny',toolUseID=tid,interrupt=stop,message=message)
        if not self._claim_response(rid,cancelled_tool):return
        # A withdrawal can race the click. Only the request that still owns
        # the response may publish a stop to the turn's cleanup path.
        if stop:self.turn.refused=True
        self.reply(rid,answer)
        _live_log(self.b,'host_permission',allowed=approved is not None,task=self.label,
                  feedback=bool(self.turn.feedback),tool=name if name in _TOOL_NAMES else 'extension')
        if approved is not None:return
        if stop:raise Blocked('已拒绝本次工具请求，停止当前轮。之前已完成的操作会保留。')

    def _elicit(self,rid,request):
        # An MCP server asks the user for input. Its schema decides the form.
        self.seen.add(rid)
        with self.guard:
            if rid in self.withdrawn:
                self.open_controls.pop(rid,None)
                return
            self.waiting_on=rid
        try:answer=mcp_elicitation(self.turn,request)
        except _ControlEnded:
            self._claim_response(rid)
            return
        except _ToolDenied as exc:return self._control_error(rid,str(exc))
        self.turn.check()
        if self._claim_response(rid):self.reply(rid,answer)

    def next(self,deadline):
        while deadline is None or time.monotonic()<deadline:
            self.turn.check()
            if self.session:
                if self.additions.drain(self) is _QUEUE_FINISHED:return _QUEUE_FINISHED
            if getattr(self,'_card_backlog',None):
                item=self._card_backlog.popleft()
            else:
                try:item=self.inbox.get(timeout=.10)
                except queue.Empty:continue
            if item is None:
                reason=getattr(self.channel,'stream_error','eof')
                _live_log(self.b,'native_stream_ended',task=self.label,reason=reason)
                if reason in ('malformed','oversize'):
                    raise Blocked('Claude Code 返回的数据格式异常或单条消息过大，未继续处理。')
                raise Blocked('Claude Code 在返回结果前已退出。请检查本机服务和会话。')
            if isinstance(item,_UnmatchedControl) or (item.get('type')=='control_request'
                    and not _same_session(item,self.session)):
                # Never show or count a foreign card on the current turn.
                rid=item.get('request_id')
                if isinstance(rid,str) and rid:self._control_error(rid,'工具请求与当前消息或会话不匹配。',visible=False)
                continue
            return item
        self.turn.check()  # Preserve cancellation and the catalog timeout stage at the deadline.
        raise Blocked('本机 CLI 控制请求超时，未继续执行。')

    def rpc(self,subtype,**args):
        key=self.request(subtype,**args)
        # Without a deadline of its own a request waits like one in a terminal
        # does. The user can stop it.
        end=getattr(self.turn,'catalog_deadline',None)
        while True:
            pkt=self.next(end)
            if pkt.get('type')=='control_request':
                self.control(pkt)
            if pkt.get('type')!='control_response':continue
            r=pkt['response']
            if r.get('request_id')!=key:continue
            if r.get('subtype')!='success' or not isinstance(r.get('response'),dict):
                raise Blocked('Claude Code 未接受控制请求 '+subtype+'。'+str(r.get('error') or ''))
            return r['response']

    def _switch_mode(self):
        """Apply 「/plan」 or its end before the next message."""
        st=self.st
        change=mode=getattr(st,'next_mode',None)
        # Only leaves plan mode. The session can have another mode by now.
        if change==_PLAN_END:mode=(st.plan_from or 'default') if st.cli_mode=='plan' else None
        if mode and mode!=st.cli_mode:
            self.rpc('set_permission_mode',mode=mode)
            if mode=='plan':st.plan_from=st.cli_mode
            st.cli_mode=mode
        st.next_mode=None

    def _mode_ok(self,mode):
        return self.native_tools and type(mode) is str or mode in ('default','manual','acceptEdits','auto','plan','dontAsk')

    @_record_receipt
    def run(self,prompt):
        done=False
        try:
            if not getattr(self,'reused',False):
                self.ev._phase41='正在与 Claude Code 握手'
                self.handshake()
            if _scope(self.st,self.b)!=self.folder:raise Blocked('启动期间项目已改变。')
            self._switch_mode()
            command=prompt.split(None,1)[0] if prompt.startswith('/') else ''
            self.prompt_uuid=str(uuid.uuid4())
            with self.additions.lock:self.additions.awaiting.add(self.prompt_uuid)
            _write_user(self,self.prompt_uuid,prompt)
            _journal_start(self)
            self.ev._phase41='消息已写入，等待 Claude Code 回复'
            if getattr(self,'reused',False) and not getattr(self,'_reset_pending',False) and command not in ('/context','/compact'):
                with self.additions.lock:self.additions.ready=True
                _front_offer(self)
            between=False
            total=_receipt_empty()
            turn,numbers=self.turn,self.ev._tool_numbers
            outputs=self._outputs=_MessageOutputs(lambda:NativeEvents(turn,tool_numbers=numbers),
                                                 self.prompt_uuid,self.ev)
            while True:
                # Only a CLI result can release a queued user turn.
                e=self.next(None)
                if e is _QUEUE_FINISHED:
                    if between and self.additions.settled():
                        done=True
                        return
                    continue
                typ=e.get('type')
                if isinstance(e,_InvalidReceipt):
                    _live_log(self.b,'invalid_native_receipt',task=self.label,kind=e['kind'])
                    continue
                if isinstance(e,_BackgroundControl):
                    # The reader can already have observed its withdrawal.
                    # Keep the card protocol, never count it in the new turn.
                    self.control(e)
                    continue
                if typ in ('user','command_lifecycle') and not isinstance(e,_BackgroundFrame):_journal_event(self,e)
                if self.additions.observe(self,e):
                    owner=e.get('uuid') if typ=='user' else e.get('command_uuid')
                    if owner in outputs.active:outputs.active[owner]._boundary()
                if typ=='user' and (e.get('isReplay') or e.get('is_replay')):continue
                if typ=='command_lifecycle':
                    if (e.get('state')=='started' and isinstance(e.get('command_uuid'),str)
                            and e['command_uuid'] in self.additions.awaiting):
                        self.ev=outputs.select(e,self.additions.awaiting)
                    if e.get('command_uuid')==self.prompt_uuid:
                        if e.get('state')=='queued':self.ev._phase41='Claude Code 已排队'
                        if e.get('state')=='started':self.ev._phase41='Claude Code 已开始处理'
                    continue
                if isinstance(e,_BackgroundFrame) or _notification_result(e):
                    self._notification(e)
                    continue
                if typ=='conversation_reset':
                    # The reset identifies the old session. new_conversation_id
                    # is NOT the new session_id. Bind only after init + success.
                    owners=_user_message_ids(e) or self.additions.awaiting
                    prior=e.get('session_id')
                    fresh=e.get('new_conversation_id')
                    bound=self.session or self.fork_id or self.resume
                    if (len(owners)!=1 or not owners<=self.additions.awaiting
                            or getattr(self,'_reset_pending',False) or (bound and bound!=prior)):
                        _live_log(self.b,'invalid_native_receipt',task=self.label,kind=typ)
                        continue
                    if (not self.turn.desktop_proof
                            or not prior or not AcceptanceStore._valid_session(prior)
                            or not fresh or not AcceptanceStore._valid_session(fresh)):
                        raise Blocked('无法核对 Claude Code 的上下文重置事件。')
                    self._reset_binding=self.st.session
                    self._reset_pending=prior
                    self._reset_owner=next(iter(owners))
                    self.additions.begin_reset()
                    self.session=None
                    continue
                if typ=='system' and e.get('subtype')=='status' and isinstance(e.get('permissionMode'),str):
                    self.st.cli_mode=e['permissionMode']  # For example after the user approved a plan.
                if typ=='system' and e.get('subtype')=='init':
                    if getattr(self,'_reset_pending',False):
                        owners=_user_message_ids(e)
                        if not _valid_message_refs(e) or (owners and owners!={self._reset_owner}):
                            _live_log(self.b,'invalid_native_receipt',task=self.label,kind='init')
                            continue
                    self.initialize(e)
                    _journal_event(self,e)
                    self.ev._phase41='已确认会话，等待模型'
                    if not getattr(self,'_reset_pending',False) and command not in ('/context','/compact'):
                        with self.additions.lock:self.additions.ready=True
                        _front_offer(self)
                if typ in ('stream_event','assistant','user','result') and not self.session:
                    raise Blocked('未确认原生 CLI 会话。')
                if typ=='result' and e.get('session_id')!=self.session:raise Blocked('结果会话不匹配。')
                if between and (typ in ('stream_event','assistant','user','control_request','result') or
                                (typ=='system' and e.get('subtype')=='init')):
                    # A receipt alone is not another answer. Separate only
                    # when the CLI actually starts the next response.
                    self.turn.emit('\n\n')
                    between=False
                self.ev=outputs.select(e,self.additions.awaiting)
                self.ev.feed(e)
                if typ=='control_request':self.control(e)
                if typ!='result':continue
                result=e.get('result')
                ok=e.get('subtype')=='success' and not e.get('is_error')
                if self.additions.active:
                    _live_log(self.b,'addition_result',number=self.additions.active[1],ok=bool(ok))
                answered=_user_message_ids(e)
                # Keep ownership live until the display callbacks complete.
                # A disconnect while flushing still needs each tool receipt.
                for uid,ev in outputs.active.items():
                    if uid not in answered:continue
                    if ev is self.ev:continue
                    if ok:
                        extra=ev.finish('')
                        if extra:self.turn.emit(extra)
                    else:ev.finish_error(e)
                tail=self.ev.finish(result if isinstance(result,str) else '') if ok else ''
                settled=outputs.retire(answered,self.ev)
                for ev in settled:
                    _receipt_add(total,ev)
                    if ev is not self.ev:_receipt_other_rows(self,ev)
                self._no_public_text=ok and all(_receipt_missing_answer(ev,command) for ev in settled)
                committed=False
                if ok and getattr(self,'_reset_pending',False):
                    # A merged result can include an already failed input.
                    # Only a still-open owner can confirm this reset.
                    if self._reset_owner in answered and self._reset_owner in self.additions.awaiting:
                        _native_reset(self)
                        self._reset_pending=False
                        self.additions.commit_reset()
                        committed=True
                done=self.additions.finish_result(ok,answered)
                _receipt_result(self,ok,done,total)
                if not done:_d41_settled(self)
                _live_log(self.b,'native_result',ok=bool(ok),task=self.label,final=done,
                          tools=total['tools'],completed=total['completed'],errors=total['errors'])
                if not ok:
                    error=self.ev.finish_error(e)
                    if done:raise Blocked(error)
                    # Other messages are already on the same pipe. Report
                    # this failure without interrupting their own results.
                    self.turn.emit(error)
                    between=True
                    continue
                if committed and self._no_public_text:
                    self._no_public_text=False
                    self.turn.emit(_RESET_DONE)
                if tail:self.turn.emit(tail)
                if command=='/compact' and done:
                    for ev in settled:
                        if ev.compacted:self.turn.emit(ev.compact_text())
                if self._no_public_text:
                    limited=self.ev.limited or e.get('stop_reason')=='max_tokens'
                    _live_log(self.b,'native_empty_answer',task=self.label,token_limit=limited)
                    reason='已达到输出上限，' if limited else ''
                    self.turn.emit('Claude Code '+reason+'未返回正文。')
                if done:return
                between=True
        finally:
            self.native_result_received=done
            self.additions.close(self.turn)
            try:
                # Transport faults close the unusable channel. Only a
                # cancellation requests a native interrupt.
                if not done and (self.turn.cancel.is_set() or self.turn.refused) and not getattr(self.b,'closed',False):
                    self.stop()
            finally:
                try:
                    self._release_channel()
                except Exception as exc:
                    # Cleanup is separate from the authoritative native result
                    # (or the original exception if delivery was interrupted).
                    _live_log(self.b,'native_cleanup_failed',cause=type(exc).__name__)
                    self._cleanup_failed=True
                    if done and getattr(self,'_receipt_success',False):
                        self.turn.emit('\n\nClaude Code 已完成，桥接清理进程时出现异常。请核对后台进程。')
