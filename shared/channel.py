def _write_user(job,uid,content):
    # Only the current input and explicit additions can write a user frame.
    if isinstance(content,str):content=_a41_mentions(content)
    job.send(dict(type='user',uuid=uid,message=dict(role='user',content=content),
                  session_id=job.session or '',parent_tool_use_id=None))


def _native_id(value):
    return isinstance(value,str) and bool(value) and value.isprintable() and not any(c.isspace() for c in value)


def _valid_message_refs(event):
    # Some progress events carry no identifier. A present but unusable one
    # must never turn into an unlabelled receipt or approval.
    if 'user_message_uuid' in event and not _native_id(event['user_message_uuid']):return False
    if 'user_message_uuids' not in event:return True
    batch=event['user_message_uuids']
    return (isinstance(batch,list) and bool(batch) and all(map(_native_id,batch))
            and ('user_message_uuid' not in event or event['user_message_uuid'] in batch))


def _valid_result(event):
    subtype=event.get('subtype')
    sid=event.get('session_id')
    return (isinstance(subtype,str) and (subtype=='success' or re.fullmatch(r'error(?:_[a-z0-9_]+)?',subtype))
            and isinstance(event.get('is_error',False),bool)
            and bool(sid) and AcceptanceStore._valid_session(sid)
            and ('uuid' not in event or _native_id(event['uuid']))
            and _valid_message_refs(event))


def _user_message_ids(event):
    if isinstance(event,_OwnedFrame):return event.owners.copy()
    batch=event.get('user_message_uuids')
    ids={uid for uid in batch if isinstance(uid,str) and uid} if isinstance(batch,list) else set()
    last=event.get('user_message_uuid')
    if isinstance(last,str) and last:ids.add(last)
    return ids


def _background_origin(event):
    origin=event.get('origin')
    return isinstance(origin,dict) and origin.get('kind')=='task-notification'


def _same_session(event,session):
    if 'session_id' not in event:return True
    sid=event['session_id']
    return bool(sid) and (sid==session if session else AcceptanceStore._valid_session(sid))


def _native_receipt_id(event,session=None):
    # Both the durable receipt and the addition queue use exactly this rule.
    # A replay acknowledges a write. It is not itself a final result.
    kind=event.get('type')
    if kind=='user':
        flags=[event[key] for key in ('isReplay','is_replay') if key in event]
        if not flags or any(flag is not True for flag in flags):return None
        uid=event.get('uuid')
    elif kind=='command_lifecycle' and event.get('state') in ('queued','started','completed'):
        uid=event.get('command_uuid')
    else:return None
    if (not _native_id(uid) or _background_origin(event) or not _valid_message_refs(event)
            or ('session_id' in event and not _native_id(event['session_id']))
            or (session and not _same_session(event,session))):return None
    refs=_user_message_ids(event)
    return uid if not refs or uid in refs else None


def _native_packet(line):
    # json.loads otherwise resolves conflicting routes and verdicts by taking
    # the last value. An unambiguous request ID still permits a protocol error.
    conflict=False
    def unique(pairs):
        nonlocal conflict
        data=dict(pairs)
        if len(data)==len(pairs):return data
        conflict=True
        for name in ('type','request_id'):
            if sum(key==name for key,_ in pairs)>1:data.pop(name,None)
        return data
    event=json.loads(line,object_pairs_hook=unique)
    if not conflict:return event
    if isinstance(event,dict) and event.get('type')=='control_request' and _native_id(event.get('request_id')):
        return _UnmatchedControl(type='control_request',request_id=event['request_id'])
    return _InvalidReceipt('duplicate')


class _OwnedFrame(dict):
    """A reader-side association fixed at the time a card or reset arrives."""


class _InvalidReceipt(dict):
    """A diagnostic with no payload, never a terminal or session event."""
    def __init__(self,kind):
        super().__init__(type='invalid_receipt',kind=kind)


class _BackgroundFrame(dict):
    """Reader annotation only. Never trust a marker supplied in the JSON payload."""


class _UnmatchedControl(dict):
    """A foreground request explicitly tagged for some other input."""


class _BackgroundControl(dict):
    """Deliver the live card to a worker even when its output belongs to the mailbox."""


