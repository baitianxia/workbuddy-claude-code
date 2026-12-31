"""Claude Code subprocess management for the Windows bridge (standard library)."""
import contextlib
from functools import lru_cache
from itertools import chain
import re
from collections import ChainMap
import ctypes
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

WINDOWS = os.name == "nt"
CLI = "Claude Code"
# The oldest release whose event identifiers, permission handshake and launch
# options have been verified against the real program.
MIN_CLI = (2, 1, 278)
JS_ENTRIES = ('.js', '.cjs', '.mjs')


class _NodeScript(str):
    """Keep the verified Node binding with the script for probing and launch."""
    def __new__(cls, path, node):
        script = super().__new__(cls, path)
        script.node = node
        return script


def _installed_path():
    """Read PATH published by installers without changing this process's environment."""
    if os.name != "nt":
        return ""
    import winreg
    paths = []
    for hive, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(hive, key) as reg:
                value, kind = winreg.QueryValueEx(reg, "Path")
                if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                    paths.append(winreg.ExpandEnvironmentStrings(value))
        except OSError:
            continue
    return ";".join(paths)


def _local(p):
    return (p.is_absolute() and not p.drive.startswith("\\\\") and ".." not in p.parts
            and ";" not in str(p) and ":" not in str(p)[len(p.drive):])


def _path_dirs(env):
    seen = set()
    for entry in env.get("PATH", "").split(";"):
        folder = Path(entry.strip().strip('"'))
        if _local(folder) and folder not in seen:
            seen.add(folder)
            yield folder


def _pe(path):
    # npm may leave a text stub at bin/claude.exe when postinstall did not run.
    with path.open('rb') as f:
        header = f.read(64)
        if len(header) != 64 or not header.startswith(b'MZ'):
            return False
        f.seek(int.from_bytes(header[60:64], 'little'))
        # The Windows bundle supports AMD64. Check the COFF Machine field as
        # well as the signature, before attempting to launch any candidate.
        return f.read(6) == b'PE\0\0\x64\x86'


def _package(folder, name):
    manifest = folder / "package.json"
    if manifest.resolve(strict=True) != manifest or not manifest.is_file():
        return {}
    with manifest.open("rb") as source:
        data = source.read(131073)
    if len(data) > 131072:
        return {}
    obj = json.loads(data.decode('utf-8-sig'))
    return obj if isinstance(obj, dict) and obj.get("name") == name else {}


def _external(path):
    return _local(path) and not any(part.lower() in ("anthropicclaude", "windowsapps")
                                    for part in path.parts)


def _npm_entry(package, bins, cwd):
    entry = bins.get("claude") if isinstance(bins, dict) else bins
    if not isinstance(entry, str) or not entry:
        return None
    relative = PureWindowsPath(entry)
    if (relative.anchor or '..' in relative.parts or ':' in entry
            or relative.suffix.lower() not in (*JS_ENTRIES, '.exe')):
        return None
    candidate = package.joinpath(*relative.parts)
    if not _external(candidate):
        return None
    real = candidate.resolve(strict=True)
    if (real.is_relative_to(package) and real.parent != cwd and _external(real)
            and real.suffix.lower() == relative.suffix.lower() and real.is_file()):
        return real


