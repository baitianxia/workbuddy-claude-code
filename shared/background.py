class _BufferedText:
    """Coalesce queued text; spill only inside the private per-task directory."""
    def __init__(self,folder):
        self.folder=folder
        self.tail=bytearray()
        self.file=None
        self.saved=0
        self.memory_only=not folder

    def append(self,text):
        self.tail.extend(text.encode('utf-8'))
        if self.memory_only or len(self.tail)<=_BG_LIMIT:return
        try:
            if self.file is None:
                AcceptanceStore._private(self.folder)
                # Anonymous on POSIX, delete-on-close on Windows.
                self.file=tempfile.TemporaryFile(dir=self.folder,buffering=0)
            if self.file.write(self.tail)!=len(self.tail):raise OSError()
            self.saved+=len(self.tail)
            self.tail.clear()
        except (OSError,Blocked):
            # The entire uncommitted chunk is still in tail, including
            # any partial write. A full disk must not interrupt the CLI.
            self.memory_only=True

    def text(self):
        if not self.saved:return self.tail.decode('utf-8')
        self.file.seek(0)
        data=self.file.read(self.saved)
        if len(data)!=self.saved:raise OSError('incomplete temporary output')
        return (data+self.tail).decode('utf-8')

    def __del__(self):
        if self.file is not None:
            with contextlib.suppress(OSError):self.file.close()

class _ReplyQueue(queue.Queue):
    # Native cards stay in order with their previews. Only the local
    # steering control precedes unread output. Cards never enter a file.
    def __init__(self,folder):
        super().__init__()
        self.folder=folder

    def _put(self,item):
        kind,value=item
        if kind=='front':
            # WorkBuddy folds text preceding a steering card into progress.
            # Keep unread output together until the user opens the reply.
            self.queue.appendleft(item)
        elif kind=='buffer':
            if not self.queue or self.queue[-1][0]!='buffer':
                self.queue.append(('buffer',_BufferedText(self.folder)))
            self.queue[-1][1].append(value)
        else:super()._put(item)

    def _get(self):
        kind,value=self.queue[0]
        if kind in ('failures','stopped'):
            self.queue.popleft()
            return 'text',value
        if kind!='buffer':return super()._get()
        text=value.text()
        self.queue.popleft()
        return 'text',text

    def discard(self):
        with self.mutex:self.queue.clear()

    def unread(self):
        # Status and progress are only ever shown live.
        with self.mutex:
            try:return any((value.text() if kind=='buffer' else value).strip()
                           for kind,value in self.queue if kind in ('buffer','text','failures'))
            except (OSError,ValueError):return True  # Report it when it is read.

    def skip_card(self,question):
        # WorkBuddy has the card, and so everything in front of it.
        with self.mutex:
            place=next((i for i,item in enumerate(self.queue) if item[0]=='question' and item[1] is question),-1)
            for _ in range(place+1):self.queue.popleft()

    def restore(self,text,question):
        with self.not_empty:
            if question:self.queue.appendleft(('question',question))
            if text:
                saved=_BufferedText(self.folder)
                saved.append(text)
                self.queue.appendleft(('buffer',saved))
            self.not_empty.notify()

def _pending_reply(events):
    # Snapshot the completed stream before consuming anything. If a
    # temporary file is unreadable, a retry still owns the whole reply.
    with events.mutex:
        text=''.join(value.text() if kind=='buffer' else value
                     for kind,value in events.queue if kind in ('buffer','text','stopped'))
        failures=''.join(value for kind,value in events.queue if kind=='failures')
        events.queue.clear()
        return text,failures

def _recover_stream(t,text,question=None,key=None):
    # This is a transport failure, not a user interrupt. Only an attested
    # desktop can leave work pending or retrieve it, in the same binding.
    st=t.st
    with st.io:
        if not getattr(t,'desktop_proof',False):
            # No trusted pickup route. Drain the CLI to its own result,
            # with no output replay or further interaction on this stream.
            t.output_lost=True
            t.can_ask=False
            t.shown_tool=t.front_card=None
            t.events.discard()
            if t.front_finished.is_set() and st.current is t:st.current=None
            return
        if t.diagnostic:
            # A failed status query must not take the only pickup slot while
            # a native reply is being sent or is already awaiting pickup.
            # Completed queries remain replayable by their own request ID.
            inbox,index=_inbox(t.bridge,st)
            if getattr(st,'reply_writers',None) or index in inbox:return
        if key is not None:st.done.pop(key,None)
        st._late39=None
        if t.client_stopped:
            # The reader noticed the closed stream after the recorded stop.
            t.events.restore(text,None)
            inbox,index=_inbox(t.bridge,st)
            if any(row.get('events') is t.events for row in inbox.get(('stopped',index),{}).values()):return
            t.stopped_card=True
            if t.front_finished.is_set():_background_end(t)
            return
        t.detached=t.recovering=True
        t.front_enabled=False
        t.front_card=t.shown_tool=None
        t.events.restore(text,question if question is t.pending else None)
        if t.front_finished.is_set():_background_end(t)
        _live_log(t.bridge,'stream_detached')

def _ready_text(ready,*,continuing=False):
    # A completed, unread reply stays spooled until the first pickup.
    if 'events' in ready:
        try:ready['text'],ready['failures']=_pending_reply(ready['events'])
        except (OSError,ValueError):
            raise Blocked('暂存回复读取失败，原回复仍保留。请检查本机存储后重新发送「/wb 接回任务」。') from None
        del ready['events']
    if continuing:return ready['text']
    return ready['text']+ready.get('failures','') or '本轮未返回正文。'

