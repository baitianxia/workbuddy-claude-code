"""Local extension parser, trust boundary and offline Claude Code registration checks."""
import json, os, queue, runpy, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path
from types import ModuleType

HERE=Path(__file__).resolve().parent
CLAUDE=Path.home()/'.local/bin/claude'
TARGET=Path(sys.argv.pop(1)).resolve(strict=True) if len(sys.argv)>1 and sys.argv[1].endswith('.command') else None
if TARGET:
    mod=ModuleType('engine')
    mod.__file__=str(TARGET)
    exec(compile(TARGET.read_bytes(),str(TARGET),'exec'),vars(mod))
else:
    mod=ModuleType('extension_test')
    mod.Blocked=type('Blocked',(Exception,),{})
    exec(compile((HERE/'extensions.py').read_bytes(),'extensions.py','exec'),vars(mod))

MCP=r'''import sys,json
for line in sys.stdin:
    msg=json.loads(line)
    if 'id' not in msg:continue
    m=msg.get('method','')
    result={}
    if m=='initialize':
        result={'protocolVersion':msg['params']['protocolVersion'],'capabilities':{'tools':{}},'serverInfo':{'name':'wbtest','version':'1.0.0'}}
    elif m=='tools/list':
        result={'tools':[{'name':'hello','description':'Local only.','inputSchema':{'type':'object','properties':{}}}]}
    print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':result}),flush=True)
'''

