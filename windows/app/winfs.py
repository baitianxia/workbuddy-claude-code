"""Filesystem primitives for the native Windows WorkBuddy bridge, stdlib only.

Validate the target through an open handle and hold the directory chain during
reads. Never change a user's ACLs. The Unix branch is for regression tests.
"""
from contextlib import contextmanager, ExitStack, suppress
from pathlib import Path, PureWindowsPath
import os
import re
import stat

_WIN = os.name == 'nt'
_DEV = re.compile(r'(?i)^(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|CLOCK\$|(?:COM|LPT)[0-9¹²³])$')


def checked_windows_path(path):
    """Permit only a normal local absolute path. No UNC, ADS or DOS aliases."""
    p = PureWindowsPath(path)
    if (not p.is_absolute() or not re.fullmatch(r'[A-Za-z]:', p.drive)
            or len(p.parts) < 2 or len(str(p)) > 32000):
        raise ValueError('需要本机盘符下的独立目录或文件，不能使用网络路径。')
    for part in p.parts[1:]:
        if (part in ('.', '..') or part.endswith(('.', ' ')) or not part.isprintable()
                or any(ch in part for ch in ':*?"<>|')
                or _DEV.fullmatch(part.split('.')[0].rstrip())):
            raise ValueError('文件名包含 Windows 保留字符、设备名或数据流。')
    return p


def signature(s):
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _identity(s):
    return f'{s.st_dev}.{s.st_ino}'


def _deny(code='PATH-IDENTITY'):
    reason = {
        'ACL-OWNER': '当前用户不是该文件或目录的所有者。',
        'ACL-NULL': '文件或目录没有访问控制列表。',
        'ACL-ACE': '无法安全识别一条访问权限规则。',
        'ACL-WRITE': '其他账户具有写入、删除或修改权限的能力。',
        'ACL-READ': '其他账户可以读取私有数据。',
        'PATH-LINK': '路径包含链接或重解析点。',
        'PATH-DISK': '请使用本机固定磁盘。',
        'PATH-IDENTITY': '文件类型或路径身份校验未通过。'
    }[code]
    raise PermissionError(f'[WB-{code}] {reason}')


def _name(path):
    p = Path(path)
    if not p.is_absolute() or '..' in p.parts or p == p.parent:
        _deny()
    if _WIN:
        checked_windows_path(p)
    return p


def _kind(info, directory):
    if getattr(info, 'st_file_attributes', 0) & 0x400:
        _deny('PATH-LINK')
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            _deny()
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        _deny()


