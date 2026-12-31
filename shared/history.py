import datetime

# Sessions and turns come from the transcripts that Claude Code itself keeps.
_HISTORY_GONE='没有找到这个会话的记录。'
# What Claude Code itself writes in the user's name.
_HIST_COMMAND=re.compile(r'\s*(?:<command-message>[^<]*</command-message>\s*)?<command-name>([^<]+)</command-name>\s*'
                         r'(?:<command-message>[^<]*</command-message>\s*)?(?:<command-args>(.*)</command-args>\s*)?',re.S)
_HIST_SHELL=re.compile(r'\s*<bash-input>(.*)</bash-input>\s*',re.S)
_HIST_TAGS='(?:local-command-[a-z]+|bash-[a-z]+|task-notification|system-reminder)'
_HIST_NOTICE=re.compile(r'\s*(?:<'+_HIST_TAGS+r'[ >].*</'+_HIST_TAGS+r'>|\[Request interrupted by user(?: for tool use)?\])\s*',re.S)

def _hist_content(row):
    message=row.get('message')
    return message.get('content') if isinstance(message,dict) else None

def _hist_said(row):
    """What the user sent, on one line, with a command as it was typed. Otherwise None."""
    if row.get('type')!='user' or any(row.get(key) for key in ('isMeta','isSidechain','isCompactSummary')):return None
    content=_hist_content(row)
    if isinstance(content,list):
        blocks=[block for block in content if isinstance(block,dict)]
        if any(block.get('type')=='tool_result' for block in blocks):return None
        content=' '.join(str(block.get('text') or '') for block in blocks)
    if not isinstance(content,str):return None
    source,origin=row.get('promptSource'),row.get('origin')
    kind=origin.get('kind') if isinstance(origin,dict) else None
    if source or kind:
        # Claude Code says where it came from. The text can be anything.
        if source=='system' or kind not in (None,'human'):return None
    elif command:=_HIST_COMMAND.match(content):content=command[1]+' '+(command[2] or '')
    elif command:=_HIST_SHELL.fullmatch(content):content='! '+command[1]
    elif _HIST_NOTICE.fullmatch(content):return None
    return ' '.join(_shapes(content).split())

def _hist_short(text):
    return text if len(text)<=24 else text[:23]+'…'


def _hist_folders(turn):
    # Claude Code resolves links in the path of the folder it works in.
    folder=_scope(turn.st,turn.bridge)
    return list(dict.fromkeys((folder,Path(os.path.realpath(folder)))))

def _hist_places(turn):
    """Where the transcripts of this folder are."""
    root,places=_hist_root(turn.st),[]
    for folder in _hist_folders(turn):
        # The CLI replaces every UTF-16 unit which is not an ASCII letter or
        # digit, and shortens a long name.
        name=re.sub(r'[^a-zA-Z0-9]','-',re.sub(r'[^\0-\uffff]','--',str(folder)))
        places+=root.glob(name[:200]+'-*') if len(name)>200 else [root/name]
    # Releases before 89 gave every task on Windows a place of its own.
    places.append(root/('wb-'+digest(str(Path(turn.st.base).resolve()))[:32]))
    return [place for place in places if place.is_dir()]

def _hist_path(turn,sid):
    """The transcript of one session."""
    name=sid+'.jsonl'
    for path in (*(place/name for place in _hist_places(turn)),*_hist_root(turn.st).glob('*/'+name)):
        if path.is_file():return path
    raise Blocked(_HISTORY_GONE)

def _hist_rows(turn,path):
    with path.open('rb') as lines:
        for line in lines:
            turn.check()
            try:row=json.loads(line)
            except ValueError:continue  # The last line may still be incomplete.
            if isinstance(row,dict):yield row


