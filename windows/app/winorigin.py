"""Windows-only local WorkBuddy peer and project verification, no network calls."""
from contextlib import contextmanager
import ctypes
import hashlib
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import socket
import struct
import subprocess

_LOOPBACK = '127.0.0.1'
_IP = socket.inet_aton(_LOOPBACK)
_V6 = b'\0' * 10 + b'\xff\xff' + _IP
_UID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
_RID = re.compile(r'[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
_DIR_ERROR = (OSError, ValueError, TypeError, RuntimeError, AttributeError, KeyError)
_INVALID = re.compile(r'[:<>|"?*' + chr(96) + r'\x00-\x1f]|[. ]$')
_RESERVED = re.compile(r'(?i)(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)(?:\.|$)')


def windows_path(value):
    """Lexical normalization only: a drive or share path without DOS aliases."""
    if not isinstance(value, str) or not value.isprintable() or len(value) > 32000:
        return None
    name = value.replace('/', '\\')
    share = re.match(r'^\\\\[^\\?.][^\\]*\\[^\\]+', name)
    head = share[0] if share else name[:2]
    if not share and not re.match(r'^[a-zA-Z]:\\', name):
        return None
    parts = name[len(head):].strip('\\')
    for part in parts.split('\\') if parts else ():
        if not part or part in ('.', '..') or _INVALID.search(part) or _RESERVED.match(part) or len(part) > 255:
            return None
    return (head if share else head.upper()) + '\\' + parts


def project_meta(body, *, query_prefix=None):
    """Only inspect the system envelope and the first pre-query user_info header."""
    messages = body['messages']
    first = messages[0]
    if first.get('role') != 'system' or not isinstance(first.get('content'), str):
        return None
    system = re.findall(r'(?m)^<env>\r?\nWorking directory: ([^\r\n]*)\r?$', first['content'])
    user = next((m for m in messages if m.get('role') == 'user'), {}).get('content')
    if isinstance(user, list):
        user = ''.join(t['text'] for t in user if isinstance(t, dict)
                       and t.get('type') in ('text','input_text') and isinstance(t.get('text'), str))
    folders = []
    if isinstance(user, str) and (query_prefix or '<user_query>' in user):
        pre = query_prefix(user) if query_prefix else user.partition('<user_query>')[0]
        if '<user_info>' in pre:
            if pre.count('<user_info>') != 1 or pre.count('</user_info>') != 1 or pre.find('<user_info>') >= 256:
                return None
            info = re.search(r'<user_info>\s*(.*?)</user_info>', pre, re.S)
            if not info:
                return None
            folders = re.findall(r'(?m)^Workspace Folder: ([^\r\n]*)\r?$', info[1])
    if len(system) > 1 or len(folders) > 1:
        return None
    paths = [windows_path(x) for x in system + folders]
    if not paths or any(not x or ntpath.normcase(x) != ntpath.normcase(paths[0]) for x in paths):
        return None
    return paths[0]


def _pids(blob, src_port, dst_port, *, ipv6=False):
    """Decode TCP_TABLE_OWNER_PID_ALL; match only the connected client half."""
    row = struct.Struct('<16sII16sIIII' if ipv6 else '<I4sI4sII')
    addr = _V6 if ipv6 else _IP
    count, = struct.unpack_from('<I', blob)
    if len(blob) < 4 + row.size * count:
        raise ValueError('TCP 表不完整')
    found = set()
    for i in range(count):
        vals = row.unpack_from(blob, 4 + i * row.size)
        if ipv6:
            src, _, sport, dst, _, dport, state, pid = vals
        else:
            state, src, sport, dst, dport, pid = vals
        if (state == 5 and src == dst == addr and pid > 0
                and socket.ntohs(sport & 65535) == src_port
                and socket.ntohs(dport & 65535) == dst_port):
            found.add(pid)
    return found


def _tcp_table(family):
    from ctypes import wintypes as wt
    read = ctypes.WinDLL('iphlpapi', use_last_error=True).GetExtendedTcpTable
    read.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD), wt.BOOL, wt.ULONG, wt.DWORD, wt.ULONG]
    read.restype = wt.DWORD
    size = wt.DWORD(65536)
    for _ in range(4):
        if not 4 <= size.value <= 32 * 1024 * 1024:
            break
        buffer = ctypes.create_string_buffer(size.value)
        code = read(buffer, ctypes.byref(size), False, family, 5, 0)
        if code == 0:
            return buffer.raw[:size.value]
        if code != 122:  # ERROR_INSUFFICIENT_BUFFER
            raise OSError(code, 'Windows 无法核对本机连接')
    raise OSError('TCP 表读取失败')


