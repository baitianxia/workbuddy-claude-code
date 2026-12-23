"""Invoke the normal installer with the disposable CI user's own profile."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys


def special_folder(csidl):
    path = ctypes.create_unicode_buffer(260)
    hr = ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, path)
    if hr or not path.value:
        raise RuntimeError(f'CI profile folder {csidl} unavailable ({hr})')
    return Path(path.value).resolve(strict=True)


def main():
    if ctypes.windll.shell32.IsUserAnAdmin():
        raise RuntimeError('Windows tests require a standard user.')
    # Start-Process -Credential may inherit RUNNERADMIN's environment block.
    # Use the profile of the effective token for the installer and its tests.
    profile = special_folder(40)  # CSIDL_PROFILE
    local = special_folder(28)  # CSIDL_LOCAL_APPDATA
    if not local.is_relative_to(profile) or not os.access(local, os.R_OK):
        raise RuntimeError('Expected a local CI profile.')
    temp = local / 'Temp'
    temp.mkdir(exist_ok=True)
    os.environ.update(USERPROFILE=str(profile), LOCALAPPDATA=str(local),
                      APPDATA=str(special_folder(26)), TEMP=str(temp), TMP=str(temp))
    python = [sys.executable, '-I', '-B', '-X', 'utf8']
    print('Checking fresh, non-admin Windows profile', flush=True)
    check = subprocess.run(python + ['windows/app/install.py', 'check'])
    suite = subprocess.run(python + ['-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_windows*.py', '-v'])
    return check.returncode or suite.returncode


if __name__ == '__main__':
    sys.exit(main())