def _hist_sessions(turn):
    """Sessions of this folder, newest first, including those from a terminal."""
    folders,found=_hist_folders(turn),{}
    for place in _hist_places(turn):
        for path in place.glob('*.jsonl'):
            if path.stem in found or not AcceptanceStore._valid_session(path.stem):continue
            try:
                # Different folders can share a place. A tool may have moved
                # on to a subfolder before the session began.
                first=next((row for row in _hist_rows(turn,path) if isinstance(row.get('cwd'),str)),None)
                if (first and not first.get('isSidechain')
                        and any(Path(first['cwd']).is_relative_to(folder) for folder in folders)):
                    found[path.stem]=path.stat().st_mtime,path
            except OSError:continue
    return dict(sorted(found.items(),key=lambda item:(item[1][0],item[0]),reverse=True))

def _hist_name(turn,path):
    """What a session is about: its title, or how it began."""
    title=made=first=command=''
    try:
        for row in _hist_rows(turn,path):
            if row.get('type')=='custom-title':title=str(row.get('customTitle') or '') or title
            elif row.get('type')=='ai-title':made=str(row.get('aiTitle') or '') or made
            elif not first and (said:=_hist_said(row)):
                if said.startswith('/'):command=command or ('' if _cli_head(said) in _CLI_RESETS else said)
                else:first=said
    except OSError:pass
    return _hist_short(' '.join(_shapes(title or made or first or command or '空会话').split()))

def _hist_pick(turn,rows):
    ordered=list(rows)
    size=2 if len(ordered)>3 else 3
    pages=(len(ordered)+size-1)//size
    page=0
    while True:
        shown=[]
        for sid in ordered[page*size:page*size+size]:
            when,path=rows[sid]
            # WorkBuddy numbers the options itself.
            shown.append((sid,time.strftime('%m-%d %H:%M',time.localtime(when))+' · '+_hist_name(turn,path)))
        names=[label for _,label in shown]
        lookup={label+(' · '+sid[:8] if names.count(label)>1 else '')+('（当前）' if sid==turn.st.session else ''):sid
                for sid,label in shown}
        options=[(label,'会话 '+sid) for label,sid in lookup.items()]
        if page:options.append(('上一页','查看更近的会话。'))
        if page+1<pages:options.append(('下一页','查看更早的会话。'))
        if len(options)<4:options.append(('取消','保留当前会话。'))
        choice=turn.request('历史会话',f'继续哪个会话？当前目录共 {len(ordered)} 个'+(f'，第 {page+1}/{pages} 页。' if pages>1 else '。'),options)
        turn.check()
        if type(choice)!=str:return None
        if choice in lookup:return lookup[choice]
        if choice=='下一页' and page+1<pages:page+=1
        elif choice=='上一页' and page:page-=1
        else:return None


_HistTurn=collections.namedtuple('_HistTurn','number uid before text')

def _hist_turns(turn):
    """The messages that led to the current position, oldest first.

    Each names the message before it, where the conversation can continue
    without it. That is None for the first one. Claude Code cannot return to
    what it has compacted, so those turns only count.
    """
    s=turn.st
    source,at,_=s.pending_fork or (s.session,None,'')
    rows,node={},None
    for row in _hist_rows(turn,_hist_path(turn,source)):
        uid=row.get('uuid')
        if not uid or row.get('isSidechain'):continue
        # Attachments and the note in front of a local command belong to the
        # message that follows them. Nothing continues from there.
        content=_hist_content(row)
        point=(row.get('type') in ('user','assistant','system')
               and not (isinstance(content,str) and content.startswith('<local-command-caveat')))
        node=rows[uid]=dict(uid=uid,kind=row['type'],said=_hist_said(row),point=point,
                            when=row.get('timestamp'),parent=rows.get(row.get('parentUuid')),
                            earlier=rows.get(row.get('logicalParentUuid')))
    if at:node=rows.get(at)
    if not node:raise Blocked(_HISTORY_GONE)
    chain=[]
    while node:
        chain.append(node)
        node=node['parent'] or node['earlier']
    turns,number,before=[],0,None
    for node in reversed(chain):
        if node['earlier'] and not node['parent']:turns,before=[],None
        said=node['said']
        name=_cli_head(said or '')
        if name in _CLI_RESETS:continue  # The first message comes after it.
        if said is not None and name!='/compact':
            number+=1
            if not said:said='图片 · '+_hist_clock(node['when'])
            turns.append(_HistTurn(number,node['uid'],before,_hist_short(said)))
        if node['point'] and (before or node['kind']!='system'):before=node['uid']
    return turns

