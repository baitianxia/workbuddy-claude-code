"""Private, display-only checkpoints. This module never invokes the CLI."""


class DeliveryJournal:
    """One writer per user turn. The host serializes access with the task's io lock."""
    _pending = re.compile(r'pending-([a-f0-9]{32})[.]wbr')
    _chunk = 256 * 1024
    _keep = 8  # Undelivered replies per task, newest first.
    _phases = ('sent', 'received', 'output', 'result', 'failed', 'interrupted', 'flushed')

    def __init__(self, store, state, scope):
        self.store = store
        self.state = state
        self.record = dict(v=1, token=uuid.uuid4().hex, scope=scope, created=time.time_ns(),
                           events=[], seq=0, count=0, chain='', pending=True)
        self.buffer = bytearray()
        self.saved = None
        self.last = time.monotonic()
        self.broken = False

    @staticmethod
    def _protect(data, decode=False):
        if os.name == 'nt':
            from bridge import protect
            return protect(data, decode)
        return data

    @classmethod
    def _read(cls, store, path):
        limit = 2 * cls._chunk
        store._private(path.parent)
        store._private(path, False)
        if os.name == 'nt':
            import winfs
            data = winfs.read(path, limit, private=True)
        else:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
                info = os.fstat(f.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > limit):
                    raise ValueError('private record')
                data = f.read(limit + 1)
                if len(data) != info.st_size:
                    raise ValueError('short read')
        return cls._protect(data, True)

    @classmethod
    def _write(cls, store, path, data):
        store._private(path.parent)
        store._commit(path, cls._protect(data))

    @classmethod
    def _metadata(cls, store, path):
        rec = json.loads(cls._read(store, path))
        if (not isinstance(rec, dict) or rec.get('v') != 1
                or not re.fullmatch('[a-f0-9]{32}', rec['token'])
                or not re.fullmatch('[a-f0-9]{64}', rec['scope'])
                or type(rec['seq']) is not int or not 1 <= rec['seq'] < 2**63
                or type(rec['created']) is not int or not 0 < rec['created'] < 2**63
                or type(rec['count']) is not int or not 0 <= rec['count'] <= rec['seq']
                or type(rec['pending']) is not bool
                or not isinstance(rec['events'], list) or not 1 <= len(rec['events']) <= len(cls._phases)
                or any(e not in cls._phases for e in rec['events'])
                or len(set(rec['events'])) != len(rec['events'])
                or rec['pending'] == ('flushed' in rec['events'])
                or ('pickup' in rec and not re.fullmatch('[a-f0-9]{64}', rec['pickup']))
                or not re.fullmatch('[a-f0-9]{64}' if rec['count'] else '', rec['chain'])
                or (rec['pending'] and path.name != 'pending-' + rec['token'] + '.wbr')):
            raise ValueError('invalid checkpoint')
        return rec

    @staticmethod
    def _part(state, rec, i):
        return state.base / ('output-' + rec['token'] + '-' + str(i) + '.wbp')

    @staticmethod
    def _path(state, rec):
        return state.base / ('pending-' + rec['token'] + '.wbr')

    @staticmethod
    def _chain(rec, data):
        return hashlib.sha256((rec['token'] + rec['chain']).encode('ascii') + data).hexdigest()

    def _checkpoint(self, phase):
        if self.broken or not self.record['pending']:
            return
        r = dict(self.record, events=list(self.record['events']))
        try:
            with self.state.io:
                for start in range(0, len(self.buffer), self._chunk):
                    data = bytes(self.buffer[start:start + self._chunk])
                    part = self._part(self.state, r, r['count'])
                    self._write(self.store, part, data)
                    r['chain'] = self._chain(r, data)
                    r['count'] += 1
                    r['seq'] += 1
                self.buffer.clear()
                if phase not in r['events']:
                    r['events'].append(phase)
                r['seq'] += 1
                self._write(self.store, self._path(self.state, r), json.dumps(r).encode())
                self.record = r
                self.saved = dict(r)
                self.last = time.monotonic()
        except Exception:
            # Losing an optional checkpoint never changes execution or authorization.
            self.broken = self.state.delivery_fault = True
            self.buffer.clear()
            for i in range(self.record['count'], r['count']):
                try:
                    self.store._private(self.state.base)
                    self._part(self.state, r, i).unlink(missing_ok=True)
                except Exception:
                    break

    def note(self, phase, scope=None):
        if scope is not None:
            self.record['scope'] = scope
        if phase not in self.record['events'] or self.buffer:
            self._checkpoint(phase)

    def public(self, text):
        if self.broken or not text:
            return
        try:
            self.buffer.extend(text.encode('utf-8'))
        except UnicodeError:
            self.broken = self.state.delivery_fault = True
            self.buffer.clear()
            return
        if (not self.record['count'] or len(self.buffer) >= self._chunk
                or time.monotonic() - self.last > 1):
            self._checkpoint('output')

    @classmethod
    def records(cls, store, state, scope, *, latest=False):
        store._private(state.base)
        scopes = {scope} if isinstance(scope, str) else scope
        found = []
        for path in state.base.iterdir():
            if not cls._pending.fullmatch(path.name) and not (latest and path.name == 'last.wbr'):
                continue
            try:
                rec = cls._metadata(store, path)
            except Exception:
                state.delivery_fault = True
                continue
            if rec['scope'] in scopes and (rec['pending'] or latest):
                found.append(rec)
        return sorted(found, key=lambda r: r['created'])

    @classmethod
    def public_text(cls, store, state, rec):
        body = bytearray()
        check = dict(token=rec['token'], chain='')
        for i in range(rec['count']):
            data = cls._read(store, cls._part(state, rec, i))
            check['chain'] = cls._chain(check, data)
            body.extend(data)
        if rec['chain'] != check['chain']:
            raise ValueError('incomplete checkpoint')
        return body.decode('utf-8')

    @classmethod
    def prune(cls, store, state):
        """Forget the oldest replies nobody asked for. The running turn is the newest."""
        with state.io:
            store._private(state.base)
            names = [path.name for path in state.base.iterdir()]
            found = sorted((((state.base / name).lstat().st_mtime_ns, name)
                            for name in names if cls._pending.fullmatch(name)), reverse=True)
            for _, name in found[cls._keep:]:
                token = cls._pending.fullmatch(name)[1]
                # Without its record a leftover part can never be delivered.
                (state.base / name).unlink(missing_ok=True)
                for part in names:
                    if part.startswith('output-' + token + '-') and part.endswith('.wbp'):
                        (state.base / part).unlink(missing_ok=True)

    @classmethod
    def flushed(cls, store, state, record):
        """Acknowledge exactly this response, never another turn or a later revision."""
        with state.io:
            try:
                path = cls._path(state, record)
                store._private(state.base)
                if not os.path.lexists(path):
                    return
                rec = cls._metadata(store, path)
                if (not rec['pending'] or rec['scope'] != record['scope']
                        or rec['seq'] != record['seq']):
                    return
                rec['seq'] += 1
                rec['events'].append('flushed')
                rec['pending'] = False
                rec.pop('pickup', None)
                # Seal the receipt before removing anything. A failed cleanup
                # must not cause a second delivery of acknowledged text.
                cls._write(store, path, json.dumps(rec).encode())
                for i in range(rec['count']):
                    cls._part(state, rec, i).unlink(missing_ok=True)
                if os.name == 'nt':
                    import winfs
                    winfs.commit(path, state.base / 'last.wbr')
                else:
                    os.replace(path, state.base / 'last.wbr')
            except Exception:
                state.delivery_fault = True
