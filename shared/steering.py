def _task_progress(b,sid,rid,out,st,mid=''):
    if (mid or st.meta or (_WIN_ORIGIN and isinstance(out,Output))) and not _real_desktop(sid,rid,st.meta,out,b):raise Blocked('未核实本次任务查询。')
    _scope(st,b)
    with st.io:
        token=(rid,'user',mid)
        if token in st.seen:return '该查询已处理，请重新发送「/wb 任务进度」。'
        _claim_input(st,token)
        inbox,key=_inbox(b,st)
        ready=inbox.get(key)
        if ready:
            if ready.get('realtime'):
                msg='实时对话已结束，发送「/wb 查看回复」读取结果。'
                if ready['receipt']:msg+='\n\n'+_receipt_text(ready['receipt'])
                return msg
            msg='后台任务已结束 · 用时 '+str(ready['elapsed'])+' 秒。发送「/wb 接回任务」查看结果。'
            if ready['receipt']:msg+='\n\n'+_receipt_text(ready['receipt'])
            return msg
        t=st.current
        if t and t.stale_tool() and not t.cancel.is_set():
            return '上张工具卡已失效，请发送「/wb 接回任务」查看后续回复或审批。'
        if t and t.front_finished.is_set() and _front_current(t,t.front_card):
            return '本轮已结束。请在插话卡中点「继续看回复」或发送「/wb 接回任务」查看结果。'
        if not t or not t.thread.is_alive():
            return '当前没有正在运行的任务。'+(('\n\n'+_receipt_text(st.receipt)) if st.receipt else '')
        job=getattr(t,'job',None)
        lane=getattr(job,'additions',None) or getattr(t,'lane',None)
        elapsed=int(time.monotonic()-t.started)
        lines=[('后台' if t.detached else '前台')+' · '+str(elapsed)+' 秒']
        if getattr(st,'activity',None):lines.append('任务 '+st.activity.tag)
        if t.cancel.is_set():lines.append('正在停止。')
        elif t.waiting():
            lines.append('等待'+t.card_title+'。')
            if getattr(t,'draft',None):lines.append(t.draft.progress()+' · /wb 答题草稿')
            if not t.detached and getattr(t,'reply_kind','')=='feedback' and t.reply_key:
                lines.append('如需拒绝并说明原因，可发送「/wb 反馈 '+t.reply_key+' 文字」。')
        elif not getattr(job,'session',None):lines.append('正在准备 Claude Code 会话。')
        else:
            ev=job.ev
            lines.append('Claude Code 正在处理 · 本次工具请求 '+str(len(ev.uses))+' · 已返回 '+str(len(ev.results)))
        if job and hasattr(getattr(job,'ev',None),'_tools41'):
            ev=job.ev
            if not t.cancel.is_set() and not t.waiting():
                lines.append('当前阶段 · '+ev._phase41)
            if getattr(ev,'rate_status',''):lines.append('Claude Code · '+ev.rate_status)
            lines.extend(_d41_rows(ev,4))
        if lane:
            with lane.lock:
                if lane.seq:
                    waiting=sum(text is None for _,text in lane.pending.values())
                    unsent=len(lane.pending)-waiting+lane.unsent
                    waiting+=getattr(lane,'unconfirmed',0)
                    total=lane.seq-lane.removed
                    lines.append(f'追加已接收 {total-waiting-unsent} / {total} · 待确认 {waiting} · 未提交 {unsent} · /wb 队列')
                    if lane.removed:lines.append(f'已撤回 {lane.removed} 条')
        if t.detached and not t.recovering and getattr(t,'rt_mode',None)=='main':lines.append('发送「/wb 查看回复」接收输出和审批，或发送「/wb 停止本轮」。')
        elif t.detached:lines.append('发送「/wb 接回任务」查看输出并处理卡片，或发送「/wb 停止任务」。')
        return '\n\n'.join(lines)


