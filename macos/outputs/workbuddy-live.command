#!/usr/bin/env python3
"""WorkBuddy to Claude Code and a local Ollama model on macOS. Native stream-json adapter."""
import contextlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path.home()
MODELS = ROOT / ".ollama" / "models"
HOST = "127.0.0.1"
WINDOW = "32768"


def binary(name, installed):
    candidate = str(installed) if installed.is_file() else shutil.which(name)
    if not candidate or not os.access(candidate, os.X_OK):
        raise RuntimeError(f"未找到可执行文件 {name}。")
    return candidate


def local_weights(model):
    family, tag = model.split(":")
    path = MODELS / "manifests/registry.ollama.ai/library" / family / tag
    if not path.is_file():
        raise RuntimeError(f"本机没有 {model}，已停止，不下载模型。")
    layers = json.loads(path.read_text())["layers"]
    layer = next((x for x in layers if x["mediaType"].endswith(".model")), None)
    if not layer:
        raise RuntimeError("缺少本地模型权重。")
    blob = MODELS / "blobs" / layer["digest"].replace(":", "-")
    with blob.open("rb") as f:
        if blob.stat().st_size != layer["size"] or f.read(4) != b"GGUF":
            raise RuntimeError("模型大小或 GGUF 文件头异常。")
    return layer["size"]


