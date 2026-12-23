"""Offline CLI history checks. All homes and repositories are disposable."""
import json, os, tempfile, sys, time, unittest, uuid, types
from unittest.mock import patch
from pathlib import Path

D=Path(__file__).resolve().parent
source=Path(sys.argv.pop(1)).resolve(strict=True) if len(sys.argv)>1 and sys.argv[1].endswith('.command') else D/'base.command'
m=types.ModuleType('history_engine')
m.__file__=str(source)
text=source.read_text()
if source==D/'base.command':
    text=text.split("if __name__=='__main__':")[0]
    text=text.replace("self.resume=self.st.session","self.resume=getattr(turn,'history_source',None) or self.st.session\n        self.fork_id=getattr(turn,'history_fork',None)")
    text=text.replace("if self.resume:opts+=['--resume',self.resume]","if self.resume:opts+=['--resume',self.resume]\n        if self.fork_id:opts+=['--fork-session','--session-id',self.fork_id]")
    text=text.replace("self.resume and self.resume!=e['session_id']","self.resume and (self.fork_id or self.resume)!=e['session_id']")
    text=text.replace("self.st.session=self.session\n        if getattr(self.b,'store',None):self.b.store.save(self.st)","if not getattr(self.turn,'history_source',None):\n            self.st.session=self.session\n            if getattr(self.b,'store',None):self.b.store.save(self.st)")
    text=text.replace("        if msg in ('停用扩展','关闭扩展'):","        r=history_action(self,msg)\n        if r is not None:return r\n        if msg in ('停用扩展','关闭扩展'):")
    text+='\n'+(D/'history.py').read_text()
exec(compile(text,str(source),'exec'),m.__dict__)
CLAUDE=str(Path.home()/'.local/bin/claude')

def sid():
    return str(uuid.uuid4())

class SessionTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(dir=D)
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        m.REAL_HOME=self.root/'private-home'
        self.folder=m.REAL_HOME/'projects'/'repo'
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
        s.mode='跟随 Claude Code'
        return s
    def turn(self):
        t=m.Turn(self.b,self.s,sid(),'/context',True)
        t.desktop_proof=True
        def request(title,summary,options):
            self.cards.append([title,summary,options])
            self.assertLessEqual(len(options),4)
            self.assertEqual(len(options),len(dict(options)))
            t.until=time.monotonic()+180
            label=self.answers.pop(0)
            return options[label][0] if type(label) is int else label
        t.request=request
        t.emit=lambda v:self.output.append(v)
        return t
    def msg(self,prompt):
        self.t.prompt=prompt
        return self.t.execute()
    def make(self,name=None,s=None,folder=None,d='test'):
        name=name or sid()
        s=s or self.s
        root=s.base/'claude'/'projects'/d
        root.mkdir(parents=True,exist_ok=True,mode=0o700)
        (s.base/'claude'/'projects').chmod(0o700)
        file=root/(name+'.jsonl')
        data={'type':'user','isSidechain':False,'cwd':str(folder or self.folder),'sessionId':name,'message':'SECRET_DO_NOT_SHOW'}
        file.write_text(json.dumps(data)+'\n')
        file.chmod(0o600)
        return file
    def rows(self):
        return m._hist_scan(self.t,m._hist_scope(self.t))
    def test_noop(self):
        self.assertIsNone(m.history_action(self.t,'继续以前的会话'))
        self.assertIn('没有',self.msg('历史会话'))
    def test_nonidentifier(self):
        self.make()
        for text in ('/resume ../a','/fork *','恢复会话 abcd','切换会话 1234;ls'):
            self.assertIn('至少',self.msg(text))
        self.assertFalse(self.cards)
    def test_only_current_project(self):
        one=self.make()
        self.make(folder=self.root/'elsewhere')
        self.make(s=self.bind(sid()))
        self.assertEqual(set(self.rows()),{one.stem})
    def test_conflict(self):
        one=self.make()
        self.make(one.stem,d='else')
        self.assertFalse(self.rows())
    def test_ignore_nested_agents(self):
        one=self.make()
        row=json.loads(one.read_bytes())
        row['isSidechain']=True
        one.write_text(json.dumps(row)+'\n')
        self.assertFalse(self.rows())
    def test_corrupt(self):
        one=self.make()
        one.write_text('{broken\n')
        self.assertFalse(self.rows())
    def test_wrong_uuid(self):
        one=self.make()
        one.write_text(one.read_text().replace(one.stem,sid()))
        self.assertFalse(self.rows())
    def test_link(self):
        one=self.make()
        other=self.root/'fake.json'
        one.rename(other)
        one.symlink_to(other)
        self.assertFalse(self.rows())
    def test_hardlink(self):
        one=self.make()
        os.link(one,self.root/'alternative')
        self.assertFalse(self.rows())
    def test_other_permissions(self):
        one=self.make()
        one.chmod(0o644)
        self.assertFalse(self.rows())
    def test_wrong_directory(self):
        self.make()
        self.s.base=self.root
        with self.assertRaises(m.Blocked):self.msg('历史会话')
    def test_no_workbuddy(self):
        self.make()
        self.t.desktop_proof=False
        with self.assertRaises(m.Blocked):self.msg('历史会话')
    def test_no_card(self):
        self.make()
        self.t.can_ask=False
        self.assertIn('需要',self.msg('恢复会话'))
    def test_replace_project(self):
        self.make()
        self.folder.rename(self.root/'moved')
        self.folder.mkdir()
        (self.folder/'.git').mkdir()
        with self.assertRaises(m.Blocked):self.msg('历史会话')
    def test_missing_after_approval(self):
        one=self.make()
        self.t.approval=lambda *args:one.unlink() or True
        with self.assertRaises(m.Blocked):self.msg('/fork '+one.stem)
    def test_wrong_cwd_tail(self):
        one=self.make()
        row=json.loads(one.read_bytes())
        row['cwd']=str(self.root)
        with one.open('a') as f:f.write(json.dumps(row)+'\n')
        self.answers=[m.YES]
        with self.assertRaises(m.Blocked):self.msg('/resume '+one.stem)
    def test_expired(self):
        one=self.make()
        self.t.approval=lambda *args:True
        with self.assertRaises(m.Blocked):self.msg('/resume '+one.stem)
    def test_deny(self):
        self.s.session=sid()
        one=self.make()
        old=self.s.session
        self.answers=[m.NO]
        self.assertIn('取消',self.msg('/fork '+one.stem))
        self.assertEqual(self.s.session,old)
    def test_paging(self):
        for _ in range(7):self.make()
        self.answers=['下一页','下一页','上一页',0,'取消']
        self.assertIn('取消',self.msg('历史会话'))
        self.assertNotIn('SECRET_DO_NOT_SHOW',str(self.cards))
        self.assertEqual(len(self.cards),5)
    def test_active(self):
        self.s.session=self.make().stem
        self.assertIn('已在',self.msg('/resume '+self.s.session[:8]))
    def test_choice_conflict(self):
        self.make(name='abababab-0000-4000-abcd-123456789012')
        self.make(name='abababab-0000-4000-abcd-123456789013')
        self.assertIn('唯一',self.msg('/resume abababab'))
    def test_bad_result_keeps_current(self):
        current=self.s.session=sid()
        one=self.make()
        class Broken:
            def __init__(other,t,folder,ext):
                other.session=sid()
            def run(other,prompt):
                self.s.session=other.session
        self.answers=[m.YES]
        with patch.object(m,'Native',Broken):
            with self.assertRaises(m.Blocked):self.msg('/fork '+one.stem)
        self.assertEqual(self.s.session,current)
    def test_real_cli_fork_resume(self):
        self.b.claude=CLAUDE
        self.t.prompt='/context'
        self.msg('/context')
        source=self.s.session
        self.assertTrue(source,self.output)
        self.assertEqual(set(self.rows()),{source})
        path=self.s.base/'claude/projects'/self.rows()[source][0]/(source+'.jsonl')
        original=path.read_bytes()
        self.answers=[m.YES]
        self.t=self.turn()
        self.assertIn('已分叉',self.msg('/fork'))
        fork=self.s.session
        self.assertNotEqual(source,fork)
        self.assertEqual(original,path.read_bytes())
        self.assertEqual(set(self.rows()),{source,fork})
        self.assertEqual(self.store.state(self.b,self.task,str(self.folder)).session,fork)
        self.t=self.turn()
        self.answers=[m.YES]
        self.assertIn('已恢复',self.msg('恢复会话 '+source[:12]))
        self.assertEqual(self.s.session,source)
        self.assertEqual(self.store.state(self.b,self.task,str(self.folder)).session,source)
        self.t=self.turn()
        self.answers=[m.YES]
        self.assertIn('已恢复',self.msg('/resume '+fork))
        self.assertEqual(self.s.session,fork)
        self.assertEqual(self.s.mode,'跟随 Claude Code')
        self.assertEqual(self.s.origin,self.folder)
        self.assertEqual(len(self.cards),3)

if __name__=='__main__':unittest.main()

