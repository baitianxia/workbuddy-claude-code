"""One fixed loopback listener, local state and per-user credentials."""
import ctypes, http.client, json, os, re, secrets, socket, tempfile, threading, time
from pathlib import Path
import host, winfs, winproc
from install import mkdir
CLI=winproc.CLI
BASE='http://127.0.0.1:18468/v1'
URL=BASE+'/chat/completions'
LABEL=host.LABEL
_REQUEST_NOTES={
    'path':'请求路径不匹配，请核对 OpenAI 兼容接口地址。',
    'mismatch':'收到聊天请求，模型 ID 不匹配。请填 '+LABEL+'。',
    'probe_mismatch':'连接测试的模型 ID 不匹配。请填 '+LABEL+'。',
    'probe':'收到连接测试或辅助请求。请在主聊天框发送「/wb 桥接状态」。',
    'chat':'已收到主聊天请求，正在核验客户端。',
    'verified':'已收到主聊天请求，WorkBuddy 身份核验通过。',
    'unverified':'已收到主聊天请求，身份核验未通过。请在聊天中查看「/wb 桥接状态」。',
}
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
def offline(home):
    claude=winproc.binary('claude')
    v=winproc.cli_version(claude)
    print('Claude Code '+v+'，版本与双向 stream-json 参数检查通过。')
    mod=host.engine(host.ENGINE,*host.source(host.ENGINE))
    for exe in ('git','bash'):winproc.binary(exe)
    with tempfile.TemporaryDirectory(dir=home,prefix='test-') as tmp:
        path=Path(tmp)
        winfs.secure(path,directory=True,private=True)
        project=mkdir(path/'demo')
        with mod.AcceptanceStore(path/'s',project=project) as store:
            b=mod.One(store.root,claude,None,project,CLI)
            try:
                b.store=store
                state=store.state(b,'selfcheck',None)
                store.save(state)
                if store.state(b,'selfcheck',None).binding!=state.binding:raise RuntimeError('会话恢复检查失败。')
            finally:b.close()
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


def serve(home,stop,notify,*,diagnostic=False):
    k=key(home)
    claude=winproc.binary('claude')
    for i in range(12):
        try:sock=bind();break
        except OSError as exc:
            if getattr(exc,'winerror',0) not in (10048,10013) or i==11:
                raise RuntimeError('18468 端口被占用或未释放。请检查旧面板，稍后重试。') from exc
            if stop.wait(.4):return
    with sock:
        if stop.is_set():return
        data=mkdir(home/'cli-data')
        sock.listen(32)
        while not stop.is_set():
            mgr=host.Manager(host.ENGINE,data,None,claude,None,CLI)
            try:
                def on_request(kind):
                    if not stop.is_set() and kind in _REQUEST_NOTES:
                        notify('request',time.strftime('%H:%M:%S')+'  '+_REQUEST_NOTES[kind])
                listener=host.Listener(sock,mgr,k,on_request=on_request)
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
                    notify('tested','本机连接、模型列表与密钥检查通过，未发送推理请求。')
                    return
                def on_activity(label):
                    if not stop.is_set():notify('activity',label)
                mgr.one.activity_notify=on_activity
                mgr.current._cc_startup(mgr.one,stop)
                if stop.is_set():return
                notify('ready','就绪  ·  '+mgr.current.VERSION+'  ·  '+CLI+'  ·  127.0.0.1:18468')
                scanned=time.monotonic()
                while not stop.is_set():
                    listener.handle_request()
                    if time.monotonic()-scanned>=1.2:
                        if mgr.scan():notify('ready','已热加载 '+mgr.current.VERSION+'  ·  '+CLI)
                        scanned=time.monotonic()
                    if mgr.one.closed and not mgr.active:break
                if not mgr.one.restart:break
            finally:mgr.close()
