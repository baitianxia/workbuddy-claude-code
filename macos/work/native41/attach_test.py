"""Private project with synthetic WorkBuddy requests. No project or Vision access outside fixture."""
import sys,os,json,unittest
from pathlib import Path
from unittest.mock import Mock,patch
D=Path(__file__).resolve().parent
sys.path.insert(0,str((D/'suite'/'work' if (D/'suite').is_dir() else D.parent)/'native32'))
import flow_test as f
from flow_test import http

PNG=b'\x89PNG\r\n\x1a\nfixture'
class Attach(unittest.TestCase):
    send=f.Exchange.send
    answer=f.Exchange.answer
    def setUp(self):
        f.Exchange.setUp(self)
        self.b=self.f.m.one
        self.m=self.f.m.current
        self.s0=self.b.states[self.s]
        self.root=self.f.repo
        self.note=self.root/'note.txt'
        self.note.write_bytes('第一行\r\n第二行\r\n最后一行'.encode('utf-8-sig'))
        self.err=self.m.Blocked
        self.t=self.m.Turn(self.b,self.s0,self.r,'问题',True)
        self.t.desktop_proof=True
        self.t.repair=None
        self.t.approval=Mock(return_value=True)
        self.t.emit=Mock()
    def load(self,msg):
        return self.m._a41_load(self.t,self.m._a41_refs(msg))
    def data(self,msg):
        return json.loads(self.load(msg).splitlines()[1])
    def test_passthrough(self):
        for msg in ('普通聊天','foo@example.org','请联系 @小张','命令模式','模型状态','附件功能是什么','文件列表呢','/context'):
            self.assertIsNone(self.m._a41_refs(msg))
    def test_selector(self):
        for msg in ('@note.txt#L2-L3 问题','附件 note.txt:2-3 问题','/file note.txt#L2-3 问题'):
            item,=self.data(msg)
            self.assertEqual(item,dict(file='note.txt',lines=[2,3],text='第二行\n最后一行'))
    def test_spaces(self):
        (self.root/'我的 文本.md').write_text('A\nB')
        self.assertEqual(self.data('@"我的 文本.md"#L2 解释')[0]['text'],'B')
        self.assertEqual(self.data('引用文件 "我的 文本.md" 解释')[0]['text'],'A\nB')
        self.assertEqual(self.data('附件 "我的 文本.md"#L2 解释')[0]['text'],'B')
    def test_wb_native_picture(self):
        img=str(self.root/'receipt.png')
        query='<image_local_path>'+img+'</image_local_path>\n@image#1:receipt.png 给出字母'
        self.assertEqual(self.m._a41_refs(query),([(img,True)],'给出字母',False))
        with self.assertRaises(self.err):self.m._a41_refs(query.replace('#1:receipt','#1:other'))
    def test_wb_relative_chips(self):
        self.assertEqual(self.data('@//note.txt/#L2 给出文字')[0]['text'],'第二行\n')
        self.assertEqual(self.data('附件 note.txt#L1 @//note.txt/ 给出文字')[1]['file'],'note.txt')
        for bad in ('@//outside/note.txt/','@//../','@//.env/'):
            with self.assertRaises(self.err):self.load(bad)
    def test_historical_image(self):
        m=self.m
        h={'x-conversation-id':'unit','x-conversation-request-id':'turn'}
        def seq(*rows,history=()):
            return m._ts_context(h,[dict(role='user',content=q) for q in rows],history)
        img='<image_local_path>/sample/receipt.png</image_local_path>'
        original=img+'\n@image#1:receipt.png 读图'
        old='[Earlier image (image/png, 10k)] '+img
        x=seq('first',original)
        row={k:x[k] for k in ('n','post','pre','p')}
        row['image41']=m._img41_identity(original)
        self.assertEqual(seq('first',old,'follow',history=[row])['pre'],x['post'])
        self.assertNotEqual(seq('first',old,history=[row])['post'],x['post'])
        for a,b in [('changed',old),('first',old+' extra'),('first',old.replace('receipt','another')),('first',img+' new question')]:
            self.assertNotEqual(seq(a,b,'follow',history=[row])['pre'],x['post'])
    def test_multiple(self):
        self.assertEqual(len(self.data('解释 @note.txt @code.py')),2)
        with self.assertRaises(self.err):self.load('@note.txt '*5)
    def test_lines_bounds(self):
        for path in ['note.txt#L4','note.txt#L3-L1','note.txt#L0','note.txt:1-1001','note.txt:01','a.png:2','doc.pdf#L1']:
            with self.assertRaises(self.err,msg=path):self.load('附件 '+path)
    def test_absolute_and_tags(self):
        self.assertEqual(self.data('<attachment>'+str(self.note)+'</attachment> 解释')[0]['file'],'note.txt')
        for msg in ('<attachment>note.txt','<attachment></attachment>','<image_local_path>note.txt</image_local_path>',
                    '<attachment>note.txt</image_local_path>','<attachment>'+str(self.f.other/'code.py')+'</attachment>'):
            with self.assertRaises(self.err):self.load(msg)
    def test_path_validation(self):
        for path in ('../note.txt','./../note.txt','G/../note.txt','.folder/a.txt','a//b.txt','node_modules/a.js','c.exe',
                     'vendor/a.py','foo/.env.txt','secret.txt','id_rsa.txt','tokens.json','password.config.json','a/'*13+'x.md',
                     'a'*201+'.md','/outside/note.txt','a\\b.txt',str(self.root)+'-bogus/note.txt'):
            with self.assertRaises(self.err,msg=path):self.m._a41_path(self.root,path,False)
    def test_links(self):
        (self.root/'file.txt').symlink_to(self.note)
        (self.root/'outside').symlink_to(self.f.other,target_is_directory=True)
        os.link(self.note,self.root/'link.txt')
        for p in ('file.txt','outside/code.py','link.txt','note.txt'):
            with self.assertRaises(self.err):self.load('附件 '+p)
        self.t.approval.assert_not_called()
    def test_sizes(self):
        for p,count in [('blob.txt',0),('blob.txt',2**20+1),('blob.png',4*2**20+1),('blob.pdf',4*2**20+1)]:
            with (self.root/p).open('wb') as f0:f0.truncate(count)
            with self.assertRaises(self.err):self.load('附件 '+p)
        self.t.approval.assert_not_called()
        self.note.write_text('字'*12000)
        with self.assertRaises(self.err):self.load('附件 note.txt')
    def test_bad_text(self):
        for data in (b'\xff',b'a\0',b' ',b'password=fixture','a\u202eb'.encode()):
            self.note.write_bytes(data)
            with self.assertRaises(self.err):self.load('附件 note.txt')
    def test_no_commands_or_credentials(self):
        for q in ('!echo hi','/model','password=example'):
            with self.assertRaises(self.err):self.load('附件 note.txt '+q)
        self.t.approval.assert_not_called()
    def test_denied_config(self):
        for rule in ('Read','Glob','Read(.env)','G*','*'):
            with patch.object(self.m,'_cfg_active',return_value={'permissions':{'deny':[rule]}}):
                with self.assertRaises(self.err):self.load('@note.txt')
        self.t.approval.assert_not_called()
    def test_project_required(self):
        for obj,attr,val in [(self.t,'desktop_proof',False),(self.t,'can_ask',False),(self.s0,'mode','仅对话'),(self.s0,'pin','changed')]:
            with patch.object(obj,attr,val):
                with self.assertRaises(self.err):self.load('@note.txt')
        self.t.approval.assert_not_called()
    def test_no_background_or_repeat(self):
        for k in ('background_prompt','realtime','front_card','repair','front_follow','reissue','front_late'):
            with patch.object(self.t,k,True,create=True):
                with self.assertRaises(self.err):self.load('@note.txt')
        self.t.approval.assert_not_called()
    def test_card_decline_before_data(self):
        with patch.object(self.m,'_a41_data') as read:
            preview,q=self.send('附件 note.txt#L2 解释')
            self.assertIn('note.txt',preview)
            self.assertNotIn('第二行',preview)
            self.assertEqual(http.question(q)['header'],'附件读取')
            self.assertEqual(http.question(q)['options'][1]['label'],self.m.YES)
            self.answer(q,'拒绝')
            read.assert_not_called()
            self.assertIsNone(self.s0.session)
    def test_card_stale_file(self):
        with patch.object(self.m,'_a41_data') as read:
            _,q=self.send('@note.txt 解释')
            self.note.write_text('替换')
            msg,_=self.answer(q)
            self.assertIn('改变',msg)
            read.assert_not_called()
    def test_change_while_reading(self):
        original=self.m._a41_data
        def change(*args):
            before=original(*args)
            self.note.write_text('替换')
            return before
        with patch.object(self.m,'_a41_data',side_effect=change):
            with self.assertRaises(self.err):self.load('@note.txt')
        self.assertFalse(getattr(self.t,'attachment41',False))
    def test_picker_cancellation(self):
        self.t.request=Mock(return_value='取消')
        self.assertIsNone(self.load('选择文件'))
        self.t.approval.assert_not_called()
    def test_picker_pages_and_filters(self):
        for p in ('x.txt','z.txt','.hidden.txt','password.txt','bad.exe'):(self.root/p).write_text('Z')
        self.t.request=Mock(side_effect=['下一页','4 z.txt'])
        self.assertEqual(self.data('/files 解释')[0]['file'],'z.txt')
        rows=str(self.t.request.call_args_list)
        for hidden in ('.hidden','password','bad.exe'):self.assertNotIn(hidden,rows)
        self.t.approval.assert_called_once()
    def test_picker_wire(self):
        _,q=self.send('选择文件')
        self.assertEqual(http.question(q)['header'],'文件引用')
        label=next(o['label'] for o in http.question(q)['options'] if 'note.txt' in o['label'])
        _,q=self.answer(q,label)
        self.assertEqual(http.question(q)['header'],'附件读取')
        self.answer(q,'拒绝')
    def test_tool_isolation(self):
        self.s0.extensions=True
        self.s0.front_auto=True
        _,q=self.send('附件 note.txt 说明')
        with patch.object(self.m.subprocess,'Popen',side_effect=self.err('不启动模型')) as start:
            self.answer(q)
        start.assert_called_once()
        args=start.call_args.args[0]
        self.assertEqual(args[args.index('--tools')+1],'')
        self.assertIn('--safe-mode',args)
        self.assertNotIn('--plugin-dir',args)
        self.assertTrue(self.s0.extensions)
        self.assertIsNone(self.s0.session)
    def test_image_tag(self):
        p=self.root/'pic.png'
        p.write_bytes(PNG)
        with patch.object(self.m,'_wb_image',return_value=dict(width=32,height=64,ocr='号牌 42')) as analyze:
            rec,=self.data('<image_local_path>'+str(p)+'</image_local_path> 内容')
            self.assertEqual(rec['ocr_text'],'号牌 42')
            self.assertIn('32×64',rec['local_image_analysis'])
            analyze.assert_called_once_with(PNG)
    def test_reject_image(self):
        p=self.root/'pic.png'
        p.write_bytes(b'not png')
        with self.assertRaises(self.err):self.load('@pic.png')
        p.write_bytes(PNG)
        for ocr in ('','password=fixture'):
            with patch.object(self.m,'_wb_image',return_value=dict(width=32,height=64,ocr=ocr)):
                with self.assertRaises(self.err):self.load('@pic.png')
    def test_pdf(self):
        p=self.root/'doc.pdf'
        p.write_bytes(b'%PDF-test')
        with patch.object(self.m,'_wb_image',return_value=dict(pages=2,pdf='PDF 内容')):
            rec,=self.data('@doc.pdf')
            self.assertEqual(rec['pdf_text'],'PDF 内容')
        p.write_bytes(b'bad')
        with self.assertRaises(self.err):self.load('@doc.pdf')
if __name__=='__main__':unittest.main(verbosity=2)