def _npm_claude(env, home, cwd):
    """Resolve the declared global npm entry point. Never parse or run npm shims."""
    roaming = Path(env.get("APPDATA") or home / "AppData/Roaming")
    roots = [Path(env.get("NPM_CONFIG_PREFIX", "").strip('"')), roaming / "npm"]
    roots.extend(_path_dirs(env))
    for prefix in dict.fromkeys(roots):
        if not _external(prefix) or "node_modules" in (x.lower() for x in prefix.parts):
            continue
        try:
            if prefix == cwd or prefix.resolve() == cwd:
                continue
            if prefix not in roots[:2] and not (prefix / "claude.cmd").is_file():
                continue
            scope = (prefix / "node_modules/@anthropic-ai").resolve(strict=True)
            package = (scope / "claude-code").resolve(strict=True)
            if not _external(scope) or not _external(package) or cwd in (scope, package):
                continue
            info = _package(package, "@anthropic-ai/claude-code")
            entry = _npm_entry(package, info.get("bin"), cwd)
            if entry is None:
                continue
            if entry.suffix.lower() in JS_ENTRIES:
                sibling = prefix / 'node.exe'
                if os.path.lexists(sibling):
                    node = next(_native_paths('node', [sibling], cwd), None)
                    if node is None:
                        continue
                else:
                    node = _find("node", env, home, cwd)
                yield _NodeScript(entry, node)
                continue
            if _pe(entry):
                yield str(entry)
            if entry != package / 'bin/claude.exe':
                continue
            # The x64 binary can be nested or hoisted. Only use a matching
            # platform dependency of this exact package, never a staging copy.
            deps = info.get("optionalDependencies")
            platform = "@anthropic-ai/claude-code-win32-x64"
            if not isinstance(deps, dict) or not deps.get(platform):
                continue
            for base in (package / "node_modules", scope.parent):
                exe = base / platform / "claude.exe"
                if not exe.is_file() or exe.resolve(strict=True) != exe or exe.parent == cwd:
                    continue
                if _package(exe.parent, platform).get("version") == deps[platform] and _pe(exe):
                    yield str(exe)
        except (OSError, ValueError, RuntimeError, OverflowError):
            continue


def _candidates(name, env, home):
    def locations(keys):
        for key in keys:
            value = env.get(key, "").strip('"')
            if value and _local(Path(value)):
                yield Path(value)
    local = list(locations(["LOCALAPPDATA"])) or [home / "AppData/Local"]
    programs = list(locations(["ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"]))
    installed = programs + [p / "Programs" for p in local]
    if name in ("bash", "git"):
        if env.get("CLAUDE_CODE_GIT_BASH_PATH") and name == "bash":
            p = Path(env["CLAUDE_CODE_GIT_BASH_PATH"].strip('"'))
            if p.name.lower() == "bash.exe":
                yield p
        for p in installed:
            yield p / "Git" / ("bin/bash.exe" if name == "bash" else "cmd/git.exe")
    if name == "claude":
        yield home / ".local/bin/claude.exe"
        package = "Anthropic.ClaudeCode"
        for root in [p / "Microsoft/WinGet" for p in local] + [p / "WinGet" for p in programs]:
            yield root / "Links" / (name + ".exe")
            for d in sorted((root / "Packages").glob(package + "_*")):
                yield d / (name + ".exe")
    # Do not use SearchPath, a shell, or a .cmd shim. In particular, bash.exe
    # from System32 launches WSL, which is not Git for Windows.
    for p in _path_dirs(env):
        if name == "bash":
            if p.name.lower() in ("cmd", "bin"):
                yield p.parent / "bin/bash.exe"
            continue
        yield p / (name + ".exe")
    if name == "node":
        for p in list(locations(["NVM_SYMLINK"])) + [d / "nodejs" for d in installed]:
            yield p / "node.exe"


def _native_paths(name, candidates, cwd):
    for p in candidates:
        if not _local(p) or p.name.lower() != name + ".exe":
            continue
        try:
            if p.parent.resolve() == cwd or not p.is_file():
                continue
            real = p.resolve(strict=True)
            if real.parent == cwd or not _local(real) or real.suffix.lower() != ".exe":
                continue
            if name in ("claude", "node") and not (_external(p) and _external(real)):
                continue  # Claude Desktop and its Microsoft Store execution aliases
            if name in ("claude", "node") and not _pe(real):
                continue
            if name == "bash" and not (real.parent.parent / "cmd/git.exe").is_file():
                continue
            yield str(real)
        except (OSError, ValueError, RuntimeError):
            continue


