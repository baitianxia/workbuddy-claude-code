"""Bind public reply checkpoints to verified desktop turns, independently of tool delivery."""

_DELIVERY_LABELS = {
    'sent': '已写入 CLI', 'received': 'CLI 已确认接收', 'output': '已返回正文',
    'result': 'CLI 已返回结果', 'failed': 'CLI 返回错误',
    'interrupted': '未收到最终结果', 'flushed': 'HTTP 已写完',
}


def _delivery_binding(b, st):
    # Freeze the original folder. Only the authenticated CLI session may change
    # at init or reset. Never relabel earlier output with a new folder. The
    # constants keep replies readable which an earlier version stored.
    folder = _real_active(st)
    return digest(json.dumps([getattr(st, 'binding', None), st.pin if folder else _identity(st.workspace),
                              '跟随 Claude Code' if folder else '仅对话', b.model, False, False, folder, None], sort_keys=True))


def _delivery_scope(b, st, binding=None):
    return digest(json.dumps([binding or _delivery_binding(b, st), st.session]))


def _reply_matches(b, st, row):
    if (row['pin'], row['session']) != (st.pin, st.session):
        return False
    journal = row.get('journal')
    scope = row.get('scope', journal.record['scope'] if journal else None)
    return scope is None or scope == _delivery_scope(b, st)


def _journal_start(job):
    t = job.turn
    store = getattr(job.b, 'store', None)
    if (not store or not getattr(t, 'desktop_proof', False) or not hasattr(job.st, 'binding')
            or getattr(t, 'command_probe', False)):
        return
    try:
        t.delivery_binding = _delivery_binding(job.b, job.st)
        t.journal = DeliveryJournal(store, job.st, _delivery_scope(job.b, job.st, t.delivery_binding))
        t.journal.note('sent')
        with contextlib.suppress(OSError):  # Retried when the next turn starts.
            DeliveryJournal.prune(store, job.st)
    except Exception:
        job.st.delivery_fault = True


def _journal_event(job, event):
    journal = getattr(job.turn, 'journal', None)
    if not journal:
        return
    typ = event.get('type')
    if typ == 'system' and event.get('subtype') == 'init':
        scope = _delivery_scope(job.b, job.st, job.turn.delivery_binding)
        if scope != journal.record['scope']:
            journal.record['scope'] = scope
            journal._checkpoint('sent')
    elif _native_receipt_id(event, job.session) == job.prompt_uuid:
        journal.note('received')


def _journal_finish(job, status):
    journal = getattr(job.turn, 'journal', None)
    if journal:
        phase = ('result' if status in ('complete', 'unconfirmed') and job._receipt_success else
                 'failed' if status == 'failed' else 'interrupted')
        journal.note(phase, _delivery_scope(job.b, job.st, job.turn.delivery_binding))


def _delivery_ack(out, journal, prior=()):
    # A merged reply travels as a single body even when the socket fails
    # before dispatch returns. Commit only the exact revisions it carries.
    for entry in (*prior, journal):
        if entry is None or entry.saved is None:
            continue
        item = (entry.store, entry.state, entry.saved)
        if isinstance(out, Output):
            out.confirmations.append(item)
        else:
            DeliveryJournal.flushed(*item)


