"""Offline package checks, using temporary projects, local CLI and synthetic peers."""
from pathlib import Path
import os
import re
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[2]
WATCH='outputs/workbuddy-18468.command'
ENGINE='outputs/workbuddy-live.command'
GROUPS=(
    ('native32','questions events native desktop runtime flow'),
    ('native33','diff history'),
    ('native40','steering cardtext receipt background queue output finish front late grant realtime timeline'),
)
BASE_TESTS=tuple((name,f'work/{folder}/{name}_test.py') for folder,names in GROUPS for name in names.split())

def discover():
    extra=[]
    for script in sorted(Path(__file__).resolve().parent.glob('*_test.py')):
        if (not script.is_file() or script.is_symlink() or
                not re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*_test[.]py',script.name)):
            raise ValueError('Invalid regression script: '+script.name)
        extra.append(('p1_'+script.name[:-8],str(script.relative_to(ROOT))))
    return BASE_TESTS+tuple(extra)

TESTS=discover()

def main():
    if not __debug__:raise SystemExit('请启用 Python 断言。')
    args=[sys.executable,'-B','-W','error::ResourceWarning']
    env={**os.environ,'PYTHONOPTIMIZE':'','PYTHONDONTWRITEBYTECODE':'1'}
    for name,script in TESTS:
        print('检查',name,flush=True)
        # Check standalone imports outside the package root before the full suite
        # uses its explicit engine argument.
        subprocess.run(args+[str(ROOT/script),'--help'],cwd=ROOT/'work',check=True,
                       timeout=30,env=env,stdout=subprocess.DEVNULL)
        subprocess.run(args+[script,ENGINE],cwd=ROOT,check=True,timeout=180,env=env)
    subprocess.run([sys.executable,'-B',WATCH,'--check'],cwd=ROOT,check=True,timeout=90)
    print('离线回归通过。包含本机 CLI 自检和模拟工具事件，未连接桌面或运行用户项目。',flush=True)

if __name__=='__main__':main()
