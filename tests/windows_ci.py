"""Invoke the normal installer with the disposable CI user's own profile."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys


def main():
    if ctypes.windll.shell32.IsUserAnAdmin():
        raise RuntimeError('Windows tests require a standard user.')
    # The host's inherited environment can expand known folders under RUNNERADMIN.
    # Get the loaded profile of this process, then use the fresh VM's local paths.
    path = ctypes.create_unicode_buffer(32768)
    size = ctypes.c_ulong(len(path))
    token = ctypes.c_void_p(-4)  # GetCurrentProcessToken() pseudo-handle
    if not ctypes.windll.userenv.GetUserProfileDirectoryW(token, path, ctypes.byref(size)):
        raise ctypes.WinError()
    profile = Path(path.value).resolve(strict=True)
    if profile.name.casefold() != sys.argv[1].casefold():
        raise RuntimeError('Expected the newly created CI profile.')
    local = profile / 'AppData' / 'Local'
    temp = local / 'Temp'
    roaming = profile / 'AppData' / 'Roaming'
    for folder in (temp, roaming):
        folder.mkdir(parents=True, exist_ok=True)
    os.environ.update(USERPROFILE=str(profile), LOCALAPPDATA=str(local),
                      APPDATA=str(roaming), TEMP=str(temp), TMP=str(temp))
    python = [sys.executable, '-I', '-B', '-X', 'utf8']
    print('Checking fresh, non-admin Windows profile', flush=True)
    check = subprocess.run(python + ['windows/app/install.py', 'check'])
    suite = subprocess.run(python + ['-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_windows*.py', '-v'])
    return check.returncode or suite.returncode


if __name__ == '__main__':
    sys.exit(main())
