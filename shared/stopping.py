# WorkBuddy closes the reply stream both when the user presses stop and when a
# connection is lost. Only its own record of the same request tells them apart.
_STOP_POLL=.5
_STOP_TAIL=256*1024
_STOP_GRACE=2.


def _client_cancelled(data,rid,since):
    """Whether the newest ending recorded for this exact request is a user stop."""
    needle=rid.encode('ascii')
    for line in reversed(data.splitlines(keepends=True)):
        if needle not in line or b'acp-terminal-state' not in line or not line.endswith(b'\n'):continue
        row=json.loads(line,object_pairs_hook=_unique_pairs)
        if row.get('type')!='acp-terminal-state' or row.get('requestId')!=rid:continue
        when,detail=row.get('timestamp'),row.get('providerData')
        return (type(when) is int and when>=since and row.get('stopReason')=='cancelled'
                and type(detail) is dict and detail.get('finishReason')=='aborted')
    return False


def _watch_client_stop(turn,sid):
    # Started only for a verified desktop request. The record is read-only and
    # can only end this turn, never approve, answer or submit anything.
    if re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}',sid):
        threading.Thread(target=_client_stop_loop,args=(turn,sid),name='wb-client-stop',daemon=True).start()


def _client_stop_loop(turn,sid):
    record=deadline=None
    while not turn.cancel.wait(_STOP_POLL):
        if turn.front_finished.is_set():
            # A short answer can finish just before the record is written.
            if not turn.recovering:return
            if deadline is None:deadline=time.monotonic()+_STOP_GRACE
            elif time.monotonic()>deadline:return
        rid=turn.rid
        try:
            if record is None:record=_task_record(sid)
            # Always read the end again. A rewrite can keep the size, and
            # Windows may delay the modification time of an open file.
            if record is None or not _client_cancelled(_record_tail(record,_STOP_TAIL),rid,turn.created):continue
            # Another record of this task may have appeared since the first
            # lookup. Then neither one proves what the user did.
            if _task_record(sid)!=record:
                record=None
                continue
        except (Blocked,OSError,ValueError,RuntimeError,AttributeError):
            record=None  # Unreadable or being replaced. Keep the running task.
            continue
        with turn.st.io:
            if turn.rid!=rid or not turn.stopped_by_client():continue
        _live_log(turn.bridge,'client_stop')
        return