def _rt_claim(b,st,rid,proof,can_ask,prompt,key,mark,out,command):
    # Hold the same transfer lock as _background_end until exactly one
    # response consumer owns the original stream or its completed buffer.
    with st.io:
        inbox,index=_inbox(b,st)
        ready=inbox.get(index)
        t=st.current
        live=bool(t and getattr(t,'rt_mode',None)=='main' and t.detached and not t.recovering)
        finished=bool(ready and ready.get('realtime'))
        if not live and not finished:
            if command in _RT_VIEW and command!=_PICKUP and not t and not ready:
                raise Blocked('当前没有待查看的实时回复。')
            return None
        if not proof or not can_ask:
            raise Blocked('实时对话需要原 WorkBuddy 主聊天框和可用的审批通道。')
        if live and finished:raise Blocked('暂存结果状态冲突，未发出新要求。')
        expected=t.rt_scope if live else ready['rt_scope']
        if _rt_scope(st,b)!=expected or (finished and not _reply_matches(b,st,ready)):
            raise Blocked('目录、会话或权限已变化，未接回原回复。')
        view=command in _RT_VIEW
        stop=command==_FRONT_STOP
        text=''
        # Check tool state first. Typed text, even an exact approval label,
        # must never be treated as consent here.
        needs_review=live and (t.pending or t.job.waiting_on or getattr(t,'in_review',False))
        if not (view or stop):
            # Leave the stream and request id untouched. A later pickup
            # handles any real card, never the text of this follow-up.
            if needs_review:
                return None,('已进入工具步骤，未提交新要求，也未中断任务。请先发送「/wb 查看回复」处理输出和审批，再发送新消息。',None)
            if finished and not ready['rt_safe']:
                return None,('上轮未确认完成，未提交新要求。请先发送「/wb 查看回复」核对结果，再发送新消息。',None)
            text=_front_prompt(prompt)
        # No request has been delivered if the spool cannot be read. A
        # successful read stays cached even if committing the key fails.
        if finished:
            if getattr(st,'pickup_writer',None):raise Blocked('上一条回复正在写出，请稍后重试。')
            if view or stop:
                return None,_pickup_reply(st,inbox,index,ready,key,mark,out,stop=stop)
            prior=_ready_text(ready,continuing=True)
        _claim_input(st,key)
        if live:
            t.rid=rid
            t.detached=False
        else:
            st.receipt=ready['receipt']
            # The CLI returned before the draft arrived. Preserve its reply,
            # including a native failure, then start the new input once.
            if out:out.check()
            nxt=Turn(b,st,rid,text,can_ask,plain=True)
            nxt.carried_failures=ready.get('failures','')
            nxt.prior_journals=(*ready.get('prior_journals',()), ready.get('journal'))
            nxt.desktop_proof=proof
            nxt.front_follow=True
            st.current=nxt
            try:nxt.thread.start()
            except BaseException:
                st.current=None
                raise
            del inbox[index]
            _live_log(b,'realtime_follow',interrupted=False)
            return nxt,prior+'\n\n' if prior else ''
    if view:
        _live_log(b,'realtime_view')
        return t,''
    if stop:
        if not t.front_finished.is_set():t.cancel.set()
        _live_log(b,'realtime_stop')
        return t,''
    try:return _rt_update(t,text,proof,out)
    except BaseException:
        _recover_stream(t,'')
        raise

def _background_route(b,st,rid,proof,can_ask,prompt,key,mark,out=None):
    # The enclosing state.lock excludes another pickup and another new turn.
    with st.io:
        inbox,index=_inbox(b,st)
        ready=inbox.get(index)
        t=st.current
        live=t is not None and getattr(t,'detached',False)
        if prompt!=_PICKUP:
            if ready or live:
                raise Blocked('有后台任务待接回。请发送「/wb 接回任务」查看结果或审批，「/wb 任务进度」查看状态。')
            return None
        if not (live or ready) and t and t.stopped_card:
            # An explicit pickup can arrive before the worker finishes stopping.
            if not proof:raise Blocked('未核实接回请求的来源。')
            _scope(st,b)
            _claim_input(st,key)
            t.rid=rid
            t.stopped_card=False
            return t
        if not (live or ready):
            recovered=_durable_pickup(b,st,proof,key,out)
            if recovered is not None:return recovered
            _claim_input(st,key)
            raise Blocked('当前没有待接回的后台任务。')
        if not proof:raise Blocked('未核实接回请求的来源。')
        _scope(st,b)
        if ready is not None:
            if not _reply_matches(b,st,ready):
                raise Blocked('后台任务与当前目录、会话或权限不一致，未返回结果。')
            return _pickup_reply(st,inbox,index,ready,key,mark,out)
        if t.can_ask and not can_ask:raise Blocked('请在支持审批卡片的主聊天框接回任务。')
        _claim_input(st,key)
        t.rid=rid
        t.detached=False
        return t


_FRONT_VIEW='继续看回复'
_FRONT_STOP='停止本轮'

def _front_prompt(text):
    # Treat input only as a plain native message, never a bridge command
    # or a tool permission.
    if not _valid_text(text) or _control_prefix(text):
        raise Blocked('请在「/wb 可插话」后填写普通文字需求。')
    return text

def _front_offer(job):
    t=job.turn
    if (not getattr(t,'front_enabled',False) or t.detached or t.pending or t.refused or t.cancel.is_set()
            or not t.can_ask or not job.session or t.st.session!=job.session
            or job.ev.uses or job.seen or job.additions.seq):return
    t.front_enabled=False
    t.front_scope=(job.session,job.folder)
    if getattr(t,'realtime',False):
        t.rt_scope=_rt_scope(t.st,t.bridge)
        if t.rt_mode=='main':
            t.events.put(('realtime',None))
            return
    _front_card(t)

