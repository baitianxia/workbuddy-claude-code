"""Offline probes of the installed Claude Code, never a user's repository or server."""
from pathlib import Path
from types import ModuleType
import ast, tempfile, sys, json, uuid, unittest, time, os
D=Path(__file__).resolve().parent
engine=Path(sys.argv.pop(1)).resolve()
m=ModuleType('localprobe')
m.__file__=str(engine)
exec(compile(engine.read_bytes(),str(engine),'exec'),vars(m))
claude=Path.home()/'.local/bin/claude'

class Integration(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(dir=D)
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name).resolve()
        m.REAL_HOME=root/'test-home'
        self.folder=m.REAL_HOME/'projects'/'sample'
        self.folder.mkdir(mode=0o700,parents=True)
        (self.folder/'.git').mkdir()
        self.home=root/'bridge/work/live'
        self.home.mkdir(parents=True)
        base=self.home/'state'
        base.mkdir(mode=0o700)
        self.project=m._setup_live(self.home)
        self.b=m.One(base,str(claude),1,self.project)
        self.addCleanup(self.b.close)
        self.store=m.AcceptanceStore(base,self.project).__enter__()
        self.addCleanup(self.store.__exit__,None,None,None)
        self.b.store=self.store
        self.sid=str(uuid.uuid4())
        self.s=self.store.state(self.b,self.sid,str(self.folder))
        self.s.mode='跟随 Claude Code'
        self.s.origin=self.folder
        self.s.pin=m._identity(self.folder)
    def start(self,prompt='/context',extra=None):
        t=m.Turn(self.b,self.s,uuid.uuid4().hex,prompt,True)
        t.desktop_proof=True
        emitted=[]
        t.emit=emitted.append
        job=m.Native(t,self.folder,extra)
        job.run(prompt)
        self.assertEqual(job.proc.returncode,0)
        self.assertIn(self.b.model,''.join(emitted))
        self.assertEqual(self.s.session,job.session)
        self.assertIn('AskUserQuestion',job.active)
        self.assertFalse(job.reader.is_alive())
        return job
    def test_project(self):
        before=list(self.folder.iterdir())
        job=self.start()
        self.assertTrue({'Bash','Write','Edit','Glob','Read','Grep','Task','Skill'}<=job.active)
        self.assertEqual(before,list(self.folder.iterdir()))
        self.assertIn('general-purpose',self.s.inventory['agents'])
        self.assertIn('code-review',self.s.inventory['skills'])
        print('native tools',sorted(job.active),flush=True)
    def test_resume(self):
        j=self.start()
        self.s=self.store.state(self.b,self.sid,str(self.folder))
        self.assertEqual(self.s.session,j.session)
        k=self.start()
        self.assertEqual(j.session,k.session)
        self.assertEqual(k.resume,j.session)
    def test_readonly(self):
        self.s.mode='只读'
        self.assertEqual(self.start().active,{'Read','Grep','Glob','AskUserQuestion'})
    def test_plan(self):
        self.s.planning=True
        self.assertEqual(self.start().active,{'Read','Grep','Glob','AskUserQuestion'})
    def test_extensions(self):
        config=self.home/'extensions'
        config.mkdir(mode=0o700)
        path=config/'skills'/'badge'
        path.mkdir(parents=True)
        (path/'SKILL.md').write_text('---\nname: badge\ndescription: Local badge.\n---\nReply with TEST\n')
        (config/'agents.json').write_text(json.dumps({'wb-reader':dict(description='Local project reader',prompt='Only read.',tools=['Read'])}))
        server=self.home/'hello.py'
        mod=ast.parse((D/'extensions_test.py').read_text())
        server.write_text(next(ast.literal_eval(i.value) for i in mod.body if isinstance(i,ast.Assign) and
                               any(isinstance(n,ast.Name) and n.id=='MCP' for n in i.targets)))
        (config/'mcp.json').write_text(json.dumps({'mcpServers':{'wbtest':dict(command=sys.executable,args=['-I','-B','-S',str(server)])}}))
        (self.folder/'.mcp.json').write_text(json.dumps({'mcpServers':{'unselected':{'command':'/usr/bin/true'}}}))
        plan=m.extension_plan(self.home)
        with m.extension_launch(self.home,plan.stamp) as ext:
            job=self.start(extra=ext)
            self.assertIn('mcp__wbtest__hello',job.active)
            self.assertIn('wb-reader',self.s.inventory['agents'])
            self.assertIn('wb-local:badge',self.s.inventory['skills'])
            self.assertEqual(['wbtest'],self.s.inventory['mcp'])
    def test_scope_validation(self):
        for path in ('../outside','/etc/hosts','.git/config','.env','secret.pem'):
            with self.assertRaises(m.Blocked):m._target_stamp(self.folder,'Read',{'file_path':path})
        f=self.folder/'normal.txt'
        f.write_text('before')
        stamp=m._target_stamp(self.folder,'Edit',{'file_path':'normal.txt'})
        f.write_text('changed')
        self.assertNotEqual(stamp,m._target_stamp(self.folder,'Edit',{'file_path':'normal.txt'}))
    def test_bound(self):
        self.store.save(self.s)
        with self.assertRaises(m.Blocked):self.store.state(self.b,self.sid,str(self.folder.parent))
        self.folder.rename(self.folder.parent/'renamed')
        self.folder.mkdir()
        (self.folder/'.git').mkdir()
        with self.assertRaises(m.Blocked):m._scope(self.s,self.b)
    def test_legacy_removed(self):
        for key in ('_term_action','_term_argv','_unit_argv','_fix_begin','_fix_commit','_fix_continue','_terminal_run','_progress_command','dev_commit','_dev_commands','_dev_preflight','run_extension','_fix_patch'):
            self.assertFalse(hasattr(m,key),key)

if __name__=='__main__':unittest.main(verbosity=2)

