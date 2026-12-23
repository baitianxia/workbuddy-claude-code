"""Same-account, session-local events for restoring or stopping the panel."""
from contextlib import contextmanager
import ctypes
import hashlib
import os
import subprocess
import sys
import time


@contextmanager
def _security(kernel):
    """Only the current Windows user may control or observe our events."""
    from ctypes import wintypes as w
    class Attributes(ctypes.Structure):
        _fields_ = [('length',w.DWORD),('descriptor',w.LPVOID),('inherit',w.BOOL)]

    adv=ctypes.WinDLL('advapi32',use_last_error=True)
    ptr=ctypes.POINTER
    query=adv.GetTokenInformation
    query.argtypes=[w.HANDLE,ctypes.c_int,w.LPVOID,w.DWORD,ptr(w.DWORD)]
    query.restype=w.BOOL
    convert=adv.ConvertSidToStringSidW
    convert.argtypes=[w.LPVOID,ptr(w.LPWSTR)]
    convert.restype=w.BOOL
    acl=adv.ConvertStringSecurityDescriptorToSecurityDescriptorW
    acl.argtypes=[w.LPCWSTR,w.DWORD,ptr(w.LPVOID),ptr(w.DWORD)]
    acl.restype=w.BOOL
    kernel.LocalFree.argtypes=[w.LPVOID]
    kernel.LocalFree.restype=w.LPVOID
    # TokenUser starts with the pointer to the SID. Use the process-token
    # pseudo handle on Windows 10+, and keep the backing buffer alive.
    token=ctypes.create_string_buffer(512)
    if not query(ctypes.c_void_p(-4),1,token,len(token),ctypes.byref(w.DWORD())):
        raise ctypes.WinError(ctypes.get_last_error())
    sid=w.LPWSTR()
    if not convert(w.LPVOID.from_buffer(token),ctypes.byref(sid)):
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor=w.LPVOID()
    try:
        if not acl('D:P(A;;GA;;;'+sid.value+')',1,ctypes.byref(descriptor),None):
            raise ctypes.WinError(ctypes.get_last_error())
        yield Attributes(ctypes.sizeof(Attributes),descriptor.value,False)
    finally:
        if descriptor.value:kernel.LocalFree(descriptor)
        kernel.LocalFree(ctypes.cast(sid,w.LPVOID))


class _Event:
    def __init__(self,home,action,create=False):
        from ctypes import wintypes as w
        k=self.k=ctypes.WinDLL('kernel32',use_last_error=True)
        for name,restype,args in [
            ('CreateEventW',w.HANDLE,[w.LPVOID,w.BOOL,w.BOOL,w.LPCWSTR]),
            ('OpenEventW',w.HANDLE,[w.DWORD,w.BOOL,w.LPCWSTR]),
            ('SetEvent',w.BOOL,[w.HANDLE]),('CloseHandle',w.BOOL,[w.HANDLE]),
            ('WaitForSingleObject',w.DWORD,[w.HANDLE,w.DWORD])]:
            fn=getattr(k,name)
            fn.argtypes=args
            fn.restype=restype
        key=hashlib.sha256(str(home.resolve()).casefold().encode()).hexdigest()
        name='Local\\WBClaude-'+action+'-'+key
        if create:
            with _security(k) as attributes:
                ctypes.set_last_error(0)
                self.handle=k.CreateEventW(ctypes.byref(attributes),False,False,name)
                if not self.handle:raise ctypes.WinError(ctypes.get_last_error())
                self.owner=ctypes.get_last_error()!=183  # ERROR_ALREADY_EXISTS
        else:
            self.handle=k.OpenEventW(2,False,name)  # EVENT_MODIFY_STATE
            self.owner=False
            if not self.handle and ctypes.get_last_error()==2:return
        if not self.handle:raise ctypes.WinError(ctypes.get_last_error())

    def signal(self):
        if not self.k.SetEvent(self.handle):raise ctypes.WinError(ctypes.get_last_error())

    def requested(self):
        result=self.k.WaitForSingleObject(self.handle,0)
        if result==0:return True
        if result==258:return False  # WAIT_TIMEOUT
        raise ctypes.WinError(ctypes.get_last_error())

    def __enter__(self):
        return self

    def close(self):
        if self.handle:self.k.CloseHandle(self.handle)
        self.handle=None

    def __exit__(self,*args):
        self.close()


