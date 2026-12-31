"""Optional Windows notification icon. Attach and detach on Tk's UI thread."""
import os

# Win32 retains a raw function pointer until its window class is unregistered.
_classes = {}


def attach(root, show):
    """Return an idempotent cleanup function, or None if the tray is unavailable.

    Both buttons restore the panel. Quitting stays on the panel so a stray
    notification click cannot interrupt a running task or an approval.
    """
    if os.name != 'nt':
        return None
    import ctypes as c
    from ctypes import wintypes as w

    user = c.WinDLL('user32', use_last_error=True)
    shell = c.WinDLL('shell32', use_last_error=True)
    kernel = c.WinDLL('kernel32', use_last_error=True)
    H, U, S = w.HANDLE, w.UINT, w.LPCWSTR
    args = (H, U, c.c_size_t, c.c_ssize_t)
    WndProc = c.WINFUNCTYPE(c.c_ssize_t, *args)

    class WindowClass(c.Structure):
        _fields_ = [('style', U), ('proc', WndProc), ('classExtra', c.c_int),
                    ('windowExtra', c.c_int), ('instance', H), ('icon', H),
                    ('cursor', H), ('background', H), ('menu', S), ('name', S)]

    class Icon(c.Structure):
        _fields_ = [('size', U), ('window', H), ('id', U), ('flags', U),
                    ('message', U), ('icon', H), ('tip', c.c_wchar * 128),
                    ('state', U), ('stateMask', U), ('info', c.c_wchar * 256),
                    ('version', U), ('title', c.c_wchar * 64), ('infoFlags', U),
                    ('guid', w.DWORD * 4), ('balloonIcon', H)]

    def fn(lib, name, result, *params):
        func = getattr(lib, name)
        func.restype, func.argtypes = result, params
        return func

    instance = fn(kernel, 'GetModuleHandleW', H, S)(None)
    default = fn(user, 'DefWindowProcW', c.c_ssize_t, *args)
    register = fn(user, 'RegisterClassW', w.WORD, c.POINTER(WindowClass))
    unregister = fn(user, 'UnregisterClassW', w.BOOL, S, H)
    create = fn(user, 'CreateWindowExW', H, w.DWORD, S, S, w.DWORD,
                c.c_int, c.c_int, c.c_int, c.c_int, H, H, H, H)
    destroy = fn(user, 'DestroyWindow', w.BOOL, H)
    notify = fn(shell, 'Shell_NotifyIconW', w.BOOL, w.DWORD, c.POINTER(Icon))
    taskbar = fn(user, 'RegisterWindowMessageW', U, S)('TaskbarCreated')
    icon = Icon()
    icon.size, icon.id, icon.message = c.sizeof(icon), 1, 0x8001  # WM_APP + 1
    icon.flags = 0x87  # NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP
    icon.icon = fn(user, 'LoadIconW', H, H, H)(None, 32512)  # shared IDI_APPLICATION
    icon.tip = 'WorkBuddy × Claude Code · 点击打开控制面板'
    if not instance or not taskbar or not icon.icon:
        return None

    closed = restore = False
    retries = 0
    timer = None

    @WndProc
    def receive(hwnd, message, wp, lp):
        # Never call Tk or re-enter Explorer inside a Windows callback.
        nonlocal restore, retries
        if message == icon.message:
            # Mouse release, context menu, NIN_SELECT or NIN_KEYSELECT.
            if lp & 0xffff in (0x202, 0x205, 0x7b, 0x400, 0x401, 0x405):
                restore = True
            return 0
        if message == taskbar:
            retries = 12
            return 0
        return default(hwnd, message, wp, lp)

    def publish():
        if not notify(0, c.byref(icon)):  # NIM_ADD
            return False
        icon.version = 4
        notify(4, c.byref(icon))  # NIM_SETVERSION, legacy events also accepted
        return True

    def poll():
        nonlocal retries, timer, restore
        if closed:
            return
        if retries:
            retries -= 1
            if publish() or notify(1, c.byref(icon)):  # already present after display change
                retries = 0
        timer = root.after(120 if not retries else 500, poll)
        if restore:
            restore = False
            show()

    name = 'WBClaudeTray_' + os.urandom(8).hex()
    window_class = WindowClass(proc=receive, instance=instance, name=name)
    if not register(c.byref(window_class)):
        return None
    _classes[name] = receive

    def cleanup():
        nonlocal closed
        if closed:
            return
        closed = True
        if timer is not None:
            try:
                root.after_cancel(timer)
            except Exception:
                pass  # Tk may already have been destroyed.
        if icon.window:
            notify(2, c.byref(icon))  # NIM_DELETE
            destroy(icon.window)
        if unregister(name, instance):
            _classes.pop(name, None)

    def popup(text):
        if closed or not icon.window:return
        # Preserve the shell's callback/tip flags for Explorer restarts.
        balloon=Icon.from_buffer_copy(icon)
        balloon.flags=0x10  # NIF_INFO
        balloon.title='WorkBuddy × Claude Code'
        balloon.info=text[:240]
        balloon.infoFlags=1  # NIIF_INFO
        notify(1,c.byref(balloon))  # NIM_MODIFY
    cleanup.popup=popup

    try:
        # An invisible top-level window receives TaskbarCreated broadcasts;
        # a message-only window does not. Tk pumps its messages on this thread.
        icon.window = create(0x80, name, '', 0x80000000, 0, 0, 0, 0, None, None, instance, None)
        if icon.window and publish():
            timer = root.after(120, poll)
            root.bind('<Destroy>', lambda e: cleanup() if e.widget is root else None, add='+')
            return cleanup
    except Exception:
        cleanup()
        raise
    cleanup()
    return None
