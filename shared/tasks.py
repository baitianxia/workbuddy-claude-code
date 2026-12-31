class _TaskHost:
    def __init__(self,temp,claude,port,project=None,model=_DEFAULT_MODEL):
        self.temp=str(Path(temp).resolve())
        self.claude,self.port,self.model=claude,port,model
        self.project=Path(project).resolve(strict=True) if project is not None else None
        if self.project is not None and (not self.project.is_dir() or self.project in [Path('/'),ROOT]):
            raise Blocked('请指定单独的项目目录。')
        self.states={}
        self.idle_queries=OrderedDict()
        self.live_sessions={}
        self.activity_notify=None
        self.guard=threading.Lock()
        self.writes=threading.Lock()
        self.cc_lock=threading.Lock()
        self.cc_thread=None
        self.cc_cancel=threading.Event()
        self.cc_rows={}  # What Claude Code declared last.
        self.cc_shown=None  # What the menu files contain.
        self.cc_notice=''
        self.closed=False

    def _task_state(self,sid,role,meta,out):
        # Called under guard. A new lookup pins its state before the caller
        # releases the lock. Overlapping requests never enter the idle cache.
        fresh=sid not in self.states
        if fresh:
            if role!='user':raise Blocked('未知会话，未执行。')
            state=self.store.state(self,sid,meta) if getattr(self,'store',None) else State(self,meta)
            self.states[sid]=state
            _live_log(self,'binding',mapped=bool(state.origin),metadata=bool(meta),resumed=bool(state.session),sid=digest(sid)[:8])
        state=self.states[sid]
        eligible=fresh or self.idle_queries.pop(sid,None) is state
        state.query_token=(sid,out.mid) if eligible and isinstance(out,Output) and isinstance(state.seen,_Consumed) else None
        return state

    def _query_flushed(self,state,mid):
        # Only fully delivered diagnostics with a durable ledger can be
        # evicted. Never retire a CLI or forget an in-memory replay key.
        with self.guard:
            token=getattr(state,'query_token',None)
            if not token or token[1]!=mid:return
            sid=token[0]
            inbox,index=_inbox(self,state)
            if (self.states.get(sid) is not state or state.current or state.session
                    or state.next_mode or state in self.live_sessions or index in inbox
                    or state.receipt or state.activity.rows or state.lock.locked()):return
            self.idle_queries[sid]=state
            if len(self.idle_queries)>64:
                key,old=self.idle_queries.popitem(last=False)
                if self.states.get(key) is old:del self.states[key]

    def close(self):
        with self.guard:
            self.closed=True
            active=[s.current for s in self.states.values() if s.current]
        for t in active:t.cancel.set()
        close_live_sessions(self)
        with self.cc_lock:
            self.cc_cancel.set()
            worker=self.cc_thread
        if worker and worker.is_alive():worker.join(7)
        for t in active:
            if t.thread.is_alive():t.thread.join(6)

    def _adopt_store(self):
        store=getattr(self,'store',None)
        if store is None or type(store) is AcceptanceStore:return
        # After an update without a restart. Each task keeps its folder and session.
        if (type(store).__name__!='AcceptanceStore' or getattr(store,'fd',None) is None
                or store.root!=Path(self.temp) or store.project!=self.project):
            raise Blocked('会话保存格式不兼容，无法恢复。')
        for state in self.states.values():
            if (type(state).__name__!='State' or type(state.seen).__name__!='_Consumed'
                    or state.seen.store is not store or state.seen.state is not state
                    or not hasattr(state.seen,'tail') or not hasattr(state,'next_mode')):
                raise Blocked('会话保存格式不兼容，无法恢复。')

        for state in self.states.values():
            state.pending_fork=_pending_fork(vars(state))
            state.__class__=State
            state.seen.__class__=_Consumed
        store.__class__=AcceptanceStore

    def stop_message(self,sid,rid,out,st,mid=''):
        # Keep the interrupt target stable while checking the desktop signature.
        t=st.current
        if (mid or getattr(st,'desktop_bound',False) or t and t.desktop_proof or _real_active(st)) and not _real_desktop(sid,rid,st.meta,out,self):
            raise Blocked('未验证本轮停止请求。')
        key=(rid,'user',mid)
        with st.io:
            if key in st.seen:return '停止请求已处理。'
            _claim_input(st,key)
            if not t or not t.stop_on_request():return '没有可中断的当前任务。'
        return '已向当前 Claude Code 会话请求中断。'

    def interrupt(self,sid,rid,out):
        with self.guard:
            st=self.states.get(sid)
            t=st.current if st else None
        if not t or (rid and t.rid!=rid) or not t.thread.is_alive():return False
        if t.desktop_proof and not _real_desktop(sid,t.rid,st.meta,out,self):return False
        with st.io:
            return (not rid or t.rid==rid) and t.stop_on_request()
