"""Command completion and dispatch on a private WorkBuddy-wire fixture."""
from pathlib import Path
from types import SimpleNamespace
import sys,unittest
D=Path(__file__).resolve().parent
if (D/'suite').is_dir():D=D/'suite/work/native41'
sys.path.insert(0,str(D.parent/'native32'))
import desktop_test as http

ENGINE=Path(sys.argv.pop(1)).resolve(strict=True)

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
        self.t=SimpleNamespace(st=SimpleNamespace(inventory={}),can_ask=True,check=lambda:None)
        self.picks=[]
        self.cards=[]
        def pick(title,question,options):
            self.assertGreaterEqual(len(options),2)
            self.assertLessEqual(len(options),4)
            self.assertIn('取消',dict(options))
            self.assertEqual(len(options),len(dict(options)))
            self.cards.append(options)
            return self.picks.pop(0)
        self.t.request=pick
    def msg(self,text):
        self.r=http.rid()
        return self.w.exchange(self.s,self.r,text=text)
    def choose(self,q,label):
        return self.w.exchange(self.s,self.r,card=q,choice=label)
    def test_menu_two_steps(self):
        self.picks=['模型与用量','/model']
        self.assertEqual(self.route(self.t,'命令'),('/model',None))
        self.assertEqual(len(self.cards),2)
    def test_file_menu(self):
        self.picks=['工具与任务','/files']
        self.assertEqual(self.route(self.t,'/'),('/files',None))
    def test_page_and_return(self):
        self.picks=['模型与用量','下一页','下一页','第一页','/effort']
        self.assertEqual(self.route(self.t,'命令 /'),('/effort',None))
    def test_cancel_at_root_or_child(self):
        for choices in (['取消'],[None],['工具与任务','取消'],['会话与项目','下一页','取消']):
            self.picks=choices
            self.assertIn('取消',self.route(self.t,'命令')[1])
    def test_no_callback_is_read_only(self):
        self.t.can_ask=False
        for text in ['命令','/','命令 /mo','/mo']:
            self.assertIn('/model',self.route(self.t,text)[1])
        self.assertFalse(self.cards)
    def test_help_includes_sanitized_inventory(self):
        self.t.st.inventory=dict(slash_commands=['/context','brief','a\nB','[bad]','/login'],skills=['wb-local:badge'])
        msg=self.route(self.t,'命令 /help')[1]
        self.assertIn('/brief',msg)
        self.assertIn('/wb-local:badge',msg)
        for bad in ('/login','a\nB','[bad]'):self.assertNotIn(bad,msg)
        self.assertFalse(self.cards)
    def test_direct_read_only_aliases(self):
        for k,v in {'/status':'桥接状态','/history':'历史会话','/permissions':'选择模式','/config':'配置状态','/tools':'原生工具'}.items():
            self.assertEqual(self.route(self.t,k),(v,None))
            self.assertEqual(self.route(self.t,'命令 '+k),(v,None))
    def test_direct_commands_with_parameters(self):
        for k in ('/plan 调研','/compact 保留数字','/files 概括','/file note.txt#L1-L2 总结',
                  '/file <attachment>note.txt</attachment>\n请总结',
                  '/effort low','/model 7b','/resume ab123456','/fork','/rewind 3','/clear',
                  '/context','/usage','/stats','/cost','/tools-detail','/tasks','/progress','/context-info'):
            self.assertEqual(self.route(self.t,'命令 '+k),(k,None))
            self.assertEqual(self.route(self.t,k),(k,None))
    def test_passthrough(self):
        for msg in ('命令行怎么用','命令 模式教程','/wb status','/wb execute','/wb help','/custom-skill',
                    '/wb-local:badge 只给摘要','/wb-imported:brief','/undo','/steer 改中文'):
            self.assertEqual(self.route(self.t,msg),(msg,None))
    def test_prefix_keeps_args(self):
        self.picks=['/model']
        self.assertEqual(self.route(self.t,'命令 /mo 7b'),('/model 7b',None))
        self.assertFalse(self.picks)
    def test_native_exact_shadows_prefix(self):
        self.t.st.inventory={'slash_commands':['mo']}
        self.assertEqual(self.route(self.t,'/mo'),('/mo',None))
        self.assertFalse(self.cards)
    def test_inventory_pick(self):
        self.t.st.inventory={'skills':['wb-local:badge']}
        self.picks=['/wb-local:badge']
        self.assertEqual(self.route(self.t,'命令 /wb-lo 只给摘要'),('/wb-local:badge 只给摘要',None))
    def test_invalid_or_untrusted(self):
        for msg in ('/permissions browser','/plan !oops','/plan /login','/plugins','/login',
                    '/add-dir .','/terminal-setup','/context\n/clear','/wb arbitrary','命令 /bogus','//bad'):
            self.assertTrue(self.route(self.t,msg)[1],msg)
    def test_invalid_choice(self):
        self.picks=['/clear']
        self.assertIn('取消',self.route(self.t,'/mo')[1])
    def test_http_decline_clear(self):
        _,q=self.msg('命令 /cl')
        self.assertIn('/clear',[o['label'] for o in http.question(q)['options']])
        _,approval=self.choose(q,'/clear')
        self.assertEqual(http.question(approval)['header'],'新建会话')
        self.assertEqual(http.question(approval)['options'][1]['label'],'仅允许本次')
        self.assertIn('拒绝',self.choose(approval,'拒绝')[0])
        self.assertFalse(self.w.history)
    def test_http_mode_requires_card(self):
        _,q=self.msg('命令 /permissions')
        self.assertIn(http.question(q)['header'],('项目授权','工具模式'))
        self.assertEqual([o['label'] for o in http.question(q)['options']],['仅对话','只读','跟随 Claude Code'])
        self.assertIn('仅对话',self.choose(q,'仅对话')[0])
        self.assertFalse(self.w.history)
    def test_http_menu_cancel(self):
        _,q=self.msg('命令')
        _,q=self.choose(q,'会话与项目')
        _,q=self.choose(q,'下一页')
        body,q=self.choose(q,'取消')
        self.assertIsNone(q)
        self.assertIn('取消',body)
        self.assertFalse(self.w.history)
    def test_http_menu_status(self):
        _,q=self.msg('命令 /sta')
        text,q=self.choose(q,'/status')
        self.assertIsNone(q)
        self.assertIn('WB-LIVE-',text)
        self.assertFalse(self.w.history)

if __name__=='__main__':unittest.main(verbosity=2)
