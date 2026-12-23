"""Native subprocess and model runtime for the Windows bridge (standard library)."""
import contextlib
from functools import lru_cache
import re
from collections import ChainMap
import ctypes
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

WINDOWS = os.name == "nt"
LOCAL = "127.0.0.1"
SUPPORTED = ("qwen2.5:7b", "qwen2.5:14b")
CLI = "Claude Code"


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
        return f.read(4) == b'PE\0\0'


def _package(folder, name):
    manifest = folder / "package.json"
    if manifest.resolve(strict=True) != manifest or not manifest.is_file():
        return {}
    with manifest.open("rb") as source:
        data = source.read(131073)
    if len(data) > 131072:
        return {}
    obj = json.loads(data)
    return obj if isinstance(obj, dict) and obj.get("name") == name else {}


def _npm_claude(env, home, cwd):
    """Resolve the declared global npm entry point. Never parse or run npm shims."""
    roaming = Path(env.get("APPDATA") or home / "AppData/Roaming")
    roots = [Path(env.get("NPM_CONFIG_PREFIX", "").strip('"')), roaming / "npm"]
    roots.extend(_path_dirs(env))
    for prefix in dict.fromkeys(roots):
        if not _local(prefix) or "node_modules" in (x.lower() for x in prefix.parts):
            continue
        try:
            if prefix == cwd or prefix.resolve() == cwd:
                continue
            if prefix not in roots[:2] and not (prefix / "claude.cmd").is_file():
                continue
            scope = prefix.resolve(strict=True) / "node_modules/@anthropic-ai"
            if not _local(scope) or scope == cwd:
                continue
            package = scope / "claude-code"
            info = _package(package, "@anthropic-ai/claude-code")
            bins = info.get("bin")
            if not isinstance(bins, dict):
                continue
            entry = bins.get("claude")
            if entry in ("cli.js", "./cli.js"):
                script = package / "cli.js"
                if script.is_file() and script.resolve(strict=True) == script and script.parent != cwd:
                    _find("node", env, home, cwd)
                    return str(script)
            if entry not in ("bin/claude.exe", "./bin/claude.exe"):
                continue
            exe = package / "bin/claude.exe"
            if exe.is_file() and exe.resolve(strict=True) == exe and exe.parent != cwd and _pe(exe):
                return str(exe)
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
                    return str(exe)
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
    if name == "ollama":
        for p in reversed(installed):
            yield p / "Ollama/ollama.exe"
    if name == "claude":
        yield home / ".local/bin/claude.exe"
    if name in ("claude", "ollama"):
        package = {"claude": "Anthropic.ClaudeCode", "ollama": "Ollama.Ollama"}[name]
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


def _find(name, env, home, cwd):
    override = env.get("WB_CLAUDE_EXE", "").strip() if name == "claude" else ""
    candidates = [Path(override.strip('"'))] if override else _candidates(name, env, home)
    for p in candidates:
        if not _local(p) or p.name.lower() != name + ".exe":
            continue
        try:
            if p.parent.resolve() == cwd or not p.is_file():
                continue
            real = p.resolve(strict=True)
            if real.parent == cwd or not _local(real) or real.suffix.lower() != ".exe":
                continue
            if name == "claude" and any(part.lower() in ("anthropicclaude", "windowsapps") for part in real.parts):
                continue  # Claude Desktop and its Microsoft Store execution aliases
            if (override or name == "node") and not _pe(real):
                continue
            if name == "bash" and not (real.parent.parent / "cmd/git.exe").is_file():
                continue
            return str(real)
        except (OSError, ValueError, RuntimeError):
            continue
    if override:
        raise RuntimeError("WB_CLAUDE_EXE 无效。请选择本机 Claude Code 的 claude.exe。")
    if name == "claude":
        path = _npm_claude(env, home, cwd)
        if path:
            return path
    label = {"claude": "Claude Code", "ollama": "Ollama", "bash": "Git Bash", "git": "Git", "node": "Node.js"}[name]
    raise RuntimeError("未找到 " + label + "。请安装后重新打开启动器。")


def binary(name, installed=None):
    """Find a native executable or the official legacy npm cli.js for Node."""
    if name not in ("claude", "ollama", "git", "bash", "node"):
        raise ValueError("未知依赖")
    if WINDOWS:
        # Preserve case-insensitive lookups (ProgramFiles etc.) on Windows.
        path = os.environ.get("PATH", "") + ";" + _installed_path()
        env = ChainMap({"PATH": path}, os.environ)
        return _find(name, env, Path.home(), Path.cwd().resolve())
    default = {"claude": Path.home() / ".local/bin/claude", "ollama": Path("/usr/local/bin/ollama")}
    hint = installed or default.get(name)
    path = str(hint) if hint and Path(hint).is_file() else shutil.which(name)
    if not path or not os.access(path, os.X_OK):
        raise RuntimeError("未找到可执行文件 " + name + "。")
    return path


def claude_command(path):
    """Build argv for the entry point already resolved by binary('claude')."""
    entry = Path(path)
    if entry.name.lower() == 'cli.js' and entry.is_absolute():
        return [binary('node'), str(path)]
    return [str(path)]


def cli_version(path):
    entry=Path(path)
    stat=entry.stat()
    return _cli_version(tuple(claude_command(path)),stat.st_size,stat.st_mtime_ns)


