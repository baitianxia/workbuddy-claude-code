#!/usr/bin/env python3
"""One WorkBuddy-facing localhost listener. Reload only its adjacent private bridge."""
import winfs
import contextlib, hashlib, http.server, os, re, threading, time, types
from pathlib import Path

HOST='127.0.0.1'
PORT=18468
LABEL='claude-code'
ENGINE=Path(__file__).resolve().with_name('engine.py')
QUIET=.85

def log(*args):
    print(time.strftime('%H:%M:%S'),*args,flush=True)

def source(path):
    p=Path(path).absolute()
    winfs.secure(p.parent, directory=True, private=True)
    blob=winfs.read(p,2_000_000)
    if not blob:raise ValueError('空引擎。')
    return hashlib.sha256(blob).hexdigest(),blob

def engine(path,rev,blob):
    # Only this file, never a path or payload received in a request.
    mod=types.ModuleType('workbuddy_live_'+rev[:12])
    mod.__file__=str(path)
    exec(compile(blob,str(path),'exec',dont_inherit=True),mod.__dict__)
    if (mod.PORT,mod.HOST,mod.LABEL,mod.KEY)!=(PORT,HOST,LABEL,'wb-local'):
        raise ValueError('入口配置不兼容')
    if not issubclass(mod.API,http.server.BaseHTTPRequestHandler):raise TypeError('HTTP 协议不符')
    if not re.fullmatch('[A-Za-z0-9_.-]{1,32}',mod.VERSION):raise ValueError('版本字段不合法')
    # The launcher keeps its own task records across a reload. An engine that
    # needs a newer launcher changes a name here, so an older one refuses it.
    for name in ('One','AcceptanceStore','live_tree','State','Native','API','Output','route','chosen','bridge_status'):
        if not callable(getattr(mod,name)):raise ValueError('缺少必要的桥接接口')
    # Verify the wire format, including the ability to produce a question card.
    q=mod.card('检查','如何操作？',[('继续','仅检查'),('取消','不作改动')])
    mime,body=mod.response('检查',q,True)
    if mime!='text/event-stream' or b'AskUserQuestion' not in body or b'[DONE]' not in body:
        raise ValueError('卡片协议不可用')
    return mod

