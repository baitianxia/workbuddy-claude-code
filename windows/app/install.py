"""Installer and version selector. Called by Windows launchers in isolated mode."""
import ctypes, hashlib, json, os, re, secrets, shutil, struct, subprocess, sys, tempfile
from pathlib import Path
from types import ModuleType
BUNDLE=Path(__file__).resolve().parent.parent
MODULES=('engine','host','winfs','winproc','winorigin','winpath','media','panel','bridge','install','preflight','instance','tray','uninstall')
ACTIONS=('01-Setup','02-Start','03-Check','04-Rollback','05-Background','06-Uninstall')
FILES={'app/'+name+'.py' for name in MODULES}|{name+'.cmd' for name in ACTIONS}|{'先读我.txt'}
V45_FILES=FILES-{'app/uninstall.py','06-Uninstall.cmd'}
OLD_FILES=V45_FILES-{'app/instance.py','app/tray.py','05-Background.cmd'}
def digest(data):
    return hashlib.sha256(data).hexdigest()
def review(path,expected=None):
    manifest=(path/'manifest.json').read_bytes()
    code=digest(manifest)[:16]
    if expected is not None and code!=expected:raise ValueError('版本清单已变化，请重新安装。')
    rows=json.loads(manifest)
    allowed=(FILES,V45_FILES,OLD_FILES) if expected and path.name==expected else (FILES,)
    if not isinstance(rows,dict) or set(rows) not in allowed:raise ValueError('文件清单不完整。请重新解压整个安装包。')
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

def verified_module(bundle,code,name="winfs"):
    # Run only the checked source bytes, without adding the unpacked app to sys.path.
    manifest=(bundle/'manifest.json').read_bytes()
    path=bundle/'app'/(name+'.py')
    source=path.read_bytes()
    if digest(manifest)[:16]!=code or digest(source)!=json.loads(manifest)['app/'+name+'.py']:
        raise ValueError('检查模块已变化，请重新解压。')
    module=ModuleType('_wb_install_'+name)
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
        print('WorkBuddy × Claude Code  |  Windows 试用版 49\n正在校验安装包…',flush=True)
        code=review(BUNDLE)
        print('安装包校验通过。正在检查安装目录和文件权限…',flush=True)
        fs=verified_module(BUNDLE,code)
        check_dirs(fs,home,home/'releases'/code,existing_only=True)
        probe_storage(fs,home)
        print('安装目录权限和临时文件读写检查通过。',flush=True)
        data=settings(home)
        if mode=='check' and not data:
            proc=verified_module(BUNDLE,code,'winproc')
            load_cli_path(home,fs)
            for tool in ('claude','git','bash'):
                try:
                    path=proc.binary(tool)
                    print('已找到 '+tool+('（npm）' if path.endswith('.js') else ''))
                except (RuntimeError,OSError):
                    print('未找到 '+tool+'，请在安装窗口选择已有程序或按提示补装。')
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
    fs=verified_module(release,release.name)
    check_dirs(fs,home,release)
    return release,data

def settings(home):
    f=home/'active.json'
    if not f.exists():return {}
    if f.resolve()!=f or f.stat().st_size>4096:raise ValueError('版本配置异常。')
    data=json.loads(f.read_bytes())
    if (not isinstance(data,dict) or not all(re.fullmatch('[0-9a-f]{16}',data.get(k,'')) for k in ('active','previous'))):raise ValueError('版本选择异常，请从压缩包重新运行安装。')
    return data