if _WIN:
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt
    _kernel = c.WinDLL('kernel32', use_last_error=True)
    _advapi = c.WinDLL('advapi32', use_last_error=True)
    _P = c.c_void_p
    _D = w.DWORD
    _H = w.HANDLE
    _PP = c.POINTER(_P)
    _PD = c.POINTER(_D)

    def _fn(lib, name, result, *args):
        fn = getattr(lib, name)
        fn.argtypes = args
        fn.restype = result
        return fn

    _open = _fn(_kernel, 'CreateFileW', _H, w.LPCWSTR, _D, _D, _P, _D, _D, _H)
    _close = _fn(_kernel, 'CloseHandle', w.BOOL, _H)
    _attr = _fn(_kernel, 'GetFileInformationByHandleEx', w.BOOL, _H, c.c_int, _P, _D)
    _filetype = _fn(_kernel, 'GetFileType', _D, _H)
    _drive = _fn(_kernel, 'GetDriveTypeW', w.UINT, w.LPCWSTR)
    _process = _fn(_kernel, 'GetCurrentProcess', _H)
    _token = _fn(_advapi, 'OpenProcessToken', w.BOOL, _H, _D, _PP)
    _tokeninfo = _fn(_advapi, 'GetTokenInformation', w.BOOL, _H, c.c_int, _P, _D, _PD)
    _getsec = _fn(_advapi, 'GetSecurityInfo', _D, _H, c.c_int, _D, _PP, _PP, _PP, _PP, _PP)
    _freesec = _fn(_kernel, 'LocalFree', _P, _P)
    _sidsize = _fn(_advapi, 'GetLengthSid', _D, _P)
    _validsid = _fn(_advapi, 'IsValidSid', w.BOOL, _P)
    _wellknown = _fn(_advapi, 'IsWellKnownSid', w.BOOL, _P, c.c_int)
    _getace = _fn(_advapi, 'GetAce', w.BOOL, _P, _D, _PP)
    _move = _fn(_kernel, 'MoveFileExW', w.BOOL, w.LPCWSTR, w.LPCWSTR, _D)
    _BAD = _P(-1).value
    _LONG = '\\\\?\\'

    def _check(result):
        if not result:
            raise c.WinError(c.get_last_error())

    def _sid_bytes(addr):
        if not addr or not _validsid(addr):
            _deny()
        return c.string_at(addr, _sidsize(addr))

    def _current_user():
        token = _H()
        _check(_token(_process(), 8, c.byref(token)))
        try:
            n = _D()
            _tokeninfo(token, 1, None, 0, c.byref(n))
            if not 0 < n.value < 65536:
                _deny()
            buf = c.create_string_buffer(n.value)
            _check(_tokeninfo(token, 1, buf, len(buf), c.byref(n)))
            return _sid_bytes(_P.from_buffer(buf).value)
        finally:
            _close(token)

    _USER = _current_user()

    def _access(h, private):
        owner, acl, desc = _P(), _P(), _P()
        # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
        error = _getsec(h, 1, 5, c.byref(owner), None, c.byref(acl), None, c.byref(desc))
        if error:
            raise c.WinError(error)
        try:
            if _sid_bytes(owner.value) != _USER:
                _deny('ACL-OWNER')
            if not acl.value:
                _deny('ACL-NULL')
            # CPython mkdir(0o700) grants OWNER RIGHTS (S-1-3-4). This SID
            # denotes this object's owner, already verified above, not CREATOR OWNER.
            owner_rights = bytes.fromhex('010100000000000304000000')
            # DELETE, WRITE_DAC, WRITE_OWNER, GENERIC_ALL, GENERIC_WRITE,
            # write, append, write extended attributes, delete child, set attributes.
            write_rights = 0x500D0156
            rights = write_rights
            if private:
                rights |= 0x80000001  # GENERIC_READ and read/list contents
            count = w.WORD.from_address(acl.value + 4).value
            for i in range(count):
                ptr = _P()
                _check(_getace(acl, i, c.byref(ptr)))
                kind, flags = c.string_at(ptr, 2)
                if flags & 8 or kind in (1, 6, 10, 12):  # inherit-only or deny
                    continue
                if kind != 0 or w.WORD.from_address(ptr.value + 2).value < 16:
                    _deny('ACL-ACE')
                mask = _D.from_address(ptr.value + 4).value
                if not mask & rights:
                    continue
                sid = ptr.value + 8
                if _sid_bytes(sid) in (_USER, owner_rights) or _wellknown(sid, 22) or _wellknown(sid, 26):
                    continue  # LocalSystem and built-in Administrators
                _deny('ACL-WRITE' if mask & write_rights else 'ACL-READ')
        finally:
            _freesec(desc)

    def _winopen(p, directory, mode, private):
        # 0x02000000 BACKUP_SEMANTICS | 0x00200000 OPEN_REPARSE_POINT.
        # No FILE_SHARE_DELETE. Never follow the last name of this open.
        access = 0x80 | (0 if mode == 'parent' else 0x20000)
        if mode == 'read':
            access |= 0x80000000
        elif mode == 'lock':
            access |= 0xC0000000
        elif mode == 'append':
            access |= 4
        h = _open(_LONG + str(p), access, 3, None,
                  4 if mode in ('lock', 'append') else 3, 0x02200000, None)
        if h == _BAD:
            raise c.WinError(c.get_last_error())
        try:
            data = (_D * 2)()
            _check(_attr(h, 9, data, c.sizeof(data)))  # FileAttributeTagInfo
            if data[0] & 0x400:
                _deny('PATH-LINK')
            if _filetype(h) != 1 or bool(data[0] & 16) != directory:
                _deny()
            if mode != 'parent':
                _access(h, private)
            return h
        except BaseException:
            _close(h)
            raise

    @contextmanager
    def _chain(path):
        if _drive(path.anchor) != 3:  # DRIVE_FIXED, no mapped shares
            _deny('PATH-DISK')
        with ExitStack() as stack:
            for parent in reversed(path.parents):
                if parent != parent.parent:
                    stack.callback(_close, _winopen(parent, True, 'parent', False))
            yield

    def _openfd(path, mode, private):
        h = _winopen(path, False, mode, private)
        try:
            flags = {'read': os.O_RDONLY, 'lock': os.O_RDWR,
                     'append': os.O_WRONLY | os.O_APPEND}[mode]
            return msvcrt.open_osfhandle(h, os.O_BINARY | os.O_NOINHERIT | flags)
        except BaseException:
            _close(h)
            raise