class ExtensionTests(unittest.TestCase):
    def setUp(self):
        folder=HERE/'extprobe'
        temp=tempfile.TemporaryDirectory(dir=folder if folder.exists() else None)
        self.addCleanup(temp.cleanup)
        self.home=Path(temp.name).resolve()
        self.ext=self.home/'extensions'
        self.ext.mkdir(mode=0o700)
        self.mcp=self.ext/'mcp.json'
        self.agent=self.ext/'agents.json'
        self.skill=self.ext/'skills'/'badge'/'SKILL.md'
        self.script=self.home/'standalone.py'
        self.agentdata=dict(description='Local test agent.',prompt='Examine source.',tools=['Read'])
    def plan(self):
        return mod.extension_plan(self.home)
    def configure(self):
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text('---\nname: badge\ndescription: Local badge.\n---\nReply with TEST\n')
        self.agent.write_text(json.dumps({'wb-reader':self.agentdata}))
        self.script.write_text(MCP)
        self.set_server(command=sys.executable,args=['-I','-B','-S',str(self.script)])
    def set_server(self,**kwargs):
        self.mcp.write_text(json.dumps({'mcpServers':{'wbtest':kwargs}}))
    def invalid(self):
        with self.assertRaises(mod.Blocked):self.plan()
    def test_unconfigured(self):
        self.assertFalse(self.plan().enabled)
        self.ext.rmdir()
        self.assertFalse(self.plan().enabled)
    def test_empty_does_not_launch(self):
        with self.assertRaises(mod.Blocked):
            with mod.extension_launch(self.home,self.plan().stamp):self.fail()
    def test_preview_and_staging(self):
        self.configure()
        plan=self.plan()
        self.assertTrue(plan.enabled)
        self.assertEqual((plan.servers,plan.skills,plan.agents),(('wbtest',),('wb-local:badge',),('wb-reader',)))
        self.assertIn(str(self.script),plan.preview)
        self.assertIn('当前用户',plan.preview)
        with mod.extension_launch(self.home,plan.stamp) as extra:
            self.assertEqual(extra.tools,['Skill','Agent'])
            self.assertIn('Task',extra.ask)
            self.assertIn('mcp__wbtest__*',extra.ask)
            path=Path(extra.args[extra.args.index('--plugin-dir')+1])
            self.assertEqual(sorted(x.name for x in path.rglob('*') if x.is_file()),['SKILL.md','plugin.json'])
        self.assertFalse(path.exists())
    def test_server_tool(self):
        ok=mod.extension_mcp_tool
        self.assertTrue(ok('mcp__wbtest__hello',('wbtest',)))
        for n in ('mcp__wbtest__a__b','mcp__other__hello','Bash','mcp__wbtest__*','mcp__wbtest__hello\n',{},None):
            self.assertFalse(ok(n,('wbtest',)))
    def test_permission_drift(self):
        self.ext.chmod(0o755)
        self.invalid()
    def test_bad_location(self):
        self.ext.rmdir()
        self.ext.symlink_to(self.home)
        self.invalid()
    def test_no_links(self):
        self.configure()
        self.skill.unlink()
        self.skill.symlink_to(self.script)
        self.invalid()
        self.skill.unlink()
        os.link(self.script,self.skill)
        self.invalid()
    def test_no_hook(self):
        self.configure()
        (self.ext/'hooks.json').write_text('{}')
        self.invalid()
    def test_no_yamlauth(self):
        self.configure()
        for x in ('allowed-tools: Bash','hooks: {}','name: wrong','context: fork'):
            self.skill.write_text('---\n'+x+'\n---\nTest')
            self.invalid()
    def test_no_skill_shell(self):
        self.configure()
        for x in ('run !\x60echo hi\x60','! echo hi','\x60\x60\x60!\necho\n\x60\x60\x60'):
            self.skill.write_text(x)
            self.invalid()
    def test_agent_permission_limits(self):
        for extra in [dict(tools=['Bash']),dict(permissionMode='acceptEdits'),dict(hooks={}),dict(model='other')]:
            self.agent.write_text(json.dumps({'wb-reader':{**self.agentdata,**extra}}))
            self.invalid()
    def test_server_limits(self):
        for row in (dict(type='http',url='invalid'),dict(command='relative'),dict(command=sys.executable,env={}),
                    dict(command=sys.executable,args=['--password']),dict(command=sys.executable,args=['a\nb']),
                    dict(command=sys.executable,args=['$'+'{SHELL}'])):
            self.set_server(**row)
            self.invalid()
    def test_json_duplicates(self):
        self.mcp.write_text('{"mcpServers":{},"mcpServers":{}}')
        self.invalid()
    def test_changed_skill(self):
        self.configure()
        plan=self.plan()
        self.skill.write_text('Something different.')
        with self.assertRaises(mod.Blocked):
            with mod.extension_launch(self.home,plan.stamp):self.fail()
    def test_changed_server(self):
        self.configure()
        plan=self.plan()
        self.script.write_text('print(1)\n')
        with self.assertRaises(mod.Blocked):
            with mod.extension_launch(self.home,plan.stamp):self.fail()
    def test_changed_after_staging(self):
        self.configure()
        plan=self.plan()
        with mod.extension_launch(self.home,plan.stamp) as extra:
            self.skill.write_text('Updated')
            path=Path(extra.args[extra.args.index('--plugin-dir')+1])/'skills'/'badge'/'SKILL.md'
            self.assertIn('Reply with TEST',path.read_text())
            self.assertNotEqual(plan.stamp,self.plan().stamp)
    def test_tool_registration(self):
        self.configure()
        cwd=self.home/'dummy'
        cwd.mkdir()
        hidden=cwd/'.claude'/'skills'/'unselected'
        hidden.mkdir(parents=True)
        (hidden/'SKILL.md').write_text('---\nname: unselected\ndescription: Sample.\n---\nDo nothing.')
        (cwd/'.mcp.json').write_text(json.dumps({'mcpServers':{'unselected':{'type':'stdio','command':'/usr/bin/true'}}}))
        identity=self.home/'identity'
        identity.mkdir(mode=0o700)
        env=dict(PATH='/usr/bin:/bin:/usr/sbin:/sbin',HOME=str(identity),TMPDIR=str(identity),
                 SHELL='/bin/bash',BASH_ENV='/dev/null',CLAUDE_CONFIG_DIR=str(identity/'config'),
                 ANTHROPIC_BASE_URL='http://127.0.0.1:1',ANTHROPIC_API_KEY='offline',
                 CLAUDE_CODE_DISABLE_AUTO_MEMORY='1',CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
                 DISABLE_AUTOUPDATER='1',DISABLE_TELEMETRY='1',DISABLE_ERROR_REPORTING='1',
                 CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS='1',CLAUDE_CODE_DISABLE_BACKGROUND_TASKS='1')
        with mod.extension_launch(self.home,self.plan().stamp) as extra:
            args=[str(CLAUDE),'--restricted','--strict-mcp-config','--setting-sources','','--model','qwen2.5:14b',
                  '--permission-mode','manual','--permission-prompts','host','--permission-prompt-tool','stdio',
                  '--settings',json.dumps({'disableAllHooks':True,'permissions':{'ask':['Read','AskUserQuestion',*extra.ask]}}),
                  '--tools',','.join(['Read','AskUserQuestion',*extra.tools]),'--verbose',
                  '--input-format','stream-json','--output-format','stream-json','--no-session-persistence',*extra.args,'-p']
            with subprocess.Popen(args,cwd=cwd,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL,text=True,bufsize=1,start_new_session=True) as proc:
                try:self.registration(proc)
                finally:
                    proc.stdin.close()
                    try:proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
    def registration(self,proc):
        q=queue.Queue()
        def consume():
            for line in proc.stdout:
                q.put(json.loads(line))
            q.put(None)
        threading.Thread(target=consume,daemon=True).start()
        def send(msg):
            proc.stdin.write(json.dumps(msg)+'\n')
            proc.stdin.flush()
        def control(subtype):
            send(dict(type='control_request',request_id=subtype,
                      request=dict(subtype=subtype,hooks={},sdkMcpServers=[])))
        control('initialize')
        init=False
        ready=False
        sent=False
        status=None
        next_check=0
        timeout=time.monotonic()+18
        while time.monotonic()<timeout:
            if init and not ready and time.monotonic()>=next_check:
                control('mcp_status')
                next_check=time.monotonic()+.3
            if ready and not sent:
                send(dict(type='user',message=dict(role='user',content='/context'),session_id='',parent_tool_use_id=None))
                sent=True
            try:ev=q.get(timeout=.1)
            except queue.Empty:continue
            self.assertIsNotNone(ev)
            if ev['type']=='control_response':
                r=ev['response']
                if r['request_id']=='initialize':
                    self.assertEqual(r['subtype'],'success')
                    init=True
                elif r['request_id']=='mcp_status':
                    rows=r['response'].get('mcpServers',[])
                    ready=any(v['name']=='wbtest' and v['status']=='connected' for v in rows)
            elif ev['type']=='system' and ev.get('subtype')=='init':
                status=ev
            elif ev['type']=='result':
                self.assertFalse(ev.get('is_error'))
                self.assertIsNotNone(status)
                self.assertEqual({r['name'] for r in status['mcp_servers']},{'wbtest'})
                self.assertIn('wb-local:badge',status['skills'])
                self.assertNotIn('unselected',status['skills'])
                self.assertIn('wb-reader',status['agents'])
                self.assertIn('general-purpose',status['agents'])
                self.assertEqual(set('Agent' if n=='Task' else n for n in status['tools']),
                                 {'Agent','Read','Skill','AskUserQuestion','mcp__wbtest__hello'})
                return
        self.fail('local initialization timeout')

if __name__=='__main__':unittest.main()

