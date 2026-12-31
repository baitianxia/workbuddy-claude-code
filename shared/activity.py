"""Observe CLI status and background replies without creating a user message."""

class _Activity:
    """Task-local, public notifications only. Never an input to Claude Code."""
    def __init__(self):
        self.tag=secrets.token_hex(3)
        self.lock=threading.Lock()
        self.rows=collections.deque(maxlen=16)
        self.serial=0

    def notify(self,sink,label):
        if callable(sink):
            # Only fixed labels and a random, non-authorizing task tag may
            # cross the OS notification boundary. No CLI data or process IDs.
            with contextlib.suppress(Exception):sink('任务 '+self.tag+' · '+label)

    def add(self,scope,sid,body):
        with self.lock:
            self.serial+=1
            text=body if len(body)<=32768 else body[:32768]+'\n（通知预览已截短）'
            row=dict(n=self.serial,key=(scope,sid),text=text,read=False)
            self.rows.append(row)
            return row

    def show(self,st,*,summary=False):
        key=(_live_binding(st),st.session)
        with self.lock:
            rows=[r for r in self.rows if r['key']==key]
            if summary:
                count=sum(not r['read'] for r in rows)
                return '任务 '+self.tag+' · 后台通知 '+str(count)+' 条未读。发送「/wb 后台通知」查看。'
            for row in rows:row['read']=True
            return '\n\n'.join('后台回复 #'+str(r['n'])+'\n\n'+r['text'] for r in rows) or '当前会话暂无后台回复。'


def _activity_alert(turn,label):
    activity=getattr(getattr(turn,'st',None),'activity',None)
    if activity and getattr(turn,'desktop_proof',False) and not getattr(turn,'command_probe',False):
        activity.notify(getattr(turn.bridge,'activity_notify',None),label)


def _activity_pending(b,st):
    with b.guard:channel=b.live_sessions.get(st)
    if not channel or channel.session!=st.session or channel.binding!=_live_binding(st):return False
    with channel.guard:return bool(channel.background_controls and channel.alive())


def _activity_card(turn):
    # A distinct, explicit command lets the user see a live CLI request.
    # Never start a process, restore an old grant, or send a user prompt here.
    st,b=turn.st,turn.bridge
    if not turn.desktop_proof or not turn.can_ask:
        raise Blocked('请从已核实的原任务打开工具调用后再接回后台卡片。')
    folder=_scope(st,b)
    if not _activity_pending(b,st):return '当前没有等待处理的后台卡片。'
    turn.activity_only=True
    job=turn.job=Native(turn,folder)
    prior=[]
    card=None
    try:
        # Preserve all intervening non-card events in their original order.
        # The single reader may withdraw the card before or during display.
        while True:
            with job.guard:
                if not job.background_controls:return '后台卡片已失效，未提交选择。'
            packet=job.next(None)
            rid=packet.get('request_id')
            with job.guard:
                live=(packet.get('type')=='control_request' and isinstance(rid,str)
                      and rid in job.background_controls and rid not in job.withdrawn)
            if not live:
                prior.append(packet)
                continue
            if packet.get('session_id',job.session)!=job.session:
                prior.append(packet)
                raise Blocked('后台卡片会话不匹配，未提交选择。')
            job.ev.feed(packet)
            card=packet
            job.control(packet)
            with job.guard:
                if rid in job.withdrawn:return '后台卡片已失效，未提交选择。'
            return '本次卡片回执已转发。发送「/wb 后台通知」查看后台回复。'
    except (Cancelled,Blocked):
        # Stopping this view must not end the background work behind it. An
        # unanswered card stays pending, a refused one has been answered.
        with job.guard:waiting=card is not None and card['request_id'] in job.open_controls
        if turn.cancel.is_set() and waiting:prior.append(card)
        job.interrupted=turn.refused or (turn.cancel.is_set() and (card is None or waiting))
        raise
    finally:
        job.channel.backlog.extendleft(reversed(prior))
        job._release_channel()


def _activity_read(b,sid,rid,out,st,mid=''):
    if not _real_desktop(sid,rid,st.meta,out,b):raise Blocked('无法核实本次后台通知查询。')
    with st.io:
        _scope(st,b)
        token=(rid,'user',mid)
        if token in st.seen:return '该查询已处理，请重新发送「/wb 后台通知」。'
        _claim_input(st,token)
        summary=st.activity.show(st)
    if _activity_pending(b,st):
        summary+='\n\n有待处理的原生请求，发送「/wb 接回后台卡片」查看。'
    return summary


def _background_output():
    parts=[]
    return NativeEvents(SimpleNamespace(check=lambda:None,emit=parts.append,parts=parts,
                                        progress=lambda note:None))


def _background_event(outputs,event):
    current=outputs.select(event,background=True)
    if event.get('type')!='result':
        current.feed(event)
        return []
    failed=event.get('is_error') or event.get('subtype')!='success'
    raw=event.get('result')
    settled=outputs.retire(_user_message_ids(event),current)
    for ev in settled:
        if failed:tail=ev.finish_error(event) if ev is current else ev.finish('')
        else:tail=ev.finish(raw if ev is current and isinstance(raw,str) else '')
        if tail:ev.channel.emit(tail)
    return settled


class _ActivityStream:
    """Consume already classified background frames on the sole CLI reader.

    This object only retains the mailbox and the launch binding. It cannot
    approve a request, close an exchange or send on a previous HTTP socket.
    """
    def __init__(self,box,scope,sink):
        self.box,self.scope,self.sink=box,scope,sink
        self.queued=False
        self.reset()

    def reset(self):
        self.sid=None
        self.outputs=_MessageOutputs(_background_output)

    def take(self,st,visible):
        key=(_live_binding(st),st.session)
        with self.box.lock:
            self.queued=False
            if not visible:return []
            rows=[r for r in self.box.rows if r['key']==key and not r['read']]
            for row in rows:row['read']=True
            return [row['text'] for row in rows]

    def capture(self,event):
        sid=event.get('session_id')
        if not sid or not AcceptanceStore._valid_session(sid):return event
        if self.sid!=sid:
            self.reset()
            self.sid=sid
        settled=_background_event(self.outputs,event)
        if not settled:return None
        body=''.join(part for ev in settled for part in ev.channel.parts)
        if not body.strip():body='Claude Code 已返回后台结果，未提供公开正文。'
        self.box.add(self.scope,sid,body)
        self.box.notify(self.sink,'收到后台回复。请在原任务发送 /wb 后台通知')
        # History is bounded. Never retain another copy of a reply in the
        # foreground queue, even if the user never starts another turn.
        with self.box.lock:
            if self.queued:return None
            self.queued=True
        marker=_BackgroundFrame(type='result')
        marker.mailbox=self
        return marker


def _rate_status(event):
    info=event.get('rate_limit_info')
    if not isinstance(info,dict):return None
    status=info.get('status')
    if status=='allowed':return ''
    if status not in ('allowed_warning','rejected'):return None
    label='用量预警，当前请求仍允许' if status=='allowed_warning' else '请求受限'
    epoch=info.get('resetsAt')
    if type(epoch) in (int,float) and 0<epoch<253402300800:
        with contextlib.suppress(OverflowError,OSError,ValueError):
            label+=' · 重置时间 '+time.strftime('%Y-%m-%d %H:%M:%S',time.localtime(epoch))+'（本地）'
    return label