@lru_cache(maxsize=8)
def _cli_version(command,size,mtime):
    result=subprocess.run([*command,'--version'],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL,cwd=Path(os.environ['SystemRoot'])/'System32' if WINDOWS else '/',
                   timeout=18,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    match=re.search(rb'(?im)^\s*(?:Claude Code\s+)?v?(\d+\.\d+(?:\.\d+){0,3})\b',result.stdout)
    if result.returncode or not match:
        raise RuntimeError('无法核实 Claude Code 版本。请在终端检查 claude --version。')
    return match[1].decode('ascii')


def models():
    location = os.environ.get("OLLAMA_MODELS", "").strip().strip('"') if WINDOWS else ""
    p = Path(location) if location else Path.home() / ".ollama/models"
    if not p.is_absolute() or ".." in p.parts or p.drive.startswith("\\\\"):
        raise RuntimeError("OLLAMA_MODELS 应指向本机绝对路径。")
    if WINDOWS:
        drive_type = ctypes.WinDLL("kernel32").GetDriveTypeW
        drive_type.argtypes, drive_type.restype = [ctypes.c_wchar_p], ctypes.c_uint
        if drive_type(p.anchor) not in (2, 3, 6) or drive_type(p.resolve().anchor) not in (2, 3, 6):
            raise RuntimeError("模型目录须在本机磁盘上。")
    return p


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


def close(proc):
    if proc.stdin:
        with contextlib.suppress(OSError, ValueError):
            proc.stdin.close()
    job = getattr(proc, "_wb_job", None)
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
        if not done.is_set():
            job = getattr(proc, "_wb_job", None)
            if job:
                job.close()
            else:
                proc.kill()
            thread.join(2)
        raise


def _get(port, path):
    c = http.client.HTTPConnection(LOCAL, port, timeout=5)
    try:
        c.request("GET", path)
        r = c.getresponse()
        if r.status != 200:
            raise RuntimeError(f"本地 Ollama {path} 返回 HTTP {r.status}。请更新 Ollama 后重试。")
        result = json.loads(r.read(65536))
        if not isinstance(result, dict):
            raise RuntimeError("本地 Ollama 服务回执无效。")
        return result
    finally:
        c.close()


@contextlib.contextmanager
def daemon(exe, temp, model_dir, window="32768"):
    """One isolated child. Never reuse or stop a running desktop Ollama."""
    env = environment(temp)
    with socket.socket() as sock:
        sock.bind((LOCAL, 0))
        port = sock.getsockname()[1]
    env.update(OLLAMA_HOST=f"{LOCAL}:{port}", OLLAMA_MODELS=str(model_dir),
               OLLAMA_NO_CLOUD="1", OLLAMA_NOPRUNE="1", OLLAMA_CONTEXT_LENGTH=str(window),
               OLLAMA_NUM_PARALLEL="1", OLLAMA_MAX_LOADED_MODELS="1", OLLAMA_KEEP_ALIVE="5m")
    log = Path(temp) / "ollama.log"
    with log.open("wb") as output:
        proc = spawn([exe, "serve"], cwd=temp, env=env,
                     stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
    try:
        end = time.monotonic() + 45
        while time.monotonic() < end:
            if proc.poll() is not None:
                raise RuntimeError(f"独立 Ollama 启动失败（退出码 {proc.returncode}）。请检查安装及模型目录。")
            try:
                version = _get(port, "/api/version").get("version")
                break
            except ConnectionRefusedError:
                time.sleep(.15)
        else:
            raise RuntimeError("等待本机 Ollama 超时。")
        status = _get(port, "/api/status")
        if not version or (status.get("cloud") or {}).get("disabled") is not True or proc.poll() is not None:
            raise RuntimeError("无法确认本机 Ollama 已关闭云功能。请更新 Ollama。")
        yield port, version, proc
    finally:
        close(proc)


def _progress(response, report):
    last = None
    while True:
        line = response.readline(65537)
        if not line or len(line) > 65536:
            raise RuntimeError("模型下载中断，请检查网络和磁盘空间后重试。")
        item = json.loads(line)
        if not isinstance(item, dict) or "error" in item:
            raise RuntimeError("Ollama 下载未完成，请检查模型服务网络和磁盘空间后重试。")
        if item.get("status") == "success":
            report("模型下载完成。")
            return
        total, current = item.get("total"), item.get("completed")
        if type(current) is int and type(total) is int and 0 <= current <= total and total > 0:
            pct = int(current * 100 / total)
            marker = item.get("digest"), pct
            if marker != last:
                report(f"当前分片 {pct}%  {current/1048576:.0f} / {total/1048576:.0f} MiB")
                last = marker


def pull(model, report=print):
    """Explicit setup-only operation. The runtime never downloads weights."""
    if model not in SUPPORTED:
        raise ValueError("仅支持本地 Qwen2.5 7B 和 14B。")
    folder = models()
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="wb-pull-") as temp:
        with daemon(binary("ollama"), temp, folder) as (port, _, proc):
            report("正在下载 " + model + "。")
            c = http.client.HTTPConnection(LOCAL, port, timeout=300)
            try:
                c.request("POST", "/api/pull", json.dumps(dict(model=model, stream=True)),
                          {"Content-Type": "application/json"})
                r = c.getresponse()
                if r.status != 200 or proc.poll() is not None:
                    raise RuntimeError("无法从 Ollama 下载模型，请检查网络和磁盘空间。")
                _progress(r, report)
            finally:
                c.close()