class _ChannelReader:
    """One CLI and its sole reader. Never retain a Turn, card or HTTP response."""
    def __init__(self,proc):
        self.proc=proc
        self.guard=threading.Lock()
        # Request IDs are immutable within the process, including across
        # parked turns. Never enqueue a second copy or replay an old answer.
        self.request_ids=set()
        self.open_controls={}  # request ID -> explicit user message IDs
        self.withdrawn=set()
        self.inbox=queue.Queue(maxsize=512)
        self.closing=threading.Event()
        self.ended=threading.Event()
        self.reader=threading.Thread(target=self.receive,name='wb-cli-reader',daemon=True)
        self.drain_after_result=False
        self.backlog=collections.deque()
        self.results=set()
        self.submitted=set()
        self.started=set()
        # The reader can run ahead of the worker. Track the CLI's init/reset
        # boundary here without changing the task's confirmed session.
        self.read_session=None
        self.reset_owner=None
        self.tools_by_id={}
        self.background_tools={}
        self.stream_route=None
        self.background_controls=set()
        self.idle=False
        self.background=False
        self.activity_stream=None
        self.on_commands=None
        self.writing=threading.Lock()
        self.asides={}  # Control requests whose answer goes past the turn.

    def submitting(self,uid,*,primary=False):
        # The CLI signals when a queued prompt starts. Until then an event may
        # still belong to background work, so submission is not a boundary.
        with self.guard:
            if primary:
                self.submitted.clear()
                self.started.clear()
                self.tools_by_id.clear()
            self.submitted.add(uid)

    @property
    def _bound_session(self):
        return self.read_session or getattr(self,'session',None)

    def _route(self,e,kind):
        # A session can carry several user commands and background messages.
        # Match explicit provenance before touching card or lifecycle state.
        if not _valid_message_refs(e):return 'other'
        if kind!='system' and not _same_session(e,self._bound_session):return 'other'
        if _background_origin(e):return 'background'
        ids=_user_message_ids(e)
        if not ids:return None
        with self.guard:
            return 'other' if ids.isdisjoint(self.submitted) else 'foreground'

    def _remember_tools(self,e,kind,route):
        owners=_user_message_ids(e)
        if kind=='stream_event':
            packet=e.get('event')
            if not isinstance(packet,dict) or packet.get('type')!='content_block_start':return
            if not owners and self.stream_route:owners=self.stream_route[1]
            blocks=[packet.get('content_block')]
        elif kind=='assistant' and isinstance(e.get('message'),dict):
            blocks=e['message'].get('content')
        else:return
        if not owners or not isinstance(blocks,list):return
        with self.guard:
            for block in blocks:
                if not isinstance(block,dict) or block.get('type')!='tool_use':continue
                tid=block.get('id')
                if isinstance(tid,str) and tid:
                    tools=self.background_tools if route=='background' else self.tools_by_id
                    tools.setdefault(tid,set()).update(owners)

    def _register(self,e,key):
        with self.guard:
            if key in self.request_ids or key in self.withdrawn:return None
            self.request_ids.add(key)
            if (isinstance(e,_UnmatchedControl) or not _valid_message_refs(e)
                    or not _same_session(e,self._bound_session)):return _UnmatchedControl(e)
            owners=_user_message_ids(e)
            req=e.get('request')
            tid=req.get('tool_use_id') if isinstance(req,dict) else None
            foreground=self.tools_by_id.get(tid) if isinstance(tid,str) else None
            background=self.background_tools.get(tid) if isinstance(tid,str) else None
            # A tagged tool can precede command_lifecycle.started. Its owner
            # takes precedence over the idle gap between two commands.
            if not owners and foreground and background and not _background_origin(e):
                return _UnmatchedControl(e)
            if _background_origin(e) or (not owners and (background or
                    (not foreground and (self.idle or self.background)))):
                self.background_controls.add(key)
                e=_BackgroundControl(e)
                if not owners and background and len(background)==1:owners=background.copy()
            elif owners and owners.isdisjoint(self.submitted):
                return _UnmatchedControl(e)
            elif not owners:
                candidates=foreground or self.started or self.submitted
                if len(candidates)==1:
                    e=_OwnedFrame(e)
                    owners=e.owners=candidates.copy()
            self.open_controls[key]=owners
            return e

    def _end_stream(self,route,ids):
        if not self.stream_route:return
        owner,started=self.stream_route
        if owner and route and owner!=route:return
        if ids and started and ids.isdisjoint(started):return
        self.stream_route=None

    def _acknowledge(self,e):
        uid=_native_receipt_id(e)
        if not uid:return None
        replay=e['type']=='user'
        if not _same_session(e,self._bound_session):
            # A foreign replay of an outstanding addition is a binding
            # fault for its writer. Never let it update reader ownership.
            return e if replay and AcceptanceStore._valid_session(e['session_id']) else None
        if not replay and e.get('state')=='started':
            with self.guard:
                if uid not in self.submitted:return None
                self.started.add(uid)
                self.idle=self.background=False
        return e

    def _settle_foreground(self,ids):
        self.submitted.difference_update(ids)
        self.started.difference_update(ids)
        self.idle=not self.started
        for tid,owners in list(self.tools_by_id.items()):
            owners.intersection_update(self.submitted)
            if not owners:del self.tools_by_id[tid]
        self._end_stream('foreground',ids)

    def _classify_result(self,e):
        # Verify ownership before consuming a result UUID or retiring a card.
        if not _valid_result(e):return _InvalidReceipt('result')
        uid=e.get('uuid')
        ids=_user_message_ids(e)
        with self.guard:
            if uid and uid in self.results:return None
            notice=_background_origin(e)
            if not notice:
                if not self.submitted or (ids and ids.isdisjoint(self.submitted)):return None
                if not ids:
                    # The CLI labels every foreground result. Without a label
                    # only a single open input leaves no doubt about its owner.
                    owners=self.started or self.submitted
                    if len(owners)!=1:return _InvalidReceipt('result')
                    e=_OwnedFrame(e)
                    ids=e.owners=owners.copy()
            if not _same_session(e,self._bound_session):
                # A conflicting foreground binding is a transport fault.
                # The worker reports it without feeding or settling the result.
                return None if notice else e
            if uid:self.results.add(uid)
            self.background=False
            if notice:
                for tid,owners in list(self.background_tools.items()):
                    owners.difference_update(ids)
                    if not owners:del self.background_tools[tid]
                if ids or not (self.stream_route and self.stream_route[1]):
                    self._end_stream('background',ids)
            else:
                self._settle_foreground(ids)
            for key,owners in list(self.open_controls.items()):
                if (key in self.background_controls)!=notice:continue
                if notice:
                    retire=bool(owners & ids) or (not ids and not owners)
                else:
                    retire=bool(owners & ids) or (not owners and not self.submitted)
                if retire:
                    self.withdrawn.add(key)
                    del self.open_controls[key]
                    self.background_controls.discard(key)
        return e

    def _classify(self,e):
        kind=e.get('type')
        init=kind=='system' and e.get('subtype')=='init'
        if init:
            route=self._route(e,kind)
            if route=='other':return _InvalidReceipt('init')
            if route=='background':
                return _BackgroundFrame(e) if _same_session(e,self._bound_session) else None
            with self.guard:
                if route is None and (self.idle or self.background):
                    return _BackgroundFrame(e) if _same_session(e,self._bound_session) else None
                if not self.submitted:return None
                ids=_user_message_ids(e)
                if self.reset_owner and ids and ids!={self.reset_owner}:return _InvalidReceipt('init')
                sid=e.get('session_id')
                if sid and AcceptanceStore._valid_session(sid) and (not self._bound_session or self.reset_owner):
                    self.read_session=sid
                    self.reset_owner=None
            return e
        if kind=='result':return self._classify_result(e)
        if kind=='command_lifecycle' or (kind=='user' and any(
                e.get(key,False) is not False for key in ('isReplay','is_replay'))):
            return self._acknowledge(e)
        if kind not in ('user','assistant','stream_event','control_request') and not _same_session(e,self._bound_session):
            return None
        if kind=='conversation_reset':
            if _background_origin(e) or not _valid_message_refs(e):return _InvalidReceipt(kind)
            with self.guard:
                owners=_user_message_ids(e)
                if not owners and not self.idle:
                    owners=self.started or self.submitted
                if len(owners)!=1 or not owners<=self.submitted:return _InvalidReceipt(kind)
                if self.reset_owner:return _InvalidReceipt(kind)
                self.reset_owner=next(iter(owners))
                reset=_OwnedFrame(e)
                reset.owners=owners.copy()
                return reset
        content=kind in ('user','assistant','stream_event')
        status=kind in ('system','tool_progress','rate_limit_event')
        if content or status:
            route=self._route(e,kind)
            # Only message_start may carry the original user IDs. The following
            # deltas inherit its provenance through message_stop.
            if kind=='stream_event':
                packet=e.get('event')
                step=packet.get('type') if isinstance(packet,dict) else None
                if step=='message_start':self.stream_route=(route,_user_message_ids(e))
                elif route is None and self.stream_route:route=self.stream_route[0]
                if step=='message_stop':self._end_stream(route,_user_message_ids(e))
            if route=='other':return None
            if content and route:
                self._remember_tools(e,kind,route)
                return _BackgroundFrame(e) if route=='background' else e
        # A retry or a compaction boundary can change text reconciliation,
        # so status events need the same owner checks as visible output.
        notification=kind=='system' and e.get('subtype')=='task_notification'
        with self.guard:
            if status:
                if notification and self.idle:self.background=True
                if route=='background':return _BackgroundFrame(e)
                if not self.submitted and not (notification and self.idle):return None
            if content:
                if self.idle:self.background=True
                if self.background:
                    return _BackgroundFrame(e)
                if not self.submitted:return None
        return e

    def alive(self):
        return not (self.ended.is_set() or self.closing.is_set() or self.proc.stdin.closed
                    or self.proc.poll() is not None)

    def put(self,event):
        # Between turns there is no foreground progress display. Replaying
        # these transient updates into the next turn would both misattribute
        # them and block this sole reader before a later card or result.
        if event:
            kind=event.get('type')
            status=event.get('subtype') if kind=='system' else kind
            if status in ('task_progress','tool_progress','task_notification'):
                with self.guard:
                    if self.idle:return
        if self.activity_stream and event and (isinstance(event,_BackgroundFrame) or _notification_result(event)):
            # Keep the idle reader moving even if a long background response
            # would fill the foreground inbox. Only one wake-up is needed.
            try:
                event=self.activity_stream.capture(event)
                if event is None:return
            except Exception:
                # Observation must never terminate or retry a CLI request.
                self.activity_stream.reset()
        while not self.closing.is_set():
            try:self.inbox.put(event,timeout=.1);return
            except queue.Full:continue

    def _end_controls(self):
        # The reader can see the result before the worker even opens a card.
        # Retire just the requests already read, never those of the next turn.
        with self.guard:
            self.withdrawn.update(self.open_controls)
            self.open_controls.clear()
            self.background_controls.clear()

    def receive(self):
        try:
            with self.proc.stdout as src:
                while not self.closing.is_set():
                    line=src.readline(16*1024*1024+1)
                    if self.closing.is_set():break
                    if not line:break
                    if len(line)>16*1024*1024:
                        self.stream_error='oversize'
                        break
                    if not line.strip():continue
                    e=_native_packet(line)
                    if not isinstance(e,dict):
                        self.stream_error='malformed'
                        break
                    kind,key=e.get('type'),e.get('request_id')
                    # Heartbeats have no conversation content. Queuing them
                    # behind a long wait could hide a later CLI withdrawal.
                    if kind=='keep_alive':continue
                    if self.on_commands:
                        # The answer to initialize, then every later change.
                        body=e if kind=='system' else e.get('response') if kind=='control_response' else None
                        if body is not e and isinstance(body,dict):body=body.get('response')
                        if isinstance(body,dict) and isinstance(body.get('commands'),list):self.on_commands(body['commands'])
                    if kind=='control_response' and self.asides and isinstance(e.get('response'),dict):
                        with self.guard:aside=self.asides.pop(e['response'].get('request_id'),None)
                        if aside is not None:
                            aside.put(e['response'])
                            continue
                    if kind in ('control_request','control_cancel_request') and not _native_id(key):
                        self.put(_InvalidReceipt(kind))
                        continue
                    if kind=='control_request':
                        e=self._register(e,key)
                        if e is None:continue
                        if isinstance(e,_BackgroundControl) and self.activity_stream:
                            sink=self.activity_stream
                            sink.box.notify(sink.sink,'有待处理的原生请求。请在原任务发送 /wb 接回后台卡片')
                    elif kind=='control_cancel_request':
                        if not _valid_message_refs(e) or not _same_session(e,self._bound_session):continue
                        owners=_user_message_ids(e)
                        with self.guard:
                            active=self.open_controls.get(key)
                            if 'origin' in e and _background_origin(e)!=(key in self.background_controls):continue
                            if active and owners and owners.isdisjoint(active):continue
                            self.withdrawn.add(key)
                            self.open_controls.pop(key,None)
                            self.background_controls.discard(key)
                    e=self._classify(e)
                    if e is not None:self.put(e)
                # Keep the pipe open for CLI shutdown output without adding
                # post-result events to a queue that has no consumer.
                if self.closing.is_set() and getattr(self,'drain_after_result',False):
                    while src.read(65536):pass
        except (ValueError,RecursionError):self.stream_error='malformed'
        except OSError:self.stream_error='read'
        finally:
            self.ended.set()
            self._end_controls()
            self.put(None)
