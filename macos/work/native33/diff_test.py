"""Read-only approval preview tests, isolated synthetic files only."""
from pathlib import Path
import sys,json,unittest,tempfile,types,os
from unittest.mock import patch

D=Path(__file__).resolve().parent
target=Path(sys.argv.pop(1)) if len(sys.argv)>1 and sys.argv[1].endswith('.command') else None
engine=target or D/'base.command'
m=types.ModuleType('wb_preview_test')
m.__file__=str(engine)
exec(compile(engine.read_bytes(),str(engine),'exec'),vars(m))
if target is None:
    exec(compile((D/'diff.py').read_bytes(),'diff.py','exec'),vars(m))


class Preview(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name).resolve()
        self.folder=self.root/'example'
        self.folder.mkdir(mode=0o700)
        self.file=self.folder/'calc.py'
        self.file.write_text('one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\nnine\neleven\n')

    def view(self,name,**kwargs):
        original=json.dumps(kwargs,ensure_ascii=False,indent=2)
        body,brief=m.approval_view(self.folder,name,kwargs,original)
        self.assertEqual(json.dumps(kwargs,ensure_ascii=False,indent=2),original)
        self.assertNotIn('\n',brief)
        self.assertLessEqual(len(brief),150)
        return body,brief

    def edit(self,path='calc.py',old='five',new='555',**options):
        return self.view('Edit',file_path=path,old_string=old,new_string=new,**options)

    def write(self,path='calc.py',content='hello\n'):
        return self.view('Write',file_path=path,content=content)

    def test_context(self):
        original=self.file.read_bytes()
        before=self.file.stat()
        body,short=self.edit()
        self.assertIn('\x60\x60\x60diff\n--- a/calc.py\n+++ b/calc.py\n@@ -2,7 +2,7 @@',body)
        self.assertIn(' four\n-five\n+555\n six\n',body)
        self.assertNotIn(' one\n',body)
        self.assertNotIn('eleven',body)
        self.assertIn('+1 / −1',short)
        self.assertEqual(self.file.read_bytes(),original)
        after=self.file.stat()
        self.assertEqual((after.st_ino,after.st_mtime_ns,after.st_mode),(before.st_ino,before.st_mtime_ns,before.st_mode))

    def test_absolute(self):
        body,short=self.edit(str(self.file))
        self.assertNotIn(str(self.root),body+short)
        self.assertIn('a/calc.py',body)

    def test_replace_all(self):
        self.file.write_text('value\nvalue\n')
        body,short=self.edit(old='value',new='new',replace_all=True)
        self.assertIn('-value\n-value\n+new\n+new\n',body)
        self.assertIn('replace_all',body)
        self.assertIn('+2 / −2',short)

    def test_non_unique(self):
        self.file.write_text('value\nvalue\n')
        body,short=self.edit(old='value',new='new')
        self.assertIn('仅参数',short)
        self.assertIn('old_string',body)
        self.assertNotIn('@@',body)
        self.file.write_text('aaa')
        self.assertIn('仅参数',self.edit(old='aa',new='X')[1])

    def test_missing_match(self):
        body,short=self.edit(old='nope')
        self.assertIn('仅参数',short)
        self.assertIn('new_string',body)
        self.assertNotIn('eleven',body)

    def test_missing_edit_nonempty(self):
        body,short=self.edit(path='no.py')
        self.assertIn('仅参数',short)
        self.assertNotIn('/dev/null',body)

    def test_creation_edit(self):
        body,short=self.edit(path='deep/new.py',old='',new='Hello\n')
        self.assertIn('新建',short)
        self.assertIn('--- /dev/null\n+++ b/deep/new.py',body)
        self.assertFalse((self.folder/'deep').exists())

    def test_creation_write(self):
        body,short=self.write(path='new module.txt')
        self.assertIn('新建',short)
        self.assertIn('+hello',body)
        self.assertFalse((self.folder/'new module.txt').exists())

    def test_overwrite(self):
        body,short=self.write()
        self.assertIn('覆盖',short)
        self.assertIn('-eleven\n+hello',body)

    def test_empty_before(self):
        self.file.write_text('')
        body,short=self.write()
        self.assertIn('覆盖',short)
        self.assertIn('--- a/calc.py',body)

    def test_delete_lines(self):
        body,short=self.edit(old='four\nfive\n',new='')
        self.assertIn('+0 / −2',short)
        self.assertIn('-four\n-five\n',body)

    def test_missing_newline(self):
        self.file.write_text('before')
        body,short=self.edit(old='before',new='after')
        self.assertEqual(body.count('No newline at end of file'),2)

    def test_crlf(self):
        self.file.write_bytes(b'before\r\nnext\r\n')
        body,short=self.edit(old='before\nnext',new='after\nnext')
        self.assertIn('-before\n+after\n next',body)
        self.assertNotIn('\r',body)
        self.assertIn('old_string',body)
        self.assertEqual(self.file.read_bytes(),b'before\r\nnext\r\n')

    def test_multi(self):
        edits=[dict(old_string='five',new_string='middle'),dict(old_string='middle',new_string='last')]
        body,short=self.view('MultiEdit',file_path='calc.py',edits=edits)
        self.assertIn('-five\n+last',body)
        self.assertIn('middle',body)
        self.assertIn('+1 / −1',short)
        self.assertIn('five',self.file.read_text())

    def test_partial_multi(self):
        edits=[dict(old_string='five',new_string='middle'),dict(old_string='oops',new_string='last')]
        body,short=self.view('MultiEdit',file_path='calc.py',edits=edits)
        self.assertIn('仅参数',short)
        self.assertNotIn('@@',body)

    def test_notebook(self):
        body,short=self.view('NotebookEdit',notebook_path='book.ipynb',cell_id='a',new_source='2+3')
        self.assertIn('book.ipynb',short)
        self.assertIn('2+3',body)
        self.assertNotIn('@@',body)

    def test_bash(self):
        cmd='printf "%s" "$HOME"\nwc -l "a file"'
        body,short=self.view('Bash',command=cmd,timeout=100,description='列出行数')
        self.assertIn(cmd,body)
        self.assertIn('"timeout": 100',body)
        self.assertIn('列出行数',body)
        self.assertIn('↵',short)

    def test_bash_fences(self):
        cmd='echo "\x60\x60\x60\x60"'
        body,short=self.view('Bash',command=cmd)
        self.assertIn('\x60'*5+'bash\n'+cmd+'\n'+'\x60'*5,body)

    def test_blank_command_blocked(self):
        with self.assertRaises(m.Blocked):self.view('Bash',command=' \t ')

    def test_invalid_settings(self):
        self.assertIn('仅参数',self.edit(replace_all='false')[1])
        self.assertIn('仅参数',self.edit(extra=123)[1])

    def test_fallback(self):
        body,short=self.view('Task',subagent_type='reader',prompt='inspect',extra=['x'])
        self.assertIn('"inspect"',body)
        self.assertEqual(short,'reader')

    def test_noop(self):
        body,short=self.edit(old='five',new='five')
        self.assertIn('仅参数',short)
        self.assertNotIn('@@',body)

    def test_control_characters(self):
        for control in ('\0','\x01','\x1b','\u2066','\u202e','\ufeff','\r','\u200d'):
            with self.subTest(value=repr(control)),self.assertRaises(m.Blocked):
                self.view('Bash',command='echo '+control+'other')

    def test_unicode(self):
        body,short=self.write('目录/祝福.txt','花开春暖\n')
        self.assertIn('目录/祝福.txt',short)
        self.assertIn('+花开春暖',body)

    def test_credentials_in_context(self):
        self.file.write_text("password = 'synthetic123'\nfive\n")
        with self.assertRaises(m.Blocked) as cm:self.edit()
        self.assertNotIn('synthetic123',str(cm.exception))

    def test_credential_arguments(self):
        for item in ('export API_KEY=synthetic','header Authorization: Bearer syntheticValue',
                     'mysql://local:sample@localhost/db','export ACCESS_TOKEN="sensitive"'):
            with self.assertRaises(m.Blocked) as cm:self.view('Bash',command=item)
            self.assertNotIn(item,str(cm.exception))

    def test_sensitive_name(self):
        for name in ('.env','.env.development','.git/config','.netrc','id_ed25519','secrets.yml','foo.pem'):
            with self.assertRaises(m.Blocked):self.write(name)

    def test_binary(self):
        for raw in (b'a\x00b',b'\xff'):
            self.file.write_bytes(raw)
            with self.assertRaises(m.Blocked):self.write()

    def test_oversize(self):
        self.file.write_bytes(b'o'*(m._AV_MAX_SOURCE+1))
        with self.assertRaises(m.Blocked):self.write()
        with self.assertRaises(m.Blocked):self.write('b', 'n'*(m._AV_MAX_ARG+1))

    def test_replacement_bound(self):
        self.file.write_text('x'*10000)
        with self.assertRaises(m.Blocked):self.edit(old='x',new='y'*1000,replace_all=True)

    def test_prohibited_path(self):
        for name in ('../outside',str(self.root/'outside'),'.'):
            with self.assertRaises(m.Blocked):self.write(name)

    def test_link_target(self):
        dest=self.folder/'link'
        dest.symlink_to(self.file)
        with self.assertRaises(m.Blocked):self.write(str(dest))

    def test_link_parent(self):
        dest=self.folder/'link'
        dest.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(m.Blocked):self.write('link/test.py')

    def test_hardlink(self):
        os.link(self.file,self.folder/'hardlink')
        with self.assertRaises(m.Blocked):self.edit()

    def test_fifo(self):
        os.mkfifo(self.folder/'pipe')
        with self.assertRaises(m.Blocked):self.write('pipe')

    def test_swap(self):
        original=m._av_read
        def race(root,name,data,pin):
            result=original(root,name,data,pin)
            self.file.rename(self.folder/'previous')
            self.file.write_text('unexpected')
            return result
        with patch.object(m,'_av_read',side_effect=race):
            with self.assertRaises(m.Blocked):self.edit()

    def test_pretty_mismatch(self):
        with self.assertRaises(m.Blocked):m.approval_view(self.folder,'Bash',dict(command='pwd'),'{}')


if __name__=='__main__':unittest.main()
