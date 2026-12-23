"""Run on the target PC, with a compact privacy-filtered diagnostic report."""
import os, platform, sys, threading, subprocess, tempfile, re
from pathlib import Path
import bridge, winproc, winorigin, winfs, media
from install import write
def workbuddy():
    root=Path(os.environ['LOCALAPPDATA'])
    dirs=[root/'Programs',root,Path(os.environ.get('ProgramFiles','C:\\Program Files'))]
    for d in dirs:
        app=d/'WorkBuddy'
        images=[p for p in (app/'versions').glob('*/WorkBuddy-app.exe')
                if winorigin._image_layout(p)=='versioned' and p.is_file()]
        if images:
            return max(images,key=lambda p:tuple(map(int,p.parent.name.split('.'))))
        exe=app/'WorkBuddy.exe'
        if exe.is_file():return exe
    return None
def version(exe):
    path=winproc.binary(exe)
    if exe=='claude':return winproc.cli_version(path)
    command=[path]
    r=subprocess.run(command+['--version'],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL,cwd=Path(os.environ['SystemRoot'])/'System32' if os.name=='nt' else '/',timeout=18,
                     creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if r.returncode:raise RuntimeError(f'{exe} --version 执行失败，退出码 {r.returncode}。')
    pattern=rb'\b(\d+\.\d+(?:\.\d+){0,3})\b'
    match=re.search(pattern,r.stdout)
    if not match:raise RuntimeError(f'无法识别 {exe} --version 返回的版本号。')
    return match[1].decode('ascii')
def check(home):
    report=[]
    failures=[]
    def info(text):
        report.append(text)
        print(text,flush=True)
    def attempt(label,fn,required=True):
        try:
            result=fn()
            info('通过    '+label+'  '+str(result or ''))
        except Exception as exc:
            code=getattr(exc,'winerror',None) or getattr(exc,'errno',None)
            info(('失败    ' if required else '提示    ')+label+'  '+type(exc).__name__+(' / '+str(code) if code else ''))
            print('  '+str(exc)[:280],flush=True)
            if required:failures.append(label)
    def process():
        with winorigin._image_for_same_user(os.getpid()) as exe:
            if not exe.samefile(sys.executable):raise RuntimeError('当前用户的进程标识不匹配。')
    def owner():
        import socket
        with socket.socket() as server:
            server.bind(('127.0.0.1',0));server.listen()
            with socket.create_connection(server.getsockname(),timeout=3) as peer:
                connection,addr=server.accept()
                with connection:
                    if winorigin._owner(addr[1],connection.getsockname()[1])!=os.getpid():
                        raise RuntimeError('Windows TCP 所属进程校验未通过。')
    def identity():
        path=workbuddy()
        if not path:raise RuntimeError('未找到默认安装路径。自定义路径请在 WorkBuddy 主聊天框发送「桥接状态」核实。')
        status=winorigin._signature_status(path)
        if status!='workbuddy':raise RuntimeError(winorigin.identity_hint(status))
        return path.name+' 安装文件已验证。主聊天请求的进程会另行核验。'
    def secret():
        if bridge.key(home)!=bridge.key(home):raise RuntimeError('密钥读回不一致。')
    def session():
        with tempfile.TemporaryDirectory(dir=home) as d:
            root=Path(d)
            winfs.secure(root,True,True)
            p=root/'test.txt'
            winfs.append_record(p,b'ab')
            winfs.append_record(p,b'c')
            if winfs.read(p,3,private=True)!=b'abc':raise RuntimeError('文件读回不一致。')
            winfs.commit(p,root/'renamed.txt')
            winfs.listing(root,True)
    def media_check():
        if not media.available(home):raise RuntimeError('没有安装选配的图片及 PDF 组件。')
        import io
        media.verify(media.lib(home))
        sys.path.insert(0,str(media.lib(home)))
        from PIL import Image, ImageDraw
        import pypdf
        buf=io.BytesIO()
        img=Image.new('RGB',(112,112),'white')
        ImageDraw.Draw(img).ellipse((10,10,102,102),fill='#ff8e03');img.save(buf,'PNG')
        if media.analyze(buf.getvalue()).get('shape')!='圆形':raise RuntimeError('几何图形自检未通过。')
    def live():
        if not bridge.port_free():raise RuntimeError('请先点面板中的停止按钮再运行完整诊断，18468 已在使用。')
        bridge.serve(home,bridge.CLI,threading.Event(),lambda k,t:info(t),diagnostic=True)
    info('WB-LIVE-49-WIN  /  Windows '+platform.version()+'  /  '+platform.machine()+'  /  Python '+platform.python_version())
    info('本次自检不发送对话。正式聊天沿用本机 Claude Code 的服务提供方，可能联网并产生费用。')
    for name in ('git','bash','claude'):attempt(name,lambda n=name:version(n))
    attempt('Windows 当前用户进程',process)
    attempt('Windows TCP 进程校验',owner)
    attempt('WorkBuddy 默认路径和签名',identity,False)
    attempt('当前用户密钥',secret)
    attempt('NTFS 读写和替换',session)
    attempt('选配图片和 PDF 组件',media_check,False)
    attempt('Claude Code 离线检查和会话存储',lambda:bridge.offline(home))
    if not failures:attempt('本地端口和密钥验证',live)
    info('必需项目未通过。' if failures else '必需项目通过。请另在 WorkBuddy 新任务中验证主聊天、项目和审批。')
    dest=home/'check.txt'
    write(dest,('\ufeff'+'\r\n'.join(report)+'\r\n').encode())
    print('诊断报告存于 '+str(dest))
    if failures:raise RuntimeError('自检未全部通过。请查看上方失败项目。')

