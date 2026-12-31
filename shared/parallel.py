def _parallel_report(b,st):
    usage='在其他 WorkBuddy 任务中分别选择独立的本地文件夹，即可并行开发。'
    if not _real_active(st):return '当前任务没有使用本地文件夹。'+usage
    folder=_scope(st,b)
    with b.guard:others=[s for s in b.states.values() if s is not st and _real_active(s)]
    active=overlap=unverified=0
    for other in others:
        # Read only aggregate observations. Never expose another task's
        # path, subject, native session or approval in this chat.
        current=other.current
        if current and current.thread.is_alive():active+=1
        try:path=_scope(other,b)
        except (OSError,Blocked,ValueError):
            unverified+=1
            continue
        if path==folder or path in folder.parents or folder in path.parents or other.pin==st.pin:
            overlap+=1
    return (f'其他已加载项目任务 {len(others)} 个，运行中 {active} 个。与当前目录重叠 {overlap} 个，'
            f'未核实目录 {unverified} 个。'+('重叠目录中的文件可能相互影响。' if overlap else '')+usage)


def _parallel_query(b,st,sid,rid,out,mid=''):
    if (mid or st.meta or (_WIN_ORIGIN and isinstance(out,Output))) and not _real_desktop(sid,rid,st.meta,out,b):
        raise Blocked('未核实本次任务查询。')
    _scope(st,b)
    with st.io:
        key=(rid,'user',mid)
        if key in st.seen:return '该查询已处理，请重新发送。'
        _claim_input(st,key)
    return _parallel_report(b,st)
