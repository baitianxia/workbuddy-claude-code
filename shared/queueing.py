_QUEUE_COMMANDS=frozenset(('队列','修改追加','移动追加','撤回追加'))
_QUEUE_FINISHED=object()

def _queue_error(text):
    if not _valid_text(text) or _control_prefix(text):
        return '追加仅支持普通文字，请勿以命令开头。'

class _Additions:
    """One writer per child. Only consume extra user messages from Native.run."""
    def __init__(self):
        self.lock=threading.Lock()
        self.ready=False
        self.key=secrets.token_hex(4)
        self.seq=0
        self.removed=0
        self.unsent=0
        self.reset_pending=False
        self.last_removed=False
        self.pending={}
        self.serial=set()
        # Receipt and settlement are independent. A replay can precede a
        # result that covers only the earlier input.
        self.awaiting=set()
        self.failed=False
        self.active=None
        self.released=False

    def begin_reset(self):
        # An init may identify a new session before the originating result.
        # Do not send a queued message into that provisional context.
        with self.lock:self.reset_pending=True

    def commit_reset(self):
        with self.lock:self.reset_pending=False

    def offer(self,text,sequential=False):
        error=_queue_error(text)
        if error:return error
        return self.submit(text,sequential)[1]

    def submit(self,text,sequential=False):
        with self.lock:
            # A provisional session is not a sealed queue. The caller must
            # not restart this message on whatever session follows the reset.
            if self.reset_pending:return None,'正在等待 Claude Code 确认重置，未提交追加。'
            if not self.ready:return False,'当前没有可追加的原生任务，未提交。'
            if sequential and self.failed:return False,'本轮已有失败回执，未加入按序追加队列。'
            self.seq+=1
            self.last_removed=False
            uid=str(uuid.uuid4())
            self.pending[uid]=[self.seq,text]
            notice=f'追加指令 #{self.seq} 已排队，编号 {self.key}-{self.seq}。'
            if sequential:
                self.serial.add(uid)
                return True,notice+'本轮成功结束后独立提交。可发送「/wb 队列」查看和修改。'
            return True,notice+'等候 Claude Code 接收。不会批准或撤销任何工具。'

    def _summary(self):
        rows=[]
        for serial,label in ((False,'即时'),(True,'按序')):
            index=0
            for uid,(seq,text) in self.pending.items():
                if (uid in self.serial)!=serial:continue
                if text is None:status='已交写入，待确认'
                else:
                    index+=1
                    preview=' '.join(text.split())
                    status=f'未发送 · 位置 {index} · '+preview[:100]+('…' if len(preview)>100 else '')
                rows.append(f'{self.key}-{seq} · {label} · {status}')
        if not rows:rows.append('没有待发或待确认的消息。')
        accepted=self.seq-len(self.pending)-self.removed-self.unsent-getattr(self,'unconfirmed',0)
        # Entries were validated on offer/edit. Keep joined emoji visible.
        return (f'本轮追加已接收 {accepted} 条，已撤回 {self.removed} 条。'+_fenced_text('\n'.join(rows))+
                '仅可操作同一类未发送消息。使用「/wb 修改追加 编号 新文字」「/wb 移动追加 编号 位置」「/wb 撤回追加 编号」。')

    def manage(self,msg):
        edit=re.fullmatch(r'(修改追加)\s+(\S+)(?:\r\n|\s)(.*)',msg,re.S)
        fields=edit.groups() if edit else msg.split(None,2)
        action=fields[0]
        if action=='修改追加' and len(fields)==3:
            error=_queue_error(fields[2])
            if error:return error
        with self.lock:
            if msg=='队列':return self._summary()
            if action=='队列' or len(fields)!=(2 if action=='撤回追加' else 3):
                return '请用「/wb 队列」查看编号和操作格式。'
            uid=next((k for k,(n,_) in self.pending.items() if fields[1]==f'{self.key}-{n}'),None)
            if not self.ready or not uid or self.pending[uid][1] is None:
                return '该编号无效或消息已交给写入线程，未修改。请核对「/wb 队列」。'
            if action=='修改追加':
                self.pending[uid][1]=fields[2]
                return '已修改追加 '+fields[1]+'。'
            if action=='撤回追加':
                del self.pending[uid]
                self.removed+=1
                self.serial.discard(uid)
                self.last_removed=self.released and not self._has_work()
                return '已撤回追加 '+fields[1]+'。'
            if action!='移动追加' or not re.fullmatch(r'[1-9][0-9]{0,8}',fields[2]):
                return '请填写同类待发消息的位置，从 1 开始。'
            pos=int(fields[2])
            order=[k for k,(_,text) in self.pending.items()
                   if text is not None and (k in self.serial)==(uid in self.serial)]
            if pos>len(order):return '位置超过同类待发消息数量，未移动。'
            order.remove(uid)
            order.insert(pos-1,uid)
            # Keep the relative order of other lanes and in-flight receipts.
            slots=set(order)
            moved=iter(order)
            keys=[next(moved) if k in slots else k for k in self.pending]
            self.pending={k:self.pending[k] for k in keys}
            return '已移动追加 '+fields[1]+' 至同类待发消息第 '+fields[2]+' 位。'

    def _next(self):
        if self.reset_pending:return None
        for uid,(_,text) in self.pending.items():
            if uid not in self.serial and text is not None:return uid
        if not self.released or self.awaiting:return None
        if self.last_removed:
            self.last_removed=False
            return _QUEUE_FINISHED
        if not self.failed and self.pending and self.pending.keys()<=self.serial:
            uid=next(iter(self.pending))
            if self.pending[uid][1] is not None:return uid
        return None

    def drain(self,job):
        # Re-read the head under the queue lock after each permission check.
        # Mark it as in flight before releasing that lock, never during I/O.
        with self.lock:budget=max(1,len(self.pending))
        for _ in range(budget):
            with self.lock:
                uid=self._next()
                if uid is None or uid is _QUEUE_FINISHED:return uid
            job.turn.check()
            if getattr(job.turn,'refused',False):raise Blocked('本轮已拒绝，未再提交追加指令。')
            if _scope(job.st,job.b)!=job.folder:raise Blocked('工作目录改变，未提交追加指令。')
            with self.lock:
                uid=self._next()
                if uid is None or uid is _QUEUE_FINISHED:return uid
                seq,text=self.pending[uid]
                serial=uid in self.serial
                if serial:self.active=(uid,seq)
                self.released=False
                self.pending[uid][1]=None
                self.awaiting.add(uid)
            _write_user(job,uid,text)
            _live_log(job.b,'addition_submitted',number=seq,serial=serial)

    def observe(self,job,e):
        typ=e.get('type')
        if typ!='user' and not (typ=='command_lifecycle' and e.get('state')=='completed'):return
        uid=_native_receipt_id(e)
        if not uid:return
        with self.lock:
            if uid not in self.pending or self.pending[uid][1] is not None:return
            if not _same_session(e,job.session):
                raise Blocked('追加消息的会话标识不一致。')
            seq,_=self.pending.pop(uid)
            serial=uid in self.serial
            self.serial.discard(uid)
        _live_log(job.b,'addition_received',number=seq,serial=serial)
        return True

    def _has_work(self):
        # Only unsent serial items depend on success. Immediate messages
        # accepted during result delivery still need a write and a receipt.
        if self.awaiting or self.active is not None:return True
        if self.reset_pending:return any(text is None for _,text in self.pending.values())
        return any(not self.failed or uid not in self.serial or text is None
                   for uid,(_,text) in self.pending.items())

    def _settled(self):
        if self._has_work():return False
        self.ready=False
        return True

    def settled(self):
        with self.lock:return self._settled()

    def finish_result(self,ok,answered):
        with self.lock:
            # A merged result may be the only receipt for an immediate
            # addition. Never acknowledge text still waiting to be written.
            for uid in answered:
                if uid in self.pending and self.pending[uid][1] is None:
                    del self.pending[uid]
                    self.serial.discard(uid)
            self.awaiting.difference_update(answered)
            if self.active and self.active[0] not in self.awaiting:self.active=None
            if not ok:self.failed=True
            self.released=True
            return self._settled()

    def close(self,turn):
        with self.lock:
            self.ready=False
            waiting=[str(n) for n,v in self.pending.values() if v is None]
            unsent=[str(n) for n,v in self.pending.values() if v is not None]
            self.unconfirmed=len(waiting)
            self.unsent=len(unsent)
            self.pending.clear()
            self.serial.clear()
        if waiting and hasattr(turn,'events'):
            turn.events.put(('text','\n追加指令 '+', '.join(waiting)+' 未收到 CLI 回执。请核对会话，未自动重发。'))
        if unsent and hasattr(turn,'events'):
            turn.events.put(('text','\n追加指令 '+', '.join(unsent)+' 未提交。本轮已结束，未自动重发。'))