def environment(temp):
    # No inherited provider tokens, proxies, cloud credentials or CLI overrides.
    env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "TERM", "USER", "LOGNAME")
           if k in os.environ}
    env.update(HOME=temp, TMPDIR=temp, PATH="/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin",
               NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    return env


def cli_env(temp, port, model):
    # WINDOW configures Ollama only. Claude Code reserves its own output budget
    # and decides when to compact the conversation.
    env = environment(temp)
    env.update(CLAUDE_CONFIG_DIR=str(Path(temp) / "claude"),
               ANTHROPIC_BASE_URL=f"http://{HOST}:{port}", ANTHROPIC_API_KEY="ollama",
               ANTHROPIC_MODEL=model, CLAUDE_CODE_SUBAGENT_MODEL=model,
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1",
               DISABLE_TELEMETRY="1", DISABLE_ERROR_REPORTING="1",
               CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS="1")
    for tier in ("OPUS", "SONNET", "HAIKU"):
        env["ANTHROPIC_DEFAULT_" + tier + "_MODEL"] = model
    return env


def api(port, path, data=None, *, timeout=5):
    # Direct loopback only. Do not use system proxies or follow redirects.
    c = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        if data is None:
            c.request("GET", path)
        else:
            c.request("POST", path, json.dumps(data), {"Content-Type": "application/json"})
        r = c.getresponse()
        if r.status != 200:
            raise RuntimeError(f"Ollama {path} 返回 HTTP {r.status}。")
        return json.loads(r.read())
    finally:
        c.close()


def _ollama_ready(proc, log, port, model):
    # Ollama may bind its socket before GPU discovery finishes. Only a
    # read-only readiness probe can be repeated, never an inference request.
    deadline = time.monotonic() + 30

    def remaining():
        if proc.poll() is not None:
            lines = log.read_text(errors="replace").splitlines()
            error = next((s for s in reversed(lines) if "error" in s.lower()), "")
            raise RuntimeError(f"独立 Ollama 启动失败（退出码 {proc.returncode}）。{error[:220]}")
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError("等待本机 Ollama 启动超时（30 秒）。")
        return min(5, left)

    while True:
        try:
            response = api(port, "/api/version", timeout=remaining())
            break
        except (ConnectionRefusedError, TimeoutError):
            time.sleep(min(0.15, remaining()))
    version = response.get("version") if isinstance(response, dict) else None
    if not isinstance(version, str) or not version.strip() or not version.isprintable():
        raise RuntimeError("本机 Ollama 版本响应无效。")
    if api(port, "/api/status", timeout=remaining()).get("cloud", {}).get("disabled") is not True:
        raise RuntimeError("Ollama 没有确认云功能已关闭。")
    info = api(port, "/api/show", {"model": model}, timeout=remaining())
    remaining()
    if info.get("remote_host") or info.get("remote_model"):
        raise RuntimeError("无法确认是本机模型，已停止。")
    return version


@contextlib.contextmanager
def server(ollama, temp, model):
    try:
        with socket.socket() as s:
            s.bind((HOST, 0))
            port = s.getsockname()[1]
    except PermissionError as exc:
        raise RuntimeError(f"当前环境不允许在 {HOST} 开启本地服务端口。") from exc
    env = environment(temp)
    # Ollama reads this once per server, including for later in-task model switches.
    if model == "qwen2.5:14b":
        env["OLLAMA_GO_TEMPLATE"] = "0"
    env.update(OLLAMA_HOST=f"{HOST}:{port}", OLLAMA_MODELS=str(MODELS),
               OLLAMA_NO_CLOUD="1", OLLAMA_NOPRUNE="1", OLLAMA_CONTEXT_LENGTH=WINDOW,
               OLLAMA_NUM_PARALLEL="1", OLLAMA_MAX_LOADED_MODELS="1", OLLAMA_KEEP_ALIVE="5m")
    log = Path(temp) / "ollama.log"
    with log.open("wb") as output:
        proc = subprocess.Popen([ollama, "serve"], cwd=temp, env=env, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
    try:
        version = _ollama_ready(proc, log, port, model)
        print(f"Ollama {version} 已启动，地址为 {HOST}:{port}。已核实云功能关闭。", flush=True)
        yield port
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


_IMAGE_QUERY_ROOT = r'/'

from http.server import BaseHTTPRequestHandler
from collections import OrderedDict
import threading
import uuid

# BEGIN shared/protocol.py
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
# END shared/protocol.py

PORT=18468
LABEL='claude-code'
KEY='wb-local'


import collections
import queue
import select
import secrets
import hashlib

class Cancelled(Exception):
    pass


def trace(base, event, **fields):
    # Only structural facts about the test. Never record requests, transcripts or credentials here.
    line = dict(event=event, time=round(time.time(), 3), **fields)
    with (Path(base)/'events.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps(line, ensure_ascii=False)+'\n')


# BEGIN shared/output.py
class Output:
    def __init__(self,handler,use_stream):
        self.h=handler
        self.live=use_stream
        self.mid=uuid.uuid4().hex
        self.started=False
        self.parts=[]
        self.role_sent=False
        self.wait_started=None
        self.wait_update=None
        self.thought_open=False
        self.last=time.monotonic()
        self.delivery=None
        self.pickup=None
        self.confirmations=[]
        self.pickup_state=None
        self.superseded=False

    def begin_reply(self,turn):
        with turn.st.io:
            self.binding=_reply_snapshot(turn)
            vars(turn.st).setdefault('reply_writers',set()).add(self)

    def begin_pickup(self,st):
        # Called before releasing the dispatch lock. The writer owns this
        # response until its last byte, including the SSE [DONE] marker.
        with st.io:
            st.pickup_writer=self.mid
            self.pickup_state=st

    def _reset_delivery(self):
        if self.delivery:
            st=self.delivery[0].st
            with st.io:
                if getattr(st,'reply_writers',None):st.reply_writers.discard(self)
        st=self.pickup_state
        if st is not None:
            with st.io:
                if st.pickup_writer==self.mid:st.pickup_writer=None
            self.pickup_state=None
        self.delivery=self.pickup=None
        self.confirmations.clear()

    def delivered(self):
        try:self._confirm_delivery()
        finally:self._reset_delivery()

    def delivery_failed(self):
        try:self._recover_delivery()
        finally:self._reset_delivery()

    def _confirm_delivery(self):
        for item in self.confirmations:DeliveryJournal.flushed(*item)
        if self.delivery:
            turn,key,_=self.delivery
            with turn.st.io:
                turn.prior_journals=()
            if getattr(turn,'diagnostic',False) and getattr(turn.st,'query_token',None):
                turn.bridge._query_flushed(turn.st,self.mid)
        # Commit the pickup only after the complete HTTP body has been flushed.
        if self.pickup:
            st,inbox,index,ready=self.pickup
            with st.io:
                if inbox.get(index) is ready:del inbox[index]

    def _recover_delivery(self):
        if not self.delivery:return
        t,key,answer=self.delivery
        st=t.st
        with st.io:
            text,question=answer
            if question or t.diagnostic:
                if not st.done or next(reversed(st.done))!=key or st.done[key][1] is not answer:return
            elif self.superseded:
                # A newer action must not lose this reply, inherit it or have
                # its receipt replaced. Only an explicit, bound pickup reads it.
                if t.desktop_proof:
                    _stopped_replies(t.bridge,st)[self.mid]=dict(self.binding,text=text,pickup=t.pickup_request)
                return
            if question:
                if st.current is not t or (t.pending is not question and t.front_card is not question
                                            and t.shown_tool is not question):return
            elif st.current is not None and not st.current.diagnostic:return
            inbox,index=_inbox(t.bridge,st)
            if index in inbox:return
            _recover_stream(t,text,question,key)

    def send(self,data):
        try:
            self.h.wfile.write(data)
            self.h.wfile.flush()
            self.last=time.monotonic()
        except (OSError,ValueError):
            raise Cancelled()

    def start(self):
        if self.live:
            self.h.send_response(200)
            self.h.send_header('Content-Type','text/event-stream; charset=utf-8')
            self.h.send_header('Cache-Control','no-store')
            self.h.send_header('Connection','close')
            self.h.end_headers()
            self.started=True
            self.send(b': ready\n\n')

    def check(self):
        s=self.h.connection
        try:
            if select.select([s],[],[],0)[0] and s.recv(1,socket.MSG_PEEK)==b'':
                raise Cancelled()
        except (OSError,ValueError):
            raise Cancelled()
        if not self.live:return
        now=time.monotonic()
        if self.wait_started is not None and now-self.wait_update>=60:
            # TCP comments keep the socket open, but are not UI progress.
            minutes=int((now-self.wait_started)//60)
            self.frame({'reasoning_content':f'\n等待 Claude Code 回复 · {minutes} 分钟'})
            self.wait_update=now
        elif now-self.last>1:
            self.send(b': ping\n\n')

    def frame(self,delta,reason=None):
        chunk=_base(LABEL,self.mid,'chat.completion.chunk')
        chunk['choices']=[dict(index=0,delta=delta,finish_reason=reason)]
        self.send(('data: '+json.dumps(chunk,ensure_ascii=False)+'\n\n').encode())

    def role(self):
        if not self.role_sent:
            self.frame({'role':'assistant','content':''})
            self.role_sent=True

    def thought(self,text):
        # The summary the CLI returned, in the client's collapsible channel.
        # It is never part of the answer, its replay buffer or a checkpoint.
        if not self.live or not text or (not self.thought_open and not text.strip()):return
        self.role()
        if not self.thought_open:text='\n\n'+text.lstrip('\r\n')
        self.thought_open=True
        if self.wait_started is not None:self.wait_update=time.monotonic()
        self.frame({'reasoning_content':text})

    def thinking(self):
        # The start of a native thinking block. Signatures and redacted data
        # are never forwarded to the client.
        if not self.live or self.wait_started is not None:return
        self.resume_thinking()
        if not getattr(self,'thinking_shown',False):
            self.thinking_shown=True
            self.frame({'reasoning_content':'Claude Code 正在思考…'})

    def resume_thinking(self):
        if not self.live or self.wait_started is not None:return
        self.role()
        self.wait_started=self.wait_update=time.monotonic()

    def end_thinking(self):
        self.wait_started=self.wait_update=None
        self.thought_open=False

    def progress(self,text):
        # WorkBuddy discards reasoning mixed with tool_calls in one delta.
        # Keep it separate from both the answer and its replay buffer.
        if self.live and text:
            self.role()
            self.frame({'reasoning_content':text})

    def emit(self,s):
        if not self.live or not s:
            return
        self.role()
        self.end_thinking()
        self.frame({'content':s})
        self.parts.append(s)
# END shared/output.py


import difflib
import stat
from types import SimpleNamespace

YES='仅允许本次'
NO='拒绝'

class Blocked(Exception):pass
class _SaveFailed(Blocked):pass

_CC_INIT_TIMEOUT=60

class _CatalogTimeout(Blocked):
    def __init__(self,stage):
        self.stage=stage
        super().__init__(f'读取命令清单超时（{_CC_INIT_TIMEOUT} 秒）。已有斜杠命令仍可使用。')

def project_meta(body):
    first=body['messages'][0]
    if first.get('role')!='system':return None
    content=first.get('content')
    if not isinstance(content,str):return None
    found=re.findall(r'(?m)^<env>\r?\nWorking directory: (/[^\r\n]+)\r?\n',content)
    # WorkBuddy Desktop 5.13 puts workspace metadata in the *first*
    # user_info envelope. Never parse the query, file body or conversation history.
    first_user=next((x for x in body['messages'] if x.get('role')=='user'),{})
    c=first_user.get('content')
    if isinstance(c,list):
        c=''.join(t['text'] for t in c if isinstance(t,dict) and t.get('type') in ('text','input_text') and isinstance(t.get('text'),str))
    if isinstance(c,str):
        prefix=_query_prefix(c)
        info=re.search(r'<user_info>\s*(.*?)</user_info>',prefix,re.S) if prefix.count('<user_info>')==1 and 0<=prefix.find('<user_info>')<256 else None
        if info:
            other=re.findall(r'(?m)^Workspace Folder: (/[^\r\n]+)\r?$',info.group(1))
            if len(other)>1 or (found and other and found!=other):return None
            if not found:found=other
    if len(found)!=1 or len(found[0])>1024 or '\x00' in found[0]:return None
    return found[0]


# BEGIN shared/cards.py
class _QuestionCall(dict):
    """Local presentation data follows a card through redelivery, never into its schema."""
    details=''

def _question_card(questions):
    return dict(id='call_'+secrets.token_hex(12),type='function',function=dict(name='AskUserQuestion',
                arguments=json.dumps({'questions':questions},ensure_ascii=False,separators=(',',':'))))

def card(title,question,options):
    return _question_card([dict(header=title,question=question,multiSelect=False,
              options=[dict(label=k,description=v) for k,v in options])])

def _card_payload(pending,body):
    # Only the exact issued questions and the matching result can be answered.
    try:
        expected=json.loads(pending['function']['arguments'])['questions']
        before,answer=body['messages'][-2:]
        c,=before['tool_calls']
        if before['role']!='assistant' or c['function']['name']!='AskUserQuestion':return None
        if answer['role']!='tool' or c['id']!=answer['tool_call_id'] or c['id']!=pending['id']:return None
        args=c['function']['arguments']
        if isinstance(args,str):args=json.loads(args,object_pairs_hook=_unique_pairs)
        if type(args) is not dict:return None
        if c.get('type','function')!='function' or answer.get('name','AskUserQuestion')!='AskUserQuestion':return None
        if answer.get('is_error',False) is not False or set(args)-{'questions','answers'}:return None
        if json.dumps(args['questions'],sort_keys=True)!=json.dumps(expected,sort_keys=True):return None
        raw=answer['content']
        if type(raw) is not str or ('answers' in args and type(args['answers']) is not dict):return None
        return expected,args,raw
    except (Blocked,TypeError,KeyError,ValueError,AttributeError,IndexError,RecursionError):return None

def chosen(pending,body):
    # Both platform loaders require the button-only entry point.
    return _card_choice(SimpleNamespace(pending=pending,reply_kind=''),body)

def response(text,question=None,stream=True):
    id_=uuid.uuid4().hex
    details=getattr(question,'details','')
    if not stream:
        # No collapsible channel in a non-streaming response. Keep the
        # information needed to choose an option, including long previews.
        msg=completion(LABEL,text+details,id_)
        if question:
            item=msg['choices'][0]
            item['finish_reason']='tool_calls'
            item['message']['tool_calls']=[question]
        return 'application/json',json.dumps(msg,ensure_ascii=False).encode()
    chunks=[]
    def frame(delta,reason=None):
        v=_base(LABEL,id_,'chat.completion.chunk')
        v['choices']=[dict(index=0,delta=delta,finish_reason=reason)]
        chunks.append('data: '+json.dumps(v,ensure_ascii=False)+'\n\n')
    frame(dict(role='assistant',content=''))
    if text:frame(dict(content=text))
    if details:frame(dict(reasoning_content=details))
    if question:frame(dict(tool_calls=[dict(question,index=0)]))
    frame({},'tool_calls' if question else 'stop')
    return 'text/event-stream',(''.join(chunks)+'data: [DONE]\n\n').encode()


def _card_names(spec):
    # A question's button can carry its description. Typing just the name of
    # an option still selects it, as it does on a card with short buttons.
    names=[]
    for o in spec['options']:
        note=o['description'].replace(', ','，') if spec['multiSelect'] else o['description']
        names.append(o['label'].removesuffix(' — '+note))
    return names

def _single_card_reply(kind,spec,value):
    labels=[o['label'] for o in spec['options']]
    if value in labels:return value
    names=_card_names(spec)
    if value in names:return labels[names.index(value)]
    # Free text only conveys feedback once the user chose to decline.
    # Unknown text on the initial approval card is not a decision.
    if (kind,spec['header']) not in (('answer','Claude 提问'),('front','前台插话'),('feedback','反馈意见')):
        return None
    if not _card_text(value):return None
    if kind=='front' and not _valid_text(value):return None
    return _Answer(value)


# Only the matching tool result may authorize a grant. WorkBuddy can encode
# typing the exact label in a card identically to picking that option.
def _grant_labels(title,options):
    names={label for label,_ in options}
    if title=='Claude 提问' or not {NO,YES}<=names:return frozenset()
    if len(names)!=len(options):raise Blocked('审批选项冲突，已停止。')
    return frozenset((YES,))
# END shared/cards.py


# BEGIN shared/ledger.py
def _live_log(b,event,**data):
    if getattr(b,'live',False):
        # Diagnostic output is never a permission or delivery receipt.
        with contextlib.suppress(OSError,ValueError):trace(b.temp,event,**data)


def digest(s):return hashlib.sha256(s.encode()).hexdigest()


def _setup_live(home):
    # The resident launcher uses this path solely as its stable store identity.
    anchor=home/'验收项目'
    anchor.mkdir(mode=0o700,exist_ok=True)
    live_tree(anchor)
    return anchor


def _identity(p):
    st=p.lstat()
    return f'{st.st_dev}.{st.st_ino}'


def _real_active(s):
    """Whether the task works in the folder that WorkBuddy selected for it."""
    return s.origin is not None


def _scope(s,b):
    if not _real_active(s):return s.workspace
    if s.origin!=_real_root(s.meta,b) or _identity(s.origin)!=s.pin:
        raise Blocked('项目已移动或替换，已停止。请新建任务重新选择。')
    return s.origin


def _claim_input(st,key):
    # Dropping the message header must not turn a delivered request into
    # a new submission. Commit the fallback ID in the same ledger write.
    keys=(key,(key[0],'user','')) if key[2] else (key,)
    if isinstance(st.seen,set):st.seen.update(keys)
    else:st.seen.add(*keys)


class _Consumed:
    def __init__(self,store,state,items):
        self.store,self.state,self.ids=store,state,set(items)
        self.pages=[]
        self.tail=set(self.ids)

    # Keep all replay keys, including those of expired cards. Seal full
    # batches before committing the ledger which references them. An
    # interrupted save can leave an unused page, never a missing tombstone.
    PAGE=2048

    def restore_pages(self,pages):
        if type(pages) is not list or not pages:raise ValueError
        for name in pages:
            if type(name) is not str or not re.fullmatch('[0-9a-f]{64}',name):raise ValueError
            path=self.state.base/('consumed-'+name+'.json')
            self.store._private(path,False)
            if path.stat().st_size>self.PAGE*68:raise ValueError
            raw=_read_consumed(path,self.PAGE*68)
            if hashlib.sha256(raw).hexdigest()!=name:raise ValueError
            rows=json.loads(raw)
            if (type(rows) is not list or len(rows)!=self.PAGE
                    or not all(type(k) is str and re.fullmatch('[0-9a-f]{64}',k) for k in rows)
                    or len(set(rows))!=self.PAGE or not self.ids.isdisjoint(rows)):raise ValueError
            self.ids.update(rows)
            self.pages.append(name)

    def freeze(self):
        while len(self.tail)>=self.PAGE:
            rows=sorted(self.tail)[:self.PAGE]
            raw=json.dumps(rows,separators=(',',':')).encode('ascii')
            name=hashlib.sha256(raw).hexdigest()
            self.store._commit(self.state.base/('consumed-'+name+'.json'),raw)
            self.pages.append(name)
            self.tail.difference_update(rows)

    def __len__(self):
        return len(self.ids)

    def __contains__(self,key):
        return digest(json.dumps(key,separators=(',',':'))) in self.ids

    def add(self,key,*aliases):
        with self.state.io:self._add(key,*aliases)

    def _add(self,key,*aliases):
        if key in self:raise Blocked('该请求已处理或已取消。')
        for item in (key,*aliases):
            mark=digest(json.dumps(item,separators=(',',':')))
            if mark not in self.ids:
                self.ids.add(mark)
                self.tail.add(mark)
        # Called before turn.thread.start or turn.wait.put. Do not signal a tool
        # if the durable request tombstone could not be committed.
        try:self.store.save(self.state)
        except (Blocked,OSError,ValueError):
            # The new request hasn't been dispatched. Keep its in-memory
            # replay key and let an unrelated running turn continue.
            t=self.state.current
            if t and t.thread.ident is None:self.state.current=None
            raise Blocked('未能保存防重复记录，本次请求未提交。请检查本机存储。') from None
# END shared/ledger.py

_WIN_ORIGIN=False
REAL_HOME=Path.home()
REAL_PROOF_ROOT=REAL_HOME/'.workbuddy/file-tree-manifests'


def _real_read_record(p,limit,*,tail=False):
    if p.resolve(strict=True)!=p:raise ValueError()
    f=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(f,'rb') as h:
        st=os.fstat(f)
        if (st.st_uid!=os.getuid() or st.st_nlink!=1 or (not tail and st.st_size>limit)
            or st.st_mode&0o022 or not stat.S_ISREG(st.st_mode)):raise ValueError()
        if tail and st.st_size>limit:
            h.seek(st.st_size-limit-1)
            h.readline(limit+1)  # Discard any partial first record.
        remaining=st.st_size-h.tell()
        data=h.read(limit+1)
        if not 0<len(data)<=limit or len(data)!=remaining:raise ValueError()
        return data

def _record_tail(path,limit):return _real_read_record(path,limit,tail=True)

def _task_record(sid):
    """Find the one WorkBuddy history file of a task. Never follow a link."""
    projects=REAL_PROOF_ROOT.parent/'projects'
    if projects.resolve(strict=True)!=projects:return None
    AcceptanceStore._private(projects)
    record=None
    with os.scandir(projects) as groups:
        for index,group in enumerate(groups):
            if index>=8192:return None
            if not group.is_dir(follow_symlinks=False):continue
            candidate=Path(group.path)/(sid+'.jsonl')
            if not os.path.lexists(candidate):continue
            if record is not None:return None
            AcceptanceStore._private(candidate.parent)
            record=candidate
    return record

def _wb_empty_tree_request(sid,rid,meta):
    """An empty tree has no paths. Verify the current desktop request's own cwd."""
    record=_task_record(sid)
    if record is None:return False
    data=_record_tail(record,4*1024*1024)
    needle=rid.encode('ascii')
    found=False
    for line in data.splitlines(keepends=True):
        if needle not in line or not line.endswith(b'\n'):continue
        row=json.loads(line,object_pairs_hook=_unique_pairs)
        if row.get('type')!='message' or row.get('role')!='user':continue
        provider=row.get('providerData')
        if (not isinstance(provider,dict) or provider.get('startsNewUserRequest') is not True
                or provider.get('conversationRequestId')!=rid):continue
        if row.get('sessionId')!=sid or row.get('cwd')!=meta:return False
        found=True
    return found

def _real_root(meta,bridge):
    if not getattr(bridge,'live',False) and not getattr(bridge,'store',None) and getattr(bridge,'project',None) and str(bridge.project)!=meta:return None
    if not meta or not isinstance(meta,str) or not meta.isprintable() or any(ch in meta for ch in ('`','<','>','|')):return None
    # What happens in the folder WorkBuddy selected is up to Claude Code.
    try:
        d=Path(meta)
        return d if d.is_absolute() and str(d)==meta and '..' not in d.parts and d.is_dir() else None
    except (OSError,ValueError):return None


def _wb_peer_install(h):
    if sys.platform!='darwin':return 'platform'
    import ctypes
    port=h.client_address[1]
    if not isinstance(port,int) or not 1<=port<=65535:return 'port'
    test=f'127.0.0.1:{port}->127.0.0.1:{PORT}'
    try:
        rows=subprocess.run(['/usr/sbin/lsof','-nP','-a','-iTCP@127.0.0.1:'+str(PORT),
                      '-sTCP:ESTABLISHED','-Fpn'],capture_output=True,text=True,timeout=3,env={'PATH':'/usr/bin:/bin:/usr/sbin'}).stdout
        matches=set()
        pid=None
        for line in rows.splitlines():
            if line.startswith('p') and line[1:].isdigit():pid=int(line[1:])
            elif line=='n'+test and pid:matches.add(pid)
        if len(matches)!=1:return 'peer'
        if h.connection.getpeername()!=h.client_address:return 'socket'
        proc=ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidpath
        proc.argtypes=[ctypes.c_int,ctypes.c_void_p,ctypes.c_uint32]
        proc.restype=ctypes.c_int
        buf=ctypes.create_string_buffer(4096)
        if proc(matches.pop(),buf,len(buf))<=0:return 'process'
        exe=Path(os.fsdecode(buf.value)).resolve(strict=True)
        bundle=Path('/Applications/WorkBuddy.app')
        if bundle/'Contents' not in exe.parents:
            return 'external-'+('node' if exe.name=='node' else 'helper' if 'buddy' in exe.name.lower() else 'unverified')
        # Validate the installed application rather than relying on a User-Agent.
        requirement='=anchor apple generic and identifier "com.tencent.workbuddy.mac" and certificate leaf[subject.OU] = "FN2V63AD2J"'
        result=subprocess.run(['/usr/bin/codesign','--verify','-R',requirement,str(bundle)],
                env={'PATH':'/usr/bin:/bin'}, stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=8)
        return 'workbuddy' if not result.returncode else 'signature'
    except (OSError,ValueError,AttributeError,subprocess.SubprocessError) as err:
        return 'failed-'+type(err).__name__

def _real_desktop(sid,rid,meta,out,b):
    # No fallback from failed client attestation on a real HTTP connection.
    if not isinstance(out,Output):return False
    if not (meta and re.fullmatch('[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}',sid)
            and re.fullmatch('[0-9a-f]{32}',rid)):return False
    client=_wb_peer_install(out.h)
    if client!='workbuddy':
        _live_log(b,'desktop_origin',client=client)
        return False
    try:
        ws=REAL_PROOF_ROOT.parent/'workspace'
        task=any(p.is_dir() and p.resolve(strict=True)==p and p.lstat().st_uid==os.getuid()
              and not p.lstat().st_mode&0o022 for p in ws.glob('*/'+sid))
        if not task:
            _live_log(b,'desktop_origin',client=client,reason='task')
            return False
        file=REAL_PROOF_ROOT/(sid+'.json')
        if not os.path.lexists(file):
            _live_log(b,'desktop_origin',client=client,source='new-task')
            return True
        manifest=json.loads(_real_read_record(file,2**20),object_pairs_hook=_unique_pairs)
        if type(manifest.get('version')) is not int or manifest['version']!=1:return False
        requests=manifest['requests']
        if not isinstance(requests,dict):return False
        if requests=={}:
            # During an edit WorkBuddy may first remove the last manifest
            # entry. Trust only an existing, already bound project in this case.
            known=b.states.get(sid)
            accepted=bool(known and known.meta==meta and _real_active(known)
                          and known.origin==_real_root(meta,b) and _identity(known.origin)==known.pin)
            _live_log(b,'desktop_origin',client=client,source='empty',match=accepted)
            return accepted
        row=requests[rid] if rid in requests else max(requests.values(),key=lambda v:v['createdAt'])
        tree=row['tree']
        if not re.fullmatch('[0-9a-f]{64}',tree):return False
        data=_real_read_record(REAL_PROOF_ROOT/'trees'/(tree+'.json'),16*1024*1024)
        if hashlib.sha256(data).hexdigest()!=tree:return False
        nodes=json.loads(data,object_pairs_hook=_unique_pairs)
        if nodes==[]:
            ok=_wb_empty_tree_request(sid,rid,meta)
            _live_log(b,'desktop_origin',client=client,source='request',match=ok)
            return ok
        ok=bool(isinstance(nodes,list) and nodes and all(x.get('name') not in ('','.','..')
            and '/' not in x['name'] and x['path']==str(Path(meta)/x['name']) for x in nodes))
        _live_log(b,'desktop_origin',client=client,source='tree',match=ok)
        return ok
    except (Blocked,OSError,TypeError,KeyError,RuntimeError,ValueError,AttributeError) as error:
        _live_log(b,'desktop_origin',client=client,reason=type(error).__name__)
        return False

VERSION='WB-LIVE-89'


def live_tree(project):
    if project is None:return
    p=Path(project)
    if not p.is_dir() or p.resolve()!=p or p.stat().st_uid!=os.getuid() or p.stat().st_mode&0o022:
        raise Blocked('运行目录权限异常。')


import fcntl


def _read_consumed(path,limit):
    with path.open('rb') as f:
        return f.read(limit+1)


# BEGIN shared/store.py
class State:
    """One WorkBuddy task and its Claude Code session."""
    def __init__(self,b,meta,base=None):
        self.meta=meta
        self.base=base or Path(tempfile.mkdtemp(dir=b.temp))
        # Used when WorkBuddy names no folder.
        self.workspace=self.base/'chat'
        self.workspace.mkdir(mode=0o700,exist_ok=True)
        AcceptanceStore._private(self.workspace)
        self.io=threading.RLock()
        self.lock,self.current,self.done=threading.Lock(),None,OrderedDict()
        self.seen=set()
        self.activity=_Activity()
        # The folder from WorkBuddy, from the first message on.
        self.origin=self.pin=None
        self.session=self.receipt=None
        self.inventory={}
        # Where the next message branches off: session, message and name.
        self.pending_fork=None
        # What the CLI last reported, and a change it makes with the next message.
        self.cli_mode=self.next_mode=self.plan_from=None
        self.using=None  # The session its last process was started for.

    def restore(self,b,obj):
        self.session=obj['cli']
        if not AcceptanceStore._valid_session(self.session):raise ValueError
        self.pending_fork=_pending_fork(obj)
        _restore_route(self,obj)
        if obj['pin'] is None:return
        root=_real_root(self.meta,b)
        if not root or _identity(root)!=obj['pin']:
            raise Blocked('原项目目录已改变或无法核实。原会话保留，请核对目录或新建任务。')
        self.origin,self.pin=root,obj['pin']


class _SessionStore:
    LIMIT=512*1024

    def __init__(self,root,project=None):
        self.root=Path(root).expanduser().absolute()
        self.project=Path(project).resolve(strict=True) if project is not None else None
        self.fd=None

    def __exit__(self,*args):
        if self.fd is not None:
            # Hot reload retains this store. Only a real close retires unread
            # background text and its anonymous temporary files.
            inbox=getattr(self,'_inbox34',{})
            for ready in inbox.values():
                if 'events' in ready:ready['events'].discard()
            inbox.clear()
            os.close(self.fd)
            self.fd=None

    @staticmethod
    def _valid_session(session):
        if session is None:return True
        try:return isinstance(session,str) and str(uuid.UUID(session))==session
        except ValueError:return False

    def _base(self,sid):
        return self.root/('s-'+digest(sid)[:32] if _WIN_ORIGIN else 'session-'+digest(sid))

    def _binding(self,sid,meta,model):
        project=str(self.project) if self.project else None
        return digest(json.dumps([str(self.root),project,meta,model,sid],separators=(',',':')))

    def chat_bound(self,sid,model):
        # Keep a previous binding without a folder when Desktop starts sending one.
        old=self._base(sid)/'ledger.json'
        if old.is_symlink() or not old.is_file() or old.stat().st_size>self.LIMIT:return False
        return json.loads(_read_consumed(old,self.LIMIT)).get('binding')==self._binding(sid,None,model)

    def state(self,b,sid,meta):
        if self.fd is None or Path(b.temp).resolve()!=self.root or b.project!=self.project:
            raise Blocked('本机会话的根目录不一致。')
        scope=self._binding(sid,meta,b.model)
        base=self._base(sid)
        try:
            base.mkdir(mode=0o700)
            fresh=True
        except FileExistsError:fresh=False
        self._private(base)
        st=State(b,meta,base)
        st.binding=scope
        try:
            if fresh:
                st.seen=_Consumed(self,st,[])
                self.save(st)
                return st
            path=base/'ledger.json'
            self._private(path,False)
            if path.stat().st_size>self.LIMIT:raise ValueError
            obj=json.loads(_read_consumed(path,self.LIMIT))
            if type(obj.get('v')) is not int or obj['v'] not in (2,3):
                raise Blocked('会话记录版本不受支持，请新建任务。')
            if obj['binding']!=scope:
                raise Blocked('会话绑定的目录或模型已改变，请新建任务。')
            ids=obj['consumed']
            if not (type(ids) is list and len(ids)<=4096 and
                all(type(k) is str and re.fullmatch('[0-9a-f]{64}',k) for k in ids)
                and len(set(ids))==len(ids)):raise ValueError
            st.seen=_Consumed(self,st,ids)
            if obj['v']==3:st.seen.restore_pages(obj['consumed_pages'])
            elif 'consumed_pages' in obj:raise ValueError
            st.restore(b,obj)
            return st
        except (ValueError,KeyError,TypeError,OSError,AttributeError):
            raise Blocked('会话记录不完整，无法安全恢复。请新建任务。') from None

    def save(self,st):
        with st.io:self._save(st)

    def _save(self,st):
        if self.fd is None or st.base.parent!=self.root or not self._valid_session(st.session):
            raise Blocked('会话标识异常，已停止。')
        self._private(st.base)
        st.seen.freeze()
        data=dict(v=3 if st.seen.pages else 2,binding=st.binding,pin=st.pin,cli=st.session,
                  pending_fork=st.pending_fork,consumed=sorted(st.seen.tail))
        if getattr(st,'desktop_bound',False):data['desktop_bound']=True
        if st.seen.pages:data['consumed_pages']=st.seen.pages
        self._commit(st.base/'ledger.json',json.dumps(data,ensure_ascii=True,separators=(',',':')).encode('ascii'))
# END shared/store.py


class AcceptanceStore(_SessionStore):
    """Private, versioned WorkBuddy/Claude Code session binding."""


    @staticmethod
    def _private(path,directory=True):
        st=path.lstat()
        ok=stat.S_ISDIR(st.st_mode) if directory else (stat.S_ISREG(st.st_mode) and st.st_nlink==1)
        if not ok or st.st_uid!=os.getuid() or st.st_mode&0o077:
            raise Blocked('本机会话目录或记录不私有，已停止。')

    def __enter__(self):
        if self.fd is not None:raise Blocked('验收存储已打开。')
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self._private(self.root)
        self.root=self.root.resolve(strict=True)
        p=self.project
        if p is not None and (not p.is_dir() or p==self.root or p in self.root.parents or self.root in p.parents):
            raise Blocked('会话目录和运行目录须位于互不包含的目录。')
        lock=self.root/'.lock'
        fd=os.open(lock,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
        try:
            self._private(lock,False)
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise Blocked('另一个验收服务正在使用这个会话目录。') from None
            for d in (self.root/'claude',self.root/'claude'/'projects'):
                d.mkdir(mode=0o700,exist_ok=True)
                self._private(d)
        except BaseException:
            os.close(fd)
            raise
        self.fd=fd
        return self


    @staticmethod
    def _commit(path,payload):
        fd,tmp=tempfile.mkstemp(prefix='.ledger-',dir=path.parent)
        try:
            with os.fdopen(fd,'wb') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp,path)
            dfd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(dfd)
            finally:os.close(dfd)
        except OSError:
            raise _SaveFailed('无法保存本机会话，请检查本机存储。') from None
        finally:
            with contextlib.suppress(FileNotFoundError):os.unlink(tmp)


# BEGIN shared/details.py
def _command_exit(content):
    if isinstance(content,list) and len(content)==1 and isinstance(content[0],dict) and content[0].get('type')=='text':
        content=content[0].get('text')
    if not isinstance(content,str):return None
    m=re.match(r'Exit code ([1-9][0-9]{0,2})(?:\r?\n|\Z)',content)
    return int(m[1]) if m and int(m[1])<=255 else None


def _d41_nat(n):
    return type(n)==int and 0<=n<=10**12

def _d41_waited(ev):
    waited=getattr(ev.channel,'waited',None)
    return waited() if waited else 0

def _d41_elapsed(ev,row):
    # The CLI reports parallel tools together, after the last one. Leave out
    # the time the user spent on cards in between.
    return max(0,time.monotonic()-row['start']-_d41_waited(ev)+row['waited'])

def _d41_params(ev,tid,name,params):
    """One line saying what a tool is about to do, as in a terminal."""
    row=ev._tools41.get(tid)
    if not row or row.get('args') or type(params)!=dict or not params:return
    value=lambda *keys:next((params[k] for k in keys if type(params.get(k)) is str and params[k].strip()),'')
    if name=='AskUserQuestion':
        rows=params.get('questions')
        if type(rows)!=list:return
        row['args']='共 '+str(len(rows))+' 题'
    else:
        if name in ('Bash','PowerShell'):text=value('command')
        elif name in ('Grep','Glob'):text=value('pattern')+(' · '+value('path') if value('path') else '')
        else:text=value('file_path','notebook_path','url','query','skill','description','path')
        folder=getattr(getattr(ev.channel,'job',None),'folder',None)
        if isinstance(folder,Path) and text.startswith(str(folder)+os.sep):text=text[len(str(folder))+1:]
        if name=='Read' and params.get('offset'):text+=' · 从第 '+str(params['offset'])+' 行'
        text=' '.join((text or json.dumps(params,ensure_ascii=False)).split())
        row['args']='\x60'+(text if len(text)<=200 else text[:199]+'…').replace('\x60','ˋ')+'\x60'
        if params.get('run_in_background') is True:row['args']+=' · 后台执行'
    ev._note(('parameters',tid), '参数 #'+str(ev._numbers[tid])+' · '+row['args'])

def _d41_task(rec):
    parts=[rec['label'],rec['state']]
    if 'tool_uses' in rec:parts.append('工具 '+str(rec['tool_uses'])+' 次')
    if 'total_tokens' in rec:parts.append(str(rec['total_tokens'])+' tokens')
    if 'duration_ms' in rec:parts.append(f"{rec['duration_ms']/1000:.1f} 秒")
    return ' · '.join(parts)

def _d41_rows(ev,n=20,final=False):
    # Copy bounded rows before formatting. Never query the worker process here.
    rows=[]
    for r in list(ev._tools41.values())[-n:]:
        status=r['status']
        if status=='等待结果':
            status='未收到工具结果' if final else '等待回答' if r['name']=='AskUserQuestion' else '等待结果'
            if r['name']!='AskUserQuestion':status+=f' · {_d41_elapsed(ev,r):.1f} 秒'
        rows.append(' · '.join(x for x in (r['label'],r.get('args'),status) if x))
    for rec in list(ev._tasks41.values())[-n:]:
        rows.append(_d41_task(rec))
    return rows

def _d41_settled(job):
    """Keep the rows of a result that is not the last one of this turn."""
    _receipt_other_rows(job,job.ev)
    job._old_event41=job.ev

def _d41_record(job,receipt):
    receipt['elapsed41']=round(max(0,time.monotonic()-getattr(job.turn,'started',time.monotonic())),1)
    if not getattr(job,'session',None) or job.session!=job.st.session:return
    rows=list(getattr(job,'_old_rows41',()))
    if getattr(job,'_old_event41',None) is not job.ev:rows+=_d41_rows(job.ev,final=True)
    # Keep only this task's current session, in memory, outside persistent logs.
    job.st._detail41=dict(session=job.session,summary=_receipt_text(receipt),rows=tuple(rows[-40:]))

def tool_details(st):
    info=getattr(st,'_detail41',None)
    if not info or info['session']!=st.session:return '当前会话在本次启动后还没有完成的对话。'
    lines=[info['summary'],*(info['rows'] or ['最近一轮没有调用工具或子任务。'])]
    if len(info['rows'])>=40:lines.append('仅显示最近的工具和子任务记录。')
    return '\n\n'.join(lines)

def bridge_status(turn):
    st,b=turn.st,turn.bridge
    if turn.desktop_proof and st.meta and not st.origin and not st.session:folder=st.meta
    else:folder=str(_scope(st,b))+('' if st.origin else '（任务自己的目录）')
    lines=['**WorkBuddy · '+VERSION+'**','工作目录　'+folder,'原生会话　'+(st.session[:8]+'…' if st.session else '尚未启动')]
    if st.pending_fork:lines.append('下一条消息从会话 '+st.pending_fork[0][:8]+'… 的所选位置分支。')
    with b.guard:channel=b.live_sessions.get(st)
    if channel and channel.alive():lines.append('Claude Code 进程已连接，可继续对话。')
    lines.append(st.activity.show(st,summary=True))
    if b.cc_notice:lines.append(b.cc_notice)
    if turn.desktop_proof:lines.append('WorkBuddy 客户端身份核验通过。')
    if getattr(turn,'project_notice',''):lines.append(turn.project_notice)
    if st.receipt:lines.append(_receipt_text(st.receipt))
    if st.inventory:
        mode='plan' if st.next_mode=='plan' else (st.plan_from or 'default') if st.next_mode==_PLAN_END and st.cli_mode=='plan' else st.cli_mode or '未返回'
        lines.append('Claude Code '+st.inventory['version']+' · 模型 '+(st.inventory['model'] or '未返回')+' · 权限模式 '+mode)
        for key,title in (('tools','工具'),('agents','子代理'),('skills','Skill'),('mcp','MCP')):
            lines.append(title+'　'+('、'.join(st.inventory[key])[:3000] or '无'))
    else:lines.append('与 Claude Code 对话后，这里会显示它返回的版本、模型和工具清单。')
    return '\n\n'.join(lines)
# END shared/details.py

# BEGIN shared/events.py
from itertools import count as _tool_numbers


class _MessageOutputs:
    """Keep one output filter per native response, including idle notifications."""
    def __init__(self, create, uid=None, first=None):
        self.create = create
        self.active = {uid:first} if first is not None else {}
        self.current = uid
        self.stream = None

    def lookup(self, owners):
        if not owners:return self.active.get(self.current)
        matches = owners.intersection(self.active)
        return self.active[next(iter(matches))] if len(matches) == 1 else None

    def select(self, packet, awaiting=None, *, background=False):
        kind = packet.get('type')
        owners = _user_message_ids(packet)
        if awaiting is not None:owners.intersection_update(awaiting)
        if kind == 'command_lifecycle':
            owners = {packet['command_uuid']}
        # Only the stream itself can reassign the next untagged delta. An
        # assistant snapshot, tool or result for another owner cannot do so.
        if background and kind=='result' and not owners:
            # Tagged background replies may overlap an unrelated anonymous
            # notification. Give the latter only its own anonymous stream.
            uid = None
        elif len(owners) == 1:
            uid = next(iter(owners))
        elif owners:
            # A merged snapshot belongs to the stream it completes. If
            # none started, use the first live ID in the CLI's own order.
            uid = next(key for key in (self.stream, self.current, *self.active,
                       *packet['user_message_uuids']) if isinstance(key,str) and key in owners)
        elif self.current in self.active:
            uid = self.current
        else:
            uid = next(iter(awaiting)) if awaiting and len(awaiting) == 1 else None
        if kind == 'stream_event' and not packet.get('parent_tool_use_id'):
            event = packet.get('event')
            step = event.get('type') if isinstance(event,dict) else None
            if step == 'message_start':
                self.stream = uid
            elif self.stream is not None:
                if not owners:uid = self.stream
                if step == 'message_stop' and uid == self.stream:self.stream = None
        if uid not in self.active:
            self.active[uid] = self.create()
        if kind != 'result':
            self.current = uid
        return self.active[uid]

    def retire(self, answered, selected):
        settled = []
        for uid, events in list(self.active.items()):
            if uid in answered or events is selected:
                settled.append(self.active.pop(uid))
        if self.stream not in self.active:
            self.stream = None
        if self.current not in self.active:
            self.current = next(reversed(self.active), None)
        return settled


class _AnswerReplay:
    """Compare only public text from adjacent attempts in one CLI result."""
    def __init__(self, previous, retry):
        self.previous = previous
        self.retry = retry
        self.matched = 0
        self.thought = False

    def push(self, text, final=False):
        # A retry can replay a whole prefix before continuing. Without a retry
        # signal require both a second thinking phase and an exact full match.
        left = len(self.previous) - self.matched
        if (self.retry or self.thought) and self.previous.startswith(text[:left], self.matched):
            if len(text) >= left and (self.retry or (final and len(text) == left)):
                return text[left:]
            if not final and len(text) <= left:
                self.matched += len(text)
                return None  # Still ambiguous. No need to copy the matched prefix.
        different = self.previous[:self.matched] + text
        return '\n\n' + different if self.thought and different else different


class NativeEvents:
    """Sort Claude Code events into answer text and collapsible progress."""
    def __init__(self, channel, *, tool_numbers=None):
        self.channel = channel
        # Each result owns its own CLI identifiers. Only the displayed number
        # continues across foreground results in one WorkBuddy turn.
        self._tool_numbers = tool_numbers if tool_numbers is not None else _tool_numbers(1)
        self.has_text = self.compacted = self._done = False
        self.uses, self.results, self._numbers = {}, {}, {}
        self.cancelled_questions = 0
        self._events, self._marks = collections.OrderedDict(), set()
        self._msg = ''
        self._parts, self._last, self._block = [], '', 0
        self._after_tool = 0
        self._kinds = {}
        self._thinking_block = None
        self._tool_gap = False
        self._display_tail = '\n\n'
        self.limited = False
        self._replay = None
        self._previous = ''
        self._retry = self._intervened = False
        self._tools41={}
        self._tasks41={}
        self._phase41='等待模型'
        self._compact41={}
        self.rate_status=''
        self._pending_tools={}

    @staticmethod
    def _id(value):
        return value if isinstance(value, str) and 0 < len(value) <= 256 else ''

    def compact_text(self):
        sizes=[label+f'{self._compact41[key]:,} tokens' for key,label in (('pre_tokens','压缩前 '),('post_tokens','压缩后 '))
               if key in self._compact41]
        return ' · '.join(['上下文已压缩',*sizes])+'。'

    def _note(self, key, text, *, error=False):
        if key in self._marks:
            return
        self._marks.add(key)
        # The CLI's public text never goes through this path. Only formatted
        # tool events and already filtered previews may be collapsed.
        if getattr(self.channel,'group_progress',False) is True:
            if key[0] in ('use','parameters'):
                self._pending_tools.setdefault(key[1],[]).append(text)
                return
            if key[0]=='result':
                # Request, parameters and outcome share a single row. Tools of
                # one message then keep the order in which they returned.
                pending=self._pending_tools.pop(key[1],[])
                # A failure is shown on its own, away from an earlier request row.
                params=self._tools41[key[1]].get('args','') if pending or error else ''
                if params:
                    label,separator,preview=text.partition('\n\n')
                    text=label+' · '+params+separator+preview
            elif key[0]=='progress':
                self._report_tool(key[1])
        progress = getattr(self.channel, 'progress', None)
        note = '\n\n' + text + '\n\n'
        # WorkBuddy can render the content of a tool_calls response twice.
        # Only our own failed-tool rows may move, never CLI text or previews
        # shown for an approval. Event identity was checked above.
        if error and key[0]=='result':
            failures=getattr(self.channel,'pending_tool_failures',None)
            if isinstance(failures,list):
                failures.append(note)
                return
        if error or not progress:
            self.channel.emit(note)
            self._display_tail, self._tool_gap = '\n\n', False
        else:
            progress(note)

    def _report_tool(self,tid):
        rows=self._pending_tools.pop(tid,None)
        if rows:self.channel.progress('\n\n'+' · '.join(rows)+'\n\n')

    def _display(self, text, final=False):
        if self._replay:
            text = self._replay.push(text, final)
            if text is None:
                return ''
            self._replay = None
        # Folded tools no longer supply line breaks in the answer. Separate
        # paragraphs after reconciliation, without changing the CLI prefix.
        if text:
            if self._tool_gap and text.strip('\r\n'):
                head = text[:4].replace('\r', '')
                before = len(self._display_tail) - len(self._display_tail.rstrip('\n'))
                after = len(head) - len(head.lstrip('\n'))
                text = '\n' * max(0, 2 - before - after) + text
                self._tool_gap = False
            self._display_tail = (self._display_tail + text[-4:].replace('\r', ''))[-2:]
        journal=getattr(self.channel,'journal',None)
        if journal:journal.public(text)
        return text

    def _flush_replay(self):
        pending = self._display('', final=True)
        if pending:
            self.channel.emit(pending)

    def _boundary(self):
        # Never compare answers across a user action, a tool or compaction.
        self._flush_replay()
        self._previous = ''
        self._intervened = True

    def _text(self, text):
        if text:
            self._phase41='正在输出正文'
            self._parts.append(text)
            self.has_text = self.has_text or bool(text.strip())
            visible = self._display(text)
            if visible:
                self.channel.emit(visible)

    def _next(self, key):
        retry = self._retry or bool(key and key == self._msg)
        if retry and self._replay:
            # Interrupted again while matching. Keep the original complete prefix.
            self._replay = _AnswerReplay(self._replay.previous, True)
        else:
            self._flush_replay()
            thought = any(k in ('thinking', 'redacted_thinking') for k in self._kinds.values())
            if self._parts and not self._intervened and (retry or thought):
                self._replay = _AnswerReplay(''.join(self._parts), retry)
        self._previous = self._replay.previous if retry and self._replay else ''
        self._retry = self._intervened = False
        self.limited = False
        if self._phase41=='思考中':self._phase41='等待模型'
        self._parts.clear()
        self._after_tool = 0
        self._kinds.clear()
        self._msg, self._block = key, 0

    def _reconcile(self, text):
        """Reconcile deltas, a block snapshot, a message snapshot and final result."""
        if not text:
            return ''
        current = ''.join(self._parts[self._after_tool:])
        if self._after_tool and current:
            # Only strip a cumulative preamble when the snapshot also
            # repeats text actually observed since the tool returned.
            previous = ''.join(self._parts[:self._after_tool])
            if len(text) > len(previous) and text.startswith(previous + current):
                return text[len(previous) + len(current):]
        block = ''.join(self._parts[max(self._block,self._after_tool):])
        if current.endswith(text) or self._last == text:
            return ''
        if self._previous and current and not current.startswith(self._previous) and text.startswith(self._previous + current):
            return text[len(self._previous)+len(current):]
        if current and text.startswith(current):
            return text[len(current):]
        if block and text.startswith(block):
            return text[len(block):]
        return text

    @staticmethod
    def _preview(name, content):
        # An excerpt for the collapsible row. Nothing is filtered.
        if isinstance(content, list):
            content = '\n'.join(b['text'] for b in content if isinstance(b, dict) and isinstance(b.get('text'), str))
        if name == 'AskUserQuestion' or not isinstance(content, str) or not content.strip():
            return ''
        excerpt = content.replace('\r\n', '\n').strip('\n')
        if len(excerpt) > 420:
            excerpt = excerpt[:160] + '\n…\n' + excerpt[-240:]
        return '\n\n\x60\x60\x60text\n' + excerpt.replace('\x60', 'ˋ') + '\n\x60\x60\x60'

    def _end_thinking(self):
        if self._thinking_block is None:
            return
        self._thinking_block = None
        if self._phase41 == '思考中':
            self._phase41 = '等待模型'
        notify = getattr(self.channel, 'end_thinking', None)
        if notify:
            notify()

    def _use(self, data, parent):
        if not parent:
            self._end_thinking()
        self._boundary()
        tid = self._id(data.get('id'))
        name = self._id(data.get('name'))
        if tid in self.uses and self.uses[tid]==name and tid not in self.results:
            _d41_params(self,tid,name,data.get('input'))
        if not tid or tid in self.uses:
            return
        name = name or 'Tool'
        if not parent:
            self._tool_gap = True
        self.uses[tid] = name
        self._numbers[tid] = next(self._tool_numbers)
        prefix = '子代理工具' if parent else '工具'
        self._phase41='工具请求 · '+name
        self._tools41[tid]=dict(start=time.monotonic(),waited=_d41_waited(self),name=name,label=f'{prefix} #{self._numbers[tid]} · {name}',status='等待结果')
        self._note(('use', tid), f'{prefix} #{self._numbers[tid]} · 请求 \x60{name}\x60')

        _d41_params(self,tid,name,data.get('input'))

    def question_cancelled(self, tid):
        if self.uses.get(tid)=='AskUserQuestion' and tid not in self.results:
            self._tools41[tid]['cancel_requested']=True

    def _result(self, data, parent=False):
        self._boundary()
        tid = self._id(data.get('tool_use_id'))
        if tid not in self.uses or tid in self.results:
            return
        # One assistant snapshot can contain both the preamble and tool
        # request. Its public text may have arrived after the request note.
        if not parent:
            self._tool_gap = True
            # A result-only response need not have a new message ID. Its
            # text may legitimately equal the last words before the tool.
            self._after_tool, self._last = len(self._parts), ''
        name = self.uses[tid]
        self.results[tid] = not data.get('is_error', False)
        meta=self._tools41[tid]
        # Keep the native boolean intact for receipts and checkpoints.
        cancelled=meta.get('cancel_requested',False) and data.get('is_error') is True
        if cancelled:
            self.cancelled_questions+=1
            outcome='用户已取消'
        else:outcome = '完成' if self.results[tid] else '未完成'
        code=_command_exit(data.get('content')) if not self.results[tid] and name in ('Bash','PowerShell') else None
        if code is not None:outcome+=' · 退出码 '+str(code)
        elapsed=_d41_elapsed(self,meta)
        if name!='AskUserQuestion':
            outcome+=(' · 不足 0.1 秒' if elapsed<.1 else f' · {elapsed:.1f} 秒')
        meta['status']=outcome
        self._phase41='已收到工具结果'
        preview = self._preview(name, data.get('content'))
        self._note(('result', tid), f'工具 #{self._numbers[tid]} · \x60{name}\x60 {outcome}' + preview,
                   error=not self.results[tid] and not cancelled)

    def _stream(self, ev, parent):
        ty, i = ev.get('type'), ev.get('index', 0)
        if type(i) is not int:
            return
        if not parent and ty in ('message_start', 'message_stop', 'content_block_start'):
            self._end_thinking()
        if ty == 'message_start' and not parent:
            msg = ev.get('message')
            self._next(self._id(msg.get('id')) if isinstance(msg, dict) else '')
            self._last = ''
        elif ty == 'message_delta' and not parent:
            delta = ev.get('delta')
            if isinstance(delta, dict) and delta.get('stop_reason') == 'max_tokens':
                self.limited = self._retry = True
        elif ty == 'content_block_start':
            b = ev.get('content_block')
            if not isinstance(b, dict):
                return
            kind = b.get('type')
            if kind in ('tool_use', 'server_tool_use'):
                self._use(b, parent)
            if parent:
                return
            self._kinds[i] = kind
            if kind == 'text':
                self._block = len(self._parts)
                self._stream_text(b.get('text'))
            elif kind in ('thinking', 'redacted_thinking'):
                self._phase41='思考中'
                self._thinking_block = i
                if self._replay:
                    self._replay.thought = True
                    notify = getattr(self.channel, 'resume_thinking', None)
                else:
                    notify = getattr(self.channel, 'thinking', None)
                if notify:notify()
                self._thought(i, b.get('thinking'))
        elif ty == 'content_block_delta' and not parent:
            delta = ev.get('delta')
            if isinstance(delta, dict) and delta.get('type') == 'thinking_delta':
                self._thought(i, delta.get('thinking'))
            if isinstance(delta, dict) and delta.get('type') == 'text_delta' and self._kinds.get(i, 'text') == 'text':
                self._stream_text(delta.get('text'))
        elif ty == 'content_block_stop' and not parent and i == self._thinking_block:
            self._end_thinking()

    def _thought(self, index, text):
        # Only the open block of this main response. A redacted block has no
        # readable text and a signature is never a thinking delta.
        if index != self._thinking_block or self._kinds.get(index) != 'thinking':
            return
        notify = getattr(self.channel, 'thought', None)
        if notify and isinstance(text, str) and text:
            notify(text)

    def _stream_text(self, raw):
        if isinstance(raw, str) and raw:
            self._text(raw)

    def _message(self, packet, parent):
        msg = packet.get('message')
        if not isinstance(msg, dict):
            return
        assistant = packet.get('type') == 'assistant'
        key = self._id(msg.get('id'))
        if assistant and not parent and key and self._msg and self._msg != key:
            self._next(key)
            self._last = ''
        if assistant and not parent and key:
            self._msg = key
        content = msg.get('content')
        if isinstance(content, str):
            content = [{'type':'text','text':content}]
        if not isinstance(content, list):
            return
        if not assistant and not parent:
            # CLI injects a synthetic user continuation after a broken stream,
            # sometimes before message_stop and with no api_retry notification.
            if (packet.get('isSynthetic') is True and content and
                    all(isinstance(b, dict) and b.get('type') == 'text' for b in content)):
                self._retry = True
            else:
                self._boundary()
        public = []
        for b in content:
            if not isinstance(b, dict):
                continue
            kind = b.get('type')
            if kind in ('tool_use', 'server_tool_use') and assistant:
                self._use(b, parent)
            elif kind == 'tool_result' and not assistant:
                self._result(b, parent)
            elif kind == 'text' and assistant and not parent and isinstance(b.get('text'), str):
                public.append(b['text'])
        if public:
            text = ''.join(public)
            self._text(self._reconcile(text))
            self._last = text

    def _status(self, e):
        subtype = e.get('subtype') if e.get('type') == 'system' else e.get('type')
        if subtype=='rate_limit_event':
            status=_rate_status(e)
            if status is not None and status!=self.rate_status:
                self.rate_status=status
                label=status or '用量限制已解除'
                progress=getattr(self.channel,'progress',None)
                if progress:progress('\n\nClaude Code · '+label+'\n\n')
                if status:_activity_alert(self.channel,'请求受限' if status.startswith('请求受限') else '用量预警')
            return
        if subtype == 'compact_boundary':
            self._boundary()
            self.compacted = True
            self._phase41='已压缩'
            md=e.get('compact_metadata')
            if type(md)==dict:
                self._compact41={key:md[key] for key in ('pre_tokens','post_tokens') if _d41_nat(md.get(key))}
            self._note(('compact', self._msg), self.compact_text())
        elif subtype == 'status' and e.get('status') == 'compacting':
            self._phase41='正在压缩上下文'
            self._note(('compacting', self._msg), '正在压缩上下文…')
        elif subtype == 'api_retry':
            if e.get('parent_tool_use_id') is None:
                self._retry = True
                self._phase41='Claude Code 正在重试请求'
            n = e.get('attempt')
            if _d41_nat(n) and n:
                self._note(('retry', self._msg, n), f'模型请求重试 · 第 {n} 次')
        elif subtype == 'tool_progress':
            tid = self._id(e.get('tool_use_id'))
            seconds = e.get('elapsed_time_seconds')
            if (tid in self.uses and tid not in self.results and type(seconds) in (int, float)
                    and 5 <= seconds < float('inf')):
                self._phase41='正在执行 · '+self.uses[tid]
                self._note(('progress', tid, int(seconds) // 10),
                           f'工具 #{self._numbers[tid]} · 正在执行 · {int(seconds)} 秒')
        elif subtype in ('task_started', 'task_progress', 'task_notification'):
            task = self._id(e.get('task_id'))
            if not task:
                return
            if ('end', task) in self._marks:
                return
            rec=self._tasks41.get(task)
            if rec is None:
                rec=dict(label=f'后台任务 #{len(self._tasks41)+1}',state='执行中')
                self._tasks41[task]=rec
            label=rec['label']
            usage=e.get('usage')
            if type(usage)==dict:
                for k in ('tool_uses','total_tokens','duration_ms'):
                    if _d41_nat(usage.get(k)):rec[k]=usage[k]
            if subtype == 'task_started':
                self._note(('start', task), f'{label} · 已启动')
            elif subtype == 'task_progress':
                calls = usage.get('tool_uses') if isinstance(usage, dict) else None
                if _d41_nat(calls):
                    self._note(('task', task, calls), f'{label} · 已调用工具 {calls} 次')
                else:
                    self._note(('task', task), f'{label} · 正在执行')
            else:
                status = self._id(e.get('status'))
                state = {'completed':'完成', 'failed':'失败', 'stopped':'停止', 'cancelled':'取消'}.get(status, '结束')
                rec['state']='已'+state
                self._note(('end', task), _d41_task(rec), error=status!='completed')

    def feed(self, e):
        if self._done or not isinstance(e, dict):
            return
        self.channel.check()
        ty = e.get('type')
        if ty in ('stream_event', 'assistant', 'user') and (e.get('isReplay') or e.get('is_replay')):
            return
        uid = self._id(e.get('uuid'))
        if uid:
            if uid in self._events:
                return
            self._events[uid]=None
            if len(self._events)>32768:self._events.popitem(last=False)
        parent = e.get('parent_tool_use_id') is not None
        if ty == 'stream_event' and isinstance(e.get('event'), dict):
            self._stream(e['event'], parent)
        elif ty in ('assistant', 'user'):
            self._message(e, parent)
        elif ty == 'control_request':
            req = e.get('request')
            if isinstance(req, dict) and req.get('subtype') == 'can_use_tool':
                self._use(dict(id=req.get('tool_use_id'), name=req.get('tool_name'), input=req.get('input')), parent)
                # A question is its own card. Its row waits for the outcome.
                if req.get('tool_name') != 'AskUserQuestion':
                    self._report_tool(self._id(req.get('tool_use_id')))
        else:
            self._status(e)

    def finish_error(self, event):
        if self._done:
            return ''
        self.channel.check()
        self._done = True
        self._end_thinking()
        separator = '\n' if self.has_text and not self._display_tail.endswith('\n') else ''
        return separator + _result_error(event, self)

    def finish(self, result_text):
        if self._done:
            return ''
        self.channel.check()
        self._done = True
        self._end_thinking()
        for tid in list(self._pending_tools):self._report_tool(tid)
        output = self._reconcile(result_text)
        self.has_text = self.has_text or bool(output.strip())
        return self._display(output, final=True)
# END shared/events.py


# BEGIN shared/messages.py
# The bridge never interprets shell commands, edits files, selects tests or
# synthesizes a model reply. Only Claude Code implements the tools.
_READ=('Read','Glob','Grep')
_FILES=('Write','Edit','MultiEdit','NotebookEdit')
_META=('TaskCreate','TaskGet','TaskUpdate','TaskList','TaskStop','TaskOutput','TodoWrite')
_RUN=('Bash','Agent','Task','Skill','EnterPlanMode','ExitPlanMode','WebFetch','WebSearch','ListAgents','SendMessage','ReportFindings','LSP','ListMcpResourcesTool','ReadMcpResourceTool','ToolSearch')
_INTERACTIVE=('AskUserQuestion',)
# Names that may appear in the log. Extension tools could reveal private ones.
_TOOL_NAMES=frozenset(_READ+_FILES+_META+_RUN+_INTERACTIVE)

def _shapes(s):
    if not isinstance(s,str):return ''
    return ''.join(c if (c.isprintable() or c in '\n\t') else ascii(c)[1:-1] for c in s)

def _fenced_text(text):
    fence='\x60'*(max([2]+[len(x) for x in re.findall(r'\x60+',text)])+1)
    return '\n\n'+fence+'text\n'+text+'\n'+fence+'\n\n'

def _literal(text):
    return _fenced_text(_shapes(text))

class _ControlEnded(Exception):
    # No permission response is due after a CLI withdrawal, result or EOF.
    pass

class _ToolDenied(Blocked):
    # Safe, request-local diagnostic. Session and approval checks must never
    # be swallowed here: those still raise Blocked.
    pass

# Text returning from a separate user message is never a button label.
class _Answer:
    def __init__(self,text):
        self.text=text

# Consume one separator (CRLF counts as one). Subsequent whitespace,
# including indentation or Markdown line breaks, belongs to the payload.
_USER_NOTE=re.compile(r'^(回答|反馈)\s+([a-fA-F0-9]{8})(?:\r\n|\s)(.+)$',re.S)
_SEPARATOR=r'(?:\r\n|[：:\s])'
_ADD=re.compile(r'^(?:追加指令|即时追加)'+_SEPARATOR+r'(.+)$',re.S)
_TASK_HEAD=re.compile(r'^(后台任务|可插话|实时对话|连续插话)(?:'+_SEPARATOR+r'|$)')
_TaskInput=collections.namedtuple('_TaskInput','action text')

def _task_input(message):
    head=_TASK_HEAD.match(message)
    return _TaskInput(head[1],message[head.end():]) if head else None

def _valid_text(s):
    return type(s) is str and bool(s.strip())

# Native command boundaries follow the CLI's JavaScript whitespace rules.
# Python split() includes extra control codes and misses the byte order mark.
_CLI_SPACE=re.compile(r'[\t-\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]')
_CLI_RESETS=frozenset(('/clear','/reset','/new'))
_CC_SHORTCUT=re.compile(r'/cc-[A-Za-z0-9_:-]*')

def _cli_head(text):
    if not text.startswith('/'):return ''
    end=_CLI_SPACE.search(text)
    return text[:end.start()] if end else text

def _slash_token(text):
    # Keep main-input slash routing independent of the plain-channel guard.
    if not text.startswith('/'):return ''
    token=text.split(None,1)[0]
    return token if len(token)>1 and '/' not in token[1:] else ''

def _control_prefix(text):
    # Shortcuts are actions only in column one.
    token=_slash_token(text)
    return token=='/wb' or bool(_CC_SHORTCUT.fullmatch(token)) or _cli_head(text) in _CLI_RESETS

def _note_for(turn,prompt):
    m=_USER_NOTE.fullmatch(prompt)
    if not m:return None
    if not turn or not turn.waiting() or getattr(turn,'reply_key','')!=m[2].lower():
        raise Blocked('该问题或审批已结束，或编号不匹配。')
    kind='answer' if m[1]=='回答' else 'feedback'
    if getattr(turn,'reply_kind','')!=kind:raise Blocked('这类回答与当前卡片不匹配。')
    if not m[3].strip():raise Blocked('请填写内容后再提交。')
    return _Answer(m[3])
# END shared/messages.py

# BEGIN shared/queueing.py
_QUEUE_COMMANDS=frozenset(('队列','修改追加','移动追加','撤回追加'))
_QUEUE_FINISHED=object()

def _queue_error(text):
    if not _valid_text(text) or _control_prefix(text):
        return '追加仅支持普通文字，请勿以命令开头。'

class _Additions:
    """One writer per child. Only consume extra user messages from Native.run."""
    def __init__(self):
        self.lock=threading.Lock()
        self.ready=False
        self.key=secrets.token_hex(4)
        self.seq=0
        self.removed=0
        self.unsent=0
        self.reset_pending=False
        self.last_removed=False
        self.pending={}
        self.serial=set()
        # Receipt and settlement are independent. A replay can precede a
        # result that covers only the earlier input.
        self.awaiting=set()
        self.failed=False
        self.active=None
        self.released=False

    def begin_reset(self):
        # An init may identify a new session before the originating result.
        # Do not send a queued message into that provisional context.
        with self.lock:self.reset_pending=True

    def commit_reset(self):
        with self.lock:self.reset_pending=False

    def offer(self,text,sequential=False):
        error=_queue_error(text)
        if error:return error
        return self.submit(text,sequential)[1]

    def submit(self,text,sequential=False):
        with self.lock:
            # A provisional session is not a sealed queue. The caller must
            # not restart this message on whatever session follows the reset.
            if self.reset_pending:return None,'正在等待 Claude Code 确认重置，未提交追加。'
            if not self.ready:return False,'当前没有可追加的原生任务，未提交。'
            if sequential and self.failed:return False,'本轮已有失败回执，未加入按序追加队列。'
            self.seq+=1
            self.last_removed=False
            uid=str(uuid.uuid4())
            self.pending[uid]=[self.seq,text]
            notice=f'追加指令 #{self.seq} 已排队，编号 {self.key}-{self.seq}。'
            if sequential:
                self.serial.add(uid)
                return True,notice+'本轮成功结束后独立提交。可发送「/wb 队列」查看和修改。'
            return True,notice+'等候 Claude Code 接收。不会批准或撤销任何工具。'

    def _summary(self):
        rows=[]
        for serial,label in ((False,'即时'),(True,'按序')):
            index=0
            for uid,(seq,text) in self.pending.items():
                if (uid in self.serial)!=serial:continue
                if text is None:status='已交写入，待确认'
                else:
                    index+=1
                    preview=' '.join(text.split())
                    status=f'未发送 · 位置 {index} · '+preview[:100]+('…' if len(preview)>100 else '')
                rows.append(f'{self.key}-{seq} · {label} · {status}')
        if not rows:rows.append('没有待发或待确认的消息。')
        accepted=self.seq-len(self.pending)-self.removed-self.unsent-getattr(self,'unconfirmed',0)
        # Entries were validated on offer/edit. Keep joined emoji visible.
        return (f'本轮追加已接收 {accepted} 条，已撤回 {self.removed} 条。'+_fenced_text('\n'.join(rows))+
                '仅可操作同一类未发送消息。使用「/wb 修改追加 编号 新文字」「/wb 移动追加 编号 位置」「/wb 撤回追加 编号」。')

    def manage(self,msg):
        edit=re.fullmatch(r'(修改追加)\s+(\S+)(?:\r\n|\s)(.*)',msg,re.S)
        fields=edit.groups() if edit else msg.split(None,2)
        action=fields[0]
        if action=='修改追加' and len(fields)==3:
            error=_queue_error(fields[2])
            if error:return error
        with self.lock:
            if msg=='队列':return self._summary()
            if action=='队列' or len(fields)!=(2 if action=='撤回追加' else 3):
                return '请用「/wb 队列」查看编号和操作格式。'
            uid=next((k for k,(n,_) in self.pending.items() if fields[1]==f'{self.key}-{n}'),None)
            if not self.ready or not uid or self.pending[uid][1] is None:
                return '该编号无效或消息已交给写入线程，未修改。请核对「/wb 队列」。'
            if action=='修改追加':
                self.pending[uid][1]=fields[2]
                return '已修改追加 '+fields[1]+'。'
            if action=='撤回追加':
                del self.pending[uid]
                self.removed+=1
                self.serial.discard(uid)
                self.last_removed=self.released and not self._has_work()
                return '已撤回追加 '+fields[1]+'。'
            if action!='移动追加' or not re.fullmatch(r'[1-9][0-9]{0,8}',fields[2]):
                return '请填写同类待发消息的位置，从 1 开始。'
            pos=int(fields[2])
            order=[k for k,(_,text) in self.pending.items()
                   if text is not None and (k in self.serial)==(uid in self.serial)]
            if pos>len(order):return '位置超过同类待发消息数量，未移动。'
            order.remove(uid)
            order.insert(pos-1,uid)
            # Keep the relative order of other lanes and in-flight receipts.
            slots=set(order)
            moved=iter(order)
            keys=[next(moved) if k in slots else k for k in self.pending]
            self.pending={k:self.pending[k] for k in keys}
            return '已移动追加 '+fields[1]+' 至同类待发消息第 '+fields[2]+' 位。'

    def _next(self):
        if self.reset_pending:return None
        for uid,(_,text) in self.pending.items():
            if uid not in self.serial and text is not None:return uid
        if not self.released or self.awaiting:return None
        if self.last_removed:
            self.last_removed=False
            return _QUEUE_FINISHED
        if not self.failed and self.pending and self.pending.keys()<=self.serial:
            uid=next(iter(self.pending))
            if self.pending[uid][1] is not None:return uid
        return None

    def drain(self,job):
        # Re-read the head under the queue lock after each permission check.
        # Mark it as in flight before releasing that lock, never during I/O.
        with self.lock:budget=max(1,len(self.pending))
        for _ in range(budget):
            with self.lock:
                uid=self._next()
                if uid is None or uid is _QUEUE_FINISHED:return uid
            job.turn.check()
            if getattr(job.turn,'refused',False):raise Blocked('本轮已拒绝，未再提交追加指令。')
            if _scope(job.st,job.b)!=job.folder:raise Blocked('工作目录改变，未提交追加指令。')
            with self.lock:
                uid=self._next()
                if uid is None or uid is _QUEUE_FINISHED:return uid
                seq,text=self.pending[uid]
                serial=uid in self.serial
                if serial:self.active=(uid,seq)
                self.released=False
                self.pending[uid][1]=None
                self.awaiting.add(uid)
            _write_user(job,uid,text)
            _live_log(job.b,'addition_submitted',number=seq,serial=serial)

    def observe(self,job,e):
        typ=e.get('type')
        if typ!='user' and not (typ=='command_lifecycle' and e.get('state')=='completed'):return
        uid=_native_receipt_id(e)
        if not uid:return
        with self.lock:
            if uid not in self.pending or self.pending[uid][1] is not None:return
            if not _same_session(e,job.session):
                raise Blocked('追加消息的会话标识不一致。')
            seq,_=self.pending.pop(uid)
            serial=uid in self.serial
            self.serial.discard(uid)
        _live_log(job.b,'addition_received',number=seq,serial=serial)
        return True

    def _has_work(self):
        # Only unsent serial items depend on success. Immediate messages
        # accepted during result delivery still need a write and a receipt.
        if self.awaiting or self.active is not None:return True
        if self.reset_pending:return any(text is None for _,text in self.pending.values())
        return any(not self.failed or uid not in self.serial or text is None
                   for uid,(_,text) in self.pending.items())

    def _settled(self):
        if self._has_work():return False
        self.ready=False
        return True

    def settled(self):
        with self.lock:return self._settled()

    def finish_result(self,ok,answered):
        with self.lock:
            # A merged result may be the only receipt for an immediate
            # addition. Never acknowledge text still waiting to be written.
            for uid in answered:
                if uid in self.pending and self.pending[uid][1] is None:
                    del self.pending[uid]
                    self.serial.discard(uid)
            self.awaiting.difference_update(answered)
            if self.active and self.active[0] not in self.awaiting:self.active=None
            if not ok:self.failed=True
            self.released=True
            return self._settled()

    def close(self,turn):
        with self.lock:
            self.ready=False
            waiting=[str(n) for n,v in self.pending.values() if v is None]
            unsent=[str(n) for n,v in self.pending.values() if v is not None]
            self.unconfirmed=len(waiting)
            self.unsent=len(unsent)
            self.pending.clear()
            self.serial.clear()
        if waiting and hasattr(turn,'events'):
            turn.events.put(('text','\n追加指令 '+', '.join(waiting)+' 未收到 CLI 回执。请核对会话，未自动重发。'))
        if unsent and hasattr(turn,'events'):
            turn.events.put(('text','\n追加指令 '+', '.join(unsent)+' 未提交。本轮已结束，未自动重发。'))


def _manage_queue(b,sid,rid,out,st,msg,mid=''):
    # A normal stream can own state.lock until its result. Use the same
    # side channel as /wb 追加指令, rechecking the requesting task first.
    t=st.current
    if (mid or st.meta or getattr(t,'desktop_proof',False) or (_WIN_ORIGIN and isinstance(out,Output))) and not _real_desktop(sid,rid,st.meta,out,b):
        raise Blocked('未核实本次队列请求。')
    _scope(st,b)
    with st.io:
        key=(rid,'user',mid)
        if key in st.seen:return '该队列请求已处理，未重复操作。'
        _claim_input(st,key)
        if not t or t is not st.current or t.cancel.is_set() or not t.thread.is_alive():
            return '当前没有可管理的追加队列。'
        lane=getattr(t.job,'additions',None) or getattr(t,'lane',None)
        return lane.manage(msg) if lane else '当前没有可管理的追加队列。'


def _enqueue(b,sid,rid,out,st,text,sequential=True,mid=''):
    t=st.current
    if (mid or st.meta or (_WIN_ORIGIN and isinstance(out,Output))) and not _real_desktop(sid,rid,st.meta,out,b):
        raise Blocked('未核实本次追加请求。')
    with st.io:
        key=(rid,'user',mid)
        if key in st.seen:return '该消息已处理，未重复追加。'
        _claim_input(st,key)
        if not t or t is not st.current or t.cancel.is_set() or not t.thread.is_alive():
            return '当前没有运行中的任务，未追加。请直接发送新消息。'
        if getattr(t,'rt_mode',None)=='main' and t.detached:return '实时对话中请直接输入普通消息改要求，或发送「/wb 查看回复」。'
        if getattr(t,'front_card',None):return '请在前台插话卡中填写要求或选择继续看回复。'
        if t.pending or getattr(t,'in_review',False):
            if getattr(t,'detached',False):return '正在等待选择或审批，未追加。请先发送「/wb 接回任务」。'
            return '正在等待选择或审批，未追加。请先处理卡片，或按卡片提示反馈。'
        job=getattr(t,'job',None)
        lane=getattr(job,'additions',None) or getattr(t,'lane',None)
        if not lane:return '原生任务还没有开始接收消息，未追加。'
        return lane.offer(text,sequential)
# END shared/queueing.py


# BEGIN shared/approvals.py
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
# END shared/approvals.py


# BEGIN shared/history.py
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
# END shared/history.py

def _hist_root(st):return Path(st.base)/'claude'/'projects'

# BEGIN shared/questions.py
# One Claude Code AskUserQuestion maps to one WorkBuddy card. Only the
# native question channel accepts multiple selections or multiple answers.

def _nq_questions(data):
    """The questions as sent, with absent optional fields filled in for display."""
    rows=data.get('questions') if type(data) is dict else None
    if type(rows) is not list or not rows:return None
    questions=[]
    for q in rows:
        options=q.get('options') if type(q) is dict else None
        if type(options) is not list or not options or type(q.get('question')) is not str:return None
        if not all(type(o) is dict and type(o.get('label')) is str for o in options):return None
        text=lambda value:value if type(value) is str else ''
        questions.append(dict(question=q['question'],header=' '.join(text(q.get('header')).split()),multiSelect=q.get('multiSelect') is True,
            options=[dict(label=o['label'],description=text(o.get('description')),preview=text(o.get('preview'))) for o in options]))
    return questions


def _nq_labels(options):
    # A button is one line of its own. The reply is matched by position.
    labels=[' '.join(o['label'].split()) for o in options]
    if len(set(labels))==len(labels) and all(labels):return labels
    return [f'{i} · {label}' for i,label in enumerate(labels,1)]


_NQ_SKIP=('skip','skip_question','skip_interview','chat_about_this')
_NQ_CANCEL='取消回答'

def _nq_skip(value):
    # Protocol markers are ASCII. Unicode case folding can turn an actual
    # answer (e.g. ſkip) into an apparent cancellation.
    return value.isascii() and value.lower() in _NQ_SKIP

def _nq_details(q,number=None,*,full=False):
    # What the buttons cannot carry goes into the expandable section above the
    # card as inert text: previews, or everything if the buttons stay short.
    chunks=[]
    for i,o in enumerate(q['options'],1):
        preview=o.get('preview','').strip()
        if not full and not preview:continue
        line=f"{i} · {o['label']}"
        if full and o['description']:line+=' — '+o['description']
        if preview:line+='\n'+o['preview']
        chunks.append(line)
    if not chunks:return ''
    fence='\x60'*3
    body='\n'.join(chunks).replace('\x60','｀')
    title=f'第 {number} 题' if number else 'Claude 提问'
    return '\n\n**'+title+(' · 选项详情' if full else ' · 选项预览')+'**\n\n'+fence+'text\n'+body+'\n'+fence+'\n\n'


_NQ_BUTTON=160

def _nq_buttons(labels,options,multi=False):
    """Put each description on its button. WorkBuddy displays only the label.

    The reply is matched by position, so Claude Code still gets its original
    label. Returns None if a button would be too long or no longer unique.
    """
    rows=[]
    for label,o in zip(labels,options):
        note=' '.join(o['description'].split())
        # WorkBuddy joins several selections with this separator.
        if multi:note=note.replace(', ','，')
        rows.append(label+' — '+note if note else label)
    return rows if len(set(rows))==len(rows) and all(len(r)<=_NQ_BUTTON for r in rows) else None


def native_question(turn,data):
    """Return one complete updatedInput. UI-only labels never become grants."""
    if getattr(turn,'refused',False):return None
    if not getattr(turn,'can_ask',True):
        raise _ToolDenied('客户端未提供提问通道，卡片未展示，用户未作选择。')
    questions=_nq_questions(data)
    if questions is None:raise _ToolDenied('问卷格式不完整，卡片未展示，用户未作选择。')
    if len(questions)==1 and not questions[0].get('multiSelect'):
        values=_nq_single(turn,questions[0])
    else:
        values=_nq_form(turn,questions)
    if getattr(turn,'refused',False):return None
    if isinstance(values,_Answer) and len(questions)==1:
        return dict(data,answers={questions[0]['question']:values.text})
    if values is None:return None  # Explicit cancellation from the card channel.
    if type(values) is not list or len(values)!=len(questions) or all(v is None for v in values):
        raise _ToolDenied('无法核实问卷回传，未提交答案。')
    answers={}
    annotations={}
    for q,value in zip(questions,values):
        # A complete submission may explicitly skip a row. Keep the
        # original questions, but never invent an answer or annotation.
        if value is None:continue
        indices,custom=value
        selected=[q['options'][i] for i in indices]
        parts=[o['label'] for o in selected]
        if custom:parts.append(custom)
        answers[q['question']]=', '.join(parts)
        if not custom and len(selected)==1 and selected[0].get('preview','').strip():
            annotations[q['question']]={'preview':selected[0]['preview']}
    result=dict(data,answers=answers)
    if annotations:result['annotations']=annotations
    return result


def _nq_single_labels(options):
    # WorkBuddy owns layout and echoes the visible text. Slicing a label
    # can split a grapheme or hide the only difference between choices.
    labels=_nq_labels(options)
    for i,label in enumerate(labels):
        if label==_NQ_CANCEL or _nq_skip(label):
            # Another real option may already be the quoted spelling.
            while label in labels:label='「'+label+'」'
            labels[i]=label
    return labels


def _nq_single(turn,q):
    # Keep the existing single-answer buttons and free-text shortcut.
    summary=(q['header']+' · ' if q['header'] else '')+' '.join(q['question'].split())+'（单选，回答不授权操作）'
    labels=_nq_single_labels(q['options'])
    buttons=_nq_buttons(labels,q['options'])
    options=[(label,' '.join(o['description'].split())) for label,o in zip(buttons or labels,q['options'])]
    lookup={label:index for index,(label,_) in enumerate(options)}
    if len(options)<4:options.append((_NQ_CANCEL,'放弃本次回答。'))
    reply=turn.request('Claude 提问',summary,options,details=_nq_details(q,full=not buttons))
    if isinstance(reply,_Answer):return reply
    if reply is None or reply==_NQ_CANCEL:return None
    if type(reply) is not str or reply not in lookup:raise _ToolDenied('无法核实单选回传，未提交答案。')
    return [([lookup[reply]],'')]

def _nq_form(turn,questions):
    specs=[]
    details=[]
    draft_labels=[]
    for i,q in enumerate(questions,1):
        multi=q.get('multiSelect',False)
        kind='多选' if multi else '单选'
        # The desktop uses the displayed question as a line key. Keep it
        # single-line, distinct and free of the result separator.
        header=q['header']
        text=(header+' · ' if header else '')+' '.join(q['question'].split())
        prefix=f'{i}. ' if len(questions)>1 else ''
        if not header or len(header.encode('utf-16-le'))>24:header=kind
        text=text.replace('→','➜').replace('->','➜')
        # WorkBuddy joins selections with ", " and uses "skip" for blanks.
        # Number the whole row when escaping so labels cannot collide.
        labels=_nq_labels(q['options'])
        draft_labels.append(labels)
        if multi:
            if any(_nq_skip(label) or ', ' in label for label in labels):
                labels=[f'{i} · '+label.replace(', ','，') for i,label in enumerate(labels,1)]
        else:
            labels=_nq_single_labels(q['options'])
        buttons=_nq_buttons(labels,q['options'],multi)
        details.append(_nq_details(q,i if len(questions)>1 else None,full=not buttons))
        options=[dict(label=label,description=' '.join(o['description'].split()))
                 for label,o in zip(buttons or labels,q['options'])]
        specs.append(dict(header=header,question=prefix+kind+' · '+text,multiSelect=multi,options=options))
    return turn.request('Claude 提问','',[],questions=specs,details=''.join(details),draft_labels=draft_labels)


_EL_SKIP,_EL_CANCEL='不填写','取消填写'

def _el_field(key,spec,required):
    """Turn one property of the server's schema into a question and its values."""
    source=spec.get('items') if spec.get('type')=='array' and isinstance(spec.get('items'),dict) else spec
    values=source.get('enum')
    names=source.get('enumNames')
    if spec.get('type')=='boolean':values,names=[True,False],['是','否']
    elif not isinstance(values,list):
        rows=[row for row in source.get('oneOf') or source.get('anyOf') or () if isinstance(row,dict) and 'const' in row]
        values,names=[row['const'] for row in rows],[row.get('title') for row in rows]
    names=[str(names[i]) if isinstance(names,list) and i<len(names) and names[i] else str(value) for i,value in enumerate(values)]
    text=str(spec.get('title') or key)+('（必填）' if required else '')
    if spec.get('description'):text+=' · '+str(spec['description'])
    if 2<=len(values)<=4:
        options=[dict(label=name,description='',preview='') for name in names]
    else:
        if values:text+=' · 可填：'+'、'.join(names)
        options=[dict(label=_EL_SKIP,description='',preview=''),dict(label=_EL_CANCEL,description='',preview='')]
        if 'default' in spec:options.insert(0,dict(label='使用默认值 '+str(spec['default']),description='',preview=''))
    question=dict(question=text,header='',multiSelect=spec.get('type')=='array' and 2<=len(values)<=4,options=options)
    return question,values,names


def _el_value(spec,values,names,text):
    # Claude Code and the server validate the content. Only restore its type.
    if spec.get('type')=='array':return [_el_value({},values,names,part.strip()) for part in re.split('[,，、]',text) if part.strip()]
    if text in names:return values[names.index(text)]
    with contextlib.suppress(ValueError):
        if spec.get('type')=='integer':return int(text)
        if spec.get('type')=='number':return float(text)
    return text


def mcp_elicitation(turn,request):
    """Relay an MCP server's request for input. Return the answer in its own terms."""
    if not getattr(turn,'can_ask',True):return dict(action='cancel')
    name=_shapes(str(request.get('mcp_server_name') or 'MCP'))
    lines=[str(request[key]) for key in ('message','url') if request.get(key)]
    turn.show_request('**MCP '+name+' 请求填写信息**'+_literal('\n'.join(lines) or name))
    schema=request.get('requested_schema')
    fields=schema.get('properties') if isinstance(schema,dict) else None
    if request.get('mode')=='url' or not isinstance(fields,dict) or not fields:
        choice=turn.request('MCP 请求',name+' · '+' '.join((lines or [''])[0].split()),[('继续','同意，或已在网页中完成。'),('拒绝','不提供信息。')])
        return dict(action={'继续':'accept','拒绝':'decline'}.get(choice if type(choice) is str else None,'cancel'),
                    **({'content':{}} if choice=='继续' and request.get('mode')!='url' else {}))
    order=request.get('property_order')
    keys=[key for key in (order if isinstance(order,list) else fields) if isinstance(fields.get(key),dict)]
    required=schema.get('required') if isinstance(schema.get('required'),list) else ()
    content={}
    for start in range(0,len(keys),4):
        group=keys[start:start+4]
        rows=[_el_field(key,fields[key],key in required) for key in group]
        questions=[row[0] for row in rows]
        replies=(_nq_single(turn,questions[0]) if len(questions)==1 and not questions[0]['multiSelect'] else _nq_form(turn,questions))
        if isinstance(replies,_Answer):replies=[([],replies.text)]
        if type(replies) is not list or len(replies)!=len(group):return dict(action='cancel')
        for key,(question,values,names),reply in zip(group,rows,replies):
            if reply is None:continue
            indices,text=reply
            picked=[question['options'][i]['label'] for i in indices]
            if _EL_CANCEL in picked:return dict(action='decline')
            spec=fields[key]
            if text:value=_el_value(spec,values,names,text)
            elif 2<=len(values)<=4 and indices:value=[values[i] for i in indices] if question['multiSelect'] else values[indices[0]]
            elif picked and picked[0]!=_EL_SKIP:value=spec['default']
            else:continue
            if question['multiSelect'] and text and indices:value=[values[i] for i in indices]+value
            content[key]=value
    return dict(action='accept',content=content)


def _log_card_return(bridge,turn,selected):
    # A question can use the same visible label as a permission button.
    choice=None
    if getattr(turn,'reply_kind','')!='answer' and selected in (NO,YES):
        choice=selected
    _live_log(bridge,'card_return',matched=bool(selected),typed=isinstance(selected,_Answer),choice=choice)


_DRAFT_COMMANDS=frozenset(('答题草稿','暂存答案','清除答案','提交答案'))

def _card_text(value):
    # Only the questionnaire decoder interprets skip markers. At this point
    # the value is a free-text field, including on feedback and steering cards.
    return type(value) is str and bool(value.strip())

def _nq_rows(specs,args,raw,*,partial=False):
    # Only an exact issued prompt starts a row. Other lines are part of
    # the current answer. A missing key leaves a draft alone. An explicit
    # None revokes only that question's previous automatically recovered value.
    prompts={q['question'] for q in specs}
    rows={}
    current=None
    foreign=False
    # A line break between prompts is framing. A line break inside an
    # answer belongs to the user, even if the client mixes LF and CRLF.
    separator=''
    lines=raw.split('\n')
    for i,line in enumerate(lines):
        crlf=i+1<len(lines) and line.endswith('\r')
        if crlf:line=line[:-1]
        marked=line.startswith((' · ','· '))
        body=line.removeprefix(' · ') if line.startswith(' · ') else line.removeprefix('· ')
        # Misaligned repeats of an issued prompt are ambiguous too. Do
        # not consume one as a continuation of a free-text answer.
        aligned=line.lstrip().removeprefix('·').lstrip()
        prompt=next((q for q in prompts if body.startswith(q+' → ') or
                     (aligned.startswith(q) and aligned[len(q):].lstrip().startswith('→'))),None)
        if prompt is not None:
            current=prompt
            if not body.startswith(prompt+' → ') or (not marked and 'answers' not in args) or prompt in rows:
                rows[prompt]=None
            else:rows[prompt]=[body[len(prompt)+3:]]
        elif current is None or (line.lstrip().startswith('·') and '→' in body):
            foreign=True
            current=None
        elif rows[current] is not None:rows[current].extend((separator,line))
        separator='\r\n' if crlf else '\n'
    values={q:''.join(parts) if parts is not None else None for q,parts in rows.items()}
    if 'answers' in args:
        answers=args['answers']
        foreign=foreign or not answers.keys()<=prompts
        for q in rows.keys() | (answers.keys() & prompts):
            a=answers.get(q)
            visible=values.get(q)
            if type(a) is not str or visible is None or a.replace('\r\n','\n')!=visible.replace('\r\n','\n'):
                values[q]=None
            else:values[q]=a
    if not partial and (foreign or values.keys()!=prompts or None in values.values()):return None
    if foreign:return {q:None for q,v in values.items() if v is None}
    return values

def _nq_parse(spec,value):
    # The desktop appends one custom field after all selected options.
    # Match issued labels first. Only the remaining text consumes the
    # free-text budget, and commas in that text stay intact.
    labels=[o['label'] for o in spec['options']]
    names=_card_names(spec)
    indices=[]
    while True:
        label,sep,rest=value.partition(', ') if spec['multiSelect'] else (value,'','')
        index=labels.index(label) if label in labels else names.index(label) if label in names else None
        if index is None or index in indices:
            # WorkBuddy flattens the custom field with the same separator.
            # A repeated label can start prose, but a list of just
            # duplicate selections is ambiguous and needs a new card.
            # A skip marker controls a whole row only. After a selection
            # the same text is the user's literal custom answer.
            if not _card_text(value):return None
            if index is not None and all(part in labels or part in names for part in value.split(', ')):return None
            break
        indices.append(index)
        value=rest
        if not sep:break
    return indices,value

def _nq_skip_all(specs,raw):
    # WorkBuddy's close button returns the displayed questions verbatim.
    # A partial list, a changed prompt or extra prose is not a cancellation.
    lines=['The user chose not to answer these questions.',
           'Continue the current task using the information already available.',
           '', 'Questions skipped:']
    for spec in specs:
        lines.extend(['- "'+spec['question']+'"','  (No answer provided)'])
    return raw.replace('\r\n','\n')=='\n'.join(lines)

def _card_reply(turn,body):
    """Authenticate once per callback. Return selection, explicit skip and draft rows."""
    payload=_card_payload(turn.pending,body)
    if not payload:return None,False,None
    specs,args,raw=payload
    kind=getattr(turn,'reply_kind','')
    single=len(specs)==1 and not specs[0]['multiSelect']
    if not single and kind!='answer':return None,False,None
    # A question skip is not a decision on a pending permission request.
    # An SDK denial alone does not tell us what the user chose.
    # A bare row marker cannot account for several questions. The first
    # line of a truncated desktop skip report is not the complete report.
    if kind=='answer' and not args.get('answers') and (
            _nq_skip_all(specs,raw) or raw=='User declined to answer questions'
            or len(specs)==1 and (_nq_skip(raw) or raw=='The user chose not to answer these questions.')):
        return None,True,None
    rows=_nq_rows(specs,args,raw,partial=not single)
    if not rows:return None,False,None
    if single:
        spec=specs[0]
        prompt=spec['question']
        prefix=' · '+prompt+' → '
        if 'answers' not in args and not raw.startswith(prefix):return None,False,None
        value=rows[prompt]
        if kind=='answer' and _nq_skip(value):return None,True,None
        return _single_card_reply(kind,spec,value),False,None
    # Preserve the issued order even when the client sends rows out of order.
    parsed={}
    invalid=False
    for i,q in enumerate(specs,1):
        if q['question'] in rows:
            value=rows[q['question']]
            if value is not None and _nq_skip(value):
                parsed[i]=None
            else:
                parsed[i]=_nq_parse(q,value) if value is not None else None
                if parsed[i] is None:invalid=True
    if len(parsed)==len(specs) and not invalid:
        if all(value is None for value in parsed.values()):return None,True,None
        return list(parsed.values()),False,None
    return None,False,parsed

def _card_choice(turn,body):
    return _card_reply(turn,body)[0]


class _QuestionDraft:
    """Explicit, in-memory answers to one live CLI question, never an approval."""
    def __init__(self,specs,draft_labels):
        self.key=secrets.token_hex(4)
        self.specs=specs
        # Parse the desktop's escaped labels, but show the exact CLI answers.
        self.labels=draft_labels
        self.answers={}
        self.manual=set()
        self.confirm=None

    def progress(self):
        return f'答题草稿 {self.key} · 已暂存 {len(self.answers)} / {len(self.specs)} 题'

    def show(self):
        rows=[]
        for i,spec in enumerate(self.specs,1):
            rows.append(spec['question'])
            options=self.labels[i-1]
            rows.extend(f'  {j} · {text}' for j,text in enumerate(options,1))
            if i not in self.answers:rows.append('  未填写')
            else:
                indices,custom=self.answers[i]
                selected=[options[n] for n in indices]
                if custom:selected.append(custom)
                rows.append('  已填 · '+', '.join(selected))
        if len(self.answers)==len(self.specs):
            if not self.confirm:self.confirm=secrets.token_hex(4)
            submit=f'请核对全部答案，再发送「/wb 提交答案 {self.confirm}」。'
        else:submit='填完后会显示提交确认码。'
        # Question and answer validation already checked control characters.
        # Preserve allowed emoji joiners inside a collision-free code fence.
        return (self.progress()+_fenced_text('\n'.join(rows))+
                f'「/wb 暂存答案 {self.key} 题号 选项号」多选用逗号分隔，可在空格后补充文字。'
                f'单独填文字用「/wb 暂存答案 {self.key} 题号 文字 内容」。'
                f'「/wb 清除答案 {self.key} 题号」只清除该题。'+submit)

    def preserve(self,partial):
        # Only salvage unambiguous lines of a partial, authenticated card.
        # Never submit these answers, assume defaults or overwrite manual edits.
        self.confirm=None
        if not partial:return
        for i,answer in partial.items():
            if i in self.manual:continue
            # Do not offer an older automatic value for a newly invalid row.
            if answer is None:self.answers.pop(i,None)
            else:self.answers[i]=answer

    def apply(self,msg):
        if msg=='答题草稿':return self.show()
        parts=msg.split(None,3)
        action=parts[0]
        if action=='提交答案':
            if len(parts)!=2 or parts[1]!=self.confirm or len(self.answers)!=len(self.specs):
                return '答案不完整或确认码已失效，请用「/wb 答题草稿」重新核对。'
            return [self.answers[i] for i in range(1,len(self.specs)+1)]
        if (len(parts)<3 or parts[1]!=self.key or not re.fullmatch(r'[1-4]',parts[2])
                or int(parts[2])>len(self.specs)):
            return '请用「/wb 答题草稿」核对当前问卷编号和题号。'
        i=int(parts[2])
        if action=='清除答案' and len(parts)==3:
            self.answers.pop(i,None)
        elif action=='暂存答案' and len(parts)>=4:
            spec=self.specs[i-1]
            raw,*body=re.split(r'\r\n|\s',parts[3],maxsplit=1)
            custom=body[0] if body else ''
            if raw=='文字' and custom:indices=[]
            elif re.fullmatch(r'[1-4](?:[,，][1-4]){0,3}',raw):
                indices=[int(s)-1 for s in re.split('[,，]',raw)]
                if len(set(indices))!=len(indices) or max(indices)>=len(spec['options']):
                    return '请核对本题选项编号，不可重复。'
                if not spec['multiSelect'] and (len(indices)!=1 or custom):
                    return '单选题请选择一项，或改用「文字 内容」单独作答。'
            else:return '请填写选项编号、逗号分隔的多选编号或「文字 内容」。'
            if custom and not _card_text(custom):
                return '答案格式无效，请重新填写。'
            self.answers[i]=(indices,custom)
        else:return '请用「/wb 答题草稿」查看操作格式。'
        self.manual.add(i)  # An explicit clear also wins over partial recovery.
        self.confirm=None
        return self.show()


def _draft_action(b,st,turn,proof,can_ask,key,msg):
    # Called with state.lock held. Only a matching visible question can
    # consume explicit draft submission. Saving drafts never wakes the CLI.
    if (st.meta or getattr(turn,'desktop_proof',False)) and not proof:
        raise Blocked('未核实答题请求的来源。')
    _scope(st,b)
    with st.io:
        _claim_input(st,key)
        draft=getattr(turn,'draft',None)
        if (not draft or turn is not st.current or not turn.waiting()
                or turn.reply_kind!='answer' or not getattr(turn.job,'waiting_on',None)
                or turn.detached or turn.pending is not turn.shown_tool):
            return '当前没有可编辑的提问卡。若连接已断开，请先发送「/wb 接回任务」。'
        result=draft.apply(msg)
        if type(result) is str:return result
        if not can_ask:return '请开启工具调用，再提交答案。草稿已保留。'
        turn.resume_card(key[0],result)
        return None
# END shared/questions.py


# BEGIN shared/receipts.py
"""In-memory summaries for exactly one interactive invocation. No request content."""
from functools import wraps as _receipt_wraps

def _result_error(event,output=None):
    """Report a failed result in Claude Code's own words."""
    subtype=event.get('subtype')
    label=subtype if type(subtype) is str and subtype and subtype!='success' else 'error'
    errors=event.get('errors')
    texts=[]
    for value in (event.get('result'),*(errors if isinstance(errors,list) else (errors,))):
        if value is None:continue
        text=(value if isinstance(value,str) else json.dumps(value,ensure_ascii=False)).strip()
        if text and text not in texts:texts.append(text)
    # A synthetic assistant message frequently precedes the same failure.
    shown=output is not None and output.has_text and output._replay is None and output._last.strip()=='\n'.join(texts)
    detail='' if shown or not texts else _literal('\n'.join(texts))
    return 'Claude Code 本轮未完成（'+label+'）'+detail

def _receipt_empty():
    return dict(tools=0,completed=0,errors=0,compact=False)

def _receipt_add(total,ev):
    total['tools']+=len(ev.uses)
    total['completed']+=sum(ev.results.values())
    total['errors']+=sum(not value for value in ev.results.values())
    total['compact']|=ev.compacted
    if ev.cancelled_questions:
        total['cancelled_questions']=total.get('cancelled_questions',0)+ev.cancelled_questions

def _receipt_missing_answer(ev,command):
    # finish() accounts for visible result-only text as well as streamed chunks.
    # Automatic compaction is progress. Only explicit /compact has its own summary.
    return not ev.has_text and not ev.uses and not (command=='/compact' and ev.compacted)

def _receipt_start(init):
    # Configuration checks and process creation can fail before run() begins.
    @_receipt_wraps(init)
    def start(job,turn,*args,**kwargs):
        if kwargs.get('aside') or getattr(turn,'activity_only',False):
            return init(job,turn,*args,**kwargs)
        turn.st.receipt=dict(ok=False,status='starting',**_receipt_empty())
        try:
            return init(job,turn,*args,**kwargs)
        except Exception as error:
            status='cancelled' if isinstance(error,Cancelled) else 'start_failed'
            turn.st.receipt=dict(ok=False,status=status,**_receipt_empty())
            if status=='start_failed':_activity_alert(turn,'Claude Code 启动失败')
            raise
    return start

def _receipt_other_rows(job,ev):
    job._old_rows41=(getattr(job,'_old_rows41',[])+_d41_rows(ev,final=True))[-40:]

def _receipt_counts(job):
    # Completed streams are already in the totals. On interruption a turn
    # may still have multiple open foreground responses.
    totals=dict(job._receipt_totals)
    outputs=getattr(job,'_outputs',None)
    if outputs is not None:
        for ev in outputs.active.values():
            _receipt_add(totals,ev)
            if ev is not job.ev:_receipt_other_rows(job,ev)
    elif job.ev is not job._receipt_last:
        _receipt_add(totals,job.ev)
    return totals

def _receipt_result(job,ok,done,total):
    job._receipt_totals=dict(total)
    job._receipt_last=job.ev
    job._receipt_success=ok and not job.additions.failed
    # One process may produce several native results. A successful first
    # result says nothing about a queued instruction or the following result.
    status=('failed' if not ok else 'finishing' if done else 'continuing')
    job.st.receipt=dict(ok=False,status=status,**total)

def _record_receipt(run):
    @_receipt_wraps(run)
    def tracked(job,*args,**kwargs):
        turn=job.turn
        job._receipt_totals=_receipt_empty()
        job._receipt_last=None
        job._receipt_success=False
        job.st.receipt=dict(ok=False,status='running',**job._receipt_totals)
        status='error'
        try:
            result=run(job,*args,**kwargs)
            if job._receipt_success:status='complete'
            elif job.additions.failed:status='failed'
            return result
        except Cancelled:
            status='cancelled'
            raise
        except Blocked:
            if getattr(turn,'refused',False):
                status='refused'
            elif job._receipt_last is not None and not job._receipt_success:
                status='failed'
            else:
                status='blocked'
            raise
        finally:
            lane=job.additions
            pending=getattr(lane,'unconfirmed',None)
            if pending and status=='complete':status='unconfirmed'
            receipt=dict(ok=status=='complete',status=status,**_receipt_counts(job))
            if pending is not None and lane.seq:
                receipt.update(added=lane.seq-lane.removed,unconfirmed=pending)
                if lane.unsent:receipt['unsent']=lane.unsent
                if lane.removed:receipt['removed']=lane.removed
            if getattr(job,'_no_public_text',False):receipt['no_text']=True
            if getattr(job,'_cleanup_failed',False):receipt['cleanup_failed']=True
            _d41_record(job,receipt)
            job.st.receipt=receipt
            _journal_finish(job,status)
            label={'complete':'已完成','failed':'Claude Code 返回错误','cancelled':'已停止',
                   'refused':'已拒绝并停止','blocked':'请求中断或未通过核验','unconfirmed':'追加未确认',
                   'error':'调用异常'}.get(status)
            if label:
                if getattr(turn,'detached',False):label+='。请在原任务发送 /wb 接回任务'
                _activity_alert(turn,label)
            job._receipt_last=None
    return tracked

def _receipt_text(r):
    labels={'starting':'启动中','start_failed':'启动失败','running':'处理中',
            'continuing':'仍在处理追加指令','finishing':'正在结束','complete':'完成',
            'empty':'未完成（Claude Code 未返回正文）',
            'failed':'未完成（CLI 返回错误）','cancelled':'已停止',
            'refused':'已拒绝并停止','blocked':'未完成（已中断或未通过核验）',
            'unconfirmed':'追加指令未确认','error':'未完成（调用异常）'}
    label=labels.get(r.get('status'),'完成' if r['ok'] else '未完成')
    cancelled=r.get('cancelled_questions',0)
    lines=[label]
    if cancelled:
        lines.append('工具 '+str(r['tools']))
        if r['completed']:lines.append('已完成 '+str(r['completed']))
        lines.append('用户已取消 '+str(cancelled))
    else:lines.append('工具完成 '+str(r['completed'])+' / '+str(r['tools']))
    lines.append('错误 '+str(r['errors']-cancelled))
    if r.get('no_text'):lines.append('Claude Code 未返回正文')
    if r.get('cleanup_failed'):lines.append('桥接清理进程异常')
    if r.get('added'):
        unsent=r.get('unsent',0)
        lines.append('追加已接收 '+str(r['added']-r['unconfirmed']-unsent)+' / '+str(r['added']))
        if unsent:lines.append('未提交 '+str(unsent)+' 条')
        if r['unconfirmed']:lines.append('未确认 '+str(r['unconfirmed'])+' 条，未自动重发')
    if r.get('removed'):lines.append('已撤回 '+str(r['removed'])+' 条')
    if r.get('compact'):lines.append('上下文已压缩')
    if 'elapsed41' in r:lines.append('用时 '+str(r['elapsed41'])+' 秒')
    return '最近一轮　'+' · '.join(lines)
# END shared/receipts.py


# BEGIN shared/delivery.py
"""Private, display-only checkpoints. This module never invokes the CLI."""


class DeliveryJournal:
    """One writer per user turn. The host serializes access with the task's io lock."""
    _pending = re.compile(r'pending-([a-f0-9]{32})[.]wbr')
    _chunk = 256 * 1024
    _keep = 8  # Undelivered replies per task, newest first.
    _phases = ('sent', 'received', 'output', 'result', 'failed', 'interrupted', 'flushed')

    def __init__(self, store, state, scope):
        self.store = store
        self.state = state
        self.record = dict(v=1, token=uuid.uuid4().hex, scope=scope, created=time.time_ns(),
                           events=[], seq=0, count=0, chain='', pending=True)
        self.buffer = bytearray()
        self.saved = None
        self.last = time.monotonic()
        self.broken = False

    @staticmethod
    def _protect(data, decode=False):
        if os.name == 'nt':
            from bridge import protect
            return protect(data, decode)
        return data

    @classmethod
    def _read(cls, store, path):
        limit = 2 * cls._chunk
        store._private(path.parent)
        store._private(path, False)
        if os.name == 'nt':
            import winfs
            data = winfs.read(path, limit, private=True)
        else:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
                info = os.fstat(f.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > limit):
                    raise ValueError('private record')
                data = f.read(limit + 1)
                if len(data) != info.st_size:
                    raise ValueError('short read')
        return cls._protect(data, True)

    @classmethod
    def _write(cls, store, path, data):
        store._private(path.parent)
        store._commit(path, cls._protect(data))

    @classmethod
    def _metadata(cls, store, path):
        rec = json.loads(cls._read(store, path))
        if (not isinstance(rec, dict) or rec.get('v') != 1
                or not re.fullmatch('[a-f0-9]{32}', rec['token'])
                or not re.fullmatch('[a-f0-9]{64}', rec['scope'])
                or type(rec['seq']) is not int or not 1 <= rec['seq'] < 2**63
                or type(rec['created']) is not int or not 0 < rec['created'] < 2**63
                or type(rec['count']) is not int or not 0 <= rec['count'] <= rec['seq']
                or type(rec['pending']) is not bool
                or not isinstance(rec['events'], list) or not 1 <= len(rec['events']) <= len(cls._phases)
                or any(e not in cls._phases for e in rec['events'])
                or len(set(rec['events'])) != len(rec['events'])
                or rec['pending'] == ('flushed' in rec['events'])
                or ('pickup' in rec and not re.fullmatch('[a-f0-9]{64}', rec['pickup']))
                or not re.fullmatch('[a-f0-9]{64}' if rec['count'] else '', rec['chain'])
                or (rec['pending'] and path.name != 'pending-' + rec['token'] + '.wbr')):
            raise ValueError('invalid checkpoint')
        return rec

    @staticmethod
    def _part(state, rec, i):
        return state.base / ('output-' + rec['token'] + '-' + str(i) + '.wbp')

    @staticmethod
    def _path(state, rec):
        return state.base / ('pending-' + rec['token'] + '.wbr')

    @staticmethod
    def _chain(rec, data):
        return hashlib.sha256((rec['token'] + rec['chain']).encode('ascii') + data).hexdigest()

    def _checkpoint(self, phase):
        if self.broken or not self.record['pending']:
            return
        r = dict(self.record, events=list(self.record['events']))
        try:
            with self.state.io:
                for start in range(0, len(self.buffer), self._chunk):
                    data = bytes(self.buffer[start:start + self._chunk])
                    part = self._part(self.state, r, r['count'])
                    self._write(self.store, part, data)
                    r['chain'] = self._chain(r, data)
                    r['count'] += 1
                    r['seq'] += 1
                self.buffer.clear()
                if phase not in r['events']:
                    r['events'].append(phase)
                r['seq'] += 1
                self._write(self.store, self._path(self.state, r), json.dumps(r).encode())
                self.record = r
                self.saved = dict(r)
                self.last = time.monotonic()
        except Exception:
            # Losing an optional checkpoint never changes execution or authorization.
            self.broken = self.state.delivery_fault = True
            self.buffer.clear()
            for i in range(self.record['count'], r['count']):
                try:
                    self.store._private(self.state.base)
                    self._part(self.state, r, i).unlink(missing_ok=True)
                except Exception:
                    break

    def note(self, phase, scope=None):
        if scope is not None:
            self.record['scope'] = scope
        if phase not in self.record['events'] or self.buffer:
            self._checkpoint(phase)

    def public(self, text):
        if self.broken or not text:
            return
        try:
            self.buffer.extend(text.encode('utf-8'))
        except UnicodeError:
            self.broken = self.state.delivery_fault = True
            self.buffer.clear()
            return
        if (not self.record['count'] or len(self.buffer) >= self._chunk
                or time.monotonic() - self.last > 1):
            self._checkpoint('output')

    @classmethod
    def records(cls, store, state, scope, *, latest=False):
        store._private(state.base)
        scopes = {scope} if isinstance(scope, str) else scope
        found = []
        for path in state.base.iterdir():
            if not cls._pending.fullmatch(path.name) and not (latest and path.name == 'last.wbr'):
                continue
            try:
                rec = cls._metadata(store, path)
            except Exception:
                state.delivery_fault = True
                continue
            if rec['scope'] in scopes and (rec['pending'] or latest):
                found.append(rec)
        return sorted(found, key=lambda r: r['created'])

    @classmethod
    def public_text(cls, store, state, rec):
        body = bytearray()
        check = dict(token=rec['token'], chain='')
        for i in range(rec['count']):
            data = cls._read(store, cls._part(state, rec, i))
            check['chain'] = cls._chain(check, data)
            body.extend(data)
        if rec['chain'] != check['chain']:
            raise ValueError('incomplete checkpoint')
        return body.decode('utf-8')

    @classmethod
    def prune(cls, store, state):
        """Forget the oldest replies nobody asked for. The running turn is the newest."""
        with state.io:
            store._private(state.base)
            names = [path.name for path in state.base.iterdir()]
            found = sorted((((state.base / name).lstat().st_mtime_ns, name)
                            for name in names if cls._pending.fullmatch(name)), reverse=True)
            for _, name in found[cls._keep:]:
                token = cls._pending.fullmatch(name)[1]
                # Without its record a leftover part can never be delivered.
                (state.base / name).unlink(missing_ok=True)
                for part in names:
                    if part.startswith('output-' + token + '-') and part.endswith('.wbp'):
                        (state.base / part).unlink(missing_ok=True)

    @classmethod
    def flushed(cls, store, state, record):
        """Acknowledge exactly this response, never another turn or a later revision."""
        with state.io:
            try:
                path = cls._path(state, record)
                store._private(state.base)
                if not os.path.lexists(path):
                    return
                rec = cls._metadata(store, path)
                if (not rec['pending'] or rec['scope'] != record['scope']
                        or rec['seq'] != record['seq']):
                    return
                rec['seq'] += 1
                rec['events'].append('flushed')
                rec['pending'] = False
                rec.pop('pickup', None)
                # Seal the receipt before removing anything. A failed cleanup
                # must not cause a second delivery of acknowledged text.
                cls._write(store, path, json.dumps(rec).encode())
                for i in range(rec['count']):
                    cls._part(state, rec, i).unlink(missing_ok=True)
                if os.name == 'nt':
                    import winfs
                    winfs.commit(path, state.base / 'last.wbr')
                else:
                    os.replace(path, state.base / 'last.wbr')
            except Exception:
                state.delivery_fault = True
# END shared/delivery.py

# BEGIN shared/recovery.py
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
# END shared/recovery.py

# An explicitly detached turn uses the normal CLI, project and approvals. Its
# response is held for pickup. No scheduled commands or new ports.
_PICKUP = '接回任务'
_BG_LIMIT=512*1024

# BEGIN shared/background.py
class _BufferedText:
    """Coalesce queued text; spill only inside the private per-task directory."""
    def __init__(self,folder):
        self.folder=folder
        self.tail=bytearray()
        self.file=None
        self.saved=0
        self.memory_only=not folder

    def append(self,text):
        self.tail.extend(text.encode('utf-8'))
        if self.memory_only or len(self.tail)<=_BG_LIMIT:return
        try:
            if self.file is None:
                AcceptanceStore._private(self.folder)
                # Anonymous on POSIX, delete-on-close on Windows.
                self.file=tempfile.TemporaryFile(dir=self.folder,buffering=0)
            if self.file.write(self.tail)!=len(self.tail):raise OSError()
            self.saved+=len(self.tail)
            self.tail.clear()
        except (OSError,Blocked):
            # The entire uncommitted chunk is still in tail, including
            # any partial write. A full disk must not interrupt the CLI.
            self.memory_only=True

    def text(self):
        if not self.saved:return self.tail.decode('utf-8')
        self.file.seek(0)
        data=self.file.read(self.saved)
        if len(data)!=self.saved:raise OSError('incomplete temporary output')
        return (data+self.tail).decode('utf-8')

    def __del__(self):
        if self.file is not None:
            with contextlib.suppress(OSError):self.file.close()

class _ReplyQueue(queue.Queue):
    # Native cards stay in order with their previews. Only the local
    # steering control precedes unread output. Cards never enter a file.
    def __init__(self,folder):
        super().__init__()
        self.folder=folder

    def _put(self,item):
        kind,value=item
        if kind=='front':
            # WorkBuddy folds text preceding a steering card into progress.
            # Keep unread output together until the user opens the reply.
            self.queue.appendleft(item)
        elif kind=='buffer':
            if not self.queue or self.queue[-1][0]!='buffer':
                self.queue.append(('buffer',_BufferedText(self.folder)))
            self.queue[-1][1].append(value)
        else:super()._put(item)

    def _get(self):
        kind,value=self.queue[0]
        if kind in ('failures','stopped'):
            self.queue.popleft()
            return 'text',value
        if kind!='buffer':return super()._get()
        text=value.text()
        self.queue.popleft()
        return 'text',text

    def discard(self):
        with self.mutex:self.queue.clear()

    def unread(self):
        # Status and progress are only ever shown live.
        with self.mutex:
            try:return any((value.text() if kind=='buffer' else value).strip()
                           for kind,value in self.queue if kind in ('buffer','text','failures'))
            except (OSError,ValueError):return True  # Report it when it is read.

    def skip_card(self,question):
        # WorkBuddy has the card, and so everything in front of it.
        with self.mutex:
            place=next((i for i,item in enumerate(self.queue) if item[0]=='question' and item[1] is question),-1)
            for _ in range(place+1):self.queue.popleft()

    def restore(self,text,question):
        with self.not_empty:
            if question:self.queue.appendleft(('question',question))
            if text:
                saved=_BufferedText(self.folder)
                saved.append(text)
                self.queue.appendleft(('buffer',saved))
            self.not_empty.notify()

def _pending_reply(events):
    # Snapshot the completed stream before consuming anything. If a
    # temporary file is unreadable, a retry still owns the whole reply.
    with events.mutex:
        text=''.join(value.text() if kind=='buffer' else value
                     for kind,value in events.queue if kind in ('buffer','text','stopped'))
        failures=''.join(value for kind,value in events.queue if kind=='failures')
        events.queue.clear()
        return text,failures

def _recover_stream(t,text,question=None,key=None):
    # This is a transport failure, not a user interrupt. Only an attested
    # desktop can leave work pending or retrieve it, in the same binding.
    st=t.st
    with st.io:
        if not getattr(t,'desktop_proof',False):
            # No trusted pickup route. Drain the CLI to its own result,
            # with no output replay or further interaction on this stream.
            t.output_lost=True
            t.can_ask=False
            t.shown_tool=t.front_card=None
            t.events.discard()
            if t.front_finished.is_set() and st.current is t:st.current=None
            return
        if t.diagnostic:
            # A failed status query must not take the only pickup slot while
            # a native reply is being sent or is already awaiting pickup.
            # Completed queries remain replayable by their own request ID.
            inbox,index=_inbox(t.bridge,st)
            if getattr(st,'reply_writers',None) or index in inbox:return
        if key is not None:st.done.pop(key,None)
        st._late39=None
        if t.client_stopped:
            # The reader noticed the closed stream after the recorded stop.
            t.events.restore(text,None)
            inbox,index=_inbox(t.bridge,st)
            if any(row.get('events') is t.events for row in inbox.get(('stopped',index),{}).values()):return
            t.stopped_card=True
            if t.front_finished.is_set():_background_end(t)
            return
        t.detached=t.recovering=True
        t.front_enabled=False
        t.front_card=t.shown_tool=None
        t.events.restore(text,question if question is t.pending else None)
        if t.front_finished.is_set():_background_end(t)
        _live_log(t.bridge,'stream_detached')

def _ready_text(ready,*,continuing=False):
    # A completed, unread reply stays spooled until the first pickup.
    if 'events' in ready:
        try:ready['text'],ready['failures']=_pending_reply(ready['events'])
        except (OSError,ValueError):
            raise Blocked('暂存回复读取失败，原回复仍保留。请检查本机存储后重新发送「/wb 接回任务」。') from None
        del ready['events']
    if continuing:return ready['text']
    return ready['text']+ready.get('failures','') or '本轮未返回正文。'

def _claim_pickup(st,inbox,index,ready,key,out):
    _delivery_ack(out,ready.get('journal'),ready.get('prior_journals',()))
    if isinstance(out,Output):
        out.begin_pickup(st)
        ready['pickup']=key
        out.pickup=(st,inbox,index,ready)
    else:del inbox[index]

def _pickup_reply(st,inbox,index,ready,key,mark,out,*,stop=False,retry=False):
    # Keep the reply only in the inbox. A replay-cache copy would survive
    # successful delivery and could be returned after a change of session.
    message=_ready_text(ready)
    if stop:message+='\n\n上一轮已结束。'
    if not retry:_claim_input(st,key)
    if ready.get('realtime') or ready['receipt']:
        st.receipt=ready['receipt']
        if st.receipt and not message.strip():message=_receipt_text(st.receipt)
    _claim_pickup(st,inbox,index,ready,(key,mark),out)
    return message,None

def _retry_pickup(b,st,key,mark,out,command):
    inbox,index=_inbox(b,st)
    ready=inbox.get(index)
    pending=ready.get('pickup') if ready else None
    cached=st.done.get(key)
    if pending==(key,mark) or (pending==key and cached and cached[0]==mark):
        _scope(st,b)
        if not _reply_matches(b,st,ready):
            raise Blocked('后台任务与当前目录、会话或权限不一致，未返回结果。')
        if ready.get('realtime') and _rt_scope(st,b)!=ready['rt_scope']:
            raise Blocked('目录、会话或权限已变化，未接回原回复。')
        reply=_pickup_reply(st,inbox,index,ready,key,mark,out,stop=ready.get('realtime') and command==_FRONT_STOP,retry=True)
        st.done.pop(key,None)
        return reply
    if not st.current:
        # A live pickup can finish before its socket does. A new turn moves
        # the failed writer aside, but the same read still owns that body.
        older=inbox.get(('stopped',index),{})
        for token,row in older.items():
            if row.get('pickup')!=(key,mark):continue
            _scope(st,b)
            if not _reply_matches(b,st,row):return None
            message=_ready_text(row)
            _claim_pickup(st,older,token,row,(key,mark),out)
            return message,None
    if command==_PICKUP:return _durable_pickup(b,st,True,key,out,retry=True)

_BG_NOTICE=('已在本任务后台启动，当前聊天框可以继续输入。\n\n'
            '发送「/wb 追加指令 你的要求」排入下一轮，「/wb 任务进度」查看状态，「/wb 接回任务」看输出或处理审批。'
            '桥接会等待你的选择，Claude Code 可撤回请求。')

def _inbox(b,st):
    # Store and binding survive the launcher's hot swap. Never serialize
    # partial transcripts or pending permissions to the on-disk ledger.
    holder=getattr(b,'store',None) or st
    return vars(holder).setdefault('_inbox34',{}),getattr(st,'binding',None)

def _stopped_replies(b,st):
    # What a stopped turn had not shown yet. Only an explicit pickup reads it,
    # so an old entry must not stay in memory for the life of the service.
    inbox,index=_inbox(b,st)
    rows=inbox.setdefault(('stopped',index),{})
    while len(rows)>=DeliveryJournal._keep:
        oldest=rows.pop(next(iter(rows)))
        if 'events' in oldest:oldest['events'].discard()
    return rows

def _reply_snapshot(t):
    # Freeze before the next dispatch can change the workspace or session.
    st=t.st
    journal=getattr(t,'journal',None)
    try:scope=journal.record['scope'] if journal else _delivery_scope(t.bridge,st)
    except (OSError,ValueError,Blocked):scope=''  # Cannot authenticate a later pickup.
    return dict(journal=journal,prior_journals=t.prior_journals,scope=scope,
                pin=st.pin,session=st.session)

def _background_begin(t,msg):
    if not t.desktop_proof or not t.can_ask:raise Blocked('后台任务需要已核实的 WorkBuddy 主聊天框，用来处理审批。')
    _scope(t.st,t.bridge)
    if not _valid_text(msg) or _control_prefix(msg):
        raise Blocked('后台任务不能清空会话，也不能运行桥接指令。')
    t.background_prompt=msg
    t.detached=True
    t.lane=_Additions()
    t.lane.ready=msg!='/context'
    t.st.receipt=None

def _background_end(t):
    # Called after the native turn has finished. Serialize against a
    # simultaneous pickup so either the reader or the inbox owns all events.
    st=t.st
    with st.io:
        if not t.detached and not t.stopped_card:return
        if not t.job and getattr(t,'lane',None):t.lane.close(t)
        inbox,key=_inbox(t.bridge,st)
        if t.stopped_card and t.client_stopped and not t.events.unread():
            # WorkBuddy already shows everything this turn said before the stop.
            _delivery_ack(None,getattr(t,'journal',None),t.prior_journals)
            t.stopped_card=t.detached=False
            t.pending=None
            if st.current is t:st.current=None
            return
        if t.stopped_card:
            # Stopped cards have no live callbacks and never block new input.
            inbox,key=_stopped_replies(t.bridge,st),uuid.uuid4().hex
        # Diagnostics can mention the previous task's receipt in their own
        # answer. A disconnected management response has no new CLI receipt.
        receipt=st.receipt if st.receipt is not t.receipt_before else None
        inbox[key]=dict(_reply_snapshot(t),events=t.events,
                        recovering=t.recovering,receipt=receipt,elapsed=int(time.monotonic()-t.started))
        if t.recovering and getattr(t,'pickup_request',None):
            inbox[key]['pickup']=t.pickup_request
        if t.stopped_card:
            t.stopped_card=False
        elif getattr(t,'rt_mode',None)=='main' and not t.recovering:
            inbox[key].update(realtime=True,rt_scope=t.rt_scope,rt_safe=_received_result(t))
        if st.current is t:st.current=None
        t.pending=None
        t.detached=False
# END shared/background.py

# BEGIN shared/steering.py
def _task_progress(b,sid,rid,out,st,mid=''):
    if (mid or st.meta or (_WIN_ORIGIN and isinstance(out,Output))) and not _real_desktop(sid,rid,st.meta,out,b):raise Blocked('未核实本次任务查询。')
    _scope(st,b)
    with st.io:
        token=(rid,'user',mid)
        if token in st.seen:return '该查询已处理，请重新发送「/wb 任务进度」。'
        _claim_input(st,token)
        inbox,key=_inbox(b,st)
        ready=inbox.get(key)
        if ready:
            if ready.get('realtime'):
                msg='实时对话已结束，发送「/wb 查看回复」读取结果。'
                if ready['receipt']:msg+='\n\n'+_receipt_text(ready['receipt'])
                return msg
            msg='后台任务已结束 · 用时 '+str(ready['elapsed'])+' 秒。发送「/wb 接回任务」查看结果。'
            if ready['receipt']:msg+='\n\n'+_receipt_text(ready['receipt'])
            return msg
        t=st.current
        if t and t.stale_tool() and not t.cancel.is_set():
            return '上张工具卡已失效，请发送「/wb 接回任务」查看后续回复或审批。'
        if t and t.front_finished.is_set() and _front_current(t,t.front_card):
            return '本轮已结束。请在插话卡中点「继续看回复」或发送「/wb 接回任务」查看结果。'
        if not t or not t.thread.is_alive():
            return '当前没有正在运行的任务。'+(('\n\n'+_receipt_text(st.receipt)) if st.receipt else '')
        job=getattr(t,'job',None)
        lane=getattr(job,'additions',None) or getattr(t,'lane',None)
        elapsed=int(time.monotonic()-t.started)
        lines=[('后台' if t.detached else '前台')+' · '+str(elapsed)+' 秒']
        if getattr(st,'activity',None):lines.append('任务 '+st.activity.tag)
        if t.cancel.is_set():lines.append('正在停止。')
        elif t.waiting():
            lines.append('等待'+t.card_title+'。')
            if getattr(t,'draft',None):lines.append(t.draft.progress()+' · /wb 答题草稿')
            if not t.detached and getattr(t,'reply_kind','')=='feedback' and t.reply_key:
                lines.append('如需拒绝并说明原因，可发送「/wb 反馈 '+t.reply_key+' 文字」。')
        elif not getattr(job,'session',None):lines.append('正在准备 Claude Code 会话。')
        else:
            ev=job.ev
            lines.append('Claude Code 正在处理 · 本次工具请求 '+str(len(ev.uses))+' · 已返回 '+str(len(ev.results)))
        if job and hasattr(getattr(job,'ev',None),'_tools41'):
            ev=job.ev
            if not t.cancel.is_set() and not t.waiting():
                lines.append('当前阶段 · '+ev._phase41)
            if getattr(ev,'rate_status',''):lines.append('Claude Code · '+ev.rate_status)
            lines.extend(_d41_rows(ev,4))
        if lane:
            with lane.lock:
                if lane.seq:
                    waiting=sum(text is None for _,text in lane.pending.values())
                    unsent=len(lane.pending)-waiting+lane.unsent
                    waiting+=getattr(lane,'unconfirmed',0)
                    total=lane.seq-lane.removed
                    lines.append(f'追加已接收 {total-waiting-unsent} / {total} · 待确认 {waiting} · 未提交 {unsent} · /wb 队列')
                    if lane.removed:lines.append(f'已撤回 {lane.removed} 条')
        if t.detached and not t.recovering and getattr(t,'rt_mode',None)=='main':lines.append('发送「/wb 查看回复」接收输出和审批，或发送「/wb 停止本轮」。')
        elif t.detached:lines.append('发送「/wb 接回任务」查看输出并处理卡片，或发送「/wb 停止任务」。')
        return '\n\n'.join(lines)


def _rt_claim(b,st,rid,proof,can_ask,prompt,key,mark,out,command):
    # Hold the same transfer lock as _background_end until exactly one
    # response consumer owns the original stream or its completed buffer.
    with st.io:
        inbox,index=_inbox(b,st)
        ready=inbox.get(index)
        t=st.current
        live=bool(t and getattr(t,'rt_mode',None)=='main' and t.detached and not t.recovering)
        finished=bool(ready and ready.get('realtime'))
        if not live and not finished:
            if command in _RT_VIEW and command!=_PICKUP and not t and not ready:
                raise Blocked('当前没有待查看的实时回复。')
            return None
        if not proof or not can_ask:
            raise Blocked('实时对话需要原 WorkBuddy 主聊天框和可用的审批通道。')
        if live and finished:raise Blocked('暂存结果状态冲突，未发出新要求。')
        expected=t.rt_scope if live else ready['rt_scope']
        if _rt_scope(st,b)!=expected or (finished and not _reply_matches(b,st,ready)):
            raise Blocked('目录、会话或权限已变化，未接回原回复。')
        view=command in _RT_VIEW
        stop=command==_FRONT_STOP
        text=''
        # Check tool state first. Typed text, even an exact approval label,
        # must never be treated as consent here.
        needs_review=live and (t.pending or t.job.waiting_on or getattr(t,'in_review',False))
        if not (view or stop):
            # Leave the stream and request id untouched. A later pickup
            # handles any real card, never the text of this follow-up.
            if needs_review:
                return None,('已进入工具步骤，未提交新要求，也未中断任务。请先发送「/wb 查看回复」处理输出和审批，再发送新消息。',None)
            if finished and not ready['rt_safe']:
                return None,('上轮未确认完成，未提交新要求。请先发送「/wb 查看回复」核对结果，再发送新消息。',None)
            text=_front_prompt(prompt)
        # No request has been delivered if the spool cannot be read. A
        # successful read stays cached even if committing the key fails.
        if finished:
            if getattr(st,'pickup_writer',None):raise Blocked('上一条回复正在写出，请稍后重试。')
            if view or stop:
                return None,_pickup_reply(st,inbox,index,ready,key,mark,out,stop=stop)
            prior=_ready_text(ready,continuing=True)
        _claim_input(st,key)
        if live:
            t.rid=rid
            t.detached=False
        else:
            st.receipt=ready['receipt']
            # The CLI returned before the draft arrived. Preserve its reply,
            # including a native failure, then start the new input once.
            if out:out.check()
            nxt=Turn(b,st,rid,text,can_ask,plain=True)
            nxt.carried_failures=ready.get('failures','')
            nxt.prior_journals=(*ready.get('prior_journals',()), ready.get('journal'))
            nxt.desktop_proof=proof
            nxt.front_follow=True
            st.current=nxt
            try:nxt.thread.start()
            except BaseException:
                st.current=None
                raise
            del inbox[index]
            _live_log(b,'realtime_follow',interrupted=False)
            return nxt,prior+'\n\n' if prior else ''
    if view:
        _live_log(b,'realtime_view')
        return t,''
    if stop:
        if not t.front_finished.is_set():t.cancel.set()
        _live_log(b,'realtime_stop')
        return t,''
    try:return _rt_update(t,text,proof,out)
    except BaseException:
        _recover_stream(t,'')
        raise

def _background_route(b,st,rid,proof,can_ask,prompt,key,mark,out=None):
    # The enclosing state.lock excludes another pickup and another new turn.
    with st.io:
        inbox,index=_inbox(b,st)
        ready=inbox.get(index)
        t=st.current
        live=t is not None and getattr(t,'detached',False)
        if prompt!=_PICKUP:
            if ready or live:
                raise Blocked('有后台任务待接回。请发送「/wb 接回任务」查看结果或审批，「/wb 任务进度」查看状态。')
            return None
        if not (live or ready) and t and t.stopped_card:
            # An explicit pickup can arrive before the worker finishes stopping.
            if not proof:raise Blocked('未核实接回请求的来源。')
            _scope(st,b)
            _claim_input(st,key)
            t.rid=rid
            t.stopped_card=False
            return t
        if not (live or ready):
            recovered=_durable_pickup(b,st,proof,key,out)
            if recovered is not None:return recovered
            _claim_input(st,key)
            raise Blocked('当前没有待接回的后台任务。')
        if not proof:raise Blocked('未核实接回请求的来源。')
        _scope(st,b)
        if ready is not None:
            if not _reply_matches(b,st,ready):
                raise Blocked('后台任务与当前目录、会话或权限不一致，未返回结果。')
            return _pickup_reply(st,inbox,index,ready,key,mark,out)
        if t.can_ask and not can_ask:raise Blocked('请在支持审批卡片的主聊天框接回任务。')
        _claim_input(st,key)
        t.rid=rid
        t.detached=False
        return t


_FRONT_VIEW='继续看回复'
_FRONT_STOP='停止本轮'

def _front_prompt(text):
    # Treat input only as a plain native message, never a bridge command
    # or a tool permission.
    if not _valid_text(text) or _control_prefix(text):
        raise Blocked('请在「/wb 可插话」后填写普通文字需求。')
    return text

def _front_offer(job):
    t=job.turn
    if (not getattr(t,'front_enabled',False) or t.detached or t.pending or t.refused or t.cancel.is_set()
            or not t.can_ask or not job.session or t.st.session!=job.session
            or job.ev.uses or job.seen or job.additions.seq):return
    t.front_enabled=False
    t.front_scope=(job.session,job.folder)
    if getattr(t,'realtime',False):
        t.rt_scope=_rt_scope(t.st,t.bridge)
        if t.rt_mode=='main':
            t.events.put(('realtime',None))
            return
    _front_card(t)

def _front_card(t):
    t.front_card=card('前台插话','在下方输入新消息，可直接追加到当前对话。Claude Code 会继续处理已收到的内容。',[
        (_FRONT_VIEW,'显示回复，继续接收输出和审批。'),(_FRONT_STOP,'停止本轮，不提交新要求。')])
    t.events.put(('front',t.front_card))
    _live_log(t.bridge,'front_open',task=t.job.label)

def _front_current(t,question):
    return (t is not None and question is not None and getattr(t,'front_card',None)==question
            and not t.cancel.is_set())

def _front_matches(t):
    job=t.job
    return (t.st.current is t and t.st.session==job.session
            and t.front_scope==(t.st.session,_scope(t.st,t.bridge))
            and (not getattr(t,'realtime',False) or t.rt_scope==_rt_scope(t.st,t.bridge))
            and not t.pending and not t.refused and not getattr(t,'in_review',False)
            and not job.waiting_on)

def _front_reply(t,body,proof,out):
    # Separate from Turn.pending: the worker may independently ask a real
    # question while this UI is open. No feedback ever goes into t.wait.
    job=t.job
    if t.desktop_proof and not proof:raise Blocked('未验证插话来源。')
    choice=None
    if _front_current(t,t.front_card):
        choice=_card_choice(SimpleNamespace(pending=t.front_card,reply_kind='front'),body)
    t.front_card=None
    if choice==_FRONT_VIEW:
        _live_log(t.bridge,'front_continue',task=job.label)
        return t,''
    if choice==_FRONT_STOP:
        _live_log(t.bridge,'front_stop',task=job.label)
        if t.thread.is_alive() and not t.front_finished.is_set():t.cancel.set()
        return t,'已请求停止本轮。\n\n' if t.cancel.is_set() else '本轮已经完成。\n\n'
    if not isinstance(choice,_Answer):
        return t,'插话卡已失效或回复无法核实，未提交新要求。\n\n'
    try:text=_front_prompt(choice.text)
    except Blocked:return t,'插话只接受普通文字，未授权或提交新要求。\n\n'
    return _rt_update(t,text,proof,out)

_RT_VIEW=('查看回复',_PICKUP)
_RT_NOTICE=('实时对话已开始。输入普通消息可追加到当前对话，已有消息继续处理。'
            '发送「/wb 查看回复」接收输出和审批，「/wb 任务进度」查询状态，「/wb 停止本轮」中断。'
            '请主动查看回复并处理待审批请求。')

def _rt_scope(st,b):
    folder=_scope(st,b)
    if not _real_active(st):AcceptanceStore._private(folder)
    return (st.session,folder,_identity(folder))

def _rt_update(t,text,proof,out):
    # Called only after a verified card answer or a fresh, consumed desktop
    # request. Never interpret the new text as a response to an actual tool.
    job=t.job
    if t.cancel.is_set() or not _front_matches(t):
        return t,'状态已变化或已进入工具步骤，未提交插话。请先核对本轮输出和审批。\n\n'
    if out:out.check()
    if not t.front_finished.is_set():
        # A live follow-up is a user packet on the same pipe. The queue
        # seals under its own lock when the last native result arrives.
        submitted,notice=job.additions.submit(text)
        if submitted is None:return t,notice+'\n\n'
        if submitted:
            if t.realtime and not t.pending and not job.waiting_on:
                t.rt_mode='cards'
                _front_card(t)
            return t,''
        # This card was issued only after the queue opened. Once sealed,
        # let its owner finish publishing the receipt before checking it.
        t.thread.join()
    if not _received_result(t) or not _front_matches(t) or t.bridge.closed or getattr(t.bridge,'restart',None):
        return t,'未核实会话状态，未发送新内容。\n\n'
    nxt=Turn(t.bridge,t.st,t.rid,text,t.can_ask,plain=True)
    nxt.prior_journals=(*t.prior_journals,getattr(t,'journal',None))
    nxt.desktop_proof=proof
    nxt.front_follow=True
    try:previous,nxt.carried_failures=_pending_reply(t.events)
    except (OSError,ValueError):
        _recover_stream(t,'')
        raise Blocked('暂存回复读取失败，未提交新要求。请检查本机存储后重新发送「/wb 接回任务」。') from None
    t.st.current=nxt
    try:nxt.thread.start()
    except BaseException:
        t.st.current=t
        if nxt.carried_failures:t.events.put(('failures',nxt.carried_failures))
        _recover_stream(t,previous)
        raise
    _live_log(t.bridge,'front_follow',task=job.label)
    return nxt,previous+'\n\n' if previous else ''
# END shared/steering.py


# BEGIN shared/checkpoints.py
# /rewind, which Claude Code offers here only through its control protocol.
# The CLI knows which files it changed, reports them and restores them.
_RW_BOTH,_RW_TALK,_RW_FILES='恢复文件和对话','只恢复对话','只恢复文件'


def _rw_pick(turn,points):
    size=2 if len(points)>3 else 3
    pages=(len(points)+size-1)//size
    page=0
    while True:
        shown={f'第 {point.number} 轮 · {point.text}':point for point in points[page*size:page*size+size]}
        options=[(label,'回到这一轮之前。') for label in shown]
        if page:options.append(('上一页','查看更近的轮次。'))
        if page+1<pages:options.append(('下一页','查看更早的轮次。'))
        if len(options)<4:options.append(('取消','不作改动。'))
        choice=turn.request('回退','回到哪一轮之前？'+(f'第 {page+1}/{pages} 页。' if pages>1 else ''),options)
        turn.check()
        if type(choice)!=str:return None
        if choice in shown:return shown[choice]
        if choice=='下一页' and page+1<pages:page+=1
        elif choice=='上一页' and page:page-=1
        else:return None


def _idle_job(turn,aside):
    """The task's own idle process for a control request, without a message."""
    job=Native(turn,_scope(turn.st,turn.bridge),aside=aside)
    if not job.reused:
        try:job.handshake()
        except BaseException:
            job.close()
            raise
        # The next message can continue in it.
        if not job.fork_id:job.session=job.resume
    return job

def _idle_done(job):
    # Nothing was submitted. Even a stop leaves the process and its
    # background commands to the task.
    job.interrupted=True
    job._release_channel()


def rewind_action(turn,which=''):
    s,b=turn.st,turn.bridge
    if which and not re.fullmatch('[1-9][0-9]{0,8}',which):
        return '请发送 /cc-rewind 选择轮次，或在命令后加轮次编号。'
    points=_hist_turns(turn)[::-1] if s.session else []
    if which:
        if points and int(which)<points[-1].number:return f'第 {which} 轮在上次压缩上下文之前，Claude Code 不能回到那里。'
        points=[point for point in points if point.number==int(which)]
    if not points:return '当前会话没有'+('这一轮。' if which else '可以回退的轮次。')
    if _activity_pending(b,s):return '仍有待处理的后台卡片，请先发送「/wb 接回后台卡片」。'
    point=points[0] if which else _rw_pick(turn,points)
    if point is None:return '已取消，未作改动。'
    label=f'第 {point.number} 轮'
    job,files,note=None,[],''
    try:
        job=_idle_job(turn,'files')
        report=job.rpc('rewind_files',user_message_id=point.uid,dry_run=True)
        if report.get('canRewind') is True:files=[str(name) for name in report.get('filesChanged') or ()]
        else:note='Claude Code：'+str(report.get('error') or '')
        options=[(_RW_BOTH,'文件和对话都回到这一轮之前。'),(_RW_TALK,'文件保持不变。'),(_RW_FILES,'对话保持不变。')]
        if not files:options=options[1:2]
        options.append(('取消','不作改动。'))
        if files:
            turn.show_request('**'+label+'及之后改动的文件** · +'+str(report.get('insertions',0))+' −'
                      +str(report.get('deletions',0))+_literal('\n'.join(files)))
        choice=turn.request('回退','回到'+label+'之前？'+('只由命令改动的文件不会恢复。' if files else '没有可以恢复的文件修改。'+note),options)
        turn.check()
        if type(choice)!=str or choice not in dict(options[:-1]):return '已取消，未作改动。'
        if choice!=_RW_TALK:
            with b.writes:
                turn.check()
                result=job.rpc('rewind_files',user_message_id=point.uid,dry_run=False)
            if result.get('canRewind') is not True:
                raise Blocked('Claude Code 未完成文件回退。'+str(result.get('error') or ''))
            skipped=result.get('skippedLinks')
            turn.emit('已恢复 '+str(len(files))+' 个文件。'+(f'Claude Code 跳过了 {skipped} 个链接。' if skipped else ''))
    finally:
        if job:_idle_done(job)
    if choice==_RW_FILES:return '对话保持不变。'
    source=s.pending_fork[0] if s.pending_fork else s.session
    _select_history(turn,s.session if point.before else None,[source,point.before,''] if point.before else None)
    _live_log(b,'rewind',empty=not point.before)
    return '对话已回到'+label+'之前，下一条消息从那里继续。原对话保留，发送 /cc-resume 可以返回。'


def _side_question(job,question,check,wait):
    """Claude Code answers from the conversation so far and adds nothing to it."""
    channel,rid,replies=job.channel,uuid.uuid4().hex,queue.Queue()
    with channel.guard:channel.asides[rid]=replies
    try:
        job.send(dict(type='control_request',request_id=rid,request=dict(subtype='side_question',question=question)))
        while True:
            check()
            wait()
            try:answer=replies.get(timeout=.15)
            except queue.Empty:
                if channel.ended.is_set():raise Blocked('Claude Code 已退出，没有回答这个问题。')
                continue
            data=answer.get('response')
            if answer.get('subtype')=='success' and isinstance(data,dict) and isinstance(data.get('response'),str):
                return data['response']
            raise Blocked('Claude Code 没有回答这个问题。'+_shapes(str(answer.get('error') or '')))
    finally:
        with channel.guard:channel.asides.pop(rid,None)


def btw_action(turn,question):
    """/btw while no turn is running."""
    if not question.strip():return _BTW_USAGE
    job=_idle_job(turn,'question')
    try:return _side_question(job,question,turn.check,job._make_room_for_control)
    finally:_idle_done(job)

_BTW=re.compile(r'/(?:cc-)?btw(?:\s(.*))?',re.S)
_BTW_USAGE='请在命令后写下问题，例如 /btw 刚才改了哪些文件？'

def _btw_beside(b,sid,rid,out,st,text,mid=''):
    """/btw beside a running turn, which continues undisturbed."""
    if not _real_desktop(sid,rid,st.meta,out,b):raise Blocked('未核实本次 WorkBuddy 请求来源，没有提问。')
    with st.io:
        key=(rid,'user',mid)
        if key in st.seen:return '该问题已处理，请重新发送。'
        _claim_input(st,key)
        turn=st.current
        job=getattr(turn,'job',None)
    if not text.strip():return _BTW_USAGE
    if not job or not job.session:return 'Claude Code 正在启动，请稍后再问。'
    def check():
        if out:out.check()
        if turn.cancel.is_set():raise Cancelled()
    try:return _side_question(job,text,check,lambda:None)
    except Cancelled:raise Blocked('任务已停止，没有回答这个问题。') from None
# END shared/checkpoints.py

# BEGIN shared/sessions.py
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
# END shared/sessions.py


# BEGIN shared/activity.py
"""Observe CLI status and background replies without creating a user message."""

class _Activity:
    """Task-local, public notifications only. Never an input to Claude Code."""
    def __init__(self):
        self.tag=secrets.token_hex(3)
        self.lock=threading.Lock()
        self.rows=collections.deque(maxlen=16)
        self.serial=0

    def notify(self,sink,label):
        if callable(sink):
            # Only fixed labels and a random, non-authorizing task tag may
            # cross the OS notification boundary. No CLI data or process IDs.
            with contextlib.suppress(Exception):sink('任务 '+self.tag+' · '+label)

    def add(self,scope,sid,body):
        with self.lock:
            self.serial+=1
            text=body if len(body)<=32768 else body[:32768]+'\n（通知预览已截短）'
            row=dict(n=self.serial,key=(scope,sid),text=text,read=False)
            self.rows.append(row)
            return row

    def show(self,st,*,summary=False):
        key=(_live_binding(st),st.session)
        with self.lock:
            rows=[r for r in self.rows if r['key']==key]
            if summary:
                count=sum(not r['read'] for r in rows)
                return '任务 '+self.tag+' · 后台通知 '+str(count)+' 条未读。发送「/wb 后台通知」查看。'
            for row in rows:row['read']=True
            return '\n\n'.join('后台回复 #'+str(r['n'])+'\n\n'+r['text'] for r in rows) or '当前会话暂无后台回复。'


def _activity_alert(turn,label):
    activity=getattr(getattr(turn,'st',None),'activity',None)
    if activity and getattr(turn,'desktop_proof',False) and not getattr(turn,'command_probe',False):
        activity.notify(getattr(turn.bridge,'activity_notify',None),label)


def _activity_pending(b,st):
    with b.guard:channel=b.live_sessions.get(st)
    if not channel or channel.session!=st.session or channel.binding!=_live_binding(st):return False
    with channel.guard:return bool(channel.background_controls and channel.alive())


def _activity_card(turn):
    # A distinct, explicit command lets the user see a live CLI request.
    # Never start a process, restore an old grant, or send a user prompt here.
    st,b=turn.st,turn.bridge
    if not turn.desktop_proof or not turn.can_ask:
        raise Blocked('请从已核实的原任务打开工具调用后再接回后台卡片。')
    folder=_scope(st,b)
    if not _activity_pending(b,st):return '当前没有等待处理的后台卡片。'
    turn.activity_only=True
    job=turn.job=Native(turn,folder)
    prior=[]
    card=None
    try:
        # Preserve all intervening non-card events in their original order.
        # The single reader may withdraw the card before or during display.
        while True:
            with job.guard:
                if not job.background_controls:return '后台卡片已失效，未提交选择。'
            packet=job.next(None)
            rid=packet.get('request_id')
            with job.guard:
                live=(packet.get('type')=='control_request' and isinstance(rid,str)
                      and rid in job.background_controls and rid not in job.withdrawn)
            if not live:
                prior.append(packet)
                continue
            if packet.get('session_id',job.session)!=job.session:
                prior.append(packet)
                raise Blocked('后台卡片会话不匹配，未提交选择。')
            job.ev.feed(packet)
            card=packet
            job.control(packet)
            with job.guard:
                if rid in job.withdrawn:return '后台卡片已失效，未提交选择。'
            return '本次卡片回执已转发。发送「/wb 后台通知」查看后台回复。'
    except (Cancelled,Blocked):
        # Stopping this view must not end the background work behind it. An
        # unanswered card stays pending, a refused one has been answered.
        with job.guard:waiting=card is not None and card['request_id'] in job.open_controls
        if turn.cancel.is_set() and waiting:prior.append(card)
        job.interrupted=turn.refused or (turn.cancel.is_set() and (card is None or waiting))
        raise
    finally:
        job.channel.backlog.extendleft(reversed(prior))
        job._release_channel()


def _activity_read(b,sid,rid,out,st,mid=''):
    if not _real_desktop(sid,rid,st.meta,out,b):raise Blocked('无法核实本次后台通知查询。')
    with st.io:
        _scope(st,b)
        token=(rid,'user',mid)
        if token in st.seen:return '该查询已处理，请重新发送「/wb 后台通知」。'
        _claim_input(st,token)
        summary=st.activity.show(st)
    if _activity_pending(b,st):
        summary+='\n\n有待处理的原生请求，发送「/wb 接回后台卡片」查看。'
    return summary


def _background_output():
    parts=[]
    return NativeEvents(SimpleNamespace(check=lambda:None,emit=parts.append,parts=parts,
                                        progress=lambda note:None))


def _background_event(outputs,event):
    current=outputs.select(event,background=True)
    if event.get('type')!='result':
        current.feed(event)
        return []
    failed=event.get('is_error') or event.get('subtype')!='success'
    raw=event.get('result')
    settled=outputs.retire(_user_message_ids(event),current)
    for ev in settled:
        if failed:tail=ev.finish_error(event) if ev is current else ev.finish('')
        else:tail=ev.finish(raw if ev is current and isinstance(raw,str) else '')
        if tail:ev.channel.emit(tail)
    return settled


class _ActivityStream:
    """Consume already classified background frames on the sole CLI reader.

    This object only retains the mailbox and the launch binding. It cannot
    approve a request, close an exchange or send on a previous HTTP socket.
    """
    def __init__(self,box,scope,sink):
        self.box,self.scope,self.sink=box,scope,sink
        self.queued=False
        self.reset()

    def reset(self):
        self.sid=None
        self.outputs=_MessageOutputs(_background_output)

    def take(self,st,visible):
        key=(_live_binding(st),st.session)
        with self.box.lock:
            self.queued=False
            if not visible:return []
            rows=[r for r in self.box.rows if r['key']==key and not r['read']]
            for row in rows:row['read']=True
            return [row['text'] for row in rows]

    def capture(self,event):
        sid=event.get('session_id')
        if not sid or not AcceptanceStore._valid_session(sid):return event
        if self.sid!=sid:
            self.reset()
            self.sid=sid
        settled=_background_event(self.outputs,event)
        if not settled:return None
        body=''.join(part for ev in settled for part in ev.channel.parts)
        if not body.strip():body='Claude Code 已返回后台结果，未提供公开正文。'
        self.box.add(self.scope,sid,body)
        self.box.notify(self.sink,'收到后台回复。请在原任务发送 /wb 后台通知')
        # History is bounded. Never retain another copy of a reply in the
        # foreground queue, even if the user never starts another turn.
        with self.box.lock:
            if self.queued:return None
            self.queued=True
        marker=_BackgroundFrame(type='result')
        marker.mailbox=self
        return marker


def _rate_status(event):
    info=event.get('rate_limit_info')
    if not isinstance(info,dict):return None
    status=info.get('status')
    if status=='allowed':return ''
    if status not in ('allowed_warning','rejected'):return None
    label='用量预警，当前请求仍允许' if status=='allowed_warning' else '请求受限'
    epoch=info.get('resetsAt')
    if type(epoch) in (int,float) and 0<epoch<253402300800:
        with contextlib.suppress(OverflowError,OSError,ValueError):
            label+=' · 重置时间 '+time.strftime('%Y-%m-%d %H:%M:%S',time.localtime(epoch))+'（本地）'
    return label
# END shared/activity.py

# BEGIN shared/channel.py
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
# END shared/channel.py


class _CliChannel(_ChannelReader):
    def close(self):
        if self.closing.is_set():return
        self.closing.set()
        with contextlib.suppress(OSError,ValueError):self.proc.stdin.close()
        try:self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            if self.drain_after_result:
                # A trusted CLI that has returned a result may still be
                # managing background tools. Reap it without killing its group.
                threading.Thread(target=self.proc.wait,name='wb-cli-reap',daemon=True).start()
            else:
                with contextlib.suppress(ProcessLookupError):os.killpg(self.proc.pid,signal.SIGTERM)
                try:self.proc.wait(timeout=.8)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):os.killpg(self.proc.pid,signal.SIGKILL)
                    self.proc.wait(timeout=2)
        if self.reader and self.reader.ident is not None:self.reader.join(.4)


# BEGIN shared/control.py
# A CLI ends an interrupted turn within milliseconds, even while a tool runs.
_STOP_WAIT=5.


class _NativeControl:
    """One WorkBuddy exchange with a new or previously initialized CLI channel."""
    @_receipt_start
    def __init__(self,turn,folder,*,aside=''):
        # 「aside」 names a control request that needs a process, but no turn.
        self.turn,self.b,self.st=turn,turn.bridge,turn.st
        self.folder,self.aside=Path(folder),aside
        _native_source(self)
        self.additions=getattr(turn,'lane',None) or _Additions()
        self.session=None
        # A verified WorkBuddy task runs like a terminal in the same folder. Any
        # other client only gets a conversation, and the catalog runs no turn.
        self.catalog=getattr(turn,'command_probe',False)
        self.native_tools=bool(turn.desktop_proof and not self.catalog)
        self.tools=() if self.catalog else _INTERACTIVE  # Without native tools.
        self.active=set()
        self.seen=set()
        self.waiting_on=None
        self.ev=NativeEvents(turn)
        self.stopped=self.interrupted=self.reused=False
        self.label=digest(turn.rid)[:10]
        opts,env=self._profile()
        if not self.native_tools:
            opts+=['--tools',','.join(self.tools)]
            env.update(CLAUDE_CODE_DISABLE_AUTO_MEMORY='1',CLAUDE_CODE_DISABLE_BACKGROUND_TASKS='1',CLAUDE_CODE_ATTRIBUTION_HEADER='0')
        # Needed for /rewind. It changes nothing else.
        env.update(CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING='1')
        opts+=['--permission-prompt-tool','stdio','--replay-user-messages',
               '--input-format','stream-json','--output-format','stream-json',
               '--verbose','--include-partial-messages']
        self.live_key=_live_key(self,opts,env)
        if self.resume:opts+=['--resume',self.resume]
        if self.fork_at:opts+=['--resume-session-at',self.fork_at]
        if self.fork_id:opts+=['--fork-session','--session-id',self.fork_id]
        if self.fork_name:opts+=['--name='+self.fork_name]
        turn.check()
        if self.native_tools and _scope(self.st,self.b)!=self.folder:
            raise Blocked('工作目录已改变，未启动 Claude Code。')
        if self.resume and not self.fork_id:_claim_session(self.b,self.st,self.resume)
        if self._take_channel():return
        if getattr(turn,'activity_only',False):
            raise Blocked('后台连接已退出或启动条件已改变，未启动新会话。')
        self._bind(self._spawn(opts+['-p'],env))
        try:self._listen()
        except BaseException:
            self.channel.close()
            if self.reader.ident is None:self.proc.stdout.close()
            raise

    def handshake(self):
        # The user's own start-up hooks run first and can take minutes.
        self.turn.resume_thinking()
        init=self.rpc('initialize',sdkMcpServers=[])
        self.turn.end_thinking()
        # A peer without a process identity may be a one-shot adapter.
        # Keep the original request/response contract for those peers.
        if type(init.get('pid')) is not int or init['pid']<=0:self.live_key=None
        mode=init.get('current_permission_mode')
        if not self.native_tools and mode=='bypassPermissions':
            # An unverified client must keep asking.
            self.rpc('set_permission_mode',mode='default')
            mode='default'
        self.st.cli_mode=mode
        if mode is not None and not self._mode_ok(mode):
            raise Blocked('Claude Code 返回的权限模式与本次请求不符。')
        return init.get('commands')

    def initialize(self,e):
        names=e.get('tools',[])
        if type(names) is not list or any(type(name) is not str or not name or not name.isprintable() for name in names):
            raise Blocked('CLI 工具清单格式无效。')
        active=set(names)
        if ((self.session and self.session!=e.get('session_id'))
            or (not self.native_tools and Path(e.get('cwd','')).resolve()!=self.folder)  # A tool can enter a worktree.
            or not self._mode_ok(e.get('permissionMode'))
            or not e.get('session_id') or not AcceptanceStore._valid_session(e['session_id'])
            or e['session_id']==getattr(self,'_reset_pending',None)
            or (self.resume and (self.fork_id or self.resume)!=e['session_id'] and not getattr(self,'_reset_pending',False))):
            raise Blocked('Claude Code 的目录、会话或模式不一致。')
        servers=e.get('mcp_servers',[])
        if (type(servers) is not list or any(type(r) is not dict or type(r.get('name')) is not str
                or not r['name'] or not r['name'].isprintable() for r in servers)):
            raise Blocked('CLI 工具清单格式无效。')
        if not self.native_tools and (servers or not active<=set(self.tools)):
            raise Blocked('CLI 注册了授权范围外的工具。')
        self.active=active
        self.session=e['session_id']
        self.st.cli_mode=e.get('permissionMode')
        self.st.inventory={k:[v for v in e.get(k,[]) if type(v) is str and v.isprintable()]
            for k in ('tools','skills','agents','slash_commands')}
        self.st.inventory.update(mcp=sorted(r['name'] for r in servers),version=str(e.get('claude_code_version','')),
                                 model=_shapes(e.get('model')))
        if not getattr(self,'_reset_pending',False):
            _fork_entered(self)
            self.st.session=self.session
            _save_native_session(self)
        _live_log(self.b,'cli_init',task=self.label,mode=e.get('permissionMode'),tools=len(active),resumed=bool(self.resume))

    def _bind(self,channel):
        self.channel=channel
        if (getattr(self,'live_key',None) and not channel.activity_stream
                and getattr(self.turn,'desktop_proof',False)):
            channel.activity_stream=_ActivityStream(self.st.activity,_live_binding(self.st),
                                                    getattr(self.b,'activity_notify',None))
        self.proc=channel.proc
        self.reader=channel.reader
        self.inbox=channel.inbox
        self.guard=channel.guard
        self.open_controls=channel.open_controls
        self.background_controls=channel.background_controls
        self.withdrawn=channel.withdrawn
        self._card_backlog=channel.backlog

    def _listen(self):
        # An unverified client gets another set of commands.
        if self.native_tools:
            bridge=self.b
            self.channel.on_commands=lambda commands:_cc_feed(bridge,commands)
        self.reader.start()

    def _take_channel(self):
        b=self.b
        if not hasattr(b,'live_sessions') or not isinstance(self.st,State):return False
        with b.guard:
            if b.closed:raise Cancelled()
            channel=b.live_sessions.get(self.st)
            if not channel:return False
            reuse=(not self.fork_id and self.live_key is not None and channel.key==self.live_key
                   and channel.session==self.resume)
            if getattr(self.turn,'activity_only',False) and not reuse:return False
            # HTTP card support is per request. Losing it does not revoke an
            # earlier native request, and replacing the pipe would lose it.
            with channel.guard:
                if not reuse or not self.turn.can_ask:_require_replaceable(channel)
                del b.live_sessions[self.st]
        if not channel.alive():
            _close_channel(b,channel)
            return False
        if not reuse:
            _close_channel(b,channel)
            return False
        self._bind(channel)
        self.session=channel.session
        self.active=channel.active
        self.reused=True
        _live_log(b,'native_reused',task=self.label)
        return True

    def _park_channel(self):
        if (getattr(self,'live_key',None) is None or not self.session or self.st.session!=self.session
                or getattr(self,'_reset_pending',False) or not self.channel.alive()):
            return False
        # An interrupted turn is over once the CLI has said so. Its process
        # still owns the background commands the user did not stop.
        ended=self.interrupted
        if not ended and getattr(self.additions,'unconfirmed',None):return False
        if (not ended and not getattr(self,'native_result_received',False)
                and (self.stopped or self.turn.cancel.is_set() or self.turn.refused)):return False
        # Success and failure both settle a submitted message.
        if not getattr(self.turn,'activity_only',False) and not ended and not self.native_result_received:return False
        channel=self.channel
        channel.key=self.live_key
        channel.binding=_live_binding(self.st)
        channel.session=self.session
        channel.active=self.active
        channel.drain_after_result=self.native_tools
        with self.b.guard:
            if self.b.closed or self.st in self.b.live_sessions:return False
            self.b.live_sessions[self.st]=channel
        return True

    def _release_channel(self):
        # Without its process the next message resumes the same session.
        if not self._park_channel():self.close()

    def _notification(self,event):
        # Background activity cannot finish the foreground turn or satisfy
        # its pending user input. Only expose public text for the bound session.
        if isinstance(event,_BackgroundFrame) and hasattr(event,'mailbox'):
            visible=(self.session and self.session==self.st.session and not self.turn.detached
                     and not self.turn.front_card and not self.turn.shown_tool)
            for text in event.mailbox.take(self.st,visible):
                self.turn.progress('\n\n'+text+'\n\n')
            return
        if not self.session or event.get('session_id',self.session)!=self.session:return
        if getattr(self,'_notice',None) is None:
            channel=SimpleNamespace(check=self.turn.check,emit=self.turn.progress,progress=self.turn.progress)
            self._notice=_MessageOutputs(lambda:NativeEvents(channel))
        _background_event(self._notice,event)

    def _make_room_for_control(self):
        # The card waiter is the sole consumer of the CLI inbox. Leave room
        # for the reader to observe a withdrawal, result or EOF even when
        # progress events fill the inbox. Defer processing in FIFO order,
        # in memory only. Never dispatch a second control on this call stack.
        if not self.inbox.full():
            return
        if not hasattr(self, '_card_backlog'):
            self._card_backlog = collections.deque()
        for _ in range(self.inbox.qsize()):
            self._card_backlog.append(self.inbox.get_nowait())

    def request(self,subtype,**fields):
        rid=uuid.uuid4().hex
        self.send(dict(type='control_request',request_id=rid,request=dict(subtype=subtype,**fields)),subtype=='interrupt')
        return rid

    def reply(self,rid,data):
        self.send(dict(type='control_response',response=dict(subtype='success',request_id=rid,response=data)))

    def stop(self):
        if self.stopped:return
        self.stopped=True
        self.interrupted=self.interrupt_ack=False
        if self.proc.poll() is None:
            with contextlib.suppress(OSError,Blocked,ValueError):self.interrupted=self._interrupt()
        _live_log(self.b,'interrupted',task=self.label,ack=self.interrupt_ack,ended=self.interrupted)

    def _interrupt(self):
        """End every submitted input. Return whether the CLI confirmed all of them."""
        channel=self.channel
        with self.additions.lock:waiting=self.additions.awaiting.copy()
        with channel.guard:seen=channel.started.copy()
        requests={self.request('interrupt')}
        earlier=collections.deque(self._card_backlog)
        self._card_backlog.clear()
        end=time.monotonic()+_STOP_WAIT
        while waiting or not self.interrupt_ack:
            if time.monotonic()>=end:return False
            with channel.guard:late=channel.started-seen
            if late:
                # The CLI goes on with a message that was already queued.
                # The user stopped the whole turn, so end that one as well.
                seen|=late
                requests.add(self.request('interrupt'))
            if earlier:item=earlier.popleft()
            else:
                try:item=self.inbox.get(timeout=.05)
                except queue.Empty:
                    if not channel.alive():return False
                    # The result may have been read just before the stop, or
                    # the stop may have come before the message was written.
                    with channel.guard:idle=not channel.submitted
                    if idle and self.interrupt_ack:break
                    continue
            if item is None or item.get('type')=='conversation_reset':return False
            if isinstance(item,(_BackgroundFrame,_BackgroundControl,_UnmatchedControl)) or _notification_result(item):
                # Not part of this turn. Leave it for the next reader.
                self._card_backlog.append(item)
            elif item.get('type')=='control_response':
                response=item.get('response')
                if (isinstance(response,dict) and response.get('request_id') in requests
                        and response.get('subtype')=='success'):self.interrupt_ack=True
            elif item.get('type')=='result':
                if item.get('session_id')!=self.session:return False
                waiting-=_user_message_ids(item)
        self._card_backlog.extend(earlier)
        return True

    def close(self):
        self.channel.drain_after_result=bool(self.native_tools and not self.stopped
                                     and getattr(self,'native_result_received',False))
        self.channel.close()

    def _grant(self,name,data,request):
        """Relay one permission request. Return the input to run and what to remember."""
        t=self.turn
        if _scope(self.st,self.b)!=self.folder:raise Blocked('授权目录已改变。')
        if name=='AskUserQuestion':return native_question(t,data),None
        if not getattr(t,'can_ask',True):
            raise _ToolDenied('客户端未提供交互通道，审批卡未展示，用户未作选择。')
        # Everything else is Claude Code's decision, which it has made by asking.
        if not self.native_tools:raise _ToolDenied('未核实本次请求来自 WorkBuddy，本轮只能对话。')
        view,brief=approval_view(self.folder,name,data)
        label=request.get('display_name')
        label=label if type(label) is str and label.strip() else name
        reason=request.get('decision_reason')
        t.show_request('**Claude Code 请求 '+_shapes(label)+'**'+(' · '+_shapes(reason) if type(reason) is str and reason else '')+view)
        always=request.get('permission_suggestions')
        always=([row for row in always if isinstance(row,dict)] if isinstance(always,list)
                and not request.get('suppress_always_allow_rule') else [])
        if always and _always_label(always)==_ALWAYS_ABOVE:t.show_request(_av_block(json.dumps(always,ensure_ascii=False,indent=2),'json'))
        title=('修改审批' if name in _FILES else '命令审批' if name in ('Bash','PowerShell') else '读取审批' if name in _READ else
               '子代理审批' if name in ('Task','Agent') else 'Skill 审批' if name=='Skill' else
               'MCP 审批' if name.startswith('mcp__') else '工具审批')
        t.in_review,t.always=True,always
        t.feedback=None
        try:choice=t.approval(title,_shapes(label)+(' · '+brief if brief else ''))
        finally:t.in_review=False
        t.check()
        if not choice:return None,None
        if _scope(self.st,self.b)!=self.folder:raise Blocked('许可已失效。')
        return data,choice if type(choice) is list else None

    def _accept(self,name):
        return bool(self.session) if self.native_tools else name in self.active and name in self.tools

    def _claim_response(self,rid,cancelled_tool=None):
        # Check again after the user reply and any file/permission rechecks.
        with self.guard:
            self.waiting_on=None
            owners=self.open_controls.pop(rid,None)
            if cancelled_tool and rid not in self.withdrawn:
                # A background result can reach the reader as soon as we
                # write the reply. Annotate only its own display stream.
                events=self.ev
                if rid in self.background_controls:
                    stream=self.channel.activity_stream
                    outputs=stream.outputs if stream else getattr(self,'_notice',None)
                    events=outputs.lookup(owners) if outputs and (not stream or stream.sid==self.session) else None
                if events is not None:events.question_cancelled(cancelled_tool)
            self.background_controls.discard(rid)
            if rid not in self.withdrawn:return True
        _live_log(self.b,'tool_withdrawn',task=self.label)
        return False

    def _control_error(self,rid,message,*,visible=True):
        # A failure to obtain a decision is not a permission response.
        self.turn.check()
        if not self._claim_response(rid):return
        self.send(dict(type='control_response',response=dict(request_id=rid,subtype='error',error=message)))
        if visible:self.turn.emit('\n\n'+message+'\n\n')

    def control(self,e):
        r=e.get('request')
        rid=e.get('request_id')
        if not isinstance(rid,str) or not rid:
            _live_log(self.b,'invalid_control_id',task=self.label)
            return
        if type(r) is dict and r.get('subtype')=='elicitation':return self._elicit(rid,r)
        if type(r) is not dict or r.get('subtype')!='can_use_tool':
            return self._control_error(rid,'Unsupported control request')
        name=r.get('tool_name')
        tid=r.get('tool_use_id')
        data=r.get('input')
        if not isinstance(tid,str) or not tid:
            return self._control_error(rid,'工具调用编号缺失，无法关联本次请求。')
        # The reader deduplicates request IDs. Tool IDs only link display events.
        self.seen.add(rid)
        with self.guard:
            if rid in self.withdrawn:
                self.open_controls.pop(rid,None)
                return
            self.waiting_on=rid
        cancelled_tool=None
        self.turn.feedback=None
        stop=False
        if type(name) is not str or not self._accept(name) or type(data) is not dict:
            return self._control_error(rid,'桥接无法核验本次工具注册状态或请求格式。')
        if getattr(self.turn,'refused',False):
            return self._control_error(rid,'本轮已停止，未取得本次请求的选择。')
        remember=None
        try:approved,remember=self._grant(name,data,r)
        except _StopTool:
            approved=None
            stop=True
        except _ControlEnded:
            self._claim_response(rid)
            return
        except _ToolDenied as exc:
            if _scope(self.st,self.b)!=self.folder:raise Blocked('授权目录已改变。')
            return self._control_error(rid,str(exc))
        self.turn.check()
        if approved is not None:
            answer=dict(behavior='allow',toolUseID=tid,updatedInput=approved)
            if remember:answer['updatedPermissions']=remember
        else:
            # A denial applies to this tool ID. It carries no instruction
            # about retries, the rest of the turn or other user messages.
            if stop:
                message='本次操作未获批准，本轮已停止。'
            elif self.turn.feedback:
                message=self.turn.feedback
            elif name=='AskUserQuestion':
                message='未收到完整回答，本次提问未提交答案。'
                if getattr(self,'cancelled_question',None)==rid:
                    cancelled_tool=tid
            else:
                message='本次操作未获批准。'
            answer=dict(behavior='deny',toolUseID=tid,interrupt=stop,message=message)
        if not self._claim_response(rid,cancelled_tool):return
        # A withdrawal can race the click. Only the request that still owns
        # the response may publish a stop to the turn's cleanup path.
        if stop:self.turn.refused=True
        self.reply(rid,answer)
        _live_log(self.b,'host_permission',allowed=approved is not None,task=self.label,
                  feedback=bool(self.turn.feedback),tool=name if name in _TOOL_NAMES else 'extension')
        if approved is not None:return
        if stop:raise Blocked('已拒绝本次工具请求，停止当前轮。之前已完成的操作会保留。')

    def _elicit(self,rid,request):
        # An MCP server asks the user for input. Its schema decides the form.
        self.seen.add(rid)
        with self.guard:
            if rid in self.withdrawn:
                self.open_controls.pop(rid,None)
                return
            self.waiting_on=rid
        try:answer=mcp_elicitation(self.turn,request)
        except _ControlEnded:
            self._claim_response(rid)
            return
        except _ToolDenied as exc:return self._control_error(rid,str(exc))
        self.turn.check()
        if self._claim_response(rid):self.reply(rid,answer)

    def next(self,deadline):
        while deadline is None or time.monotonic()<deadline:
            self.turn.check()
            if self.session:
                if self.additions.drain(self) is _QUEUE_FINISHED:return _QUEUE_FINISHED
            if getattr(self,'_card_backlog',None):
                item=self._card_backlog.popleft()
            else:
                try:item=self.inbox.get(timeout=.10)
                except queue.Empty:continue
            if item is None:
                reason=getattr(self.channel,'stream_error','eof')
                _live_log(self.b,'native_stream_ended',task=self.label,reason=reason)
                if reason in ('malformed','oversize'):
                    raise Blocked('Claude Code 返回的数据格式异常或单条消息过大，未继续处理。')
                raise Blocked('Claude Code 在返回结果前已退出。请检查本机服务和会话。')
            if isinstance(item,_UnmatchedControl) or (item.get('type')=='control_request'
                    and not _same_session(item,self.session)):
                # Never show or count a foreign card on the current turn.
                rid=item.get('request_id')
                if isinstance(rid,str) and rid:self._control_error(rid,'工具请求与当前消息或会话不匹配。',visible=False)
                continue
            return item
        self.turn.check()  # Preserve cancellation and the catalog timeout stage at the deadline.
        raise Blocked('本机 CLI 控制请求超时，未继续执行。')

    def rpc(self,subtype,**args):
        key=self.request(subtype,**args)
        # Without a deadline of its own a request waits like one in a terminal
        # does. The user can stop it.
        end=getattr(self.turn,'catalog_deadline',None)
        while True:
            pkt=self.next(end)
            if pkt.get('type')=='control_request':
                self.control(pkt)
            if pkt.get('type')!='control_response':continue
            r=pkt['response']
            if r.get('request_id')!=key:continue
            if r.get('subtype')!='success' or not isinstance(r.get('response'),dict):
                raise Blocked('Claude Code 未接受控制请求 '+subtype+'。'+str(r.get('error') or ''))
            return r['response']

    def _switch_mode(self):
        """Apply 「/plan」 or its end before the next message."""
        st=self.st
        change=mode=getattr(st,'next_mode',None)
        # Only leaves plan mode. The session can have another mode by now.
        if change==_PLAN_END:mode=(st.plan_from or 'default') if st.cli_mode=='plan' else None
        if mode and mode!=st.cli_mode:
            self.rpc('set_permission_mode',mode=mode)
            if mode=='plan':st.plan_from=st.cli_mode
            st.cli_mode=mode
        st.next_mode=None

    def _mode_ok(self,mode):
        return self.native_tools and type(mode) is str or mode in ('default','manual','acceptEdits','auto','plan','dontAsk')

    @_record_receipt
    def run(self,prompt):
        done=False
        try:
            if not getattr(self,'reused',False):
                self.ev._phase41='正在与 Claude Code 握手'
                self.handshake()
            if _scope(self.st,self.b)!=self.folder:raise Blocked('启动期间项目已改变。')
            self._switch_mode()
            command=prompt.split(None,1)[0] if prompt.startswith('/') else ''
            self.prompt_uuid=str(uuid.uuid4())
            with self.additions.lock:self.additions.awaiting.add(self.prompt_uuid)
            _write_user(self,self.prompt_uuid,prompt)
            _journal_start(self)
            self.ev._phase41='消息已写入，等待 Claude Code 回复'
            if getattr(self,'reused',False) and not getattr(self,'_reset_pending',False) and command not in ('/context','/compact'):
                with self.additions.lock:self.additions.ready=True
                _front_offer(self)
            between=False
            total=_receipt_empty()
            turn,numbers=self.turn,self.ev._tool_numbers
            outputs=self._outputs=_MessageOutputs(lambda:NativeEvents(turn,tool_numbers=numbers),
                                                 self.prompt_uuid,self.ev)
            while True:
                # Only a CLI result can release a queued user turn.
                e=self.next(None)
                if e is _QUEUE_FINISHED:
                    if between and self.additions.settled():
                        done=True
                        return
                    continue
                typ=e.get('type')
                if isinstance(e,_InvalidReceipt):
                    _live_log(self.b,'invalid_native_receipt',task=self.label,kind=e['kind'])
                    continue
                if isinstance(e,_BackgroundControl):
                    # The reader can already have observed its withdrawal.
                    # Keep the card protocol, never count it in the new turn.
                    self.control(e)
                    continue
                if typ in ('user','command_lifecycle') and not isinstance(e,_BackgroundFrame):_journal_event(self,e)
                if self.additions.observe(self,e):
                    owner=e.get('uuid') if typ=='user' else e.get('command_uuid')
                    if owner in outputs.active:outputs.active[owner]._boundary()
                if typ=='user' and (e.get('isReplay') or e.get('is_replay')):continue
                if typ=='command_lifecycle':
                    if (e.get('state')=='started' and isinstance(e.get('command_uuid'),str)
                            and e['command_uuid'] in self.additions.awaiting):
                        self.ev=outputs.select(e,self.additions.awaiting)
                    if e.get('command_uuid')==self.prompt_uuid:
                        if e.get('state')=='queued':self.ev._phase41='Claude Code 已排队'
                        if e.get('state')=='started':self.ev._phase41='Claude Code 已开始处理'
                    continue
                if isinstance(e,_BackgroundFrame) or _notification_result(e):
                    self._notification(e)
                    continue
                if typ=='conversation_reset':
                    # The reset identifies the old session. new_conversation_id
                    # is NOT the new session_id. Bind only after init + success.
                    owners=_user_message_ids(e) or self.additions.awaiting
                    prior=e.get('session_id')
                    fresh=e.get('new_conversation_id')
                    bound=self.session or self.fork_id or self.resume
                    if (len(owners)!=1 or not owners<=self.additions.awaiting
                            or getattr(self,'_reset_pending',False) or (bound and bound!=prior)):
                        _live_log(self.b,'invalid_native_receipt',task=self.label,kind=typ)
                        continue
                    if (not self.turn.desktop_proof
                            or not prior or not AcceptanceStore._valid_session(prior)
                            or not fresh or not AcceptanceStore._valid_session(fresh)):
                        raise Blocked('无法核对 Claude Code 的上下文重置事件。')
                    self._reset_binding=self.st.session
                    self._reset_pending=prior
                    self._reset_owner=next(iter(owners))
                    self.additions.begin_reset()
                    self.session=None
                    continue
                if typ=='system' and e.get('subtype')=='status' and isinstance(e.get('permissionMode'),str):
                    self.st.cli_mode=e['permissionMode']  # For example after the user approved a plan.
                if typ=='system' and e.get('subtype')=='init':
                    if getattr(self,'_reset_pending',False):
                        owners=_user_message_ids(e)
                        if not _valid_message_refs(e) or (owners and owners!={self._reset_owner}):
                            _live_log(self.b,'invalid_native_receipt',task=self.label,kind='init')
                            continue
                    self.initialize(e)
                    _journal_event(self,e)
                    self.ev._phase41='已确认会话，等待模型'
                    if not getattr(self,'_reset_pending',False) and command not in ('/context','/compact'):
                        with self.additions.lock:self.additions.ready=True
                        _front_offer(self)
                if typ in ('stream_event','assistant','user','result') and not self.session:
                    raise Blocked('未确认原生 CLI 会话。')
                if typ=='result' and e.get('session_id')!=self.session:raise Blocked('结果会话不匹配。')
                if between and (typ in ('stream_event','assistant','user','control_request','result') or
                                (typ=='system' and e.get('subtype')=='init')):
                    # A receipt alone is not another answer. Separate only
                    # when the CLI actually starts the next response.
                    self.turn.emit('\n\n')
                    between=False
                self.ev=outputs.select(e,self.additions.awaiting)
                self.ev.feed(e)
                if typ=='control_request':self.control(e)
                if typ!='result':continue
                result=e.get('result')
                ok=e.get('subtype')=='success' and not e.get('is_error')
                if self.additions.active:
                    _live_log(self.b,'addition_result',number=self.additions.active[1],ok=bool(ok))
                answered=_user_message_ids(e)
                # Keep ownership live until the display callbacks complete.
                # A disconnect while flushing still needs each tool receipt.
                for uid,ev in outputs.active.items():
                    if uid not in answered:continue
                    if ev is self.ev:continue
                    if ok:
                        extra=ev.finish('')
                        if extra:self.turn.emit(extra)
                    else:ev.finish_error(e)
                tail=self.ev.finish(result if isinstance(result,str) else '') if ok else ''
                settled=outputs.retire(answered,self.ev)
                for ev in settled:
                    _receipt_add(total,ev)
                    if ev is not self.ev:_receipt_other_rows(self,ev)
                self._no_public_text=ok and all(_receipt_missing_answer(ev,command) for ev in settled)
                committed=False
                if ok and getattr(self,'_reset_pending',False):
                    # A merged result can include an already failed input.
                    # Only a still-open owner can confirm this reset.
                    if self._reset_owner in answered and self._reset_owner in self.additions.awaiting:
                        _native_reset(self)
                        self._reset_pending=False
                        self.additions.commit_reset()
                        committed=True
                done=self.additions.finish_result(ok,answered)
                _receipt_result(self,ok,done,total)
                if not done:_d41_settled(self)
                _live_log(self.b,'native_result',ok=bool(ok),task=self.label,final=done,
                          tools=total['tools'],completed=total['completed'],errors=total['errors'])
                if not ok:
                    error=self.ev.finish_error(e)
                    if done:raise Blocked(error)
                    # Other messages are already on the same pipe. Report
                    # this failure without interrupting their own results.
                    self.turn.emit(error)
                    between=True
                    continue
                if committed and self._no_public_text:
                    self._no_public_text=False
                    self.turn.emit(_RESET_DONE)
                if tail:self.turn.emit(tail)
                if command=='/compact' and done:
                    for ev in settled:
                        if ev.compacted:self.turn.emit(ev.compact_text())
                if self._no_public_text:
                    limited=self.ev.limited or e.get('stop_reason')=='max_tokens'
                    _live_log(self.b,'native_empty_answer',task=self.label,token_limit=limited)
                    reason='已达到输出上限，' if limited else ''
                    self.turn.emit('Claude Code '+reason+'未返回正文。')
                if done:return
                between=True
        finally:
            self.native_result_received=done
            self.additions.close(self.turn)
            try:
                # Transport faults close the unusable channel. Only a
                # cancellation requests a native interrupt.
                if not done and (self.turn.cancel.is_set() or self.turn.refused) and not getattr(self.b,'closed',False):
                    self.stop()
            finally:
                try:
                    self._release_channel()
                except Exception as exc:
                    # Cleanup is separate from the authoritative native result
                    # (or the original exception if delivery was interrupted).
                    _live_log(self.b,'native_cleanup_failed',cause=type(exc).__name__)
                    self._cleanup_failed=True
                    if done and getattr(self,'_receipt_success',False):
                        self.turn.emit('\n\nClaude Code 已完成，桥接清理进程时出现异常。请核对后台进程。')
# END shared/control.py


class Native(_NativeControl):
    def _profile(self):
        """Claude Code with the local model and none of the user's own settings."""
        env=cli_env(str(self.st.base),self.b.port,self.b.model)
        env.update(SHELL='/bin/bash',BASH_ENV='/dev/null',CLAUDE_CODE_ATTRIBUTION_HEADER='0')
        opts=[self.b.claude,'--strict-mcp-config','--setting-sources','','--no-chrome','--model',self.b.model,'--safe-mode']
        if not self.native_tools:opts+=['--restricted']
        return opts,env

    def _spawn(self,opts,env):
        proc=subprocess.Popen(opts,cwd=self.folder,env=env,stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True,bufsize=65536)
        os.set_blocking(proc.stdin.fileno(),False)
        return _CliChannel(proc)

    def send(self,obj,stopping=False):
        if obj.get('type')=='user':
            self.turn.check()  # Once announced, a message must have a result.
            self.channel.submitting(obj['uuid'],primary=obj['uuid']==self.prompt_uuid)
        buf=memoryview((json.dumps(obj,ensure_ascii=False,separators=(',',':'))+'\n').encode())
        end=time.monotonic()+(.3 if stopping else 6)
        fd=self.proc.stdin.fileno()
        with self.channel.writing:
            while buf:
                if not stopping:self.turn.check()
                if time.monotonic()>end:raise Blocked('Claude Code 未接收请求，已停止。')
                if not select.select([],[fd],[],.08)[1]:continue
                try:buf=buf[os.write(fd,buf):]
                except BlockingIOError:continue



# BEGIN shared/commands.py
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
# END shared/commands.py

# BEGIN shared/parallel.py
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
# END shared/parallel.py


@contextlib.contextmanager
def _cc_directory(root,pin,*,user=False):
    # Pin each parent with an open directory descriptor. Never follow links.
    with contextlib.ExitStack() as stack:
        fd=None
        for part in ((root,'commands') if user else (root,'.codebuddy','commands')):
            if fd is not None:
                with contextlib.suppress(FileExistsError):os.mkdir(part,0o700,dir_fd=fd)
            fd=os.open(part,os.O_DIRECTORY|os.O_RDONLY|os.O_NOFOLLOW,dir_fd=fd)
            stack.callback(os.close,fd)
            info=os.fstat(fd)
            if info.st_uid!=os.getuid() or info.st_mode&0o022:raise PermissionError()
            if part==root and f'{info.st_dev}.{info.st_ino}'!=pin:raise PermissionError()
        yield fd

def _cc_read(folder,file):
    """None if it does not exist, b'' if it cannot be one of our files."""
    try:info=os.lstat(file,dir_fd=folder)
    except FileNotFoundError:return None
    if not stat.S_ISREG(info.st_mode) or info.st_size>4096:return b''
    with os.fdopen(os.open(file,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=folder),'rb') as stream:return stream.read()

def _cc_remove(folder,file):
    with contextlib.suppress(FileNotFoundError):os.unlink(file,dir_fd=folder)

def _cc_publish(folder,file,data,*,replace=False):
    # Only complete templates should ever be visible as .md files. Publish
    # through the pinned directory without replacing a concurrent addition.
    tmp='.cc-'+secrets.token_hex(12)+'.tmp'
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=folder)
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(tmp,file,src_dir_fd=folder,dst_dir_fd=folder)
            return True
        try:os.link(tmp,file,src_dir_fd=folder,dst_dir_fd=folder,follow_symlinks=False)
        except FileExistsError:return False
        return True
    finally:
        with contextlib.suppress(FileNotFoundError):os.unlink(tmp,dir_fd=folder)


def _cc_save(path,pin):
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix='.cc-auto-')
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(pin.encode('ascii'))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        with contextlib.suppress(FileNotFoundError):os.unlink(tmp)


# BEGIN shared/attachments.py
_A41_END=r'(?:\r\n|[\s\u200b\ufeff])?'
_A41_MARKER=re.compile(r'<(image_local_path|attachment)>([^<>\n]+)</\1>'+_A41_END+
    r'|(?<![\w@])@//(?!\s)([^/<>\r\n]+)/((?:#L|:)\d+(?:-L?\d+)?)?(?=\s|$|[，。！？、；\u200b\ufeff])'+_A41_END)

def _a41_segments(text):
    # Only balanced Markdown quotes make transport markers literal. Keep an
    # unclosed quote from hiding a real file chip or image path.
    start=0
    fence=inline=None
    for m in re.finditer(r'(?m)^ {0,3}(\x60{3,}|~{3,})(.*)$|\x60+|\n',text):
        if fence:
            if not m[1] or not m[1].startswith(fence[1]) or m[2].strip():continue
            opening,fence=fence,None
        elif m[1]:
            fence,inline=m,None
            continue
        elif m[0]=='\n':
            inline=None
            continue
        elif not inline:
            inline=m
            continue
        elif inline[0]==m[0]:
            opening,inline=inline,None
        else:continue
        yield text[start:opening.start()],text[opening.start():m.end()]
        start=m.end()
    yield text[start:],''

def _a41_mentions(msg):
    """Hand WorkBuddy's file chips to Claude Code as its own @ references.

    Claude Code reads the files itself, under its own rules. Examples inside
    Markdown code stay as they are.
    """
    if '@//' not in msg and '<' not in msg:return msg
    chips={}
    def ref(m):
        if m[1]:path=m[2]
        else:path=m[3]+re.sub(r'^:','#L',m[4] or '').replace('-L','-')
        if m[1]=='image_local_path':
            # The same picture can also appear as a numbered chip. Drop it once.
            label='@image#'+str(len(chips)+1)+':'+re.split(r'[\\/]',path)[-1]
            chips[label]=re.compile(r'(?<!\S)'+re.escape(label)+r'(?=\s|$|[\u200b\ufeff])'+_A41_END)
        return '\x00@"'+path+'" '
    def leading():
        if m:=_A41_MARKER.match(msg):return ref(m),m.end()
        for label,chip in chips.items():
            if chip and (m:=chip.match(msg)):
                chips[label]=None
                return '',m.end()
    # References in front of the text must not hide a code fence that starts it.
    lead=''
    while found:=leading():lead,msg=lead+found[0],msg[found[1]:]
    if lead and re.match(' {0,3}(?:\x60{3}|~{3})',msg):lead=lead[:-1]+'\n'
    parts=[[_A41_MARKER.sub(ref,part),literal] for part,literal in _a41_segments(msg)]
    for chip in filter(None,chips.values()):
        for row in parts:
            row[0],count=chip.subn('',row[0],count=1)
            if count:break
    out=lead+''.join(part+literal for part,literal in parts)
    # The CLI only recognizes a reference at the start of a word.
    return re.sub(r'(^|\s)?\x00',lambda m:(m[1] or '') if m[1] is not None or m.start()==0 else ' ',out)
# END shared/attachments.py

# BEGIN shared/turn.py
class Turn:
    group_progress=True

    def __init__(self,bridge,state,rid,prompt,can_ask,*,plain=False,task=...):
        self.plain=plain
        self.bridge,self.st,self.rid,self.prompt,self.can_ask=bridge,state,rid,prompt,can_ask
        self.cancel=threading.Event()
        self.in_review,self.always=False,()
        self.pending=None
        # The card visible to WorkBuddy may lag behind a CLI withdrawal.
        self.shown_tool=None
        self.shown_front=False
        self.stopped_card=False
        self.events=_ReplyQueue(getattr(state,"base",None))
        self.carried_failures=''
        self.prior_journals=()
        self.refused=False
        self.job=None
        self.started=time.monotonic()
        self.created=int(time.time()*1000)  # Same clock as WorkBuddy's records.
        self.client_stopped=False
        self.asked=None  # When the card now on display was issued.
        self.answering=0.  # Seconds spent on earlier cards.
        if task is ...:task=None if plain else _task_input(prompt)
        self.task_input=task
        self.rt_mode={'实时对话':'main','连续插话':'cards'}.get(self.task_input.action) if self.task_input else None
        self.realtime=bool(self.rt_mode)
        self.front_card=None
        self.front_finished=threading.Event()
        self.front_enabled=False
        self.recovering=False
        self.diagnostic=not plain and prompt==_WB_STATUS
        self.receipt_before=getattr(state,'receipt',None)
        self.detached=False
        self.output_lost=False
        self.background_prompt=None
        self.desktop_proof=False
        self.card_title=''
        self.card_text=''  # What the card on display asks about.
        self.thread=threading.Thread(target=self.run,daemon=True)

    def check(self):
        if self.cancel.is_set():raise Cancelled()
        if getattr(self,'catalog_deadline',None) and time.monotonic()>=self.catalog_deadline:
            raise _CatalogTimeout('initialize')

    def stop_from_client(self):
        # Hold st.io. A returned card has no HTTP reader until its callback.
        # A stop invalidates that callback, so retain the unseen terminal reply.
        if self.st.current is not self or not self.thread.is_alive() or self.front_finished.is_set():return False
        if (self.desktop_proof and not self.detached and
                (self.shown_tool is not None or (self.front_card is not None and self.shown_front))):
            self.stopped_card=True
            self.front_card=self.shown_tool=None
        self.cancel.set()
        # If the worker finished during the check, it may already have
        # passed its own inbox hand-off. Only one side can claim the card.
        if self.stopped_card and self.front_finished.is_set():_background_end(self)
        return True

    def stop_on_request(self):
        # After a lost connection the user can only stop with a command. That
        # ends the task as completely as the button, without a pickup first.
        running=self.st.current is self and self.thread.is_alive() and not self.front_finished.is_set()
        return self.stopped_by_client() if running and self.recovering and self.detached else self.stop_from_client()

    def stopped_by_client(self):
        # Hold st.io. WorkBuddy recorded that the user stopped this request.
        # The unread rest stays available, but never blocks the next message.
        st=self.st
        self.client_stopped=True
        if st.current is self and self.thread.is_alive() and not self.front_finished.is_set():
            if self.detached:
                self.detached=False
                self.stopped_card=True
                self.front_card=self.shown_tool=None
            return self.stop_from_client()
        inbox,index=_inbox(self.bridge,st)
        ready=inbox.get(index)
        if ready and ready.get('events') is self.events:
            _stopped_replies(self.bridge,st)[uuid.uuid4().hex]=inbox.pop(index)
        return True

    def waited(self):
        # Time the user spent on cards is not the running time of a tool.
        asked=self.asked
        return self.answering+(time.monotonic()-asked if asked is not None else 0)

    def thinking(self):
        self.check()
        if not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('thinking',None))

    def resume_thinking(self):
        self.check()
        if not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('thinking','resume'))

    def thought(self,text):
        # Shown live only. Never buffered for pickup, journaled or replayed.
        self.check()
        if text and not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('thought',text))

    def end_thinking(self):
        if not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('thinking_end',None))

    def progress(self,text):
        self.check()
        # A detached task has no live progress panel. Its public reply,
        # errors, approval previews and pending question remain retrievable.
        if text and not self.output_lost and not self.detached and self.front_card is None and self.shown_tool is None:
            self.events.put(('progress',text))

    def emit(self,text):
        self.check()
        self._put_text(text)

    def _put_text(self,text):
        if text and not self.output_lost:
            pending=self.detached or self.front_card is not None or self.shown_tool is not None
            self.events.put(('buffer' if pending else 'text',text))

    def show_request(self,text):
        """Public text that belongs to the next card and returns with it."""
        self.card_text+=text
        self.emit(text)

    def request(self,title,summary,options,*,questions=None,details='',draft_labels=None):
        self.check()
        # WorkBuddy returns each answer on a line that begins with its question.
        summary=' '.join(summary.splitlines())
        job=self.job
        control=getattr(job,'waiting_on',None)
        if not self.can_ask:
            if control:raise _ToolDenied('桥接未收到客户端提供的交互通道，无法提交审批或回答。')
            self.refused=True
            self.emit('\n当前入口没有提供选择框，未执行操作。\n')
            return None
        self.reply_kind=('answer' if title=='Claude 提问' else 'feedback' if getattr(self,'in_review',False) else '')
        self.reply_key=secrets.token_hex(4) if self.reply_kind and (not questions or len(questions)==1) else ''
        grants=_grant_labels(title,options)
        if questions:
            # WorkBuddy can show the expandable section of a card twice, so
            # the guidance belongs to the card itself.
            if len(questions)==1:
                hint='勾选后一次提交，可补充文字，或发送「/wb 回答 '+self.reply_key+' 文字」替代全部选择。'
            else:
                hint=f'共 {len(questions)} 题，在最后一题一起提交。'
                if any(not q['multiSelect'] for q in questions):hint+='请核对单选默认项。'
                hint+='仅提交已答题，全部跳过将取消回答。'
            questions[0]['question']+='（'+hint+'回答不授权操作。「/wb 答题草稿」可逐题暂存）'
        elif grants:
            summary+=' 在卡内输入完整选项名也会生效。'
            if self.reply_kind=='feedback':summary+=' 如需填写意见，请选择「拒绝并反馈」。'
        elif self.reply_kind:
            summary+=(' 可直接填写答案。' if self.reply_kind=='answer' else ' 可直接填写拒绝意见。')
            summary+=' 或发送「/wb '+('回答' if self.reply_kind=='answer' else '反馈')+' '+self.reply_key+' 文字」。'
        self.card_title=title
        # A late answer must never enter a subsequent card's queue.
        with self.st.io:
            replies=self.wait=queue.Queue()
            issued=_question_card(questions) if questions else card(title,summary,options)
            if details:
                issued=_QuestionCall(issued)
                issued.details=details
            self.draft=(_QuestionDraft(questions,draft_labels)
                        if questions and self.reply_kind=='answer' and control else None)
            self.pending=issued
        if control and not getattr(self,'activity_only',False) and self.waiting():
            label='等待回答' if self.reply_kind=='answer' else '等待审批'
            if self.detached:label+='。请在原任务发送 /wb 接回任务'
            _activity_alert(self,label)
        _live_log(self.bridge,'card',title=title)
        self.asked=time.monotonic()
        self.events.put(('question',issued))
        try:
            # Poll solely for cancellation and CLI lifecycle events. Elapsed
            # time never supplies an answer or terminates the conversation.
            while True:
                self.check()
                if self.output_lost:
                    if control:raise _ToolDenied('客户端连接已关闭，无法核实卡片选择。')
                    raise Blocked('客户端连接已关闭。')
                if control:
                    with job.guard:
                        if control in job.withdrawn:raise _ControlEnded()
                    if isinstance(job,Native):job._make_room_for_control()
                try:choice=replies.get(timeout=.15)
                except queue.Empty:continue
                self.check()
                # Only a verified skip or the explicit cancel command queues
                # None for a native question. Free text is wrapped in _Answer.
                if isinstance(choice,_ToolDenied):raise choice
                if control and self.reply_kind=='answer' and (choice is None or choice==_NQ_CANCEL):
                    job.cancelled_question=control
                if not control and grants and choice is None:self.emit('\n未收到当前卡片的有效选择，未授权。\n')
                return choice
        finally:
            self.answering,self.asked=self.waited(),None
            self.card_text=''
            with self.st.io:
                if self.wait is replies:
                    self.pending=None
                    self.draft=None

    def defer_card(self):
        # Invalidate the callback. Only an explicit pickup may present this
        # still-live CLI request again, under a new desktop call ID.
        prior=self.pending
        if getattr(self,'draft',None):self.draft.confirm=None
        self.deferred_card=prior
        # WorkBuddy has received the answer in front of it with the card.
        _recover_stream(self,self.card_text,prior)

    def reattach(self,rid,callid):
        """Accept the answer to a card that arrived although its stream broke afterwards."""
        # Called under st.io with a verified callback.
        if (not self.recovering or self.rid!=rid or not self.waiting() or self.pending['id']!=callid
                or getattr(self,'deferred_card',None) is self.pending):return False
        self.events.skip_card(self.pending)
        self.detached=False
        if getattr(self.job,'waiting_on',None):self.shown_tool=self.pending
        return True

    def stale_tool(self):
        return self.shown_tool is not None and (self.shown_tool is not self.pending or not self.waiting())

    def resume_card(self,rid,choice):
        # Called under st.io after the matching card or feedback was checked.
        self.rid=rid
        # A text reply can resume a native request behind an open front
        # card. The old card must not intercept the next tool result.
        self.front_card=self.shown_tool=self.pending=None
        self.draft=None
        self.wait.put(choice)

    def waiting(self):
        if self.pending is None or self.output_lost or self.cancel.is_set() or not self.thread.is_alive():return False
        job=self.job
        if getattr(job,'waiting_on',None):
            with job.guard:return job.waiting_on not in job.withdrawn
        return True


    def approval(self,title,detail,preview=''):
        if self.refused:return False
        if self.in_review:return _tool_approval(self,title,detail,self.always)
        if _real_active(self.st):detail='项目 '+(self.st.origin.name or str(self.st.origin))+' · '+detail
        if self.request(title,detail,[(NO,'不作改动。'),(YES,'只允许本次操作。'+preview)])==YES:return True
        self.refused=True
        self.emit('\n已拒绝，本次操作未获授权。\n')
        return False

    def enter_folder(self):
        """Work in the folder that WorkBuddy selected, as a terminal opened there would."""
        st=self.st
        # A session belongs to its folder. Older tasks can have one elsewhere.
        if not self.desktop_proof or not st.meta or st.origin or st.session or st.pending_fork:return
        root=_real_root(st.meta,self.bridge)
        if not root:raise Blocked('打不开 WorkBuddy 为这个任务选择的文件夹：'+st.meta+'。请确认文件夹还在，或新建任务重新选择。')
        st.origin,st.pin=root,_identity(root)
        self.progress('工作目录 '+str(root)+'\n\n')

    def execute(self):
        st,msg=self.st,self.prompt
        task=self.task_input
        if task:
            # Consume the explicit envelope once. Its body is never a
            # second bridge action, even if it starts with a local keyword.
            self.plain=True
            msg=task.text
            if self.rt_mode and (not self.desktop_proof or self.background_prompt is not None):
                raise Blocked('实时对话和连续插话需要已核实的 WorkBuddy 主聊天框。')
            if self.rt_mode or task.action=='可插话':
                if not self.can_ask:raise Blocked('请在支持选择卡的主聊天框使用插话。')
                msg=_front_prompt(msg)
            return self._native(msg,task.action=='可插话')
        if self.plain:return self._native(msg)
        if msg=='接回后台卡片':return _activity_card(self)
        msg,direct=slash41_route(self,msg)
        if direct is not None:return direct
        if _s41_forward(msg):
            name,args=_cc_native(self,msg)
            if name=='/plan':
                note=_plan_mode(st,True)
                if not args.strip():return note
                # What follows is an ordinary request in that mode.
                self.plain=True
                return self._native(args)
            if name:
                self.enter_folder()
                return {'/rewind':rewind_action,'/resume':resume_action,'/branch':branch_action,'/btw':btw_action}[name](
                    self,args if name=='/btw' else args.strip())
            return self._native(msg)
        if msg in ('开启插话','关闭插话'):
            if msg=='开启插话' and not self.can_ask:return '当前入口不支持插话卡。'
            st.front_auto=msg=='开启插话'
            return ('本会话已开启插话。普通聊天时可在卡片中改要求，或点「继续看回复」。发送「/wb 关闭插话」恢复直接输出。'
                    if st.front_auto else '已关闭插话，普通聊天直接显示回复。')
        if msg==_WB_STATUS:return bridge_status(self)
        if msg=='工具详情':return tool_details(st)
        if msg=='退出计划模式':return _plan_mode(st,False)
        if msg in (_CC_ON,_CC_OFF,_CC_SYNC):return _cc_sync(self,msg)
        if _wb_keyword(msg):return '桥接指令格式不正确。请发送「/wb」查看帮助。'
        return self._native(msg)

    def _native(self,msg,front=False):
        st,b=self.st,self.bridge
        # Never learn of an unverified reset from its result.
        if _cli_head(msg) in _CLI_RESETS and not self.desktop_proof:
            raise Blocked('无法核实本次 WorkBuddy 请求，原会话保留。')
        self.enter_folder()
        if self.realtime:_rt_scope(st,b)
        self.front_enabled=bool((self.realtime or front or getattr(st,'front_auto',False))
            and self.can_ask and not self.detached and self.background_prompt is None
            and (self.realtime or not getattr(self,'front_follow',False)) and not getattr(self,'front_late',False)
            and not _control_prefix(msg) and not self.refused)
        self.job=Native(self,_scope(st,b))
        self.job.run(msg)
        return ''

    def run(self):
        # A turn can span several HTTP responses and several native results.
        # The last response is the only one guaranteed not to carry a card.
        self.pending_tool_failures=[] if self.can_ask else None
        try:
            text=self.execute()
            if text:self.emit(text)
        except Cancelled:
            self.events.put(('stopped','\n当前轮已停止，旧审批失效。'))
        except Blocked as exc:
            self.events.put(('text','\n'+str(exc)))
        except Exception as exc:
            with contextlib.suppress(Exception):
                import traceback
                _live_log(self.bridge,'turn_error',cause=type(exc).__name__,line=traceback.extract_tb(exc.__traceback__)[-1].lineno)
            self.events.put(('text','\n本轮原生调用未完成。请检查本机服务或发送「/wb 桥接状态」。'))
        finally:
            if self.pending_tool_failures or self.carried_failures:
                # A follow-up may still put the preceding answer on a card.
                # Keep only bridge-generated failure rows separate until delivery.
                self.events.put(('failures',self.carried_failures+''.join(self.pending_tool_failures or ())))
                self.carried_failures=''
                self.pending_tool_failures=None
            _retire_session(self.bridge,self.st,only_changed=True)
            self.front_finished.set()
            # The host retains an unread front card and its queued events.
            # A completed CLI needs no waiting worker thread.
            if self.detached or self.rt_mode=='main' or self.stopped_card:_background_end(self)
            self.events.put(('end',None))
            if self.output_lost:
                with self.st.io:
                    self.events.discard()
                    if self.st.current is self:self.st.current=None
