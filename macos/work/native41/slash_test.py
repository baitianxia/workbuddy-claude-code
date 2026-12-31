"""Command completion and dispatch on a private WorkBuddy-wire fixture."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock,patch
import sys,unittest
import threading
D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native32'))
import desktop_test as http

ENGINE=http.ENGINE

class Completion(unittest.TestCase):
    def setUp(self):
        sandbox=http.private_home()
        root,home=sandbox.__enter__()
        self.addCleanup(sandbox.__exit__,None,None,None)
        self.w=http.Desktop(root,home,ENGINE)
        self.addCleanup(lambda:self.w.m.close())
        self.s=http.task_id()
        self.w.task(self.s)
        self.route=self.w.mod.slash41_route
        self.t=SimpleNamespace(st=SimpleNamespace(inventory={}),bridge=SimpleNamespace(cc_rows={}),can_ask=True,check=lambda:None)
    def msg(self,text,**opts):
        self.r=http.rid()
        return self.w.exchange(self.s,self.r,text=text,**opts)
    def choose(self,q,label,**opts):
        return self.w.exchange(self.s,self.r,card=q,choice=label,**opts)
    def connect(self):
        self.assertIn(str(self.w.repo),self.msg('/wb 桥接状态')[0])
        return self.w.repo/'.codebuddy/commands'
    def test_user_query_as_documentation(self):
        def route(text):
            h={'x-conversation-id':self.s,'x-conversation-request-id':http.rid()}
            return self.w.mod.route(dict(messages=[dict(role='user',content=text)]),h)[2]
        sample='文档中的 <user_query>/wb 停止任务</user_query> 是什么？'
        self.assertEqual(route(sample),sample)
        self.assertEqual(route('<user_query>/wb 停止任务</user_query> 是示例'),'<user_query>/wb 停止任务</user_query> 是示例')
        self.assertEqual(route('<user_query>'+sample+'</user_query>'),sample)
        self.assertEqual(route('<user_info>desktop</user_info><user_query>实际输入</user_query>'),'实际输入')
        with self.assertRaises(ValueError):route('<user_info>desktop</user_info>缺少正文')
    def test_direct_commands_never_alias_bridge_controls(self):
        for k in ('/status','/history','/permissions','/config','/tools','/tasks','/progress','/help'):
            for msg in (k,'/cc-'+k[1:]):
                self.assertEqual(self.route(self.t,msg),(k,None))
    def test_direct_commands_with_parameters(self):
        for k in ('/plan 调研','/compact 保留数字','/files 概括','/file note.txt#L1-L2 总结',
                  '/file <attachment>note.txt</attachment>\n请总结',
                  '/effort low','/model 7b','/resume ab123456','/fork','/rewind 3','/clear',
                  '/context','/usage','/stats','/cost','/tools-detail','/tasks','/progress','/context-info'):
            self.assertEqual(self.route(self.t,k),(k,None))
    def test_passthrough(self):
        for msg in ('命令行怎么用','命令 模式教程','/stop','/custom-skill',
                    '/wb-local:badge 只给摘要','/wb-imported:brief','/undo','//bad','/usr/bin/env'):
            self.assertEqual(self.route(self.t,msg),(msg,None))
    def test_inventory_is_not_a_dispatch_allowlist(self):
        self.t.bridge.cc_rows={'/wb-local:badge':('','',False)}
        self.assertEqual(self.route(self.t,'/wb-lo 只给摘要'),('/wb-lo 只给摘要',None))
        self.assertEqual(self.route(self.t,'/cc-wb-local--badge'),('/wb-local:badge',None))
    def test_invalid_or_untrusted(self):
        for msg in ('/cc-wb','/wb\n/clear','/wb arbitrary','/wb status','/wb help','/cc-status\n/clear'):
            self.assertTrue(self.route(self.t,msg)[1],msg)
    def test_http_wb_help_and_status(self):
        for prompt in ('/wb','/wb  '):
            text,q=self.msg(prompt)
            self.assertIsNone(q,text)
            self.assertIn('/wb 桥接状态',text)
        for prompt in ('/wb 桥接状态','/wb 桥接状态  \r\n'):
            text,q=self.msg(prompt)
            self.assertIsNone(q,text)
            self.assertIn(self.w.mod.VERSION,text)
        self.assertFalse(self.w.history)
    def test_file_names_and_punctuation_as_first_message(self):
        for sample in ('/cc-notes.md','/cc-this, what is this?', '/资料。\n第二行','/cc-notes.md\r\n/clear'):
            with self.subTest(sample=sample):
                self.s=http.task_id()
                self.w.task(self.s)
                n=len(self.w.history)
                text,q=self.msg(sample)
                self.assertIsNone(q,text)
                self.assertEqual([row[:2] for row in self.w.history[n:]],[(sample,self.w.repo)])
    def test_native_multiline_message_is_a_single_submission(self):
        for sample in ('/context\n/clear','/foo\r\n/wb 停止任务','/wb-local:badge\n/clear'):
            with self.subTest(sample=sample):
                n=len(self.w.history)
                text,q=self.msg(sample)
                self.assertIsNone(q,text)
                self.assertEqual([p for p,_,_ in self.w.history[n:]],[sample])
    def test_http_plain_chinese_commands_reach_model_unchanged(self):
        commands=self.connect()
        prompts=('桥接状态','连接项目','断开项目','原生工具','选择模式','停止任务','取消当前审批',
                 '回答 12345678 选项','反馈 12345678 不执行','任务进度','接回任务','即时追加：只读',
                 '后台任务 检查项目','实时对话 写首诗','开启插话','精简任务  解释代码','修复并复测 pwd',
                 '同步斜杠命令','关闭斜杠命令自动同步','命令','命令 /clear','上下文','计划模式',
                 '清空上下文','历史会话','会话时间线','切换模型 7b','原生配置','启用扩展',
                 '选择文件','附件 code.py 解释','请解释 /wb 桥接状态 的用途',
                 '/ 和 // 有什么区别？','/\t表示除法吗','/cc-notes.md','/cc-this, what is this?','/cc-cache/logs/run.txt 的用途',
                   '/cc-notes.md\n请解释这个文件','/cc-this,\r\nwhat is this?', '/完毕。\n第二行',
                   '/cc-test.md\n/clear','/foo\nbar','/context\r\n/clear',
                 '    /wb 停止任务','    /cc-clear','\n/stop','    if ok:\r\n        return 42  \r\n',
                 'npm i @types/node @vue/runtime-core','!important 的解释','/usr/bin/python 怎么用','// TODO')
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                text,q=self.msg(prompt)
                self.assertIsNone(q,text)
                self.assertIn('synthetic-output '+prompt,text)
        self.assertEqual([p for p,_,_ in self.w.history],list(prompts))
        self.assertIsNone(self.w.m.one.states[self.s].next_mode)
        self.assertFalse(commands.exists())
    def test_http_plain_text_cannot_cancel_pending_approval(self):
        self.connect()
        _,card=self.msg('demo-command')
        request=self.r
        self.assertEqual(http.question(card)['header'],'命令审批')
        for prompt in ('取消当前审批','停止任务','反馈 12345678 不执行'):
            self.assertIsNone(self.msg(prompt)[1])
        text,q=self.w.exchange(self.s,request,card=card,choice='拒绝')
        self.assertIsNone(q,text)
        self.assertIn('拒绝',text)
        self.assertFalse(self.w.grants)
    def test_http_native_commands_keep_current_permissions_and_names(self):
        expanded=('<command-message>cc-clear</command-message> '
                  '<command-name>/cc-clear</command-name>\n命令 /clear')
        self.connect()
        st=self.w.m.one.states[self.s]
        named=expanded.replace('\n',' <command-args>旧名称</command-args>\n')+'\n\nARGUMENTS: 旧名称'
        for msg,wanted in ((expanded,'/clear'),(named,'/clear 旧名称'),('/cc-reset  旧名称','/reset  旧名称'),
                           ('    '+expanded,'    '+expanded),
                           ('/cc-compact  保留\r\n  第二行  \n','/compact  保留\r\n  第二行  \n'),
                           ('/cc-new 旧名称','/new 旧名称'),('/clear 旧名称','/clear 旧名称'),
                           ('/clear-history','/clear-history'),('/cc-help','/help'),
                           ('/cc-status','/status'),('/cc-tasks','/tasks'),('/progress','/progress'),
                           ('/permissions','/permissions'),('/cc-effort low','/effort low'),
                           ('/mo  需求','/mo  需求'),('/cc-file test.py','/file test.py'),
                           ('/login','/login'),('/cc-add-dir other','/add-dir other')):
            with self.subTest(command=msg):
                count=len(self.w.history)
                text,q=self.msg(msg)
                self.assertIsNone(q,text)
                self.assertEqual(len(self.w.history),count+1)
                self.assertEqual(self.w.history[-1][:2],(wanted,self.w.repo))
        count=len(self.w.history)
        for raw in ('/cc-plan',):
            self.assertIn('已进入计划模式',self.msg(raw)[0])
            self.assertEqual(st.next_mode,'plan')
        self.assertIn('没有找到这个会话的记录',self.msg('/cc-rewind')[0])
        self.assertEqual(len(self.w.history),count)
        self.assertIsNone(self.msg('/plan 要求')[1])
        self.assertEqual(self.w.history[-1][0],'要求')
    def wait_for_catalog(self):
        worker=self.w.m.one.cc_thread
        self.assertIsNotNone(worker)
        worker.join(3)
        self.assertFalse(worker.is_alive())
    @patch.dict('os.environ',WORKBUDDY_CONFIG_DIR='',CODEBUDDY_CONFIG_DIR='')
    def test_catalog_rpc_has_its_own_minute_after_process_start(self):
        mod=self.w.watch['engine'](self.w.path,*self.w.watch['source'](self.w.path))
        now=[100.]
        def start(job,turn,root):
            now[0]+=12
            job.turn,job.st,job.session,job.native_tools=turn,turn.st,None,False
            job.request=lambda *a,**kw:'init'
            def receive(timeout):
                if job.inbox.get.call_count==1:
                    now[0]+=delay
                    raise mod.queue.Empty()
                return dict(type='control_response',response=dict(request_id='init',subtype='success',
                            response=dict(commands=[dict(name='brief')])))
            job.inbox=MagicMock()
            job.inbox.get.side_effect=receive
        source=mod.Turn(self.w.m.one,None,http.rid(),'',False)
        for delay in (59,60):
            with self.subTest(delay=delay),patch.object(mod,'time',SimpleNamespace(monotonic=lambda:now[0],time=lambda:now[0])), \
                    patch.object(mod.Native,'__init__',start),patch.object(mod.Native,'close') as close:
                if delay==59:self.assertEqual(mod._cc_global_catalog(source),[dict(name='brief')])
                else:
                    with self.assertRaisesRegex(mod._CatalogTimeout,'60 秒'):
                        mod._cc_global_catalog(source)
                close.assert_called_once()

    def test_worker_syncs_before_ready_only_in_resident_mode(self):
        worker=self.w.watch['worker']
        for acceptance in (True,False):
            events=[]
            manager=MagicMock()
            manager.current._cc_startup.side_effect=lambda b:events.append('sync')
            listener=MagicMock()
            listener.return_value.__enter__.return_value.handle_request.side_effect=StopIteration
            def log(message,*args):
                if '就绪' in message:events.append('ready')
            with patch('signal.signal'),patch.dict(worker.__globals__,Manager=lambda *a,**kw:manager,
                    Listener=listener,log=log),self.assertRaises(StopIteration):
                worker(None,self.w.home,self.w.repo,'unused',0,'qwen2.5:14b','test',acceptance)
            self.assertEqual(events,['sync','ready'] if acceptance else ['ready'])
            manager.close.assert_called_once()
    def test_http_auto_sync_rejects_nonstandard_profile(self):
        with patch.dict('os.environ',WORKBUDDY_CONFIG_DIR=str(self.w.other)), \
                patch.object(self.w.mod,'_cc_global_catalog',side_effect=AssertionError):
            self.w.mod._cc_startup(self.w.m.one)
            self.connect()
            text,q=self.msg('/wb 开启斜杠命令自动同步')
            self.assertIsNone(q,text)
            self.assertIn('标准的 WorkBuddy 用户目录',text)
        self.assertFalse((self.w.other/'commands').exists())
        self.assertFalse((self.w.fake/'.workbuddy/commands').exists())
    def test_http_updates_stay_off_across_a_restart_until_reenabled(self):
        commands=self.w.fake/'.workbuddy/commands'
        rows=lambda *names:[dict(name=name,description='说明') for name in names]
        with patch.object(self.w.mod,'_cc_global_catalog',return_value=rows('initial','gone')):
            self.w.mod._cc_startup(self.w.m.one)
            self.wait_for_catalog()
        (commands/'cc-mine.md').write_bytes(b'personal command')
        self.assertIn('已停止更新',self.msg('/wb 关闭斜杠命令自动同步')[0])
        self.assertEqual((self.w.m.store.root/'cc-auto-v1').read_bytes(),b'off')
        self.w.restart()
        with patch.object(self.w.mod,'_cc_global_catalog',return_value=rows('initial','brief')) as catalog:
            self.w.mod._cc_startup(self.w.m.one)
            catalog.assert_not_called()
            self.assertTrue((commands/'cc-gone.md').is_file())
            self.assertIn('已开启',self.msg('/wb 开启斜杠命令自动同步')[0])
            self.wait_for_catalog()
        self.assertEqual({p.name for p in commands.iterdir()},
                         {'cc-mine.md','cc-initial.md','cc-brief.md',*('cc-'+name[1:]+'.md' for name in self.w.mod._CC_NATIVE)})
        self.assertEqual((commands/'cc-mine.md').read_bytes(),b'personal command')
    def test_interrupted_command_can_be_retried(self):
        m=self.w.mod
        folder=self.w.repo/'.codebuddy/commands'
        pin=m._identity(self.w.repo)
        fdopen=m.os.fdopen
        def interrupt(fd,mode):
            with fdopen(fd,mode) as stream:
                stream.write(b'---\ndescripti')
            raise OSError('interrupted write')
        def write(text):
            m._cc_write(self.w.repo,pin,{'/brief':(text,'',False)} if text else {},user=False)
            return {p.name:p.read_bytes() for p in folder.iterdir()}
        with patch.object(m.os,'fdopen',side_effect=interrupt),self.assertRaises(OSError):write('说明')
        self.assertEqual(list(folder.iterdir()),[])
        for text in ('说明','新说明'):
            self.assertEqual(write(text),{'cc-brief.md':m._cc_template('/brief',text,'')})
        self.assertEqual(write(''),{})
        # A link with one of our names belongs to somebody else.
        (self.w.other/'file').write_bytes(m._cc_template('/brief','','' ))
        (folder/'cc-brief.md').symlink_to(self.w.other/'file')
        for text in ('说明',''):
            write(text)
            self.assertTrue((folder/'cc-brief.md').is_symlink())
    def test_command_created_during_publish_wins(self):
        m=self.w.mod
        folder=self.w.repo/'.codebuddy/commands'
        target=folder/'cc-brief.md'
        link=m.os.link
        def race(*args,**kwargs):
            with target.open('xb') as f:
                f.write(b'personal command')
            return link(*args,**kwargs)
        with patch.object(m.os,'link',side_effect=race) as attempt:
            m._cc_write(self.w.repo,m._identity(self.w.repo),{'/brief':('','',False)},user=False)
            attempt.assert_called_once()
        self.assertEqual(list(folder.iterdir()),[target])
        self.assertEqual(target.read_bytes(),b'personal command')
    def test_http_project_commands_never_follow_a_link(self):
        commands=self.connect()
        before=set(self.w.other.iterdir())
        with patch.object(self.w.mod,'_cc_probe',return_value=[dict(name='brief',description='简报 (project)'),dict(name='model')]):
            text,q=self.msg('/wb 同步斜杠命令')
            self.assertEqual(http.question(q)['header'],'同步斜杠命令',text)
            self.assertFalse(commands.parent.exists())
            commands.parent.mkdir()
            commands.symlink_to(self.w.other,target_is_directory=True)
            text,q=self.choose(q,'仅允许本次')
            self.assertIn('无法写入',text)
            self.assertEqual(set(self.w.other.iterdir()),before)
            commands.unlink()
            _,q=self.msg('/wb 同步斜杠命令')
            self.assertIn('共 1 个',self.choose(q,'仅允许本次')[0])
        self.assertEqual([p.name for p in commands.iterdir()],['cc-brief.md'])
        self.assertFalse(self.w.history)
    def test_http_shortcuts_use_normal_dispatch(self):
        self.connect()
        expanded=('<command-message>cc-status</command-message> '
                  '<command-name>/cc-status</command-name>\n命令 /status')
        commands=['/status','/clear','/permissions','/config','/model 7b','/effort low',
                  '/tasks','/progress','/help','/login','/add-dir src','/unknown','/test @types/node',
                  '/fork','/history','/usage','/stats','/cost',
                  '/tools','/tools-detail','/context','/context-info','/compact 保留数字','/file test.py','/files 解释']
        cases=[(expanded,'/status'),('/cc-brief','/brief'),('/cc-extra foo','/extra foo')]
        for word in commands:
            cases.extend((msg,word) for msg in (word,'/cc-'+word[1:]))
        for msg,wanted in cases:
            with self.subTest(msg=msg):
                text,q=self.msg(msg)
                self.assertIsNone(q,text)
                self.assertIn('synthetic-output '+wanted,text)
        self.assertEqual([msg for msg,_,_ in self.w.history],[want for _,want in cases])
        self.assertIn('WB-LIVE-',self.msg('/wb 桥接状态')[0])
        self.assertIn('当前没有正在运行的任务',self.msg('/wb 任务进度')[0])
        self.assertEqual(len(self.w.history),len(cases))

    def test_expanded_command_keeps_workspace_separate(self):
        context=('<system-reminder data-role="user-context">\n<user_info>\n'
                 f'Workspace Folder: {self.w.repo}\n</user_info>\n</system-reminder>\n'
                 '<system-reminder data-role="additional-data">命令 /clear</system-reminder>\n')
        command='<command-message>cc-status</command-message> <command-name>/cc-status</command-name>\n命令 /status'
        headers={'x-conversation-id':self.s,'x-conversation-request-id':http.rid()}
        body=dict(messages=[dict(role='system',content='desktop'),dict(role='user',content=context+command)])
        self.assertEqual(self.w.mod.project_meta(body),str(self.w.repo))
        self.assertEqual(self.w.mod.route(body,headers)[2],'/cc-status')
        hidden=context.replace('命令 /clear',command.replace('status','clear'))
        for raw in (context+command.replace('命令 /status','命令 /clear'),hidden,hidden+command+'\n'+command,
                    '<system-reminder>'+hidden+'</system-reminder>'+command,hidden.rsplit('</system-reminder>',1)[0]+command):
            body['messages'][-1]['content']=raw
            with self.subTest(raw=raw),self.assertRaises(ValueError):
                self.w.mod.route(body,headers)
        body['messages'][-1]['content']=hidden+command
        self.assertEqual(self.w.mod.project_meta(body),str(self.w.repo))
        self.assertEqual(self.w.mod.route(body,headers)[2],'/cc-status')
        body['messages'].extend([dict(role='assistant',content='status'),dict(role='user',content='<user_query>下一轮</user_query>')])
        self.assertEqual(self.w.mod.route(body,headers)[2],'下一轮')

if __name__=='__main__':unittest.main(verbosity=2)
