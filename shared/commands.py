from copy import copy

# The menu lists what Claude Code declares. A few of its commands are never
# declared here because they work through the control protocol only.
_CC_NATIVE={'/rewind':('回到之前的某一轮，可恢复文件和对话','[轮次]'),'/resume':('选择并继续历史会话','[会话编号]'),
            '/branch':('把当前对话复制一份，在副本中继续','[名称]'),'/plan':('进入计划模式','[任务]'),
            '/btw':('旁问一个问题，不打断任务，也不进入对话','<问题>')}
_CC_ALIASES={'/undo':'/rewind','/checkpoint':'/rewind','/continue':'/resume'}
_S41_NAME=re.compile(r'/[A-Za-z0-9_][A-Za-z0-9_:-]{0,95}')
_CC_SYNC='同步斜杠命令'
_CC_ON='开启斜杠命令自动同步'
_CC_OFF='关闭斜杠命令自动同步'


def _cc_rows(commands):
    """Declared commands by name: description, argument hint, project only."""
    rows={}
    for row in commands if isinstance(commands,list) else ():
        if (not isinstance(row,dict) or not isinstance(row.get('name'),str)
                or not _S41_NAME.fullmatch('/'+row['name'])):continue
        text,hint=(' '.join(_shapes(str(row.get(key) or '')).split()) for key in ('description','argumentHint'))
        rows['/'+row['name']]=(text,hint,text.endswith('(project)'))
    if rows:
        for name,row in _CC_NATIVE.items():rows.setdefault(name,(*row,False))
    return rows

def _cc_slug(name):
    # A flat, lower-case file name also works on Windows. 「:」 separates a
    # plugin from its command and is not allowed there.
    slug=name[1:].lower().replace(':','--')
    return slug if re.fullmatch('[a-z0-9][a-z0-9_-]{0,95}',slug) and slug!='wb' else ''

def _cc_names(rows):
    """The command behind each menu file. Names that differ only in case or in 「:」 share one."""
    names={}
    for name in rows:
        if _cc_slug(name):names.setdefault(_cc_slug(name),name)
    return names

def _cc_template(name,text,hint):
    label=' · '.join(filter(None,('Claude Code',name+(' '+hint if hint else ''),text)))
    # Only a description. WorkBuddy must not read quotes or escapes into it.
    label=label.replace('"',"'").replace('\\','/')
    if len(label)>160:label=label[:159]+'…'
    return ('---\ndescription: "'+label+'"\ndisable-model-invocation: true\n---\n命令 '+name+'\n').encode('utf-8')

# Files written by this and earlier versions. Nothing else is ever changed.
_CC_FILE=re.compile('---\ndescription: "Claude Code · [^\n]*"\ndisable-model-invocation: true\n---\n命令 /[^\\s]+\n'.encode())

def _cc_write(root,pin,rows,*,user):
    """Make our cc-*.md files match the declared commands."""
    wanted={'cc-'+slug+'.md':_cc_template(name,*rows[name][:2]) for slug,name in _cc_names(rows).items()}
    with _cc_directory(root,pin,user=user) as folder:
        for file in sorted({name for name in os.listdir(folder) if re.fullmatch(r'cc-.+\.md',name)}|set(wanted)):
            old,new=_cc_read(folder,file),wanted.get(file)
            if old==new or (old is not None and not _CC_FILE.fullmatch(old)):continue
            if new is None:_cc_remove(folder,file)
            else:_cc_publish(folder,file,new,replace=old is not None)


def _cc_profile(*,create=False):
    home=REAL_HOME/'.workbuddy'
    override=os.getenv('WORKBUDDY_CONFIG_DIR') or os.getenv('CODEBUDDY_CONFIG_DIR')
    unsupported='菜单只能写入本机标准的 WorkBuddy 用户目录。'
    if (override and Path(override)!=home) or REAL_HOME.resolve(strict=True)!=REAL_HOME:
        raise Blocked(unsupported)
    if create:home.mkdir(mode=0o700,exist_ok=True)
    if not home.is_dir() or home.resolve()!=home:raise Blocked(unsupported)
    return home,_identity(home)

