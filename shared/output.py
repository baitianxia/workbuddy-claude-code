class Output:
    def __init__(self,handler,use_stream):
        self.h=handler
        self.live=use_stream
        self.mid=uuid.uuid4().hex
        self.started=False
        self.parts=[]
        self.role_sent=False
        self.wait_started=None
        self.wait_update=None
        self.thought_open=False
        self.last=time.monotonic()
        self.delivery=None
        self.pickup=None
        self.confirmations=[]
        self.pickup_state=None
        self.superseded=False

    def begin_reply(self,turn):
        with turn.st.io:
            self.binding=_reply_snapshot(turn)
            vars(turn.st).setdefault('reply_writers',set()).add(self)

    def begin_pickup(self,st):
        # Called before releasing the dispatch lock. The writer owns this
        # response until its last byte, including the SSE [DONE] marker.
        with st.io:
            st.pickup_writer=self.mid
            self.pickup_state=st

    def _reset_delivery(self):
        if self.delivery:
            st=self.delivery[0].st
            with st.io:
                if getattr(st,'reply_writers',None):st.reply_writers.discard(self)
        st=self.pickup_state
        if st is not None:
            with st.io:
                if st.pickup_writer==self.mid:st.pickup_writer=None
            self.pickup_state=None
        self.delivery=self.pickup=None
        self.confirmations.clear()

    def delivered(self):
        try:self._confirm_delivery()
        finally:self._reset_delivery()

    def delivery_failed(self):
        try:self._recover_delivery()
        finally:self._reset_delivery()

    def _confirm_delivery(self):
        for item in self.confirmations:DeliveryJournal.flushed(*item)
        if self.delivery:
            turn,key,_=self.delivery
            with turn.st.io:
                turn.prior_journals=()
            if getattr(turn,'diagnostic',False) and getattr(turn.st,'query_token',None):
                turn.bridge._query_flushed(turn.st,self.mid)
        # Commit the pickup only after the complete HTTP body has been flushed.
        if self.pickup:
            st,inbox,index,ready=self.pickup
            with st.io:
                if inbox.get(index) is ready:del inbox[index]

    def _recover_delivery(self):
        if not self.delivery:return
        t,key,answer=self.delivery
        st=t.st
        with st.io:
            text,question=answer
            if question or t.diagnostic:
                if not st.done or next(reversed(st.done))!=key or st.done[key][1] is not answer:return
            elif self.superseded:
                # A newer action must not lose this reply, inherit it or have
                # its receipt replaced. Only an explicit, bound pickup reads it.
                if t.desktop_proof:
                    _stopped_replies(t.bridge,st)[self.mid]=dict(self.binding,text=text,pickup=t.pickup_request)
                return
            if question:
                if st.current is not t or (t.pending is not question and t.front_card is not question
                                            and t.shown_tool is not question):return
            elif st.current is not None and not st.current.diagnostic:return
            inbox,index=_inbox(t.bridge,st)
            if index in inbox:return
            _recover_stream(t,text,question,key)

    def send(self,data):
        try:
            self.h.wfile.write(data)
            self.h.wfile.flush()
            self.last=time.monotonic()
        except (OSError,ValueError):
            raise Cancelled()

    def start(self):
        if self.live:
            self.h.send_response(200)
            self.h.send_header('Content-Type','text/event-stream; charset=utf-8')
            self.h.send_header('Cache-Control','no-store')
            self.h.send_header('Connection','close')
            self.h.end_headers()
            self.started=True
            self.send(b': ready\n\n')

    def check(self):
        s=self.h.connection
        try:
            if select.select([s],[],[],0)[0] and s.recv(1,socket.MSG_PEEK)==b'':
                raise Cancelled()
        except (OSError,ValueError):
            raise Cancelled()
        if not self.live:return
        now=time.monotonic()
        if self.wait_started is not None and now-self.wait_update>=60:
            # TCP comments keep the socket open, but are not UI progress.
            minutes=int((now-self.wait_started)//60)
            self.frame({'reasoning_content':f'\n等待 Claude Code 回复 · {minutes} 分钟'})
            self.wait_update=now
        elif now-self.last>1:
            self.send(b': ping\n\n')

    def frame(self,delta,reason=None):
        chunk=_base(LABEL,self.mid,'chat.completion.chunk')
        chunk['choices']=[dict(index=0,delta=delta,finish_reason=reason)]
        self.send(('data: '+json.dumps(chunk,ensure_ascii=False)+'\n\n').encode())

    def role(self):
        if not self.role_sent:
            self.frame({'role':'assistant','content':''})
            self.role_sent=True

    def thought(self,text):
        # The summary the CLI returned, in the client's collapsible channel.
        # It is never part of the answer, its replay buffer or a checkpoint.
        if not self.live or not text or (not self.thought_open and not text.strip()):return
        self.role()
        if not self.thought_open:text='\n\n'+text.lstrip('\r\n')
        self.thought_open=True
        if self.wait_started is not None:self.wait_update=time.monotonic()
        self.frame({'reasoning_content':text})

    def thinking(self):
        # The start of a native thinking block. Signatures and redacted data
        # are never forwarded to the client.
        if not self.live or self.wait_started is not None:return
        self.resume_thinking()
        if not getattr(self,'thinking_shown',False):
            self.thinking_shown=True
            self.frame({'reasoning_content':'Claude Code 正在思考…'})

    def resume_thinking(self):
        if not self.live or self.wait_started is not None:return
        self.role()
        self.wait_started=self.wait_update=time.monotonic()

    def end_thinking(self):
        self.wait_started=self.wait_update=None
        self.thought_open=False

    def progress(self,text):
        # WorkBuddy discards reasoning mixed with tool_calls in one delta.
        # Keep it separate from both the answer and its replay buffer.
        if self.live and text:
            self.role()
            self.frame({'reasoning_content':text})

    def emit(self,s):
        if not self.live or not s:
            return
        self.role()
        self.end_thinking()
        self.frame({'content':s})
        self.parts.append(s)
