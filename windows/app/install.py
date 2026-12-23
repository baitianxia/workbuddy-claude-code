"""Installer and version selector. Called by the four .cmd files in isolated mode."""
import ctypes, hashlib, json, os, re, secrets, shutil, struct, subprocess, sys, tempfile
from pathlib import Path
from types import ModuleType
BUNDLE=Path(__file__).resolve().parent.parent
MODULES=('engine','host','winfs','winproc','winorigin','winpath','media','panel','bridge','install','preflight')
ACTIONS=('01-Setup','02-Start','03-Check','04-Rollback')
FILES={'app/'+name+'.py' for name in MODULES}|{name+'.cmd' for name in ACTIONS}|{'先读我.txt'}
MODELS=('qwen2.5:7b','qwen2.5:14b')
def digest(data):
    return hashlib.sha256(data).hexdigest()
def review(path,expected=None):
    manifest=(path/'manifest.json').read_bytes()
    code=digest(manifest)[:16]
    if expected is not None and code!=expected:raise ValueError('版本清单已变化，请重新安装。')
    rows=json.loads(manifest)
    if not isinstance(rows,dict) or set(rows)!=FILES:raise ValueError('文件清单不完整。请重新解压整个安装包。')
    for name,h in rows.items():
        f=path/name
        if f.is_symlink() or f.resolve(strict=True)!=f or not f.is_file() or digest(f.read_bytes())!=h:
            raise ValueError('文件校验失败，请重新解压。文件为 '+name)
    return code
def write(path,data):
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix='.wb-')
    try:
        with os.fdopen(fd,'wb') as h:
            h.write(data);h.flush();os.fsync(h.fileno())
        os.replace(tmp,path)
    finally:Path(tmp).unlink(missing_ok=True)
def mkdir(path):
    path.mkdir(exist_ok=True,mode=0o700)
    if path.resolve(strict=True)!=path or not path.is_dir() or path.is_symlink() or getattr(path.stat(follow_symlinks=False),'st_file_attributes',0)&1024:
        raise ValueError('请使用本地用户目录，不能使用链接。')
    return path
def stage(bundle,home,expected=None):
    code=review(bundle,expected)
    releases=mkdir(home/'releases')
    target=releases/code
    if not target.exists():
        tmp=Path(tempfile.mkdtemp(dir=releases,prefix='install-'))
        try:
            mkdir(tmp/'app')
            for name in FILES|{'manifest.json'}:
                write(tmp/name,(bundle/name).read_bytes())
            review(tmp,code)
            tmp.rename(target)
        finally:
            if tmp.exists():shutil.rmtree(tmp)
    review(target,code)
    return target

def verified_fs(bundle,code):
    # Run only the checked source bytes, without adding the unpacked app to sys.path.
    manifest=(bundle/'manifest.json').read_bytes()
    path=bundle/'app'/'winfs.py'
    source=path.read_bytes()
    if digest(manifest)[:16]!=code or digest(source)!=json.loads(manifest)['app/winfs.py']:
        raise ValueError('权限检查模块已变化，请重新解压。')
    module=ModuleType('_wb_install_fs')
    module.__file__=str(path)
    exec(compile(source,str(path),'exec'),vars(module))
    return module

def permission_error(label,exc):
    reason=str(exc)
    if not reason.startswith('[WB-'):
        reason='[WB-PATH-ACCESS] 系统拒绝访问。错误号 '+str(getattr(exc,'winerror',None) or exc.errno)
    return PermissionError(label+' '+reason)

def check_dirs(fs,home,release,*,existing_only=False):
    for path,label in ((home,'安装目录 WBClaude'),(home/'releases','版本目录 releases'),
                       (release,'当前版本目录'),(release/'app','当前版本 app 目录'),
                       (home/'app','启动器 app 目录')):
        if path!=home and (existing_only or path==home/'app') and not os.path.lexists(path):
            continue
        try:fs.secure(path,directory=True,private=True)
        except PermissionError as exc:raise permission_error(label,exc) from None

def probe_storage(fs,home):
    # Mirror creation, inheritance, replacement and readback without touching user data.
    try:
        with tempfile.TemporaryDirectory(dir=home,prefix='check-') as tmp:
            folder=Path(tmp)
            fs.secure(folder,directory=True,private=True)
            src,dst=folder/'probe.tmp',folder/'probe.dat'
            fs.append_record(src,b'WB')
            fs.commit(src,dst)
            if fs.read(dst,2,private=True)!=b'WB':
                raise RuntimeError('[WB-PATH-IO] 临时文件读写不一致。')
    except PermissionError as exc:raise permission_error('临时目录与文件读写',exc) from None

