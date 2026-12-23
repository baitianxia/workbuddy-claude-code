"""Small native control panel. WorkBuddy remains the only conversation surface."""
import os, queue, threading, webbrowser, ctypes
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import bridge
def run(home,hidden=False):
    from instance import PanelEvent
    with PanelEvent(home,create=True) as event:
        if not event.owner:
            if not hidden:event.show()
            return
        _run(home,hidden,event)

def _run(home,hidden,event):
    if os.name=='nt':
        try:ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (OSError,AttributeError):pass
    root=tk.Tk()
    if hidden:root.withdraw()
    root.title('WorkBuddy  ×  Claude Code    |    Windows 试用版 45')
    root.configure(bg='#f4f6f8')
    root.option_add('*Font',('Microsoft YaHei UI',10))
    styles=ttk.Style()
    try:styles.theme_use('vista')
    except tk.TclError:pass
    styles.configure('TButton',padding=(9,5))
    styles.configure('TEntry',padding=5)
    events=queue.Queue()
    stop=threading.Event()
    current=None
    closing=False
    work=tk.Frame(root,bg='#f4f6f8',padx=23,pady=17)
    work.pack(fill='both',expand=True)
    work.columnconfigure(0,weight=1)
    def label(parent,text,color='#193144',size=10,bold=False,**args):
        return tk.Label(parent,text=text,font=('Microsoft YaHei UI',size,'bold' if bold else 'normal'),
                bg=parent['bg'],fg=color,anchor='w',justify='left',**args)
    label(work,'Claude Code 连接服务',size=16,bold=True).grid(row=0,column=0,sticky='w')
    status=label(work,'正在检查…',color='#00735d',bold=True,wraplength=590)
    status.grid(row=1,column=0,sticky='ew',pady=(3,12))
    config=tk.Frame(work,bg='white',padx=14,pady=12)
    config.grid(row=2,column=0,sticky='ew')
    config.columnconfigure(1,weight=1)
    project=tk.StringVar()
    message=tk.StringVar(value='只把连接密钥填进 WorkBuddy 的 API Key 字段，请勿发到聊天里。')
    def select():
        p=filedialog.askdirectory(title='选择本机用户目录下的项目',mustexist=True,initialdir=Path.home())
        if p:
            try:project.set(str(bridge.pin_path(home,p)))
            except Exception as exc:messagebox.showerror('无法绑定项目',str(exc),parent=root)
    def demo():
        try:project.set(str(bridge.sample(home)))
        except Exception as exc:message.set(str(exc))
    label(config,'聊天由本机 Claude Code 处理，沿用已有服务提供方，可能联网并产生费用。',
          color='#546678',size=9,wraplength=550).grid(row=0,column=0,columnspan=3,sticky='ew')
    label(config,'项目目录').grid(row=1,column=0,sticky='w',pady=9)
    ttk.Entry(config,textvariable=project,state='readonly',width=43).grid(row=1,column=1,sticky='ew',pady=9)
    buttons=tk.Frame(config,bg='white')
    buttons.grid(row=2,column=1,sticky='w')
    change=ttk.Button(buttons,text='选择目录…',command=select)
    sample=ttk.Button(buttons,text='试用目录',command=demo)
    auto=ttk.Button(buttons,text='按任务自动识别',command=lambda:project.set(''))
    for button in (change,sample,auto):button.pack(side='left',padx=(0,6))
    label(config,'在 WorkBuddy 新任务中打开同一目录。更换项目前请先停止服务。',color='#546678',size=9).grid(row=3,column=0,columnspan=3,sticky='w',pady=(9,0))
    actions=tk.Frame(work,bg=work['bg'])
    actions.grid(row=3,column=0,sticky='ew',pady=10)
    def notify(kind,info):events.put((kind,info))
    def enable(active):
        for w in (change,sample,auto,start,verify):w.config(state='disabled' if active else 'normal')
        halt.config(state='normal' if active else 'disabled')
    def start_it(diag=False):
        nonlocal current
        if current is not None:return
        pin=None if diag else project.get()
        stop.clear()
        enable(True)
        status.config(text='正在准备…',fg='#485973')
        def job():
            try:
                if diag:
                    notify('starting','正在检查本机 Claude Code、端口和密钥，不发送对话。')
                    bridge.offline(home)
                if not stop.is_set():bridge.serve(home,bridge.CLI,pin,stop,notify,diagnostic=diag)
                notify('done','本机连接自检通过。点击「启动」后到 WorkBuddy 发送消息。' if diag and not stop.is_set() else '服务已停止。')
            except Exception as exc:
                if stop.is_set():
                    notify('done','服务已停止。')
                    return
                info=str(exc)[:210] or type(exc).__name__
                notify('error',info)
        current=threading.Thread(target=job,name='local-service')
        current.start()
    def halt_it():
        stop.set()
        halt.config(state='disabled')
        status.config(text='正在停止，等待本机进程退出…',fg='#485973')
    start=ttk.Button(actions,text='启动',command=start_it)
    halt=ttk.Button(actions,text='停止',command=halt_it)
    verify=ttk.Button(actions,text='连接自检',command=lambda:start_it(True))
    for b in (start,halt,verify):b.pack(side='left',padx=(0,8))
    ttk.Button(actions,text='下载 WorkBuddy ↗',command=lambda:webbrowser.open('https://www.workbuddy.cn/app-download/')).pack(side='right')
    link=tk.Frame(work,bg='white',padx=14,pady=10)
    link.grid(row=4,column=0,sticky='ew')
    link.columnconfigure(1,weight=1)
    label(link,'WorkBuddy  ·  自定义模型',size=11,bold=True).grid(row=0,column=0,columnspan=3,sticky='w')
    label(link,'选择 OpenAI 兼容协议，打开工具调用。填完整地址时开启「自定义协议」。',color='#546678',size=9).grid(row=1,column=0,columnspan=3,sticky='w',pady=(3,9))
    def copy(title,get):
        try:
            data=get()
            root.clipboard_clear()
            root.clipboard_append(data)
            message.set('已复制'+title+('。请只粘贴到 API Key，使用后请清理剪贴板。' if title=='连接密钥' else '。'))
        except Exception as exc:message.set('复制失败。'+type(exc).__name__)
    for i,(title,value,get) in enumerate([
        ('接口地址',bridge.URL,lambda:bridge.URL),
        ('模型 ID',bridge.LABEL,lambda:bridge.LABEL),
        ('连接密钥','••••••••  仅当前 Windows 用户',lambda:bridge.key(home))],2):
        label(link,title).grid(row=i,column=0,sticky='w',padx=(0,10))
        label(link,value,color='#31495c',size=9).grid(row=i,column=1,sticky='w')
        ttk.Button(link,text='复制',width=6,command=lambda t=title,g=get:copy(t,g)).grid(row=i,column=2,sticky='e',pady=2)
    ttk.Button(config,text='复制目录',width=8,command=lambda:copy('目录',project.get) if project.get() else message.set('自动识别模式请在 WorkBuddy 中选择项目。')).grid(row=1,column=2,padx=(6,0))
    label(work,'',color='#526675',size=9,textvariable=message,wraplength=590).grid(row=5,column=0,sticky='ew',pady=(9,0))
    label(work,'点 × 转入后台。双击 02-Start.cmd 找回面板。点击「退出」结束后台进程。',size=9).grid(row=6,column=0,sticky='ew',pady=(3,0))
    def show():
        if closing:return
        root.deiconify()
        root.lift()
    def closing_now():
        nonlocal closing
        if closing:return
        show()
        if current is None:root.destroy();return
        if messagebox.askokcancel('停止本机服务','将中断正在进行的生成或审批。已执行的操作不会撤销。',parent=root):
            closing=True
            halt_it()
    def poll():
        nonlocal current
        if event.requested():show()
        while not events.empty():
            k,text=events.get_nowait()
            status.config(text=text,fg='#b12e1b' if k=='error' else '#00735d')
            if k=='error':show()
            if k in ('error','done'):
                current=None
                if closing:root.destroy();return
                enable(False)
        root.after(140,poll)
    ttk.Button(actions,text='退出',command=closing_now).pack(side='left',padx=(0,8))
    root.protocol('WM_DELETE_WINDOW',root.withdraw)
    try:
        import tray
        cleanup=tray.attach(root,show,closing_now)
    except Exception:cleanup=None
    demo()
    root.after(150,start_it)
    root.after(100,poll)
    try:root.mainloop()
    finally:
        stop.set()
        if cleanup:cleanup()

