def _header(headers, name):
    values = [v for k, v in headers.items() if k.lower() == name]
    if len(values) != 1 or not isinstance(values[0], str):
        raise ValueError("缺少或重复请求头 " + name)
    value = values[0].strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}", value):
        raise ValueError("无效请求头 " + name)
    return value


def _base(model, id_, kind):
    identifier = id_ if id_.startswith("chatcmpl-") else "chatcmpl-" + id_
    return {"id": identifier, "object": kind, "created": int(time.time()), "model": model}


def completion(model, text, id_):
    """Return the JSON-compatible nonstreaming answer."""
    return dict(_base(model, id_, "chat.completion"), choices=[
        {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}])


_CC_TAG='<command-message>cc-'
# What WorkBuddy makes of a menu command. It repeats the arguments at the end.
_CC_EXPANDED=re.compile(
    r'<command-message>cc-([a-z0-9][a-z0-9_-]{0,95})</command-message>[ \t]+<command-name>/cc-\1</command-name>'
    r'(?:\s*\n命令 (/\S+)\s*|[ \t]+<command-args>\s*(.*?)\s*</command-args>\s*\n命令 (/\S+)\s+ARGUMENTS:\s*\3\s*)',re.S)

class _InvalidShortcut(ValueError):pass

_CONTEXT_BLOCK=re.compile(
    r'\s*<(system-reminder(?: data-role="[a-z-]+")?|user_info|environment_details|context)>')

def _query_prefix(raw):
    # Only complete, consecutive desktop metadata blocks may precede the
    # payload. Never hunt for commands or user_query inside hidden context.
    pos=0
    while start:=_CONTEXT_BLOCK.match(raw,pos):
        name=start[1].split()[0]
        closing='</'+name+'>'
        end=raw.find(closing,start.end())
        if end<0 or raw.find('<'+name,start.end(),end)>=0:return ''
        pos=end+len(closing)
    if not pos:return ''
    # The desktop separates a command with line breaks. Spaces in front
    # of the command itself belong to a pasted example.
    payload=re.compile(r'\s*').match(raw,pos).end()
    if raw.startswith('<user_query>',payload):return raw[:payload]
    if raw.startswith(_CC_TAG,payload):return raw[:re.compile(r'(?:\r?\n)*').match(raw,pos).end()]
    return ''

def _cc_expanded(raw):
    if not raw.startswith(_CC_TAG):return raw
    m=_CC_EXPANDED.fullmatch(raw)
    name=m and (m[2] or m[4])
    if not name or not _S41_NAME.fullmatch(name) or _cc_slug(name)!=m[1]:
        raise _InvalidShortcut('没有识别这条菜单命令。请直接发送「/名称 参数」。')
    # The exact name. Only one that looks like a shortcut needs the prefix.
    return ('/cc-' if name.startswith('/cc-') else '/')+name[1:]+(' '+m[3] if m[3] else '')

_IMAGE_QUERY=re.compile(r'(?:<image_local_path>'+_IMAGE_QUERY_ROOT+r'[^<>\r\n]+</image_local_path>\s*){1,4}')

def _query_text(raw):
    # After a failed transport the desktop can send multiple queries in
    # one user message. Keep the latest top-level query, including examples
    # of nested tags, and never forward the surrounding desktop context.
    queries=[]
    depth=end=0
    for mark in re.finditer(r'</?user_query>',raw):
        if mark[0]=='<user_query>':
            if not depth:
                if raw[end:mark.start()].strip():return None
                begin=mark.end()
            depth+=1
        else:
            depth-=1
            if depth<0:break
            if not depth:
                queries.append(raw[begin:mark.start()])
                end=mark.end()
    if depth or not queries:raise ValueError('用户消息标记不完整，请在新任务中重试')
    if raw[end:].strip():return None
    text=queries[-1]
    # The desktop may serialize one image submission in either field order.
    # Strip framing whitespace from the path field only. The normal attachment
    # parser validates the caption exactly as it would in a single field.
    if len(queries)==2 and '<image_local_path>' in raw:
        photos=[i for i,q in enumerate(queries) if _IMAGE_QUERY.fullmatch(q.strip())]
        if len(photos)==1:
            i=photos[0]
            caption=queries[1-i]
            if (not caption.strip() or re.search(r'<(?:system-reminder|environment_details|user_info)\b',caption)
                    or any('<image_local_path>' in part for part,_ in _a41_segments(caption))):
                raise ValueError('图片与提问的对应关系不明确，请重新发送。')
            text=queries[i].strip()+'\n'+caption
        elif not photos and any('<image_local_path>' in part for part,_ in _a41_segments(queries[0])):
            raise ValueError('图片与提问的对应关系不明确，请重新发送。')
    if not text.strip() or '\x00' in text:raise ValueError('用户正文为空或格式不正确')
    return text

def route(body, headers):
    # A connection check can be a plain single message with no conversation headers.
    h = {k.lower(): v for k,v in headers.items()}
    messages = body.get('messages')
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        raise ValueError('缺少用户消息')
    last = messages[-1]
    raw = last.get('content')
    if isinstance(raw, list) and all(isinstance(t,dict) and t.get('type') in ('text','input_text')
                                     and isinstance(t.get('text'), str) for t in raw):
        raw = ''.join(t['text'] for t in raw)
    if not isinstance(raw, str) or not raw.strip() or last.get('role') != 'user':
        raise ValueError('只支持用户文本')
    if h.get('x-agent-type','main').lower() != 'main':
        raise ValueError('只接收主聊天请求')
    sid = h.get('x-conversation-id')
    if not sid:
        if len(messages)>2 or len(raw)>400 or '<user_query>' in raw:
            raise ValueError('未收到会话号，拒绝混用会话')
        return 'probe-'+uuid.uuid4().hex, uuid.uuid4().hex, raw
    h.setdefault('x-agent-type','main')
    h.setdefault('x-conversation-request-id',h.get('x-conversation-message-id') or h.get('x-request-id') or uuid.uuid4().hex)
    prefix=_query_prefix(raw)
    text=raw[len(prefix):]
    if text.startswith('<user_query>') and text.rstrip().endswith('</user_query>'):
        text=_query_text(text)
    elif not text.startswith(_CC_TAG) and not (prefix and _CC_EXPANDED.fullmatch(text.strip())):
        text=None
    if text is None:
        # Free prose between or after tags is never a desktop command.
        # Do not forward a malformed envelope's private context either.
        if (prefix or '<system-reminder' in raw or '<environment_details>' in raw or '<user_info>' in raw
                or ('<user_query>' in raw and _CONTEXT_BLOCK.match(raw))):
            raise ValueError('无法区分工作区信息与用户输入')
        text=raw
    return _header(h,'x-conversation-id'),_header(h,'x-conversation-request-id'),_cc_expanded(text)


def _unique_pairs(pairs):
    # A repeated key could show one value and use another.
    data=dict(pairs)
    if len(data)!=len(pairs):raise ValueError('duplicate key')
    return data