# END shared/turn.py


# BEGIN shared/followup.py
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
# END shared/followup.py



_DEFAULT_MODEL='qwen2.5:14b'

# BEGIN shared/stopping.py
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
# END shared/stopping.py

# BEGIN shared/tasks.py
class _TaskHost:
    def __init__(self,temp,claude,port,project=None,model=_DEFAULT_MODEL):
        self.temp=str(Path(temp).resolve())
        self.claude,self.port,self.model=claude,port,model
        self.project=Path(project).resolve(strict=True) if project is not None else None
        if self.project is not None and (not self.project.is_dir() or self.project in [Path('/'),ROOT]):
            raise Blocked('请指定单独的项目目录。')
        self.states={}
        self.idle_queries=OrderedDict()
        self.live_sessions={}
        self.activity_notify=None
        self.guard=threading.Lock()
        self.writes=threading.Lock()
        self.cc_lock=threading.Lock()
        self.cc_thread=None
        self.cc_cancel=threading.Event()
        self.cc_rows={}  # What Claude Code declared last.
        self.cc_shown=None  # What the menu files contain.
        self.cc_notice=''
        self.closed=False

    def _task_state(self,sid,role,meta,out):
        # Called under guard. A new lookup pins its state before the caller
        # releases the lock. Overlapping requests never enter the idle cache.
        fresh=sid not in self.states
        if fresh:
            if role!='user':raise Blocked('未知会话，未执行。')
            state=self.store.state(self,sid,meta) if getattr(self,'store',None) else State(self,meta)
            self.states[sid]=state
            _live_log(self,'binding',mapped=bool(state.origin),metadata=bool(meta),resumed=bool(state.session),sid=digest(sid)[:8])
        state=self.states[sid]
        eligible=fresh or self.idle_queries.pop(sid,None) is state
        state.query_token=(sid,out.mid) if eligible and isinstance(out,Output) and isinstance(state.seen,_Consumed) else None
        return state

    def _query_flushed(self,state,mid):
        # Only fully delivered diagnostics with a durable ledger can be
        # evicted. Never retire a CLI or forget an in-memory replay key.
        with self.guard:
            token=getattr(state,'query_token',None)
            if not token or token[1]!=mid:return
            sid=token[0]
            inbox,index=_inbox(self,state)
            if (self.states.get(sid) is not state or state.current or state.session
                    or state.next_mode or state in self.live_sessions or index in inbox
                    or state.receipt or state.activity.rows or state.lock.locked()):return
            self.idle_queries[sid]=state
            if len(self.idle_queries)>64:
                key,old=self.idle_queries.popitem(last=False)
                if self.states.get(key) is old:del self.states[key]

    def close(self):
        with self.guard:
            self.closed=True
            active=[s.current for s in self.states.values() if s.current]
        for t in active:t.cancel.set()
        close_live_sessions(self)
        with self.cc_lock:
            self.cc_cancel.set()
            worker=self.cc_thread
        if worker and worker.is_alive():worker.join(7)
        for t in active:
            if t.thread.is_alive():t.thread.join(6)

    def _adopt_store(self):
        store=getattr(self,'store',None)
        if store is None or type(store) is AcceptanceStore:return
        # After an update without a restart. Each task keeps its folder and session.
        if (type(store).__name__!='AcceptanceStore' or getattr(store,'fd',None) is None
                or store.root!=Path(self.temp) or store.project!=self.project):
            raise Blocked('会话保存格式不兼容，无法恢复。')
        for state in self.states.values():
            if (type(state).__name__!='State' or type(state.seen).__name__!='_Consumed'
                    or state.seen.store is not store or state.seen.state is not state
                    or not hasattr(state.seen,'tail') or not hasattr(state,'next_mode')):
                raise Blocked('会话保存格式不兼容，无法恢复。')

        for state in self.states.values():
            state.pending_fork=_pending_fork(vars(state))
            state.__class__=State
            state.seen.__class__=_Consumed
        store.__class__=AcceptanceStore

    def stop_message(self,sid,rid,out,st,mid=''):
        # Keep the interrupt target stable while checking the desktop signature.
        t=st.current
        if (mid or getattr(st,'desktop_bound',False) or t and t.desktop_proof or _real_active(st)) and not _real_desktop(sid,rid,st.meta,out,self):
            raise Blocked('未验证本轮停止请求。')
        key=(rid,'user',mid)
        with st.io:
            if key in st.seen:return '停止请求已处理。'
            _claim_input(st,key)
            if not t or not t.stop_on_request():return '没有可中断的当前任务。'
        return '已向当前 Claude Code 会话请求中断。'

    def interrupt(self,sid,rid,out):
        with self.guard:
            st=self.states.get(sid)
            t=st.current if st else None
        if not t or (rid and t.rid!=rid) or not t.thread.is_alive():return False
        if t.desktop_proof and not _real_desktop(sid,t.rid,st.meta,out,self):return False
        with st.io:
            return (not rid or t.rid==rid) and t.stop_on_request()