def _manage_queue(b,sid,rid,out,st,msg,mid=''):
    # A normal stream can own state.lock until its result. Use the same
    # side channel as /wb 追加指令, rechecking the requesting task first.
    t=st.current
    if (mid or st.meta or getattr(t,'desktop_proof',False) or (_WIN_ORIGIN and isinstance(out,Output))) and not _real_desktop(sid,rid,st.meta,out,b):
        raise Blocked('未核实本次队列请求。')
    _scope(st,b)
    with st.io:
        key=(rid,'user',mid)
        if key in st.seen:return '该队列请求已处理，未重复操作。'
        _claim_input(st,key)
        if not t or t is not st.current or t.cancel.is_set() or not t.thread.is_alive():
            return '当前没有可管理的追加队列。'
        lane=getattr(t.job,'additions',None) or getattr(t,'lane',None)
        return lane.manage(msg) if lane else '当前没有可管理的追加队列。'


def _enqueue(b,sid,rid,out,st,text,sequential=True,mid=''):
    t=st.current
    if (mid or st.meta or (_WIN_ORIGIN and isinstance(out,Output))) and not _real_desktop(sid,rid,st.meta,out,b):
        raise Blocked('未核实本次追加请求。')
    with st.io:
        key=(rid,'user',mid)
        if key in st.seen:return '该消息已处理，未重复追加。'
        _claim_input(st,key)
        if not t or t is not st.current or t.cancel.is_set() or not t.thread.is_alive():
            return '当前没有运行中的任务，未追加。请直接发送新消息。'
        if getattr(t,'rt_mode',None)=='main' and t.detached:return '实时对话中请直接输入普通消息改要求，或发送「/wb 查看回复」。'
        if getattr(t,'front_card',None):return '请在前台插话卡中填写要求或选择继续看回复。'
        if t.pending or getattr(t,'in_review',False):
            if getattr(t,'detached',False):return '正在等待选择或审批，未追加。请先发送「/wb 接回任务」。'
            return '正在等待选择或审批，未追加。请先处理卡片，或按卡片提示反馈。'
        job=getattr(t,'job',None)
        lane=getattr(job,'additions',None) or getattr(t,'lane',None)
        if not lane:return '原生任务还没有开始接收消息，未追加。'
        return lane.offer(text,sequential)
