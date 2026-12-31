"""In-memory summaries for exactly one interactive invocation. No request content."""
from functools import wraps as _receipt_wraps

def _result_error(event,output=None):
    """Report a failed result in Claude Code's own words."""
    subtype=event.get('subtype')
    label=subtype if type(subtype) is str and subtype and subtype!='success' else 'error'
    errors=event.get('errors')
    texts=[]
    for value in (event.get('result'),*(errors if isinstance(errors,list) else (errors,))):
        if value is None:continue
        text=(value if isinstance(value,str) else json.dumps(value,ensure_ascii=False)).strip()
        if text and text not in texts:texts.append(text)
    # A synthetic assistant message frequently precedes the same failure.
    shown=output is not None and output.has_text and output._replay is None and output._last.strip()=='\n'.join(texts)
    detail='' if shown or not texts else _literal('\n'.join(texts))
    return 'Claude Code 本轮未完成（'+label+'）'+detail

def _receipt_empty():
    return dict(tools=0,completed=0,errors=0,compact=False)

def _receipt_add(total,ev):
    total['tools']+=len(ev.uses)
    total['completed']+=sum(ev.results.values())
    total['errors']+=sum(not value for value in ev.results.values())
    total['compact']|=ev.compacted
    if ev.cancelled_questions:
        total['cancelled_questions']=total.get('cancelled_questions',0)+ev.cancelled_questions

def _receipt_missing_answer(ev,command):
    # finish() accounts for visible result-only text as well as streamed chunks.
    # Automatic compaction is progress. Only explicit /compact has its own summary.
    return not ev.has_text and not ev.uses and not (command=='/compact' and ev.compacted)

def _receipt_start(init):
    # Configuration checks and process creation can fail before run() begins.
    @_receipt_wraps(init)
    def start(job,turn,*args,**kwargs):
        if kwargs.get('aside') or getattr(turn,'activity_only',False):
            return init(job,turn,*args,**kwargs)
        turn.st.receipt=dict(ok=False,status='starting',**_receipt_empty())
        try:
            return init(job,turn,*args,**kwargs)
        except Exception as error:
            status='cancelled' if isinstance(error,Cancelled) else 'start_failed'
            turn.st.receipt=dict(ok=False,status=status,**_receipt_empty())
            if status=='start_failed':_activity_alert(turn,'Claude Code 启动失败')
            raise
    return start

def _receipt_other_rows(job,ev):
    job._old_rows41=(getattr(job,'_old_rows41',[])+_d41_rows(ev,final=True))[-40:]

def _receipt_counts(job):
    # Completed streams are already in the totals. On interruption a turn
    # may still have multiple open foreground responses.
    totals=dict(job._receipt_totals)
    outputs=getattr(job,'_outputs',None)
    if outputs is not None:
        for ev in outputs.active.values():
            _receipt_add(totals,ev)
            if ev is not job.ev:_receipt_other_rows(job,ev)
    elif job.ev is not job._receipt_last:
        _receipt_add(totals,job.ev)
    return totals

def _receipt_result(job,ok,done,total):
    job._receipt_totals=dict(total)
    job._receipt_last=job.ev
    job._receipt_success=ok and not job.additions.failed
    # One process may produce several native results. A successful first
    # result says nothing about a queued instruction or the following result.
    status=('failed' if not ok else 'finishing' if done else 'continuing')
    job.st.receipt=dict(ok=False,status=status,**total)

def _record_receipt(run):
    @_receipt_wraps(run)
    def tracked(job,*args,**kwargs):
        turn=job.turn
        job._receipt_totals=_receipt_empty()
        job._receipt_last=None
        job._receipt_success=False
        job.st.receipt=dict(ok=False,status='running',**job._receipt_totals)
        status='error'
        try:
            result=run(job,*args,**kwargs)
            if job._receipt_success:status='complete'
            elif job.additions.failed:status='failed'
            return result
        except Cancelled:
            status='cancelled'
            raise
        except Blocked:
            if getattr(turn,'refused',False):
                status='refused'
            elif job._receipt_last is not None and not job._receipt_success:
                status='failed'
            else:
                status='blocked'
            raise
        finally:
            lane=job.additions
            pending=getattr(lane,'unconfirmed',None)
            if pending and status=='complete':status='unconfirmed'
            receipt=dict(ok=status=='complete',status=status,**_receipt_counts(job))
            if pending is not None and lane.seq:
                receipt.update(added=lane.seq-lane.removed,unconfirmed=pending)
                if lane.unsent:receipt['unsent']=lane.unsent
                if lane.removed:receipt['removed']=lane.removed
            if getattr(job,'_no_public_text',False):receipt['no_text']=True
            if getattr(job,'_cleanup_failed',False):receipt['cleanup_failed']=True
            _d41_record(job,receipt)
            job.st.receipt=receipt
            _journal_finish(job,status)
            label={'complete':'已完成','failed':'Claude Code 返回错误','cancelled':'已停止',
                   'refused':'已拒绝并停止','blocked':'请求中断或未通过核验','unconfirmed':'追加未确认',
                   'error':'调用异常'}.get(status)
            if label:
                if getattr(turn,'detached',False):label+='。请在原任务发送 /wb 接回任务'
                _activity_alert(turn,label)
            job._receipt_last=None
    return tracked

def _receipt_text(r):
    labels={'starting':'启动中','start_failed':'启动失败','running':'处理中',
            'continuing':'仍在处理追加指令','finishing':'正在结束','complete':'完成',
            'empty':'未完成（Claude Code 未返回正文）',
            'failed':'未完成（CLI 返回错误）','cancelled':'已停止',
            'refused':'已拒绝并停止','blocked':'未完成（已中断或未通过核验）',
            'unconfirmed':'追加指令未确认','error':'未完成（调用异常）'}
    label=labels.get(r.get('status'),'完成' if r['ok'] else '未完成')
    cancelled=r.get('cancelled_questions',0)
    lines=[label]
    if cancelled:
        lines.append('工具 '+str(r['tools']))
        if r['completed']:lines.append('已完成 '+str(r['completed']))
        lines.append('用户已取消 '+str(cancelled))
    else:lines.append('工具完成 '+str(r['completed'])+' / '+str(r['tools']))
    lines.append('错误 '+str(r['errors']-cancelled))
    if r.get('no_text'):lines.append('Claude Code 未返回正文')
    if r.get('cleanup_failed'):lines.append('桥接清理进程异常')
    if r.get('added'):
        unsent=r.get('unsent',0)
        lines.append('追加已接收 '+str(r['added']-r['unconfirmed']-unsent)+' / '+str(r['added']))
        if unsent:lines.append('未提交 '+str(unsent)+' 条')
        if r['unconfirmed']:lines.append('未确认 '+str(r['unconfirmed'])+' 条，未自动重发')
    if r.get('removed'):lines.append('已撤回 '+str(r['removed'])+' 条')
    if r.get('compact'):lines.append('上下文已压缩')
    if 'elapsed41' in r:lines.append('用时 '+str(r['elapsed41'])+' 秒')
    return '最近一轮　'+' · '.join(lines)