def _find(name, env, home, cwd):
    override = env.get("WB_CLAUDE_EXE", "").strip() if name == "claude" else ""
    candidates = [Path(override.strip('"'))] if override else _candidates(name, env, home)
    paths = _native_paths(name, candidates, cwd)
    if name == "claude" and not override:
        paths = chain(paths, _npm_claude(env, home, cwd))
    seen = set()
    failure = None
    for path in paths:
        if name != "claude":
            return path
        key = (path, getattr(path, 'node', None))
        if key in seen:
            continue
        seen.add(key)
        try:
            cli_version(path)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            failure = exc
            continue
        return path
    if failure:
        reason = (str(failure) if isinstance(failure, RuntimeError) else
                  "Claude Code 探测超时。" if isinstance(failure, subprocess.TimeoutExpired)
                  else "无法启动 Claude Code。")
        raise RuntimeError(("WB_CLAUDE_EXE 无效。" if override else "") + reason) from failure
    if override:
        raise RuntimeError("WB_CLAUDE_EXE 无效。请选择本机 Claude Code 的 claude.exe。")
    label = {"claude": "Claude Code", "bash": "Git Bash", "git": "Git", "node": "Node.js"}[name]
    raise RuntimeError("未找到 " + label + "。请安装后重新打开启动器。")


def binary(name):
    """Find a native executable or the declared npm script with its Node runtime."""
    if name not in ("claude", "git", "bash", "node"):
        raise ValueError("未知依赖")
    if WINDOWS:
        # Preserve case-insensitive lookups (ProgramFiles etc.) on Windows.
        path = os.environ.get("PATH", "") + ";" + _installed_path()
        env = ChainMap({"PATH": path}, os.environ)
        return _find(name, env, Path.home(), Path.cwd().resolve())
    hint = Path.home() / ".local/bin/claude" if name == "claude" else None
    path = str(hint) if hint and hint.is_file() else shutil.which(name)
    if not path or not os.access(path, os.X_OK):
        raise RuntimeError("未找到可执行文件 " + name + "。")
    return path


def claude_command(path):
    """Build argv for the entry point already resolved by binary('claude')."""
    entry = Path(path)
    if entry.suffix.lower() in JS_ENTRIES and entry.is_absolute():
        return [path.node if isinstance(path, _NodeScript) else binary('node'), str(path)]
    return [str(path)]


@lru_cache(maxsize=8)
def _version_slot(command, stamps, profile):
    # Background discovery and chat share a successful probe, never the caller's
    # timeout, cancellation callback, or a failed invocation.
    return SimpleNamespace(lock=threading.Lock(), value=None)


