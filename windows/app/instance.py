"""One interactive Windows session, one bridge. The only IPC request is 'show panel'."""
import ctypes
import hashlib
import os
from pathlib import Path
import subprocess
import sys

class PanelEvent:
    def __init__(self,home,create=False):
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
        name='Local\\WBClaude-Panel-'+key
        ctypes.set_last_error(0)
        if create:
            self.handle=k.CreateEventW(None,False,False,name)
            self.owner=ctypes.get_last_error()!=183  # ERROR_ALREADY_EXISTS
        else:
            self.handle=k.OpenEventW(2,False,name)  # EVENT_MODIFY_STATE
            self.owner=False
            if not self.handle and ctypes.get_last_error()==2:return
        if not self.handle:raise ctypes.WinError(ctypes.get_last_error())

    def show(self):
        if not self.k.SetEvent(self.handle):raise ctypes.WinError(ctypes.get_last_error())

    def requested(self):
        result=self.k.WaitForSingleObject(self.handle,0)
        if result==0:return True
        if result==258:return False  # WAIT_TIMEOUT
        raise ctypes.WinError(ctypes.get_last_error())

    def __enter__(self):
        return self

    def __exit__(self,*args):
        if self.handle:self.k.CloseHandle(self.handle)
        self.handle=None

def existing(home,show=True):
    with PanelEvent(home) as event:
        if not event.handle:return False
        if show:event.show()
        return True

def launch(home,release,hidden=False):
    # Use the verified release's own entry point, including after a rollback.
    # A separate console-less process owns the listener, Tk and the tray icon.
    cmd=[sys.executable,'-I','-B','-X','utf8',str(release/'app/install.py'),'start']
    env=dict(os.environ,WB_PANEL_RELEASE=release.name,WB_PANEL_HIDDEN='1' if hidden else '0')
    return subprocess.Popen(cmd,cwd=home,env=env,creationflags=subprocess.CREATE_NO_WINDOW,
                            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                            close_fds=True)
