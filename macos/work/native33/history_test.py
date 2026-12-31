"""Offline CLI history checks. All homes and repositories are disposable."""
import json, re, tempfile, sys, unittest, uuid
from unittest.mock import patch
from pathlib import Path

D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native32'))
from engine_fixture import load_engine

m=load_engine()
CLAUDE=str(Path.home()/'.local/bin/claude')

def sid():
    return str(uuid.uuid4())

class SessionTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(dir=D)
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        m.REAL_HOME=self.root/'private-home'
        self.folder=m.REAL_HOME/'项目'/'repo'
        self.folder.mkdir(parents=True,mode=0o700)
        (self.folder/'.git').mkdir()
        live=self.root/'watcher/work/live'
        live.mkdir(parents=True,mode=0o700)
        base=live/'state'
        base.mkdir(mode=0o700)
        project=m._setup_live(live)
        self.b=m.One(base,'/do-not-start',1,project)
        self.addCleanup(self.b.close)
        self.store=m.AcceptanceStore(base,project).__enter__()
        self.addCleanup(self.store.__exit__,None,None,None)
        self.b.store=self.store
        self.task=sid()
        self.s=self.bind(self.task)
        self.t=self.turn()
        self.answers=[]
        self.allow=True
        self.cards=[]
        self.output=[]
    def bind(self,name):
        s=self.store.state(self.b,name,str(self.folder))
        s.origin,s.pin=self.folder,m._identity(self.folder)
        return s
    def turn(self):
        t=m.Turn(self.b,self.s,sid(),'/context',True)
        t.desktop_proof=True
        def request(title,summary,options):
            self.cards.append([title,summary,options])
            self.assertLessEqual(len(options),4)
            self.assertEqual(len(options),len(dict(options)))
            label=self.answers.pop(0)
            return options[label][0] if type(label) is int else label
        t.request=request
        t.emit=lambda v:self.output.append(v)
        return t
    def msg(self,prompt):
        self.t.prompt=prompt
        return self.t.execute()
    def make(self,name=None,s=None,folder=None,**row):
        name=name or sid()
        root=(s or self.s).base/'claude'/'projects'/re.sub('[^a-zA-Z0-9]','-',str(self.folder))
        root.mkdir(parents=True,exist_ok=True)
        file=root/(name+'.jsonl')
        data=dict(type='user',isSidechain=False,cwd=str(folder or self.folder),sessionId=name,message=dict(content='SECRET_DO_NOT_SHOW'))
        file.write_text(json.dumps({**data,**row})+'\n')
        return file
    def rows(self):
        return m._hist_sessions(self.t)
    def test_noop(self):
        self.assertIn('没有',self.msg('/resume'))
    def test_nonidentifier(self):
        self.make()
        for text in ('/resume ../a','/resume abcd','/resume 1234;ls'):
            self.assertIn('至少',self.msg(text))
        self.assertFalse(self.cards)
    def test_only_sessions_of_this_folder_are_listed(self):
        one,below=self.make(),self.make(folder=self.folder/'src')
        self.make(folder=self.root/'elsewhere')
        self.make(s=self.bind(sid()))
        self.make(isSidechain=True)
        self.make().write_text('{broken\n')
        self.assertEqual(set(self.rows()),{one.stem,below.stem})
    def test_the_cli_answers_without_desktop_or_cards(self):
        self.make()
        for field in ('desktop_proof','can_ask'):
            self.t=self.turn()
            setattr(self.t,field,False)
            with patch.object(self.t,'_native',return_value='CLI') as native:
                self.assertEqual(self.msg('/cc-branch'),'CLI')
                native.assert_called_once_with('/branch')
    def test_replace_project(self):
        self.make()
        self.folder.rename(self.root/'moved')
        self.folder.mkdir()
        (self.folder/'.git').mkdir()
        with self.assertRaises(m.Blocked):self.msg('/resume')
    def test_paging(self):
        for _ in range(7):self.make()
        self.answers=['下一页','下一页','上一页','取消']
        self.assertIn('取消',self.msg('/resume'))
        self.assertEqual(len(self.cards),4)
    def test_active(self):
        self.s.session=self.make().stem
        self.assertIn('可以直接继续',self.msg('/resume '+self.s.session[:8]))
    def test_choice_conflict(self):
        self.make(name='abababab-0000-4000-abcd-123456789012')
        self.make(name='abababab-0000-4000-abcd-123456789013')
        self.assertIn('唯一',self.msg('/resume abababab'))
    def test_selection_is_local_and_replaces_a_pending_copy(self):
        current=self.s.session=self.make().stem
        source=self.make().stem
        with patch.object(m,'Native',side_effect=AssertionError('unexpected CLI probe')):
            for expected in (current,source):
                with self.subTest(expected=expected):
                    self.t=self.turn()
                    before=self.s.session
                    self.msg('/branch 试验')
                    self.assertEqual((self.s.session,self.s.pending_fork),(before,[before,None,'试验']))
                    self.msg('/resume '+expected)
                    self.assertEqual((self.s.session,self.s.pending_fork),(expected,None))
        self.assertFalse(self.cards)
    def test_bad_fork_init_keeps_current(self):
        self.b.claude=CLAUDE
        self.msg('/context')
        source=self.s.session
        self.t=self.turn()
        self.msg('/branch')
        self.t=self.turn()
        init=m.Native.initialize
        def wrong_id(job,event):
            self.assertEqual(job.resume,source)
            self.assertNotEqual(job.fork_id,source)
            return init(job,dict(event,session_id=source))
        with patch.object(m.Native,'initialize',wrong_id):
            with self.assertRaises(m.Blocked):self.msg('/context')
        for state in (self.s,self.store.state(self.b,self.task,str(self.folder))):
            self.assertEqual((state.session,state.pending_fork),(source,[source,None,'']))
    def test_disappeared_pending_source_cannot_send_to_the_current_session(self):
        source=self.make()
        current=self.s.session=source.stem
        self.msg('/branch')
        source.unlink()
        self.t=self.turn()
        with patch.object(m.subprocess,'Popen',side_effect=AssertionError('unexpected CLI launch')) as spawn:
            with self.assertRaises(m.Blocked):self.msg('/context')
            spawn.assert_not_called()
        self.assertEqual((self.s.session,self.s.pending_fork),(current,[current,None,'']))
    def test_real_cli_copy_and_resume(self):
        self.b.claude=CLAUDE
        self.msg('/context')
        source=self.s.session
        self.assertTrue(source,self.output)
        self.assertEqual(set(self.rows()),{source})
        path=self.rows()[source][1]
        original=path.read_bytes()
        self.t=self.turn()
        self.msg('/branch 副本')
        self.assertEqual(set(self.rows()),{source})
        self.s=self.store.state(self.b,self.task,str(self.folder))
        self.assertEqual((self.s.session,self.s.pending_fork),(source,[source,None,'副本']))
        self.t=self.turn()
        self.msg('/context')
        fork=self.s.session
        self.assertIsNone(self.s.pending_fork)
        self.assertNotEqual(source,fork)
        # The old process flushes CLI metadata on EOF. The original
        # transcript bytes and all conversation entries must stay intact.
        saved=path.read_bytes()
        self.assertTrue(saved.startswith(original))
        for row in saved[len(original):].splitlines():
            self.assertIn(json.loads(row)['type'],('last-prompt','cost-state'))
        self.assertEqual(set(self.rows()),{source,fork})
        for sid in (source,fork):
            self.t=self.turn()
            self.msg('/resume '+sid[:12])
            self.assertEqual(self.s.session,sid)
            self.assertEqual(self.store.state(self.b,self.task,str(self.folder)).session,sid)
        self.answers=['取消']
        self.msg('/resume')
        self.assertTrue(any('副本（当前）' in label for label,_ in self.cards[0][2]),self.cards)

if __name__=='__main__':unittest.main()
