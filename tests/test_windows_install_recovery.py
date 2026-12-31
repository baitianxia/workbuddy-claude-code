"""Repair, reinstallation and rollback use only complete, verified releases."""
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'windows/app'))
import install, uninstall, winproc, preflight
sys.path.pop(0)


class Recovery(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(contextlib.redirect_stdout(StringIO()))
        self.home = install.mkdir(self.root/'临时 用户')
        # Exercise the distributed package, including its verified helpers.
        (archive,) = (ROOT/'packages').glob('WorkBuddy-ClaudeCode-Windows-x64-*.zip')
        with ZipFile(archive) as source:
            source.extractall(self.root)
        self.bundle = self.root/'WorkBuddy-Windows'
        self.enterContext(patch.object(install, 'BUNDLE', self.bundle))
        self.packages = install.packages
        self.enterContext(patch.object(install, 'packages'))
        self.previous = self.other_release('previous')
        self.current = install.stage(self.bundle, self.home)
        install.activate(self.home, self.current)
        self.config = install.settings(self.home)
        self.key = self.home/'connection.bin'
        self.key.write_bytes(b'keep')
        self.broken = self.current/'app/engine.py'
        self.broken.write_bytes(b'raise AssertionError("damaged code was executed")')
        self.bridge = Mock()
        self.ipc = Mock()
        self.ipc.pause_panel.side_effect = lambda *a, **kw: contextlib.nullcontext(True)

    def other_release(self, label):
        fixture = install.mkdir(self.root/label)
        install.mkdir(fixture/'app')
        manifest = {}
        for name in sorted(install.FILES):
            data = (self.bundle/name).read_bytes()
            if name in ('app/engine.py', 'app/winfs.py', 'app/install.py'):
                data += ('\n# '+label+'\n').encode()
            install.write(fixture/name, data)
            manifest[name] = install.digest(data)
        install.write(fixture/'manifest.json', json.dumps(manifest).encode())
        release = install.stage(fixture, self.home)
        install.activate(self.home, release)
        return release

    def reinstall(self):
        with install._Repair() as repair:
            candidate, _ = install.prepare('setup', self.home, repair=repair)
            self.assertNotEqual(candidate, self.current)
            self.assertEqual(install.review(candidate), self.current.name)
            return install.setup(self.home, candidate, self.ipc, self.bridge, publish=repair.publish)

    def test_reinstall_preserves_damaged_bytes_and_last_good_version(self):
        broken = self.broken.read_bytes()
        with self.assertRaises(ValueError):
            install.prepare('start', self.home)
        self.assertTrue(self.reinstall())
        (backup,) = self.current.parent.glob('damaged-*')
        self.assertEqual((backup/'app/engine.py').read_bytes(), broken)
        self.assertEqual(install.prepare('start', self.home)[0], self.current)
        self.assertEqual(install.prepare('rollback', self.home)[0], self.previous)
        self.assertEqual(install.settings(self.home), self.config)
        self.assertEqual(self.key.read_bytes(), b'keep')

    def test_cancel_and_failed_preflight_preserve_installed_directory(self):
        identity = self.current.stat()
        self.ipc.pause_panel.side_effect = lambda *a, **kw: contextlib.nullcontext(False)
        self.assertFalse(self.reinstall())
        self.ipc.pause_panel.side_effect = lambda *a, **kw: contextlib.nullcontext(True)
        self.bridge.offline.side_effect = RuntimeError('preflight')
        with self.assertRaisesRegex(RuntimeError, 'preflight'):
            self.reinstall()
        self.assertTrue(os.path.samestat(self.current.stat(), identity))
        self.assertCountEqual(self.current.parent.iterdir(), [self.previous, self.current])
        self.assertEqual(install.settings(self.home), self.config)

    def test_publish_failure_restores_the_original_directory(self):
        before = self.broken.read_bytes()
        rename = Path.rename
        def fail(src, dst):
            if dst == self.current and src.name == self.current.name:
                raise PermissionError('publish')
            return rename(src, dst)
        with patch.object(Path, 'rename', fail), self.assertRaisesRegex(PermissionError, 'publish'):
            self.reinstall()
        self.assertEqual(self.broken.read_bytes(), before)
        self.assertEqual(install.settings(self.home), self.config)
        self.assertCountEqual(self.current.parent.iterdir(), [self.previous, self.current])

    def test_failed_activation_undoes_the_same_version_repair(self):
        before = self.broken.read_bytes()
        with patch.object(install, 'activate', side_effect=PermissionError('locked')), \
                self.assertRaisesRegex(PermissionError, 'locked'):
            self.reinstall()
        self.assertEqual(self.broken.read_bytes(), before)
        self.assertEqual(install.settings(self.home), self.config)
        self.assertCountEqual(self.current.parent.iterdir(), [self.previous, self.current])

    def test_rollback_uses_checked_launcher_without_importing_failed_release(self):
        for source in (self.home, self.bundle):
            with patch.object(install, 'BUNDLE', source):
                dest, _ = install.prepare('rollback', self.home)
                ipc = install._panel_module(self.home, dest, 'rollback')
                self.assertNotIn(self.current, Path(ipc.__file__).parents)
                self.assertTrue(callable(ipc.existing))
        install.activate(self.home, dest)
        self.assertEqual(install.settings(self.home), dict(active=dest.name, previous=dest.name))
        self.assertTrue(self.broken.exists())
        self.assertEqual(self.key.read_bytes(), b'keep')

    def test_new_upgrade_skips_the_failed_release_for_rollback(self):
        new = self.other_release('new')
        self.assertEqual(install.settings(self.home), dict(active=new.name, previous=self.previous.name))
        self.assertEqual(install.prepare('rollback', self.home)[0], self.previous)

    def test_locked_launcher_or_selector_restores_the_entire_old_install(self):
        snapshot = {p: p.read_bytes() for p in self.home.rglob('*') if p.is_file()}
        original = install.write
        for name in ('app/winfs.py', 'manifest.json', 'active.json'):
            def fail(path, data):
                if path == self.home/name:
                    raise PermissionError('locked')
                original(path, data)
            with self.subTest(name=name), patch.object(install, 'write', side_effect=fail):
                with self.assertRaisesRegex(PermissionError, 'locked'):
                    install.activate(self.home, self.previous)
                self.assertEqual(snapshot, {p: p.read_bytes() for p in self.home.rglob('*') if p.is_file()})
                uninstall._helpers(self.home)

    def test_rescan_only_changes_saved_path_on_successful_activation(self):
        path = self.home/'cli-path.txt'
        original = install.write
        def fail(path, data):
            if path == self.home/'active.json':
                raise PermissionError('locked')
            original(path, data)
        def resolve(tool):
            if tool == 'claude' and os.environ.get('WB_CLAUDE_EXE') == 'old':
                raise RuntimeError('stale')
            return tool+'.exe'
        for failure in ('preflight', 'activation', None):
            install.write(path, b'old')
            self.bridge.offline.side_effect = RuntimeError('preflight') if failure == 'preflight' else None
            with self.subTest(failure=failure), patch.dict(os.environ, WB_CLAUDE_EXE='old'), \
                    patch.object(install, 'packages', self.packages), patch('builtins.input', return_value='2'), \
                    patch.object(preflight, 'workbuddy', return_value=True), patch.object(winproc, 'binary', side_effect=resolve), \
                    patch.object(install, 'write', side_effect=fail if failure == 'activation' else original):
                if failure:
                    with self.assertRaises((RuntimeError, PermissionError)):
                        install.setup(self.home, self.previous, self.ipc, self.bridge)
                    self.assertTrue(path.exists())
                    self.assertEqual(path.read_bytes(), b'old')
                    self.assertEqual(os.environ.get('WB_CLAUDE_EXE'), 'old')
                else:
                    self.assertTrue(install.setup(self.home, self.previous, self.ipc, self.bridge))
                    self.assertFalse(path.exists())
                    self.assertNotIn('WB_CLAUDE_EXE', os.environ)

    def test_manual_cli_choice_is_staged_until_activation(self):
        path = self.home/'cli-path.txt'
        install.write(path, b'old')
        chosen = str(self.root/'新 目录'/'claude.exe')
        def resolve(tool):
            if tool == 'claude' and os.environ.get('WB_CLAUDE_EXE') != chosen:
                raise RuntimeError('stale')
            return tool+'.exe'
        def preflight_check(home):
            self.assertEqual(os.environ['WB_CLAUDE_EXE'], chosen)
            self.assertEqual(path.read_bytes(), b'old')
        self.bridge.offline.side_effect = preflight_check
        tkinter = Mock()
        tkinter.filedialog.askopenfilename.return_value = chosen
        with patch.dict(sys.modules, tkinter=tkinter), patch.dict(os.environ, WB_CLAUDE_EXE='old'), \
                patch.object(install, 'packages', self.packages), patch('builtins.input', return_value='1'), \
                patch.object(preflight, 'workbuddy', return_value=True), patch.object(winproc, 'binary', side_effect=resolve):
            self.assertTrue(install.setup(self.home, self.previous, self.ipc, self.bridge))
        self.assertEqual(path.read_bytes(), chosen.encode('utf-8'))

    def test_invalid_package_or_invalid_rollback_target_still_rejected(self):
        (self.bundle/'app/engine.py').write_bytes(b'changed')
        (self.previous/'app/engine.py').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.reinstall()
        with self.assertRaises(ValueError):
            install.prepare('rollback', self.home)
        self.assertEqual(install.settings(self.home), self.config)
        self.assertCountEqual(self.current.parent.iterdir(), [self.previous, self.current])

    def test_repair_rejects_linked_files_and_extra_entries(self):
        other = self.home/'not-owned'
        install.write(other, b'keep')
        self.broken.unlink()
        os.link(other, self.broken)
        with self.assertRaises(PermissionError):
            self.reinstall()
        self.broken.unlink()
        install.write(self.current/'extra.txt', b'keep')
        with self.assertRaisesRegex(ValueError, '未识别'):
            self.reinstall()
        self.assertEqual(other.read_bytes(), b'keep')
        self.assertEqual(install.settings(self.home), self.config)
