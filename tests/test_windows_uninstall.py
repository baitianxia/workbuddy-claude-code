"""Exercise both uninstall paths only against a private disposable profile."""
from contextlib import nullcontext, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

WINDOWS = Path(__file__).resolve().parents[1] / 'windows'
sys.path.insert(0, str(WINDOWS / 'app'))
import install, instance, media, uninstall, winfs
sys.path.pop(0)


class Uninstall(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = install.mkdir(self.root / 'WBClaude')
        self.ipc = SimpleNamespace(shutdown=Mock(return_value=nullcontext()))
        self.port_free = Mock(return_value=True)
        self.out = self.enterContext(redirect_stdout(StringIO()))

    def files(self, top):
        return {p.relative_to(top): p.read_bytes() for p in top.rglob('*') if p.is_file()}

    def populate(self):
        release = install.stage(WINDOWS, self.home)
        install.activate(self.home, release)
        install.write(self.home/'check.txt', b'local diagnostics')
        install.write(self.home/'connection.bin', b'private-connection-fixture')
        install.write(self.home/'cli-path.txt', b'private-path-fixture')
        for name in ('data', 'cli-data'):
            folder = install.mkdir(self.home/name)
            state = install.mkdir(folder/'state')
            ledger = install.mkdir(state/('s-'+'1'*32))
            install.write(ledger/'ledger.json', b'{"v":2}')
        current = media.lib(self.home).name
        for name in ('media-cpython-313', current, current+'.old-01234abc'):
            lib = install.mkdir(self.home/name)
            for package in ('PIL', 'pypdf'):
                install.write(install.mkdir(lib/package)/'__init__.py', b'')
        return release

    def request(self, *answers):
        with patch('builtins.input', side_effect=answers):
            return uninstall.run(self.home, winfs, self.ipc, self.port_free)

    def test_cancel_or_incomplete_confirmation_has_no_side_effects(self):
        self.populate()
        before = self.files(self.home)
        for answers in [('',), ('q',), ('3',), ('1',''), ('2','N')]:
            with self.subTest(answers=answers):
                self.assertIs(self.request(*answers), False)
                self.assertEqual(before, self.files(self.home))
        self.ipc.shutdown.assert_not_called()

    def test_keep_data_then_reinstall_then_remove_saved_data(self):
        release = self.populate()
        kept = {'connection.bin','cli-path.txt','cli-data','data'}
        expected = {p:v for p,v in self.files(self.home).items() if p.parts[0] in kept}
        self.assertIs(self.request('1','Y'), True)
        self.ipc.shutdown.assert_called_once()
        marker = self.home/'.wb-retained.json'
        self.assertEqual({p.name for p in self.home.iterdir()}, kept | {marker.name})
        self.assertTrue(marker.is_file())
        saved = self.files(self.home)
        saved.pop(Path(marker.name))
        self.assertEqual(saved, expected)
        self.assertNotIn('private-connection-fixture', self.out.getvalue())
        self.assertNotIn('private-path-fixture', self.out.getvalue())
        restored, data = install.prepare('setup', self.home)
        self.assertEqual(restored, release)
        self.assertFalse(data)
        install.activate(self.home, restored)
        self.assertFalse(marker.exists())
        self.assertEqual(install.selected(self.home, install.settings(self.home)), restored)
        for path, data in expected.items():
            self.assertEqual((self.home/path).read_bytes(), data)
        self.assertIs(self.request('1','Y'), True)
        self.assertTrue(marker.is_file())
        self.assertIs(self.request('2','Y'), True)
        self.assertFalse(marker.exists())
        self.assertFalse(self.home.exists())
        self.assertIs(self.request('2','Y'), False)
        self.assertFalse(self.home.exists())

    def test_full_removal_keeps_external_tools_projects_and_unknown_files(self):
        self.populate()
        extras = [self.root/'.claude'/'settings.json', self.root/'WB-Claude-Demo'/'wb-trial.txt',
                  self.root/'WorkBuddy'/'settings.json', self.root/'project'/'source.py',
                  self.home/'private.txt', self.home/'media-personal'/'photo.jpg',
                  self.home/'media-cpython-313-unrelated'/'note.txt']
        for p in extras:
            install.mkdir(p.parent)
            install.write(p, b'preserve')
        self.assertIs(self.request('2','Y'), True)
        self.assertEqual(self.files(self.root), {p.relative_to(self.root):b'preserve' for p in extras})

    def test_offline_payload_and_standalone_uninstaller(self):
        packages = WINDOWS.parent/'packages'
        (name,) = [s.split('  ')[1] for s in (packages/'SHA256SUMS').read_text(encoding='utf-8').splitlines()
                   if '  WorkBuddy-ClaudeCode-Windows-x64-' in s]
        with ZipFile(packages/name) as archive:
            archive.extractall(self.root)
        bundle = self.root/'WorkBuddy-Windows'
        install.activate(self.home, install.stage(bundle, self.home))
        self.assertEqual((self.home/'06-Uninstall.cmd').read_bytes(), (bundle/'06-Uninstall.cmd').read_bytes())
        fs, _ = uninstall._helpers(self.home)
        target = install.mkdir(media.lib(self.home))
        wheels = [n for n in media.WHEELS if 'cp313-' in n or n.startswith('pypdf-')]
        # Unpack the actual wheels on every host, without loading Windows binaries.
        with patch.object(media, 'compatible', return_value=wheels):
            media.unpack(bundle/'offline', target)
        self.assertTrue(media.available(self.home))
        with patch('builtins.input', side_effect=['1','Y']):
            self.assertTrue(uninstall.run(self.home, fs, self.ipc, self.port_free))
        self.assertFalse(self.home.exists())
        self.assertEqual(install.review(bundle), install.review(WINDOWS))

    def test_rollback_keeps_uninstaller_and_removes_all_three_release_layouts(self):
        current = self.populate()
        for files in (install.V45_FILES, install.OLD_FILES):
            manifest = {name:install.digest((current/name).read_bytes()) for name in sorted(files)}
            payload = json.dumps(manifest).encode()
            older = install.mkdir(current.parent/install.digest(payload)[:16])
            install.mkdir(older/'app')
            for name in manifest:
                install.write(older/name, (current/name).read_bytes())
            install.write(older/'manifest.json', payload)
            install.activate(self.home, older)
            for name in ('06-Uninstall.cmd','app/uninstall.py','app/instance.py','app/winfs.py'):
                self.assertEqual((self.home/name).read_bytes(), (current/name).read_bytes())
        self.assertIs(self.request('2','Y'), True)
        self.assertFalse(self.home.exists())

    def test_stop_rejected_leaves_installation_intact(self):
        self.populate()
        before = self.files(self.home)
        self.ipc.shutdown.side_effect = RuntimeError('instance busy')
        with self.assertRaises(RuntimeError):
            self.request('2','Y')
        self.assertEqual(before, self.files(self.home))

    def test_unrelated_directory_is_not_an_uninstall_target(self):
        self.populate()
        self.home = self.home.rename(self.root/'unrelated')
        before = self.files(self.home)
        with self.assertRaises((ValueError, OSError, RuntimeError)):
            self.request('2','Y')
        self.assertEqual(before, self.files(self.home))

    def test_same_directory_name_and_valid_version_numbers_do_not_prove_ownership(self):
        config = dict(active='0123456789abcdef', previous='abcdef0123456789')
        install.write(self.home/'active.json', json.dumps(config).encode())
        install.write(self.home/'check.txt', b'unrelated diagnostics')
        install.write(self.home/'connection.bin', b'unrelated data')
        install.write(install.mkdir(self.home/'app')/'install.py', b'unrelated app')
        self.assertEqual(install.settings(self.home), config)
        before = self.files(self.root)
        for choice in ('1','2'):
            with self.subTest(choice=choice):
                try:
                    result = self.request(choice,'Y')
                except (ValueError, RuntimeError):
                    pass
                else:
                    self.assertIs(result, False)
                self.assertTrue(self.home.is_dir())
                self.assertEqual(before, self.files(self.root))

    def test_busy_port_does_not_delete_or_kill_an_unrelated_process(self):
        self.populate()
        before = self.files(self.home)
        self.port_free.return_value = False
        self.ipc.shutdown.side_effect = lambda home,port_free: instance.shutdown(home,port_free,timeout=0)
        event = nullcontext(SimpleNamespace(owner=True))
        with patch.object(instance, '_Event', return_value=event), \
                patch('subprocess.Popen', side_effect=AssertionError('unexpected process')), \
                patch('os.kill', side_effect=AssertionError('unexpected kill')), \
                self.assertRaises((RuntimeError, OSError, ValueError)):
            self.request('1','Y')
        self.port_free.assert_called()
        self.assertEqual(before, self.files(self.home))

    def test_hard_link_fails_before_deleting_anything(self):
        self.populate()
        outside = self.root/'external.txt'
        install.write(outside,b'external')
        record = self.home/'connection.bin'
        record.unlink()
        os.link(outside, record)
        before = self.files(self.root)
        with self.assertRaises((ValueError, OSError, RuntimeError)):
            self.request('2','Y')
        self.assertEqual(before, self.files(self.root))
        self.assertTrue(os.path.samefile(outside,record))

    def test_nested_directory_link_cannot_delete_external_contents(self):
        self.populate()
        target = install.mkdir(self.root/'external')
        install.write(target/'saved.txt', b'external')
        link = self.home/'cli-data'/'state'/'redirect'
        if os.name=='nt':
            cmd = Path(os.environ['SystemRoot'])/'System32/cmd.exe'
            subprocess.run([str(cmd),'/d','/c','mklink','/J',str(link.relative_to(self.root)),target.name],
                           cwd=self.root, check=True, stdout=subprocess.DEVNULL, timeout=15)
            self.addCleanup(lambda: link.rmdir() if link.is_junction() else None)
        else:
            link.symlink_to(target, target_is_directory=True)
        with self.assertRaises((ValueError, OSError, RuntimeError)):
            self.request('2','Y')
        self.assertTrue(os.path.samefile(link,target))
        self.assertEqual((target/'saved.txt').read_bytes(), b'external')
        self.assertTrue((self.home/'active.json').is_file())
        self.assertTrue((self.home/'connection.bin').is_file())
        self.assertTrue((self.home/'app/install.py').is_file())