def activate(home,release):
    code=review(release,release.name)
    if release!=home/'releases'/code:raise ValueError('无效版本。')
    config=settings(home)
    prev=config.get('active',code)
    if prev==code:prev=config.get('previous',code)
    mkdir(home/'app')
    files=json.loads((release/'manifest.json').read_bytes())
    entries=['app/install.py',*(s+'.cmd' for s in ACTIONS),'先读我.txt']
    # Retain the independent uninstaller even when rolling back the launcher.
    if '06-Uninstall.cmd' in files:
        entries+=['app/uninstall.py','app/instance.py','app/winfs.py','manifest.json']
    for name in entries:
        if name!='manifest.json' and name not in files:continue
        dst=home/name
        if dst.resolve()!=dst:raise ValueError('入口目录不允许链接。')
        if not dst.exists() or dst.read_bytes()!=(release/name).read_bytes():
            write(dst,(release/name).read_bytes())
    # Keep opaque legacy fields for rollback. Fresh installs only record release IDs.
    config.update(active=code,previous=prev)
    write(home/'active.json',json.dumps(config).encode())
    receipt=home/'.wb-retained.json'
    if receipt.is_file() and not receipt.is_symlink() and receipt.stat().st_size<1024:
        info=home.stat()
        if receipt.read_bytes()==json.dumps({'owner':'WBClaude','v':1,'folder':[info.st_dev,info.st_ino]}).encode():
            receipt.unlink()
def selected(home,data,previous=False):
    code=data['previous' if previous else 'active']
    if not re.fullmatch('[0-9a-f]{16}',code):raise ValueError('无效版本目录。')
    release=home/'releases'/code
    review(release,code)
    return release
def yes(prompt):
    return input(prompt+' [y/N]  ').strip().lower() in ('y','yes')
def load_cli_path(home,fs):
    path=home/'cli-path.txt'
    if not os.environ.get('WB_CLAUDE_EXE') and os.path.lexists(path):
        os.environ['WB_CLAUDE_EXE']=fs.read(path,8192,private=True).decode('utf-8').strip()

def locate_cli(home):
    import winproc
    try:
        return winproc.binary('claude')
    except (RuntimeError,FileNotFoundError):
        print('未自动找到 Claude Code。若已经安装，请选择现有的 claude.exe，或让安装器重新扫描。')
    while True:
        choice=input('1 选择已有程序    2 重新扫描    回车查看安装方式    Q 退出  ').strip().lower()
        if not choice:return None
        if choice=='q':raise RuntimeError('已取消，未安装 Claude Code。')
        if choice=='1':
            import tkinter as tk
            from tkinter import filedialog
            popup=tk.Tk()
            popup.withdraw()
            try:
                value=filedialog.askopenfilename(parent=popup,title='选择你已安装的 Claude Code 命令行程序',
                         filetypes=[('Claude Code','claude.exe')])
            finally:popup.destroy()
            if not value:continue
            os.environ['WB_CLAUDE_EXE']=value
        elif choice=='2':
            os.environ.pop('WB_CLAUDE_EXE',None)
        else:continue
        try:
            resolved=winproc.binary('claude')
        except (RuntimeError,OSError):
            os.environ.pop('WB_CLAUDE_EXE',None)
            print('未找到可用的 Claude Code，请选择命令行版本或检查 npm 安装。')
            continue
        path=home/'cli-path.txt'
        if choice=='1':write(path,str(Path(value)).encode('utf-8'))
        else:path.unlink(missing_ok=True)
        return resolved

def needs():
    import winproc
    missing=[]
    for exe,pkg in [('git','Git.Git'),('bash','Git.Git'),('claude','Anthropic.ClaudeCode')]:
        try:winproc.binary(exe)
        except (RuntimeError,FileNotFoundError):
            if pkg not in missing:missing.append(pkg)
    return missing