def _probe(args, tmp, env, interval):
    """Bound the whole probe process tree, including an npm launcher."""
    interval()
    opts = dict(cwd=tmp, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if WINDOWS:
        proc = _gated(args, _Job, creationflags=subprocess.CREATE_NO_WINDOW, **opts)
    else:
        proc = subprocess.Popen(args, start_new_session=True, **opts)
    with proc:
        try:
            while True:
                wait = interval()
                try:
                    out, err = proc.communicate(timeout=wait)
                    return proc.returncode, out, err
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            if WINDOWS:
                proc._wb_job.close()
            else:
                import signal
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
        finally:
            if WINDOWS:
                proc._wb_job.close()


def _stream_options(help_text):
    # Each format option must advertise stream-json. Its choices may wrap
    # across lines. Mentions in the description of another option do not count.
    options = {}
    for part in re.split(rb'(?m)^[ \t]*(?:-\w,[ \t]*)?--(?=[\w-]+(?:[ \t]+<|[ \t]{2,}|[ \t]*\r?$))', help_text)[1:]:
        name, *description = part.split(None, 1)
        options[name] = description[0] if description else b''
    return b'print' in options and all(b'stream-json' in options.get(key, b'')
                                        for key in (b'input-format', b'output-format'))


def cli_version(path, *, timeout=18, check=None):
    command = claude_command(path)
    stamps = []
    for file in dict.fromkeys((command[0], str(path))):
        stat = Path(file).stat()
        stamps.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))
    profile = (os.environ.get('USERPROFILE'), os.environ.get('HOME'), os.environ.get('CLAUDE_CONFIG_DIR'))
    slot = _version_slot(tuple(command), tuple(stamps), profile)
    args = [*command, '--version']
    end = time.monotonic() + timeout

    def interval():
        if check is not None:
            check()
        left = end - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(args, timeout)
        return min(.1, left) if check is not None else left

    while not slot.lock.acquire(timeout=interval()):
        pass
    try:
        if slot.value is not None:
            return slot.value
        with tempfile.TemporaryDirectory(prefix="wb-cli-check-") as tmp:
            env = environment(tmp)
            env.update(CLAUDE_CONFIG_DIR=str(Path(env['HOME'])/'.claude'),
                       CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', DISABLE_AUTOUPDATER='1')
            rc, output, _ = _probe(args, tmp, env, interval)
            match = re.search(rb'(?im)^[ \t]*(?:Claude Code[ \t]+v?(\d+\.\d+(?:\.\d+){0,3})|'
                              rb'v?(\d+\.\d+(?:\.\d+){0,3})[ \t]+\(Claude Code\))[ \t]*\r?$', output)
            if rc or not match:
                raise RuntimeError('无法核实 Claude Code 身份或版本。请在终端检查 claude --version。')
            version = (match[1] or match[2]).decode('ascii')
            if tuple(map(int, version.split('.'))) < MIN_CLI:
                raise RuntimeError('Claude Code '+version+' 版本过旧，需要 '+'.'.join(map(str, MIN_CLI))+
                                   ' 或更高版本。请在终端运行 claude update 后重试。')
            args = [*command, '--help']
            rc, output, _ = _probe(args, tmp, env, interval)
            if rc or not _stream_options(output):
                raise RuntimeError('无法核实 Claude Code 双向 stream-json 能力。请在终端检查 claude --help。')
        slot.value = version
        return slot.value
    finally:
        slot.lock.release()


def _windows_env(base, system, bash=None):
    for d in ["Local", "Roaming", "Temp"]:
        (base / d).mkdir(exist_ok=True)
    sys32 = system / "System32"
    folders = [sys32, system, sys32 / "WindowsPowerShell/v1.0", sys32 / "Wbem"]
    if bash:
        folders += [bash.parent.parent / "cmd", bash.parent]
    env = dict(
        SystemRoot=str(system), WINDIR=str(system), COMSPEC=str(sys32 / "cmd.exe"),
        PATHEXT=".COM;.EXE;.BAT;.CMD", PATH=";".join(str(p) for p in folders),
        HOME=str(base), USERPROFILE=str(base), HOMEDRIVE=base.drive,
        HOMEPATH=str(base)[len(base.drive):],
        TMP=str(base / "Temp"), TEMP=str(base / "Temp"), TMPDIR=str(base / "Temp"),
        LOCALAPPDATA=str(base / "Local"), APPDATA=str(base / "Roaming"),
        NO_PROXY="127.0.0.1,localhost", LANG="en_US.UTF-8",
        NoDefaultCurrentDirectoryInExePath="1", PYTHONUTF8="1",
    )
    if bash:
        env.update(CLAUDE_CODE_GIT_BASH_PATH=str(bash), SHELL=str(bash), BASH_ENV="/dev/null")
    return env


# Locations and machine facts which compilers, npm and .NET read directly.
# None of these carries a credential or changes the model provider.
_TOOL_ENV = ("PATHEXT", "SystemDrive", "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
             "CommonProgramFiles", "CommonProgramFiles(x86)", "CommonProgramW6432", "ALLUSERSPROFILE",
             "PUBLIC", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "OS", "NUMBER_OF_PROCESSORS",
             "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "PROCESSOR_LEVEL", "PROCESSOR_REVISION")


# Left in this process by its launcher, or by a Claude Code session which ran
# that. They describe the parent process and are not settings of the user.
_PARENT_ENV = frozenset((
    "WB_PY", "WB_OPT", "WB_ACTION", "WB_ENTRY", "WB_CLAUDE_EXE", "WB_PANEL_RELEASE", "WB_PANEL_HIDDEN",
    "NODEFAULTCURRENTDIRECTORYINEXEPATH", "__PYVENV_LAUNCHER__",
    "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_SSE_PORT", "CLAUDE_PROJECT_DIR", "CLAUDE_PID", "CLAUDE_EFFORT"))


def terminal_env():
    """The environment the same CLI would receive in the user's own terminal.

    A trusted project follows Claude Code, so nothing is filtered here. The
    published PATH only adds programs installed after the bridge was started.
    """
    env = {k: v for k, v in os.environ.items() if k.upper() not in _PARENT_ENV}
    if not WINDOWS:
        return env
    folders = [p for p in env.get("PATH", "").split(";") if p.strip()]
    seen = {os.path.normcase(p.strip().strip('"').rstrip("\\/")) for p in folders}
    for folder in map(str, _path_dirs({"PATH": _installed_path()})):
        name = os.path.normcase(folder.rstrip("\\/"))
        if name not in seen:
            seen.add(name)
            folders.append(folder)
    env["PATH"] = ";".join(folders)
    if not env.get("CLAUDE_CODE_GIT_BASH_PATH"):
        # Without Git Bash the CLI itself explains what it needs.
        with contextlib.suppress(RuntimeError):
            env["CLAUDE_CODE_GIT_BASH_PATH"] = str(binary("bash"))
    return env


def user_tools(env):
    """Let the user's own CLI find the tools it finds in a terminal.

    The bridge's system and Git folders stay first, so a user entry cannot
    replace them. Relative, network and duplicate entries are dropped. The
    published PATH also covers tools installed after the bridge was started.
    """
    folders = env["PATH"].split(";")
    seen = {os.path.normcase(p) for p in folders}
    for folder in _path_dirs({"PATH": os.environ.get("PATH", "") + ";" + _installed_path()}):
        name = str(folder)
        if os.path.normcase(name) not in seen:
            seen.add(os.path.normcase(name))
            folders.append(name)
    extra = {k: os.environ[k] for k in _TOOL_ENV if os.environ.get(k)}
    return dict(extra, PATH=";".join(folders))


def environment(temp, *, cli=False):
    base = Path(temp).resolve(strict=True)
    if WINDOWS:
        return _windows_env(base, Path(os.environ["SystemRoot"]), Path(binary("bash")) if cli else None)
    env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "TERM", "USER", "LOGNAME") if k in os.environ}
    env.update(HOME=str(base), TMPDIR=str(base), PATH="/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin",
               NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    if cli:
        env.update(SHELL="/bin/bash", BASH_ENV="/dev/null")
    return env


class _Job:
    """Per-invocation Windows job. The last handle is private to the bridge."""
    def __init__(self, proc):
        from ctypes import wintypes as w

        class Basic(ctypes.Structure):
            _fields_ = [(n, t) for n, t in zip(
                ("process", "job", "flags", "low", "high", "count", "affinity", "priority", "class_"),
                (ctypes.c_int64, ctypes.c_int64, w.DWORD, ctypes.c_size_t, ctypes.c_size_t,
                 w.DWORD, ctypes.c_size_t, w.DWORD, w.DWORD))]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
        dll.CreateJobObjectW.restype = w.HANDLE
        dll.SetInformationJobObject.argtypes = [w.HANDLE, w.INT, w.LPVOID, w.DWORD]
        dll.SetInformationJobObject.restype = w.BOOL
        dll.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        dll.AssignProcessToJobObject.restype = w.BOOL
        dll.CloseHandle.argtypes = [w.HANDLE]
        dll.CloseHandle.restype = w.BOOL
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        self.dll = dll
        self._extended = Extended
        self.handle = dll.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not dll.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            # CPython's already-open process handle avoids reopening by a stale PID.
            if not dll.AssignProcessToJobObject(self.handle, int(proc._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle:
            self.dll.CloseHandle(self.handle)
            self.handle = None

    def release(self):
        """Stop owning the lifetime of descendants after a trusted CLI result."""
        if not self.handle:
            return
        # This private job has only one limit, KILL_ON_JOB_CLOSE. Reset it
        # before closing our last handle so the CLI's background tools survive.
        limits = self._extended()
        try:
            if not self.dll.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.close()


# Keep descendants behind a one-byte startup gate until the Windows job owns
# this helper. No shell, executable from the project or interactive profile.
_GATE = """
import os, subprocess, sys
if sys.platform == 'win32':
    import msvcrt
    msvcrt.setmode(0, os.O_BINARY)
if os.read(0, 1) != b'G':
    sys.exit(125)
child = subprocess.Popen(sys.argv[1:], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
                         creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
sys.exit(child.wait())
"""


def _gated(args, job_class, **options):
    stdin = options.pop("stdin")
    if stdin not in (subprocess.PIPE, subprocess.DEVNULL):
        raise ValueError("invalid child pipe")
    cmd = [sys.executable, "-I", "-S", "-X", "utf8", "-c", _GATE, *args]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, **options)
    try:
        proc._wb_job = job_class(proc)
        if os.write(proc.stdin.fileno(), b"G") != 1:
            raise BrokenPipeError()
        if stdin == subprocess.DEVNULL:
            proc.stdin.close()
        return proc
    except BaseException:
        if hasattr(proc, "_wb_job"):
            proc._wb_job.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        for stream in [proc.stdin, proc.stdout, proc.stderr]:
            if stream:
                stream.close()
        raise


def spawn(args, **kwargs):
    if not WINDOWS:
        return subprocess.Popen(args, start_new_session=True, **kwargs)
    if not Path(args[0]).is_absolute() or Path(args[0]).suffix.lower() != ".exe":
        raise RuntimeError("启动需要本机原生可执行文件。")
    return _gated(args, _Job, creationflags=subprocess.CREATE_NO_WINDOW, **kwargs)


def close(proc, *, preserve=False):
    if proc.stdin:
        with contextlib.suppress(OSError, ValueError):
            proc.stdin.close()
    job = getattr(proc, "_wb_job", None)
    if preserve:
        # A validated terminal result transfers lifecycle decisions back to
        # the native CLI. EOF requests a normal shutdown. A slow exit must
        # neither block the next turn nor kill descendants in this job.
        if job:
            job.release()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            threading.Thread(target=proc.wait, name="wb-cli-reap", daemon=True).start()
        return
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        if not job:
            import signal
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=.8)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
    finally:
        if job:
            job.close()
    proc.wait(timeout=5)


def write(proc, data, deadline, check):
    """Cancelable pipe write. Windows select handles sockets, not stdin."""
    check()
    done = threading.Event()
    errors = []

    def writer():
        remaining = memoryview(data)
        try:
            fd = proc.stdin.fileno()
            while remaining:
                n = os.write(fd, remaining[:65536])
                if n <= 0:
                    raise BrokenPipeError("Claude Code 关闭了输入管道。")
                remaining = remaining[n:]
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=writer, name="wb-cli-write", daemon=True)
    thread.start()
    try:
        while not done.is_set():
            check()
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("Claude Code 未接收请求，已停止。")
            done.wait(min(.08, left))
        if errors:
            raise errors[0]
    except BaseException:
        # Never leave a partial command in a live session after cancellation.
        # The pipe normally takes a message at once. Then only this turn has to
        # be interrupted, not the process with its background commands.
        if not done.wait(.3):
            job = getattr(proc, "_wb_job", None)
            if job:
                job.close()
            else:
                proc.kill()
            thread.join(2)
        raise