def _front_card(t):
    t.front_card=card('前台插话','在下方输入新消息，可直接追加到当前对话。Claude Code 会继续处理已收到的内容。',[
        (_FRONT_VIEW,'显示回复，继续接收输出和审批。'),(_FRONT_STOP,'停止本轮，不提交新要求。')])
    t.events.put(('front',t.front_card))
    _live_log(t.bridge,'front_open',task=t.job.label)

def _front_current(t,question):
    return (t is not None and question is not None and getattr(t,'front_card',None)==question
            and not t.cancel.is_set())

def _front_matches(t):
    job=t.job
    return (t.st.current is t and t.st.session==job.session
            and t.front_scope==(t.st.session,_scope(t.st,t.bridge))
            and (not getattr(t,'realtime',False) or t.rt_scope==_rt_scope(t.st,t.bridge))
            and not t.pending and not t.refused and not getattr(t,'in_review',False)
            and not job.waiting_on)

def _front_reply(t,body,proof,out):
    # Separate from Turn.pending: the worker may independently ask a real
    # question while this UI is open. No feedback ever goes into t.wait.
    job=t.job
    if t.desktop_proof and not proof:raise Blocked('未验证插话来源。')
    choice=None
    if _front_current(t,t.front_card):
        choice=_card_choice(SimpleNamespace(pending=t.front_card,reply_kind='front'),body)
    t.front_card=None
    if choice==_FRONT_VIEW:
        _live_log(t.bridge,'front_continue',task=job.label)
        return t,''
    if choice==_FRONT_STOP:
        _live_log(t.bridge,'front_stop',task=job.label)
        if t.thread.is_alive() and not t.front_finished.is_set():t.cancel.set()
        return t,'已请求停止本轮。\n\n' if t.cancel.is_set() else '本轮已经完成。\n\n'
    if not isinstance(choice,_Answer):
        return t,'插话卡已失效或回复无法核实，未提交新要求。\n\n'
    try:text=_front_prompt(choice.text)
    except Blocked:return t,'插话只接受普通文字，未授权或提交新要求。\n\n'
    return _rt_update(t,text,proof,out)

_RT_VIEW=('查看回复',_PICKUP)
_RT_NOTICE=('实时对话已开始。输入普通消息可追加到当前对话，已有消息继续处理。'
            '发送「/wb 查看回复」接收输出和审批，「/wb 任务进度」查询状态，「/wb 停止本轮」中断。'
            '请主动查看回复并处理待审批请求。')

def _rt_scope(st,b):
    folder=_scope(st,b)
    if not _real_active(st):AcceptanceStore._private(folder)
    return (st.session,folder,_identity(folder))

def _rt_update(t,text,proof,out):
    # Called only after a verified card answer or a fresh, consumed desktop
    # request. Never interpret the new text as a response to an actual tool.
    job=t.job
    if t.cancel.is_set() or not _front_matches(t):
        return t,'状态已变化或已进入工具步骤，未提交插话。请先核对本轮输出和审批。\n\n'
    if out:out.check()
    if not t.front_finished.is_set():
        # A live follow-up is a user packet on the same pipe. The queue
        # seals under its own lock when the last native result arrives.
        submitted,notice=job.additions.submit(text)
        if submitted is None:return t,notice+'\n\n'
        if submitted:
            if t.realtime and not t.pending and not job.waiting_on:
                t.rt_mode='cards'
                _front_card(t)
            return t,''
        # This card was issued only after the queue opened. Once sealed,
        # let its owner finish publishing the receipt before checking it.
        t.thread.join()
    if not _received_result(t) or not _front_matches(t) or t.bridge.closed or getattr(t.bridge,'restart',None):
        return t,'未核实会话状态，未发送新内容。\n\n'
    nxt=Turn(t.bridge,t.st,t.rid,text,t.can_ask,plain=True)
    nxt.prior_journals=(*t.prior_journals,getattr(t,'journal',None))
    nxt.desktop_proof=proof
    nxt.front_follow=True
    try:previous,nxt.carried_failures=_pending_reply(t.events)
    except (OSError,ValueError):
        _recover_stream(t,'')
        raise Blocked('暂存回复读取失败，未提交新要求。请检查本机存储后重新发送「/wb 接回任务」。') from None
    t.st.current=nxt
    try:nxt.thread.start()
    except BaseException:
        t.st.current=t
        if nxt.carried_failures:t.events.put(('failures',nxt.carried_failures))
        _recover_stream(t,previous)
        raise
    _live_log(t.bridge,'front_follow',task=job.label)
    return nxt,previous+'\n\n' if previous else ''