def _claim_pickup(st,inbox,index,ready,key,out):
    _delivery_ack(out,ready.get('journal'),ready.get('prior_journals',()))
    if isinstance(out,Output):
        out.begin_pickup(st)
        ready['pickup']=key
        out.pickup=(st,inbox,index,ready)
    else:del inbox[index]

def _pickup_reply(st,inbox,index,ready,key,mark,out,*,stop=False,retry=False):
    # Keep the reply only in the inbox. A replay-cache copy would survive
    # successful delivery and could be returned after a change of session.
    message=_ready_text(ready)
    if stop:message+='\n\n上一轮已结束。'
    if not retry:_claim_input(st,key)
    if ready.get('realtime') or ready['receipt']:
        st.receipt=ready['receipt']
        if st.receipt and not message.strip():message=_receipt_text(st.receipt)
    _claim_pickup(st,inbox,index,ready,(key,mark),out)
    return message,None

def _retry_pickup(b,st,key,mark,out,command):
    inbox,index=_inbox(b,st)
    ready=inbox.get(index)
    pending=ready.get('pickup') if ready else None
    cached=st.done.get(key)
    if pending==(key,mark) or (pending==key and cached and cached[0]==mark):
        _scope(st,b)
        if not _reply_matches(b,st,ready):
            raise Blocked('后台任务与当前目录、会话或权限不一致，未返回结果。')
        if ready.get('realtime') and _rt_scope(st,b)!=ready['rt_scope']:
            raise Blocked('目录、会话或权限已变化，未接回原回复。')
        reply=_pickup_reply(st,inbox,index,ready,key,mark,out,stop=ready.get('realtime') and command==_FRONT_STOP,retry=True)
        st.done.pop(key,None)
        return reply
    if not st.current:
        # A live pickup can finish before its socket does. A new turn moves
        # the failed writer aside, but the same read still owns that body.
        older=inbox.get(('stopped',index),{})
        for token,row in older.items():
            if row.get('pickup')!=(key,mark):continue
            _scope(st,b)
            if not _reply_matches(b,st,row):return None
            message=_ready_text(row)
            _claim_pickup(st,older,token,row,(key,mark),out)
            return message,None
    if command==_PICKUP:return _durable_pickup(b,st,True,key,out,retry=True)

_BG_NOTICE=('已在本任务后台启动，当前聊天框可以继续输入。\n\n'
            '发送「/wb 追加指令 你的要求」排入下一轮，「/wb 任务进度」查看状态，「/wb 接回任务」看输出或处理审批。'
            '桥接会等待你的选择，Claude Code 可撤回请求。')

def _inbox(b,st):
    # Store and binding survive the launcher's hot swap. Never serialize
    # partial transcripts or pending permissions to the on-disk ledger.
    holder=getattr(b,'store',None) or st
    return vars(holder).setdefault('_inbox34',{}),getattr(st,'binding',None)

def _stopped_replies(b,st):
    # What a stopped turn had not shown yet. Only an explicit pickup reads it,
    # so an old entry must not stay in memory for the life of the service.
    inbox,index=_inbox(b,st)
    rows=inbox.setdefault(('stopped',index),{})
    while len(rows)>=DeliveryJournal._keep:
        oldest=rows.pop(next(iter(rows)))
        if 'events' in oldest:oldest['events'].discard()
    return rows

def _reply_snapshot(t):
    # Freeze before the next dispatch can change the workspace or session.
    st=t.st
    journal=getattr(t,'journal',None)
    try:scope=journal.record['scope'] if journal else _delivery_scope(t.bridge,st)
    except (OSError,ValueError,Blocked):scope=''  # Cannot authenticate a later pickup.
    return dict(journal=journal,prior_journals=t.prior_journals,scope=scope,
                pin=st.pin,session=st.session)

def _background_begin(t,msg):
    if not t.desktop_proof or not t.can_ask:raise Blocked('后台任务需要已核实的 WorkBuddy 主聊天框，用来处理审批。')
    _scope(t.st,t.bridge)
    if not _valid_text(msg) or _control_prefix(msg):
        raise Blocked('后台任务不能清空会话，也不能运行桥接指令。')
    t.background_prompt=msg
    t.detached=True
    t.lane=_Additions()
    t.lane.ready=msg!='/context'
    t.st.receipt=None

def _background_end(t):
    # Called after the native turn has finished. Serialize against a
    # simultaneous pickup so either the reader or the inbox owns all events.
    st=t.st
    with st.io:
        if not t.detached and not t.stopped_card:return
        if not t.job and getattr(t,'lane',None):t.lane.close(t)
        inbox,key=_inbox(t.bridge,st)
        if t.stopped_card and t.client_stopped and not t.events.unread():
            # WorkBuddy already shows everything this turn said before the stop.
            _delivery_ack(None,getattr(t,'journal',None),t.prior_journals)
            t.stopped_card=t.detached=False
            t.pending=None
            if st.current is t:st.current=None
            return
        if t.stopped_card:
            # Stopped cards have no live callbacks and never block new input.
            inbox,key=_stopped_replies(t.bridge,st),uuid.uuid4().hex
        # Diagnostics can mention the previous task's receipt in their own
        # answer. A disconnected management response has no new CLI receipt.
        receipt=st.receipt if st.receipt is not t.receipt_before else None
        inbox[key]=dict(_reply_snapshot(t),events=t.events,
                        recovering=t.recovering,receipt=receipt,elapsed=int(time.monotonic()-t.started))
        if t.recovering and getattr(t,'pickup_request',None):
            inbox[key]['pickup']=t.pickup_request
        if t.stopped_card:
            t.stopped_card=False
        elif getattr(t,'rt_mode',None)=='main' and not t.recovering:
            inbox[key].update(realtime=True,rt_scope=t.rt_scope,rt_safe=_received_result(t))
        if st.current is t:st.current=None
        t.pending=None
        t.detached=False
