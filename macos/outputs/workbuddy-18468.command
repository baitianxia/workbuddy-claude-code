#!/usr/bin/env python3
"""One WorkBuddy-facing localhost listener. Reload only its adjacent private bridge."""
import argparse, contextlib, hashlib, http.server, multiprocessing, os, re, signal
import socket, stat, sys, tempfile, threading, time, types
from pathlib import Path

HOST='127.0.0.1'
PORT=18468
LABEL='claude-code'
ENGINE=Path(__file__).resolve().with_name('workbuddy-live.command')
QUIET=.85

def log(*args):
    print(time.strftime('%H:%M:%S'),*args,flush=True)

def source(path):
    p=Path(path).absolute()
    if p.parent.resolve()!=p.parent or p.parent.stat().st_uid!=os.getuid() or p.parent.stat().st_mode&0o022:
        raise ValueError('桥接目录必须由当前用户独占写入。')
    fd=os.open(p,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as handle:
        before=os.fstat(fd)
        if not (stat.S_ISREG(before.st_mode) and before.st_nlink==1 and before.st_uid==os.getuid()
                and not before.st_mode&0o022 and 0<before.st_size<=2_000_000):
            raise ValueError('桥接文件不是当前用户安全保存的普通文件。')
        blob=handle.read(2000001)
        key=lambda x:(x.st_dev,x.st_ino,x.st_size,x.st_mtime_ns,x.st_ctime_ns)
        if len(blob)!=before.st_size or key(before)!=key(p.lstat()):raise ValueError('文件仍在更新')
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
        self.project=Path(project).resolve(strict=True)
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
    def __init__(self,listener,mgr,key):
        super().__init__((HOST,PORT),http.server.BaseHTTPRequestHandler,bind_and_activate=False)
        self.socket.close()
        self.socket=listener
        self.manager=mgr
        self.key=key
        self.timeout=.24
    def get_request(self):
        sock,addr=self.socket.accept()
        sock.settimeout(25)
        return sock,addr
    def finish_request(self,request,address):
        with self.manager.serving() as (mod,one):
            # Each request sees one consistent pair of handler and engine.
            view=types.SimpleNamespace(one=one,key=self.key,server_address=(HOST,PORT))
            mod.API(request,address,view)
    def handle_error(self,request,address):
        log('本机请求已中断。')

def worker(listener,home,project,claude,port,model,key,acceptance):
    os.umask(0o077)
    signal.signal(signal.SIGTERM,lambda *_:sys.exit(0))
    m=Manager(ENGINE,home,project,claude,port,model,acceptance=acceptance)
    # The terminal is the resident control surface. No command, AppleScript
    # interpolation or extra OS permission is needed for a terminal alert.
    m.one.activity_notify=lambda label:log(('\a' if sys.stdout.isatty() else '')+label)
    restart=False
    try:
        with Listener(listener,m,key) as server:
            if acceptance:m.current._cc_startup(m.one)
            log('就绪 WB-HOT',PORT,LABEL,'进程',os.getpid(),'版本',m.rev[:12])
            log('仅监控同目录 workbuddy-live.command。正在生成或等待审批时，更新将延后。')
            while True:
                server.handle_request()
                m.scan()
                with m.mutex:
                    if m.one.closed and not m.active:
                        restart=bool(m.one.restart)
                        break
    finally:m.close()
    if restart:raise SystemExit(43)

def main():
    parser=argparse.ArgumentParser(description='WorkBuddy 固定端口与自动重载。默认仅使用隔离验收项目。')
    parser.add_argument('--check',action='store_true',help='离线检查配置和 Claude Code，不监听端口')
    parser.add_argument('--project',type=Path,help='指定一个受信任的小型源码目录，使用专用本地密钥')
    parser.add_argument('--7b',dest='small',action='store_true')
    args=parser.parse_args()
    os.umask(0o077)
    mod=engine(ENGINE,*source(ENGINE))
    model='qwen2.5:7b' if args.small else 'qwen2.5:14b'
    claude=mod.binary('claude',Path.home()/'.local/bin/claude')
    mod.local_weights(model)
    if args.check:
        mod.check_local(claude,model)
        log('重载入口检查通过',HOST,PORT,LABEL)
        return
    acceptance=args.project is None
    if acceptance:
        home=ENGINE.parent.parent/'work'/'live'
        home.mkdir(mode=0o700,parents=True,exist_ok=True)
        if home.resolve()!=home:raise ValueError('请使用独立工作目录。')
        project=mod._setup_live(home)
        key='wb-local'
    else:
        import getpass
        project=args.project.resolve(strict=True)
        if project in (Path.home(),Path('/')) or not project.is_dir() or project in ENGINE.parents:
            raise ValueError('请单独绑定代码项目目录。')
        key=os.environ.get('WB_ONE_KEY') or getpass.getpass('本项目专用本地随机密钥（与 WorkBuddy 相同，至少 24 位） ')
        if not re.fullmatch('[a-zA-Z0-9_.~-]{24,160}',key):raise ValueError('密钥不符合要求。')
    ollama=mod.binary('ollama',Path('/usr/local/bin/ollama'))
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        try:listener.bind((HOST,PORT))
        except OSError as e:
            if e.errno in (48,98):raise RuntimeError('18468 已被占用，未关闭已有程序。请先停止旧卡片服务。') from None
            raise
        listener.listen(32)
        with tempfile.TemporaryDirectory(prefix='wb-hot-') as t,mod.server(ollama,t,model) as port:
            if not acceptance:home=Path(t).resolve()
            ctx=multiprocessing.get_context('spawn')
            while True:
                p=ctx.Process(target=worker,args=(listener,home,project,claude,port,model,key,acceptance))
                p.start()
                try:p.join()
                finally:
                    if p.is_alive():
                        p.terminate()
                        p.join(8)
                if p.exitcode==43 and acceptance:continue
                if p.exitcode:raise RuntimeError('工作进程已退出，请查看上方报错。')
                break

if __name__=='__main__':
    signal.signal(signal.SIGTERM,lambda *_:sys.exit(0))
    try:main()
    except KeyboardInterrupt:pass
    except Exception as error:
        print('无法启动。',error,file=sys.stderr)
        sys.exit(1)
