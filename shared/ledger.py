def _live_log(b,event,**data):
    if getattr(b,'live',False):
        # Diagnostic output is never a permission or delivery receipt.
        with contextlib.suppress(OSError,ValueError):trace(b.temp,event,**data)


def digest(s):return hashlib.sha256(s.encode()).hexdigest()


def _setup_live(home):
    # The resident launcher uses this path solely as its stable store identity.
    anchor=home/'验收项目'
    anchor.mkdir(mode=0o700,exist_ok=True)
    live_tree(anchor)
    return anchor


def _identity(p):
    st=p.lstat()
    return f'{st.st_dev}.{st.st_ino}'


def _real_active(s):
    """Whether the task works in the folder that WorkBuddy selected for it."""
    return s.origin is not None


def _scope(s,b):
    if not _real_active(s):return s.workspace
    if s.origin!=_real_root(s.meta,b) or _identity(s.origin)!=s.pin:
        raise Blocked('项目已移动或替换，已停止。请新建任务重新选择。')
    return s.origin


def _claim_input(st,key):
    # Dropping the message header must not turn a delivered request into
    # a new submission. Commit the fallback ID in the same ledger write.
    keys=(key,(key[0],'user','')) if key[2] else (key,)
    if isinstance(st.seen,set):st.seen.update(keys)
    else:st.seen.add(*keys)


class _Consumed:
    def __init__(self,store,state,items):
        self.store,self.state,self.ids=store,state,set(items)
        self.pages=[]
        self.tail=set(self.ids)

    # Keep all replay keys, including those of expired cards. Seal full
    # batches before committing the ledger which references them. An
    # interrupted save can leave an unused page, never a missing tombstone.
    PAGE=2048

    def restore_pages(self,pages):
        if type(pages) is not list or not pages:raise ValueError
        for name in pages:
            if type(name) is not str or not re.fullmatch('[0-9a-f]{64}',name):raise ValueError
            path=self.state.base/('consumed-'+name+'.json')
            self.store._private(path,False)
            if path.stat().st_size>self.PAGE*68:raise ValueError
            raw=_read_consumed(path,self.PAGE*68)
            if hashlib.sha256(raw).hexdigest()!=name:raise ValueError
            rows=json.loads(raw)
            if (type(rows) is not list or len(rows)!=self.PAGE
                    or not all(type(k) is str and re.fullmatch('[0-9a-f]{64}',k) for k in rows)
                    or len(set(rows))!=self.PAGE or not self.ids.isdisjoint(rows)):raise ValueError
            self.ids.update(rows)
            self.pages.append(name)

    def freeze(self):
        while len(self.tail)>=self.PAGE:
            rows=sorted(self.tail)[:self.PAGE]
            raw=json.dumps(rows,separators=(',',':')).encode('ascii')
            name=hashlib.sha256(raw).hexdigest()
            self.store._commit(self.state.base/('consumed-'+name+'.json'),raw)
            self.pages.append(name)
            self.tail.difference_update(rows)

    def __len__(self):
        return len(self.ids)

    def __contains__(self,key):
        return digest(json.dumps(key,separators=(',',':'))) in self.ids

    def add(self,key,*aliases):
        with self.state.io:self._add(key,*aliases)

    def _add(self,key,*aliases):
        if key in self:raise Blocked('该请求已处理或已取消。')
        for item in (key,*aliases):
            mark=digest(json.dumps(item,separators=(',',':')))
            if mark not in self.ids:
                self.ids.add(mark)
                self.tail.add(mark)
        # Called before turn.thread.start or turn.wait.put. Do not signal a tool
        # if the durable request tombstone could not be committed.
        try:self.store.save(self.state)
        except (Blocked,OSError,ValueError):
            # The new request hasn't been dispatched. Keep its in-memory
            # replay key and let an unrelated running turn continue.
            t=self.state.current
            if t and t.thread.ident is None:self.state.current=None
            raise Blocked('未能保存防重复记录，本次请求未提交。请检查本机存储。') from None
