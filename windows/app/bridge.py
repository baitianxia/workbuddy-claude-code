"""One fixed loopback listener, local state and per-user credentials."""
import contextlib, ctypes, http.client, json, os, re, secrets, socket, tempfile, threading, time
from pathlib import Path
from types import SimpleNamespace
import host, winfs, winproc
from install import mkdir, write
CLI=winproc.CLI
MODELS=winproc.SUPPORTED
BASE='http://127.0.0.1:18468/v1'
URL=BASE+'/chat/completions'
LABEL=host.LABEL
def module():
    return host.engine(host.ENGINE,*host.source(host.ENGINE))
def protect(data,decode=False):
    # DPAPI CurrentUser. The key is never part of a command line, log or package.
    from ctypes import wintypes as w
    class Blob(ctypes.Structure):
        _fields_=[('size',w.DWORD),('ptr',ctypes.c_void_p)]
    raw=ctypes.create_string_buffer(data)
    src=Blob(len(data),ctypes.addressof(raw));dst=Blob()
    lib=ctypes.WinDLL('crypt32',use_last_error=True)
    fn=lib.CryptUnprotectData if decode else lib.CryptProtectData
    fn.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,w.DWORD,ctypes.POINTER(Blob)]
    fn.restype=w.BOOL
    if not fn(ctypes.byref(src),None,None,None,None,1,ctypes.byref(dst)):
        raise RuntimeError('Windows 无法打开当前用户的连接密钥。请确认在原用户下运行。')
    try:return ctypes.string_at(dst.ptr,dst.size)
    finally:
        ctypes.memset(dst.ptr,0,dst.size)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.ptr))
def key(home):
    path=home/'connection.bin'
    winfs.secure(home,directory=True,private=True)
    if not os.path.lexists(path):
        data=protect(secrets.token_urlsafe(32).encode())
        try:
            with os.fdopen(os.open(path,os.O_CREAT|os.O_WRONLY|os.O_EXCL|getattr(os,'O_BINARY',0),0o600),'wb') as f:f.write(data)
        except FileExistsError:pass
    k=protect(winfs.read(path,8192,private=True),True).decode('ascii')
    if not re.fullmatch('[a-zA-Z0-9_-]{43}',k):raise RuntimeError('本地密钥不完整。')
    return k
def sample(home):
    p=Path.home()/'WB-Claude-Demo'
    marker=p/'wb-trial.txt'
    if not os.path.lexists(p):
        p.mkdir(mode=0o700)
        winfs.secure(p,directory=True)
        with marker.open('x',encoding='utf-8') as f:f.write('项目试用码 WB-WIN-18468\n颜色 BLUE\n')
    winfs.secure(p,directory=True)
    if not marker.is_file():raise RuntimeError('试用目录已存在，未覆盖内容。请在面板选择其它独立目录。')
    winfs.secure(marker)
    return p
def pin_path(home,value):
    import winorigin
    if not value:return None
    # Only an explicit click or a trusted default may bind a single local project.
    value=winorigin.windows_path(str(value))
    if not value:raise ValueError('请选用 Windows 本机盘符下的完整目录。')
    p=Path(value)
    b=SimpleNamespace(temp=home/'data',pinned_project=p)
    checked=winorigin.project_root(str(p),b,Path.home(),module().SKIP,(),host.ENGINE,winfs.secure)
    if not checked:raise ValueError('请在当前用户目录下选择独立的本地项目，避开系统、共享、同步目录和链接。')
    return checked
def offline(home,model=CLI):
    if model!=CLI and model not in MODELS:raise ValueError('未知模型。')
    mod=module()
    if model==CLI:
        from preflight import version
        v=version('claude')
        print('Claude Code '+v+'，现有 CLI 可以启动。')
        if v=='2.1.77':print('已选用 2.1.77 兼容模式。保留逐次审批，不加载外部扩展或子代理。')
    else:
        mod.local_weights(model)
        winproc.binary('ollama')
    for exe in ('git','bash','claude'):winproc.binary(exe)
    with tempfile.TemporaryDirectory(dir=home,prefix='test-') as tmp:
        path=Path(tmp)
        winfs.secure(path,directory=True,private=True)
        project=mkdir(path/'demo')
        with mod.AcceptanceStore(path/'s',project=project) as store:
            b=mod.One(store.root,winproc.binary('claude'),1,project,model)
            try:
                b.store=store
                state=store.state(b,'selfcheck',None)
                store.save(state)
                if store.state(b,'selfcheck',None).binding!=state.binding:raise RuntimeError('会话恢复检查失败。')
            finally:b.close()
    if model!=CLI:mod.check_local(winproc.binary('claude'),model)
    return mod.VERSION
def bind():
    s=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
    try:
        if os.name=='nt':s.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        s.bind((host.HOST,host.PORT))
        return s
    except BaseException:s.close();raise
def port_free():
    try:
        with bind():return True
    except OSError:return False
def probe(k):
    c=http.client.HTTPConnection(host.HOST,host.PORT,timeout=8)
    try:
        c.request('GET','/v1/models',headers={'Authorization':'Bearer '+k})
        r=c.getresponse()
        if r.status!=200 or json.loads(r.read(8192))['data'][0]['id']!=LABEL:
            raise RuntimeError('模型列表或连接密钥自检失败。')
    finally:c.close()
