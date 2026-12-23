"""Interactive Windows removal of this user's bridge. Never traverse a project."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
from types import ModuleType

LAUNCHERS = ('01-Setup.cmd', '02-Start.cmd', '03-Check.cmd', '04-Rollback.cmd',
             '05-Background.cmd', '06-Uninstall.cmd')
STABLE = ('install.py', 'winfs.py', 'instance.py', 'uninstall.py')
DATA = ('connection.bin', 'cli-path.txt', 'cli-data', 'data')
MEDIA = re.compile(r'media-cpython-3\d{2}(?:-[a-f0-9]{12})?(?:\.old-[a-f0-9]{8})?')
VERSION = re.compile(r'[a-f0-9]{16}')
RETAINED = '.wb-retained.json'


def _helpers(bundle):
    """Use only the checked helper bytes. No installed CLI, Tk, pip or imports from CWD."""
    manifest = bundle/'manifest.json'
    if manifest.resolve(strict=True) != manifest or manifest.stat().st_size > 65536:
        raise ValueError('卸载清单异常。请从完整解压包运行 06-Uninstall.cmd。')
    files = json.loads(manifest.read_bytes())
    result = []
    for name in ('uninstall', 'winfs', 'instance'):
        key = 'app/'+name+'.py'
        path = bundle/key
        if path.resolve(strict=True) != path or path.stat().st_size > 500000:
            raise ValueError('卸载组件路径异常。')
        source = path.read_bytes()
        if hashlib.sha256(source).hexdigest() != files[key]:
            raise ValueError('卸载组件校验失败。请从完整解压包运行 06-Uninstall.cmd。')
        if name != 'uninstall':
            module = ModuleType('_wb_uninstall_'+name)
            module.__file__ = str(path)
            exec(compile(source, str(path), 'exec'), vars(module))
            result.append(module)
    return result


def _port_free():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(('127.0.0.1', 18468))
        return True
    except OSError:
        return False


def _receipt(info):
    return json.dumps({'owner':'WBClaude', 'v':1, 'folder':[info.st_dev, info.st_ino]}).encode()


def _ownership(home, fs, info):
    """Distinguish an installation, a retained profile and an unrelated folder."""
    names = set(fs.listing(home, private=True))
    if RETAINED in names and fs.read(home/RETAINED, 1024, private=True) != _receipt(info):
        raise ValueError('保留数据的目录标识不一致，未删除文件。')
    if 'manifest.json' in names:
        manifest = json.loads(fs.read(home/'manifest.json', 65536, private=True))
        key = 'app/uninstall.py'
        if (isinstance(manifest, dict) and LAUNCHERS[-1] in manifest and key in manifest and
                hashlib.sha256(fs.read(home/key, 500000, private=True)).hexdigest() == manifest[key]):
            return 'installed'
        raise ValueError('无法确认卸载入口归属，未删除文件。')
    if 'active.json' in names and 'releases' in names:
        config = json.loads(fs.read(home/'active.json', 4096, private=True))
        code = config.get('active') if isinstance(config, dict) else None
        if isinstance(code, str) and VERSION.fullmatch(code):
            raw = fs.read(home/'releases'/code/'manifest.json', 65536, private=True)
            if (hashlib.sha256(raw).hexdigest()[:16] == code and
                    {'app/bridge.py','app/install.py',LAUNCHERS[0]} <= set(json.loads(raw))):
                return 'installed'
    if RETAINED in names:
        return 'retained'
    return None


def _plan(home, fs, purge, retained):
    """Post-order list of existing objects. Never use a path supplied by a manifest."""
    result = []

    def record(p, directory=False):
        info = fs.secure(p, directory=directory, private=True)
        result.append((p, directory, info))

    def tree(p):
        info = p.lstat()
        if not stat.S_ISDIR(info.st_mode):
            record(p)
            return
        for name in fs.listing(p, private=True):
            tree(p/name)
        record(p, True)

    def members(folder, files):
        names = set(fs.listing(folder, private=True))
        for name in files:
            if name in names:
                record(folder/name)
        record(folder, True)

    names = set(fs.listing(home, private=True))
    if retained:
        names.intersection_update((*DATA, RETAINED))
    if 'releases' in names:
        versions = home/'releases'
        for name in fs.listing(versions, private=True):
            if not VERSION.fullmatch(name):
                continue
            release = versions/name
            contents = set(fs.listing(release, private=True))
            if 'manifest.json' not in contents:
                continue
            raw = fs.read(release/'manifest.json', 65536, private=True)
            if hashlib.sha256(raw).hexdigest()[:16] != name:
                raise ValueError('安装版本清单已变化，未执行删除。')
            files = json.loads(raw)
            if not isinstance(files, dict) or 'app/install.py' not in files:
                raise ValueError('安装清单不完整，未执行删除。')
            if 'app' in contents:
                app = release/'app'
                for item in fs.listing(app, private=True):
                    if 'app/'+item in files and re.fullmatch(r'[a-z0-9_]+\.py', item):
                        record(app/item)
                record(app, True)
            members(release, (*LAUNCHERS, '先读我.txt', 'manifest.json'))
        record(versions, True)
    for name in names:
        if MEDIA.fullmatch(name):
            directory = home/name
            for part in fs.listing(directory, private=True):
                if part in {'PIL', 'pypdf', 'pillow.libs'} or re.fullmatch(
                        r'(pillow|pypdf)-[\w.]+\.dist-info', part):
                    tree(directory/part)
            record(directory, True)
    if purge:
        for name in DATA:
            if name not in names:
                continue
            if name in ('cli-data', 'data'):
                directory = home/name
                for part in fs.listing(directory, private=True):
                    if part in ('state', 'events.jsonl'):
                        tree(directory/part)
                    elif part == '验收项目':
                        record(directory/part, True)  # Only when empty.
                record(directory, True)
            else:
                record(home/name)
    for name in ('check.txt', 'active.json', '先读我.txt', *LAUNCHERS[:-1]):
        if name in names:
            record(home/name)
    if 'app' in names:
        members(home/'app', STABLE)
    for name in ('manifest.json', LAUNCHERS[-1]):
        if name in names:
            record(home/name)
    if purge and RETAINED in names:
        record(home/RETAINED)
    return result


def _delete(plan, fs):
    # The Windows guard holds ancestor handles without FILE_SHARE_DELETE.
    # Revalidate immediately before removing each exact name. No recursive delete.
    for path, directory, before in plan:
        with fs._chain(path):
            now = fs.secure(path, directory=directory, private=True)
            if not os.path.samestat(before, now) or (
                    not directory and fs.signature(now) != fs.signature(before)):
                raise PermissionError('文件在卸载期间被替换，已停止。')
            if directory:
                if not fs.listing(path, private=True):
                    path.rmdir()
            else:
                path.unlink()


def run(home, fs, ipc, port_free):
    if home.name != 'WBClaude' or not home.is_absolute() or '..' in home.parts:
        raise ValueError('不是当前用户的桥接目录。')
    if not os.path.lexists(home):
        print('未找到本机桥接，无需卸载。')
        return False
    identity = fs.secure(home, directory=True, private=True)
    owner = _ownership(home, fs, identity)
    if not owner:
        print('未找到可核实的桥接安装记录，未删除文件。')
        return False
    print('WorkBuddy × Claude Code  |  卸载本机桥接')
    print('范围  '+str(home))
    print('1  普通卸载    删除程序、历史版本、诊断和专用组件，保留连接密钥、配置和桥接会话。')
    print('2  彻底卸载    另删除上述密钥、配置和桥接会话，删除后无法恢复。')
    print('不会卸载其他软件，也不会删除项目、WorkBuddy 设置和 Claude Code 自己的会话。')
    choice = input('选择 1 或 2，直接回车取消  ').strip()
    if choice not in ('1', '2'):
        print('已取消卸载，未发送退出请求。')
        return False
    purge = choice == '2'
    label = '彻底卸载并删除桥接数据' if purge else '普通卸载并保留桥接数据'
    if input('将停止桥接并中断当前任务。确认'+label+'吗？ [y/N]  ').strip().lower() not in ('y', 'yes'):
        print('已取消卸载，未发送退出请求。')
        return False
    print('正在等待本用户的桥接退出…', flush=True)
    with ipc.shutdown(home, port_free):
        if not port_free():
            raise RuntimeError('端口仍被占用，未删除文件。')
        if not os.path.samestat(identity, fs.secure(home, directory=True, private=True)):
            raise PermissionError('安装目录已被替换。')
        if _ownership(home, fs, identity) != owner:
            raise RuntimeError('安装版本已变化，未删除文件。')
        plan = _plan(home, fs, purge, owner == 'retained')
        if not plan:
            print('未找到需要删除的桥接文件。')
            return False
        if not purge and any(os.path.lexists(home/name) for name in DATA) and not os.path.lexists(home/RETAINED):
            with os.fdopen(os.open(home/RETAINED, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                                    getattr(os, 'O_BINARY', 0), 0o600), 'wb') as handle:
                handle.write(_receipt(identity))
        _delete(plan, fs)
        left = set(fs.listing(home, private=True))
        if not left:
            with fs._chain(home):
                if not os.path.samestat(identity, home.lstat()):
                    raise PermissionError('安装目录已被替换。')
                home.rmdir()
        elif purge or left.difference((*DATA, RETAINED)):
            print('已保留未识别的文件，请自行检查安装目录。')
    print('已完成'+label+'。本用户的桥接已停止，18468 端口已释放。')
    if purge:
        print('如不再使用，可在 WorkBuddy 设置中移除自定义模型。')
    return True


def main():
    if os.name != 'nt' or sys.version_info < (3, 12) or sys.maxsize <= 2**32:
        raise RuntimeError('请使用 Windows 64 位 Python 3.12 或更高版本。')
    if ctypes.windll.shell32.IsUserAnAdmin():
        raise PermissionError('请用原 Windows 账号双击运行，勿以管理员身份运行。')
    # Do not accept a target path from command-line arguments or package data.
    path = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x1c, None, 0, path) != 0:
        raise RuntimeError('无法核验本机用户目录。')
    root = Path(path.value)
    if (not root.is_absolute() or not re.fullmatch('[a-zA-Z]:', root.drive)
            or root != Path(os.environ['LOCALAPPDATA']) or root.resolve(strict=True) != root):
        raise ValueError('请从原 Windows 用户的本机目录运行。')
    bundle = Path(__file__).resolve().parents[1]
    fs, ipc = _helpers(bundle)
    run(root/'WBClaude', fs, ipc, _port_free)


if __name__ == '__main__':
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print('卸载已中止。')
        sys.exit(1)
    except Exception as exc:
        print('卸载未完成。'+str(exc)[:400]+' 请从完整解压包重试。', file=sys.stderr)
        sys.exit(1)
    finally:
        if sys.stdin.isatty():
            try:
                input('按回车关闭窗口。')
            except (EOFError, KeyboardInterrupt):
                pass
