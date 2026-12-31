def _command_exit(content):
    if isinstance(content,list) and len(content)==1 and isinstance(content[0],dict) and content[0].get('type')=='text':
        content=content[0].get('text')
    if not isinstance(content,str):return None
    m=re.match(r'Exit code ([1-9][0-9]{0,2})(?:\r?\n|\Z)',content)
    return int(m[1]) if m and int(m[1])<=255 else None


def _d41_nat(n):
    return type(n)==int and 0<=n<=10**12

def _d41_waited(ev):
    waited=getattr(ev.channel,'waited',None)
    return waited() if waited else 0

def _d41_elapsed(ev,row):
    # The CLI reports parallel tools together, after the last one. Leave out
    # the time the user spent on cards in between.
    return max(0,time.monotonic()-row['start']-_d41_waited(ev)+row['waited'])

def _d41_params(ev,tid,name,params):
    """One line saying what a tool is about to do, as in a terminal."""
    row=ev._tools41.get(tid)
    if not row or row.get('args') or type(params)!=dict or not params:return
    value=lambda *keys:next((params[k] for k in keys if type(params.get(k)) is str and params[k].strip()),'')
    if name=='AskUserQuestion':
        rows=params.get('questions')
        if type(rows)!=list:return
        row['args']='共 '+str(len(rows))+' 题'
    else:
        if name in ('Bash','PowerShell'):text=value('command')
        elif name in ('Grep','Glob'):text=value('pattern')+(' · '+value('path') if value('path') else '')
        else:text=value('file_path','notebook_path','url','query','skill','description','path')
        folder=getattr(getattr(ev.channel,'job',None),'folder',None)
        if isinstance(folder,Path) and text.startswith(str(folder)+os.sep):text=text[len(str(folder))+1:]
        if name=='Read' and params.get('offset'):text+=' · 从第 '+str(params['offset'])+' 行'
        text=' '.join((text or json.dumps(params,ensure_ascii=False)).split())
        row['args']='\x60'+(text if len(text)<=200 else text[:199]+'…').replace('\x60','ˋ')+'\x60'
        if params.get('run_in_background') is True:row['args']+=' · 后台执行'
    ev._note(('parameters',tid), '参数 #'+str(ev._numbers[tid])+' · '+row['args'])

def _d41_task(rec):
    parts=[rec['label'],rec['state']]
    if 'tool_uses' in rec:parts.append('工具 '+str(rec['tool_uses'])+' 次')
    if 'total_tokens' in rec:parts.append(str(rec['total_tokens'])+' tokens')
    if 'duration_ms' in rec:parts.append(f"{rec['duration_ms']/1000:.1f} 秒")
    return ' · '.join(parts)

def _d41_rows(ev,n=20,final=False):
    # Copy bounded rows before formatting. Never query the worker process here.
    rows=[]
    for r in list(ev._tools41.values())[-n:]:
        status=r['status']
        if status=='等待结果':
            status='未收到工具结果' if final else '等待回答' if r['name']=='AskUserQuestion' else '等待结果'
            if r['name']!='AskUserQuestion':status+=f' · {_d41_elapsed(ev,r):.1f} 秒'
        rows.append(' · '.join(x for x in (r['label'],r.get('args'),status) if x))
    for rec in list(ev._tasks41.values())[-n:]:
        rows.append(_d41_task(rec))
    return rows

def _d41_settled(job):
    """Keep the rows of a result that is not the last one of this turn."""
    _receipt_other_rows(job,job.ev)
    job._old_event41=job.ev

def _d41_record(job,receipt):
    receipt['elapsed41']=round(max(0,time.monotonic()-getattr(job.turn,'started',time.monotonic())),1)
    if not getattr(job,'session',None) or job.session!=job.st.session:return
    rows=list(getattr(job,'_old_rows41',()))
    if getattr(job,'_old_event41',None) is not job.ev:rows+=_d41_rows(job.ev,final=True)
    # Keep only this task's current session, in memory, outside persistent logs.
    job.st._detail41=dict(session=job.session,summary=_receipt_text(receipt),rows=tuple(rows[-40:]))

def tool_details(st):
    info=getattr(st,'_detail41',None)
    if not info or info['session']!=st.session:return '当前会话在本次启动后还没有完成的对话。'
    lines=[info['summary'],*(info['rows'] or ['最近一轮没有调用工具或子任务。'])]
    if len(info['rows'])>=40:lines.append('仅显示最近的工具和子任务记录。')
    return '\n\n'.join(lines)

def bridge_status(turn):
    st,b=turn.st,turn.bridge
    if turn.desktop_proof and st.meta and not st.origin and not st.session:folder=st.meta
    else:folder=str(_scope(st,b))+('' if st.origin else '（任务自己的目录）')
    lines=['**WorkBuddy · '+VERSION+'**','工作目录　'+folder,'原生会话　'+(st.session[:8]+'…' if st.session else '尚未启动')]
    if st.pending_fork:lines.append('下一条消息从会话 '+st.pending_fork[0][:8]+'… 的所选位置分支。')
    with b.guard:channel=b.live_sessions.get(st)
    if channel and channel.alive():lines.append('Claude Code 进程已连接，可继续对话。')
    lines.append(st.activity.show(st,summary=True))
    if b.cc_notice:lines.append(b.cc_notice)
    if turn.desktop_proof:lines.append('WorkBuddy 客户端身份核验通过。')
    if getattr(turn,'project_notice',''):lines.append(turn.project_notice)
    if st.receipt:lines.append(_receipt_text(st.receipt))
    if st.inventory:
        mode='plan' if st.next_mode=='plan' else (st.plan_from or 'default') if st.next_mode==_PLAN_END and st.cli_mode=='plan' else st.cli_mode or '未返回'
        lines.append('Claude Code '+st.inventory['version']+' · 模型 '+(st.inventory['model'] or '未返回')+' · 权限模式 '+mode)
        for key,title in (('tools','工具'),('agents','子代理'),('skills','Skill'),('mcp','MCP')):
            lines.append(title+'　'+('、'.join(st.inventory[key])[:3000] or '无'))
    else:lines.append('与 Claude Code 对话后，这里会显示它返回的版本、模型和工具清单。')
    return '\n\n'.join(lines)
