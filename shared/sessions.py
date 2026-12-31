def _notification_result(event):
    return event.get('type')=='result' and _background_origin(event)


def _restore_route(st,obj):
    bound=obj.get('desktop_bound',False)
    if type(bound) is not bool:raise ValueError
    # Persist the requirement for fresh attestation, never the attestation.
    st.desktop_bound=bound


def _live_binding(st):
    return (st.origin,st.pin)


def _settings_stamp(path):
    """What a running CLI does not pick up by itself, such as another model.

    It applies permission rules at once, and writes them after 「不再询问」.
    Those must not replace the process that owns the background commands.
    """
    try:raw=path.read_bytes()
    except OSError:return None
    try:
        data=json.loads(raw)
        if isinstance(data,dict):
            data.pop('permissions',None)
            if not data:return None  # The first rule can create the file.
            raw=json.dumps(data,sort_keys=True).encode()
    except ValueError:pass
    return hashlib.sha256(raw).hexdigest()


def _live_key(job,opts,env):
    # Never persist the launch environment or expose it in telemetry. A CLI
    # upgrade or a changed setting must take effect on the next turn.
    if not isinstance(job.st,State) or not hasattr(job.b,'live_sessions') or getattr(job.turn,'command_probe',False):
        return None
    paths=[Path(opts[0]),Path(job.b.claude)]
    user=(Path(env['CLAUDE_CONFIG_DIR']) if env.get('CLAUDE_CONFIG_DIR') else Path.home()/'.claude')/'settings.json'
    settings=[user]
    if '--setting-sources' not in opts:settings.extend(job.folder/rel for rel in ('.claude/settings.json','.claude/settings.local.json','.mcp.json'))
    stamps=[_settings_stamp(path) for path in settings]
    try:
        for path in paths:
            try:stat=path.stat()
            except FileNotFoundError:stamps.append(None)
            else:stamps.append((stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns))
        return (job.folder,_identity(job.folder),_live_binding(job.st),job.native_tools,
                bool(getattr(job.turn,'desktop_proof',False)),
                digest(json.dumps([opts,env],sort_keys=True)),tuple(stamps))
    except OSError:
        # A missing fingerprint disables reuse, never delivery.
        return None


def _close_channel(b,channel):
    try:channel.close()
    except Exception as exc:_live_log(b,'native_cleanup_failed',cause=type(exc).__name__)


def close_live_sessions(b):
    with b.guard:
        channels=list(b.live_sessions.values())
        b.live_sessions.clear()
    for channel in channels:_close_channel(b,channel)


def _require_replaceable(channel):
    # The caller holds the reader's lock until it claims the channel.
    if channel.background_controls and channel.alive():
        raise Blocked('仍有待处理的后台卡片，本次未变更设置或发送消息。请先在原任务发送「/wb 接回后台卡片」。')


def _retire_session(b,st,*,only_changed=False,preserve_cards=False):
    # Management commands can select another session without launching a CLI.
    if not isinstance(st,State) or not hasattr(b,'live_sessions'):return
    with b.guard:
        channel=b.live_sessions.get(st)
        if not channel:return
        if channel.session==st.session:
            if channel.alive() and only_changed and channel.binding==_live_binding(st):return
        with channel.guard:
            if preserve_cards:_require_replaceable(channel)
            del b.live_sessions[st]
    _close_channel(b,channel)


_SESSION_TAKEN='另一个 WorkBuddy 任务正在使用这个会话，请在那个任务中继续。'

def _session_taken(b,st,sid):
    """Whether a process of another task works in this session. Called under guard."""
    for other in list(getattr(b,'states',{}).values()):
        if other is st or other.session!=sid:continue
        channel,turn=getattr(b,'live_sessions',{}).get(other),other.current
        if (channel and channel.session==sid and channel.alive() or turn and turn.thread.is_alive()
                and sid in (getattr(other,'using',None),getattr(turn.job,'session',None))):return True
    return False

def _claim_session(b,st,sid):
    # Two processes would write to one transcript. Tasks that were not loaded
    # since the start of the bridge only meet here.
    with b.guard:
        if _session_taken(b,st,sid):raise Blocked(_SESSION_TAKEN+'发送 /cc-branch 可以在副本中继续。')
        st.using=sid


def _save_native_session(job):
    # The CLI already owns this verified session. An I/O error cannot undo
    # init or a successful /clear. Identity and permission errors still fail.
    if not getattr(job.b,'store',None):return
    try:job.b.store.save(job.st)
    except (OSError,_SaveFailed):
        _live_log(job.b,'native_session_save_failed')
        if not getattr(job,'_session_save_warned',False):
            job._session_save_warned=True
            job.turn.emit('\n桥接保存会话时出现异常，当前会话仍可使用。重启后请核对会话。\n')


_RESET_DONE='Claude Code 已清空上下文。'

def _native_reset(job):
    s,b=job.st,job.b
    job.turn.check()
    with s.io:
        if (s.session!=job._reset_binding or _scope(s,b)!=job.folder or
                any(other is not s and job.session==other.session for other in list(getattr(b,'states',{}).values()))):
            raise Blocked('上下文重置期间项目或会话已变化。')
        before=s.session,s.pending_fork
        s.session=job.session
        s.pending_fork=None
        try:
            _save_native_session(job)
        except BaseException:
            s.session,s.pending_fork=before
            raise
        s.done.clear()
        s._late39=None
