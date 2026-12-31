"""Read-only approval preview tests, isolated synthetic files only."""
from pathlib import Path
import sys,json,unittest,tempfile,os
from unittest.mock import patch

D=Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent/'native32'))
from engine_fixture import load_engine

m=load_engine()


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
        body,brief=m.approval_view(self.folder,name,kwargs)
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
        self.assertIn('+2 / −2',short)

    def test_non_unique(self):
        self.file.write_text('value\nvalue\n')
        body,short=self.edit(old='value',new='new')
        self.assertNotIn('−',short)
        self.assertIn('old_string',body)
        self.assertNotIn('@@',body)
        self.file.write_text('aaa')
        self.assertNotIn('@@',self.edit(old='aa',new='X')[0])

    def test_missing_match(self):
        body,short=self.edit(old='nope')
        self.assertNotIn('−',short)
        self.assertIn('new_string',body)
        self.assertNotIn('eleven',body)

    def test_missing_edit_nonempty(self):
        body,short=self.edit(path='no.py')
        self.assertNotIn('−',short)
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
        self.assertEqual(self.file.read_bytes(),b'before\r\nnext\r\n')

    def test_multi(self):
        edits=[dict(old_string='five',new_string='middle'),dict(old_string='middle',new_string='last')]
        body,short=self.view('MultiEdit',file_path='calc.py',edits=edits)
        self.assertIn('-five\n+last',body)
        self.assertIn('+1 / −1',short)
        self.assertIn('five',self.file.read_text())

    def test_partial_multi(self):
        edits=[dict(old_string='five',new_string='middle'),dict(old_string='oops',new_string='last')]
        body,short=self.view('MultiEdit',file_path='calc.py',edits=edits)
        self.assertNotIn('−',short)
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

    def test_bash_windows_line_endings(self):
        command='echo first\r\necho second'
        body,short=self.view('Bash',command=command)
        self.assertIn(command,body)
        self.assertEqual(short,'echo first ↵ echo second')

    def test_bash_fences(self):
        cmd='echo "\x60\x60\x60\x60"'
        body,short=self.view('Bash',command=cmd)
        self.assertIn('\x60'*5+'bash\n'+cmd+'\n'+'\x60'*5,body)

    def test_invalid_settings(self):
        self.assertIn('"replace_all": "false"',self.edit(replace_all='false')[0])
        self.assertIn('"extra": 123',self.edit(extra=123)[0])

    def test_fallback(self):
        body,short=self.view('Task',subagent_type='reader',prompt='inspect',extra=['x'])
        self.assertIn('"inspect"',body)
        self.assertEqual(short,'reader')

    def test_noop(self):
        body,short=self.edit(old='five',new='five')
        self.assertNotIn('−',short)
        self.assertNotIn('@@',body)

    def test_unicode(self):
        body,short=self.write('目录/祝福.txt','花开春暖\n')
        self.assertIn('目录/祝福.txt',short)
        self.assertIn('+花开春暖',body)

    def test_a_target_without_a_text_diff_shows_the_request(self):
        os.mkfifo(self.folder/'pipe')
        for path,raw in (('calc.py',b'a\x00b'),('calc.py',b'\xff'),('calc.py',b'o'*(m._AV_MAX_SOURCE+1)),('pipe',None),('.',None)):
            if raw is not None:self.file.write_bytes(raw)
            with self.subTest(path=path,raw=str(raw)[:10]):
                body,short=self.write(path,'new text\n')
                self.assertIn('new text',body)
                self.assertNotIn('@@',body)
        with patch('builtins.open',side_effect=AssertionError('no server is contacted before the answer')):
            self.assertIn('new text',self.write('//server/share/a.txt','new text\n')[0])

    def test_oversize(self):
        content='n'*(m._AV_MAX_ARG+1)+'tail'
        body,brief=self.write('b',content)
        self.assertNotIn('−',brief)
        self.assertIn(content,body)

    def test_a_target_outside_the_project_is_shown_with_its_full_path(self):
        outside=self.root/'outside.txt'
        outside.write_text('before\n')
        for path in ('../outside.txt',str(outside)):
            body,short=self.write(path,'after\n')
            self.assertIn('-before\n+after',body)
        self.assertIn(str(outside),short)

if __name__=='__main__':unittest.main()