def _delivery_status(b, sid, rid, st, out, mid=''):
    if not _real_desktop(sid, rid, st.meta, out, b):
        raise Blocked('请在原 WorkBuddy 任务中核对消息状态。')
    _scope(st, b)
    with st.io:
        key = (rid, 'user', mid)
        if key in st.seen:
            return '该查询已处理，请重新发送「/wb 消息状态」。'
        _claim_input(st, key)
        store = getattr(b, 'store', None)
        if not store or not hasattr(st, 'binding'):
            return '当前入口仅提供内存接回。请用「/wb 任务进度」核对。'
        try:
            rows = DeliveryJournal.records(store, st, {_delivery_scope(b, st)}, latest=True)
        except Exception:
            rows, st.delivery_fault = [], True
        lines = ['当前会话的消息状态'] if rows else ['当前会话暂无可核实的送达记录。']
        active = getattr(st.current, 'journal', None)
        for r in rows[-10:]:
            tag = time.strftime('%m-%d %H:%M:%S', time.localtime(r['created'] / 1e9))
            phases = ' → '.join(_DELIVERY_LABELS[p] for p in r['events'])
            if r['pending']:
                phases += ' · 传输中' if active and active.record['token'] == r['token'] else ' · 待接回'
            lines.append(f"{tag} · {r['token'][:8]} #{r['seq']} · {phases}")
        if any(r['pending'] for r in rows):
            lines.append('在原任务发送「/wb 接回任务」查看未交付的回复。')
        if rows:
            lines.append('HTTP 写完仅表示连接写入成功，无法确认客户端是否已显示。')
        if getattr(st, 'delivery_fault', False):
            lines.append('部分送达记录未能保存或读取。请核对本机存储和 Claude Code 会话。')
        return '\n\n'.join(lines)


def _durable_pickup(b, st, proof, key, out, *, retry=False):
    # Called with st.io and the foreground dispatch lock held. Live responses
    # and cards always have priority; this fallback cannot recreate callbacks.
    if not proof or st.current is not None:
        return None
    _scope(st, b)
    # Stopped cards and interrupted writers can leave several replies. The user
    # means the last one, so start there. Do not put its contents in st.done.
    # A retry must still match the original binding
    # and the same unflushed pickup, even after another conversation starts.
    inbox, binding = _inbox(b, st)
    stopped = inbox.get(('stopped', binding), {})
    for token, row in reversed(list(stopped.items())):
        if retry and row.get('pickup') != key:
            continue
        if not _reply_matches(b, st, row):
            continue
        message = _ready_text(row)
        if not retry:
            _claim_input(st, key)
        _claim_pickup(st, stopped, token, row, key, out)
        rest = sum(other is not row and _reply_matches(b, st, other) for other in stopped.values())
        if rest:
            message += f'\n\n还有 {rest} 条更早的回复，可再次发送「/wb 接回任务」查看。'
        return message, None
    store = getattr(b, 'store', None)
    if not store or not hasattr(st, 'binding'):
        return None
    pickup = digest(json.dumps(key))
    try:
        pending = DeliveryJournal.records(store, st, {_delivery_scope(b, st)})
        if retry:
            # A repeated read can only return the same undelivered response.
            # Never let it consume a card or the next queued reply.
            pending = [r for r in pending if r.get('pickup') == pickup]
            if not pending:
                return None
        if not pending:
            if getattr(st, 'delivery_fault', False):
                raise ValueError('unavailable')
            return None
        r = pending[-1]
        body = DeliveryJournal.public_text(store, st, r)
    except Exception:
        raise Blocked('未能核实暂存回复，未返回内容。请检查本机存储与原生会话。') from None
    if not retry:
        _claim_input(st, key)
        try:
            updated = dict(r, pickup=pickup, seq=r['seq'] + 1)
            DeliveryJournal._write(store, DeliveryJournal._path(st, r), json.dumps(updated).encode())
            r = updated
        except Exception:
            # The original, verified output remains readable on a read-only disk.
            st.delivery_fault = True
    label = ('已收到 Claude Code 的结果' if 'result' in r['events'] else
             'Claude Code 返回错误' if 'failed' in r['events'] else '未收到最终结果，仅恢复已保存的部分')
    header = '接回 ' + r['token'][:8] + ' · ' + label + '。断开前已显示的内容可能重叠，未重发。'
    if len(pending) > 1:
        header += '还有更早的回复，可再次接回。'
    if isinstance(out, Output):
        out.begin_pickup(st)
        out.confirmations.append((store, st, r))
    else:
        DeliveryJournal.flushed(store, st, r)
    return (header + '\n\n' + (body or '没有已保存的公开正文。'), None)
