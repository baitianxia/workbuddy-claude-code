"""Bridge setup and diagnostics should never select a model or submit a prompt."""
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / 'windows/app'
sys.path.insert(0, str(APP))
import install, winproc, bridge, preflight, engine, host
sys.path.pop(0)


class ExistingCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = install.mkdir(Path(tmp.name).resolve()/'profile')
        self.output = StringIO()
        self.enterContext(redirect_stdout(self.output))

    def test_no_download_or_winget(self):
        def have(name):
            self.assertIn(name, ('git', 'bash', 'claude'))
            return name+'.exe'
        with patch.object(winproc,'binary',side_effect=have), \
                patch.object(preflight,'workbuddy',return_value=None), \
                patch.object(install,'find_winget',side_effect=AssertionError), \
                patch('builtins.input',side_effect=AssertionError), \
                patch.object(winproc,'pull',side_effect=AssertionError):
            install.packages(self.home)
        self.assertIn('使用现有安装',self.output.getvalue())

    def test_missing_program_without_winget(self):
        with patch.object(install,'locate_cli',return_value=None), \
                patch.object(preflight,'workbuddy',return_value=None), \
                patch.object(install,'needs',return_value=['Anthropic.ClaudeCode']), \
                patch.object(install,'find_winget',return_value=None), \
                patch('builtins.input',return_value='q'), \
                patch('subprocess.run',side_effect=AssertionError):
            with self.assertRaisesRegex(RuntimeError,'Anthropic.ClaudeCode'):
                install.packages(self.home)
        self.assertIn('WinGet 不可用',self.output.getvalue())
        self.assertIn('code.claude.com',self.output.getvalue())

    def test_no_model_in_release_selection(self):
        path=install.stage(APP.parent,self.home)
        install.activate(self.home,path)
        self.assertEqual(set(install.settings(self.home)),{'active','previous'})

    def test_environment_isolated_by_task(self):
        profile=self.home/'profile'
        with patch.dict(os.environ,{'CLAUDE_CONFIG_DIR':str(profile),'ANTHROPIC_MODEL':'fixture-name',
                                     'ANTHROPIC_AUTH_TOKEN':'fixture','WB_UNUSED':'unrelated'}), \
                patch.object(engine,'environment',return_value={}):
            env=engine.cli_env(self.home,None,bridge.CLI)
        self.assertEqual(env.get("ANTHROPIC_BASE_URL"),os.environ.get("ANTHROPIC_BASE_URL"))
        self.assertEqual(env['ANTHROPIC_MODEL'],'fixture-name')
        self.assertEqual(env['CLAUDE_CONFIG_DIR'],str(profile))
        self.assertNotIn('WB_UNUSED',env)
        self.assertEqual(env['CLAUDE_CODE_PROJECT_DIR_NAME'],engine.project_key(self.home))
        self.assertNotEqual(engine.project_key(self.home),engine.project_key(profile))

    def test_no_model_runtime_on_diagnostic(self):
        path=install.stage(APP.parent,self.home)
        def bind_local():
            sock=socket.socket()
            sock.bind(('127.0.0.1',0))
            return sock
        with patch.object(host,'ENGINE',path/'app/engine.py'), \
                patch.object(preflight,'version',return_value='2.1.278'), \
                patch.object(winproc,'binary',side_effect=lambda n: {'git':'git','bash':'bash','claude':'claude'}[n]), \
                patch.object(winproc,'models',side_effect=AssertionError), \
                patch.object(winproc,'daemon',side_effect=AssertionError), \
                patch.object(winproc,'spawn',side_effect=AssertionError), \
                patch.object(bridge,'warmup',side_effect=AssertionError), \
                patch.object(bridge,'infer',side_effect=AssertionError), \
                patch.object(bridge,'key',return_value='temporary'), \
                patch.object(bridge,'bind',side_effect=bind_local),patch.object(bridge,'probe'):
            self.assertTrue(bridge.offline(self.home).endswith('-WIN'))
            reports=[]
            bridge.serve(self.home,bridge.CLI,None,threading.Event(),
                         lambda kind,msg:reports.append(kind),diagnostic=True)
            self.assertIn('tested',reports)