class Manager:
    def __init__(self,engine_path,home,project,claude,port,model,*,acceptance=True):
        self.path=Path(engine_path).absolute()
        self.home=Path(home).resolve()
        self.claude,self.port,self.model=claude,port,model
        self.acceptance=acceptance
        self.mutex=threading.RLock()
        self.active=0
        self.generation=1
        self.pending=None
        self.rejected=None
        self.closed=False
        self.rev,blob=source(self.path)
        self.current=engine(self.path,self.rev,blob)
        # The startup directory and the live handler must come from the same checked bytes.
        if project is None:project=self.current._setup_live(self.home)
        self.project=Path(project).resolve(strict=True)
        self.store=None
        if self.acceptance:
            self.store=self.current.AcceptanceStore(self.home/'state',project=self.project)
            self.store.__enter__()
        try:self.one=self.build(self.current)
        except BaseException:
            if self.store:self.store.__exit__(None,None,None)
            raise
        self.event('worker_ready')

    def event(self,kind,**kw):
        try:self.current.trace(self.one.temp,kind,pid=os.getpid(),version=self.current.VERSION,
             revision=self.rev[:12],generation=self.generation,model=self.model,**kw)
        except Exception:log('无法写入状态日志。')

    def build(self,module):
        if self.acceptance:module.live_tree(self.project)
        b=module.One(self.store.root if self.store else self.home,self.claude,self.port,self.project,self.model)
        b.faults=set()
        b.live=self.acceptance
        b.restart=None
        if self.store:b.store=self.store
        if not callable(b.dispatch) or not callable(b.close):raise TypeError('不兼容的桥接接口')
        return b

    def busy(self):
        if self.active:return True
        catalog=getattr(self.one,'cc_thread',None)
        if catalog is not None and catalog.is_alive():return True
        with self.one.guard:
            # A native request can arrive after the foreground result. A
            # hot reload must not close its only live response channel.
            for channel in getattr(self.one,'live_sessions',{}).values():
                if getattr(channel,'background_controls',None):return True
            for state in self.one.states.values():
                if state.lock.locked():return True
                t=state.current
                if t and t.thread.is_alive():return True
                # Completed front-card output still belongs to this engine.
                if getattr(t,'front_card',None) is not None and not t.cancel.is_set():return True
            return False

    @contextlib.contextmanager
    def serving(self):
        with self.mutex:
            if self.closed or self.one.closed:raise RuntimeError('服务正在关闭')
            self.active+=1
            pinned=(self.current,self.one)
        try:yield pinned
        finally:
            with self.mutex:self.active-=1

    def usable(self,state):
        """Whether the running engine itself can still open this task's folder."""
        try:self.current._scope(state,self.one)
        except Exception:return False
        return True

    def reject(self,rev,error):
        self.pending=None
        if rev!=self.rejected:
            self.rejected=rev
            log('更新未通过检查，继续运行原版。',type(error).__name__)
            self.event('reload_rejected',reason=type(error).__name__)

    def scan(self):
        with self.mutex:
            if self.closed or self.one.closed or self.one.restart:return False
            try:rev,blob=source(self.path)
            except (OSError,ValueError) as exc:
                self.reject('unreadable',exc)
                return False
            if rev==self.rev:
                self.pending=self.rejected=None
                return False
            if rev==self.rejected:return False
            now=time.monotonic()
            if self.pending is None or self.pending[0]!=rev:
                self.pending=(rev,now)
                self.rejected=None
                self.event('reload_pending',next_revision=rev[:12])
                return False
            if now-self.pending[1]<QUIET or self.busy():return False
            old=self.one
            # A withdrawn tool card may still own a completed CLI
            # reply. It is in the turn's queue until pickup, not in done.
            if any(getattr(s.current,'shown_tool',None) is not None and not s.current.cancel.is_set()
                   for s in old.states.values()):return False
            try:
                mod=engine(self.path,rev,blob)
                fresh=self.build(mod)
                fresh.activity_notify=getattr(old,'activity_notify',None)
                # Restore bindings and completed replies, never a pending permission.
                for sid,s in old.states.items():
                    if self.store:
                        self.store.save(s)
                        try:new=self.store.state(fresh,sid,s.meta)
                        except Exception:
                            # A deleted project folder says nothing about the new
                            # engine. The saved record stays for that task's next use.
                            if self.usable(s):raise
                            self.event('reload_task_skipped')
                            continue
                    else:
                        new=mod.State.__new__(mod.State)
                        new.__dict__.update(s.__dict__)
                        new.current=None
                    new.done=s.done.copy()
                    if hasattr(s,'activity'):new.activity=s.activity
                    fresh.states[sid]=new
                fresh.faults=set(old.faults)
                if source(self.path)[0]!=rev:raise ValueError('文件在检查期间变化')
            except (Exception,SystemExit) as error:
                self.reject(rev,error)
                return False
            self.current,self.one,self.rev=mod,fresh,rev
            self.pending=self.rejected=None
            self.generation+=1
            with contextlib.suppress(Exception):old.close()
            self.event('reloaded')
            log('已自动重载',mod.VERSION,rev[:12],'端口不变',PORT)
            return True

    def close(self):
        with self.mutex:
            if self.closed:return
            self.closed=True
            try:self.one.close()
            finally:
                if self.store:self.store.__exit__(None,None,None)

class Listener(http.server.ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,listener,mgr,key,on_request=None):
        super().__init__((HOST,PORT),http.server.BaseHTTPRequestHandler,bind_and_activate=False)
        self.socket.close()
        self.socket=listener
        self.manager=mgr
        self.key=key
        self.on_request=on_request
        self.timeout=.40
    def get_request(self):
        sock,addr=self.socket.accept()
        sock.settimeout(25)
        return sock,addr
    def finish_request(self,request,address):
        with self.manager.serving() as (mod,one):
            # Each request sees one consistent pair of handler and engine.
            view=types.SimpleNamespace(one=one,key=self.key,server_address=(HOST,PORT),on_request=self.on_request)
            mod.API(request,address,view)
    def handle_error(self,request,address):
        log('本机请求已中断。')