def _cc_marker(b):
    # Written by the resident launcher. 「off」 is the user's choice.
    store=getattr(b,'store',None)
    if not store or store.fd is None or store.root!=Path(b.temp):
        raise Blocked('请在常驻桥接的主聊天框管理斜杠命令菜单。')
    AcceptanceStore._private(store.root)
    return store.root/'cc-auto-v1'

def _cc_setting(marker):
    try:marker.lstat()
    except FileNotFoundError:return None
    AcceptanceStore._private(marker,False)
    return _real_read_record(marker,128).decode('ascii')

def _cc_failure(b,stage,exc):
    # Never put an exception message, command name or profile path in the log.
    reason={'version':'读取 Claude Code 版本超时','initialize':'读取命令清单超时',
            'catalog':'无法读取 Claude Code 的命令清单','write':'无法写入用户命令目录，请检查目录权限和链接',
            }[getattr(exc,'stage',stage)]
    with contextlib.suppress(OSError):_live_log(b,'cc_refresh_failed',stage=stage,cause=type(exc).__name__)
    b.cc_notice='斜杠命令菜单未更新。'+reason+'。菜单保留原有内容，下次与 Claude Code 对话时会再更新。'


def _cc_feed(b,commands,*,asked=False):
    """Every list a CLI process reports: when it starts and when it changes.

    Called by the thread that reads the process. The menu is a convenience,
    so nothing here may end the conversation. Return whether the files match.
    """
    rows=_cc_rows(commands)
    if not rows:return False
    b.cc_rows=rows
    # The user's menu is shared by all projects.
    shared={name:row for name,row in rows.items() if not row[2]}
    with b.cc_lock:
        if b.closed or not getattr(b,'store',None):return False
        try:
            # An explicit request also applies while the updates are off.
            if not asked:
                if _cc_setting(_cc_marker(b)) in (None,'off'):return False
                if shared==b.cc_shown:return True
            _cc_write(*_cc_profile(create=asked),shared,user=True)
        except Exception as exc:
            _cc_failure(b,'write',exc)
            return False
        b.cc_shown=shared
        b.cc_notice=''
        return True

def _cc_global_catalog(t):
    # An empty folder has no project commands. The user's own are included.
    with tempfile.TemporaryDirectory(dir=t.bridge.temp,prefix='cc-probe-') as tmp:
        state=State(t.bridge,None,Path(tmp))
        return _cc_probe(t,state,state.workspace)

def _cc_probe(t,state,root):
    probe=Turn(t.bridge,state,t.rid,'',False)
    probe.cancel=t.cancel
    probe.command_probe=True
    probe.check()
    job=Native(probe,root)
    try:
        # Version discovery and process creation have their own bounds.
        # A slow cold start must not exhaust the initialize RPC budget.
        probe.catalog_deadline=time.monotonic()+_CC_INIT_TIMEOUT
        commands=job.handshake()
        probe.check()
        return commands
    finally:job.close()


def _cc_startup(b,stop=None):
    """Ask Claude Code for its commands without holding up the resident service."""
    with b.cc_lock:
        if b.closed or (stop and stop.is_set()) or (b.cc_thread and b.cc_thread.is_alive()):return
        try:
            marker=_cc_marker(b)
            setting=_cc_setting(marker)
            if setting=='off':return
            if setting is None:_cc_save(marker,_cc_profile(create=True)[1])
            task=Turn(b,None,uuid.uuid4().hex,'',False)
            b.cc_cancel=task.cancel
            b.cc_thread=threading.Thread(target=_cc_worker,args=(b,task),name='workbuddy-command-catalog',daemon=True)
            b.cc_notice='正在后台读取 Claude Code 命令清单。'
            b.cc_thread.start()
        except Exception as exc:_cc_failure(b,'write',exc)