# END shared/tasks.py


def bridge_id(value):
    return value==LABEL

def model_hint():
    return ('模型不匹配。请在 WorkBuddy 自定义 API 中把模型 ID（模型名）填为 `'+LABEL+
            '`，保存后新建任务，选中它并发送「/wb 桥接状态」。只改显示名不会生效。')

# BEGIN shared/dispatch.py
class One(_TaskHost):
    """Route one desktop message. Only the native event stream ends a normal turn."""

    def dispatch(self,headers,body,out=None):
        if not isinstance(body,dict) or not bridge_id(body.get('model')):raise Blocked(model_hint())
        raw=body.get('messages')
        if not isinstance(raw,list) or not raw or not all(isinstance(x,dict) for x in raw):raise Blocked('无有效消息')
        h={k.lower():v for k,v in headers.items()}
        if h.get('x-agent-type','main').lower()!='main' or 'x-conversation-id' not in h:
            return '本地 Claude Code 已就绪。请在主聊天框新建任务。',None
        sid=_header(headers,'x-conversation-id')
        rid=_header(headers,'x-conversation-request-id')
        last=raw[-1]
        role=last.get('role')
        if role not in ('user','tool'):raise Blocked('不支持的消息类型')
        meta=project_meta(body)
        if _WIN_ORIGIN and isinstance(out,Output):
            _,meta,_=_windows_request(sid,rid,meta,out,self)

        with self.guard:
            if self.closed:raise Blocked('入口已关闭')
            self._adopt_store()
            # A task keeps the folder it started with, also when it had none.
            if sid not in self.states and getattr(self,'live',False) and getattr(self,'store',None) and meta:
                if self.store.chat_bound(sid,self.model):meta=None
            if sid in self.states and self.states[sid].meta is None and getattr(self,'live',False):
                meta=None
            state=self._task_state(sid,role,meta,out)

        if role=='user' and state.meta==meta:
            mid=_message_id(headers)
            prompt=route(body,headers)[2]
            special=_bridge_command(prompt)
            action=re.split(r'[:：\s]',special,maxsplit=1)[0]
            if action in _QUEUE_COMMANDS:
                return _manage_queue(self,sid,rid,out,state,special,mid),None
            if special=='后台通知':return _activity_read(self,sid,rid,out,state,mid),None
            if special=='并行任务':
                return _parallel_query(self,state,sid,rid,out,mid),None
            if special=='消息状态':return _delivery_status(self,sid,rid,state,out,mid),None
            if special=='任务进度':
                return _task_progress(self,sid,rid,out,state,mid),None
            aside=_BTW.fullmatch(special)
            if aside and state.current and state.current.thread.is_alive():
                return _btw_beside(self,sid,rid,out,state,aside[1] or '',mid),None
            add=_ADD.fullmatch(special)
            delayed=bool(add and state.current is None and getattr(state,'_late39',None))
            if add and not delayed:return _enqueue(self,sid,rid,out,state,add[1],
                                   not special.startswith('即时追加'),mid),None
            if special=='停止任务':
                return self.stop_message(sid,rid,out,state,mid),None

        if not state.lock.acquire(blocking=False):raise Blocked('同一会话仍在处理上一轮，请稍等。')
        try:
            if self.closed or getattr(self,'restart',None):raise Blocked('入口正在重启，请稍后重试。')
            proof=self._verify_origin(state,sid,rid,meta,role,last,out)
            callid=last.get('tool_call_id','') if role=='tool' else ''
            if not isinstance(callid,str) or len(callid)>160:raise Blocked('调用编号无效')
            key=(rid,role,callid)
            if role=='user':
                if getattr(self,'live',False) and '<image_local_path>' in prompt:
                    _live_log(self,'image_transport',caption=bool(prompt.split('</image_local_path>')[-1].strip()))
                if not prompt or '\x00' in prompt:raise Blocked('请检查输入内容。')
                task=_task_input(special)
                mark=digest(prompt)
            else:
                mark=_callback_mark(raw[-2:])
            can_ask=any(isinstance(t,dict) and isinstance(t.get('function'),dict)
                        and t['function'].get('name')=='AskUserQuestion' for t in body.get('tools') or [])
            if role=='user':
                # WorkBuddy can reuse a request ID across distinct submissions.
                # No user or assistant history participates in routing or replay.
                if not proof:mid=''
                key=(rid,role,mid)
                if add:
                    if not _late_addition(self,state,proof,can_ask,add[1],sequential=special.startswith('追加指令')):
                        return _enqueue(self,sid,rid,out,state,add[1],not special.startswith('即时追加'),mid),None
                    prompt=add[1]
                    special=''
                    task=None
            reading=role=='user' and (special in _RT_VIEW or special==_FRONT_STOP)
            with state.io:
                # The dispatch lock ends before the HTTP writer flushes. Don't
                # let a second reader or a realtime follow-up take its reply.
                if reading and (getattr(state,'pickup_writer',None) or getattr(state,'reply_writers',None)):
                    raise Blocked('上一条回复正在写出，请稍后重试。')
            if key in state.done:
                answer=self._cached(state,key,mark,proof)
                # A hot reload may retain a previous reply cache. Only a
                # pending card is replayable; text must still be unread.
                if not reading or answer[1]:return answer
            if key in state.seen or key in state.done:
                # The client repeats a request whose reply stream broke. It
                # continues with that reply. Nothing is submitted again.
                if proof:
                    with state.io:
                        retry=_retry_pickup(self,state,key,mark,out,special if role=='user' else '')
                        if retry is not None:return retry
                        turn=state.current
                        again=(turn and turn.detached and turn.recovering and (can_ask or not turn.can_ask)
                               and getattr(turn,'pickup_request',None)==(key,mark))
                        if again:turn.rid,turn.detached=rid,False
                    if again:return self._read_reply(state,turn,key,mark,'',out,reading)
                raise Blocked('操作已处理或已取消，请勿重复提交。')
            turn=state.current
            lead=''
            resume=False
            if role=='user' and action in _DRAFT_COMMANDS:
                answer=_draft_action(self,state,turn,proof,can_ask,key,special)
                if answer is not None:return answer,None
                resume=True
            if role=='user' and turn and not resume:
                with state.io:
                    if turn.cancel.is_set():turn.shown_tool=None
                    front_pickup=not turn.detached and special==_PICKUP and _front_current(turn,turn.front_card)
                    if front_pickup or turn.stale_tool():
                        if special!=_PICKUP:raise Blocked('上张工具卡已失效。请发送「/wb 接回任务」查看后续回复或审批。')
                        if not can_ask:raise Blocked('请在提供后续审批通道的聊天框接回任务。')
                        if turn.desktop_proof and not proof:raise Blocked('未验证接回请求的来源。')
                        _scope(state,self)
                        _claim_input(state,key)
                        turn.rid=rid
                        turn.front_card=turn.shown_tool=None
                        resume=True
            if role=='user' and not resume and special=='取消当前审批':
                # Consume even a no-op, so a delayed retry cannot cancel a future card.
                _claim_input(state,key)
                with state.io:
                    waiting=turn and turn.waiting()
                    native=waiting and getattr(turn.job,'waiting_on',None)
                    if native and not turn.detached and not can_ask:
                        raise Blocked('当前消息没有提供后续审批通道，未取消。请开启工具调用后重试。')
                    if waiting:_live_log(self,'card_cancelled')
                    if not waiting:
                        answer=('当前没有待处理的审批或选择。',None)
                    elif native:
                        # The native request may be behind a visible front card.
                        # Deny just this request and keep receiving the same CLI.
                        turn.resume_card(turn.rid if turn.detached else rid,None)
                        if turn.detached:
                            answer=('已取消本次操作。发送「/wb 接回任务」查看后续回复。',None)
                        else:
                            resume=True
                    else:
                        turn.cancel.set()
                        answer=('已取消当前审批或选择，未授权该操作。',None)
                if not resume:
                    state.done[key]=(mark,answer)
                    while len(state.done)>32:state.done.popitem(last=False)
                    return answer
            if role=='user' and not resume:
                rt=_rt_claim(self,state,rid,proof,can_ask,prompt,key,mark,out,special)
                if rt is None:pickup=_background_route(self,state,rid,proof,can_ask,special,key,mark,out)
                else:
                    pickup,lead=rt
                    if pickup is None:return lead
                if type(pickup) is tuple:return pickup
                with state.io:
                    note=None if pickup else _note_for(turn,special)
                    if note:
                        if not can_ask:raise Blocked('当前消息没有提供后续审批通道。')
                        if turn.stale_tool():
                            raise Blocked('原卡片已失效，请先接回任务。')
                        _claim_input(state,key)
                        turn.resume_card(rid,note)
                if pickup:turn=pickup
                elif not note:
                    if turn:
                        if turn.shown_tool is not None:raise Blocked('请先处理当前卡片或发送「/wb 接回任务」。')
                        if getattr(turn,'front_card',None) and _front_current(turn,turn.front_card):
                            raise Blocked('请先处理前台插话卡或发送「/wb 接回任务」。')
                        if turn.waiting():raise Blocked('请先处理当前审批或选择框，也可发送「/wb 停止任务」。')
                        # A second request is not an interrupt. Only wait for
                        # cleanup if an explicit stop was already requested.
                        if turn.thread.is_alive() and not turn.cancel.is_set():
                            raise Blocked('上一轮仍在运行，本条未发送。可等待完成，用「/wb 追加指令 新要求」排队，或用「/wb 停止任务」中断。')
                        turn.thread.join(6)
                        if turn.thread.is_alive():raise Blocked('正在结束前一轮，请稍候。')
                    if special!=_WB_STATUS:
                        state._late39=None
                    turn=Turn(self,state,rid,special or prompt,can_ask,plain=not special,task=task)
                    turn.accepts_addition=not special
                    if _WIN_ORIGIN:_project_notice(turn,state,meta,special,out)
                    if add:turn.front_late=True
                    turn.desktop_proof=proof
                    bg=task and task.action=='后台任务'
                    if bg:
                        if not task.text:return '请发送「/wb 后台任务 具体需求」。',None
                        _background_begin(turn,task.text)
                    state.current=turn
                    _claim_input(state,key)
                    if not turn.diagnostic:
                        with state.io:
                            for writer in getattr(state,'reply_writers',()):writer.superseded=True
                    turn.thread.start()
                    if proof and not turn.diagnostic:_watch_client_stop(turn,sid)
                    if bg:return _BG_NOTICE,None
            elif role=='tool' and getattr(turn,'front_card',None) and not turn.detached:
                if turn.rid!=rid or turn.front_card['id']!=callid:
                    raise Blocked('插话卡与当前会话或轮次不匹配，未执行。')
                state.seen.add(key)
                try:turn,lead=_front_reply(turn,body,proof,out)
                except BaseException:
                    _recover_stream(turn,'')
                    raise
            elif role=='tool':
                lead=self._tool_callback(state,turn,rid,callid,key,body,can_ask)
            return self._read_reply(state,turn,key,mark,lead,out,reading)
        finally:state.lock.release()

    def _verify_origin(self,state,sid,rid,meta,role,last,out):
        proof=_real_desktop(sid,rid,meta,out,self) if meta or (_WIN_ORIGIN and isinstance(out,Output)) else False
        # A failed Windows attestation can clear metadata. A chat-only
        # desktop card still belongs to its original client, even without
        # a project. Text controls may not bypass the callback check.
        protected=getattr(state,'desktop_bound',False) or getattr(state.current,'desktop_proof',False)
        if (role=='tool' and protected and state.meta!=meta) or (not proof and (_real_active(state) or protected)):
            # A lost callback signature cannot approve, deny, or
            # interrupt. Retire that card and require a verified pickup.
            with state.io:
                t=state.current
                if (role=='tool' and t and t.desktop_proof and t.rid==rid
                        and not t.detached and t.waiting()
                        and t.pending['id']==last.get('tool_call_id')):
                    t.defer_card()
            _live_log(self,'real_proof_missing',stage=role)
            raise Blocked('未核实本次 WorkBuddy 请求来源，本次请求未转发。如有待处理的审批，请在原任务发送「/wb 接回任务」。')
        if state.meta!=meta:raise Blocked('会话项目已改变，请新建任务。')
        if role=='user' and meta and not proof:
            _live_log(self,'real_candidate',verified=False,sid=digest(sid)[:8])
        if proof:state.desktop_bound=True
        return proof

    def _cached(self,state,key,mark,proof):
        role=key[1]
        old,answer=state.done[key]
        if old!=mark:
            _live_log(self,'request_conflict',role=role,verified=bool(proof))
            if role=='tool':raise Blocked('这张卡已处理，新的选择未提交。')
            raise Blocked('请求编号与已处理的消息不一致。本条未转发，请在原任务重新发送。')
        if answer[1] and not _front_current(state.current,answer[1]) and (not state.current or getattr(state.current,'deferred_card',None) is answer[1] or state.current.pending!=answer[1] or not state.current.waiting()):
            raise Blocked('这张卡已使用或已失效。')
        return answer

    def _tool_callback(self,state,turn,rid,callid,key,body,can_ask):
        lead=''
        with state.io:
            if getattr(turn,'detached',False) and not turn.reattach(rid,callid):
                raise Blocked('请先发送「/wb 接回任务」，再处理审批。')
            shown=getattr(turn,'shown_tool',None)
            expected=shown or getattr(turn,'pending',None)
            if not expected or turn.rid!=rid or expected['id']!=callid:
                raise Blocked('审批与当前会话或轮次不匹配，未执行。')
            # A result or withdrawal can arrive independently of st.io.
            # Use one snapshot here; _claim_response rechecks before send.
            waiting=turn.waiting()
            if shown is not None and (shown is not turn.pending or not waiting):
                # The CLI moved on while WorkBuddy displayed this card.
                # Ignore its selection and return the next card or result.
                _scope(state,self)
                state.seen.add(key)
                turn.shown_tool=None
            elif not waiting:
                raise Blocked('审批已取消或请求已结束，未执行。')
            else:
                selected,cancelled,partial=_card_reply(turn,body)
                _log_card_return(self,turn,selected)
                try:state.seen.add(key)
                except (Blocked,OSError,ValueError):
                    if not turn.desktop_proof:raise
                    turn.defer_card()
                    raise Blocked('审批回执未能保存，未转交。请恢复存储后发送「/wb 接回任务」。') from None
                if (selected is None and getattr(turn.job,'waiting_on',None)
                        and not cancelled):
                    if getattr(turn,'draft',None):turn.draft.preserve(partial)
                    if turn.desktop_proof:
                        turn.defer_card()
                        raise Blocked('无法核实卡片回复，未授权或提交答案。请在原任务发送「/wb 接回任务」。')
                    turn.resume_card(rid,_ToolDenied('无法核实卡片回复，未授权或提交答案。'))
                else:turn.resume_card(rid,selected)
        return lead

    def _read_reply(self,state,turn,key,mark,lead,out,reading):
        turn.pickup_request=(key,mark)
        parts=[lead] if lead else []
        try:
            if lead and out:out.emit(lead)
            while True:
                if out:out.check()
                try:kind,value=turn.events.get(timeout=.12)
                except queue.Empty:continue
                if kind=='thinking':
                    if isinstance(out,Output):
                        if value=='resume':out.resume_thinking()
                        else:out.thinking()
                    continue
                if kind=='thought':
                    if isinstance(out,Output):out.thought(value)
                    continue
                if kind=='thinking_end':
                    if isinstance(out,Output):out.end_thinking()
                    continue
                if kind=='progress':
                    if isinstance(out,Output):out.progress(value)
                    continue
                if kind=='text':
                    parts.append(value)
                    if out:out.emit(value)
                else:
                    if kind=='end':
                        state.current=None
                        # A reasoning-only stream looks empty to WorkBuddy.
                        # Use the verified native receipt for tool-only turns.
                        if (turn.job and getattr(turn.job,'native_result_received',False)
                                and not any(part.strip() for part in parts)
                                and state.receipt and state.receipt.get('ok')):
                            summary=_receipt_text(state.receipt)
                            parts.append(summary)
                            # Recovery restores parts even if this write fails.
                            if out:out.emit(summary)
                    elif kind=='realtime':
                        with state.io:
                            if (turn.front_finished.is_set() or turn.cancel.is_set()
                                    or turn.pending or turn.job.ev.uses or turn.job.seen):continue
                            turn.detached=True
                        if out:out.emit(_RT_NOTICE)
                        parts.append(_RT_NOTICE)
                        _live_log(self,'realtime_open',task=turn.job.label)
                    elif kind=='front':
                        with state.io:
                            if not _front_current(turn,value):continue
                            if turn.pending or turn.job.ev.uses or turn.job.seen:
                                turn.front_card=None
                                continue
                            turn.shown_front=True
                    elif kind=='question':
                        with state.io:
                            if turn.pending is not value or not turn.waiting():continue
                            if getattr(turn,'deferred_card',None) is value:
                                turn.deferred_card=None
                                turn.pending=value=copy(value)
                                value['id']='call_'+secrets.token_hex(12)
                            if getattr(turn.job,'waiting_on',None):turn.shown_tool=value
                    answer=(''.join(parts),value if kind in ('question','front') else None)
                    break
        except BaseException:
            _recover_stream(turn,''.join(parts))
            raise
        if getattr(self,'store',None):
            try:self.store.save(state)
            except (Blocked,OSError,ValueError):
                # Never replace an already received result with a local
                # persistence error or retire an undelivered tool card.
                if kind=='end' and getattr(turn.job,'native_result_received',False):
                    if not getattr(turn.job,'_session_save_warned',False):
                        warning='\n\n桥接未能保存本轮状态，重启前请核对会话记录。'
                        answer=(answer[0]+warning,None)
                        if out:
                            try:out.emit(warning)
                            except (Cancelled,OSError):
                                _recover_stream(turn,answer[0])
                                raise
                else:
                    if kind in ('question','front'):_recover_stream(turn,answer[0],answer[1])
                    error='桥接未能保存本次状态。请检查本机存储。'
                    if turn.desktop_proof and kind in ('question','front','realtime'):
                        error+='恢复后请在原任务发送「/wb 接回任务」。'
                    # The HTTP handler only sends the full answer on an empty stream.
                    if isinstance(out,Output) and out.parts:out.emit('\n\n'+error)
                    raise Blocked(error) from None
        # The writer owns the answer until its flush succeeds or it is
        # transferred to pickup. A retry must never race that writer.
        state.done[key]=(mark,answer if kind!='end' or turn.diagnostic else ('',None))
        _delivery_ack(out,getattr(turn,'journal',None) if kind=='end' else None,turn.prior_journals)
        if not isinstance(out,Output):turn.prior_journals=()
        if isinstance(out,Output) and kind in ('end','question','front'):
            if kind=='end' and reading:out.begin_pickup(state)
            if kind=='end' and not turn.diagnostic:out.begin_reply(turn)
            out.delivery=(turn,key,answer)
        if kind=='end' and state.current is None:
            _late_remember(self,state,turn)
        while len(state.done)>32:state.done.popitem(last=False)
        return answer
