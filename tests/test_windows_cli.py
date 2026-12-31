"""Bridge setup and diagnostics should never select a model or submit a prompt."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import socket
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import weakref
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / 'windows/app'
sys.path.insert(0, str(APP))
import install, winproc, bridge, preflight, engine, host
sys.path.pop(0)


class CLIVersion(unittest.TestCase):
    help_text = ('Claude Code\n  -p, --print   Run\n  --input-format <format>  text or stream-json\n'
                 '  --output-format <format>  text, json\n      or stream-json\n')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.entry = Path(tmp.name).resolve() / 'fixture.py'
        # Run only this isolated fixture, never the user's installed CLI.
        command = [sys.executable, '-I', '-B', '-S', str(self.entry)]
        self.enterContext(patch.object(winproc, 'claude_command', return_value=command))
        self.children = []
        popen = subprocess.Popen

        def start(*args, **kwargs):
            child = popen(*args, **kwargs)
            self.children.append(child)
            return child
        self.enterContext(patch.object(subprocess, 'Popen', side_effect=start))

    def write_cli(self, version, help_text=None, help_exit=0):
        if help_text is None:
            help_text = self.help_text
        self.entry.write_text(
            "import os, sys\n"
            "assert len(sys.argv)==2 and sys.argv[1] in ('--version', '--help')\n"
            "assert 'ANTHROPIC_API_KEY' not in os.environ\n"
            "assert os.environ['CLAUDE_CONFIG_DIR'].startswith(os.environ['HOME'])\n"
            "print('warning',file=sys.stderr)\n"
            f"if sys.argv[1]=='--version': print({version!r})\n"
            f"else: print({help_text!r}); sys.exit({help_exit!r})\n")

    def test_offline_preflight_rejects_unrelated_versions_and_incomplete_cli(self):
        with patch.object(winproc, 'binary', return_value=str(self.entry)), \
                patch.dict(os.environ, ANTHROPIC_API_KEY='fixture', CLAUDE_CONFIG_DIR='real-user-dir'):
            for version in ('1.0.0 (unrelated application)', '2.1.278', '0', 'Claude Code not available'):
                with self.subTest(version=version):
                    self.entry.write_text(f"print({version!r})")
                    with self.assertRaisesRegex(RuntimeError, '无法核实'):
                        bridge.offline(self.entry.parent)
            for arg in ('--print','--input-format','--output-format','stream-json'):
                with self.subTest(missing=arg):
                    self.write_cli('2.1.318 (Claude Code)', self.help_text.replace(arg,''))
                    with self.assertRaisesRegex(RuntimeError, 'stream-json'):
                        preflight.version('claude')
            self.write_cli('2.1.318 (Claude Code)', help_exit=42)
            with self.assertRaisesRegex(RuntimeError, 'stream-json'):
                preflight.version('claude')
            self.write_cli('2.1.318 (Claude Code)')
            self.assertEqual(preflight.version('claude'), '2.1.318')

    def test_older_releases_are_refused_with_an_upgrade_hint(self):
        for version in ('2.1.77', '2.1.277', '2.0.999', '1.9'):
            with self.subTest(version=version):
                self.write_cli(version+' (Claude Code)')
                with self.assertRaisesRegex(RuntimeError, re.escape(version)+' 版本过旧，需要 2.1.278 或更高版本.*claude update'):
                    winproc.cli_version(self.entry)
        for version in ('2.1.278', '2.1.358', '2.2', '2.2.0', '10.0.0'):
            with self.subTest(version=version):
                self.write_cli(version+' (Claude Code)')
                self.assertEqual(winproc.cli_version(self.entry), version)

    def test_help_checks_both_formats_and_ignores_mentions_elsewhere(self):
        self.write_cli('2.1.318 (Claude Code)', self.help_text.replace(
            'text or stream-json', 'text only\n  --other  see --input-format=stream-json'))
        with self.assertRaisesRegex(RuntimeError, 'stream-json'):
            winproc.cli_version(self.entry)

    def test_cache_ignores_timeout_and_callback_but_checks_file(self):
        self.write_cli('Claude Code v2.1.278')
        calls = []
        def check():
            calls.append(True)
        self.assertEqual(winproc.cli_version(self.entry, timeout=5, check=check), '2.1.278')
        self.assertTrue(calls)
        callback = weakref.ref(check)
        del check
        self.assertIsNone(callback())
        self.assertEqual(winproc.cli_version(self.entry), '2.1.278')
        self.assertEqual(winproc.cli_version(self.entry, timeout=3, check=lambda: None), '2.1.278')
        self.assertEqual(len(self.children), 2)
        self.write_cli('2.1.318 (Claude Code)')
        self.assertEqual(winproc.cli_version(self.entry), '2.1.318')
        self.assertEqual(len(self.children), 4)

    def test_waiting_client_can_timeout_without_killing_the_owner(self):
        self.write_cli('2.1.278 (Claude Code)')
        started, release = threading.Event(), threading.Event()

        def hold():
            if self.children:
                started.set()
                self.assertTrue(release.wait(5))
        with ThreadPoolExecutor(max_workers=1) as pool:
            owner = pool.submit(winproc.cli_version, self.entry, check=hold)
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaises(subprocess.TimeoutExpired):
                    winproc.cli_version(self.entry, timeout=.1)
            finally:
                release.set()
            self.assertEqual(owner.result(), '2.1.278')
        self.assertEqual(winproc.cli_version(self.entry), '2.1.278')
        self.assertEqual(len(self.children), 2)

    def test_cancel_stops_and_reaps_only_the_version_process(self):
        self.entry.write_text("import time\ntime.sleep(5)")
        checks = []

        def cancel():
            if self.children:
                checks.append(self.children[0].poll())
                if len(checks) == 2:
                    raise InterruptedError('cancelled')
        with self.assertRaisesRegex(InterruptedError, 'cancelled'):
            winproc.cli_version(self.entry, check=cancel)
        self.assertEqual(checks, [None, None])
        self.assertIsNotNone(self.children[0].returncode)
        self.assertTrue(self.children[0].stdout.closed)

    def test_timeout_and_bad_output_are_not_cached(self):
        self.entry.write_text("from pathlib import Path\nimport time, sys\n"
                              "flag = Path(__file__).with_suffix('.flag')\n"
                              "mode = flag.read_text()\n"
                              "if mode == 'slow': time.sleep(5)\n"
                              f"print(mode if sys.argv[1]=='--version' else {self.help_text!r})\n")
        flag = self.entry.with_suffix('.flag')
        flag.write_text('slow')
        with self.assertRaises(subprocess.TimeoutExpired):
            winproc.cli_version(self.entry, timeout=.2, check=lambda: None)
        self.assertIsNotNone(self.children[0].returncode)
        self.assertTrue(self.children[0].stdout.closed)
        flag.write_text('invalid')
        with self.assertRaisesRegex(RuntimeError, '无法核实'):
            winproc.cli_version(self.entry)
        flag.write_text('2.1.278 (Claude Code)')
        self.assertEqual(winproc.cli_version(self.entry), '2.1.278')
        self.assertEqual(len(self.children), 4)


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
                patch('subprocess.run',side_effect=AssertionError), patch('socket.create_connection',side_effect=AssertionError):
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

    def test_environment_without_a_project_grant_is_limited(self):
        profile=self.home/'profile'
        with patch.dict(os.environ,{'CLAUDE_CONFIG_DIR':str(profile),'ANTHROPIC_MODEL':'fixture-name',
                                     'ANTHROPIC_AUTH_TOKEN':'fixture','WB_UNUSED':'unrelated'}), \
                patch.object(engine,'environment',return_value={}):
            env=engine.cli_env(self.home)
        self.assertEqual(env.get("ANTHROPIC_BASE_URL"),os.environ.get("ANTHROPIC_BASE_URL"))
        self.assertEqual(env['ANTHROPIC_MODEL'],'fixture-name')
        self.assertEqual(env['CLAUDE_CONFIG_DIR'],str(profile))
        self.assertNotIn('WB_UNUSED',env)
        self.assertNotIn('CLAUDE_CODE_PROJECT_DIR_NAME',env)

    def test_service_loads_engine_once_without_local_model_runtime(self):
        path=install.stage(APP.parent,self.home)
        def bind_local():
            sock=socket.socket()
            sock.bind(('127.0.0.1',0))
            return sock
        with patch.object(host,'ENGINE',path/'app/engine.py'), \
                patch.object(winproc,'cli_version',return_value='2.1.278'), \
                patch.object(winproc,'binary',side_effect=lambda n: {'git':'git','bash':'bash','claude':'claude'}[n]) as resolve, \
                patch.object(winproc,'spawn',side_effect=AssertionError), \
                patch.object(bridge,'key',return_value='temporary'), \
                patch.object(bridge,'bind',side_effect=bind_local),patch.object(bridge,'probe'):
            self.assertTrue(bridge.offline(self.home).endswith('-WIN'))
            self.assertEqual([c.args[0] for c in resolve.call_args_list].count('claude'), 1)
            original=host.engine
            # Don't let the normal startup scheduler read or create any user command files.
            def isolated(path, rev, blob):
                module=original(path,rev,blob)
                module._cc_startup=lambda *_:None
                return module
            for diagnostic in (False, True):
                with self.subTest(diagnostic=diagnostic), patch.object(host,'engine',side_effect=isolated) as load, \
                        patch.object(host, 'source', wraps=host.source) as read, \
                        patch.object(tempfile, 'TemporaryDirectory', side_effect=AssertionError('unused model runtime')):
                    reports=[]
                    stop=threading.Event()
                    def notify(kind,msg):
                        reports.append(kind)
                        stop.set()
                    bridge.serve(self.home,stop,notify,diagnostic=diagnostic)
                    self.assertEqual(reports,['tested' if diagnostic else 'ready'])
                    self.assertEqual(read.call_count,1)
                    self.assertEqual(load.call_count,1)
                    self.assertTrue((self.home/'cli-data'/'验收项目').is_dir())

    def test_commands_sync_before_ready_but_never_on_diagnostic(self):
        with patch.object(bridge,'key',return_value='temporary'), \
                patch.object(winproc,'binary',return_value='unused'), \
                patch.object(bridge,'bind'), patch.object(host,'Listener'), \
                patch.object(host,'Manager') as manager, patch.object(bridge,'probe') as probe:
            mgr=manager.return_value
            mgr.current.VERSION='test'
            for diagnostic,cancel,expected in ((True,False,['probe','tested']),
                                                (False,False,['probe','sync','ready']),
                                                (False,True,['probe','sync'])):
                events=[]
                stop=threading.Event()
                def notify(kind,msg):
                    if kind in ('ready','tested'):
                        events.append(kind)
                        stop.set()
                def sync(one,event):
                    self.assertIs(one,mgr.one)
                    self.assertIs(event,stop)
                    events.append('sync')
                    if cancel:stop.set()
                probe.side_effect=lambda key:events.append('probe')
                mgr.current._cc_startup.side_effect=sync
                bridge.serve(self.home,stop,notify,diagnostic=diagnostic)
                self.assertEqual(events,expected)