else:
    @contextmanager
    def _chain(path):
        # The regression sandbox can open the private project directory but
        # not arbitrary ancestors. Validate the canonical parent before open.
        parent = path.parent
        if parent.resolve(strict=True) != parent:
            _deny()
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(os.fstat(fd), parent.lstat()):
                _deny()
            yield fd
        finally:
            os.close(fd)


def _inspect(p, directory, private, fd):
    info = p.lstat()
    _kind(info, directory)
    if p.resolve(strict=True) != p:
        _deny()
    if not _WIN:
        if not os.path.samestat(os.fstat(fd), info):
            _deny()
        if info.st_uid != os.getuid() or info.st_mode & (0o077 if private else 0o022):
            _deny()
    return info


@contextmanager
def _guard(path, directory=False, private=False, mode='meta'):
    p = _name(path)
    if directory and mode != 'meta':
        _deny()
    with _chain(p) as parent, ExitStack() as stack:
        if _WIN:
            if mode == 'meta':
                fd = _winopen(p, directory, mode, private)
                stack.callback(_close, fd)
            else:
                fd = _openfd(p, mode, private)
                stack.callback(os.close, fd)
        else:
            flags = os.O_NOFOLLOW | os.O_NONBLOCK
            flags |= {'read': os.O_RDONLY, 'meta': os.O_RDONLY, 'lock': os.O_RDWR | os.O_CREAT,
                      'append': os.O_WRONLY | os.O_CREAT | os.O_APPEND}[mode]
            if directory:
                flags |= os.O_DIRECTORY
            fd = os.open(p.name, flags, 0o600, dir_fd=parent)
            stack.callback(os.close, fd)
        info = _inspect(p, directory, private, fd)
        yield fd, info
        if mode == 'read' and signature(_inspect(p, False, private, fd)) != signature(info):
            _deny()


def secure(path, directory=False, private=False):
    with _guard(path, directory, private) as (_, info):
        return info


def listing(path, private=False):
    """Collect one level while the directory chain is pinned."""
    p = _name(path)
    with _guard(p, True, private) as (handle, _):
        return os.listdir(p if _WIN else handle)


@contextmanager
def scan(path):
    p = _name(path)
    with _guard(p, True) as (handle, _):
        with os.scandir(p if _WIN else handle) as entries:
            yield entries


@contextmanager
def reading(path, private=False, expected=None, parent_pin=None):
    p = _name(path)
    with _guard(p, private=private, mode='read') as (fd, info):
        if expected is not None and tuple(expected) != signature(info):
            _deny()
        if parent_pin is not None and _identity(p.parent.lstat()) != parent_pin:
            _deny()
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            yield stream, info


def read(path, limit, private=False, expected=None, parent_pin=None):
    with reading(path, private, expected, parent_pin) as (stream, info):
        if not 0 <= info.st_size <= limit:
            _deny()
        raw = stream.read(limit + 1)
        if len(raw) != info.st_size:
            _deny()
        return raw


def append_record(path, data):
    with _guard(path, private=True, mode='append') as (fd, _):
        if os.write(fd, data) != len(data):
            raise OSError('记录未写入。')


def open_lock(path):
    with _guard(path, private=True, mode='lock') as (fd, _):
        return os.dup(fd)


def lock(fd):
    if _WIN:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError('目录已被占用。') from exc
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def commit(tmp, target):
    """Replace a record only after its temp file has been flushed and closed."""
    src, dst = _name(tmp), _name(target)
    if src.parent != dst.parent:
        _deny()
    with _guard(dst.parent, True, True) as (handle, _):
        secure(src, private=True)
        if _WIN:
            # REPLACE_EXISTING | WRITE_THROUGH. Directory fsync is POSIX-only.
            _check(_move(_LONG + str(src), _LONG + str(dst), 9))
        else:
            os.replace(src, dst)
            os.fsync(handle)


def target(folder, raw):
    """Validate local file names before touching paths supplied by an agent."""
    folder = _name(folder)
    arg = Path(raw)
    if _WIN and (arg.drive or arg.root) and not arg.is_absolute():
        _deny()
    p = _name(folder / arg)
    if p != folder and folder not in p.parents:
        _deny()
    # Reparse points and 8.3 aliasing must be checked before tool approval.
    parent = p
    while not os.path.lexists(parent):
        if parent == folder:
            _deny()
        parent = parent.parent
    secure(parent, directory=parent.is_dir())
    return p


def cwd_matches(value, folder):
    if not _WIN:
        return value == str(folder)
    try:
        return checked_windows_path(value) == checked_windows_path(folder)
    except (TypeError, ValueError):
        return False