# END shared/dispatch.py

# BEGIN shared/http.py
def _chat_body(raw):
    # Object-valued arguments arrive inside the HTTP JSON. Check them before
    # the normal decoder can discard duplicate answers or routing fields.
    invalid=object()
    ambiguous=False
    def unique(items):
        nonlocal ambiguous
        obj=dict(items)
        if len(obj)==len(items):return obj
        ambiguous=True
        return invalid
    def tainted(value):
        if type(value) is dict:return any(map(tainted,value.values()))
        if type(value) is list:return any(map(tainted,value))
        return value is invalid
    try:
        body=json.loads(raw,object_pairs_hook=unique)
        if not ambiguous:return body
        # An invalid argument object spoils only its own card. WorkBuddy
        # may resend old cards alongside a fresh choice or the next turn.
        rows=body.get('messages') if type(body) is dict else None
        if type(rows) is not list:raise ValueError
        for row in rows:
            if type(row) is not dict or row.get('role')!='assistant':continue
            calls=row.get('tool_calls')
            if type(calls) is not list:continue
            for call in calls:
                fn=call.get('function') if type(call) is dict else None
                if type(fn) is dict and fn.get('name')=='AskUserQuestion' and tainted(fn.get('arguments')):
                    fn['arguments']=None
        # A duplicate outside the arguments could change which request is routed.
        if tainted(body):raise ValueError
        return body
    except RecursionError:raise ValueError from None