class PanelEvent(_Event):
    def __init__(self,home,create=False):
        self.stop=None
        super().__init__(home,'Panel',create)
        if self.owner:
            try:
                with _Event(home,'Removing') as guard:
                    if guard.handle:
                        self.owner=False
                        return
                self.stop=_Event(home,'Stop',create=True)
                if not self.stop.owner:
                    raise RuntimeError('退出信号正在使用，请稍后重试。')
            except BaseException:
                self.close()
                raise

    def show(self):
        self.signal()

    def stop_requested(self):
        return self.owner and self.stop.requested()

    def close(self):
        if self.stop:self.stop.close()
        super().close()


def existing(home,show=True):
    with PanelEvent(home) as event:
        if not event.handle:return False
        if show:event.show()
        return True


@contextmanager
def maintenance(home):
    """Serialize setup and removal before either changes the installation."""
    with _Event(home,'Removing',create=True) as guard:
        if not guard.owner:
            raise RuntimeError('另一个安装或卸载窗口正在处理，请等它完成后再试。')
        yield


@contextmanager
def shutdown(home,port_free,timeout=30):
    """Uninstall has already obtained consent."""
    with maintenance(home), pause_panel(home,port_free,timeout):
        yield


@contextmanager
def pause_panel(home,port_free,timeout=30,*,before_stop=None):
    """Inside maintenance, stop only our panel and hold its event to exclude v45."""
    deadline=time.monotonic()+timeout
    # A concurrent new panel can still be constructing its stop event.
    probe_until=min(deadline,time.monotonic()+.4)
    requested=False
    manual=False
    while True:
        with _Event(home,'Panel',create=True) as panel:
            if panel.owner:
                while not port_free():
                    if (before_stop and not requested) or time.monotonic()>=deadline:
                        raise RuntimeError('18468 仍被占用，请先退出旧版桥接或检查其他程序。')
                    time.sleep(.1)
                yield True
                return
            if not requested:
                with _Event(home,'Stop') as stop:
                    if stop.handle:
                        # Hold the specific panel and stop handles while the user
                        # decides. No other panel can take their place meanwhile.
                        if before_stop:
                            if not before_stop():
                                yield False
                                return
                            deadline=time.monotonic()+timeout
                        stop.signal()
                        requested=True
                    elif time.monotonic()>=probe_until:
                        # Version 45 only supports restoring its control panel.
                        panel.signal()
                        if not before_stop:
                            raise RuntimeError('请在旧版面板点击「退出」，再重新卸载。未删除文件。')
                        print('请在旧版面板点击「退出」。安装窗口将等待两分钟，退出后自动继续。',flush=True)
                        requested=manual=True
                        deadline=time.monotonic()+120
        if time.monotonic()>=deadline:
            if manual:raise RuntimeError('旧版面板仍在运行，请点击「退出」后重新安装。')
            raise RuntimeError('等待桥接退出超时，请稍后重试。')
        time.sleep(.1)


def launch(home,release,hidden=False):
    # Use the verified release's own entry point, including after a rollback.
    # A separate console-less process owns the listener, Tk and the tray icon.
    cmd=[sys.executable,'-I','-B','-X','utf8',str(release/'app/install.py'),'start']
    env=dict(os.environ,WB_PANEL_RELEASE=release.name,WB_PANEL_HIDDEN='1' if hidden else '0')
    return subprocess.Popen(cmd,cwd=home,env=env,creationflags=subprocess.CREATE_NO_WINDOW,
                            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                            close_fds=True)