def prepare(mode,home):
    if mode in ('setup','check') and BUNDLE!=home:
        print('WorkBuddy × Claude Code  |  Windows 试用版 43\n正在校验安装包…',flush=True)
        code=review(BUNDLE)
        print('安装包校验通过。正在检查安装目录和文件权限…',flush=True)
        fs=verified_fs(BUNDLE,code)
        check_dirs(fs,home,home/'releases'/code,existing_only=True)
        probe_storage(fs,home)
        print('安装目录权限和临时文件读写检查通过。',flush=True)
        data=settings(home)
        if mode=='check' and not data:
            print('尚未完成安装。请双击 01-Setup.cmd 继续。')
            return None
        if mode=='setup':
            release=stage(BUNDLE,home,code)
            check_dirs(fs,home,release)
            return release,data
    else:
        data=settings(home)
    if not data:raise RuntimeError('请从解压后的完整安装包双击 01-Setup.cmd。')
    release=selected(home,data,mode=='rollback')
    fs=verified_fs(release,release.name)
    check_dirs(fs,home,release)
    return release,data

def settings(home):
    f=home/'active.json'
    if not f.exists():return {}
    if f.resolve()!=f or f.stat().st_size>4096:raise ValueError('版本配置异常。')
    data=json.loads(f.read_bytes())
    if (not isinstance(data,dict) or not all(re.fullmatch('[0-9a-f]{16}',data.get(k,'')) for k in ('active','previous'))
        or data.get('model') not in MODELS):raise ValueError('版本选择异常，请从压缩包重新运行安装。')
    return data
def activate(home,release,model):
    code=review(release,release.name)
    if release!=home/'releases'/code or model not in MODELS:raise ValueError('无效版本。')
    config=settings(home)
    prev=config.get('active',code)
    if prev==code:prev=config.get('previous',code)
    mkdir(home/'app')
    for name in ['app/install.py',*(s+'.cmd' for s in ACTIONS),'先读我.txt']:
        dst=home/name
        if dst.resolve()!=dst:raise ValueError('入口目录不允许链接。')
        if not dst.exists() or dst.read_bytes()!=(release/name).read_bytes():
            write(dst,(release/name).read_bytes())
    write(home/'active.json',json.dumps(dict(active=code,previous=prev,model=model)).encode())
def selected(home,data,previous=False):
    code=data['previous' if previous else 'active']
    if not re.fullmatch('[0-9a-f]{16}',code):raise ValueError('无效版本目录。')
    release=home/'releases'/code
    review(release,code)
    return release
def yes(prompt):
    return input(prompt+' [y/N]  ').strip().lower() in ('y','yes')
def needs():
    import winproc
    missing=[]
    for exe,pkg in [('git','Git.Git'),('bash','Git.Git'),('claude','Anthropic.ClaudeCode'),('ollama','Ollama.Ollama')]:
        try:winproc.binary(exe)
        except (RuntimeError,FileNotFoundError):
            if pkg not in missing:missing.append(pkg)
    return missing
def packages():
    from preflight import workbuddy
    missing=needs()
    if not workbuddy() and yes('默认位置未找到 WorkBuddy。需要用 WinGet 安装 Tencent.WorkBuddy 吗？已有自定义安装请选 N。'):
        missing.append('Tencent.WorkBuddy')
    if not missing:return
    print('缺少以下依赖，将从 WinGet 官方社区源安装。安装器可能要求确认。')
    print('  '+', '.join(missing))
    winget=shutil.which('winget.exe')
    if winget and yes('现在安装缺少的程序吗？'):
        for name in missing:
            result=subprocess.run([winget,'install','--exact','--id',name,'--source','winget'])
            if result.returncode and name in needs():print('未确认完成。请查看上方 '+name+' 安装器消息。')
    if 'Tencent.WorkBuddy' in missing and not workbuddy():
        print('请核对 WorkBuddy 是否已安装。也可以在面板打开官方下载页。')
    missing=needs()
    if missing:
        print('仍缺少 '+', '.join(missing))
        print('安装地址见「先读我」。安装完成后请关闭当前窗口，重新双击 01-Setup.cmd。')
        raise RuntimeError('依赖未就绪。')