def find_winget():
    alias=Path(os.environ['LOCALAPPDATA'])/'Microsoft/WindowsApps/winget.exe'
    for path in dict.fromkeys([str(alias),shutil.which('winget.exe')]):
        if not path or not Path(path).is_absolute():continue
        try:
            if not subprocess.run([path,'--version'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL,timeout=8).returncode:return path
        except (OSError,subprocess.TimeoutExpired):pass

def packages(home):
    from preflight import workbuddy
    found=locate_cli(home)
    if found:print('已找到 Claude Code，使用现有安装。')
    if not workbuddy():
        print('未在默认位置找到 WorkBuddy。已有自定义安装可以继续。官网 https://www.workbuddy.cn/app-download/')
    missing=needs()
    if not missing:return
    print('缺少依赖  '+', '.join(missing))
    winget=find_winget()
    if not winget:print('WinGet 不可用，已跳过自动安装。')
    elif yes('通过 WinGet 安装上述缺少的程序吗？'):
        for name in missing:
            try:
                result=subprocess.run([winget,'install','--exact','--id',name,'--source','winget'])
                if result.returncode:print(name+' 安装器返回错误，请查看上方消息。')
            except OSError:print('无法启动 WinGet。')
    while True:
        missing=needs()
        if not missing:return
        if 'Git.Git' in missing:print('Git for Windows（含 Git Bash）  https://git-scm.com/downloads/win')
        if 'Anthropic.ClaudeCode' in missing:print('Claude Code 命令行  https://code.claude.com/docs/en/setup')
        if input('安装完成后回车重新检测，输入 Q 退出。  ').strip().lower()=='q':
            raise RuntimeError('未找到 '+', '.join(missing)+'。可稍后重新安装。')
        if 'Anthropic.ClaudeCode' in missing:locate_cli(home)

def addons(home):
    import media
    from zipfile import BadZipFile
    target=media.lib(home)
    if media.available(home):
        try:
            media.verify(target)
            print('离线图片和 PDF 组件已就绪。')
            return True
        except (OSError,subprocess.SubprocessError):
            pass
    print('正在从安装包校验并安装图片和 PDF 组件，无需连接 PyPI。',flush=True)
    try:
        with tempfile.TemporaryDirectory(dir=home,prefix='unpack-') as t:
            tmp=mkdir(Path(t)/'lib')
            media.unpack(BUNDLE/'offline',tmp)
            media.verify(tmp)
            backup=None
            if os.path.lexists(target):
                backup=target.with_name(target.name+'.old-'+secrets.token_hex(4))
                target.rename(backup)
            try:tmp.rename(target)
            except OSError:
                if backup is not None:backup.rename(target)
                raise
        print('图片和 PDF 组件已离线安装。')
        return True
    except (OSError,ValueError,BadZipFile,subprocess.SubprocessError) as exc:
        if isinstance(exc,ValueError):reason=str(exc)
        elif isinstance(exc,FileNotFoundError):reason='未找到 offline 目录或配套文件，请从完整解压目录启动安装。'
        else:reason='离线组件未通过加载检查。请确认使用标准 x64 Python 3.12 至 3.14。'
        print('[WB-MEDIA] '+reason+' 文本对话仍然可用。')
        return False
def setup(home,release,ipc,bridge):
    checked=False

    def check():
        nonlocal checked
        packages(home)
        print('正在检查 Claude Code 版本、卡片协议和文件权限，不发送对话…',flush=True)
        bridge.offline(home)
        checked=True

    def confirm():
        print('检测到本用户的桥接面板。退出会中断尚未完成的任务和审批。',flush=True)
        if not yes('退出旧桥接并继续安装？回车取消安装，保持旧桥接运行。'):
            return False
        # Leave the existing panel running if the new CLI or installation fails preflight.
        check()
        print('正在等待旧桥接退出…',flush=True)
        return True

    with ipc.pause_panel(home,bridge.port_free,before_stop=confirm) as ready:
        if not ready:
            print('已取消安装，原版本继续运行。',flush=True)
            return False
        if not checked:check()
        addons(home)
        bridge.key(home)
        activate(home,release)
    print('已安装至 '+str(home)+'。以后双击 02-Start.cmd 即可。',flush=True)
    return True

def execute(child=None,hidden=False):
    mode,=sys.argv[1:]
    if mode not in ('setup','start','check','rollback','background'):raise ValueError('无效的启动方式。')
    if os.name!='nt' or struct.calcsize('P')!=8 or sys.version_info<(3,12):raise RuntimeError('请使用 64 位 Windows 及 Python 3.12 或更高版本。')
    if ctypes.windll.shell32.IsUserAnAdmin():raise RuntimeError('请用普通用户双击启动，勿使用管理员权限。')
    root=Path(os.environ['LOCALAPPDATA'])
    if not root.is_absolute() or root.resolve()!=root or not re.fullmatch('[A-Za-z]:',root.drive):raise ValueError('本地应用目录不可用。')
    home=root/'WBClaude'
    if mode=='setup' and not child:
        # A concurrent uninstaller holds the Panel event even after the process
        # exits. Acquire the shared guard before creating any release files.
        src=selected(home,settings(home)) if BUNDLE==home else BUNDLE
        ipc=verified_module(src,review(src),'instance')
        with ipc.maintenance(home):
            try:mkdir(home)
            except PermissionError as exc:raise permission_error('创建安装目录 WBClaude',exc) from None
            release,_=prepare(mode,home)
            os.chdir(Path(os.environ['SystemRoot'])/'System32')
            sys.path.insert(0,str(release/'app'))
            import bridge,winfs
            load_cli_path(home,winfs)
            if not setup(home,release,ipc,bridge):return
        # A launch while holding the guard would immediately exit.
        ipc.launch(home,release)
        return
    try:home=mkdir(root/'WBClaude')
    except PermissionError as exc:raise permission_error('创建安装目录 WBClaude',exc) from None
    prepared=prepare(mode,home)
    if prepared is None:return
    release,data=prepared
    if child and (mode!='start' or release.name!=child):
        raise RuntimeError('启动时版本已切换，请重新打开。')
    owner=selected(home,data) if mode=='rollback' else release
    ipc=None
    if 'app/instance.py' in json.loads((owner/'manifest.json').read_bytes()):
        ipc=verified_module(owner,owner.name,'instance')
    if ipc and not child and mode in ('start','background','rollback') and ipc.existing(home,show=mode!='background'):
        if mode=='rollback':
            raise RuntimeError('请在已打开的面板点击「退出」，再重新运行。')
        return
    os.chdir(Path(os.environ['SystemRoot'])/'System32' if child else home)
    sys.path.insert(0,str(release/'app'))
    import bridge,winfs
    load_cli_path(home,winfs)
    if mode=='rollback':
        if data['previous']==data['active']:raise RuntimeError('还没有可回退的上一个版本。')
        if not bridge.port_free():raise RuntimeError('请先关闭当前桥接面板。')
        if yes('切换到上一份已校验的程序？保留会话，数据格式不回退。'):
            activate(home,release)
            print(r'切换完成，请运行 %LOCALAPPDATA%\WBClaude\02-Start.cmd。')
        return
    if mode=='check':
        import preflight
        preflight.check(home)
        return
    if ipc and not child:
        ipc.launch(home,release,hidden=mode=='background')
        return
    import panel
    if ipc:panel.run(home,hidden=hidden)
    else:panel.run(home)
if __name__=='__main__':
    child=os.environ.pop('WB_PANEL_RELEASE',None)
    hidden=os.environ.pop('WB_PANEL_HIDDEN','0')=='1'
    try:execute(child,hidden)
    except KeyboardInterrupt:print('操作已取消。');sys.exit(1)
    except Exception as exc:
        if child and os.name=='nt':
            ctypes.windll.user32.MessageBoxW(None,'启动未完成。'+type(exc).__name__+'  '+str(exc)[:320]+
                '\n请运行 03-Check.cmd 诊断。','WorkBuddy × Claude Code',0x10)
            sys.exit(1)
        print('\n启动未完成。'+type(exc).__name__+'  '+str(exc)[:500],file=sys.stderr)
        if sys.argv[1:]==['check']:
            print('请保留错误所在行和 WB 错误码。请勿发送连接密钥。',file=sys.stderr)
        else:
            print('可双击解压目录里的 03-Check.cmd 诊断，或重跑 01-Setup.cmd。',file=sys.stderr)
        sys.exit(1)

