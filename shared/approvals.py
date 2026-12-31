_FEEDBACK='拒绝并反馈'
_ADVICE={
    '先解释原因':'请先解释为什么需要这个操作。',
    '缩小改动':'请缩小本次改动的范围。',
    '换个方案':'请换个方案。'
}


class _StopTool(Exception):
    """An explicit stop choice, pending a final check of this request ID."""


_ALWAYS_ABOVE='允许且不再询问（范围见上方）'

def _always_label(updates):
    """Name what Claude Code offers to remember, on the button that accepts it."""
    where={'session':'本会话','localSettings':'本项目','projectSettings':'本项目所有成员','userSettings':'所有项目'}
    parts=[]
    for update in updates:
        kind=update.get('type')
        if kind=='setMode':what='自动接受修改' if update.get('mode')=='acceptEdits' else '切换为 '+str(update.get('mode'))
        elif kind=='addDirectories':what='目录 '+'、'.join(map(str,update.get('directories') or ()))
        else:
            what='、'.join(str(rule.get('toolName'))+('('+str(rule['ruleContent'])+')' if rule.get('ruleContent') else '')
                          for rule in update.get('rules') or () if isinstance(rule,dict)) or str(kind)
        parts.append(where.get(update.get('destination'),str(update.get('destination')))+' '+what)
    label='允许且不再询问 · '+'；'.join(parts)
    return label if len(label)<=160 else _ALWAYS_ABOVE


def _tool_approval(turn,title,detail,always=()):
    """Return False, True, or the updates Claude Code offered to remember."""
    if _real_active(turn.st):detail='项目 '+(turn.st.origin.name or str(turn.st.origin))+' · '+detail
    options=[(NO,'仅拒绝这次操作，由 Claude Code 继续处理。'),(YES,'只允许本次操作。')]
    remember=_always_label(always) if always else None
    if remember:options.append((remember,'由 Claude Code 保存这项许可。'))
    options.append((_FEEDBACK,'不执行本次操作，告诉 Claude Code 如何调整。'))
    # A card holds four options. WorkBuddy has a stop button of its own.
    if not remember:options.append(('停止本轮','拒绝此次操作并中断当前对话轮次。'))
    choice=turn.request(title,detail,options)
    if type(choice) is str and choice==YES:return True
    if remember and type(choice) is str and choice==remember:return list(always)
    if choice=='停止本轮':raise _StopTool()
    if choice==_FEEDBACK:
        choice=turn.request('反馈意见','本次操作不会执行。选择一条意见，或按提示发送自定义意见。',
            [*list(_ADVICE.items()),('结束本轮','拒绝操作并停止。')])
        if choice=='结束本轮':raise _StopTool()
    # Only an issued button is an action. Free text stays a denial reason.
    if isinstance(choice,_Answer):turn.feedback=choice.text
    elif type(choice) is str and choice in _ADVICE:turn.feedback=choice
    elif choice is not None and choice!=NO:raise _ToolDenied('无法核实审批选择。')
    return False


# Display only. Claude Code decided to ask and gets the original input back.
_AV_MAX_ARG = 22000
_AV_MAX_SOURCE = 1024 * 1024
_AV_MAX_SHOWN = 200000


def _av_estimate(name,data,before):
    if name=='Write':
        if set(data)=={'file_path','content'} and type(data['content']) is str:
            return data['content']
        return None
    if name=='Edit':
        edits=[{k:v for k,v in data.items() if k!='file_path'}]
    elif name=='MultiEdit' and set(data)=={'file_path','edits'}:
        edits=data['edits']
    else:return None
    if not isinstance(edits,list) or not 1<=len(edits)<=100:return None
    new=before
    for row in edits:
        if type(row) is not dict or set(row)-{'old_string','new_string','replace_all'}:return None
        old,repl,all_=row.get('old_string'),row.get('new_string'),row.get('replace_all',False)
        if not (type(old) is str and type(repl) is str and type(all_) is bool):return None
        if not old:
            if new:return None
            new=repl
            continue
        if new is None:return None
        if '\r\n' in new and '\n' not in new.replace('\r\n',''):
            old=old.replace('\r\n','\n').replace('\n','\r\n')
            repl=repl.replace('\r\n','\n').replace('\n','\r\n')
        hits=new.count(old)
        if not hits or (not all_ and new.find(old,new.find(old)+1)>=0):return None
        if len(new)+hits*(len(repl)-len(old))>_AV_MAX_SOURCE:
            return None
        new=new.replace(old,repl,-1 if all_ else 1)
    return new