def _owner(port, target):
    pids = _pids(_tcp_table(socket.AF_INET), port, target)
    if not pids:  # Some runtimes use an IPv4-mapped IPv6 client socket.
        pids = _pids(_tcp_table(socket.AF_INET6), port, target, ipv6=True)
    return pids.pop() if len(pids) == 1 else None


@contextmanager
def _image_for_same_user(pid):
    """Keep the process object alive while verifying its image and rechecking TCP ownership."""
    from ctypes import wintypes as wt
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    a = ctypes.WinDLL('advapi32', use_last_error=True)
    ptr = ctypes.POINTER
    byref = ctypes.byref
    def api(lib, name, result, *args):
        func = getattr(lib, name)
        func.argtypes, func.restype = args, result
        return func

    close = api(k, 'CloseHandle', wt.BOOL, wt.HANDLE)
    current = api(k, 'GetCurrentProcess', wt.HANDLE)
    op = api(k, 'OpenProcess', wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    image = api(k, 'QueryFullProcessImageNameW', wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR, ptr(wt.DWORD))
    token = api(a, 'OpenProcessToken', wt.BOOL, wt.HANDLE, wt.DWORD, ptr(wt.HANDLE))
    read = api(a, 'GetTokenInformation', wt.BOOL, wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ptr(wt.DWORD))
    equal = api(a, 'EqualSid', wt.BOOL, ctypes.c_void_p, ctypes.c_void_p)
    def user(handle):
        value, n = wt.HANDLE(), wt.DWORD()
        if not token(handle, 0x0008, byref(value)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            read(value, 1, None, 0, byref(n))  # TokenUser
            if not ctypes.sizeof(ctypes.c_void_p) <= n.value <= 65536:
                raise OSError('无法读取用户标识')
            data = ctypes.create_string_buffer(n.value)
            if not read(value, 1, data, n.value, byref(n)):
                raise ctypes.WinError(ctypes.get_last_error())
            return data  # TOKEN_USER starts with SID_AND_ATTRIBUTES.Sid
        finally:
            close(value)

    process = op(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ours, peer = user(current()), user(process)
        if not equal(ctypes.c_void_p.from_buffer(ours), ctypes.c_void_p.from_buffer(peer)):
            raise PermissionError('进程用户不同')
        name, n = ctypes.create_unicode_buffer(32768), wt.DWORD(32768)
        if not image(process, 0, name, byref(n)):
            raise ctypes.WinError(ctypes.get_last_error())
        yield Path(name.value)
    finally:
        close(process)


# Constant code, no interpolated values. The image path is passed as a literal,
# never as a PowerShell command or wildcard. Only the system module path is used.
_VERIFY = r"""
$ErrorActionPreference='Stop'
$p=$env:WB_ORIGIN_IMAGE
Import-Module -Name ($PSHOME + '\Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1') -ErrorAction Stop
$s=Microsoft.PowerShell.Security\Get-AuthenticodeSignature -LiteralPath $p
if ($null -eq $s -or $s.Status -ne 'Valid' -or $null -eq $s.SignerCertificate) { exit 10 }
$n=$s.SignerCertificate.GetNameInfo([System.Security.Cryptography.X509Certificates.X509NameType]::SimpleName,$false)
if ($n -notin @('Tencent Technology (Shenzhen) Company Limited','Tencent Technology(Shenzhen) Company Limited')) { exit 11 }
if ([System.Diagnostics.FileVersionInfo]::GetVersionInfo($p).ProductName -ne 'WorkBuddy') { exit 12 }
exit 0
"""
_last_signed = None
_VERSION = re.compile(r'(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}(?:\.(?:0|[1-9][0-9]{0,9}))?')


def _image_layout(path):
    # In a versioned installation the root executable is just a launcher.
    # Always verify the actual process image, not the neighbouring launcher.
    if not path.is_absolute() or '..' in path.parts:
        return None
    if path.name.casefold() == 'workbuddy.exe':
        return 'legacy'
    if (path.name.casefold() == 'workbuddy-app.exe'
            and path.parent.parent.name.casefold() == 'versions'
            and _VERSION.fullmatch(path.parent.name)):
        return 'versioned'
    return None


def _authenticode(path):
    folder = ctypes.create_unicode_buffer(32768)
    if not 0 < ctypes.WinDLL('kernel32').GetSystemDirectoryW(folder, len(folder)) < len(folder):
        raise OSError('无法定位 Windows 系统目录')
    system = Path(folder.value)
    shell = system / 'WindowsPowerShell' / 'v1.0'
    env = {k:os.environ[k] for k in ('TEMP','TMP','USERPROFILE','LOCALAPPDATA','APPDATA','ProgramFiles')
           if k in os.environ}
    env.update(WB_ORIGIN_IMAGE=str(path), SystemRoot=str(system.parent), WINDIR=str(system.parent),
               PATH=str(system), PSModulePath=str(shell / 'Modules'))
    result = subprocess.run([str(shell / 'powershell.exe'), '-NoLogo', '-NoProfile',
                             '-NonInteractive', '-Command', _VERIFY],
                            env=env, cwd=system, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode


def _signature_status(path):
    global _last_signed
    if not _image_layout(path):
        return 'image'
    def stamp():
        st = path.lstat()
        if (not path.is_file() or getattr(st, 'st_file_attributes', 0) & 0x0400
                or path.resolve(strict=True) != path):
            raise OSError('程序路径异常')
        return (path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    try:
        before = stamp()
    except _DIR_ERROR:
        return 'path'
    if _last_signed == before:
        return 'workbuddy'
    try:
        code = _authenticode(path)
    except (OSError, subprocess.SubprocessError, ctypes.ArgumentError):
        return 'verifier'
    if type(code) is not int or code != 0:
        return {10:'signature', 11:'publisher', 12:'product'}.get(code, 'verifier')
    try:
        if stamp() != before:
            return 'path'
    except _DIR_ERROR:
        return 'path'
    # Valid for as long as the file is the same. The check starts PowerShell
    # and reads the whole program, too slow to repeat in front of a message.
    _last_signed = before
    return 'workbuddy'


def peer_install(h, target):
    if os.name != 'nt':
        return 'platform'
    try:
        peer = h.client_address
        if not (peer[0] == _LOOPBACK and type(peer[1]) is int and 0 < peer[1] <= 65535
                and h.connection.getsockname() == (_LOOPBACK, target)
                and h.connection.getpeername() == peer):
            return 'socket'
        pid = _owner(peer[1], target)
        if not pid:
            return 'peer'
        with _image_for_same_user(pid) as path:
            status = _signature_status(path)
            if status != 'workbuddy':
                return status
            if _owner(peer[1], target) != pid or h.connection.getpeername() != peer:
                return 'socket'
        return 'workbuddy'
    except PermissionError:
        return 'account'
    except _DIR_ERROR + (subprocess.SubprocessError, struct.error, ctypes.ArgumentError):
        return 'unverified'


def _strict_pairs(items):
    data = {}
    for key, value in items:
        if key in data:
            raise ValueError('重复字段')
        data[key] = value
    return data


def _has_task(root, sid, secure):
    """WorkBuddy 5.13 stores task state in workspace/sessions/<sid>."""
    ws = root.parent / 'workspace'
    secure(ws, directory=True)
    for parent in (ws / 'sessions', ws):
        try:
            if parent != ws:
                secure(parent, directory=True)
            secure(parent / sid, directory=True)
            return True
        except FileNotFoundError:
            continue
    return False


def task_record(root, sid, secure):
    """Find the one WorkBuddy history file of a task. Never follow a link."""
    projects = root.parent / 'projects'
    secure(projects, directory=True)
    record = None
    with os.scandir(projects) as entries:
        for index, entry in enumerate(entries):
            if index >= 8192:
                return None
            if not entry.is_dir(follow_symlinks=False):
                continue
            candidate = projects / entry.name / (sid + '.jsonl')
            if not os.path.lexists(candidate):
                continue
            try:
                secure(candidate.parent, directory=True)
            except _DIR_ERROR:
                continue
            if record is not None:
                return None
            record = candidate
    return record


def record_tail(path, limit):
    """Read complete lines from the end of a growing record."""
    import winfs
    # WorkBuddy owns this file and must be able to replace it while it is read.
    with winfs.reading(path, shared=True) as (stream, info):
        start = max(0, info.st_size - limit)
        if start:
            stream.seek(start-1)
            stream.readline(limit+1)
        return stream.read(info.st_size - stream.tell())


def _task_request(root, sid, rid, meta, secure):
    """Check an exact local request when its file tree is not yet available.

    A new task can receive an approval before WorkBuddy saves a tree. Its
    project history already has the user request with a server-supplied cwd.
    Never infer a path from a group name, chat text or a previous request.
    """
    record = task_record(root, sid, secure)
    if record is None:
        return False

    # Bound local I/O even on an old project. Only parse complete user records
    # containing this request ID. No content field is used, copied or logged.
    found = False
    needle = rid.encode('ascii')
    for line in record_tail(record, 4 * 1024 * 1024).splitlines(keepends=True):
        if needle not in line or not line.endswith(b'\n'):
            continue
        row = json.loads(line, object_pairs_hook=_strict_pairs)
        if row.get('type') != 'message' or row.get('role') != 'user':
            continue
        provider = row.get('providerData')
        if (not isinstance(provider, dict) or provider.get('startsNewUserRequest') is not True
                or provider.get('conversationRequestId') != rid):
            continue
        cwd = windows_path(row.get('cwd'))
        if (row.get('sessionId') != sid or not cwd or
                PureWindowsPath(cwd) != PureWindowsPath(meta)):
            return False
        found = True
    return found


def _manifest(root, sid, rid, meta, secure, read):
    """Bind only this task and request. A conflicting tree always fails closed."""
    if not _has_task(root, sid, secure):
        return False
    try:
        secure(root, directory=True)
        raw = read(root/(sid + '.json'), 2**20)
    except FileNotFoundError:
        return _task_request(root, sid, rid, meta, secure)
    m = json.loads(raw, object_pairs_hook=_strict_pairs)
    if type(m) != dict or type(m.get('version')) != int or m.get('version') != 1:
        return False
    rows = m['requests']
    if not isinstance(rows, dict):
        return False
    if rid not in rows:
        return _task_request(root, sid, rid, meta, secure)
    tree = rows[rid]['tree']
    if not isinstance(tree, str) or not re.fullmatch('[0-9a-f]{64}', tree):
        return False
    raw = read(root/'trees'/(tree + '.json'), 16*1024*1024)
    if hashlib.sha256(raw).hexdigest() != tree:
        return False
    nodes = json.loads(raw, object_pairs_hook=_strict_pairs)
    if not isinstance(nodes, list):
        return False
    if not nodes:
        return _task_request(root, sid, rid, meta, secure)
    base = PureWindowsPath(meta)
    for node in nodes:
        name = node['name']
        if not isinstance(name, str) or not name or name in ('.','..') or '\\' in name or '/' in name:
            return False
        actual = windows_path(node['path'])
        if not actual or PureWindowsPath(actual) != base / name:
            return False
    return True


def project_root(meta):
    """The folder WorkBuddy selected. What happens in it is up to Claude Code."""
    if not windows_path(meta):
        return None
    try:
        path = Path(meta)
        return path if path.is_absolute() and path.is_dir() else None
    except _DIR_ERROR:
        return None


_REASONS = {
    'session': ('WB01', '任务编号格式不受支持，请在主聊天框新建任务。'),
    'request': ('WB02', '请求编号格式不受支持，请在主聊天框新建任务。'),
    'key': ('WB03', '请从面板重新复制连接密钥到 API Key 栏。'),
    'socket': ('WB04', '本机连接已改变，请重新发送。'),
    'peer': ('WB05', '无法确定本机连接的进程。请检查本地代理。'),
    'account': ('WB06', '无法核对进程用户。请用同一 Windows 账号以普通权限运行两端。'),
    'image': ('WB07', '未识别发出请求的程序。请使用官方 WorkBuddy 并直连本机地址。'),
    'path': ('WB08', '程序文件路径异常或文件刚被更新。请退出并重开 WorkBuddy。'),
    'signature': ('WB09', 'Windows 未确认客户端数字签名有效。请检查系统时间和官方安装包。'),
    'publisher': ('WB10', '客户端签名的发布者不符合要求。请核对官方安装包。'),
    'product': ('WB11', '已签名程序的产品名与 WorkBuddy 不一致。'),
    'verifier': ('WB12', 'Windows 签名检查未能运行或超时。请运行 03-Check.cmd。'),
    'unverified': ('WB13', '未能读取客户端进程信息。请运行 03-Check.cmd。'),
}


def identity_hint(reason):
    code, tip = _REASONS.get(reason, _REASONS['unverified'])
    return '身份核验失败（'+code+'）。'+tip


def desktop_request(sid, rid, requested, out, bridge, *, peer, root, manifests, secure, read):
    """Only a signed WorkBuddy request may receive controls. A folder needs a separate proof."""
    if not isinstance(sid, str) or not _UID.fullmatch(sid):
        return False, None, identity_hint('session')
    if not isinstance(rid, str) or not _RID.fullmatch(rid):
        return False, None, identity_hint('request')
    try:
        handler = out.h
        if len(handler.server.key) < 24 or not handler.allowed():
            return False, None, identity_hint('key')
        status = peer(handler)
        if status != 'workbuddy':
            return False, None, identity_hint(status)
    except _DIR_ERROR:
        return False, None, identity_hint('unverified')
    try:
        requested = windows_path(requested)
        if not requested:
            return True, None, '未取得工作目录。请在 WorkBuddy 新建任务，点击「选择分组」→「选择本地文件夹」。'
        if not _manifest(manifests, sid, rid, requested, secure, read):
            return True, None, '无法确认本次请求的工作目录。请在 WorkBuddy 新建任务，通过「选择分组」选择本地文件夹。'
        folder = root(requested, bridge)
        if not folder:
            return True, None, '这个文件夹打不开。请确认文件夹还在，或在 WorkBuddy 新建任务重新选择。'
        return True, str(folder), ''
    except _DIR_ERROR:
        return True, None, '任务记录无法核对。请在 WorkBuddy 新建任务，通过「选择分组」选择本地文件夹。'

