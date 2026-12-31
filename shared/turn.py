class Turn:
    group_progress=True

    def __init__(self,bridge,state,rid,prompt,can_ask,*,plain=False,task=...):
        self.plain=plain
        self.bridge,self.st,self.rid,self.prompt,self.can_ask=bridge,state,rid,prompt,can_ask
        self.cancel=threading.Event()
        self.in_review,self.always=False,()
        self.pending=None
        # The card visible to WorkBuddy may lag behind a CLI withdrawal.
        self.shown_tool=None
        self.shown_front=False
        self.stopped_card=False
        self.events=_ReplyQueue(getattr(state,"base",None))
        self.carried_failures=''
        self.prior_journals=()
        self.refused=False
        self.job=None
        self.started=time.monotonic()
        self.created=int(time.time()*1000)  # Same clock as WorkBuddy's records.
        self.client_stopped=False
        self.asked=None  # When the card now on display was issued.
        self.answering=0.  # Seconds spent on earlier cards.
        if task is ...:task=None if plain else _task_input(prompt)
        self.task_input=task
        self.rt_mode={'实时对话':'main','连续插话':'cards'}.get(self.task_input.action) if self.task_input else None
        self.realtime=bool(self.rt_mode)
        self.front_card=None
        self.front_finished=threading.Event()
        self.front_enabled=False
        self.recovering=False
        self.diagnostic=not plain and prompt==_WB_STATUS
        self.receipt_before=getattr(state,'receipt',None)
        self.detached=False
        self.output_lost=False
        self.background_prompt=None
        self.desktop_proof=False
        self.card_title=''
        self.card_text=''  # What the card on display asks about.
        self.thread=threading.Thread(target=self.run,daemon=True)

    def check(self):
        if self.cancel.is_set():raise Cancelled()
        if getattr(self,'catalog_deadline',None) and time.monotonic()>=self.catalog_deadline:
            raise _CatalogTimeout('initialize')

    def stop_from_client(self):
        # Hold st.io. A returned card has no HTTP reader until its callback.
        # A stop invalidates that callback, so retain the unseen terminal reply.
        if self.st.current is not self or not self.thread.is_alive() or self.front_finished.is_set():return False
        if (self.desktop_proof and not self.detached and
                (self.shown_tool is not None or (self.front_card is not None and self.shown_front))):
            self.stopped_card=True
            self.front_card=self.shown_tool=None
        self.cancel.set()
        # If the worker finished during the check, it may already have
        # passed its own inbox hand-off. Only one side can claim the card.
        if self.stopped_card and self.front_finished.is_set():_background_end(self)
        return True

    def stop_on_request(self):
        # After a lost connection the user can only stop with a command. That
        # ends the task as completely as the button, without a pickup first.
        running=self.st.current is self and self.thread.is_alive() and not self.front_finished.is_set()
        return self.stopped_by_client() if running and self.recovering and self.detached else self.stop_from_client()

    def stopped_by_client(self):
        # Hold st.io. WorkBuddy recorded that the user stopped this request.
        # The unread rest stays available, but never blocks the next message.
        st=self.st
        self.client_stopped=True
        if st.current is self and self.thread.is_alive() and not self.front_finished.is_set():
            if self.detached:
                self.detached=False
                self.stopped_card=True
                self.front_card=self.shown_tool=None
            return self.stop_from_client()
        inbox,index=_inbox(self.bridge,st)
        ready=inbox.get(index)
        if ready and ready.get('events') is self.events:
            _stopped_replies(self.bridge,st)[uuid.uuid4().hex]=inbox.pop(index)
        return True

    def waited(self):
        # Time the user spent on cards is not the running time of a tool.
        asked=self.asked
        return self.answering+(time.monotonic()-asked if asked is not None else 0)

    def thinking(self):
        self.check()
        if not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('thinking',None))

    def resume_thinking(self):
        self.check()
        if not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('thinking','resume'))

    def thought(self,text):
        # Shown live only. Never buffered for pickup, journaled or replayed.
        self.check()
        if text and not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('thought',text))

    def end_thinking(self):
        if not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('thinking_end',None))

    def progress(self,text):
        self.check()
        # A detached task has no live progress panel. Its public reply,
        # errors, approval previews and pending question remain retrievable.
        if text and not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('progress',text))

    def emit(self,text):
        self.check()
        self._put_text(text)

    def _put_text(self,text):
        if text and not self.output_lost:
            pending=self.detached or self.front_card is not None or self.shown_tool is not None
            self.events.put(('buffer' if pending else 'text',text))

    def show_request(self,text):
        """Public text that belongs to the next card and returns with it."""
        self.card_text+=text
        self.emit(text)

    def request(self,title,summary,options,*,questions=None,details='',draft_labels=None):
        self.check()
        # WorkBuddy returns each answer on a line that begins with its question.
        summary=' '.join(summary.splitlines())
        job=self.job
        control=getattr(job,'waiting_on',None)
        if not self.can_ask:
            if control:raise _ToolDenied('桥接未收到客户端提供的交互通道，无法提交审批或回答。')
            self.refused=True
            self.emit('\n当前入口没有提供选择框，未执行操作。\n')
            return None
        self.reply_kind=('answer' if title=='Claude 提问' else 'feedback' if getattr(self,'in_review',False) else '')
        self.reply_key=secrets.token_hex(4) if self.reply_kind and (not questions or len(questions)==1) else ''
        grants=_grant_labels(title,options)
        if questions:
            # WorkBuddy can show the expandable section of a card twice, so
            # the guidance belongs to the card itself.
            if len(questions)==1:
                hint='勾选后一次提交，可补充文字，或发送「/wb 回答 '+self.reply_key+' 文字」替代全部选择。'
            else:
                hint=f'共 {len(questions)} 题，在最后一题一起提交。'
                if any(not q['multiSelect'] for q in questions):hint+='请核对单选默认项。'
                hint+='仅提交已答题，全部跳过将取消回答。'
            questions[0]['question']+='（'+hint+'回答不授权操作。「/wb 答题草稿」可逐题暂存）'
        elif grants:
            summary+=' 在卡内输入完整选项名也会生效。'
            if self.reply_kind=='feedback':summary+=' 如需填写意见，请选择「拒绝并反馈」。'
        elif self.reply_kind:
            summary+=(' 可直接填写答案。' if self.reply_kind=='answer' else ' 可直接填写拒绝意见。')
            summary+=' 或发送「/wb '+('回答' if self.reply_kind=='answer' else '反馈')+' '+self.reply_key+' 文字」。'
        self.card_title=title
        # A late answer must never enter a subsequent card's queue.
        with self.st.io:
            replies=self.wait=queue.Queue()
            issued=_question_card(questions) if questions else card(title,summary,options)
            if details:
                issued=_QuestionCall(issued)
                issued.details=details
            self.draft=(_QuestionDraft(questions,draft_labels)
                        if questions and self.reply_kind=='answer' and control else None)
            self.pending=issued
        if control and not getattr(self,'activity_only',False) and self.waiting():
            label='等待回答' if self.reply_kind=='answer' else '等待审批'
            if self.detached:label+='。请在原任务发送 /wb 接回任务'
            _activity_alert(self,label)
        _live_log(self.bridge,'card',title=title)
        self.asked=time.monotonic()
        self.events.put(('question',issued))
        try:
            # Poll solely for cancellation and CLI lifecycle events. Elapsed
            # time never supplies an answer or terminates the conversation.
            while True:
                self.check()
                if self.output_lost:
                    if control:raise _ToolDenied('客户端连接已关闭，无法核实卡片选择。')
                    raise Blocked('客户端连接已关闭。')
                if control:
                    with job.guard:
                        if control in job.withdrawn:raise _ControlEnded()
                    if isinstance(job,Native):job._make_room_for_control()
                try:choice=replies.get(timeout=.15)
                except queue.Empty:continue
                self.check()
                # Only a verified skip or the explicit cancel command queues
                # None for a native question. Free text is wrapped in _Answer.
                if isinstance(choice,_ToolDenied):raise choice
                if control and self.reply_kind=='answer' and (choice is None or choice==_NQ_CANCEL):
                    job.cancelled_question=control
                if not control and grants and choice is None:self.emit('\n未收到当前卡片的有效选择，未授权。\n')
                return choice
        finally:
            self.answering,self.asked=self.waited(),None
            self.card_text=''
            with self.st.io:
                if self.wait is replies:
                    self.pending=None
                    self.draft=None

    def defer_card(self):
        # Invalidate the callback. Only an explicit pickup may present this
        # still-live CLI request again, under a new desktop call ID.
        prior=self.pending
        if getattr(self,'draft',None):self.draft.confirm=None
        self.deferred_card=prior
        # WorkBuddy has received the answer in front of it with the card.
        _recover_stream(self,self.card_text,prior)

    def reattach(self,rid,callid):
        """Accept the answer to a card that arrived although its stream broke afterwards."""
        # Called under st.io with a verified callback.
        if (not self.recovering or self.rid!=rid or not self.waiting() or self.pending['id']!=callid
                or getattr(self,'deferred_card',None) is self.pending):return False
        self.events.skip_card(self.pending)
        self.detached=False
        if getattr(self.job,'waiting_on',None):self.shown_tool=self.pending
        return True

    def stale_tool(self):
        return self.shown_tool is not None and (self.shown_tool is not self.pending or not self.waiting())

    def resume_card(self,rid,choice):
        # Called under st.io after the matching card or feedback was checked.
        self.rid=rid
        # A text reply can resume a native request behind an open front
        # card. The old card must not intercept the next tool result.
        self.front_card=self.shown_tool=self.pending=None
        self.draft=None
        self.wait.put(choice)

    def waiting(self):
        if self.pending is None or self.output_lost or self.cancel.is_set() or not self.thread.is_alive():return False
        job=self.job
        if getattr(job,'waiting_on',None):
            with job.guard:return job.waiting_on not in job.withdrawn
        return True


    def approval(self,title,detail,preview=''):
        if self.refused:return False
        if self.in_review:return _tool_approval(self,title,detail,self.always)
        if _real_active(self.st):detail='项目 '+(self.st.origin.name or str(self.st.origin))+' · '+detail
        if self.request(title,detail,[(NO,'不作改动。'),(YES,'只允许本次操作。'+preview)])==YES:return True
        self.refused=True
        self.emit('\n已拒绝，本次操作未获授权。\n')
        return False

    def enter_folder(self):
        """Work in the folder that WorkBuddy selected, as a terminal opened there would."""
        st=self.st
        # A session belongs to its folder. Older tasks can have one elsewhere.
        if not self.desktop_proof or not st.meta or st.origin or st.session or st.pending_fork:return
        root=_real_root(st.meta,self.bridge)
        if not root:raise Blocked('打不开 WorkBuddy 为这个任务选择的文件夹：'+st.meta+'。请确认文件夹还在，或新建任务重新选择。')
        st.origin,st.pin=root,_identity(root)
        self.progress('工作目录 '+str(root)+'\n\n')

    def execute(self):
        st,msg=self.st,self.prompt
        task=self.task_input
        if task:
            # Consume the explicit envelope once. Its body is never a
            # second bridge action, even if it starts with a local keyword.
            self.plain=True
            msg=task.text
            if self.rt_mode and (not self.desktop_proof or self.background_prompt is not None):
                raise Blocked('实时对话和连续插话需要已核实的 WorkBuddy 主聊天框。')
            if self.rt_mode or task.action=='可插话':
                if not self.can_ask:raise Blocked('请在支持选择卡的主聊天框使用插话。')
                msg=_front_prompt(msg)
            return self._native(msg,task.action=='可插话')
        if self.plain:return self._native(msg)
        if msg=='接回后台卡片':return _activity_card(self)
        msg,direct=slash41_route(self,msg)
        if direct is not None:return direct
        if _s41_forward(msg):
            name,args=_cc_native(self,msg)
            if name=='/plan':
                note=_plan_mode(st,True)
                if not args.strip():return note
                # What follows is an ordinary request in that mode.
                self.plain=True
                return self._native(args)
            if name:
                self.enter_folder()
                return {'/rewind':rewind_action,'/resume':resume_action,'/branch':branch_action,'/btw':btw_action}[name](
                    self,args if name=='/btw' else args.strip())
            return self._native(msg)
        if msg in ('开启插话','关闭插话'):
            if msg=='开启插话' and not self.can_ask:return '当前入口不支持插话卡。'
            st.front_auto=msg=='开启插话'
            return ('本会话已开启插话。普通聊天时可在卡片中改要求，或点「继续看回复」。发送「/wb 关闭插话」恢复直接输出。'
                    if st.front_auto else '已关闭插话，普通聊天直接显示回复。')
        if msg==_WB_STATUS:return bridge_status(self)
        if msg=='工具详情':return tool_details(st)
        if msg=='退出计划模式':return _plan_mode(st,False)
        if msg in (_CC_ON,_CC_OFF,_CC_SYNC):return _cc_sync(self,msg)
        if _wb_keyword(msg):return '桥接指令格式不正确。请发送「/wb」查看帮助。'
        return self._native(msg)

    def _native(self,msg,front=False):
        st,b=self.st,self.bridge
        # Never learn of an unverified reset from its result.
        if _cli_head(msg) in _CLI_RESETS and not self.desktop_proof:
            raise Blocked('无法核实本次 WorkBuddy 请求，原会话保留。')
        self.enter_folder()
        if self.realtime:_rt_scope(st,b)
        self.front_enabled=bool((self.realtime or front or getattr(st,'front_auto',False))
            and self.can_ask and not self.detached and self.background_prompt is None
            and (self.realtime or not getattr(self,'front_follow',False)) and not getattr(self,'front_late',False)
            and not _control_prefix(msg) and not self.refused)
        self.job=Native(self,_scope(st,b))
        self.job.run(msg)
        return ''

    def run(self):
        # A turn can span several HTTP responses and several native results.
        # The last response is the only one guaranteed not to carry a card.
        self.pending_tool_failures=[] if self.can_ask else None
        try:
            text=self.execute()
            if text:self.emit(text)
        except Cancelled:
            self.events.put(('stopped','\n当前轮已停止，旧审批失效。'))
        except Blocked as exc:
            self.events.put(('text','\n'+str(exc)))
        except Exception as exc:
            with contextlib.suppress(Exception):
                import traceback
                _live_log(self.bridge,'turn_error',cause=type(exc).__name__,line=traceback.extract_tb(exc.__traceback__)[-1].lineno)
            self.events.put(('text','\n本轮原生调用未完成。请检查本机服务或发送「/wb 桥接状态」。'))
        finally:
            if self.pending_tool_failures or self.carried_failures:
                # A follow-up may still put the preceding answer on a card.
                # Keep only bridge-generated failure rows separate until delivery.
                self.events.put(('failures',self.carried_failures+''.join(self.pending_tool_failures or ())))
                self.carried_failures=''
                self.pending_tool_failures=None
            _retire_session(self.bridge,self.st,only_changed=True)
            self.front_finished.set()
            # The host retains an unread front card and its queued events.
            # A completed CLI needs no waiting worker thread.
            if self.detached or self.rt_mode=='main' or self.stopped_card:_background_end(self)
            self.events.put(('end',None))
            if self.output_lost:
                with self.st.io:
                    self.events.discard()
                    if self.st.current is self:self.st.current=None