def infer(m,port,model,home,stop):
    # No desktop or user project is used by this diagnostic.
    with tempfile.TemporaryDirectory(dir=home,prefix='probe-') as tmp:
        b=m.One(tmp,winproc.binary('claude'),port,model=model)
        try:
            q={'model':LABEL,'messages':[dict(role='user',content='只回复大写英文单词 READY。不要使用工具。')]}
            h={'X-Conversation-ID':'trial','X-Conversation-Request-ID':'probe'}
            end=time.monotonic()+240
            class Control:
                def emit(self,text):pass
                def check(self):
                    if stop.is_set():raise m.Cancelled()
                    if time.monotonic()>end:raise TimeoutError('本地推理超过四分钟。请先尝试 7B 或释放内存。')
            ans,ask=b.dispatch(h,q,Control())
            last=getattr(b.states['trial'],'last_model41',None)
            if ask or not ans.strip() or not last or last[1]!=model:
                raise RuntimeError('未获得 Claude Code 的本机模型回执。请检查内存、模型和 CLI 版本。')
            return model
        finally:b.close()
def warmup(port,model,stop):
    # Never show a green status on the basis of an installed manifest alone.
    if model not in MODELS:raise ValueError('不支持的启动模型。')
    done=threading.Event()
    failure=[]
    def load():
        conn=http.client.HTTPConnection(host.HOST,port,timeout=180)
        try:
            req={'model':model,'prompt':'','stream':False,'keep_alive':'5m'}
            conn.request('POST','/api/generate',json.dumps(req),{'Content-Type':'application/json'})
            response=conn.getresponse()
            data=json.loads(response.read(65536))
            if response.status!=200 or not isinstance(data,dict) or data.get('model')!=model or data.get('done') is not True or data.get('error'):
                raise ValueError('load')
        except (OSError,ValueError,http.client.HTTPException) as exc:
            failure.append(exc)
        finally:
            conn.close()
            done.set()
    worker=threading.Thread(target=load,daemon=True)
    worker.start()
    until=time.monotonic()+185
    while not done.wait(.15):
        if stop.is_set():return False
        if time.monotonic()>=until:raise RuntimeError('模型加载超时，请释放内存后用 7B 重试。')
    if failure:
        raise RuntimeError('本机 Ollama 无法载入 '+model+'。请释放内存、检查显卡驱动或更新 Ollama，再用 7B 重试。') from None
    return not stop.is_set()


def serve(home,model,pin,stop,notify,*,diagnostic=False):
    if model!=CLI and model not in MODELS:raise ValueError('未知的运行方式。')
    m=module()
    if model!=CLI:m.local_weights(model)
    k=key(home)
    pin=pin_path(home,pin)
    claude=winproc.binary('claude')
    for i in range(12):
        try:sock=bind();break
        except OSError as exc:
            if getattr(exc,'winerror',0) not in (10048,10013) or i==11:
                raise RuntimeError('18468 端口被占用或未释放。请检查旧面板，稍后重试。') from exc
            if stop.wait(.4):return
    with sock,tempfile.TemporaryDirectory(dir=home,prefix='run-') as tmp:
        with contextlib.ExitStack() as stack:
            port=None
            if model!=CLI:
                notify('starting','正在启动独立 Ollama，检查本地模式…')
                port=stack.enter_context(m.server(winproc.binary('ollama'),tmp,model))
                if stop.is_set():return
                notify('starting','正在加载 '+model+'，首次启动可能需要几分钟…')
                if not warmup(port,model,stop):return
            if stop.is_set():return
            data=mkdir(home/('cli-data' if model==CLI else 'data'))
            project=m._setup_live(data)
            sock.listen(32)
            while not stop.is_set():
                mgr=host.Manager(host.ENGINE,data,project,claude,port,model,pin=pin)
                try:
                    listener=host.Listener(sock,mgr,k)
                    errors=[]
                    def test():
                        try:probe(k)
                        except Exception as e:errors.append(e)
                    check=threading.Thread(target=test,daemon=True)
                    check.start()
                    while check.is_alive() and not stop.is_set():listener.handle_request()
                    check.join(9)
                    if errors:raise errors[0]
                    if stop.is_set():return
                    if diagnostic:
                        if model==CLI:
                            notify('tested','本机连接、模型列表与密钥检查通过，未发送推理请求。')
                            return
                        notify('tested','已核实本机 18468 模型列表及密钥。正在测试真实推理…')
                        result=infer(m,port,model,home,stop)
                        notify('tested','Claude Code 已收到本机 '+result+' 的真实回复。')
                        return
                    notify('ready','就绪  ·  '+mgr.current.VERSION+'  ·  '+model+'  ·  127.0.0.1:18468')
                    scanned=time.monotonic()
                    while not stop.is_set():
                        listener.handle_request()
                        if time.monotonic()-scanned>=1.2:
                            if mgr.scan():notify('ready','已热加载 '+mgr.current.VERSION+'  ·  '+model)
                            scanned=time.monotonic()
                        if mgr.one.closed and not mgr.active:break
                    if not mgr.one.restart:break
                finally:mgr.close()