def _hist_clock(when):
    try:return datetime.datetime.fromisoformat(when).astimezone().strftime('%H:%M:%S')
    except (TypeError,ValueError):return ''


def _select_history(turn,session,pending,**changes):
    # A selection changes local routing only. It cannot send a prompt or
    # claim that Claude Code has already created the selected fork.
    s,b=turn.st,turn.bridge
    turn.check()
    _retire_session(b,s,preserve_cards=True)
    changes.update(session=session,pending_fork=pending,inventory={},receipt=None)
    old={name:getattr(s,name) for name in changes}
    try:
        vars(s).update(changes)
        if getattr(b,'store',None):b.store.save(s)
    except BaseException:
        vars(s).update(old)
        raise
    s.done.clear()


def _pending_fork(obj):
    point=obj.get('pending_fork')
    if point is None:return None
    if type(point) is not list or len(point) not in (2,3):raise ValueError
    source,at,name=(*point,'')[:3]
    if (not source or not AcceptanceStore._valid_session(source) or not AcceptanceStore._valid_session(at)
            or type(name) is not str):raise ValueError
    return [source,at,name]


def _native_source(job):
    """Which conversation the process continues, and from where."""
    t,s=job.turn,job.st
    job.resume,job.fork_at,job.fork_id,job.fork_name=s.session,None,None,''
    if not s.pending_fork or job.aside=='files' or getattr(t,'command_probe',False):return
    if not getattr(t,'desktop_proof',False):raise Blocked('未核实本次 WorkBuddy 请求，未切换会话。')
    # Only an authenticated initialization for this target commits the fork.
    # A failed launch keeps the source and the user's selection.
    job.resume,job.fork_at,job.fork_name=s.pending_fork
    _hist_path(t,job.resume)
    job.fork_id=str(uuid.uuid4())


def _fork_entered(job):
    # Only an authenticated init for the requested fork commits the switch.
    if not job.fork_id or not job.st.pending_fork:return
    if job.session!=job.fork_id or job.st.pending_fork[:2]!=[job.resume,job.fork_at]:
        raise Blocked('会话在启动期间已改变，未切换会话。')
    job.st.pending_fork=None


def resume_action(turn,which=''):
    """/resume for the sessions of this folder."""
    s,b=turn.st,turn.bridge
    which=which.strip().lower()
    if which and not re.fullmatch(r'[a-f0-9][a-f0-9-]{7,35}',which):
        return '请发送 /cc-resume 选择会话，或在命令后加会话编号（至少前 8 位）。'
    rows=_hist_sessions(turn)
    if not rows:return '当前目录还没有可以继续的会话。'
    if which:
        found=[sid for sid in rows if sid.startswith(which)]
        if len(found)!=1:return '没有找到唯一匹配的会话。发送 /cc-resume 可从列表选择。'
        sid=found[0]
    else:sid=_hist_pick(turn,rows)
    if not sid:return '已取消，保留当前会话。'
    if sid==s.session and not s.pending_fork:return '已经在这个会话中，可以直接继续对话。'
    with b.guard:
        if _session_taken(b,s,sid):return _SESSION_TAKEN
    # The mode belongs to the session. Claude Code reports it at the start.
    _select_history(turn,sid,None,cli_mode=None,next_mode=None,plan_from=None)
    return '已切换到会话 '+sid[:8]+'…，下一条消息从那里继续。'


def branch_action(turn,name=''):
    """/branch: continue in a copy. Claude Code makes it with the next message."""
    s=turn.st
    if not s.session and not s.pending_fork:return '还没有可以复制的对话。'
    source,at,_=s.pending_fork or (s.session,None,'')
    _hist_path(turn,source)
    _select_history(turn,s.session,[source,at,' '.join(_shapes(name).split())[:80]])
    return '已从当前位置分支，下一条消息在副本中继续。原对话保留，发送 /cc-resume 可以返回。'
