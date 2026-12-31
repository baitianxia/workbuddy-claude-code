# The help text is the only list of bridge commands. Nothing else is accepted.
_WB_NAMES=frozenset(re.findall('「/wb ([^ 」]+)',_HELP))
_WB_STATUS='桥接状态'

def _wb_keyword(text):
    return not text.startswith('/') and re.split(r'[:：\s]',text,maxsplit=1)[0] in _WB_NAMES

def _bridge_command(text):
    # Only argument-free local controls ignore trailing whitespace. Neither
    # native command arguments nor pasted, indented examples are trimmed.
    if not text.startswith('/'):return ''
    bare=text.rstrip()
    if bare=='/wb':return bare
    # File names, punctuation and paths are ordinary messages.
    token=_slash_token(text)
    if not (_S41_NAME.fullmatch(token) or _CC_SHORTCUT.fullmatch(token)):return ''
    m=re.fullmatch(r'/wb[ \t]+(\S.*)',text,re.S)
    if m:
        name=m[1].rstrip()
        if _wb_keyword(m[1]):return name if name in _WB_NAMES else m[1]
        if not re.search(r'[:：\s]',name):return bare
    return text

# WorkBuddy can drain a message from its own queue after the last SSE event.
# Keep eligibility in memory only. A restart never recreates it from the ledger.

def _late_text(text):
    return _valid_text(text) and not _control_prefix(text)

def _late_binding(b,st):
    # Read-only status requests also consume ids. Pin the actual session,
    # not the number of requests the bridge has seen.
    try:
        folder=_scope(st,b)
        return (st.meta,st.origin,st.pin,st.session,folder,_identity(folder))
    except (OSError,RuntimeError,Blocked):return None

def _received_result(t):
    # A native error ends its own input just as a success does. A lost
    # connection or unanswered submission is not a terminal receipt.
    job=t.job
    receipt=t.st.receipt or {}
    return bool(job and getattr(job,'native_result_received',False)
                and t.st.session and getattr(job,'session',None)==t.st.session
                and not getattr(job,'_reset_pending',False)
                and not t.cancel.is_set() and not t.refused and not t.pending
                and receipt.get('status') in ('complete','failed') and not receipt.get('unconfirmed'))

def _late_remember(b,st,t):
    # Only explicit /wb additions need to resume a previously bound job.
    # Ordinary desktop messages always take the normal dispatch path.
    if (not getattr(t,'accepts_addition',False) or not t.desktop_proof or not t.can_ask
            or t.realtime or t.background_prompt or not _received_result(t)):return
    binding=_late_binding(b,st)
    if binding:st._late39=(st.receipt,binding)

def _late_addition(b,st,proof,can_ask,text,*,sequential=False):
    grant=getattr(st,'_late39',None)
    if not grant or len(grant)!=2:return False
    receipt,binding=grant
    inbox,index=_inbox(b,st)
    if (not proof or not can_ask or st.current is not None or index in inbox
            or st.receipt is not receipt or (sequential and not receipt.get('ok'))
            or _late_binding(b,st)!=binding):return False
    if not _late_text(text):
        raise Blocked('延后追加仅支持普通文字，管理指令请另开一轮。')
    _scope(st,b)
    return True

def _message_id(headers):
    if not any(k.lower()=='x-conversation-message-id' for k in headers):return ''
    try:return 'message-'+digest(_header(headers,'x-conversation-message-id'))
    except ValueError:raise Blocked('消息编号无效，本条未转发。') from None

def _callback_mark(pair):
    # Fingerprint the callback, not WorkBuddy's rendering of the assistant.
    # Never use this comparison to authorize a card. Live cards must still
    # pass _card_payload against the questions actually issued by the bridge.
    try:
        before,answer=pair
        call,=before['tool_calls']
        fn=call['function']
        args=fn['arguments']
        if isinstance(args,str):args=json.loads(args,object_pairs_hook=_unique_pairs)
        if (before['role']=='assistant' and answer['role']=='tool'
                and call['id']==answer['tool_call_id'] and call.get('type','function')=='function'
                and fn['name']==answer.get('name','AskUserQuestion')=='AskUserQuestion'
                and answer.get('is_error',False) is False and type(args) is dict
                and not set(args)-{'questions','answers'} and type(answer['content']) is str):
            rows=_nq_rows(args['questions'],args,answer['content'])
            if rows:
                rows={q:v.replace('\r\n','\n') for q,v in rows.items()}
                return digest(json.dumps([call['id'],args['questions'],rows],sort_keys=True,ensure_ascii=False))
    except (Blocked,ValueError,TypeError,AttributeError,KeyError,RecursionError):pass
    return digest(json.dumps(pair,sort_keys=True,ensure_ascii=False))
