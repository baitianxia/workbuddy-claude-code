"""Exercise the verified installer before its GUI, package or model dependencies."""
from contextlib import redirect_stdout
from io import StringIO
from zipfile import ZipFile
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

WINDOWS = Path(__file__).resolve().parents[1] / 'windows'
sys.path.insert(0, str(WINDOWS / 'app'))
import install
import winfs
sys.path.pop(0)


class Installer(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = install.mkdir(self.root / '测试 账号')
        quiet = redirect_stdout(StringIO())
        self.out = quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def test_shipped_package(self):
        packages = WINDOWS.parent / 'packages'
        checks = (packages / 'SHA256SUMS').read_text(encoding='utf-8').splitlines()
        (record,) = [line for line in checks if '  WorkBuddy-ClaudeCode-Windows-x64-' in line]
        digest, name = record.split('  ')
        package = packages / name
        self.assertEqual(install.digest(package.read_bytes()), digest)
        with ZipFile(package) as archive:
            expected = ['WorkBuddy-Windows/' + name for name in install.FILES | {'manifest.json'}]
            self.assertCountEqual(archive.namelist(), expected)
            archive.extractall(self.root)
        folder = self.root / 'WorkBuddy-Windows'
        self.assertEqual(install.review(folder), install.review(WINDOWS))
        with patch.object(install, 'BUNDLE', folder):
            self.assertIsNone(install.prepare('check', self.home))
            release, _ = install.prepare('setup', self.home)
            self.assertEqual(install.review(release), install.review(WINDOWS))

    def test_a_release_with_the_former_files_can_be_restored(self):
        # 92 still had its own image and PDF reader.
        bundle = self.root / 'former'
        shutil.copytree(WINDOWS, bundle)
        rows = install.json.loads((bundle / 'manifest.json').read_bytes())
        for name in install.FORMER:
            (bundle / name).write_bytes(b'former')
            rows[name] = install.digest(b'former')
        for extra, valid in (({}, True), ({'app/other.py': 'x'}, False)):
            (bundle / 'manifest.json').write_bytes(install.json.dumps(dict(rows, **extra)).encode())
            if valid:
                self.assertTrue(install.review(bundle))
            else:
                with self.assertRaisesRegex(ValueError, '清单不完整'):
                    install.review(bundle)

    def test_before_install(self):
        self.assertIsNone(install.prepare('check', self.home))
        self.assertIn('读写检查通过', self.out.getvalue())
        self.assertIn('01-Setup.cmd', self.out.getvalue())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_existing_partial_install(self):
        versions = install.mkdir(self.home / 'releases')
        old = install.mkdir(versions / 'abcdef0123456789')
        marker = old / 'keep.txt'
        marker.write_bytes(b'unfinished')
        self.assertIsNone(install.prepare('check', self.home))
        release, data = install.prepare('setup', self.home)
        self.assertFalse(data)
        self.assertEqual(marker.read_bytes(), b'unfinished')
        self.assertFalse((self.home / 'active.json').exists())
        self.assertFalse((self.home / 'connection.bin').exists())
        self.assertEqual(install.prepare('setup', self.home)[0], release)
        self.assertEqual(install.review(WINDOWS), release.name)

    def test_after_activation(self):
        release, _ = install.prepare('setup', self.home)
        install.activate(self.home, release)
        active = (self.home / 'active.json').read_bytes()
        for source in (WINDOWS, self.home):
            with patch.object(install, 'BUNDLE', source):
                for action in ('setup', 'check', 'start'):
                    self.assertEqual(install.prepare(action, self.home)[0], release)
        self.assertEqual((self.home / 'active.json').read_bytes(), active)

    def test_diagnostic_labels_and_no_staging_on_denial(self):
        versions = install.mkdir(self.home / 'releases')
        def validate(path, **kw):
            self.assertEqual(kw, dict(directory=True, private=True))
            if path == versions:
                winfs._deny('ACL-WRITE')
        with patch.object(install, 'verified_module', return_value=winfs), \
                patch.object(winfs, 'secure', side_effect=validate), \
                self.assertRaisesRegex(PermissionError, 'releases .*WB-ACL-WRITE') as context:
            install.prepare('setup', self.home)
        self.assertNotIn(str(self.home), str(context.exception))
        self.assertEqual(list(versions.iterdir()), [])

    def test_probe_cleans_up_on_denial(self):
        with patch.object(winfs, 'append_record', side_effect=PermissionError('[WB-ACL-READ]')), \
                self.assertRaisesRegex(PermissionError, '临时目录.*WB-ACL-READ'):
            install.probe_storage(winfs, self.home)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_native_error_does_not_include_a_profile_or_directory(self):
        denied = PermissionError(13, 'permission denied', str(self.home))
        message = str(install.permission_error('安装目录', denied))
        self.assertIn('WB-PATH-ACCESS', message)
        self.assertNotIn(str(self.home), message)

    def test_changed_guard_fails_before_load(self):
        bundle = shutil.copytree(WINDOWS, self.root / 'installer')
        code = install.review(bundle)
        (bundle / 'app/winfs.py').write_bytes(b'raise AssertionError()')
        with self.assertRaises(ValueError):
            install.verified_module(bundle, code)
        with patch.object(install, 'BUNDLE', bundle), self.assertRaises(ValueError):
            install.prepare('check', self.home)
        self.assertEqual(list(self.home.iterdir()), [])
