"""Windows path validation, kept independent of the host for regression checks."""
import re
from pathlib import PureWindowsPath
_DEVICE=re.compile(r'(?i)^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])$')
def names(parts):
    for p in parts:
        if (not p or not p.isprintable() or p in ('.','..') or p[-1] in ' .'
            or _DEVICE.match(p.split('.')[0].rstrip()) or any(c in p for c in '<>:"|?*')):
            raise ValueError('特殊文件名或设备路径')
def attachment(root,value):
    v=value.replace('\\','/')
    if not v or v.startswith('//') or '\x00' in v or '//' in v or v.endswith('/'):
        raise ValueError('无效路径')
    if v.startswith('./'):v=v[2:]
    base=PureWindowsPath(str(root))
    if not base.drive and '\\' in value:raise ValueError('非 Windows 路径含反斜杠')
    if v.startswith('/') and not base.drive:
        prefix=str(root).rstrip('/')+'/'
        if not v.startswith(prefix):raise ValueError('目录外')
        v=v[len(prefix):]
    elif v.startswith('/'):raise ValueError('缺少盘符')
    raw=v.split('/')
    if re.match(r'^[A-Za-z]:/',v):
        if not base.is_absolute():raise ValueError('缺少根目录')
        names(raw[1:])
        full=PureWindowsPath(v)
        v=full.relative_to(base).as_posix()
    names(v.split('/'))
    return v
def check_target(folder,raw):
    # Grep / Glob allow the precise working directory.
    if raw in ('.','./','.\\'):return
    v=raw.replace('\\','/')
    base=PureWindowsPath(str(folder))
    if v.startswith('//') or (v.startswith('/') and base.drive):raise ValueError()
    if re.match(r'^[A-Za-z]:/',v):
        names(v.split('/')[1:])
        if not PureWindowsPath(v).is_relative_to(base):raise ValueError()
    else:
        names([p for p in v.split('/') if p not in ('','.')])