def _cc_worker(b,task):
    # The probe has its own cancellation event and never emits into a turn.
    for attempt in range(2):
        try:
            commands=_cc_global_catalog(task)
            if not _cc_rows(commands):raise ValueError('empty catalog')
            return _cc_feed(b,commands)
        except Exception as exc:
            if b.closed or task.cancel.is_set():
                b.cc_notice=''
                return
            _cc_failure(b,'catalog',exc)
            if not isinstance(exc,_CatalogTimeout):return


def _cc_sync(t,msg):
    st,b=t.st,t.bridge
    if not t.desktop_proof or not t.can_ask or t.background_prompt is not None or t.detached:
        return '请在已核验的主聊天框操作。'
    if msg!=_CC_SYNC:
        with b.cc_lock:
            _cc_save(_cc_marker(b),'off' if msg==_CC_OFF else _cc_profile(create=True)[1])
            b.cc_shown=None
            if msg==_CC_OFF:
                b.cc_cancel.set()
                b.cc_notice=''
                return '已停止更新 /cc- 菜单。已有的命令文件保留。发送「/wb '+_CC_ON+'」可恢复。'
        _cc_startup(b)
        return '已开启。菜单会按 Claude Code 的命令清单更新，发送「/wb 桥接状态」可查看进度。'
    t.enter_folder()
    root,pin=_scope(st,b),st.pin
    # An initialize-only process submits no message and resumes no session.
    state=copy(st)
    state.session=None
    commands=_cc_probe(t,state,root)
    if not _cc_rows(commands):raise Blocked('Claude Code 没有返回命令清单，菜单未更新。')
    note='已按 Claude Code 当前的清单更新 /cc- 菜单。' if _cc_feed(b,commands,asked=True) else b.cc_notice or '当前入口不更新 /cc- 菜单。'
    if not _real_active(st):return note
    rows={name:row for name,row in _cc_rows(commands).items() if row[2]}
    if not rows and not any((root/'.codebuddy'/'commands').glob('cc-*.md')):return note+'这个项目没有专属命令。'
    t.emit(note)
    t.show_request('\n\n**这个项目的专属命令**'+_literal('  '.join(rows) or '无'))
    if not t.approval(_CC_SYNC,'让 '+str(root/'.codebuddy'/'commands')+' 中的 cc-*.md 与上方清单一致？这些文件可能被 Git 跟踪。'):return ''
    t.check()
    if st.pin!=pin or _scope(st,b)!=root:raise Blocked('项目已改变，未写入命令文件。')
    try:_cc_write(root,pin,rows,user=False)
    except (OSError,ValueError,RuntimeError):raise Blocked('无法写入项目命令目录，请检查目录权限和链接。') from None
    return '项目专属命令已写入，共 '+str(len(rows))+' 个。'


def _cc_listing(b):
    lines=['**Claude Code 命令**','在输入框输入 /cc- 选择，或直接发送「/名称 参数」。桥接自己的命令以 /wb 开头，发送「/wb」查看。']
    if not b.cc_rows:return '\n\n'.join(lines+['尚未取得命令清单。桥接启动后和每次连接 Claude Code 时都会更新。'])
    lines.append('\n'.join('- `'+name+(' '+hint if hint else '')+'`　'+(text if len(text)<=100 else text[:99]+'…')
                           for name,(text,hint,_) in b.cc_rows.items()))
    return '\n\n'.join(lines)

def _s41_forward(msg):
    # Scope affects launch permissions, never the meaning of a command.
    # Absolute paths and // comments remain ordinary chat messages.
    token=_slash_token(msg)
    return token not in ('','/wb')