def _av_block(text,language):
    if len(text)>_AV_MAX_SHOWN:
        half=_AV_MAX_SHOWN//2
        text=text[:half]+f'\n\n… 内容过长，此处省略 {len(text)-2*half} 个字符 …\n\n'+text[-half:]
    fence='\x60'*max(3,1+max((len(x) for x in re.findall(r'\x60+',text)),default=0))
    return '\n\n'+fence+language+'\n'+text+('' if text.endswith('\n') else '\n')+fence+'\n\n'


def _av_brief(text):
    text=text.replace('\r\n','\n').replace('\n',' ↵ ').replace('\t',' ⇥ ')
    return text if len(text)<=150 else text[:149]+'…'


def _av_patch(rel,before,after):
    left=(before or '').splitlines(keepends=True)
    right=after.splitlines(keepends=True)
    if max(len(left),len(right))>12000:return None
    a='/dev/null' if before is None else 'a/'+rel
    lines=[]
    plus=minus=size=0
    for i,line in enumerate(difflib.unified_diff(left,right,a,'b/'+rel,n=3)):
        if i>1:
            plus+=line.startswith('+')
            minus+=line.startswith('-')
        if not line.endswith('\n'):line+='\n\\ No newline at end of file\n'
        size+=len(line)
        if size>_AV_MAX_ARG:return None
        lines.append(line)
    if not lines:return None
    patch=''.join(lines)
    return patch.replace('\r\n','\n'),plus,minus


def _av_current(path,folder):
    """The present text of a file, None if it is new. Only used to draw a diff."""
    # A pipe or device never ends. A server path would be contacted before the
    # user has answered. Both simply have no diff.
    if str(path).startswith(('\\\\','//')) and not path.is_relative_to(folder):raise ValueError('no text diff')
    try:
        if not stat.S_ISREG(path.stat().st_mode):raise ValueError('no text diff')
        with open(path,'rb') as stream:raw=stream.read(_AV_MAX_SOURCE+1)
    except FileNotFoundError:return None
    if len(raw)>_AV_MAX_SOURCE or b'\x00' in raw:raise ValueError('no text diff')
    return raw.decode('utf-8')


def approval_view(folder,name,data):
    """Show a request as Claude Code sent it: Markdown and one line for the card."""
    pretty=json.dumps(data,ensure_ascii=False,indent=2)
    if name in ('Bash','PowerShell') and type(data.get('command')) is str:
        extra={k:v for k,v in data.items() if k!='command'}
        view=_av_block(data['command'],'bash' if name=='Bash' else 'powershell')
        if extra:view+=_av_block(json.dumps(extra,ensure_ascii=False,indent=2),'json')
        return view,_av_brief(data['command'])
    if name=='ExitPlanMode' and type(data.get('plan')) is str:return '\n\n'+data['plan']+'\n\n',''
    raw=data.get('notebook_path' if name=='NotebookEdit' else 'file_path')
    if name not in _FILES or type(raw) is not str:
        brief=next((data[k] for k in ('file_path','path','url','query','skill','subagent_type','pattern') if type(data.get(k)) is str),'')
        return _av_block(pretty,'json'),_av_brief(brief)
    path=Path(folder)/raw
    rel=str(path.relative_to(folder)) if path.is_relative_to(folder) else str(path)
    patch=None
    if name!='NotebookEdit':
        try:
            before=_av_current(path,folder)
            after=_av_estimate(name,data,before)
            patch=_av_patch(rel,before,after) if after is not None else None
        except (OSError,ValueError,TypeError):pass  # Claude Code reports a real problem itself.
    if not patch:
        whole=name=='Write' and type(data.get('content')) is str
        return _av_block(data['content'],'text') if whole else _av_block(pretty,'json'),_av_brief(rel)
    body,plus,minus=patch
    kind='新建' if before is None else '覆盖' if name=='Write' else '修改'
    return _av_block(body,'diff'),_av_brief(f'{kind} · +{plus} / −{minus} · {rel}')
