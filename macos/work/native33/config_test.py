"""Temporary HOME and synthetic project. Original user settings never opened."""
from pathlib import Path
from types import SimpleNamespace,ModuleType
from contextlib import ExitStack
import json,sys,time,tempfile,os,unittest,subprocess
D=Path(__file__).resolve().parent
source=Path(sys.argv.pop(1)).resolve() if len(sys.argv)>1 and sys.argv[1].endswith('.command') else D/'base.command'
m=ModuleType('config_test')
m.__file__=str(source)
exec(compile(source.read_bytes(),str(source),'exec'),vars(m))
if not hasattr(m,'config_action'):
    exec(compile((D/'config.py').read_bytes(),'config.py','exec'),vars(m))
CLAUDE=str(Path.home()/'.local/bin/claude')

class Test(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(dir=D)
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        m.REAL_HOME=self.root/'private-home'
        self.repo=m.REAL_HOME/'projects'/'sample'
        self.repo.mkdir(mode=0o700,parents=True)
        (self.repo/'.git').mkdir()
        self.user=m.REAL_HOME/'.claude'
        self.user.mkdir(mode=0o700)
        self.project=self.repo/'.claude'
        self.project.mkdir(mode=0o700)
        self.u=self.user/'settings.json'
        self.p=self.project/'settings.json'
        self.local=self.project/'settings.local.json'
        self.home=self.root/'bridge/work/live'
        base=self.home/'state'
        base.mkdir(parents=True,mode=0o700)
        self.b=m.One(base,CLAUDE,1,m._setup_live(self.home))
        self.b.live=True
        self.addCleanup(self.b.close)
        self.store=m.AcceptanceStore(base,self.b.project).__enter__()
        self.b.store=self.store
        self.addCleanup(self.store.__exit__,None,None,None)
        self.st=self.store.state(self.b,'probe',str(self.repo))
        self.st.mode='跟随 Claude Code'
        self.st.origin=self.repo
        self.st.pin=m._identity(self.repo)
        self.turn=m.Turn(self.b,self.st,'rid','/context',True)
        self.turn.desktop_proof=True
        self.turn.until=time.monotonic()+180
        self.cards=[]
        self.emitted=[]
        self.turn.emit=self.emitted.append
        self.turn.request=self.request
        self.turn.approval=self.approve
        self.allowed=True
        self.choices=[]
        self.write(self.u, language='简体中文',outputStyle='Explanatory',spinnerTipsEnabled=False,showTurnDuration=True,
                   respectGitignore=True,showProgressBar=True,prefersReducedMotion=True,
                   model='ISOLATE',ANTHROPIC_API_KEY='SENSITIVE',statusLine={'command':'DO-NOT-RUN'},
                   hooks={'SessionStart':['DO-NOT-RUN']},env={'KEY':'SENSITIVE'},
                   permissions={'deny':['Read(.env)','Bash(curl *)'],'ask':['Read(./docs/**)'],'allow':['Edit']})
    def write(self,file,**data):
        file.write_text(json.dumps(data))
        file.chmod(0o600)
    def request(self,title,question,options):
        self.cards.append(title)
        self.assertLessEqual(len(options),4)
        return self.choices.pop(0)
    def approve(self,title,*args):
        self.cards.append(title)
        return self.allowed
    def act(self,command='原生配置',*answers):
        self.choices=list(answers) or ['用户配置']
        return m.config_action(self.turn,command)
    def cfg(self):
        return m.config_apply(self.st)
    def skill(self):
        sk=self.project/'skills'/'badge'
        sk.mkdir(parents=True,mode=0o700)
        f=sk/'SKILL.md'
        f.write_text('---\nname: badge\ndescription: Local skill.\n---\nReply with TEST.')
        return f
    def test_no_default_load(self):
        self.u.write_text('{')
        self.assertIsNone(self.act('普通开发需求'))
        self.assertFalse(self.cards)
        self.assertEqual(self.cfg(),{})
    def test_prompt_filters(self):
        self.act()
        cfg=self.cfg()
        self.assertEqual(cfg['language'],'简体中文')
        self.assertIn('Read(.env)',cfg['permissions']['deny'])
        self.assertEqual(cfg['permissions']['ask'],['Read(./docs/**)'])
        self.assertNotIn('allow',cfg['permissions'])
        dumped=json.dumps([cfg,self.emitted,self.st.config_ref])
        for key in ('ISOLATE','SENSITIVE','DO-NOT-RUN','Read(.env)-SENSITIVE'):
            self.assertNotIn(key,dumped)
        self.assertNotIn('Read(.env)',str(self.emitted))
        self.assertNotIn('language',str(self.st.config_ref))
        self.assertEqual(self.cards,['原生配置','配置审批'])
    def test_denial(self):
        self.allowed=False
        self.act()
        self.assertIsNone(getattr(self.st,'config_ref',None))
    def test_no_source_on_cancel(self):
        self.u.write_text('{')
        self.act('原生配置',None)
        self.assertFalse(self.emitted)
    def test_combined(self):
        self.write(self.p,language='Japanese',permissions={'deny':['Bash(wget *)']})
        self.write(self.local,language='English',permissions={'deny':['Read(.env)']})
        self.act('原生配置','合并配置')
        cfg=self.cfg()
        self.assertEqual(cfg['language'],'English')
        self.assertEqual(cfg['permissions']['deny'],['Read(.env)','Bash(curl *)','Bash(wget *)'])
    def test_file_changed_after(self):
        self.act()
        self.write(self.u,language='English')
        with self.assertRaises(m.Blocked):self.cfg()
        self.assertIn('已变化',self.act('配置状态'))
    def test_file_changed_during(self):
        def swap(*args):
            self.write(self.u,language='Japanese')
            return True
        self.turn.approval=swap
        with self.assertRaises(m.Blocked):self.act()
        self.assertFalse(getattr(self.st,'config_ref',None))
    def test_symlink(self):
        self.p.symlink_to(self.u)
        with self.assertRaises(m.Blocked):self.act('原生配置','项目配置')
    def test_hardlink(self):
        os.link(self.u,self.p)
        with self.assertRaises(m.Blocked):self.act()
    def test_invalid(self):
        for raw in ('[]','{"language":"English","language":"简体中文"}',
                    '{"language":"model-generated instruction"}','{"permissions":{"deny":[false]}}',
                    '{"permissions":{"ask":["Read(\\n)"]}}','{"model":"ISOLATE","outputStyle":"not-installed"}'):
            self.u.write_text(raw)
            with self.assertRaises(m.Blocked):self.act()
    def test_permission_revalidation(self):
        self.act()
        m.config_verify(self.cfg(),self.cfg())
        for missing in ['deny','ask']:
            cfg=self.cfg()
            del cfg['permissions'][missing]
            with self.assertRaises(m.Blocked):m.config_verify(self.cfg(),cfg)
    def test_native_read_ask(self):
        self.act()
        self.allowed=False
        self.assertFalse(m.confirm_read(self.turn,'Read',{'file_path':'docs/welcome.txt'}))
        self.assertFalse(m.confirm_read(self.turn,'Grep',{'pattern':'sample'}))
        self.assertEqual(self.cards[-2:],['读取审批']*2)
    def test_repair_ask_is_scoped(self):
        self.act()
        before=self.cfg()
        tools={'Read','Glob','Grep','Bash','Edit'}
        rules=m.config_apply(self.st,repair_tools=tools)['permissions']
        self.assertEqual(set(rules['ask']),tools|{'Read(./docs/**)'})
        self.assertEqual(rules['deny'],before['permissions']['deny'])
        self.assertEqual(self.cfg(),before)
    def test_reset(self):
        self.act()
        self.allowed=False
        self.act('重置配置')
        self.assertIn('language',self.cfg())
        self.allowed=True
        self.act('重置配置')
        self.assertNotIn('language',self.cfg())
        self.assertEqual(self.cfg(),{})
    def test_bad_identity(self):
        self.act()
        self.st.binding='another'
        with self.assertRaises(m.Blocked):self.cfg()
    def test_no_desktop(self):
        self.turn.desktop_proof=False
        self.assertIn('主聊天框',self.act())
        self.assertFalse(self.cards)
    def test_skill_isolated(self):
        sk=self.skill()
        self.act('导入技能','项目技能','badge')
        with ExitStack() as stack:
            extra=m.config_extra(self.turn,stack,None)
            self.assertEqual(extra.skills,('wb-imported:badge',))
            plugin=Path(extra.args[-1])
            self.assertNotEqual(sk.parent,plugin)
            self.assertIn('Reply with TEST.',(plugin/'skills/badge/SKILL.md').read_text())
        self.assertFalse(plugin.exists())
        self.assertTrue(sk.exists())
        self.act('移除技能')
        self.assertIsNone(m.config_extra(self.turn,None,None))
    def test_skill_change(self):
        f=self.skill()
        self.act('导入技能 badge','项目技能')
        f.write_text('changed')
        with self.assertRaises(m.Blocked):m.config_extra(self.turn,None,None)
    def test_skill_unsafe(self):
        f=self.skill()
        for raw in ('---\nallowed-tools: Edit\n---\nText','!'+chr(96)+'pwd'+chr(96),'---\nhooks: []\n---\nText'):
            f.write_text(raw)
            with self.assertRaises(m.Blocked):self.act('导入技能 badge','项目技能')
    def test_skill_requires_new_approval(self):
        self.skill()
        self.act('导入技能 badge','项目技能')
        self.allowed=False
        with self.assertRaises(m.Blocked):m.config_extra(self.turn,None,None)
    def test_cli(self):
        self.act()
        self.skill()
        self.act('导入技能 badge','项目技能')
        with ExitStack() as stack:
            extra=m.config_extra(self.turn,stack,None)
            if hasattr(m.Native,'__init__') and 'config_apply' in m.Native.__init__.__code__.co_names:
                self.store.save(self.st)
                restored=self.store.state(self.b,'probe',str(self.repo))
                self.assertEqual(self.st.config_ref,restored.config_ref)
                self.assertNotIn('SENSITIVE',(self.st.base/'ledger.json').read_text())
                job=m.Native(self.turn,self.repo,extra)
                job.run('/context')
                self.assertIn('wb-imported:badge',self.st.inventory['skills'])
                self.assertIn('Read(.env)',job.settings['permissions']['deny'])
            else:
                options=[CLAUDE,'--restricted','--strict-mcp-config','--setting-sources','','--model',self.b.model,'--tools','Skill,Read',
                     '--permission-prompt-tool','stdio','--settings',json.dumps(self.cfg()),
                     '--verbose','--input-format','stream-json','--output-format','stream-json',*extra.args,'-p']
                packets=[dict(type='control_request',request_id=n,request={'subtype':n}) for n in ('initialize','get_settings')]
                packets.append(dict(type='user',session_id='',parent_tool_use_id=None,message=dict(role='user',content='/context')))
                r=subprocess.run(options,cwd=self.repo,env=m.cli_env(str(self.st.base),1,self.b.model),
                    input=''.join(json.dumps(p)+'\n' for p in packets),capture_output=True,text=True,timeout=25,check=True)
                packets=[json.loads(l) for l in r.stdout.splitlines()]
                effective=next(p['response']['response']['effective'] for p in packets if p.get('response',{}).get('request_id')=='get_settings')
                m.config_verify(self.cfg(),effective)
                self.assertIn('wb-imported:badge',next(p['skills'] for p in packets if p.get('subtype')=='init'))

if __name__=='__main__':unittest.main()