def slash41_route(t,msg):
    # Chinese command text has already passed the /wb gate in dispatch.
    if msg=='命令':return msg,_cc_listing(t.bridge)
    if not _bridge_command(msg):return msg,None
    token=_slash_token(msg)
    if token=='/wb':
        return msg,_HELP if msg.rstrip()==token else '未识别该桥接指令。发送「/wb」查看帮助，例如「/wb 桥接状态」。'
    if _CC_SHORTCUT.fullmatch(token):
        name='/'+token[4:]
        if not _S41_NAME.fullmatch(name) or name=='/wb' or not re.fullmatch(r'(?:[ \t].*)?',msg[len(token):],re.S):
            return msg,'命令入口无效。需要参数时请发送「/名称 参数」。'
        # Only the menu writes 「--」 for the 「:」 of a plugin command.
        if name not in t.bridge.cc_rows:name=_cc_names(t.bridge.cc_rows).get(name[1:],name)
        msg=name+msg[len(token):]
    # A native message is one JSON frame even when a newline immediately
    # follows the name.
    return msg,None

def _cc_native(t,msg):
    """Name and argument of a command that only the control protocol offers."""
    token=_slash_token(msg)
    name=_CC_ALIASES.get(token,token)
    declared=(getattr(t.st,'inventory',None) or {}).get('slash_commands') or ()
    if (name not in _CC_NATIVE or token[1:] in declared or name[1:] in declared
            or not t.desktop_proof or not t.can_ask or t.background_prompt is not None):return '',''
    return name,re.sub(r'\A(?:\r\n|\s)','',msg[len(token):])


_PLAN_END='leave'

def _plan_mode(st,on):
    """Claude Code switches when the next message reaches its process."""
    if on:
        st.next_mode='plan'
        return ('已进入计划模式，从下一条消息开始生效。Claude Code 完成计划后会请你确认。'
                '发送「/wb 退出计划模式」可直接离开。')
    if st.next_mode!='plan' and st.cli_mode not in (None,'plan'):return '当前不在计划模式。'
    st.next_mode=_PLAN_END if st.cli_mode in (None,'plan') else None
    return '已退出计划模式，从下一条消息开始生效。'


# Every bridge command is listed here, and only here.
_HELP="""**WorkBuddy · Claude Code**

`/cc-` 开头的是 Claude Code 的命令，`/wb` 开头的是桥接自己的命令。其他文字原样发给 Claude Code。

**Claude Code 命令**
输入 `/cc-` 从菜单选择，或直接发送「/名称 参数」。菜单取自本机 Claude Code，发送「/wb 命令」查看全部和说明。
例如 `/model` 切换模型，`/compact` 压缩上下文，`/clear` 清空上下文，`/rewind` 回到之前某一轮，`/resume` 继续历史会话，`/branch` 在副本中继续，`/btw` 旁问一句，`/plan` 进入计划模式。

**桥接命令**
- 连接：「/wb 桥接状态」「/wb 消息状态」「/wb 接回任务」「/wb 停止任务」「/wb 取消当前审批」
- 进行中的任务：「/wb 任务进度」「/wb 追加指令 要求」「/wb 即时追加 要求」「/wb 队列」「/wb 修改追加 编号 新文字」「/wb 移动追加 编号 位置」「/wb 撤回追加 编号」
- 插话：「/wb 实时对话 要求」「/wb 连续插话 要求」「/wb 可插话 要求」「/wb 开启插话」「/wb 关闭插话」「/wb 查看回复」「/wb 停止本轮」
- 后台：「/wb 后台任务 要求」「/wb 后台通知」「/wb 接回后台卡片」「/wb 并行任务」
- 卡片：「/wb 答题草稿」「/wb 暂存答案」「/wb 提交答案」「/wb 清除答案」「/wb 回答 编号 文字」「/wb 反馈 编号 文字」
- 最近一轮的工具调用：「/wb 工具详情」
- 离开计划模式：「/wb 退出计划模式」
- 命令菜单：「/wb 同步斜杠命令」「/wb 关闭斜杠命令自动同步」「/wb 开启斜杠命令自动同步」"""
