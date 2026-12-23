"""Invoke the normal installer with the disposable CI user's own profile."""
import ctypes
import os
from pathlib import Path
import re
import subprocess
import shutil
import sys
import time


def panel_smoke(local, bundle):
    """Exercise the installed Tk panel and listener only in the workflow's fresh account."""
    from ctypes import wintypes as w
    import tempfile
    if not re.fullmatch(r'wb[0-9a-f]{12}', local.parents[1].name.casefold()):
        raise RuntimeError('Refusing to install outside the disposable CI profile.')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'windows/app'))
    import bridge, install, instance

    home = install.mkdir(local / 'WBClaude')
    if (any(home.iterdir()) or instance.existing(home, show=False) or not bridge.port_free()):
        raise RuntimeError('Panel test needs an empty WBClaude directory and free port 18468.')
    # Use the same checked panel code under a different release ID. Changing
    # only JSON whitespace makes activation and the rollback target observable.
    with tempfile.TemporaryDirectory(dir=local/'Temp') as tmp:
        fixture = shutil.copytree(install.BUNDLE, Path(tmp)/'fixture', ignore=shutil.ignore_patterns('offline'))
        with (fixture/'manifest.json').open('ab') as manifest:
            manifest.write(b'\n')
        initial = install.stage(fixture, home)
    install.activate(home, initial)
    key = bridge.key(home)

    user = ctypes.WinDLL('user32', use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    for name, result, args in (
        ('EnumWindows', w.BOOL, [enum_proc, w.LPARAM]),
        ('GetWindowThreadProcessId', w.DWORD, [w.HWND, ctypes.POINTER(w.DWORD)]),
        ('GetWindowTextW', ctypes.c_int, [w.HWND, w.LPWSTR, ctypes.c_int]),
        ('IsWindowVisible', w.BOOL, [w.HWND]),
        ('PostMessageW', w.BOOL, [w.HWND, w.UINT, w.WPARAM, w.LPARAM]),
    ):
        fn = getattr(user, name)
        fn.restype, fn.argtypes = result, args

    def owned(hwnd):
        pid = w.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value == proc.pid

    def visible_panel():
        matches = []

        @enum_proc
        def visit(hwnd, unused):
            if owned(hwnd) and user.IsWindowVisible(hwnd):
                title = ctypes.create_unicode_buffer(256)
                user.GetWindowTextW(hwnd, title, len(title))
                if 'WorkBuddy' in title.value and 'Claude Code' in title.value:
                    matches.append(hwnd)
            return True

        if not user.EnumWindows(visit, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return next(iter(matches), None)

    def wait_for(description, predicate, timeout=6, *, stopped=False):
        deadline = time.monotonic() + timeout
        while True:
            if not stopped and proc.poll() is not None:
                raise RuntimeError(f'Panel exited ({proc.returncode}) waiting for {description}.')
            value = predicate()
            if value:
                return value
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Panel PID {proc.pid} timed out waiting for {description}.')
            time.sleep(.1)

    def ready():
        if not instance.existing(home, show=False):
            return False
        try:
            bridge.probe(key)
        except ConnectionRefusedError:
            return False
        return True

    def remove(folder, choice):
        # Supply both explicit answers only in this throwaway local account.
        # Running the installed .cmd first also checks Windows self-removal.
        launcher = folder / '06-Uninstall.cmd'
        cmd = Path(os.environ['SystemRoot']) / 'System32/cmd.exe'
        result = subprocess.run([str(cmd), '/d', '/c', str(launcher)],
                                cwd=folder, input=(choice+'\r\ny\r\n\r\n').encode(),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=65)
        print(result.stdout.decode('utf-8', 'replace'), flush=True)
        if result.returncode or b'The batch file cannot be found' in result.stdout:
            raise RuntimeError(f'Uninstall command failed in the disposable profile ({result.returncode}).')

    def setup(answer):
        cmd = Path(os.environ['SystemRoot']) / 'System32/cmd.exe'
        result = subprocess.run([str(cmd), '/d', '/c', str(bundle/'01-Setup.cmd')],
                                cwd=bundle, input=(answer+'\r\n').encode(),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        print(result.stdout.decode('utf-8','replace'), flush=True)
        if result.returncode:
            raise RuntimeError(f'Setup command failed in the disposable profile ({result.returncode}).')

    print('Testing hidden Windows panel and authenticated bridge on 18468', flush=True)
    proc = instance.launch(home, initial, hidden=True)
    try:
        wait_for('background bridge on 18468', ready, timeout=20)
        if visible_panel():
            raise RuntimeError('Background launch unexpectedly showed the panel.')
        if not instance.existing(home):
            raise RuntimeError('Missing panel event on restore.')
        hwnd = wait_for('visible panel after restore', visible_panel)
        if proc.poll() is not None or not owned(hwnd):
            raise RuntimeError('Lost the test panel before WM_CLOSE.')
        if not user.PostMessageW(hwnd, 0x0010, 0, 0):  # WM_CLOSE
            raise ctypes.WinError(ctypes.get_last_error())
        wait_for('hidden panel after WM_CLOSE', lambda: not visible_panel())
        if not instance.existing(home, show=False):
            raise RuntimeError('WM_CLOSE destroyed the panel event.')
        bridge.probe(key)
        if proc.poll() is not None or visible_panel():
            raise RuntimeError('Panel did not stay alive and hidden after WM_CLOSE.')
        if (local.parents[1]/'WB-Claude-Demo').exists():
            raise RuntimeError('The panel should not create a demo workspace.')
        before = install.settings(home)
        release = home/'releases'/install.review(bundle)
        if release == initial or before['active'] != initial.name or install.needs():
            raise RuntimeError('Upgrade test needs a distinct release and installed dependencies.')
        setup('')
        if proc.poll() is not None or not ready() or install.settings(home) != before:
            raise RuntimeError('Cancelled upgrade disturbed the installed bridge.')
        setup('Y')
        if proc.wait(timeout=8) != 0:
            raise RuntimeError('Previous panel did not exit during upgrade.')
        after = install.settings(home)
        if after['active'] != release.name or after['previous'] != initial.name or bridge.key(home) != key:
            raise RuntimeError('Upgrade did not preserve rollback and the original key.')
        wait_for('upgraded bridge using the original key', ready, timeout=25, stopped=True)
        print('Windows hidden-panel upgrade cancellation, restart and key retention passed', flush=True)
        remove(home, '1')
        if instance.existing(home,show=False) or not bridge.port_free():
            raise RuntimeError('Removal left a panel or occupied port.')
        if (home/'app').exists() or (home/'releases').exists() or (home/'06-Uninstall.cmd').exists():
            raise RuntimeError('Installed program or uninstaller left behind.')
        if not (home/'cli-data/state').is_dir() or bridge.key(home) != key:
            raise RuntimeError('Ordinary removal did not preserve state and the original key.')
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)
        wait_for('panel event release', lambda: not instance.existing(home, show=False), stopped=True)
        wait_for('port 18468 release', bridge.port_free, stopped=True)
    print('Windows background, restore, WM_CLOSE, bridge and cleanup passed', flush=True)
    setup('')
    wait_for('reinstall after removal with no confirmation', ready, timeout=25, stopped=True)
    if bridge.key(home) != key:
        raise RuntimeError('Reinstall did not preserve the retained key.')
    print('Windows immediate reinstall after ordinary uninstall passed', flush=True)
    remove(bundle, '2')
    if instance.existing(home,show=False) or not bridge.port_free():
        raise RuntimeError('Full removal left a panel or occupied port.')
    if home.exists():
        raise RuntimeError('Full removal left files: '+str([p.name for p in home.iterdir()]))
    print('Windows installed uninstall, graceful shutdown, retained data and full cleanup passed', flush=True)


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
    if check.returncode or suite.returncode:
        return 1
    if sys.version_info[:2] != (3,13):
        return 0
    # Only this throwaway, non-admin CI profile gets a CLI fixture. The real
    # setup must discover it without a PATH entry, WinGet or a model runtime.
    node = Path(shutil.which('node.exe')).resolve(strict=True)
    npm = node.parent / 'node_modules/npm/bin/npm-cli.js'
    for version in ('2.1.77','2.1.278'):
        subprocess.run([node, npm, 'install', '--global', '--prefix', roaming / 'npm',
                        '--ignore-scripts', '--no-audit', '--no-fund', '--fetch-retries=1',
                        '--cache', temp / 'cache', '@anthropic-ai/claude-code@'+version],
                       timeout=125, check=True)
        subprocess.run(python + ['windows/app/install.py','check'], check=True)
        subprocess.run(python + ['tests/windows_cli_smoke.py','--env-settings'], check=True, timeout=105,
                       env=dict(os.environ, WB_EXPECTED_CLI=version))
    import tempfile, zipfile
    packages = Path(__file__).resolve().parents[1]/'packages'
    archive, = packages.glob('WorkBuddy-ClaudeCode-Windows-x64-*.zip')
    with tempfile.TemporaryDirectory(dir=temp) as tmp:
        with zipfile.ZipFile(archive) as source:
            source.extractall(tmp)
        panel_smoke(local, Path(tmp)/'WorkBuddy-Windows')
    return 0


if __name__ == '__main__':
    sys.exit(main())
