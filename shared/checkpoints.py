# /rewind, which Claude Code offers here only through its control protocol.
# The CLI knows which files it changed, reports them and restores them.
_RW_BOTH,_RW_TALK,_RW_FILES='恢复文件和对话','只恢复对话','只恢复文件'


def _rw_pick(turn,points):
    size=2 if len(points)>3 else 3
    pages=(len(points)+size-1)//size
    page=0
    while True:
        shown={f'第 {point.number} 轮 · {point.text}':point for point in points[page*size:page*size+size]}
        options=[(label,'回到这一轮之前。') for label in shown]
        if page:options.append(('上一页','查看更近的轮次。'))
        if page+1<pages:options.append(('下一页','查看更早的轮次。'))
        if len(options)<4:options.append(('取消','不作改动。'))
        choice=turn.request('回退','回到哪一轮之前？'+(f'第 {page+1}/{pages} 页。' if pages>1 else ''),options)
        turn.check()
        if type(choice)!=str:return None
        if choice in shown:return shown[choice]
        if choice=='下一页' and page+1<pages:page+=1
        elif choice=='上一页' and page:page-=1
        else:return None


def _idle_job(turn,aside):
    """The task's own idle process for a control request, without a message."""
    job=Native(turn,_scope(turn.st,turn.bridge),aside=aside)
    if not job.reused:
        try:job.handshake()
        except BaseException:
            job.close()
            raise
        # The next message can continue in it.
        if not job.fork_id:job.session=job.resume
    return job

def _idle_done(job):
    # Nothing was submitted. Even a stop leaves the process and its
    # background commands to the task.
    job.interrupted=True
    job._release_channel()


def rewind_action(turn,which=''):
    s,b=turn.st,turn.bridge
    if which and not re.fullmatch('[1-9][0-9]{0,8}',which):
        return '请发送 /cc-rewind 选择轮次，或在命令后加轮次编号。'
    points=_hist_turns(turn)[::-1] if s.session else []
    if which:
        if points and int(which)<points[-1].number:return f'第 {which} 轮在上次压缩上下文之前，Claude Code 不能回到那里。'
        points=[point for point in points if point.number==int(which)]
    if not points:return '当前会话没有'+('这一轮。' if which else '可以回退的轮次。')
    if _activity_pending(b,s):return '仍有待处理的后台卡片，请先发送「/wb 接回后台卡片」。'
    point=points[0] if which else _rw_pick(turn,points)
    if point is None:return '已取消，未作改动。'
    label=f'第 {point.number} 轮'
    job,files,note=None,[],''
    try:
        job=_idle_job(turn,'files')
        report=job.rpc('rewind_files',user_message_id=point.uid,dry_run=True)
        if report.get('canRewind') is True:files=[str(name) for name in report.get('filesChanged') or ()]
        else:note='Claude Code：'+str(report.get('error') or '')
        options=[(_RW_BOTH,'文件和对话都回到这一轮之前。'),(_RW_TALK,'文件保持不变。'),(_RW_FILES,'对话保持不变。')]
        if not files:options=options[1:2]
        options.append(('取消','不作改动。'))
        if files:
            turn.show_request('**'+label+'及之后改动的文件** · +'+str(report.get('insertions',0))+' −'
                      +str(report.get('deletions',0))+_literal('\n'.join(files)))
        choice=turn.request('回退','回到'+label+'之前？'+('只由命令改动的文件不会恢复。' if files else '没有可以恢复的文件修改。'+note),options)
        turn.check()
        if type(choice)!=str or choice not in dict(options[:-1]):return '已取消，未作改动。'
        if choice!=_RW_TALK:
            with b.writes:
                turn.check()
                result=job.rpc('rewind_files',user_message_id=point.uid,dry_run=False)
            if result.get('canRewind') is not True:
                raise Blocked('Claude Code 未完成文件回退。'+str(result.get('error') or ''))
            skipped=result.get('skippedLinks')
            turn.emit('已恢复 '+str(len(files))+' 个文件。'+(f'Claude Code 跳过了 {skipped} 个链接。' if skipped else ''))
    finally:
        if job:_idle_done(job)
    if choice==_RW_FILES:return '对话保持不变。'
    source=s.pending_fork[0] if s.pending_fork else s.session
    _select_history(turn,s.session if point.before else None,[source,point.before,''] if point.before else None)
    _live_log(b,'rewind',empty=not point.before)
    return '对话已回到'+label+'之前，下一条消息从那里继续。原对话保留，发送 /cc-resume 可以返回。'


def _side_question(job,question,check,wait):
    """Claude Code answers from the conversation so far and adds nothing to it."""
    channel,rid,replies=job.channel,uuid.uuid4().hex,queue.Queue()
    with channel.guard:channel.asides[rid]=replies
    try:
        job.send(dict(type='control_request',request_id=rid,request=dict(subtype='side_question',question=question)))
        while True:
            check()
            wait()
            try:answer=replies.get(timeout=.15)
            except queue.Empty:
                if channel.ended.is_set():raise Blocked('Claude Code 已退出，没有回答这个问题。')
                continue
            data=answer.get('response')
            if answer.get('subtype')=='success' and isinstance(data,dict) and isinstance(data.get('response'),str):
                return data['response']
            raise Blocked('Claude Code 没有回答这个问题。'+_shapes(str(answer.get('error') or '')))
    finally:
        with channel.guard:channel.asides.pop(rid,None)


def btw_action(turn,question):
    """/btw while no turn is running."""
    if not question.strip():return _BTW_USAGE
    job=_idle_job(turn,'question')
    try:return _side_question(job,question,turn.check,job._make_room_for_control)
    finally:_idle_done(job)

_BTW=re.compile(r'/(?:cc-)?btw(?:\s(.*))?',re.S)
_BTW_USAGE='请在命令后写下问题，例如 /btw 刚才改了哪些文件？'

def _btw_beside(b,sid,rid,out,st,text,mid=''):
    """/btw beside a running turn, which continues undisturbed."""
    if not _real_desktop(sid,rid,st.meta,out,b):raise Blocked('未核实本次 WorkBuddy 请求来源，没有提问。')
    with st.io:
        key=(rid,'user',mid)
        if key in st.seen:return '该问题已处理，请重新发送。'
        _claim_input(st,key)
        turn=st.current
        job=getattr(turn,'job',None)
    if not text.strip():return _BTW_USAGE
    if not job or not job.session:return 'Claude Code 正在启动，请稍后再问。'
    def check():
        if out:out.check()
        if turn.cancel.is_set():raise Cancelled()
    try:return _side_question(job,text,check,lambda:None)
    except Cancelled:raise Blocked('任务已停止，没有回答这个问题。') from None