def model_choice(home):
    import winproc
    from bridge import module
    m=module()
    present=[]
    for i,model in enumerate(MODELS,1):
        try:m.local_weights(model);status='已安装';present.append(model)
        except (ValueError,RuntimeError,KeyError,StopIteration,OSError):status='未找到完整模型'
        print(str(i)+'. '+model+'   '+status)
    default=settings(home).get('model')
    if default not in present:default=present[0] if present else MODELS[0]
    pick=input('选择启动模型，输入 1 或 2。回车选择 '+default+'  ').strip()
    if pick not in ('','1','2'):raise ValueError('无效的选择，已停止。')
    model=MODELS[int(pick)-1] if pick else default
    if model not in present:
        print('下载约 '+('4.7 GB' if model==MODELS[0] else '9 GB')+'，保存在 '+str(winproc.models()))
        if not yes('允许通过本机 Ollama 下载 '+model+' 吗？'):raise RuntimeError('未下载模型。完成下载后可重跑安装。')
        winproc.pull(model)
    m.local_weights(model)
    return model
def addons(home):
    import media
    if media.available(home):return
    print('可选组件用于图片和 PDF。跳过后仍可使用文本、项目和审批。')
    if not yes('在本用户的桥接专用目录安装 Pillow 和 pypdf 吗？来源为 PyPI。'):return
    target=media.lib(home)
    with tempfile.TemporaryDirectory(dir=home,prefix='media-') as t:
        tmp=Path(t)/'lib'
        result=subprocess.run([sys.executable,'-I','-m','pip','--isolated','--disable-pip-version-check','install',
             '--no-input','--only-binary=:all:','--index-url','https://pypi.org/simple','--target',str(tmp),
             'Pillow>=11.3','pypdf>=6.1'])
        if not result.returncode and (tmp/'PIL').is_dir() and (tmp/'pypdf').is_dir():
            if target.exists():target.rename(home/(target.name+'.old-'+secrets.token_hex(4)))
            tmp.rename(target)
            print('已安装到个人目录。')
        else:print('可选组件未安装，主程序可继续。日后可重跑安装。')
def execute():
    mode,=sys.argv[1:]
    if mode not in ('setup','start','check','rollback'):raise ValueError('无效的启动方式。')
    if os.name!='nt' or struct.calcsize('P')!=8 or sys.version_info<(3,12):raise RuntimeError('请使用 64 位 Windows 及 Python 3.12 或更高版本。')
    if ctypes.windll.shell32.IsUserAnAdmin():raise RuntimeError('请用普通用户双击启动，勿使用管理员权限。')
    root=Path(os.environ['LOCALAPPDATA'])
    if not root.is_absolute() or root.resolve()!=root or not re.fullmatch('[A-Za-z]:',root.drive):raise ValueError('本地应用目录不可用。')
    try:home=mkdir(root/'WBClaude')
    except PermissionError as exc:raise permission_error('创建安装目录 WBClaude',exc) from None
    prepared=prepare(mode,home)
    if prepared is None:return
    release,data=prepared
    os.chdir(home)
    sys.path.insert(0,str(release/'app'))
    import bridge
    if mode=='rollback':
        if data['previous']==data['active']:raise RuntimeError('还没有可回退的上一个版本。')
        if not bridge.port_free():raise RuntimeError('请先关闭当前桥接面板。')
        if yes('切换到上一份已校验的程序？保留模型和会话，数据格式不回退。'):
            activate(home,release,data['model'])
            print('切换完成，请运行 02-Start.cmd。')
        return
    if mode=='setup':
        if not bridge.port_free():raise RuntimeError('18468 已被使用。请先关闭已启动的桥接，再运行安装。')
        packages()
        model=model_choice(home)
        addons(home)
        print('正在自检本机 Claude Code、卡片协议和文件权限…',flush=True)
        bridge.offline(home,model)
        bridge.key(home)
        activate(home,release,model)
        print('已安装至 '+str(home)+'。以后双击 02-Start.cmd 即可。',flush=True)
    else:model=data['model']
    if mode=='check':
        import preflight
        preflight.check(home,model)
        return
    import panel
    panel.run(home,model)
if __name__=='__main__':
    try:execute()
    except KeyboardInterrupt:print('操作已取消。');sys.exit(1)
    except Exception as exc:
        print('\n启动未完成。'+type(exc).__name__+'  '+str(exc)[:500],file=sys.stderr)
        if sys.argv[1:]==['check']:
            print('请保留错误所在行和 WB 错误码。请勿发送连接密钥。',file=sys.stderr)
        else:
            print('可双击解压目录里的 03-Check.cmd 诊断，或重跑 01-Setup.cmd。',file=sys.stderr)
        sys.exit(1)

