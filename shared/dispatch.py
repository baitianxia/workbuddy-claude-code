class One(_TaskHost):
    """Route one desktop message. Only the native event stream ends a normal turn."""

    def dispatch(self,headers,body,out=None):
        if not isinstance(body,dict) or not bridge_id(body.get('model')):raise Blocked(model_hint())
        raw=body.get('messages')
        if not isinstance(raw,list) or not raw or not all(isinstance(x,dict) for x in raw):raise Blocked('无有效消息')
        h={k.lower():v for k,v in headers.items()}
        if h.get('x-agent-type','main').lower()!='main' or 'x-conversation-id' not in h:
            return '本地 Claude Code 已就绪。请在主聊天框新建任务。',None
        sid=_header(headers,'x-conversation-id')
        rid=_header(headers,'x-conversation-request-id')
        last=raw[-1]
        role=last.get('role')
        if role not in ('user','tool'):raise Blocked('不支持的消息类型')
        meta=project_meta(body)
        if _WIN_ORIGIN and isinstance(out,Output):
            _,meta,_=_windows_request(sid,rid,meta,out,self)

        with self.guard:
            if self.closed:raise Blocked('入口已关闭')
            self._adopt_store()
            # A task keeps the folder it started with, also when it had none.
            if sid not in self.states and getattr(self,'live',False) and getattr(self,'store',None) and meta:
                if self.store.chat_bound(sid,self.model):meta=None
            if sid in self.states and self.states[sid].meta is None and getattr(self,'live',False):
                meta=None
            state=self._task_state(sid,role,meta,out)

        if role=='user' and state.meta==meta:
            mid=_message_id(headers)
            prompt=route(body,headers)[2]
            special=_bridge_command(prompt)
            action=re.split(r'[:：\s]',special,maxsplit=1)[0]
            if action in _QUEUE_COMMANDS:
                return _manage_queue(self,sid,rid,out,state,special,mid),None
            if special=='后台通知':return _activity_read(self,sid,rid,out,state,mid),None
            if special=='并行任务':
                return _parallel_query(self,state,sid,rid,out,mid),None
            if special=='消息状态':return _delivery_status(self,sid,rid,state,out,mid),None
            if special=='任务进度':
                return _task_progress(self,sid,rid,out,state,mid),None
            aside=_BTW.fullmatch(special)
            if aside and state.current and state.current.thread.is_alive():
                return _btw_beside(self,sid,rid,out,state,aside[1] or '',mid),None
            add=_ADD.fullmatch(special)
            delayed=bool(add and state.current is None and getattr(state,'_late39',None))
            if add and not delayed:return _enqueue(self,sid,rid,out,state,add[1],
                                   not special.startswith('即时追加'),mid),None
            if special=='停止任务':
                return self.stop_message(sid,rid,out,state,mid),None

        if not state.lock.acquire(blocking=False):raise Blocked('同一会话仍在处理上一轮，请稍等。')
        try:
            if self.closed or getattr(self,'restart',None):raise Blocked('入口正在重启，请稍后重试。')
            proof=self._verify_origin(state,sid,rid,meta,role,last,out)
            callid=last.get('tool_call_id','') if role=='tool' else ''
            if not isinstance(callid,str) or len(callid)>160:raise Blocked('调用编号无效')
            key=(rid,role,callid)
            if role=='user':
                if getattr(self,'live',False) and '<image_local_path>' in prompt:
                    _live_log(self,'image_transport',caption=bool(prompt.split('</image_local_path>')[-1].strip()))
                if not prompt or '\x00' in prompt:raise Blocked('请检查输入内容。')
                task=_task_input(special)
                mark=digest(prompt)
            else:
                mark=_callback_mark(raw[-2:])
            can_ask=any(isinstance(t,dict) and isinstance(t.get('function'),dict)
                        and t['function'].get('name')=='AskUserQuestion' for t in body.get('tools') or [])
            if role=='user':
                # WorkBuddy can reuse a request ID across distinct submissions.
                # No user or assistant history participates in routing or replay.
                if not proof:mid=''
                key=(rid,role,mid)
                if add:
                    if not _late_addition(self,state,proof,can_ask,add[1],sequential=special.startswith('追加指令')):
                        return _enqueue(self,sid,rid,out,state,add[1],not special.startswith('即时追加'),mid),None
                    prompt=add[1]
                    special=''
                    task=None
            reading=role=='user' and (special in _RT_VIEW or special==_FRONT_STOP)
            with state.io:
                # The dispatch lock ends before the HTTP writer flushes. Don't
                # let a second reader or a realtime follow-up take its reply.
                if reading and (getattr(state,'pickup_writer',None) or getattr(state,'reply_writers',None)):
                    raise Blocked('上一条回复正在写出，请稍后重试。')
            if key in state.done:
                answer=self._cached(state,key,mark,proof)
                # A hot reload may retain a previous reply cache. Only a
                # pending card is replayable; text must still be unread.
                if not reading or answer[1]:return answer
            if key in state.seen or key in state.done:
                # The client repeats a request whose reply stream broke. It
                # continues with that reply. Nothing is submitted again.
                if proof:
                    with state.io:
                        retry=_retry_pickup(self,state,key,mark,out,special if role=='user' else '')
                        if retry is not None:return retry
                        turn=state.current
                        again=(turn and turn.detached and turn.recovering and (can_ask or not turn.can_ask)
                               and getattr(turn,'pickup_request',None)==(key,mark))
                        if again:turn.rid,turn.detached=rid,False
                    if again:return self._read_reply(state,turn,key,mark,'',out,reading)
                raise Blocked('操作已处理或已取消，请勿重复提交。')
            turn=state.current
            lead=''
            resume=False
            if role=='user' and action in _DRAFT_COMMANDS:
                answer=_draft_action(self,state,turn,proof,can_ask,key,special)
                if answer is not None:return answer,None
                resume=True
            if role=='user' and turn and not resume:
                with state.io:
                    if turn.cancel.is_set():turn.shown_tool=None
                    front_pickup=not turn.detached and special==_PICKUP and _front_current(turn,turn.front_card)
                    if front_pickup or turn.stale_tool():
                        if special!=_PICKUP:raise Blocked('上张工具卡已失效。请发送「/wb 接回任务」查看后续回复或审批。')
                        if not can_ask:raise Blocked('请在提供后续审批通道的聊天框接回任务。')
                        if turn.desktop_proof and not proof:raise Blocked('未验证接回请求的来源。')
                        _scope(state,self)
                        _claim_input(state,key)
                        turn.rid=rid
                        turn.front_card=turn.shown_tool=None
                        resume=True
            if role=='user' and not resume and special=='取消当前审批':
                # Consume even a no-op, so a delayed retry cannot cancel a future card.
                _claim_input(state,key)
                with state.io:
                    waiting=turn and turn.waiting()
                    native=waiting and getattr(turn.job,'waiting_on',None)
                    if native and not turn.detached and not can_ask:
                        raise Blocked('当前消息没有提供后续审批通道，未取消。请开启工具调用后重试。')
                    if waiting:_live_log(self,'card_cancelled')
                    if not waiting:
                        answer=('当前没有待处理的审批或选择。',None)
                    elif native:
                        # The native request may be behind a visible front card.
                        # Deny just this request and keep receiving the same CLI.
                        turn.resume_card(turn.rid if turn.detached else rid,None)
                        if turn.detached:
                            answer=('已取消本次操作。发送「/wb 接回任务」查看后续回复。',None)
                        else:
                            resume=True
                    else:
                        turn.cancel.set()
                        answer=('已取消当前审批或选择，未授权该操作。',None)
                if not resume:
                    state.done[key]=(mark,answer)
                    while len(state.done)>32:state.done.popitem(last=False)
                    return answer
            if role=='user' and not resume:
                rt=_rt_claim(self,state,rid,proof,can_ask,prompt,key,mark,out,special)
                if rt is None:pickup=_background_route(self,state,rid,proof,can_ask,special,key,mark,out)
                else:
                    pickup,lead=rt
                    if pickup is None:return lead
                if type(pickup) is tuple:return pickup
                with state.io:
                    note=None if pickup else _note_for(turn,special)
                    if note:
                        if not can_ask:raise Blocked('当前消息没有提供后续审批通道。')
                        if turn.stale_tool():
                            raise Blocked('原卡片已失效，请先接回任务。')
                        _claim_input(state,key)
                        turn.resume_card(rid,note)
                if pickup:turn=pickup
                elif not note:
                    if turn:
                        if turn.shown_tool is not None:raise Blocked('请先处理当前卡片或发送「/wb 接回任务」。')
                        if getattr(turn,'front_card',None) and _front_current(turn,turn.front_card):
                            raise Blocked('请先处理前台插话卡或发送「/wb 接回任务」。')
                        if turn.waiting():raise Blocked('请先处理当前审批或选择框，也可发送「/wb 停止任务」。')
                        # A second request is not an interrupt. Only wait for
                        # cleanup if an explicit stop was already requested.
                        if turn.thread.is_alive() and not turn.cancel.is_set():
                            raise Blocked('上一轮仍在运行，本条未发送。可等待完成，用「/wb 追加指令 新要求」排队，或用「/wb 停止任务」中断。')
                        turn.thread.join(6)
                        if turn.thread.is_alive():raise Blocked('正在结束前一轮，请稍候。')
                    if special!=_WB_STATUS:
                        state._late39=None
                    turn=Turn(self,state,rid,special or prompt,can_ask,plain=not special,task=task)
                    turn.accepts_addition=not special
                    if _WIN_ORIGIN:_project_notice(turn,state,meta,special,out)
                    if add:turn.front_late=True
                    turn.desktop_proof=proof
                    bg=task and task.action=='后台任务'
                    if bg:
                        if not task.text:return '请发送「/wb 后台任务 具体需求」。',None
                        _background_begin(turn,task.text)
                    state.current=turn
                    _claim_input(state,key)
                    if not turn.diagnostic:
                        with state.io:
                            for writer in getattr(state,'reply_writers',()):writer.superseded=True
                    turn.thread.start()
                    if proof and not turn.diagnostic:_watch_client_stop(turn,sid)
                    if bg:return _BG_NOTICE,None
            elif role=='tool' and getattr(turn,'front_card',None) and not turn.detached:
                if turn.rid!=rid or turn.front_card['id']!=callid:
                    raise Blocked('插话卡与当前会话或轮次不匹配，未执行。')
                state.seen.add(key)
                try:turn,lead=_front_reply(turn,body,proof,out)
                except BaseException:
                    _recover_stream(turn,'')
                    raise
            elif role=='tool':
                lead=self._tool_callback(state,turn,rid,callid,key,body,can_ask)
            return self._read_reply(state,turn,key,mark,lead,out,reading)
        finally:state.lock.release()

    def _verify_origin(self,state,sid,rid,meta,role,last,out):
        proof=_real_desktop(sid,rid,meta,out,self) if meta or (_WIN_ORIGIN and isinstance(out,Output)) else False
        # A failed Windows attestation can clear metadata. A chat-only
        # desktop card still belongs to its original client, even without
        # a project. Text controls may not bypass the callback check.
        protected=getattr(state,'desktop_bound',False) or getattr(state.current,'desktop_proof',False)
        if (role=='tool' and protected and state.meta!=meta) or (not proof and (_real_active(state) or protected)):
            # A lost callback signature cannot approve, deny, or
            # interrupt. Retire that card and require a verified pickup.
            with state.io:
                t=state.current
                if (role=='tool' and t and t.desktop_proof and t.rid==rid
                        and not t.detached and t.waiting()
                        and t.pending['id']==last.get('tool_call_id')):
                    t.defer_card()
            _live_log(self,'real_proof_missing',stage=role)
            raise Blocked('未核实本次 WorkBuddy 请求来源，本次请求未转发。如有待处理的审批，请在原任务发送「/wb 接回任务」。')
        if state.meta!=meta:raise Blocked('会话项目已改变，请新建任务。')
        if role=='user' and meta and not proof:
            _live_log(self,'real_candidate',verified=False,sid=digest(sid)[:8])
        if proof:state.desktop_bound=True
        return proof

    def _cached(self,state,key,mark,proof):
        role=key[1]
        old,answer=state.done[key]
        if old!=mark:
            _live_log(self,'request_conflict',role=role,verified=bool(proof))
            if role=='tool':raise Blocked('这张卡已处理，新的选择未提交。')
            raise Blocked('请求编号与已处理的消息不一致。本条未转发，请在原任务重新发送。')
        if answer[1] and not _front_current(state.current,answer[1]) and (not state.current or getattr(state.current,'deferred_card',None) is answer[1] or state.current.pending!=answer[1] or not state.current.waiting()):
            raise Blocked('这张卡已使用或已失效。')
        return answer

    def _tool_callback(self,state,turn,rid,callid,key,body,can_ask):
        lead=''
        with state.io:
            if getattr(turn,'detached',False) and not turn.reattach(rid,callid):
                raise Blocked('请先发送「/wb 接回任务」，再处理审批。')
            shown=getattr(turn,'shown_tool',None)
            expected=shown or getattr(turn,'pending',None)
            if not expected or turn.rid!=rid or expected['id']!=callid:
                raise Blocked('审批与当前会话或轮次不匹配，未执行。')
            # A result or withdrawal can arrive independently of st.io.
            # Use one snapshot here; _claim_response rechecks before send.
            waiting=turn.waiting()
            if shown is not None and (shown is not turn.pending or not waiting):
                # The CLI moved on while WorkBuddy displayed this card.
                # Ignore its selection and return the next card or result.
                _scope(state,self)
                state.seen.add(key)
                turn.shown_tool=None
            elif not waiting:
                raise Blocked('审批已取消或请求已结束，未执行。')
            else:
                selected,cancelled,partial=_card_reply(turn,body)
                _log_card_return(self,turn,selected)
                try:state.seen.add(key)
                except (Blocked,OSError,ValueError):
                    if not turn.desktop_proof:raise
                    turn.defer_card()
                    raise Blocked('审批回执未能保存，未转交。请恢复存储后发送「/wb 接回任务」。') from None
                if (selected is None and getattr(turn.job,'waiting_on',None)
                        and not cancelled):
                    if getattr(turn,'draft',None):turn.draft.preserve(partial)
                    if turn.desktop_proof:
                        turn.defer_card()
                        raise Blocked('无法核实卡片回复，未授权或提交答案。请在原任务发送「/wb 接回任务」。')
                    turn.resume_card(rid,_ToolDenied('无法核实卡片回复，未授权或提交答案。'))
                else:turn.resume_card(rid,selected)
        return lead

    def _read_reply(self,state,turn,key,mark,lead,out,reading):
        turn.pickup_request=(key,mark)
        parts=[lead] if lead else []
        try:
            if lead and out:out.emit(lead)
            while True:
                if out:out.check()
                try:kind,value=turn.events.get(timeout=.12)
                except queue.Empty:continue
                if kind=='thinking':
                    if isinstance(out,Output):
                        if value=='resume':out.resume_thinking()
                        else:out.thinking()
                    continue
                if kind=='thought':
                    if isinstance(out,Output):out.thought(value)
                    continue
                if kind=='thinking_end':
                    if isinstance(out,Output):out.end_thinking()
                    continue
                if kind=='progress':
                    if isinstance(out,Output):out.progress(value)
                    continue
                if kind=='text':
                    parts.append(value)
                    if out:out.emit(value)
                else:
                    if kind=='end':
                        state.current=None
                        # A reasoning-only stream looks empty to WorkBuddy.
                        # Use the verified native receipt for tool-only turns.
                        if (turn.job and getattr(turn.job,'native_result_received',False)
                                and not any(part.strip() for part in parts)
                                and state.receipt and state.receipt.get('ok')):
                            summary=_receipt_text(state.receipt)
                            parts.append(summary)
                            # Recovery restores parts even if this write fails.
                            if out:out.emit(summary)
                    elif kind=='realtime':
                        with state.io:
                            if (turn.front_finished.is_set() or turn.cancel.is_set()
                                    or turn.pending or turn.job.ev.uses or turn.job.seen):continue
                            turn.detached=True
                        if out:out.emit(_RT_NOTICE)
                        parts.append(_RT_NOTICE)
                        _live_log(self,'realtime_open',task=turn.job.label)
                    elif kind=='front':
                        with state.io:
                            if not _front_current(turn,value):continue
                            if turn.pending or turn.job.ev.uses or turn.job.seen:
                                turn.front_card=None
                                continue
                            turn.shown_front=True
                    elif kind=='question':
                        with state.io:
                            if turn.pending is not value or not turn.waiting():continue
                            if getattr(turn,'deferred_card',None) is value:
                                turn.deferred_card=None
                                turn.pending=value=copy(value)
                                value['id']='call_'+secrets.token_hex(12)
                            if getattr(turn.job,'waiting_on',None):turn.shown_tool=value
                    answer=(''.join(parts),value if kind in ('question','front') else None)
                    break
        except BaseException:
            _recover_stream(turn,''.join(parts))
            raise
        if getattr(self,'store',None):
            try:self.store.save(state)
            except (Blocked,OSError,ValueError):
                # Never replace an already received result with a local
                # persistence error or retire an undelivered tool card.
                if kind=='end' and getattr(turn.job,'native_result_received',False):
                    if not getattr(turn.job,'_session_save_warned',False):
                        warning='\n\n桥接未能保存本轮状态，重启前请核对会话记录。'
                        answer=(answer[0]+warning,None)
                        if out:
                            try:out.emit(warning)
                            except (Cancelled,OSError):
                                _recover_stream(turn,answer[0])
                                raise
                else:
                    if kind in ('question','front'):_recover_stream(turn,answer[0],answer[1])
                    error='桥接未能保存本次状态。请检查本机存储。'
                    if turn.desktop_proof and kind in ('question','front','realtime'):
                        error+='恢复后请在原任务发送「/wb 接回任务」。'
                    # The HTTP handler only sends the full answer on an empty stream.
                    if isinstance(out,Output) and out.parts:out.emit('\n\n'+error)
                    raise Blocked(error) from None
        # The writer owns the answer until its flush succeeds or it is
        # transferred to pickup. A retry must never race that writer.
        state.done[key]=(mark,answer if kind!='end' or turn.diagnostic else ('',None))
        _delivery_ack(out,getattr(turn,'journal',None) if kind=='end' else None,turn.prior_journals)
        if not isinstance(out,Output):turn.prior_journals=()
        if isinstance(out,Output) and kind in ('end','question','front'):
            if kind=='end' and reading:out.begin_pickup(state)
            if kind=='end' and not turn.diagnostic:out.begin_reply(turn)
            out.delivery=(turn,key,answer)
        if kind=='end' and state.current is None:
            _late_remember(self,state,turn)
        while len(state.done)>32:state.done.popitem(last=False)
        return answer