class API(BaseHTTPRequestHandler):
    def log_message(self,*args):pass

    def allowed(self):
        if (self.client_address[0]!=HOST or self.headers.get_all('Host')!=[f'{HOST}:{PORT}'] or
            'Origin' in self.headers or 'Sec-Fetch-Site' in self.headers or 'Transfer-Encoding' in self.headers):
            return False
        auth=self.headers.get_all('Authorization',[])
        return len(auth)==1 and secrets.compare_digest(auth[0].encode(),b'Bearer '+self.server.key.encode())

    def output(self,status,data,mime='application/json'):
        if not isinstance(data,bytes):data=json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type',mime+'; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Connection','close')
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def do_GET(self):
        if not self.allowed():return self.output(403,{})
        if self.path!='/v1/models':return self.output(404,{})
        self.output(200,dict(object='list',data=[dict(id=LABEL,object='model',owned_by='local')]))

    def control(self):
        try:
            if len(self.headers.get_all('Content-Length',[]))!=1:raise ValueError
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=65536:raise ValueError
            data=json.loads(self.rfile.read(n),object_pairs_hook=_unique_pairs)
            if not isinstance(data,dict):raise ValueError
            request=data.get('request',{})
            if type(request) is not dict:raise ValueError
            actions=[data[key] for key in ('action','type') if key in data]
            if 'subtype' in request:actions.append(request['subtype'])
            stops=('cancel','abort','stop','interrupt')
            if not any(a in stops for a in actions):return self.output(200,{'interrupted':False})
            # Extra action fields may invalidate a stop, never initiate it.
            if any(obj[k] not in stops for obj in (data,request)
                   for k in ('action','type','subtype') if k in obj):raise ValueError
            if self.headers.get('X-Agent-Type','main').lower()!='main':
                return self.output(200,{'interrupted':False})
            sid=_header(self.headers,'x-conversation-id')
            rid=_header(self.headers,'x-conversation-request-id')
            ok=self.server.one.interrupt(sid,rid,Output(self,False))
            return self.output(200,{'interrupted':ok})
        except (AttributeError,TypeError,ValueError,RecursionError):return self.output(400,{})


    def signal_request(self,kind):
        notify=getattr(self.server,'on_request',None)
        if notify:notify(kind)

    def do_POST(self):
        out=None
        complete=False
        try:
            if not self.allowed():return self.output(403,{})
            if any(len(self.headers.get_all(k,[]))>1 for k in (
                    'X-Agent-Type','X-Conversation-ID','X-Conversation-Request-ID','X-Conversation-Message-ID')):
                return self.output(400,{})

            if self.path=='/v1/chat/completions/control':
                return self.control()

            if self.path!='/v1/chat/completions':
                self.signal_request('path')
                return self.output(404,{})
            if self.headers.get_content_type()!='application/json' or len(self.headers.get_all('Content-Length',[]))!=1:
                return self.output(400,{})
            n=int(self.headers['Content-Length'])
            # WorkBuddy repeats the whole conversation in every request.
            if not 0<n<=256*1024*1024:return self.output(413,{})
            body=_chat_body(self.rfile.read(n))
            if not isinstance(body,dict):return self.output(400,{})

            if _WIN_ORIGIN:
                # A connection check has no conversation ID. Reject a bad model
                # there so the client cannot mistake an HTTP 200 for success.
                main='X-Conversation-ID' in self.headers and self.headers.get('X-Agent-Type','main').lower()=='main'
                name=bridge_id(body.get('model'))
                if not name:
                    self.signal_request('mismatch' if main else 'probe_mismatch')
                    if not main:
                        return self.output(400,{'error':{'message':model_hint(),'type':'invalid_request_error','param':'model'}})
                else:
                    self.signal_request('chat' if main else 'probe')
            out=Output(self,body.get('stream') is True)
            out.start()
            try:answer,question=self.server.one.dispatch(self.headers,body,out)
            except (Blocked,ValueError) as e:answer,question=str(e),None
            except (KeyError,TypeError,AttributeError,IndexError):answer,question='请求格式不匹配，未执行。',None
            if not out.live:
                mime,data=response(answer,question,False)
                self.output(200,data,mime)
                complete=True
                return
            if not out.parts and answer:out.emit(answer)
            if question:
                out.role()
                out.progress(getattr(question,'details',''))
                out.frame(dict(tool_calls=[dict(question,index=0)]))
            out.frame({},'tool_calls' if question else 'stop')
            out.send(b'data: [DONE]\n\n')
            complete=True
        except (Cancelled,OSError):
            pass
        except (ValueError,TypeError):
            if not out or not out.started:self.output(400,{})
        finally:
            if out:
                if complete:out.delivered()
                else:out.delivery_failed()
# END shared/http.py


def check_local(claude,model):
    with tempfile.TemporaryDirectory(prefix='wb-native-check-') as td:
        b=One(td,claude,1,model=model)
        try:
            incoming={'model':LABEL,'messages':[dict(role='user',content='/context')]}
            headers={'X-Conversation-ID':'offline-check','X-Conversation-Request-ID':'q1'}
            result,ask=b.dispatch(headers,incoming)
            if ask or model not in result:raise Blocked('本机 /context 未通过。'+result[:200])
            s=b.states['offline-check']
            if 'AskUserQuestion' not in s.inventory['tools']:raise Blocked('未注册原生提问。')
            print('离线自检通过。本机 Claude Code 已核对权限、提问和 /context。')
        finally:b.close()

if __name__=='__main__':
    os.execv(sys.executable,[sys.executable,str(Path(__file__).with_name('workbuddy-18468.command')),*sys.argv[1:]])
