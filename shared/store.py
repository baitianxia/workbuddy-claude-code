class State:
    """One WorkBuddy task and its Claude Code session."""
    def __init__(self,b,meta,base=None):
        self.meta=meta
        self.base=base or Path(tempfile.mkdtemp(dir=b.temp))
        # Used when WorkBuddy names no folder.
        self.workspace=self.base/'chat'
        self.workspace.mkdir(mode=0o700,exist_ok=True)
        AcceptanceStore._private(self.workspace)
        self.io=threading.RLock()
        self.lock,self.current,self.done=threading.Lock(),None,OrderedDict()
        self.seen=set()
        self.activity=_Activity()
        # The folder from WorkBuddy, from the first message on.
        self.origin=self.pin=None
        self.session=self.receipt=None
        self.inventory={}
        # Where the next message branches off: session, message and name.
        self.pending_fork=None
        # What the CLI last reported, and a change it makes with the next message.
        self.cli_mode=self.next_mode=self.plan_from=None
        self.using=None  # The session its last process was started for.

    def restore(self,b,obj):
        self.session=obj['cli']
        if not AcceptanceStore._valid_session(self.session):raise ValueError
        self.pending_fork=_pending_fork(obj)
        _restore_route(self,obj)
        if obj['pin'] is None:return
        root=_real_root(self.meta,b)
        if not root or _identity(root)!=obj['pin']:
            raise Blocked('原项目目录已改变或无法核实。原会话保留，请核对目录或新建任务。')
        self.origin,self.pin=root,obj['pin']


class _SessionStore:
    LIMIT=512*1024

    def __init__(self,root,project=None):
        self.root=Path(root).expanduser().absolute()
        self.project=Path(project).resolve(strict=True) if project is not None else None
        self.fd=None

    def __exit__(self,*args):
        if self.fd is not None:
            # Hot reload retains this store. Only a real close retires unread
            # background text and its anonymous temporary files.
            inbox=getattr(self,'_inbox34',{})
            for ready in inbox.values():
                if 'events' in ready:ready['events'].discard()
            inbox.clear()
            os.close(self.fd)
            self.fd=None

    @staticmethod
    def _valid_session(session):
        if session is None:return True
        try:return isinstance(session,str) and str(uuid.UUID(session))==session
        except ValueError:return False

    def _base(self,sid):
        return self.root/('s-'+digest(sid)[:32] if _WIN_ORIGIN else 'session-'+digest(sid))

    def _binding(self,sid,meta,model):
        project=str(self.project) if self.project else None
        return digest(json.dumps([str(self.root),project,meta,model,sid],separators=(',',':')))

    def chat_bound(self,sid,model):
        # Keep a previous binding without a folder when Desktop starts sending one.
        old=self._base(sid)/'ledger.json'
        if old.is_symlink() or not old.is_file() or old.stat().st_size>self.LIMIT:return False
        return json.loads(_read_consumed(old,self.LIMIT)).get('binding')==self._binding(sid,None,model)

    def state(self,b,sid,meta):
        if self.fd is None or Path(b.temp).resolve()!=self.root or b.project!=self.project:
            raise Blocked('本机会话的根目录不一致。')
        scope=self._binding(sid,meta,b.model)
        base=self._base(sid)
        try:
            base.mkdir(mode=0o700)
            fresh=True
        except FileExistsError:fresh=False
        self._private(base)
        st=State(b,meta,base)
        st.binding=scope
        try:
            if fresh:
                st.seen=_Consumed(self,st,[])
                self.save(st)
                return st
            path=base/'ledger.json'
            self._private(path,False)
            if path.stat().st_size>self.LIMIT:raise ValueError
            obj=json.loads(_read_consumed(path,self.LIMIT))
            if type(obj.get('v')) is not int or obj['v'] not in (2,3):
                raise Blocked('会话记录版本不受支持，请新建任务。')
            if obj['binding']!=scope:
                raise Blocked('会话绑定的目录或模型已改变，请新建任务。')
            ids=obj['consumed']
            if not (type(ids) is list and len(ids)<=4096 and
                all(type(k) is str and re.fullmatch('[0-9a-f]{64}',k) for k in ids)
                and len(set(ids))==len(ids)):raise ValueError
            st.seen=_Consumed(self,st,ids)
            if obj['v']==3:st.seen.restore_pages(obj['consumed_pages'])
            elif 'consumed_pages' in obj:raise ValueError
            st.restore(b,obj)
            return st
        except (ValueError,KeyError,TypeError,OSError,AttributeError):
            raise Blocked('会话记录不完整，无法安全恢复。请新建任务。') from None

    def save(self,st):
        with st.io:self._save(st)

    def _save(self,st):
        if self.fd is None or st.base.parent!=self.root or not self._valid_session(st.session):
            raise Blocked('会话标识异常，已停止。')
        self._private(st.base)
        st.seen.freeze()
        data=dict(v=3 if st.seen.pages else 2,binding=st.binding,pin=st.pin,cli=st.session,
                  pending_fork=st.pending_fork,consumed=sorted(st.seen.tail))
        if getattr(st,'desktop_bound',False):data['desktop_bound']=True
        if st.seen.pages:data['consumed_pages']=st.seen.pages
        self._commit(st.base/'ledger.json',json.dumps(data,ensure_ascii=True,separators=(',',':')).encode('ascii'))
